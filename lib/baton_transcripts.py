"""Read-only local session transcript adapters, Canonical IR, and distillation engine.

Supports 9 local AI coding tools with zero third-party dependencies:
  claude, codex, antigravity, opencode, alma, openbot, grok, pi, omp

Strict invariants:
  - Never writes to or mutates any external tool's local files or SQLite DBs.
  - Redacts secrets without silently truncating legitimate context.
  - Explicitly tracks skipped/encrypted/malformed/dangling records in LossAccounting.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
from collections import deque
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

SUPPORTED_TOOLS: Tuple[str, ...] = (
    "claude",
    "codex",
    "antigravity",
    "opencode",
    "alma",
    "openbot",
    "grok",
    "pi",
    "omp",
)

TOOL_ALIASES: Dict[str, str] = {
    "claude-code": "claude",
    "cc": "claude",
    "agy": "antigravity",
    "gemini": "antigravity",
    "oh-my-pi": "omp",
    "alam": "alma",
}

MAX_JSONL_LINE_BYTES = 2 * 1024 * 1024  # 2 MiB per line guard against OOM

BUDGET_PRESETS: Dict[str, Dict[str, int]] = {
    "minimal": {
        "recent_turns": 4,
        "max_turn_chars": 800,
        "max_failure_chars": 600,
        "max_user_spine_items": 15,
        "max_user_turn_chars": 500,
        "max_failure_items": 10,
    },
    "standard": {
        "recent_turns": 12,
        "max_turn_chars": 2400,
        "max_failure_chars": 1600,
        "max_user_spine_items": 40,
        "max_user_turn_chars": 1200,
        "max_failure_items": 25,
    },
    "verbose": {
        "recent_turns": 24,
        "max_turn_chars": 6000,
        "max_failure_chars": 3200,
        "max_user_spine_items": 80,
        "max_user_turn_chars": 3000,
        "max_failure_items": 60,
    },
    "full": {
        "recent_turns": 200,
        "max_turn_chars": 200000,
        "max_failure_chars": 20000,
        "max_user_spine_items": 5000,
        "max_user_turn_chars": 200000,
        "max_failure_items": 500,
    },
}

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
)
_BASIC_AUTH_RE = re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}")
_AUTH_HEADER_RE = re.compile(r"(?i)(\bAuthorization\s*[:=]\s*(?:Bearer|Token|ApiKey)\s+)[^\s,\"';\\]{4,}")
_URL_CRED_RE = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]{0,15}://)([^/\s:@]{1,128}):([^/\s@]{1,256})@")
_URL_SINGLE_CRED_RE = re.compile(r"(\b(?:git\+)?https?://)([^/\s:@]{8,256})@")
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:(?:^|_|-)(?:api[_-]?keys?|access[_-]?tokens?|refresh[_-]?tokens?|auth[_-]?tokens?|session[_-]?tokens?|bearer[_-]?tokens?|csrf[_-]?tokens?|oauth[_-]?tokens?|pat[_-]?tokens?|github[_-]?tokens?|slack[_-]?tokens?|bot[_-]?tokens?|private[_-]?tokens?|secret[_-]?keys?|client[_-]?secrets?|private[_-]?keys?|secrets?|passwords?|passwd|cookies?|authorization|credentials?)(?:$|_|-|[0-9])|(?:^|_|-)(?:[a-z0-9]+[_-])?token$)"
)
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_KV_ASSIGN_PREFIX_RE = re.compile(
    r"""(?:\\?["'])?\b([A-Za-z_][A-Za-z0-9_-]{1,64})\b(?:\\?["'])?[ \t]*[:=][ \t]*"""
)
_PROSE_AFTER_COLON = frozenset({
    "the", "a", "an", "this", "that", "is", "are", "was", "were", "represents",
    "contains", "stores", "holds", "means", "returns", "accepts", "requires",
    "uses", "for", "from", "with", "should", "must", "will", "cannot", "never",
    "always", "has", "have", "does", "not", "none", "null", "true", "false",
    "empty", "missing", "invalid", "expired", "rotated", "redacted", "used",
})
_UNBOUNDED_SECRET_PATTERNS: Tuple[re.Pattern[str], ...] = (
    _PEM_RE,
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{12,}|AIza[0-9A-Za-z_-]{20,})\b"),
)

_MATCH_RANK = {"exact": 0, "subdir": 1, "sibling_worktree": 2, "all": 3}


def _is_sensitive_key(key: str) -> bool:
    if not key:
        return False
    snake = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", key)
    return bool(_SENSITIVE_KEY_RE.search(key) or _SENSITIVE_KEY_RE.search(snake))


def _scrub_surrogates(value: Any) -> Any:
    if isinstance(value, str):
        return value.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    if isinstance(value, list):
        return [_scrub_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {_scrub_surrogates(str(k)): _scrub_surrogates(v) for k, v in value.items()}
    return value


def canonical_tool_name(tool: str) -> str:
    t = (tool or "").strip().casefold()
    return TOOL_ALIASES.get(t, t)


def _redact_kv_assignments(text: str) -> str:
    """Linear-time O(N) redaction of sensitive key=value / key: value assignments."""
    parts: List[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _KV_ASSIGN_PREFIX_RE.search(text, pos)
        if m is None:
            parts.append(text[pos:])
            break
        key = m.group(1)
        if not _is_sensitive_key(key):
            parts.append(text[pos : m.end()])
            pos = m.end()
            continue

        val_start = m.end()
        if val_start >= n:
            parts.append(text[pos:])
            break

        prefix = m.group(0)
        parts.append(text[pos:val_start])

        # 1. JSON-escaped quote: \"...\"
        if text.startswith('\\"', val_start):
            i = val_start + 2
            closed = False
            while i < n and text[i] != "\n":
                if text.startswith('\\"', i):
                    closed = True
                    break
                i += 1
            if i - (val_start + 2) >= 4:
                parts.append('\\"[REDACTED]\\"' if closed else '\\"[REDACTED]')
                pos = (i + 2) if closed else i
                continue
            pos = val_start + 2
            parts.append('\\"')
            continue

        # 2. Double-quoted or single-quoted string
        if text[val_start] in ('"', "'"):
            q = text[val_start]
            i = val_start + 1
            closed = False
            while i < n and text[i] != "\n":
                ch = text[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == q:
                    closed = True
                    break
                i += 1
            if i - (val_start + 1) >= 4:
                parts.append(f"{q}[REDACTED]{q}" if closed else f"{q}[REDACTED]")
                pos = (i + 1) if closed else i
                continue
            parts.append(q)
            pos = val_start + 1
            continue

        # 3. Unquoted scalar token
        i = val_start
        while i < n and text[i] not in ' \t\r\n,;"\'\\}':
            i += 1
        val = text[val_start:i]
        if len(val) < 4:
            parts.append(val)
            pos = i
            continue

        key_low = key.lower()
        key_part = prefix.rstrip()
        # Preserve Authorization: Bearer/Basic/Token/ApiKey prefixes handled by dedicated regexes,
        # and avoid false positives on normal English prose like "The token: represents ...".
        if key_low == "authorization" and val.lower() in ("bearer", "basic", "token", "apikey"):
            parts.append(val)
            pos = i
            continue
        if key_part.endswith(":"):
            key_token = key_part[:-1].strip()
            if (
                key_token
                and key_token[0] not in ('"', "'", "\\")
                and "_" not in key_token
                and "-" not in key_token
                and val.lower() in _PROSE_AFTER_COLON
            ):
                parts.append(val)
                pos = i
                continue

        parts.append("[REDACTED]")
        pos = i
    return "".join(parts)


def redact_unbounded(text: str) -> str:
    """Redact credentials/tokens/private keys without truncating normal text."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    out = _PEM_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    out = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", out)
    out = _UNBOUNDED_SECRET_PATTERNS[1].sub("Bearer [REDACTED]", out)
    out = _BASIC_AUTH_RE.sub("Basic [REDACTED]", out)
    out = _URL_CRED_RE.sub(r"\1[REDACTED]:[REDACTED]@", out)
    out = _URL_SINGLE_CRED_RE.sub(r"\1[REDACTED]@", out)
    out = _UNBOUNDED_SECRET_PATTERNS[2].sub("[REDACTED_JWT]", out)
    out = _UNBOUNDED_SECRET_PATTERNS[3].sub("[REDACTED]", out)
    out = _redact_kv_assignments(out)
    return out


def _redact_excerpt(text: str, limit: Optional[int] = None) -> str:
    """Redact before truncating so truncated secrets cannot survive boundary cuts."""
    redacted = redact_unbounded(text)
    return redacted[:limit] if limit is not None else redacted


def _redact_value(value: Any) -> Any:
    """Recursively redact strings and sensitive-key values in nested metadata without truncating."""
    if isinstance(value, str):
        return redact_unbounded(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _is_sensitive_key(ks):
                # A sensitive key redacts its WHOLE subtree: recursing here would only
                # re-check inner key names, so `{"api_key": {"value": "sk-..."}}` leaked.
                if isinstance(v, str):
                    out[ks] = "[REDACTED]" if v else v
                elif isinstance(v, list):
                    out[ks] = [("[REDACTED]" if isinstance(x, str) and x else "[REDACTED]") for x in v]
                elif v is None or isinstance(v, bool):
                    out[ks] = v
                else:
                    out[ks] = "[REDACTED]"
            else:
                out[ks] = _redact_value(v)
        return out
    return value


def normalize_path(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        s = urllib.parse.unquote(parsed.path)
    p = pathlib.Path(s).expanduser()
    if not p.is_absolute():
        return None
    try:
        return str(p.resolve())
    except (OSError, ValueError):
        return s.rstrip("/") or "/"


def git_worktree_roots(project_root: pathlib.Path) -> List[pathlib.Path]:
    try:
        res = subprocess.run(
            ["git", "-C", str(project_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return []
        roots: List[pathlib.Path] = []
        target = project_root.expanduser().resolve()
        for line in res.stdout.splitlines():
            if line.startswith("worktree "):
                wt = pathlib.Path(line[len("worktree "):].strip()).expanduser().resolve()
                if wt != target:
                    roots.append(wt)
        return roots
    except Exception:
        return []


def match_project_path(
    session_cwd: Optional[str],
    project_root: pathlib.Path,
    worktree_roots: Sequence[pathlib.Path] = (),
) -> Optional[str]:
    norm_sess = normalize_path(session_cwd)
    if not norm_sess:
        return None
    target = str(project_root.expanduser().resolve())
    if norm_sess == target:
        return "exact"
    for wt in worktree_roots:
        wt_s = str(wt.expanduser().resolve())
        if norm_sess == wt_s or norm_sess.startswith(wt_s.rstrip("/") + "/"):
            return "sibling_worktree"
    if norm_sess.startswith(target.rstrip("/") + "/"):
        return "subdir"
    return None


def normalize_timestamp(value: Any) -> str:
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        raw_num = float(value)
        if raw_num <= 0:
            return ""
        mag = abs(raw_num)
        if mag >= 1e17:
            sec = raw_num / 1e9
        elif mag >= 1e14:
            sec = raw_num / 1e6
        elif mag >= 1e11:
            sec = raw_num / 1e3
        else:
            sec = raw_num
        try:
            return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except (OSError, ValueError, OverflowError):
            return ""
    s = str(value).strip()
    if not s:
        return ""
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        try:
            return normalize_timestamp(float(s))
        except ValueError:
            return ""
    try:
        iso_s = re.sub(r"^(\d{4}-\d{2}-\d{2})\s+", r"\1T", s)
        iso_s = re.sub(r"\s+([+-]\d{2}:?\d{2}|[zZ])$", r"\1", iso_s)
        if iso_s.endswith(("Z", "z")):
            iso_s = iso_s[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(iso_s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return ""


def _is_path_within(candidate: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _looks_like_path_ref(ref: str) -> bool:
    return "/" in ref or "\\" in ref or ref.startswith(".") or ref.startswith("~") or ref.endswith(".jsonl")


def _file_mtime_iso(path: pathlib.Path) -> str:
    try:
        return normalize_timestamp(path.stat().st_mtime)
    except OSError:
        return ""


def _safe_mtime(path: pathlib.Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@dataclasses.dataclass
class LossAccounting:
    skipped_lines: int = 0
    oversized_lines: int = 0
    encrypted_reasoning_blocks: int = 0
    omitted_reasoning_blocks: int = 0
    omitted_attachments: int = 0
    dangling_tool_calls: int = 0
    truncated_tool_outputs: int = 0
    source_aborted: bool = False
    warnings: List[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "skipped_lines": self.skipped_lines,
            "oversized_lines": self.oversized_lines,
            "encrypted_reasoning_blocks": self.encrypted_reasoning_blocks,
            "omitted_reasoning_blocks": self.omitted_reasoning_blocks,
            "omitted_attachments": self.omitted_attachments,
            "dangling_tool_calls": self.dangling_tool_calls,
            "truncated_tool_outputs": self.truncated_tool_outputs,
            "source_aborted": self.source_aborted,
            "warnings": [redact_unbounded(w) for w in self.warnings],
        }


@dataclasses.dataclass
class CanonicalToolCall:
    id: str = ""
    name: str = ""
    input_summary: str = ""
    files: List[str] = dataclasses.field(default_factory=list)
    status: str = "ok"  # ok | error | dangling
    exit_code: Optional[int] = None
    error_excerpt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "input_summary": redact_unbounded(self.input_summary),
            "files": [redact_unbounded(f) for f in self.files],
            "status": self.status,
            "exit_code": self.exit_code,
            "error_excerpt": redact_unbounded(self.error_excerpt),
        }


@dataclasses.dataclass
class CanonicalTurn:
    turn: int
    role: str  # user | assistant | tool | system
    ts: str
    tool_source: str
    text: str
    is_compaction: bool = False
    item_type: str = ""
    tool_calls: List[CanonicalToolCall] = dataclasses.field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn": self.turn,
            "role": self.role,
            "ts": self.ts,
            "tool_source": self.tool_source,
            "text": redact_unbounded(self.text),
            "is_compaction": self.is_compaction,
            "item_type": self.item_type,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
        }


@dataclasses.dataclass
class SessionDescriptor:
    tool: str
    session_id: str
    cwd: str
    title: str
    updated_at: str
    source_path: str
    match_kind: str = "exact"
    turn_count: Optional[int] = None
    extra: Dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool": self.tool,
            "session_id": self.session_id,
            "cwd": self.cwd,
            "title": redact_unbounded(self.title)[:240],
            "updated_at": self.updated_at,
            "source_path": self.source_path,
            "match_kind": self.match_kind,
            "turn_count": self.turn_count,
            "extra": self.extra,
        }


@dataclasses.dataclass
class CanonicalTranscript:
    tool: str
    session_id: str
    cwd: str
    source_path: str
    title: str = ""
    updated_at: str = ""
    recap: str = ""
    turns: List[CanonicalTurn] = dataclasses.field(default_factory=list)
    loss: LossAccounting = dataclasses.field(default_factory=LossAccounting)
    metadata: Dict[str, Any] = dataclasses.field(default_factory=dict)


def _copy_db_snapshot(db_path: pathlib.Path, snap_db: pathlib.Path) -> None:
    shutil.copy2(db_path, snap_db)
    if hasattr(os, "chmod"):
        try:
            os.chmod(snap_db, 0o600)
        except OSError:
            pass
    for suffix in ("-wal", "-journal"):
        dst = pathlib.Path(str(snap_db) + suffix)
        dst.unlink(missing_ok=True)
        sidecar = pathlib.Path(str(db_path) + suffix)
        if sidecar.exists() and sidecar.is_file():
            try:
                shutil.copy2(sidecar, dst)
                if hasattr(os, "chmod"):
                    os.chmod(dst, 0o600)
            except OSError:
                pass


@contextlib.contextmanager
def sqlite_readonly(db_path: pathlib.Path) -> Iterator[sqlite3.Connection]:
    """Open SQLite strictly read-only without ever mutating or creating sidecars in the source directory."""
    try:
        db_path = pathlib.Path(db_path).expanduser().resolve()
    except OSError as exc:
        raise sqlite3.OperationalError(f"cannot resolve sqlite path {db_path}: {exc}") from exc
    if not db_path.is_file():
        raise sqlite3.OperationalError(f"sqlite database file not found: {db_path}")
    tmp_dir: Optional[tempfile.TemporaryDirectory[str]] = None
    conn: Optional[sqlite3.Connection] = None
    try:
        has_sidecars = any(
            pathlib.Path(str(db_path) + suffix).exists()
            for suffix in ("-wal", "-shm", "-journal")
        )
        if not has_sidecars:
            uri = f"file:{urllib.parse.quote(str(db_path))}?mode=ro&immutable=1"
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=1.0)
                conn.execute("PRAGMA query_only = ON")
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except (sqlite3.Error, OSError):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None

        if conn is None:
            tmp_dir = tempfile.TemporaryDirectory(prefix="baton-ro-db-")
            os.chmod(tmp_dir.name, 0o700)
            snap_db = pathlib.Path(tmp_dir.name) / db_path.name
            for attempt in range(2):
                _copy_db_snapshot(db_path, snap_db)
                snap_uri = f"file:{urllib.parse.quote(str(snap_db))}?mode=ro"
                try:
                    conn = sqlite3.connect(snap_uri, uri=True, timeout=1.0)
                    conn.execute("PRAGMA query_only = ON")
                    conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                    break
                except sqlite3.Error:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        conn = None
                    try:
                        conn = sqlite3.connect(str(snap_db), timeout=1.0)
                        conn.execute("PRAGMA query_only = ON")
                        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                        break
                    except sqlite3.Error:
                        if conn is not None:
                            try:
                                conn.close()
                            except Exception:
                                pass
                            conn = None
                        if attempt == 0:
                            time.sleep(0.05)
                            continue
                        raise
        yield conn
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if tmp_dir is not None:
            tmp_dir.cleanup()


def iter_jsonl_safe(
    path: pathlib.Path,
    loss: Optional[LossAccounting] = None,
    max_line_bytes: Optional[int] = MAX_JSONL_LINE_BYTES,
) -> Iterator[Dict[str, Any]]:
    if not path.exists() or not path.is_file():
        return
    try:
        with path.open("rb") as fh:
            while True:
                if max_line_bytes is None or max_line_bytes <= 0:
                    raw = fh.readline()
                    if not raw:
                        break
                else:
                    raw = fh.readline(max_line_bytes + 1)
                    if not raw:
                        break
                    if len(raw) > max_line_bytes and not raw.endswith(b"\n"):
                        # Drain remainder of oversized line in fixed chunks without buffering it in RAM
                        while True:
                            chunk = fh.readline(65536)
                            if not chunk or chunk.endswith(b"\n"):
                                break
                        if loss is not None:
                            loss.oversized_lines += 1
                            # A bare counter made the drop invisible; a dropped record can
                            # turn a COMPLETED tool call into a "dangling" one, which is
                            # indistinguishable from a killed session. Make it visible.
                            loss.warnings.append(
                                f"dropped a JSONL line over {max_line_bytes} bytes (record skipped)"
                            )
                        continue
                    if len(raw) > max_line_bytes:
                        if loss is not None:
                            loss.oversized_lines += 1
                            loss.warnings.append(
                                f"dropped a JSONL line over {max_line_bytes} bytes (record skipped)"
                            )
                        continue
                if not raw.strip():
                    continue
                try:
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    if loss is not None:
                        loss.skipped_lines += 1
                    continue
                if isinstance(obj, dict):
                    yield obj
                elif loss is not None:
                    loss.skipped_lines += 1
    except OSError as exc:
        if loss is not None:
            loss.warnings.append(f"unreadable file {path}: {exc}")


def _unwrap_json_scalar_dict(args: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, dict):
            if isinstance(v.get("stringValue"), str):
                out[k] = v["stringValue"]
                continue
            if "numberValue" in v:
                out[k] = v["numberValue"]
                continue
            if isinstance(v.get("boolValue"), bool):
                out[k] = v["boolValue"]
                continue
        if isinstance(v, str) and len(v) >= 2 and v.startswith('"') and v.endswith('"'):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, str):
                    out[k] = parsed
                    continue
            except Exception:
                pass
        out[k] = v
    return out


def _extract_files_from_args(args: Any) -> List[str]:
    files: List[str] = []
    if isinstance(args, str):
        for pm in re.finditer(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$|^\*\*\*\s+Move to:\s*(.+)$", args, re.M):
            fp = (pm.group(1) or pm.group(2) or "").strip()
            if fp:
                files.append(fp)
        try:
            args = json.loads(args)
        except Exception:
            return list(dict.fromkeys(files))
    if isinstance(args, dict):
        args = _unwrap_json_scalar_dict(args)
        lowered = {str(k).casefold(): v for k, v in args.items()}
        for k in (
            "file_path", "filepath", "path", "file", "target",
            "target_file", "targetfile", "target_path", "targetpath", "absolutepath", "filename",
        ):
            v = lowered.get(k)
            if isinstance(v, str) and v.strip():
                files.append(v.strip())
        for k in ("files", "paths", "targetfiles"):
            v = lowered.get(k)
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str) and item.strip():
                        files.append(item.strip())
    return list(dict.fromkeys(files))


def _summarize_tool_input(args: Any) -> str:
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                args = parsed
        except Exception:
            if "*** Begin Patch" in args or "*** Update File:" in args or "*** Add File:" in args:
                pfiles = _extract_files_from_args(args)
                if pfiles:
                    return redact_unbounded(f"apply_patch files={', '.join(pfiles[:5])}")[:300]
            return redact_unbounded(args)[:300]
    if isinstance(args, dict):
        red_args = _redact_value(_unwrap_json_scalar_dict(args))
        lowered = {str(k).casefold(): (k, v) for k, v in red_args.items()}
        for k in ("command", "commandline", "cmd", "query", "pattern", "file_path", "path", "url"):
            hit = lowered.get(k)
            if hit is not None:
                orig_k, v = hit
                if isinstance(v, str) and v.strip():
                    return redact_unbounded(f"{orig_k}={v.strip()}")[:300]
        return redact_unbounded(json.dumps(red_args, ensure_ascii=False))[:300]
    return redact_unbounded(str(args))[:300] if args is not None else ""


def _flatten_text_blocks(content: Any, loss: Optional[LossAccounting] = None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                itype = item.get("type", "")
                if itype in ("thinking", "reasoning"):
                    if loss is not None:
                        loss.omitted_reasoning_blocks += 1
                    continue
                if itype in ("image", "image_url", "file", "attachment"):
                    if loss is not None:
                        loss.omitted_attachments += 1
                    continue
                if itype in ("text", "input_text", "output_text", "output_value", ""):
                    txt = item.get("text") or item.get("content") or item.get("value") or item.get("text_delta") or ""
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        for key in ("text", "content", "value", "text_delta", "message"):
            v = content.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, (list, dict)):
                nested = _flatten_text_blocks(v, loss)
                if nested:
                    return nested
        try:
            return json.dumps(content, ensure_ascii=False)
        except Exception:
            return str(content)
    return str(content)


_SHELL_EXEC_TOOL_RE = re.compile(
    r"(?i)(?:^|[_./:-])(?:bash|sh|zsh|shell|exec|exec_command|run|run_command|command|terminal|cmd|apply_patch|patch)(?:$|[_./:-])"
)


def _is_shell_like_tool(tool_name: str) -> bool:
    name = (tool_name or "").strip()
    if not name:
        return True
    norm = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name)
    return bool(_SHELL_EXEC_TOOL_RE.search(name) or _SHELL_EXEC_TOOL_RE.search(norm))


def _detect_shell_error(output_text: str, tool_name: str = "") -> Tuple[bool, Optional[int]]:
    if not output_text or not _is_shell_like_tool(tool_name):
        return False, None
    s = output_text.strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
                for cand in (
                    obj.get("exit_code"),
                    obj.get("exitCode"),
                    obj.get("returncode"),
                    meta.get("exit_code"),
                    meta.get("exitCode"),
                ):
                    if isinstance(cand, int) and not isinstance(cand, bool):
                        return (cand != 0, cand if cand != 0 else None)
        except json.JSONDecodeError:
            pass
    matches = list(
        re.finditer(
            r'(?i)(?:"?(?:exit(?:ed)?(?:\s+with)?\s+code|exit_code|exitCode|returncode)"?)\s*[:=]?\s*(-?\d+)',
            output_text,
        )
    )
    if not matches:
        matches = list(re.finditer(r"(?m)^exit:\s*(-?\d+)\b", output_text))
    for m in reversed(matches):
        try:
            code = int(m.group(1))
            if code != 0:
                return True, code
        except ValueError:
            pass
    return False, None


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)).fetchone()
    return row is not None


def _table_columns(con: sqlite3.Connection, name: str) -> set[str]:
    try:
        return {str(r[1]) for r in con.execute(f'PRAGMA table_info("{name}")').fetchall() if len(r) > 1}
    except sqlite3.Error:
        return set()


def _as_dict(val: Any) -> Dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _finalize_turns(turns: List[CanonicalTurn], loss: LossAccounting) -> List[CanonicalTurn]:
    cleaned: List[CanonicalTurn] = []
    idx = 0
    for t in turns:
        if not t.text.strip() and not t.tool_calls and not t.is_compaction:
            continue
        for tc in t.tool_calls:
            if tc.status == "dangling":
                loss.dangling_tool_calls += 1
        idx += 1
        t.turn = idx
        cleaned.append(t)
    return cleaned


# ---------------------------------------------------------------------------
# 1. Claude Code Adapter (~/.claude/projects/**/*.jsonl)
# ---------------------------------------------------------------------------

def _claude_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")).expanduser()


def _is_claude_subagent_file(fp: pathlib.Path, projects_dir: pathlib.Path) -> bool:
    try:
        rel_parts = fp.relative_to(projects_dir).parts
    except ValueError:
        rel_parts = fp.parts
    return "subagents" in rel_parts


_CLAUDE_BOILERPLATE_BLOCK_RE = re.compile(
    r"<(pasted_content|system-reminder|local-command-caveat|command-name|command-message|command-args)(?:\s+[^>]*)?>[\s\S]*?</\1(?:\s+[^>]*)?>",
    re.I,
)


def _extract_claude_title(text: str) -> str:
    cleaned = _CLAUDE_BOILERPLATE_BLOCK_RE.sub("", text or "")
    for candidate in (cleaned, text or ""):
        for raw in candidate.splitlines():
            line = raw.strip()
            if line:
                return line[:140]
    return ""


def _discover_claude(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    projects_dir = _claude_root() / "projects"
    if not projects_dir.exists():
        return []
    out: List[SessionDescriptor] = []
    candidates = sorted(
        (p for p in projects_dir.rglob("*.jsonl") if not _is_claude_subagent_file(p, projects_dir)),
        key=_safe_mtime,
        reverse=True,
    )
    for fp in candidates[:250]:
        cwd = ""
        session_id = fp.stem
        title = ""
        has_custom_title = False
        updated = _file_mtime_iso(fp)
        lines_scanned = 0
        saw_valid = False
        for obj in iter_jsonl_safe(fp):
            saw_valid = True
            lines_scanned += 1
            t = obj.get("type")
            if obj.get("cwd") and not cwd:
                cwd = str(obj["cwd"])
            if obj.get("sessionId"):
                session_id = str(obj["sessionId"])
            if t == "custom-title" and obj.get("customTitle"):
                title = str(obj["customTitle"])
                has_custom_title = True
            elif t == "user" and not title:
                msg = _as_dict(obj.get("message"))
                txt = _flatten_text_blocks(msg.get("content"))
                extracted = _extract_claude_title(txt)
                if extracted:
                    title = extracted
            if cwd and has_custom_title:
                break
            if (cwd and title and lines_scanned >= 100) or lines_scanned >= 200:
                break
        if not saw_valid:
            continue
        # Tail-check the last 32 KiB for a later custom-title event if we stopped early
        if not has_custom_title:
            try:
                size = fp.stat().st_size
                if size > 0:
                    with fp.open("rb") as tfh:
                        if size > 32768:
                            tfh.seek(size - 32768)
                            tfh.readline()
                        for raw_line in tfh:
                            if b"custom-title" not in raw_line:
                                continue
                            try:
                                tobj = json.loads(raw_line.decode("utf-8", errors="replace"))
                            except json.JSONDecodeError:
                                continue
                            if isinstance(tobj, dict) and tobj.get("type") == "custom-title" and tobj.get("customTitle"):
                                title = str(tobj["customTitle"])
            except OSError:
                pass
        match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
        if not match_kind:
            continue
        out.append(SessionDescriptor(
            tool="claude", session_id=session_id, cwd=cwd, title=title or session_id,
            updated_at=updated, source_path=str(fp), match_kind=match_kind,
        ))
    return out


def _load_claude(
    session_ref: str,
    project: Optional[pathlib.Path],
    *,
    allow_outside_root: bool = False,
) -> Optional[CanonicalTranscript]:
    session_ref = (session_ref or "").strip()
    if not session_ref:
        return None
    fp = pathlib.Path(session_ref).expanduser()
    if fp.is_file():
        if not allow_outside_root and not _is_path_within(fp, _claude_root()):
            return None
    else:
        if not allow_outside_root and _looks_like_path_ref(session_ref):
            return None
        projects_dir = _claude_root() / "projects"
        all_jsonl = sorted(
            (p for p in projects_dir.rglob("*.jsonl") if not _is_claude_subagent_file(p, projects_dir)),
            key=_safe_mtime,
            reverse=True,
        ) if projects_dir.exists() else []
        matches = [p for p in all_jsonl if p.stem == session_ref or p.name == session_ref]
        if not matches:
            for cand in all_jsonl[:250]:
                idx = 0
                for obj in iter_jsonl_safe(cand):
                    if obj.get("sessionId") == session_ref:
                        matches.append(cand)
                        break
                    idx += 1
                    if idx >= 100:
                        break
                if matches:
                    break
        if not matches:
            return None
        fp = matches[0]

    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    pending_calls: Dict[str, CanonicalToolCall] = {}
    cwd = ""
    session_id = fp.stem
    title = ""
    last_ts = _file_mtime_iso(fp)
    saw_claude = False

    for obj in iter_jsonl_safe(fp, loss):
        otype = obj.get("type", "")
        if (
            "sessionId" in obj
            or (otype == "custom-title" and "customTitle" in obj)
            or (otype in ("user", "assistant") and isinstance(obj.get("message"), dict))
            or (otype in ("system", "summary") and ("subtype" in obj or "summary" in obj or "parentUuid" in obj))
        ):
            saw_claude = True
        if obj.get("cwd") and not cwd:
            cwd = str(obj["cwd"])
        if obj.get("sessionId"):
            session_id = str(obj["sessionId"])
        ts = normalize_timestamp(obj.get("timestamp"))
        if ts:
            last_ts = ts
        if otype == "custom-title" and obj.get("customTitle"):
            title = str(obj["customTitle"])
        elif otype == "system" and "compact" in str(obj.get("subtype", "")).lower():
            turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source="claude", text="[compaction boundary]", is_compaction=True))
        elif otype == "user":
            msg = _as_dict(obj.get("message"))
            content = msg.get("content")
            if isinstance(content, list):
                user_texts: List[str] = []
                tool_result_blocks = [
                    blk for blk in content
                    if isinstance(blk, dict) and blk.get("type") == "tool_result"
                ]
                single_tool_result = len(tool_result_blocks) == 1
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "tool_result":
                        tid = str(blk.get("tool_use_id", ""))
                        tc = pending_calls.pop(tid, None)
                        tool_name = tc.name if tc is not None else ""
                        rc = _flatten_text_blocks(blk.get("content"), loss)
                        tur = obj.get("toolUseResult") if single_tool_result else None
                        is_err = bool(blk.get("is_error"))
                        err_from_txt, code = _detect_shell_error(rc, tool_name)
                        if isinstance(tur, dict):
                            if tur.get("is_error") or tur.get("interrupted"):
                                is_err = True
                            stderr_txt = str(tur.get("stderr") or "")
                            if stderr_txt:
                                err_s, code_s = _detect_shell_error(stderr_txt, tool_name)
                                if err_s:
                                    err_from_txt = True
                                    code = code if code is not None else code_s
                                if (is_err or err_from_txt) and not rc:
                                    rc = stderr_txt
                        elif isinstance(tur, str) and not rc:
                            rc = tur
                            err_t, code_t = _detect_shell_error(rc, tool_name)
                            if err_t:
                                err_from_txt = True
                                code = code if code is not None else code_t
                        if tc is not None:
                            if is_err or err_from_txt:
                                tc.status = "error"
                                tc.exit_code = code
                                tc.error_excerpt = _redact_excerpt(rc)
                            else:
                                tc.status = "ok"
                    elif btype in ("image", "image_url", "file", "attachment"):
                        loss.omitted_attachments += 1
                    elif btype in ("text", "input_text"):
                        if blk.get("text"):
                            user_texts.append(str(blk["text"]))
                joined = "\n".join(user_texts).strip()
                if joined:
                    if not title:
                        title = _extract_claude_title(joined) or joined.splitlines()[0][:140]
                    turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source="claude", text=joined))
            else:
                txt = _flatten_text_blocks(content, loss)
                if txt:
                    if not title:
                        title = _extract_claude_title(txt) or txt.splitlines()[0][:140]
                    turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source="claude", text=txt))
        elif otype == "assistant":
            msg = _as_dict(obj.get("message"))
            content = msg.get("content")
            tcalls: List[CanonicalToolCall] = []
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "tool_use":
                        tid = str(blk.get("id", ""))
                        tc = CanonicalToolCall(
                            id=tid,
                            name=str(blk.get("name", "")),
                            input_summary=_summarize_tool_input(blk.get("input")),
                            files=_extract_files_from_args(blk.get("input")),
                            status="dangling",
                        )
                        tcalls.append(tc)
                        if tid:
                            pending_calls[tid] = tc
            txt = _flatten_text_blocks(content, loss)
            turns.append(CanonicalTurn(turn=0, role="assistant", ts=ts, tool_source="claude", text=txt, tool_calls=tcalls))

    if not saw_claude:
        return None

    return CanonicalTranscript(
        tool="claude", session_id=session_id, cwd=cwd, source_path=str(fp),
        title=title or session_id, updated_at=last_ts,
        turns=_finalize_turns(turns, loss), loss=loss,
    )


# ---------------------------------------------------------------------------
# 2. Codex Adapter (~/.codex/sessions/**/*.jsonl)
# ---------------------------------------------------------------------------

def _codex_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()


_CODEX_BOILERPLATE_BLOCK_RE = re.compile(
    r"<(?:INSTRUCTIONS|environment_context|permissions instructions|collaboration_mode|skill|turn_aborted)>[\s\S]*?</(?:INSTRUCTIONS|environment_context|permissions instructions|collaboration_mode|skill|turn_aborted)>",
    re.I,
)


def _extract_codex_title(text: str) -> str:
    cleaned = _CODEX_BOILERPLATE_BLOCK_RE.sub("", text or "")
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("# AGENTS.md instructions"):
            continue
        return line[:140]
    return ""


def _discover_codex(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    sess_dir = _codex_root() / "sessions"
    if not sess_dir.exists():
        return []
    out: List[SessionDescriptor] = []
    candidates = sorted(sess_dir.rglob("*.jsonl"), key=_safe_mtime, reverse=True)
    for fp in candidates[:250]:
        cwd = ""
        session_id = fp.stem
        title = ""
        updated = _file_mtime_iso(fp)
        saw_valid = False
        lines_scanned = 0
        for obj in iter_jsonl_safe(fp):
            saw_valid = True
            lines_scanned += 1
            t = obj.get("type")
            pl = obj.get("payload") or {}
            if t == "session_meta" and isinstance(pl, dict):
                cwd = str(pl.get("cwd") or cwd)
                session_id = str(pl.get("id") or pl.get("session_id") or session_id)
            elif t == "response_item" and isinstance(pl, dict) and pl.get("type") == "message" and pl.get("role") == "user" and not title:
                txt = _flatten_text_blocks(pl.get("content"))
                if txt:
                    cand_title = _extract_codex_title(txt)
                    if cand_title:
                        title = cand_title
            if (cwd and title) or lines_scanned >= 200:
                break
        if not saw_valid:
            continue
        match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
        if not match_kind:
            continue
        out.append(SessionDescriptor(
            tool="codex", session_id=session_id, cwd=cwd, title=title or session_id,
            updated_at=updated, source_path=str(fp), match_kind=match_kind,
        ))
    return out


def _load_codex(
    session_ref: str,
    project: Optional[pathlib.Path],
    *,
    allow_outside_root: bool = False,
) -> Optional[CanonicalTranscript]:
    session_ref = (session_ref or "").strip()
    if not session_ref:
        return None
    fp = pathlib.Path(session_ref).expanduser()
    if fp.is_file():
        if not allow_outside_root and not _is_path_within(fp, _codex_root()):
            return None
    else:
        if not allow_outside_root and _looks_like_path_ref(session_ref):
            return None
        sess_dir = _codex_root() / "sessions"
        all_jsonl = sorted(sess_dir.rglob("*.jsonl"), key=_safe_mtime, reverse=True) if sess_dir.exists() else []
        matches = [
            p for p in all_jsonl
            if p.stem == session_ref or p.name == session_ref or p.stem.endswith("-" + session_ref)
        ]
        if not matches and all_jsonl:
            for cand in all_jsonl[:200]:
                idx = 0
                for obj in iter_jsonl_safe(cand):
                    pl = _as_dict(obj.get("payload"))
                    if obj.get("type") == "session_meta" and (pl.get("id") == session_ref or pl.get("session_id") == session_ref):
                        matches.append(cand)
                        break
                    idx += 1
                    if idx >= 100:
                        break
                if matches:
                    break
        if not matches:
            return None
        fp = matches[0]

    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    pending_calls: Dict[str, CanonicalToolCall] = {}
    cwd = ""
    session_id = fp.stem
    title = ""
    last_ts = _file_mtime_iso(fp)
    saw_codex = False

    for obj in iter_jsonl_safe(fp, loss):
        t = obj.get("type")
        if t in ("session_meta", "turn_context", "response_item", "event_msg", "compacted"):
            saw_codex = True
        pl = _as_dict(obj.get("payload"))
        ts = normalize_timestamp(obj.get("timestamp"))
        if ts:
            last_ts = ts
        if t == "session_meta":
            cwd = str(pl.get("cwd") or cwd)
            session_id = str(pl.get("id") or pl.get("session_id") or session_id)
        elif t == "event_msg":
            et = str(pl.get("type", ""))
            if et == "turn_aborted":
                loss.source_aborted = True
            elif "compact" in et.lower():
                turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source="codex", text="[compaction boundary]", is_compaction=True))
        elif t == "response_item":
            pt = pl.get("type")
            if pt == "message":
                role = str(pl.get("role", ""))
                if role in ("developer", "system"):
                    continue
                txt = _flatten_text_blocks(pl.get("content"), loss)
                if role == "user" and txt and not title:
                    cand_title = _extract_codex_title(txt)
                    if cand_title:
                        title = cand_title
                if role in ("user", "assistant") and txt:
                    turns.append(CanonicalTurn(turn=0, role=role, ts=ts, tool_source="codex", text=txt))
            elif pt == "reasoning":
                if pl.get("encrypted_content"):
                    loss.encrypted_reasoning_blocks += 1
                else:
                    loss.omitted_reasoning_blocks += 1
            elif pt in ("function_call", "custom_tool_call", "tool_search_call"):
                cid = str(pl.get("call_id", ""))
                args_raw = pl.get("arguments") if pl.get("arguments") is not None else pl.get("input")
                tname = str(pl.get("name") or ("tool_search" if pt == "tool_search_call" else ""))
                st_init = "ok" if (pt == "tool_search_call" and str(pl.get("status", "")).lower() == "completed") else "dangling"
                tc = CanonicalToolCall(
                    id=cid,
                    name=tname,
                    input_summary=_summarize_tool_input(args_raw),
                    files=_extract_files_from_args(args_raw),
                    status=st_init,
                )
                if cid and st_init == "dangling":
                    pending_calls[cid] = tc
                turns.append(CanonicalTurn(turn=0, role="assistant", ts=ts, tool_source="codex", text="", tool_calls=[tc]))
            elif pt in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
                cid = str(pl.get("call_id", ""))
                out_txt = _flatten_text_blocks(pl.get("output"), loss)
                tc = pending_calls.pop(cid, None)
                if tc is not None:
                    is_err, code = _detect_shell_error(out_txt, tc.name)
                    if is_err:
                        tc.status = "error"
                        tc.exit_code = code
                        tc.error_excerpt = _redact_excerpt(out_txt)
                    else:
                        tc.status = "ok"

    if not saw_codex:
        return None

    return CanonicalTranscript(
        tool="codex", session_id=session_id, cwd=cwd, source_path=str(fp),
        title=title or session_id, updated_at=last_ts,
        turns=_finalize_turns(turns, loss), loss=loss,
    )


# ---------------------------------------------------------------------------
# 3. Grok Adapter (~/.grok/sessions/)
# ---------------------------------------------------------------------------

def _grok_root() -> pathlib.Path:
    return pathlib.Path(os.environ.get("GROK_HOME", "~/.grok")).expanduser()


def _discover_grok(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    sess_root = _grok_root() / "sessions"
    if not sess_root.exists():
        return []
    out: List[SessionDescriptor] = []
    seen_ids: set[str] = set()
    db_path = sess_root / "session_search.sqlite"
    if db_path.exists():
        try:
            with sqlite_readonly(db_path) as con:
                if _table_exists(con, "session_docs"):
                    rows = con.execute(
                        "SELECT session_id, cwd, updated_at, title FROM session_docs ORDER BY updated_at DESC LIMIT 300"
                    ).fetchall()
                    for sid, cwd, updated_at, title in rows:
                        match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
                        if not match_kind:
                            continue
                        enc = urllib.parse.quote(str(cwd or ""), safe="")
                        sdir = sess_root / enc / str(sid)
                        src = str(sdir) if sdir.exists() else str(db_path)
                        resolved_title = str(title or "").strip()
                        if (not resolved_title or resolved_title == str(sid)) and sdir.exists():
                            sf = sdir / "summary.json"
                            if sf.exists():
                                try:
                                    so = _as_dict(json.loads(sf.read_text(encoding="utf-8", errors="replace")))
                                    resolved_title = str(so.get("session_summary") or so.get("title") or "").strip()[:140]
                                except Exception:
                                    pass
                        seen_ids.add(str(sid))
                        out.append(SessionDescriptor(
                            tool="grok", session_id=str(sid), cwd=str(cwd or ""),
                            title=resolved_title or str(sid), updated_at=normalize_timestamp(updated_at),
                            source_path=src, match_kind=match_kind,
                        ))
        except (sqlite3.Error, OSError):
            pass

    grok_marker_files: List[pathlib.Path] = []
    seen_sdirs: set[pathlib.Path] = set()
    for mf in sorted(
        [*sess_root.rglob("chat_history.jsonl"), *sess_root.rglob("updates.jsonl")],
        key=_safe_mtime,
        reverse=True,
    ):
        if mf.parent in seen_sdirs:
            continue
        seen_sdirs.add(mf.parent)
        grok_marker_files.append(mf)

    for ch in grok_marker_files[:150]:
        sdir = ch.parent
        sid = sdir.name
        if sid in seen_ids:
            continue
        cwd = ""
        pc = sdir / "prompt_context.json"
        if pc.exists():
            try:
                pc_obj = _as_dict(json.loads(pc.read_text(encoding="utf-8", errors="replace")))
                cwd = str(pc_obj.get("working_directory") or "")
            except Exception:
                pass
        if not cwd:
            cwd = urllib.parse.unquote(sdir.parent.name)
        match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
        if not match_kind:
            continue
        title = sid
        sf = sdir / "summary.json"
        updated = _file_mtime_iso(ch)
        if sf.exists():
            try:
                so = _as_dict(json.loads(sf.read_text(encoding="utf-8", errors="replace")))
                title = str(so.get("session_summary") or so.get("title") or sid)[:140]
                updated = normalize_timestamp(so.get("updated_at") or so.get("last_active_at")) or updated
            except Exception:
                pass
        seen_ids.add(sid)
        out.append(SessionDescriptor(
            tool="grok", session_id=sid, cwd=cwd, title=title,
            updated_at=updated, source_path=str(sdir), match_kind=match_kind,
        ))
    return out


def _load_grok(
    session_ref: str,
    project: Optional[pathlib.Path],
    *,
    allow_outside_root: bool = False,
) -> Optional[CanonicalTranscript]:
    session_ref = (session_ref or "").strip()
    if not session_ref:
        return None
    sess_root = _grok_root() / "sessions"
    sdir = pathlib.Path(session_ref).expanduser()
    if sdir.is_file():
        sdir = sdir.parent
    has_grok_files = sdir.is_dir() and any((sdir / fn).is_file() for fn in ("chat_history.jsonl", "updates.jsonl", "summary.json"))
    if has_grok_files:
        if not allow_outside_root and not _is_path_within(sdir, _grok_root()):
            return None
    else:
        if not allow_outside_root and _looks_like_path_ref(session_ref):
            return None
        matches: List[pathlib.Path] = []
        if sess_root.exists():
            for pat in ("chat_history.jsonl", "updates.jsonl", "summary.json"):
                matches = [p.parent for p in sess_root.rglob(pat) if p.parent.name == session_ref]
                if matches:
                    break
        if not matches:
            return None
        sdir = matches[0]

    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    sid = sdir.name
    cwd = urllib.parse.unquote(sdir.parent.name)
    pc = sdir / "prompt_context.json"
    if pc.exists():
        try:
            pc_obj = json.loads(pc.read_text(encoding="utf-8", errors="replace"))
            if isinstance(pc_obj, dict):
                cwd = str(pc_obj.get("working_directory") or cwd)
        except Exception:
            pass
    recap = ""
    ch = sdir / "chat_history.jsonl"
    up = sdir / "updates.jsonl"
    sf = sdir / "summary.json"
    updated = _file_mtime_iso(ch if ch.exists() else (up if up.exists() else (sf if sf.exists() else ch)))
    if sf.exists():
        try:
            so = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
            if isinstance(so, dict):
                recap = str(so.get("session_summary") or "")
                updated = normalize_timestamp(so.get("updated_at") or so.get("last_active_at")) or updated
        except Exception:
            pass

    title = ""
    pending_calls: Dict[str, CanonicalToolCall] = {}
    saw_grok = False
    for obj in (iter_jsonl_safe(ch, loss) if ch.exists() else ()):
        role = str(obj.get("role") or obj.get("type") or "")
        if role in ("user", "assistant", "tool", "tool_result", "reasoning", "system") or "encrypted_content" in obj:
            saw_grok = True
        ts = normalize_timestamp(obj.get("timestamp"))
        if obj.get("encrypted_content"):
            loss.encrypted_reasoning_blocks += 1
        elif role == "reasoning":
            loss.omitted_reasoning_blocks += 1
        if role == "reasoning" or (obj.get("encrypted_content") and role != "assistant" and not obj.get("content") and not obj.get("tool_calls")):
            continue
        if role == "system":
            continue
        txt = _flatten_text_blocks(obj.get("content"), loss)
        if role == "user" and txt:
            if not title:
                title = txt.splitlines()[0][:140]
            turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source="grok", text=txt))
        elif role == "assistant":
            tcalls: List[CanonicalToolCall] = []
            raw_calls = obj.get("tool_calls")
            for call in (raw_calls if isinstance(raw_calls, list) else []):
                if isinstance(call, dict):
                    cid = str(call.get("id", ""))
                    fn_obj = _as_dict(call.get("function"))
                    args_raw = call.get("arguments") if call.get("arguments") is not None else fn_obj.get("arguments")
                    tc = CanonicalToolCall(
                        id=cid,
                        name=str(call.get("name") or fn_obj.get("name") or ""),
                        input_summary=_summarize_tool_input(args_raw),
                        files=_extract_files_from_args(args_raw),
                        status="dangling",
                    )
                    tcalls.append(tc)
                    if cid:
                        pending_calls[cid] = tc
            turns.append(CanonicalTurn(turn=0, role="assistant", ts=ts, tool_source="grok", text=txt, tool_calls=tcalls))
        elif role in ("tool", "tool_result"):
            cid = str(obj.get("tool_call_id") or obj.get("id") or "")
            tc = pending_calls.pop(cid, None) if cid else None
            tname = tc.name if tc is not None else str(obj.get("name") or "")
            is_err_shell, code = _detect_shell_error(txt, tname)
            is_err = bool(obj.get("is_error")) or is_err_shell
            if tc is not None:
                if is_err:
                    tc.status = "error"
                    tc.exit_code = code
                    tc.error_excerpt = _redact_excerpt(txt)
                else:
                    tc.status = "ok"
            elif is_err:
                turns.append(CanonicalTurn(
                    turn=0, role="tool", ts=ts, tool_source="grok", text="",
                    tool_calls=[CanonicalToolCall(
                        id=cid,
                        name=str(obj.get("name", "tool")),
                        status="error",
                        exit_code=code,
                        error_excerpt=_redact_excerpt(txt),
                    )],
                ))

    def _chunk_text_raw(content_val: Any) -> str:
        if isinstance(content_val, str):
            return content_val
        if isinstance(content_val, dict):
            val = content_val.get("text")
            if isinstance(val, str):
                return val
            val = content_val.get("content")
            return val if isinstance(val, str) else ""
        if isinstance(content_val, list):
            return "".join(_chunk_text_raw(x) for x in content_val)
        return ""

    def _flush_grok_pending(ts_flush: str, mark_aborted: bool) -> bool:
        nonlocal title
        u_txt = "".join(pending_user_chunks).strip()
        a_txt = "".join(pending_agent_chunks).strip()
        recovered = False
        if u_txt and not any(t.role == "user" and t.text == u_txt for t in turns):
            if not title:
                title = u_txt.splitlines()[0][:140]
            turns.append(CanonicalTurn(turn=0, role="user", ts=ts_flush, tool_source="grok", text=u_txt))
            recovered = True
        if a_txt and not any(t.role == "assistant" and t.text == a_txt for t in turns):
            turns.append(CanonicalTurn(turn=0, role="assistant", ts=ts_flush, tool_source="grok", text=a_txt))
            recovered = True
        pending_user_chunks.clear()
        pending_agent_chunks.clear()
        if recovered and mark_aborted:
            loss.source_aborted = True
        return recovered

    # Inspect updates.jsonl for abrupt stop signals or unpersisted trailing turn chunks
    up = sdir / "updates.jsonl"
    if up.exists():
        pending_user_chunks: List[str] = []
        pending_agent_chunks: List[str] = []
        last_up_ts = updated
        for uobj in iter_jsonl_safe(up, loss):
            uts = normalize_timestamp(uobj.get("timestamp"))
            if uts:
                last_up_ts = uts
            params_obj = _as_dict(uobj.get("params"))
            upd = _as_dict(params_obj.get("update"))
            su = upd.get("sessionUpdate")
            if su:
                saw_grok = True
            if su == "user_message_chunk":
                t = _chunk_text_raw(upd.get("content"))
                if t:
                    pending_user_chunks.append(t)
            elif su == "agent_message_chunk":
                t = _chunk_text_raw(upd.get("content"))
                if t:
                    pending_agent_chunks.append(t)
            elif su == "turn_completed":
                sr = str(upd.get("stop_reason") or "").lower()
                aborted = sr in ("cancelled", "aborted", "error", "interrupted")
                if aborted:
                    loss.source_aborted = True
                if aborted and (pending_user_chunks or pending_agent_chunks):
                    if _flush_grok_pending(last_up_ts, True):
                        updated = last_up_ts or updated
                else:
                    pending_user_chunks.clear()
                    pending_agent_chunks.clear()
        if pending_user_chunks or pending_agent_chunks:
            if _flush_grok_pending(last_up_ts, True):
                updated = last_up_ts or updated

    if not saw_grok and not recap and not title:
        return None

    return CanonicalTranscript(
        tool="grok", session_id=sid, cwd=cwd, source_path=str(sdir),
        title=title or (recap[:120] if recap else sid), updated_at=updated,
        recap=recap, turns=_finalize_turns(turns, loss), loss=loss,
    )


# ---------------------------------------------------------------------------
# 4 & 5. Pi & OMP Shared Tree-JSONL Adapters (~/.pi/agent, ~/.omp/agent)
# ---------------------------------------------------------------------------

def _pi_agent_root() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("PI_HOME", "~/.pi")).expanduser()
    return base / "agent" if (base / "agent").exists() else base


def _omp_agent_root() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("OMP_HOME", "~/.omp")).expanduser()
    return base / "agent" if (base / "agent").exists() else base


def _discover_tree_jsonl(
    tool: str,
    sessions_dir: pathlib.Path,
    project: pathlib.Path,
    worktrees: Sequence[pathlib.Path],
    all_projects: bool,
) -> List[SessionDescriptor]:
    if not sessions_dir.exists():
        return []
    out: List[SessionDescriptor] = []
    candidates = sorted(
        (
            p for p in sessions_dir.rglob("*.jsonl")
            if not p.name.startswith("__") and p.name != "changes.jsonl"
        ),
        key=_safe_mtime,
        reverse=True,
    )
    for fp in candidates[:250]:
        cwd = ""
        sid = fp.stem
        title = ""
        has_explicit_title = False
        has_session_header = False
        updated = _file_mtime_iso(fp)
        lines_scanned = 0
        for obj in iter_jsonl_safe(fp):
            lines_scanned += 1
            t = obj.get("type")
            if t == "session":
                has_session_header = True
                cwd = str(obj.get("cwd") or cwd)
                sid = str(obj.get("id") or sid)
            elif t == "title" and obj.get("title"):
                title = str(obj["title"])
                has_explicit_title = True
            elif t == "message" and not title:
                msg = _as_dict(obj.get("message"))
                if msg.get("role") == "user":
                    txt = _flatten_text_blocks(msg.get("content"))
                    if txt:
                        title = txt.splitlines()[0][:140]
            if has_session_header and cwd and has_explicit_title:
                break
            if (has_session_header and cwd and title and lines_scanned >= 50) or lines_scanned >= 200:
                break
        if not has_session_header:
            continue
        if not has_explicit_title:
            try:
                size = fp.stat().st_size
                if size > 0:
                    with fp.open("rb") as tfh:
                        if size > 32768:
                            tfh.seek(size - 32768)
                            tfh.readline()
                        for raw_line in tfh:
                            if b'"title"' not in raw_line:
                                continue
                            try:
                                tobj = json.loads(raw_line.decode("utf-8", errors="replace"))
                            except json.JSONDecodeError:
                                continue
                            if isinstance(tobj, dict) and tobj.get("type") == "title" and tobj.get("title"):
                                title = str(tobj["title"])
                                has_explicit_title = True
            except OSError:
                pass
        match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
        if not match_kind:
            continue
        out.append(SessionDescriptor(
            tool=tool, session_id=sid, cwd=cwd, title=title or sid,
            updated_at=updated, source_path=str(fp), match_kind=match_kind,
            extra={"has_explicit_title": has_explicit_title},
        ))
    return out


def _load_tree_jsonl(
    tool: str,
    sessions_dir: pathlib.Path,
    session_ref: str,
    *,
    allow_outside_root: bool = False,
) -> Optional[CanonicalTranscript]:
    session_ref = (session_ref or "").strip()
    if not session_ref:
        return None
    fp = pathlib.Path(session_ref).expanduser()
    if fp.is_file():
        if not allow_outside_root and not _is_path_within(fp, sessions_dir.parent):
            return None
    else:
        if not allow_outside_root and _looks_like_path_ref(session_ref):
            return None
        all_jsonl = sorted(
            (
                p for p in sessions_dir.rglob("*.jsonl")
                if not p.name.startswith("__") and p.name != "changes.jsonl"
            ),
            key=_safe_mtime,
            reverse=True,
        ) if sessions_dir.exists() else []
        matches = [
            p for p in all_jsonl
            if p.stem == session_ref or p.name == session_ref or p.stem.endswith("_" + session_ref)
        ]
        if not matches and all_jsonl:
            for cand in all_jsonl[:200]:
                for idx, obj in enumerate(iter_jsonl_safe(cand)):
                    if obj.get("type") == "session" and obj.get("id") == session_ref:
                        matches.append(cand)
                        break
                    if idx >= 5:
                        break
                if matches:
                    break
        if not matches:
            return None
        fp = matches[0]

    loss = LossAccounting()
    cwd = ""
    sid = fp.stem
    title = ""
    has_explicit_title = False
    recap = ""
    last_ts = _file_mtime_iso(fp)
    saw_tree = False

    header_ids: set[str] = set()
    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    ordered_nodes: List[Dict[str, Any]] = []
    leaf_id: Optional[str] = None

    for obj in iter_jsonl_safe(fp, loss):
        t = obj.get("type")
        if (
            t == "session"
            or (t == "message" and isinstance(obj.get("message"), dict))
            or ("id" in obj and t in ("compaction", "branch_summary", "custom_message", "session_info", "model_change", "thinking_level_change"))
        ):
            saw_tree = True
        ts = normalize_timestamp(obj.get("timestamp") or obj.get("updatedAt"))
        if ts:
            last_ts = ts
        nid = obj.get("id")
        if t == "session":
            cwd = str(obj.get("cwd") or cwd)
            sid = str(obj.get("id") or sid)
            if isinstance(nid, str) and nid:
                header_ids.add(nid)
            continue
        if t == "title" and obj.get("title"):
            title = str(obj["title"])
            has_explicit_title = True
            if isinstance(nid, str) and nid:
                header_ids.add(nid)
            continue
        if isinstance(nid, str) and nid:
            nodes_by_id[nid] = obj
            if t in ("message", "compaction", "custom_message", "branch_summary"):
                leaf_id = nid
        ordered_nodes.append(obj)

    if not saw_tree:
        return None

    # Walk active branch back from leaf via parentId to prune abandoned branches
    if leaf_id and leaf_id in nodes_by_id:
        chain: List[Dict[str, Any]] = []
        seen: set[str] = set()
        cur: Optional[str] = leaf_id
        broken_parent = False
        cycle_detected = False
        while cur:
            if cur in header_ids:
                break
            if cur in seen:
                cycle_detected = True
                break
            if cur not in nodes_by_id:
                broken_parent = True
                break
            seen.add(cur)
            node = nodes_by_id[cur]
            chain.append(node)
            pid = node.get("parentId")
            cur = pid if isinstance(pid, str) and pid else None
        chain.reverse()
        if cycle_detected:
            loss.warnings.append(f"{tool} session tree cycle detected; fell back to linear record order")
            active_nodes = ordered_nodes
        elif broken_parent:
            loss.warnings.append(f"{tool} session tree has missing parentId; fell back to linear record order")
            active_nodes = ordered_nodes
        else:
            # Preserve original file order: appending id-less records AFTER the parent
            # chain moved them past the leaf they preceded, so the brief described a
            # causal order that never happened.
            chain_ids = {
                n.get("id") for n in chain
                if isinstance(n.get("id"), str) and n.get("id")
            }
            active_nodes = [
                n for n in ordered_nodes
                if not (isinstance(n.get("id"), str) and n.get("id")) or n.get("id") in chain_ids
            ]
    else:
        active_nodes = ordered_nodes

    turns: List[CanonicalTurn] = []
    pending_calls: Dict[str, CanonicalToolCall] = {}
    for obj in active_nodes:
        t = obj.get("type")
        ts = normalize_timestamp(obj.get("timestamp"))
        if t == "compaction":
            summary = str(obj.get("summary") or "").strip()
            if summary:
                recap = summary
            turns.append(CanonicalTurn(
                turn=0, role="system", ts=ts, tool_source=tool,
                text=summary or "[compaction boundary]", is_compaction=True,
            ))
        elif t == "branch_summary":
            summary = str(obj.get("summary") or "").strip()
            if summary:
                turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source=tool, text=f"[branch summary] {summary}", item_type="branch_summary"))
        elif t == "custom_message":
            msg = _as_dict(obj.get("message"))
            txt = _flatten_text_blocks(obj.get("content") or msg.get("content"), loss)
            if txt.strip():
                custom_type = str(obj.get("customType") or "custom")
                turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source=tool, text=txt, item_type=f"custom:{custom_type}"))
        elif t == "message":
            msg = _as_dict(obj.get("message"))
            role = str(msg.get("role", ""))
            content = msg.get("content")
            if role == "user":
                txt = _flatten_text_blocks(content, loss)
                if txt and not title:
                    title = txt.splitlines()[0][:140]
                turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source=tool, text=txt))
            elif role == "assistant":
                tcalls: List[CanonicalToolCall] = []
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") in ("toolCall", "tool_use"):
                            cid = str(blk.get("id", ""))
                            args = blk.get("arguments") if blk.get("arguments") is not None else blk.get("input")
                            tc = CanonicalToolCall(
                                id=cid,
                                name=str(blk.get("name", "")),
                                input_summary=_summarize_tool_input(args),
                                files=_extract_files_from_args(args),
                                status="dangling",
                            )
                            tcalls.append(tc)
                            if cid:
                                pending_calls[cid] = tc
                txt = _flatten_text_blocks(content, loss)
                turns.append(CanonicalTurn(turn=0, role="assistant", ts=ts, tool_source=tool, text=txt, tool_calls=tcalls))
            elif role == "toolResult":
                cid = str(msg.get("toolCallId", ""))
                res_txt = _flatten_text_blocks(content, loss)
                is_err = bool(msg.get("isError"))
                tc = pending_calls.pop(cid, None)
                tname = tc.name if tc is not None else str(msg.get("toolName") or "")
                err_txt, code = _detect_shell_error(res_txt, tname)
                if tc is not None:
                    if is_err or err_txt:
                        tc.status = "error"
                        tc.exit_code = code
                        tc.error_excerpt = _redact_excerpt(res_txt)
                    else:
                        tc.status = "ok"

    return CanonicalTranscript(
        tool=tool, session_id=sid, cwd=cwd, source_path=str(fp),
        title=title or sid, updated_at=last_ts, recap=recap,
        turns=_finalize_turns(turns, loss), loss=loss,
        metadata={"has_explicit_title": has_explicit_title} if has_explicit_title else {},
    )


def _discover_pi(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    return _discover_tree_jsonl("pi", _pi_agent_root() / "sessions", project, worktrees, all_projects)


def _load_pi(session_ref: str, project: Optional[pathlib.Path], *, allow_outside_root: bool = False) -> Optional[CanonicalTranscript]:
    return _load_tree_jsonl("pi", _pi_agent_root() / "sessions", session_ref, allow_outside_root=allow_outside_root)


def _discover_omp(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    found = _discover_tree_jsonl("omp", _omp_agent_root() / "sessions", project, worktrees, all_projects)
    hdb = _omp_agent_root() / "history.db"
    if found and hdb.exists() and any(not s.extra.get("has_explicit_title") for s in found):
        try:
            with sqlite_readonly(hdb) as con:
                if _table_exists(con, "session_titles"):
                    title_map = {
                        str(sid): str(t)
                        for sid, t in con.execute(
                            "SELECT session_id, title FROM session_titles ORDER BY updated_at ASC"
                        ).fetchall()
                        if t
                    }
                    for s in found:
                        if not s.extra.get("has_explicit_title") and s.session_id in title_map:
                            s.title = title_map[s.session_id][:140]
        except (sqlite3.Error, OSError):
            pass
    return found


def _load_omp(session_ref: str, project: Optional[pathlib.Path], *, allow_outside_root: bool = False) -> Optional[CanonicalTranscript]:
    tr = _load_tree_jsonl("omp", _omp_agent_root() / "sessions", session_ref, allow_outside_root=allow_outside_root)
    if tr is None:
        return None
    hdb = _omp_agent_root() / "history.db"
    if hdb.exists():
        try:
            with sqlite_readonly(hdb) as con:
                if _table_exists(con, "session_recaps"):
                    row = con.execute(
                        "SELECT recap FROM session_recaps WHERE session_id = ? ORDER BY created_at DESC LIMIT 1",
                        (tr.session_id,),
                    ).fetchone()
                    if row and row[0]:
                        tr.recap = str(row[0])
                if _table_exists(con, "session_titles") and not tr.metadata.get("has_explicit_title"):
                    row = con.execute(
                        "SELECT title FROM session_titles WHERE session_id = ? ORDER BY updated_at DESC LIMIT 1",
                        (tr.session_id,),
                    ).fetchone()
                    if row and row[0]:
                        tr.title = str(row[0])
        except (sqlite3.Error, OSError):
            pass
    return tr


# ---------------------------------------------------------------------------
# 6. Antigravity Adapter (~/.gemini/antigravity-cli/conversation_summaries.db)
# ---------------------------------------------------------------------------

def _antigravity_roots() -> List[pathlib.Path]:
    if "ANTIGRAVITY_HOME" in os.environ:
        return [pathlib.Path(os.environ["ANTIGRAVITY_HOME"]).expanduser()]
    cli_root = pathlib.Path("~/.gemini/antigravity-cli").expanduser()
    ide_root = pathlib.Path("~/.gemini/antigravity").expanduser()
    roots: List[pathlib.Path] = []
    for cand in (cli_root, ide_root):
        if (cand / "conversation_summaries.db").exists() or (cand / "brain").is_dir():
            roots.append(cand)
    return roots or [cli_root]


def _antigravity_root() -> pathlib.Path:
    return _antigravity_roots()[0]


def _parse_ag_workspace_uris(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("["):
            try:
                arr = json.loads(s)
                if isinstance(arr, list):
                    return [str(x) for x in arr if x]
            except json.JSONDecodeError:
                pass
        return [s]
    return []


def _discover_antigravity(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    out: List[SessionDescriptor] = []
    seen_cids: set[str] = set()
    for root in _antigravity_roots():
        db_path = root / "conversation_summaries.db"
        if not db_path.exists():
            continue
        try:
            with sqlite_readonly(db_path) as con:
                if not _table_exists(con, "conversation_summaries"):
                    continue
                rows = con.execute(
                    "SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris "
                    "FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 300"
                ).fetchall()
                for cid, title, preview, steps, lmt, uris_raw in rows:
                    cid_s = str(cid)
                    if cid_s in seen_cids:
                        continue
                    uris = _parse_ag_workspace_uris(uris_raw)
                    matched_cwd = ""
                    match_kind: Optional[str] = "all" if all_projects else None
                    for u in uris:
                        mk = match_project_path(u, project, worktrees)
                        if mk:
                            match_kind = mk
                            matched_cwd = normalize_path(u) or u
                            break
                    if not matched_cwd and uris:
                        matched_cwd = normalize_path(uris[0]) or uris[0]
                    if not match_kind:
                        continue
                    seen_cids.add(cid_s)
                    out.append(SessionDescriptor(
                        tool="antigravity", session_id=cid_s, cwd=matched_cwd,
                        title=str(title or preview or cid_s)[:140],
                        updated_at=normalize_timestamp(lmt), source_path=str(db_path),
                        match_kind=match_kind, turn_count=int(steps) if steps is not None else None,
                    ))
        except (sqlite3.Error, OSError):
            continue
    return out


_AG_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", re.I)
_AG_TASK_DONE_RE = re.compile(r'Task id "([^"]+)" (finished|was canceled) with result:\s*([\s\S]*?)(?:\nLog:|$)')
_AG_TASK_RUN_RE = re.compile(r"task id:\s*([^\s\n]+)")


def _extract_ag_user_text(raw: str) -> str:
    txt = (raw or "").strip()
    m = _AG_USER_REQ_RE.search(txt)
    if m:
        return m.group(1).strip()
    return txt


def _parse_antigravity_brain_logs(
    brain_dir: pathlib.Path,
    loss: LossAccounting,
) -> Tuple[List[CanonicalTurn], str]:
    logs_dir = brain_dir / ".system_generated" / "logs"
    primary = logs_dir / "transcript.jsonl"
    log_files: List[pathlib.Path] = []
    if primary.is_file():
        log_files = [primary]
    else:
        chunks_dir = logs_dir / "chunks" / "transcript"
        if chunks_dir.is_dir():
            def _chunk_sort_key(p: pathlib.Path) -> Tuple[int, int, str]:
                m = re.search(r"(\d+)$", p.stem)
                return (0, int(m.group(1)), p.name) if m else (1, 0, p.name)
            log_files = sorted((p for p in chunks_dir.glob("*.jsonl") if p.is_file()), key=_chunk_sort_key)
    if not log_files:
        return [], ""

    turns: List[CanonicalTurn] = []
    pending_calls: List[CanonicalToolCall] = []
    bg_tasks: Dict[str, CanonicalToolCall] = {}

    for lf in log_files:
        for obj in iter_jsonl_safe(lf, loss):
            src = str(obj.get("source") or "").upper()
            otype = str(obj.get("type") or "").upper()
            status = str(obj.get("status") or "").upper()
            ts = normalize_timestamp(obj.get("created_at"))
            content = str(obj.get("content") or "")
            step_idx = obj.get("step_index", "")

            if src in ("USER_EXPLICIT", "USER") or otype in ("USER_INPUT", "USER_MESSAGE"):
                utext = _extract_ag_user_text(content)
                if utext:
                    turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source="antigravity", text=utext))
                continue

            if otype == "CHECKPOINT" and src == "SYSTEM":
                if "compaction" in content.lower():
                    turns.append(CanonicalTurn(
                        turn=0, role="system", ts=ts, tool_source="antigravity",
                        text="[compaction boundary]", is_compaction=True,
                    ))
                continue

            if otype == "ERROR_MESSAGE":
                loss.source_aborted = True
                err_msg = content or str(obj.get("error") or "")
                if err_msg.strip():
                    turns.append(CanonicalTurn(
                        turn=0, role="system", ts=ts, tool_source="antigravity",
                        text=f"[error] {err_msg}".strip(), item_type="error",
                    ))
                continue

            if otype == "PLANNER_RESPONSE":
                if obj.get("thinking"):
                    loss.omitted_reasoning_blocks += 1
                err_obj = obj.get("error")
                if status == "ERROR" or err_obj:
                    loss.source_aborted = True
                    if not content.strip() and err_obj:
                        content = f"[error] {err_obj}"
                tcalls: List[CanonicalToolCall] = []
                raw_tcs = obj.get("tool_calls") or []
                if isinstance(raw_tcs, list):
                    for idx, tc_raw in enumerate(raw_tcs):
                        if not isinstance(tc_raw, dict):
                            continue
                        tname = str(tc_raw.get("name") or "")
                        raw_args = tc_raw.get("args")
                        if isinstance(raw_args, dict):
                            raw_args = _unwrap_json_scalar_dict(raw_args)
                        tc = CanonicalToolCall(
                            id=f"ag-{step_idx}-{idx}",
                            name=tname,
                            input_summary=_summarize_tool_input(raw_args),
                            files=_extract_files_from_args(raw_args),
                            status="dangling",
                        )
                        tcalls.append(tc)
                        pending_calls.append(tc)
                turns.append(CanonicalTurn(
                    turn=0, role="assistant", ts=ts, tool_source="antigravity",
                    text=content.strip(), tool_calls=tcalls,
                ))
                continue

            if otype == "GENERIC" and pending_calls:
                if status == "PENDING" and not content.strip():
                    continue
                target_idx = 0
                raw_hint = str(obj.get("call_id") or obj.get("tool_name") or obj.get("tool") or "").strip()
                if raw_hint:
                    for idx_p, cand_p in enumerate(pending_calls):
                        if cand_p.id == raw_hint or cand_p.name == raw_hint:
                            target_idx = idx_p
                            break
                tc = pending_calls.pop(target_idx)
                if status == "RUNNING":
                    m_bg = _AG_TASK_RUN_RE.search(content)
                    if m_bg:
                        bg_tasks[m_bg.group(1)] = tc
                    else:
                        tc.status = "dangling"
                        loss.source_aborted = True
                    continue
                is_err, code = _detect_shell_error(content, tc.name)
                if status in ("ERROR", "FAILED", "CANCELLED"):
                    is_err = True
                if is_err:
                    tc.status = "error"
                    tc.exit_code = code
                    tc.error_excerpt = _redact_excerpt(content)
                else:
                    tc.status = "ok"
                continue

            if otype == "SYSTEM_MESSAGE" and bg_tasks:
                m_done = _AG_TASK_DONE_RE.search(content)
                if m_done and m_done.group(1) in bg_tasks:
                    tc = bg_tasks.pop(m_done.group(1))
                    verb = m_done.group(2)
                    body = m_done.group(3) or content
                    is_err, code = _detect_shell_error(body, tc.name)
                    if verb == "was canceled" or is_err:
                        tc.status = "error"
                        tc.exit_code = code
                        tc.error_excerpt = _redact_excerpt(body)
                    else:
                        tc.status = "ok"

    return turns, str(log_files[0])


def _safe_antigravity_brain_dir(root: pathlib.Path, session_ref: str) -> Optional[pathlib.Path]:
    """Return resolved `<root>/brain/<session_ref>` only if it stays strictly inside `<root>/brain`."""
    if not session_ref:
        return None
    if pathlib.Path(session_ref).is_absolute() or pathlib.PurePosixPath(session_ref).is_absolute():
        return None
    try:
        brain_root = (root / "brain").resolve()
        candidate = (brain_root / session_ref).resolve()
    except OSError:
        return None
    if candidate == brain_root or not candidate.is_relative_to(brain_root):
        return None
    return candidate


def _collect_antigravity_brain_artifacts(brain_dir: pathlib.Path) -> Tuple[List[str], List[Dict[str, str]]]:
    if not brain_dir.exists() or not brain_dir.is_dir():
        return [], []
    try:
        resolved_root = brain_dir.resolve()
    except OSError:
        return [], []
    brain_files: List[str] = []
    for p in sorted(brain_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        try:
            rp = p.resolve()
        except OSError:
            continue
        if not rp.is_relative_to(resolved_root):
            continue
        brain_files.append(str(p.relative_to(brain_dir)))
        if len(brain_files) >= 50:
            break
    artifacts: List[Dict[str, str]] = []
    for md_path in sorted(brain_dir.glob("*.md"))[:15]:
        if not md_path.is_file():
            continue
        try:
            if not md_path.resolve().is_relative_to(resolved_root):
                continue
        except OSError:
            continue
        summary = ""
        meta_path = md_path.with_name(md_path.name + ".metadata.json")
        if meta_path.is_file():
            try:
                if meta_path.resolve().is_relative_to(resolved_root):
                    m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(m_obj, dict) and isinstance(m_obj.get("summary"), str):
                        summary = m_obj["summary"].strip()
            except Exception:
                pass
        if not summary:
            try:
                lines = [ln.strip() for ln in md_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                summary = " | ".join(lines[:3])
            except OSError:
                summary = ""
        artifacts.append({
            "file": md_path.name,
            "summary": redact_unbounded(summary)[:300],
        })
    return brain_files, artifacts


def _load_antigravity(session_ref: str, project: Optional[pathlib.Path]) -> Optional[CanonicalTranscript]:
    session_ref = (session_ref or "").strip()
    if not session_ref:
        return None
    for root in _antigravity_roots():
        db_path = root / "conversation_summaries.db"
        safe_brain = _safe_antigravity_brain_dir(root, session_ref)
        brain_dir = safe_brain if safe_brain is not None else (root / "brain" / "__invalid_traversal__")
        loss = LossAccounting()
        turns: List[CanonicalTurn] = []
        fts_turns: List[CanonicalTurn] = []
        cwd = ""
        title = session_ref
        updated = ""
        recap = ""
        found_in_db = False

        if db_path.exists():
            try:
                with sqlite_readonly(db_path) as con:
                    if _table_exists(con, "conversation_summaries"):
                        meta = con.execute(
                            "SELECT conversation_id, title, preview, last_modified_time, workspace_uris, raw_summary "
                            "FROM conversation_summaries WHERE conversation_id = ?",
                            (session_ref,),
                        ).fetchone()
                        if meta:
                            found_in_db = True
                            cid, title_v, preview, lmt, uris_raw, raw_summary = meta
                            uris = _parse_ag_workspace_uris(uris_raw)
                            cwd = normalize_path(uris[0]) or "" if uris else ""
                            title = str(title_v or preview or cid)
                            updated = normalize_timestamp(lmt)
                            if isinstance(raw_summary, (bytes, bytearray, memoryview)):
                                recap = str(preview or "")
                            else:
                                recap = str(raw_summary or preview or "")
                            if _table_exists(con, "conversations_fts"):
                                try:
                                    chunks = con.execute(
                                        "SELECT chunk_index, user_body, agent_body FROM conversations_fts WHERE conversation_id = ? ORDER BY CAST(chunk_index AS INTEGER) ASC",
                                        (session_ref,),
                                    ).fetchall()
                                    for _, ub, ab in chunks:
                                        if ub and str(ub).strip():
                                            fts_turns.append(CanonicalTurn(turn=0, role="user", ts=updated, tool_source="antigravity", text=str(ub).strip()))
                                        if ab and str(ab).strip():
                                            fts_turns.append(CanonicalTurn(turn=0, role="assistant", ts=updated, tool_source="antigravity", text=str(ab).strip()))
                                except sqlite3.Error:
                                    pass
            except (sqlite3.Error, OSError) as exc:
                loss.warnings.append(f"antigravity db read error: {exc}")
                if not brain_dir.is_dir():
                    continue

        brain_turns, brain_log_path = _parse_antigravity_brain_logs(brain_dir, loss)
        if not found_in_db and not brain_turns:
            continue

        if brain_turns:
            turns = brain_turns
            if not updated:
                updated = brain_turns[-1].ts or _file_mtime_iso(pathlib.Path(brain_log_path))
            if not cwd and project is not None:
                cwd = str(pathlib.Path(project).expanduser().resolve())
            source_path = brain_log_path
        else:
            turns = fts_turns
            source_path = str(db_path)
            if not turns:
                loss.warnings.append("no FTS transcript chunks available in conversation_summaries.db; recovered summary/preview and brain artifacts only")

        brain_files, brain_artifacts = _collect_antigravity_brain_artifacts(brain_dir)
        meta_out: Dict[str, Any] = {}
        if brain_files:
            meta_out["brain_files"] = brain_files
        if brain_artifacts:
            meta_out["brain_artifacts"] = brain_artifacts

        return CanonicalTranscript(
            tool="antigravity", session_id=session_ref, cwd=cwd, source_path=source_path,
            title=title, updated_at=updated, recap=recap,
            turns=_finalize_turns(turns, loss), loss=loss,
            metadata=meta_out,
        )
    return None


# ---------------------------------------------------------------------------
# 7. OpenCode Adapter (~/.local/share/opencode/opencode.db)
# ---------------------------------------------------------------------------

def _opencode_db() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("OPENCODE_DATA_HOME", "~/.local/share/opencode")).expanduser()
    return base if base.is_file() else base / "opencode.db"


def _opencode_session_select(con: sqlite3.Connection, tbl: str) -> str:
    cols = _table_columns(con, tbl)
    dir_col = "directory" if "directory" in cols else "NULL"
    path_col = "path" if "path" in cols else "NULL"
    title_col = "title" if "title" in cols else "NULL"
    upd_col = "time_updated" if "time_updated" in cols else ("time_created" if "time_created" in cols else "0")
    return f'SELECT id, {dir_col}, {path_col}, {title_col}, {upd_col} FROM "{tbl}"'


def _discover_opencode(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    db_path = _opencode_db()
    if not db_path.exists():
        return []
    out: List[SessionDescriptor] = []
    seen: set[str] = set()
    try:
        with sqlite_readonly(db_path) as con:
            for tbl in ("session_v2", "session"):
                if not _table_exists(con, tbl):
                    continue
                cols = _table_columns(con, tbl)
                if "id" not in cols:
                    continue
                order_col = "time_updated" if "time_updated" in cols else ("time_created" if "time_created" in cols else "rowid")
                rows = con.execute(
                    f"{_opencode_session_select(con, tbl)} ORDER BY {order_col} DESC LIMIT 300"
                ).fetchall()
                for sid, directory, path_col, title, t_upd in rows:
                    if str(sid) in seen:
                        continue
                    cwd = str(directory or path_col or "")
                    match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
                    if not match_kind:
                        continue
                    seen.add(str(sid))
                    out.append(SessionDescriptor(
                        tool="opencode", session_id=str(sid), cwd=cwd,
                        title=str(title or sid)[:140], updated_at=normalize_timestamp(t_upd),
                        source_path=str(db_path), match_kind=match_kind,
                    ))
    except (sqlite3.Error, OSError):
        return []
    return out


def _load_opencode(session_ref: str, project: Optional[pathlib.Path]) -> Optional[CanonicalTranscript]:
    db_path = _opencode_db()
    if not db_path.exists():
        return None
    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    cwd = ""
    title = session_ref
    updated = ""
    todos: List[Dict[str, str]] = []
    try:
        with sqlite_readonly(db_path) as con:
            meta = None
            is_v2 = False
            if _table_exists(con, "session_v2") and "id" in _table_columns(con, "session_v2"):
                meta = con.execute(
                    f"{_opencode_session_select(con, 'session_v2')} WHERE id = ?",
                    (session_ref,),
                ).fetchone()
                if meta:
                    is_v2 = True
            if not meta and _table_exists(con, "session") and "id" in _table_columns(con, "session"):
                meta = con.execute(
                    f"{_opencode_session_select(con, 'session')} WHERE id = ?",
                    (session_ref,),
                ).fetchone()
            if not meta:
                return None
            sid, directory, path_col, title_v, t_upd = meta
            cwd = str(directory or path_col or "")
            title = str(title_v or sid)
            updated = normalize_timestamp(t_upd)

            if _table_exists(con, "todo"):
                try:
                    tcols = _table_columns(con, "todo")
                    order_todo = "ORDER BY position ASC" if "position" in tcols else ""
                    for t_content, t_status, t_prio in con.execute(
                        f"SELECT content, status, priority FROM todo WHERE session_id = ? {order_todo}",
                        (session_ref,),
                    ).fetchall():
                        if t_content:
                            todos.append({"content": str(t_content), "status": str(t_status or ""), "priority": str(t_prio or "")})
                except sqlite3.Error as exc:
                    loss.warnings.append(f"opencode todo query error: {exc}")

            if is_v2 and _table_exists(con, "session_message"):
                parts_by_msg: Dict[str, List[Tuple[str, str]]] = {}
                if _table_exists(con, "session_part"):
                    pcols = _table_columns(con, "session_part")
                    p_order = "ordinal ASC" if "ordinal" in pcols else "rowid ASC"
                    for mid, ptype, pdata in con.execute(
                        f"SELECT message_id, type, data FROM session_part WHERE session_id = ? ORDER BY {p_order}",
                        (session_ref,),
                    ).fetchall():
                        parts_by_msg.setdefault(str(mid), []).append((str(ptype or ""), str(pdata or "")))
                mcols = _table_columns(con, "session_message")
                m_order = "seq ASC, time_created ASC" if "seq" in mcols else "time_created ASC"
                for mid, mtype, t_cr, mdata in con.execute(
                    f"SELECT id, type, time_created, data FROM session_message WHERE session_id = ? ORDER BY {m_order}",
                    (session_ref,),
                ).fetchall():
                    ts = normalize_timestamp(t_cr)
                    try:
                        raw_obj = json.loads(mdata) if mdata else {}
                    except json.JSONDecodeError:
                        loss.skipped_lines += 1
                        continue
                    obj = _as_dict(raw_obj)
                    if mtype == "user":
                        txt = str(obj.get("text") or _flatten_text_blocks(obj.get("content"), loss))
                        if not txt:
                            user_parts = []
                            for ptype, pdata in parts_by_msg.get(str(mid), []):
                                try:
                                    pobj = _as_dict(json.loads(pdata) if pdata else {})
                                except json.JSONDecodeError:
                                    loss.skipped_lines += 1
                                    continue
                                if ptype == "text" and pobj.get("text"):
                                    user_parts.append(str(pobj["text"]))
                            txt = "\n".join(user_parts).strip()
                        turns.append(CanonicalTurn(turn=0, role="user", ts=ts, tool_source="opencode", text=txt))
                    elif mtype == "assistant":
                        txt_parts: List[str] = []
                        if obj.get("content"):
                            txt_parts.append(_flatten_text_blocks(obj.get("content"), loss))
                        if obj.get("error"):
                            loss.source_aborted = True
                            err_obj = _as_dict(obj.get("error"))
                            err_msg = str(err_obj.get("message") or obj.get("error") or "").strip()
                            if err_msg:
                                txt_parts.append(f"[error] {redact_unbounded(err_msg)}")
                        tcalls: List[CanonicalToolCall] = []
                        for ptype, pdata in parts_by_msg.get(str(mid), []):
                            try:
                                pobj = _as_dict(json.loads(pdata) if pdata else {})
                            except json.JSONDecodeError:
                                loss.skipped_lines += 1
                                continue
                            if ptype == "reasoning":
                                loss.omitted_reasoning_blocks += 1
                            elif ptype == "text" and pobj.get("text"):
                                txt_parts.append(str(pobj["text"]))
                            elif ptype == "tool":
                                st = _as_dict(pobj.get("state"))
                                status_raw = str(st.get("status", "ok")).lower()
                                err = str(st.get("error") or "")
                                tname = str(pobj.get("tool") or pobj.get("name") or "tool")
                                content_txt = _flatten_text_blocks(st.get("output") or st.get("content"), loss)
                                err_shell, code_shell = _detect_shell_error(content_txt, tname)
                                inp = st.get("input") if st.get("input") is not None else pobj.get("input")
                                is_dangling = status_raw in ("pending", "running", "in_progress")
                                is_err = status_raw in ("error", "failed") or bool(err) or (not is_dangling and err_shell)
                                tc_status = "error" if is_err else ("dangling" if is_dangling else "ok")
                                err_excerpt = err or (content_txt if is_err else "")
                                tcalls.append(CanonicalToolCall(
                                    id=str(pobj.get("callID") or pobj.get("id") or ""),
                                    name=tname,
                                    input_summary=_summarize_tool_input(inp),
                                    files=_extract_files_from_args(inp),
                                    status=tc_status,
                                    exit_code=code_shell if is_err else None,
                                    error_excerpt=_redact_excerpt(err_excerpt),
                                ))
                        turns.append(CanonicalTurn(
                            turn=0, role="assistant", ts=ts, tool_source="opencode",
                            text="\n".join(x for x in txt_parts if x).strip(),
                            tool_calls=tcalls,
                        ))
                    elif mtype == "compaction":
                        turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source="opencode", text="[compaction boundary]", is_compaction=True))
            elif _table_exists(con, "message"):
                parts_by_msg = {}
                if _table_exists(con, "part"):
                    for mid, pdata in con.execute(
                        "SELECT message_id, data FROM part WHERE session_id = ? ORDER BY time_created ASC",
                        (session_ref,),
                    ).fetchall():
                        parts_by_msg.setdefault(str(mid), []).append(("", str(pdata or "")))
                for mid, t_cr, mdata in con.execute(
                    "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY time_created ASC",
                    (session_ref,),
                ).fetchall():
                    ts = normalize_timestamp(t_cr)
                    try:
                        raw_obj = json.loads(mdata) if mdata else {}
                    except json.JSONDecodeError:
                        loss.skipped_lines += 1
                        continue
                    obj = _as_dict(raw_obj)
                    role = str(obj.get("role", ""))
                    time_obj = _as_dict(obj.get("time"))
                    was_compacted = bool(time_obj.get("compacted") or obj.get("compacted"))
                    if role in ("user", "assistant"):
                        txt_parts = []
                        if obj.get("text"):
                            txt_parts.append(str(obj["text"]))
                        elif obj.get("content"):
                            txt_parts.append(_flatten_text_blocks(obj.get("content"), loss))
                        tcalls = []
                        saw_part_compaction = False
                        for _, pdata in parts_by_msg.get(str(mid), []):
                            try:
                                pobj = _as_dict(json.loads(pdata) if pdata else {})
                            except json.JSONDecodeError:
                                loss.skipped_lines += 1
                                continue
                            pt = pobj.get("type")
                            if pt in ("text", "input_text", "output_text"):
                                ptxt = pobj.get("text") or pobj.get("content")
                                if ptxt:
                                    txt_parts.append(_flatten_text_blocks(ptxt, loss))
                            elif pt == "reasoning":
                                loss.omitted_reasoning_blocks += 1
                            elif pt == "compaction":
                                saw_part_compaction = True
                            elif pt == "tool":
                                st = _as_dict(pobj.get("state"))
                                status_raw = str(st.get("status", "")).lower()
                                err = str(st.get("error") or "")
                                tname = str(pobj.get("tool") or pobj.get("name") or "tool")
                                out_txt = _flatten_text_blocks(st.get("output") or st.get("content"), loss)
                                err_shell, code_shell = _detect_shell_error(out_txt, tname)
                                is_dangling = status_raw in ("pending", "running", "in_progress")
                                is_err = status_raw in ("error", "failed") or bool(err) or (not is_dangling and err_shell)
                                tc_status = "error" if is_err else ("dangling" if is_dangling else "ok")
                                err_excerpt = err or (out_txt if is_err else "")
                                tcalls.append(CanonicalToolCall(
                                    id=str(pobj.get("callID") or pobj.get("id") or ""),
                                    name=tname,
                                    input_summary=_summarize_tool_input(st.get("input")),
                                    files=_extract_files_from_args(st.get("input")),
                                    status=tc_status,
                                    exit_code=code_shell if is_err else None,
                                    error_excerpt=_redact_excerpt(err_excerpt),
                                ))
                        if role == "assistant" and obj.get("error"):
                            loss.source_aborted = True
                            err_obj = _as_dict(obj.get("error"))
                            err_msg = str(err_obj.get("message") or obj.get("error") or "").strip()
                            if err_msg:
                                txt_parts.append(f"[error] {redact_unbounded(err_msg)}")
                        turns.append(CanonicalTurn(
                            turn=0, role=role, ts=ts, tool_source="opencode",
                            text="\n".join(x for x in txt_parts if x).strip(), tool_calls=tcalls,
                        ))
                        if saw_part_compaction or was_compacted:
                            turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source="opencode", text="[compaction boundary]", is_compaction=True))
                    elif was_compacted:
                        turns.append(CanonicalTurn(turn=0, role="system", ts=ts, tool_source="opencode", text="[compaction boundary]", is_compaction=True))
    except (sqlite3.Error, OSError) as exc:
        loss.warnings.append(f"opencode db read error: {exc}")
        return None

    return CanonicalTranscript(
        tool="opencode", session_id=session_ref, cwd=cwd, source_path=str(db_path),
        title=title, updated_at=updated, turns=_finalize_turns(turns, loss), loss=loss,
        metadata={"todos": todos} if todos else {},
    )


# ---------------------------------------------------------------------------
# 8. Alma Adapter (~/Library/Application Support/alma/chat_threads.db)
# ---------------------------------------------------------------------------

def _alma_db() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("ALMA_DATA_DIR", "~/Library/Application Support/alma")).expanduser()
    return base if base.is_file() else base / "chat_threads.db"


def _discover_alma(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    db_path = _alma_db()
    if not db_path.exists():
        return []
    out: List[SessionDescriptor] = []
    try:
        with sqlite_readonly(db_path) as con:
            if not (_table_exists(con, "chat_threads") and _table_exists(con, "workspaces")):
                return []
            rows = con.execute(
                "SELECT t.id, t.title, t.updated_at, w.path "
                "FROM chat_threads t LEFT JOIN workspaces w ON t.workspace_id = w.id "
                "ORDER BY t.updated_at DESC LIMIT 300"
            ).fetchall()
            for tid, title, upd, wpath in rows:
                cwd = str(wpath or "")
                match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
                if not match_kind:
                    continue
                out.append(SessionDescriptor(
                    tool="alma", session_id=str(tid), cwd=cwd,
                    title=str(title or tid)[:140], updated_at=normalize_timestamp(upd),
                    source_path=str(db_path), match_kind=match_kind,
                ))
    except (sqlite3.Error, OSError):
        return []
    return out


def _load_alma(session_ref: str, project: Optional[pathlib.Path]) -> Optional[CanonicalTranscript]:
    db_path = _alma_db()
    if not db_path.exists():
        return None
    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    cwd = ""
    title = session_ref
    updated = ""
    recap = ""
    try:
        with sqlite_readonly(db_path) as con:
            if not _table_exists(con, "chat_threads"):
                return None
            if _table_exists(con, "workspaces"):
                row = con.execute(
                    "SELECT t.id, t.title, t.updated_at, w.path "
                    "FROM chat_threads t LEFT JOIN workspaces w ON t.workspace_id = w.id "
                    "WHERE t.id = ?",
                    (session_ref,),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT id, title, updated_at, NULL FROM chat_threads WHERE id = ?",
                    (session_ref,),
                ).fetchone()
            if not row:
                return None
            tid, title_v, upd, wpath = row
            cwd = str(wpath or "")
            title = str(title_v or tid)
            updated = normalize_timestamp(upd)

            if _table_exists(con, "thread_briefs"):
                try:
                    br = con.execute("SELECT brief FROM thread_briefs WHERE thread_id = ? ORDER BY updated_at DESC LIMIT 1", (session_ref,)).fetchone()
                    if br and br[0]:
                        recap = str(br[0])
                except sqlite3.Error as exc:
                    loss.warnings.append(f"alma brief query error: {exc}")

            agent_handoffs: List[Dict[str, Any]] = []
            if _table_exists(con, "agent_handoffs") and _table_exists(con, "agent_missions"):
                try:
                    for hid_a, hst, hpkt in con.execute(
                        "SELECT h.id, h.status, h.packet FROM agent_handoffs h "
                        "JOIN agent_missions m ON h.mission_id = m.id "
                        "WHERE m.thread_id = ? ORDER BY h.created_at DESC LIMIT 10",
                        (session_ref,),
                    ).fetchall():
                        pkt_obj: Any = hpkt
                        if isinstance(hpkt, str):
                            try:
                                pkt_obj = json.loads(hpkt)
                            except json.JSONDecodeError:
                                loss.skipped_lines += 1
                        agent_handoffs.append({"id": str(hid_a), "status": str(hst or ""), "packet": pkt_obj})
                except sqlite3.Error as exc:
                    loss.warnings.append(f"alma handoffs query error: {exc}")

            if _table_exists(con, "chat_messages"):
                for mstr, ts_raw in con.execute(
                    "SELECT message, timestamp FROM chat_messages WHERE thread_id = ? ORDER BY timestamp ASC",
                    (session_ref,),
                ).fetchall():
                    ts = normalize_timestamp(ts_raw)
                    try:
                        raw_m = json.loads(mstr) if mstr else {}
                    except json.JSONDecodeError:
                        loss.skipped_lines += 1
                        continue
                    m = _as_dict(raw_m)
                    role = str(m.get("role", ""))
                    if role not in ("user", "assistant"):
                        continue
                    text_parts: List[str] = []
                    tcalls: List[CanonicalToolCall] = []
                    raw_parts = m.get("parts")
                    for pt in (raw_parts if isinstance(raw_parts, list) else []):
                        if not isinstance(pt, dict):
                            continue
                        ptype = str(pt.get("type", ""))
                        if ptype == "text" and pt.get("text"):
                            text_parts.append(str(pt["text"]))
                        elif ptype == "reasoning":
                            loss.omitted_reasoning_blocks += 1
                        elif ptype.startswith("tool-"):
                            tname = ptype[len("tool-"):]
                            inp = pt.get("input")
                            out_val = pt.get("output")
                            err_text = str(pt.get("errorText") or pt.get("error") or "").strip()
                            state = str(pt.get("state", "")).lower()
                            out_str = json.dumps(out_val, ensure_ascii=False) if isinstance(out_val, (dict, list)) else str(out_val or "")
                            is_dangling = state in ("input-streaming", "input-available", "pending", "running", "call")
                            is_err = "error" in state or bool(err_text)
                            code = None
                            if isinstance(out_val, dict):
                                ec = out_val.get("exitCode") if "exitCode" in out_val else out_val.get("exit_code")
                                if isinstance(ec, int) and not isinstance(ec, bool) and ec != 0:
                                    is_err = True
                                    code = ec
                                if out_val.get("error"):
                                    is_err = True
                            if not is_err and not is_dangling:
                                is_err, code = _detect_shell_error(out_str, tname)
                            tc_status = "error" if is_err else ("dangling" if is_dangling else "ok")
                            err_body = err_text if err_text and err_text not in out_str else out_str
                            if err_text and out_str and err_text not in out_str:
                                err_body = f"{err_text}\n{out_str}"
                            tcalls.append(CanonicalToolCall(
                                id=str(pt.get("toolCallId", "")),
                                name=tname,
                                input_summary=_summarize_tool_input(inp),
                                files=_extract_files_from_args(inp),
                                status=tc_status,
                                exit_code=code,
                                error_excerpt=_redact_excerpt(err_body) if is_err else "",
                            ))
                    turns.append(CanonicalTurn(
                        turn=0, role=role, ts=ts, tool_source="alma",
                        text="\n".join(text_parts).strip(), tool_calls=tcalls,
                    ))
    except (sqlite3.Error, OSError) as exc:
        loss.warnings.append(f"alma db read error: {exc}")
        return None

    return CanonicalTranscript(
        tool="alma", session_id=session_ref, cwd=cwd, source_path=str(db_path),
        title=title, updated_at=updated, recap=recap,
        turns=_finalize_turns(turns, loss), loss=loss,
        metadata={"agent_handoffs": agent_handoffs} if agent_handoffs else {},
    )


# ---------------------------------------------------------------------------
# 9. OpenBot Adapter (~/Library/Application Support/OpenBot/openbot.db)
# ---------------------------------------------------------------------------

def _openbot_db() -> pathlib.Path:
    base = pathlib.Path(os.environ.get("OPENBOT_DATA_DIR", "~/Library/Application Support/OpenBot")).expanduser()
    return base if base.is_file() else base / "openbot.db"


def _discover_openbot(project: pathlib.Path, worktrees: Sequence[pathlib.Path], all_projects: bool) -> List[SessionDescriptor]:
    db_path = _openbot_db()
    if not db_path.exists():
        return []
    out: List[SessionDescriptor] = []
    try:
        with sqlite_readonly(db_path) as con:
            if not _table_exists(con, "projection_threads"):
                return []
            agent_ws: Dict[str, str] = {}
            if _table_exists(con, "projection_agents"):
                for aid, ajson in con.execute("SELECT agent_id, agent_json FROM projection_agents").fetchall():
                    try:
                        ao = _as_dict(json.loads(ajson) if ajson else {})
                        ws = ao.get("workspacePath") or ao.get("cwd") or ""
                        if ws:
                            agent_ws[str(aid)] = str(ws)
                    except json.JSONDecodeError:
                        pass
            rows = con.execute(
                "SELECT thread_id, agent_id, title, updated_at FROM projection_threads ORDER BY updated_at DESC LIMIT 300"
            ).fetchall()
            for tid, aid, title, upd in rows:
                cwd = agent_ws.get(str(aid), "")
                match_kind = "all" if all_projects else match_project_path(cwd, project, worktrees)
                if not match_kind:
                    continue
                out.append(SessionDescriptor(
                    tool="openbot", session_id=str(tid), cwd=cwd,
                    title=str(title or tid)[:140], updated_at=normalize_timestamp(upd),
                    source_path=str(db_path), match_kind=match_kind,
                    extra={"agent_id": str(aid or "")},
                ))
    except (sqlite3.Error, OSError):
        return []
    return out


def _load_openbot(session_ref: str, project: Optional[pathlib.Path]) -> Optional[CanonicalTranscript]:
    db_path = _openbot_db()
    if not db_path.exists():
        return None
    loss = LossAccounting()
    turns: List[CanonicalTurn] = []
    cwd = ""
    title = session_ref
    updated = ""
    provider_sessions: List[Dict[str, str]] = []
    try:
        with sqlite_readonly(db_path) as con:
            if not _table_exists(con, "projection_threads"):
                return None
            row = con.execute(
                "SELECT thread_id, agent_id, title, updated_at FROM projection_threads WHERE thread_id = ?",
                (session_ref,),
            ).fetchone()
            if not row:
                return None
            tid, aid, title_v, upd = row
            title = str(title_v or tid)
            updated = normalize_timestamp(upd)
            if aid and _table_exists(con, "projection_agents"):
                try:
                    arow = con.execute("SELECT agent_json FROM projection_agents WHERE agent_id = ?", (aid,)).fetchone()
                    if arow and arow[0]:
                        try:
                            ao = _as_dict(json.loads(arow[0]))
                            cwd = str(ao.get("workspacePath") or ao.get("cwd") or "")
                        except json.JSONDecodeError:
                            pass
                except sqlite3.Error:
                    pass
            if _table_exists(con, "projection_provider_sessions"):
                try:
                    for prov, ext_id, st in con.execute(
                        "SELECT provider, external_session_id, state FROM projection_provider_sessions WHERE thread_id = ?",
                        (session_ref,),
                    ).fetchall():
                        provider_sessions.append({"provider": str(prov or ""), "external_session_id": str(ext_id or ""), "state": str(st or "")})
                except sqlite3.Error:
                    pass
            if _table_exists(con, "projection_turns"):
                try:
                    for turn_id, t_status in con.execute(
                        "SELECT turn_id, status FROM projection_turns WHERE thread_id = ?",
                        (session_ref,),
                    ).fetchall():
                        st_l = str(t_status or "").lower()
                        if st_l in ("interrupted", "aborted", "failed", "error"):
                            loss.source_aborted = True
                except sqlite3.Error:
                    pass
            activities_count = 0
            if _table_exists(con, "projection_thread_activities"):
                try:
                    row_act = con.execute(
                        "SELECT COUNT(*) FROM projection_thread_activities WHERE thread_id = ?",
                        (session_ref,),
                    ).fetchone()
                    activities_count = int(row_act[0]) if row_act else 0
                except sqlite3.Error:
                    pass
            if _table_exists(con, "projection_thread_messages"):
                for mid, author, item_type, created_at, mjson in con.execute(
                    "SELECT message_id, author, item_type, created_at, message_json "
                    "FROM projection_thread_messages WHERE thread_id = ? ORDER BY created_at ASC, ordinal ASC",
                    (session_ref,),
                ).fetchall():
                    ts = normalize_timestamp(created_at)
                    if str(item_type or "") == "commentary" and ":thought" in str(mid or ""):
                        loss.omitted_reasoning_blocks += 1
                        continue
                    try:
                        mo = _as_dict(json.loads(mjson) if mjson else {})
                    except json.JSONDecodeError:
                        loss.skipped_lines += 1
                        continue
                    role = "user" if str(author) == "user" else ("assistant" if str(author) in ("assistant", "agent") else "system")
                    if role == "system":
                        continue
                    txt = str(mo.get("text") or _flatten_text_blocks(mo.get("content"), loss)).strip()
                    if not txt:
                        continue
                    turns.append(CanonicalTurn(
                        turn=0, role=role, ts=ts, tool_source="openbot",
                        text=txt, item_type=str(item_type or ""),
                    ))
    except (sqlite3.Error, OSError) as exc:
        loss.warnings.append(f"openbot db read error: {exc}")
        return None

    meta_ob: Dict[str, Any] = {}
    if provider_sessions:
        meta_ob["provider_sessions"] = provider_sessions
    if activities_count:
        meta_ob["activities_count"] = activities_count

    return CanonicalTranscript(
        tool="openbot", session_id=session_ref, cwd=cwd, source_path=str(db_path),
        title=title, updated_at=updated, turns=_finalize_turns(turns, loss), loss=loss,
        metadata=meta_ob,
    )


# ---------------------------------------------------------------------------
# Adapter Registry
# ---------------------------------------------------------------------------

ADAPTERS: Dict[str, Tuple[Callable[..., List[SessionDescriptor]], Callable[..., Optional[CanonicalTranscript]]]] = {
    "claude": (_discover_claude, _load_claude),
    "codex": (_discover_codex, _load_codex),
    "antigravity": (_discover_antigravity, _load_antigravity),
    "opencode": (_discover_opencode, _load_opencode),
    "alma": (_discover_alma, _load_alma),
    "openbot": (_discover_openbot, _load_openbot),
    "grok": (_discover_grok, _load_grok),
    "pi": (_discover_pi, _load_pi),
    "omp": (_discover_omp, _load_omp),
}
assert set(ADAPTERS.keys()) == set(SUPPORTED_TOOLS), "Adapter registry must cover all SUPPORTED_TOOLS"


_BOOTSTRAP_RESUME_RE = re.compile(r"^(?:/baton-resume\b|baton\s+resume\b)", re.I)
_WRITE_TOOL_NAMES = frozenset({
    "write_file", "edit_file", "write", "edit", "multiedit", "apply_patch", "notebookedit",
    "write_to_file", "replace_file_content", "multi_replace_file_content",
})


def is_bootstrap_resume_session(
    desc: SessionDescriptor,
    project_root: Optional[pathlib.Path] = None,
) -> bool:
    """Return True if a local session appears to be a newly-opened /baton-resume shell without real task edits."""
    title_s = (desc.title or "").strip()
    title_low = title_s.casefold()
    title_looks_bootstrap = (
        bool(_BOOTSTRAP_RESUME_RE.match(title_s))
        or title_low.startswith("baton resume")
        or not title_s
        or title_s == desc.session_id
    )
    if desc.turn_count is not None and desc.turn_count > 120:
        return False
    if not title_looks_bootstrap and (desc.turn_count is None or desc.turn_count > 20):
        return False
    ref = desc.session_id
    sp = pathlib.Path(desc.source_path) if desc.source_path else None
    if sp is not None and sp.suffix not in (".db", ".sqlite") and sp.exists():
        ref = str(sp)
    try:
        tr = load_transcript(desc.tool, ref, project_root)
    except Exception:
        return title_looks_bootstrap
    if tr is None:
        return title_looks_bootstrap
    if any(tc.name.casefold() in _WRITE_TOOL_NAMES for t in tr.turns for tc in t.tool_calls):
        return False
    user_turns = [t.text.strip() for t in tr.turns if t.role == "user" and t.text.strip()]
    if not user_turns:
        return title_looks_bootstrap and (desc.turn_count is None or desc.turn_count <= 2)
    return len(user_turns) <= 2 and all(_BOOTSTRAP_RESUME_RE.match(u) for u in user_turns)


def discover_sessions(
    project_root: pathlib.Path,
    tools: Optional[Sequence[str]] = None,
    all_projects: bool = False,
    limit: int = 20,
    exclude_sessions: Sequence[str] = (),
) -> List[SessionDescriptor]:
    project_root = pathlib.Path(project_root).expanduser().resolve()
    worktrees = [] if all_projects else git_worktree_roots(project_root)
    selected = [canonical_tool_name(t) for t in tools] if tools else list(SUPPORTED_TOOLS)
    selected = [t for t in selected if t in ADAPTERS]
    excluded = {str(s).strip() for s in (exclude_sessions or ()) if str(s).strip()}

    found: List[SessionDescriptor] = []
    for tool in selected:
        discover_fn, _ = ADAPTERS[tool]
        try:
            for item in discover_fn(project_root, worktrees, all_projects):
                if excluded and item.session_id in excluded:
                    continue
                found.append(item)
        except Exception:
            continue

    found.sort(key=lambda s: (_MATCH_RANK.get(s.match_kind, 9), ""), reverse=False)
    # Primary: match rank asc; Secondary: updated_at desc
    found.sort(key=lambda s: s.updated_at or "", reverse=True)
    found.sort(key=lambda s: _MATCH_RANK.get(s.match_kind, 9))
    return found[: max(1, limit)]


def load_transcript(
    tool: str,
    session_ref: str,
    project_root: Optional[pathlib.Path] = None,
    *,
    allow_outside_root: bool = False,
) -> Optional[CanonicalTranscript]:
    canon = canonical_tool_name(tool)
    if canon not in ADAPTERS:
        raise ValueError(f"unsupported tool adapter: {tool}")
    _, load_fn = ADAPTERS[canon]
    if canon in ("claude", "codex", "grok", "pi", "omp"):
        return load_fn(session_ref, project_root, allow_outside_root=allow_outside_root)  # type: ignore[call-arg]
    return load_fn(session_ref, project_root)


# ---------------------------------------------------------------------------
# Distillation, Slicing, Serialization & On-Demand Query
# ---------------------------------------------------------------------------

def slice_turns(
    turns: Sequence[CanonicalTurn],
    *,
    since_compact: bool = False,
    before_user: Optional[int] = None,
    last_n: Optional[int] = None,
) -> List[CanonicalTurn]:
    sliced = list(turns)
    if since_compact:
        last_comp_idx = -1
        for i, t in enumerate(sliced):
            if t.is_compaction:
                last_comp_idx = i
        if last_comp_idx >= 0:
            sliced = sliced[last_comp_idx + 1:]

    if before_user is not None:
        if before_user <= 0:
            return []
        user_seen = 0
        cut_idx = len(sliced)
        for i, t in enumerate(sliced):
            if t.role == "user":
                user_seen += 1
                if user_seen == before_user:
                    cut_idx = i
                    break
        sliced = sliced[:cut_idx]

    if last_n is not None:
        if last_n <= 0:
            return []
        sliced = sliced[-last_n:]

    return sliced


def distill_transcript(
    transcript: CanonicalTranscript,
    *,
    budget: str = "standard",
    since_compact: bool = False,
    before_user: Optional[int] = None,
    last_n: Optional[int] = None,
) -> Dict[str, Any]:
    if budget not in BUDGET_PRESETS:
        raise ValueError(f"unknown budget preset: {budget} (choose from {', '.join(BUDGET_PRESETS)})")
    cfg = BUDGET_PRESETS[budget]
    active = slice_turns(transcript.turns, since_compact=since_compact, before_user=before_user, last_n=last_n)

    user_spine: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []
    touched_files: List[str] = []
    seen_files: set[str] = set()
    loss_dict = transcript.loss.to_dict()

    for t in active:
        if t.role == "user" and t.text.strip():
            u_text = redact_unbounded(t.text)
            u_cap = cfg["max_user_turn_chars"]
            if budget != "full" and len(u_text) > u_cap:
                collapsed = _CLAUDE_BOILERPLATE_BLOCK_RE.sub(
                    "[…pasted/system block omitted in brief; use `baton transcript` for full turn]\n",
                    u_text,
                ).strip()
                if len(collapsed) > u_cap:
                    collapsed = collapsed[:u_cap] + f"\n…[truncated in brief; use `baton transcript <handoff_id> --user-only --turn {t.turn}` for full turn]"
                u_text = collapsed
            user_spine.append({
                "turn": t.turn,
                "ts": t.ts,
                "text": u_text,
            })
        for tc in t.tool_calls:
            for f in tc.files:
                # Redact here too: `tc.files` is raw, and this list is serialized into
                # the handoff bundle that gets handed to a different agent/account.
                f_red = redact_unbounded(f)
                if f_red not in seen_files:
                    seen_files.add(f_red)
                    touched_files.append(f_red)
            if tc.status in ("error", "dangling"):
                err_full = redact_unbounded(tc.error_excerpt)
                err_out = err_full
                if len(err_full) > cfg["max_failure_chars"]:
                    err_out = err_full[: cfg["max_failure_chars"]] + "\n…[truncated; use `baton transcript --failures` for full error]"
                    loss_dict["truncated_tool_outputs"] = int(loss_dict.get("truncated_tool_outputs", 0)) + 1
                failures.append({
                    "turn": t.turn,
                    "ts": t.ts,
                    "tool": tc.name,
                    "status": tc.status,
                    "input": redact_unbounded(tc.input_summary),
                    "exit_code": tc.exit_code,
                    "error": err_out,
                })

    tail_turns = active[-cfg["recent_turns"]:] if cfg["recent_turns"] > 0 else []
    recent_turns: List[Dict[str, Any]] = []
    for t in tail_turns:
        txt = redact_unbounded(t.text)
        truncated = False
        if len(txt) > cfg["max_turn_chars"]:
            txt = txt[: cfg["max_turn_chars"]] + "\n…[truncated in brief; use `baton transcript` for full turn]"
            truncated = True
        recent_turns.append({
            "turn": t.turn,
            "role": t.role,
            "ts": t.ts,
            "item_type": t.item_type,
            "text": txt,
            "truncated_in_brief": truncated,
            "tool_calls": [tc.to_dict() for tc in t.tool_calls],
        })

    return {
        "tool": transcript.tool,
        "session_id": transcript.session_id,
        "cwd": transcript.cwd,
        "title": redact_unbounded(transcript.title),
        "updated_at": transcript.updated_at,
        "source_path": transcript.source_path,
        "recap": redact_unbounded(transcript.recap),
        "total_turns": len(transcript.turns),
        "sliced_turns": len(active),
        "budget": budget,
        "user_spine": user_spine,
        "failures": failures,
        "touched_files": touched_files,
        "recent_turns": recent_turns,
        "loss_accounting": loss_dict,
        "metadata": _redact_value(transcript.metadata),
    }


def write_canonical_transcript_jsonl(transcript: CanonicalTranscript, dest: pathlib.Path) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}-", suffix=".tmp", dir=str(dest.parent))
    fd_owned = True
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_owned = False
            for t in transcript.turns:
                row = _scrub_surrogates(t.to_dict())
                fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                count += 1
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp):
            os.unlink(tmp)
    return count


def query_transcript(
    transcript_jsonl: pathlib.Path,
    *,
    search: Optional[str] = None,
    turn_range: Optional[Tuple[int, int]] = None,
    tail: Optional[int] = None,
    user_only: bool = False,
    failures_only: bool = False,
) -> List[Dict[str, Any]]:
    if not transcript_jsonl.exists():
        return []
    if tail is not None and tail <= 0:
        return []
    # Baton's own transcript.jsonl may legitimately contain very large single-turn outputs
    ring: Optional[deque[Dict[str, Any]]] = deque(maxlen=tail) if tail is not None else None
    result: List[Dict[str, Any]] = []
    needle = search.casefold() if search else None
    for row in iter_jsonl_safe(transcript_jsonl, max_line_bytes=None):
        try:
            tnum = int(row.get("turn", 0) or 0)
        except (TypeError, ValueError):
            tnum = 0
        if turn_range is not None:
            start, end = turn_range
            if tnum < start or tnum > end:
                continue
        if user_only and row.get("role") != "user":
            continue
        if failures_only:
            tcs = row.get("tool_calls") or []
            if not any(isinstance(tc, dict) and tc.get("status") in ("error", "dangling") for tc in tcs):
                continue
        if needle:
            hay = json.dumps(row, ensure_ascii=False).casefold()
            if needle not in hay:
                continue
        if ring is not None:
            ring.append(row)
        else:
            result.append(row)
    return list(ring) if ring is not None else result

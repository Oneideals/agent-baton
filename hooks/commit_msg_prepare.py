#!/usr/bin/env python3
"""Prepare commit message helper invoked by hooks/prepare-commit-msg (Python 3.9+ stdlib only)."""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
from collections import Counter
from typing import Any, Dict, List, NamedTuple, Optional, Tuple


EXEMPT_FIRST_LINE = re.compile(
    r"^(Merge\b|fixup!|squash!|wip(\([^)]+\))?:|checkpoint(\([^)]+\))?:|chore\(baton\):)",
    re.IGNORECASE,
)
HEADER_PREFIX_RE = re.compile(r"^([a-zA-Z]+)(?:\([^\)]+\))?(!)?:\s+\S")
HEADER_NO_SPACE_RE = re.compile(r"^([a-zA-Z]+(?:\([^\)]+\))?!?:)(\S.*)$")
KNOWN_TYPES = frozenset({
    "docs", "test", "tests", "chore", "style", "ci", "build", "refactor", "fix",
    "feat", "perf", "revert",
})
MAX_LISTED_FILES = 25
META_LINE_RE = re.compile(r"^\s*(Agent Tool|Session ID|Baton-Session):", re.IGNORECASE)
AGENT_COAUTHOR_RE = re.compile(
    r"^\s*Co-Authored-By:.*(claude|codex|antigravity|agy|alma|workbuddy|qoder|zcode|hunyuan|deepseek|copilot|gemini|cursor|智能体"
    r"|\bagent\b|\bbot\b|\bassistant\b|noreply@anthropic\.com|noreply@openai\.com)",
    re.IGNORECASE,
)
KNOWN_TRAILER_RE = re.compile(
    r"^(?:Signed-off-by|Co-Authored-By|Baton-Trace|Change-Id|Reviewed-by|Acked-by|Fixes|Closes|Refs):\s+\S",
    re.IGNORECASE,
)
SCISSORS_LINE_RE = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")
GIT_COMMENT_LINE_RE = re.compile(r"^#(?:\s|$)")
GIT_ANY_COMMENT_LINE_RE = re.compile(r"^#")
FIVE_SECTION_RE = re.compile(r"^\s*## [1-5]\.\s")
BATON_AUTO_BLOCK_HEADER_RE = re.compile(r"^(改动明细|改动文件)（.*）\s*[：:]\s*$")
BATON_SCOPE_SECTION_RE = re.compile(r"^改动范围（", re.MULTILINE)
BATON_META_PREFIXES = ("PROGRESS.md", ".agent-baton", ".agent-baton.md")

SCOPE_SKIP_DIRS = frozenset({"src", "app", "packages", "pkg", "cmd", "internal"})


def _is_baton_meta(path: str) -> bool:
    norm = path.strip().strip("/")
    return any(norm == m or norm.startswith(m + "/") for m in BATON_META_PREFIXES)


def _strip_ai_metadata(lines: List[str]) -> List[str]:
    return [ln for ln in lines if not META_LINE_RE.match(ln) and not AGENT_COAUTHOR_RE.match(ln)]


class _CleanupSpec(NamedTuple):
    mode: str  # legacy | strip | whitespace | verbatim | scissors
    comment_char: str = "#"
    scissors: bool = False
    editor_used: bool = False


def _coerce_cleanup_spec(comment_mode: Any) -> _CleanupSpec:
    if isinstance(comment_mode, _CleanupSpec):
        return comment_mode
    if comment_mode == "all":
        return _CleanupSpec("strip", "#", True)
    if comment_mode == "none":
        return _CleanupSpec("whitespace", "#", False)
    if comment_mode == "strip":
        return _CleanupSpec("strip", "#", False)
    if comment_mode == "whitespace":
        return _CleanupSpec("whitespace", "#", False)
    if comment_mode == "verbatim":
        return _CleanupSpec("verbatim", "#", False)
    if comment_mode == "scissors":
        return _CleanupSpec("scissors", "#", True)
    return _CleanupSpec("legacy", "#", True)


def _is_scissors_line(line: str, comment_char: str) -> bool:
    if not line.startswith(comment_char):
        return False
    rest = line[len(comment_char):]
    return bool(re.match(r"^\s*-+\s*>8\s*-+\s*$", rest))


def _split_scissors(raw_message: str, spec: Optional[_CleanupSpec] = None) -> Tuple[List[str], str]:
    """Split raw edit message into `(editable_lines, exact_scissors_tail)`.

    Only lines that Git will cut at (verbose / cleanup=scissors) are split off;
    for other cleanup modes a scissors-looking line is ordinary content.
    """
    cleanup = spec or _CleanupSpec("legacy", "#", True)
    lines = raw_message.splitlines(keepends=True)
    if cleanup.scissors:
        for idx, ln in enumerate(lines):
            if _is_scissors_line(ln.rstrip("\r\n"), cleanup.comment_char):
                editable = [x.rstrip("\r\n") for x in lines[:idx]]
                return editable, "".join(lines[idx:])
    return [x.rstrip("\r\n") for x in lines], ""


def _run_cached_diff(base_cmd: List[str], base_rev: Optional[str] = None) -> List[Tuple[str, str, int, int, bool]]:
    ns_args = [*base_cmd, "diff", "--cached", "--name-status", "-z"]
    nm_args = [*base_cmd, "diff", "--cached", "--numstat", "-z"]
    if base_rev:
        ns_args.append(base_rev)
        nm_args.append(base_rev)

    ns_res = subprocess.run(ns_args, capture_output=True, text=True, errors="replace", timeout=5)
    if ns_res.returncode != 0 or not ns_res.stdout:
        return []

    raw_ns = ns_res.stdout.split("\0")
    entries: List[Tuple[str, str]] = []
    i = 0
    while i < len(raw_ns):
        st = raw_ns[i]
        if not st:
            i += 1
            continue
        code = st[0].upper()
        if code in ("R", "C") and i + 2 < len(raw_ns):
            path = raw_ns[i + 2]
            i += 3
        elif i + 1 < len(raw_ns):
            path = raw_ns[i + 1]
            i += 2
        else:
            break
        entries.append((code, path))

    numstat: Dict[str, Tuple[int, int, bool]] = {}
    nm_res = subprocess.run(nm_args, capture_output=True, text=True, errors="replace", timeout=5)
    if nm_res.returncode == 0 and nm_res.stdout:
        parts = nm_res.stdout.split("\0")
        j = 0
        while j < len(parts):
            tok = parts[j]
            if not tok:
                j += 1
                continue
            m = re.match(r"^(\d+|-)\t(\d+|-)\t(.*)$", tok)
            if not m:
                j += 1
                continue
            ins_s, del_s, path_tail = m.group(1), m.group(2), m.group(3)
            is_bin = ins_s == "-" or del_s == "-"
            ins = 0 if is_bin else int(ins_s)
            dels = 0 if is_bin else int(del_s)
            if path_tail == "" and j + 2 < len(parts):
                target_path = parts[j + 2]
                j += 3
            else:
                target_path = path_tail
                j += 1
            numstat[target_path] = (ins, dels, is_bin)

    non_meta = [(st, p, *numstat.get(p, (0, 0, False))) for st, p in entries if not _is_baton_meta(p)]
    if non_meta:
        return non_meta
    return [(st, p, *numstat.get(p, (0, 0, False))) for st, p in entries]


def _is_comment_line(line: str, comment_mode: Any) -> bool:
    spec = _coerce_cleanup_spec(comment_mode)
    if spec.mode == "strip":
        return line.startswith(spec.comment_char)
    if spec.mode == "legacy":
        return bool(GIT_COMMENT_LINE_RE.match(line))
    # With an editor, Git writes its comment template for every cleanup mode.
    # Even when cleanup=whitespace/verbatim keeps those lines in the final
    # message, prepare must isolate them so template hints never become the
    # subject or user body.  Without an editor, comment-marker lines are real
    # message content and must be preserved as body.
    if spec.editor_used:
        return line.startswith(spec.comment_char)
    return False


def _process_argv(pid: int) -> List[str]:
    """Return the exact argv of `pid` (Linux /proc, macOS KERN_PROCARGS2)."""
    if pid <= 0:
        return []
    proc_cmdline = pathlib.Path(f"/proc/{pid}/cmdline")
    try:
        if proc_cmdline.is_file():
            raw = proc_cmdline.read_bytes()
            return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    except OSError:
        return []
    if sys.platform == "darwin":
        try:
            import ctypes
            import ctypes.util

            libc = ctypes.CDLL(
                ctypes.util.find_library("c") or "/usr/lib/libSystem.B.dylib",
                use_errno=True,
            )
            mib = (ctypes.c_int * 3)(1, 49, int(pid))  # CTL_KERN, KERN_PROCARGS2
            size = ctypes.c_size_t(0)
            if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
                return []
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
                return []
            raw = buf.raw[: size.value]
            argc = int.from_bytes(raw[:4], "little")
            rest = raw[4:]
            idx = rest.find(b"\0")
            if idx < 0:
                return []
            idx += 1
            while idx < len(rest) and rest[idx] == 0:
                idx += 1
            args: List[str] = []
            for _ in range(argc):
                end = rest.find(b"\0", idx)
                if end < 0:
                    end = len(rest)
                args.append(rest[idx:end].decode("utf-8", "replace"))
                idx = end + 1
            return args
        except Exception:
            return []
    return []


def _process_ppid(pid: int) -> int:
    """Return the parent pid of `pid`, or 0 when unavailable."""
    try:
        stat_text = pathlib.Path(f"/proc/{pid}/stat").read_text()
        after_comm = stat_text.rsplit(")", 1)[1].split()
        return int(after_comm[1])
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid="],
            capture_output=True, text=True, timeout=1,
        ).stdout.strip()
        parts = out.split()
        return int(parts[0]) if parts else 0
    except Exception:
        return 0


_GIT_GLOBAL_VALUE_OPTS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace",
    "--config-env", "--super-prefix", "--attr-source",
})
_GIT_GLOBAL_PREFIXES = (
    "--git-dir=", "--work-tree=", "--namespace=",
    "--config-env=", "--super-prefix=", "--attr-source=", "--exec-path=",
)


def _split_git_command(argv: List[str]) -> Tuple[str, List[str]]:
    args = argv[1:]
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            break
        if token in _GIT_GLOBAL_VALUE_OPTS:
            i += 2
            continue
        if token.startswith(_GIT_GLOBAL_PREFIXES):
            i += 1
            continue
        if token.startswith("-"):
            i += 1
            continue
        return token, args[i + 1:]
    return "", []


def _parse_git_invocation(argv: List[str]) -> Dict[str, Any]:
    command, args = _split_git_command(argv)
    info: Dict[str, Any] = {
        "command": command,
        "args": args,
        "amend": False,
        "verbose": False,
        "explicit_edit": None,
        "message_supplied": False,
        "cleanup": None,
    }
    i = 0
    while i < len(args):
        token = args[i]
        if token == "--":
            break
        if token in ("-e", "--edit"):
            info["explicit_edit"] = True
            i += 1
            continue
        if token == "--no-edit":
            info["explicit_edit"] = False
            i += 1
            continue
        if token in ("-v", "--verbose"):
            info["verbose"] = True
            i += 1
            continue
        if token == "--no-verbose":
            info["verbose"] = False
            i += 1
            continue
        if token == "--amend":
            info["amend"] = True
            i += 1
            continue
        if token == "--cleanup":
            if i + 1 < len(args):
                info["cleanup"] = args[i + 1]
                i += 2
            else:
                i += 1
            continue
        if token.startswith("--cleanup="):
            info["cleanup"] = token.split("=", 1)[1]
            i += 1
            continue
        name, eq, _value = token.partition("=")
        if eq and name in (
            "--message", "--file", "--reuse-message", "--reedit-message",
            "--fixup", "--squash",
        ):
            info["message_supplied"] = True
            if name == "--reedit-message":
                info["explicit_edit"] = True
            i += 1
            continue
        if token in (
            "-m", "--message", "-F", "--file", "-C", "--reuse-message",
            "-c", "--reedit-message", "--fixup", "--squash",
        ):
            info["message_supplied"] = True
            if token in ("-c", "--reedit-message"):
                info["explicit_edit"] = True
            i += 2 if i + 1 < len(args) else 1
            continue
        if token in (
            "-t", "--template", "--author", "--date", "--trailer",
            "--pathspec-from-file",
        ):
            i += 2 if i + 1 < len(args) else 1
            continue
        if eq and name in (
            "--template", "--author", "--date", "--trailer", "--pathspec-from-file",
        ):
            i += 1
            continue
        if token.startswith("--"):
            i += 1
            continue
        if token.startswith("-") and len(token) > 1:
            j = 1
            while j < len(token):
                ch = token[j]
                if ch in "mFCct":
                    rest = token[j + 1:]
                    if not rest and i + 1 < len(args):
                        i += 1
                    if ch in "mFC":
                        info["message_supplied"] = True
                    elif ch == "c":
                        info["message_supplied"] = True
                        info["explicit_edit"] = True
                    break
                if ch == "e":
                    info["explicit_edit"] = True
                elif ch == "v":
                    info["verbose"] = True
                elif ch == "S":
                    break
                j += 1
            i += 1
            continue
        i += 1
    return info


def _invoking_git_info() -> Optional[Dict[str, Any]]:
    try:
        pid = os.getppid()
        for _ in range(8):
            if pid <= 1:
                break
            argv = _process_argv(pid)
            if argv and os.path.basename(argv[0]) == "git":
                return _parse_git_invocation(argv)
            pid = _process_ppid(pid)
    except Exception:
        return None
    return None


def _store_config(values: Dict[str, str], key: str, value: str) -> None:
    lk = key.strip().lower()
    values[lk] = value
    if lk in ("core.commentchar", "core.commentstring"):
        # Both names map to Git's single effective comment string; last wins.
        values["core.comment"] = value


def _git_config_values(repo_dir: Optional[pathlib.Path] = None) -> Dict[str, str]:
    values: Dict[str, str] = {}
    git_base = ["git", "-C", str(repo_dir)] if repo_dir else ["git"]
    raw = os.environ.get("GIT_CONFIG_PARAMETERS")
    if raw:
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = []
        for token in tokens:
            if "=" in token:
                key, value = token.split("=", 1)
                _store_config(values, key, value)
    count_raw = os.environ.get("GIT_CONFIG_COUNT")
    if count_raw:
        try:
            count = int(count_raw)
        except ValueError:
            count = 0
        for idx in range(max(0, count)):
            key = os.environ.get(f"GIT_CONFIG_KEY_{idx}")
            value = os.environ.get(f"GIT_CONFIG_VALUE_{idx}")
            if key is not None and value is not None:
                _store_config(values, key, value)
    for key in ("commit.cleanup", "commit.verbose"):
        if key in values:
            continue
        try:
            result = subprocess.run(
                [*git_base, "config", "--get", key],
                capture_output=True, text=True, timeout=2,
            )
        except Exception:
            continue
        if result.returncode == 0 and result.stdout.strip() != "":
            values[key] = result.stdout.strip()
    if "core.comment" not in values:
        try:
            result = subprocess.run(
                [*git_base, "config", "--get-regexp", r"^core\.comment(string|char)$"],
                capture_output=True, text=True, timeout=2,
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    key, _, value = line.partition(" ")
                    if key:
                        _store_config(values, key, value.strip())
        except Exception:
            pass
    return values


def _config_truthy(raw: Optional[str]) -> bool:
    if raw is None:
        return False
    value = raw.strip().lower()
    if value in ("true", "yes", "on"):
        return True
    if value in ("false", "no", "off", ""):
        return False
    try:
        return int(value) > 0
    except ValueError:
        return False


def _comment_marker(raw: Optional[str], message: str = "") -> str:
    if not raw:
        return "#"
    value = raw.strip()
    if not value:
        return "#"
    if value.lower() != "auto":
        return value
    # Git selects the first candidate not starting any existing message line.
    template_marker = ""
    for line in message.splitlines():
        m = re.match(r"^([#;@!$%^&|:]+) (?:Please enter the commit message|With ')", line, re.I)
        if m:
            template_marker = m.group(1)
            break
    if template_marker:
        return template_marker
    for candidate in "#;@!$%^&|:":
        if not any(line.startswith(candidate) for line in message.splitlines()):
            return candidate
    return "#"


def _editor_used(info: Dict[str, Any]) -> bool:
    git_editor = os.environ.get("GIT_EDITOR")
    if git_editor is not None and git_editor.strip() not in ("", ":"):
        return True
    if info.get("explicit_edit") is True:
        return True
    if info.get("explicit_edit") is False:
        return False
    if git_editor is not None and git_editor.strip() == ":":
        return not bool(info.get("message_supplied"))
    return True


def _resolve_cleanup(raw: Optional[str], editor_used: bool) -> str:
    value = (raw or "").strip().lower()
    if value in ("strip", "whitespace", "verbatim", "scissors"):
        return value
    return "strip" if editor_used else "whitespace"


def _git_comment_mode(message: str = "", repo_dir: Optional[pathlib.Path] = None) -> _CleanupSpec:
    """Match Git's cleanup semantics for the invoking commit invocation."""
    info = _invoking_git_info()
    if info is None:
        editor = os.environ.get("GIT_EDITOR")
        if editor is None or not editor.strip():
            return _CleanupSpec("legacy", "#", True)
        if editor.strip() == ":":
            return _CleanupSpec("whitespace", "#", False)
        return _CleanupSpec("strip", "#", True)
    config = _git_config_values(repo_dir)
    comment_char = _comment_marker(config.get("core.comment"), message)
    editor_used = _editor_used(info)
    cleanup = _resolve_cleanup(info.get("cleanup") or config.get("commit.cleanup"), editor_used)
    verbose = bool(info.get("verbose")) or _config_truthy(config.get("commit.verbose"))
    # Git truncates at the scissors line for -v/commit.verbose, and for
    # --cleanup=scissors only when an editor/message-edit path runs; `-m`/`-F`
    # with cleanup=scissors keeps the message verbatim after whitespace cleanup.
    scissors = verbose or (cleanup == "scissors" and editor_used)
    return _CleanupSpec(cleanup, comment_char, scissors, editor_used)


def _parent_is_amend() -> bool:
    """True when the git process invoking this hook was given `--amend`.

    Git gives prepare-commit-msg no amend flag for `git commit --amend -m`
    (source is `message`, sha empty — identical to a plain `-m`), so walk the
    invoking process ancestry (hook wrapper sh -> git) and inspect git's argv.
    `BATON_AMEND=1` is honored as an override.
    """
    if os.environ.get("BATON_AMEND", "").strip() not in ("", "0"):
        return True
    info = _invoking_git_info()
    return bool(info and info.get("amend"))


def _collect_staged_diff(
    repo_dir: pathlib.Path, commit_source: str = "", commit_sha: str = ""
) -> List[Tuple[str, str, int, int, bool]]:
    """Return `[(status_code, path, ins, dels, is_binary), ...]` compatible with unborn HEAD & amend."""
    base_cmd = ["git", "-C", str(repo_dir), "-c", "core.quotepath=false"]
    is_amend = _parent_is_amend()
    rows: List[Tuple[str, str, int, int, bool]] = [] if is_amend else _run_cached_diff(base_cmd)
    if is_amend or (not rows and commit_source == "commit"):
        # `git commit --amend` (with or without extra staged files) diffs staged index against HEAD~1 / empty tree
        parent_res = subprocess.run(
            [*base_cmd, "rev-parse", "--verify", "HEAD~1"],
            capture_output=True, text=True, timeout=3,
        )
        if parent_res.returncode == 0 and parent_res.stdout.strip():
            rows = _run_cached_diff(base_cmd, "HEAD~1")
        else:
            head_res = subprocess.run(
                [*base_cmd, "rev-parse", "--verify", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            if head_res.returncode == 0:
                rows = _run_cached_diff(base_cmd, "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
    return rows


def _derive_scope(files: List[Tuple[str, str, int, int, bool]]) -> str:
    counts: Counter[str] = Counter()
    for _, path, _, _, _ in files:
        parts = pathlib.PurePosixPath(path).parts
        if len(parts) <= 1:
            counts["core"] += 1
        elif parts[0] in SCOPE_SKIP_DIRS and len(parts) > 2:
            counts[parts[1]] += 1
        else:
            counts[parts[0]] += 1
    if not counts:
        return "core"
    return counts.most_common(1)[0][0]


def _derive_type(subject: str, files: List[Tuple[str, str, int, int, bool]]) -> str:
    paths = [f[1] for f in files]
    if paths:
        if all(p.startswith("tests/") or pathlib.PurePosixPath(p).name.startswith("test_") for p in paths):
            return "test"
        if all(p.endswith(".md") or p.startswith("docs/") for p in paths):
            return "docs"
        if all(p.startswith(".github/") for p in paths):
            return "ci"
        if all(
            p in (".gitignore", ".dockerignore", "pytest.ini", "Makefile")
            or p.endswith((".toml", ".yaml", ".yml"))
            for p in paths
        ):
            return "chore"
    low = subject.lower()
    if any(k in low for k in ("fix", "bug", "repair", "修复", "修正", "解决", "报错", "异常", "补丁")):
        return "fix"
    if any(k in low for k in ("refactor", "cleanup", "重构", "简化", "整理")):
        return "refactor"
    if any(k in low for k in ("perf", "optimi", "性能", "加速", "优化")):
        return "perf"
    if any(k in low for k in ("revert", "回滚", "回退")):
        return "revert"
    if any(k in low for k in ("docs", "readme", "文档")):
        return "docs"
    if any(k in low for k in ("test", "单测", "测试")):
        return "test"
    if any(k in low for k in ("feat", "add", "support", "implement", "新增", "支持", "实现")):
        return "feat"
    if files and all(st == "A" for st, _, _, _, _ in files):
        return "feat"
    return "fix"


LEASE_HOURS = 4
_LEASE_TOOL_ALIASES = {
    "claude-code": "claude",
    "cc": "claude",
    "agy": "antigravity",
    "gemini": "antigravity",
    "oh-my-pi": "omp",
    "alam": "alma",
}


def _canon_lease_tool(tool: Any) -> str:
    raw = str(tool or "").strip().casefold()
    if not raw or raw == "any":
        return raw
    return _LEASE_TOOL_ALIASES.get(raw, raw)


def _parse_event_ts(value: Any) -> Optional[dt.datetime]:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None


def _active_lease_summary(repo_dir: pathlib.Path) -> str:
    """Fast local lookup of the active lease summary without invoking CLI subprocesses.

    Mirrors Store._lease_states/_active_from_events: private and malformed events
    are ignored, start reopens a session, heartbeat renews only when the canonical
    tool matches and preserves the start summary when blank, finish/abort closes
    only the matching tool, and open leases expire after LEASE_HOURS without
    heartbeat.
    """
    events_path = repo_dir / ".agent-baton" / "events.jsonl"
    if not events_path.is_file():
        return ""
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    active: Dict[str, Dict[str, Any]] = {}
    for raw in lines:
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("private") or "_malformed" in ev:
            continue
        sid = str(ev.get("session_id") or "")
        if not sid:
            continue
        kind = str(ev.get("kind") or "")
        state = active.get(sid)
        if kind == "start":
            active[sid] = ev
        elif kind == "heartbeat" and state is not None:
            if _canon_lease_tool(ev.get("tool")) == _canon_lease_tool(state.get("tool")):
                summary = ev.get("summary") or state.get("summary")
                active[sid] = dict(state, ts=ev.get("ts"), summary=summary)
        elif kind in ("finish", "abort") and state is not None:
            if _canon_lease_tool(ev.get("tool")) == _canon_lease_tool(state.get("tool")):
                active.pop(sid, None)
    if not active:
        return ""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=LEASE_HOURS)
    live: List[str] = []
    for lease in active.values():
        ts = _parse_event_ts(lease.get("ts", ""))
        if ts is not None and ts >= cutoff:
            summary = str(lease.get("summary") or "").strip()
            if summary:
                live.append(summary)
    return live[-1] if live else ""


def _strip_auto_file_blocks(lines: List[str]) -> Tuple[List[str], Optional[str]]:
    """Remove prior auto-generated `改动明细`/`改动文件` blocks and return `(clean_lines, prev_kind)`."""
    out: List[str] = []
    prev_kind: Optional[str] = None
    i = 0
    while i < len(lines):
        m = BATON_AUTO_BLOCK_HEADER_RE.match(lines[i].strip())
        if m:
            prev_kind = m.group(1)
            i += 1
            while i < len(lines):
                stripped = lines[i].strip()
                if (
                    stripped.startswith("- [")
                    or stripped == ""
                    or re.match(r"^- \.\.\. 等其余 \d+ 个文件$", stripped)
                ):
                    i += 1
                    continue
                break
            continue
        out.append(lines[i])
        i += 1
    while out and not out[-1].strip():
        out.pop()
    while out and not out[0].strip():
        out.pop(0)
    return out, prev_kind


def _format_staged_file_block(heading_kind: str, files: List[Tuple[str, str, int, int, bool]]) -> List[str]:
    total_ins = sum(f[2] for f in files)
    total_dels = sum(f[3] for f in files)
    out = [f"{heading_kind}（{len(files)} 个文件，+{total_ins} / -{total_dels} 行）："]
    for st, path, ins, dels, is_bin in files[:MAX_LISTED_FILES]:
        diff_str = "(bin)" if is_bin else f"+{ins} / -{dels}"
        out.append(f"- [{st}] `{path}` ({diff_str})")
    if len(files) > MAX_LISTED_FILES:
        out.append(f"- ... 等其余 {len(files) - MAX_LISTED_FILES} 个文件")
    return out


def _has_valid_conventional_prefix(subject: str) -> bool:
    m = HEADER_PREFIX_RE.match(subject)
    return bool(m and m.group(1).lower() in KNOWN_TYPES)


def prepare_message(
    raw_message: str,
    repo_dir: pathlib.Path,
    commit_source: str = "",
    commit_sha: str = "",
    comment_mode: Optional[str] = None,
) -> str:
    """Enrich commit message with conventional prefix, AI stripping, and staged diff details."""
    spec = _coerce_cleanup_spec(comment_mode)
    editable_lines, scissors_tail = _split_scissors(raw_message, spec)

    def _is_comment(ln: str) -> bool:
        return _is_comment_line(ln, spec)

    # An untouched editor template (only Git comment/hint lines) must be left
    # byte-for-byte alone rather than rewritten as if a hint were the subject.
    if not scissors_tail and editable_lines and not any(
        ln.strip() and not _is_comment(ln) for ln in editable_lines
    ):
        return raw_message

    # Separate trailing `# ...` git comment block (plus adjacent blank lines right above scissors)
    comment_start = len(editable_lines)
    while comment_start > 0:
        ln = editable_lines[comment_start - 1]
        if _is_comment(ln) or not ln.strip():
            comment_start -= 1
        else:
            break
    # Keep leading/blank lines cleanly separated; comments only belong in trailing block if any `#` exists
    trailing_comments = editable_lines[comment_start:]
    if not any(_is_comment(x) for x in trailing_comments):
        content_lines = editable_lines
        trailing_comments = []
    else:
        while trailing_comments and not trailing_comments[0].strip():
            trailing_comments.pop(0)
        content_lines = editable_lines[:comment_start]

    cleaned_content = _strip_ai_metadata(content_lines)
    non_comment = [ln for ln in cleaned_content if not _is_comment(ln)]

    first_non_empty_idx: Optional[int] = None
    for idx, ln in enumerate(non_comment):
        if ln.strip():
            first_non_empty_idx = idx
            break

    def _assemble(main_lines: List[str], comments: List[str]) -> str:
        parts = list(main_lines)
        if comments:
            if parts and parts[-1].strip():
                parts.append("")
            parts.extend(comments)
        res = "\n".join(parts)
        if parts:
            res += "\n"
        return res + scissors_tail

    if first_non_empty_idx is None:
        return _assemble(cleaned_content, trailing_comments)

    subject = non_comment[first_non_empty_idx].strip()
    if commit_source == "merge" or EXEMPT_FIRST_LINE.match(subject):
        # Trim redundant trailing blanks on cleaned content
        trimmed = list(non_comment)
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
        return _assemble(trimmed, trailing_comments)

    rest_lines = list(non_comment[first_non_empty_idx + 1 :])
    while rest_lines and not rest_lines[0].strip():
        rest_lines.pop(0)
    while rest_lines and not rest_lines[-1].strip():
        rest_lines.pop()

    # Extract trailing git trailers (`Co-Authored-By`, `Signed-off-by`, `Baton-Trace`, etc.)
    trailers: List[str] = []
    if rest_lines:
        idx = len(rest_lines) - 1
        collected: List[str] = []
        while idx >= 0:
            ln = rest_lines[idx]
            if not ln.strip():
                if collected:
                    break
                idx -= 1
                continue
            if KNOWN_TRAILER_RE.match(ln.strip()):
                collected.append(ln.strip())
                idx -= 1
                continue
            break
        if collected and (idx < 0 or not rest_lines[idx].strip()):
            trailers = list(reversed(collected))
            rest_lines = rest_lines[: idx + 1]
            while rest_lines and not rest_lines[-1].strip():
                rest_lines.pop()

    staged = _collect_staged_diff(repo_dir, commit_source=commit_source, commit_sha=commit_sha)
    if not _has_valid_conventional_prefix(subject):
        m_nospace = HEADER_NO_SPACE_RE.match(subject)
        if m_nospace and m_nospace.group(1).split("(", 1)[0].rstrip("!:").lower() in KNOWN_TYPES:
            subject = f"{m_nospace.group(1)} {m_nospace.group(2)}"
        else:
            inferred_type = _derive_type(subject, staged)
            inferred_scope = _derive_scope(staged)
            subject = f"{inferred_type}({inferred_scope}): {subject}"

    subject_desc = subject.split(":", 1)[1].strip() if _has_valid_conventional_prefix(subject) else subject

    body_without_auto, prev_kind = _strip_auto_file_blocks(rest_lines)
    non_space_chars = sum(len(re.findall(r"\S", ln)) for ln in body_without_auto)
    has_five_sections = any(FIVE_SECTION_RE.match(ln) for ln in body_without_auto)
    body_text_joined = "\n".join(body_without_auto)
    has_baton_scope = bool(BATON_SCOPE_SECTION_RE.search(body_text_joined))

    new_body: List[str] = list(body_without_auto)
    if staged:
        if non_space_chars < 8:
            motivation = _active_lease_summary(repo_dir) or subject_desc or "同步工作区改动"
            new_body = [f"变更动机：{motivation}"]
            new_body.append("")
            new_body.extend(_format_staged_file_block(prev_kind or "改动明细", staged))
        elif not has_five_sections and not has_baton_scope:
            heading_kind = prev_kind or "改动文件"
            if new_body and new_body[-1].strip():
                new_body.append("")
            new_body.extend(_format_staged_file_block(heading_kind, staged))
    elif non_space_chars < 8:
        motivation = _active_lease_summary(repo_dir) or subject_desc or "提交变更"
        if not new_body:
            new_body = [f"变更动机：{motivation}"]

    final_lines: List[str] = [subject]
    if new_body:
        final_lines.append("")
        final_lines.extend(new_body)
    if trailers:
        final_lines.append("")
        final_lines.extend(trailers)

    return _assemble(final_lines, trailing_comments)


def main(argv: Optional[List[str]] = None) -> int:
    if os.environ.get("BATON_SKIP_PREPARE_MSG", "").strip():
        return 0
    if os.environ.get("BATON_TEST", "").strip() and os.environ.get("BATON_FORCE_PREPARE_MSG", "").strip() != "1":
        return 0

    args = sys.argv[1:] if argv is None else argv
    if not args:
        return 0
    msg_path = pathlib.Path(args[0])
    commit_source = args[1] if len(args) > 1 else ""
    commit_sha = args[2] if len(args) > 2 else ""
    if not msg_path.is_file():
        return 0

    try:
        raw_bytes = msg_path.read_bytes()
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return 0
        repo_dir = pathlib.Path(os.getcwd())
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, errors="replace", timeout=2,
        )
        if res.returncode == 0 and res.stdout.strip():
            repo_dir = pathlib.Path(res.stdout.strip())
        updated = prepare_message(
            raw_text,
            repo_dir,
            commit_source=commit_source,
            commit_sha=commit_sha,
            comment_mode=_git_comment_mode(raw_text, repo_dir),
        )
        if updated != raw_text:
            msg_path.write_text(updated, encoding="utf-8")
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

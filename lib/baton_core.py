#!/usr/bin/env python3
"""Safe, Python 3.9-compatible core for cross-tool baton v2."""
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import uuid
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

SECRET_RE = re.compile(r"(?i)(sk-[A-Za-z0-9_-]{12,}|(?:api[_-]?key|token|password|secret|cookie)\s*[:=]\s*[^\s,;]+)")
MAX_FIELD = 4000
EVENT_KINDS = {"start", "heartbeat", "finish", "abort", "resolve", "workbench", "import", "memory", "checkpoint", "rollback", "handoff", "pickup"}
ISSUE_STATES = {"open", "resolved", "superseded"}
MEMORY_CATEGORIES = {"preference", "decision", "plan", "project", "progress", "lesson"}
MEMORY_STATES = {"active", "superseded"}
LEASE_HOURS = 4
# baton 自己写出的只读投影。它们不是项目的工作成果,不该被计入工作区变更 ——
# 否则投影会报告自己造成的变动,且 state 永远翻不回 clean。
# git 对未跟踪目录是整体折叠上报的(?? .agent-baton/),不会逐个列出里面的文件,
# 所以这里必须同时匹配目录形式与文件形式。
BATON_META_PATHS = ("PROGRESS.md", ".agent-baton", ".agent-baton.md")


def _is_baton_meta(path: str) -> bool:
    p = (path or "").rstrip("/")
    return any(p == m or p.startswith(m + "/") for m in BATON_META_PATHS)
CATEGORY_LABELS = {
    "preference": "偏好",
    "decision": "决策",
    "plan": "长期规划",
    "project": "项目事实",
    "progress": "最新进度",
    "lesson": "经验教训",
}

SENSITIVE_FILE_PATTERNS = [
    re.compile(r"(?i)(^|/)\.env(\.[^/]+)?$"),
    re.compile(r"(?i)(^|/)(secrets?|credentials?|private_key|id_rsa|id_ed25519|id_ecdsa)(\.[^/]+)?$"),
    re.compile(r"(?i)\.(pem|key|p12|pfx|keystore|jks)$"),
    re.compile(r"(?i)(^|/)(auth|tokens?|session)\.json$"),
    re.compile(r"(^|/)\.claude(/.*)?$"),
    re.compile(r"(^|/)\.cursor(/.*)?$"),
    re.compile(r"(^|/)\.trae(/.*)?$"),
    re.compile(r"(^|/)\.agent-baton/events\.jsonl$"),
    re.compile(r"(?i)(^|/)\.ds_store$"),
    re.compile(r"(?i)(^|/)thumbs\.db$"),
    re.compile(r"(^|/)__pycache__(/.*)?$"),
    re.compile(r"\.py[co]$"),
    re.compile(r"(^|/)node_modules(/.*)?$"),
    re.compile(r"(^|/)\.(venv|env)(/.*)?$"),
    re.compile(r"\.log$"),
    re.compile(r"\.(tmp|bak|swp)$"),
    re.compile(r"\.(sqlite3?|db)$"),
]

SENSITIVE_WHITELIST_PATTERNS = [
    re.compile(r"(?i)\.env\.(example|sample|template)$"),
    re.compile(r"(?i)example\.env$"),
    re.compile(r"(?i)template\.env$"),
]

DIFF_SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_-]{20,}"), "OpenAI/Anthropic/LLM API Key"),
    (re.compile(r"ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{50,}"), "GitHub Personal Access Token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS Access Key ID"),
    (re.compile(r"xox[baprs]-[0-9a-zA-Z]{10,}"), "Slack Token"),
    (re.compile(r"AIzaSy[A-Za-z0-9_-]{33}"), "Google API Key"),
    (re.compile(r"-----BEGIN (?:RSA|EC|OPENSSH|DSA|PGP)? ?PRIVATE KEY-----"), "Private Key Header"),
    (re.compile(r"(?i)(?:api_key|access_token|secret_key|private_token)\s*[:=]\s*['\"][A-Za-z0-9_\-\.]{16,}['\"]"), "Generic API Token Assignment"),
]


def parse_ts(value: str) -> Optional[dt.datetime]:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (AttributeError, TypeError, ValueError):
        return None


def validate_event(event: Dict[str, Any]) -> List[str]:
    problems = []
    kind = event.get("kind")
    if event.get("schema") != 2:
        problems.append("schema must be 2")
    if kind not in EVENT_KINDS:
        problems.append("invalid kind")
    if not isinstance(event.get("id"), str) or not event.get("id"):
        problems.append("missing id")
    if parse_ts(event.get("ts", "")) is None:
        problems.append("invalid timestamp")
    if not isinstance(event.get("tool"), str) or not event.get("tool"):
        problems.append("tool must be a non-empty string")
    if not isinstance(event.get("summary", ""), str):
        problems.append("summary must be a string")
    elif len(event.get("summary", "")) > MAX_FIELD:
        problems.append("summary too long")
    if not isinstance(event.get("private", False), bool):
        problems.append("private must be boolean")
    files = event.get("files", [])
    if not isinstance(files, list) or not all(isinstance(x, str) for x in files):
        problems.append("files must be a string list")
    issues = event.get("issues", [])
    if not isinstance(issues, list):
        problems.append("issues must be a list")
        issues = []
    for issue in issues:
        if not isinstance(issue, dict) or not isinstance(issue.get("id"), str) or not issue.get("id") or issue.get("status") not in ISSUE_STATES or not isinstance(issue.get("text", ""), str):
            problems.append("invalid issue")
    if kind in {"start", "heartbeat", "finish", "abort"} and not isinstance(event.get("session_id"), str):
        problems.append("session_id required")
    if kind == "memory":
        if not isinstance(event.get("memory_key"), str) or not event.get("memory_key"):
            problems.append("memory_key required")
        if event.get("category") not in MEMORY_CATEGORIES:
            problems.append("invalid memory category")
        if event.get("memory_status") not in MEMORY_STATES:
            problems.append("invalid memory status")
        if not isinstance(event.get("verified", False), bool):
            problems.append("verified must be boolean")
    return problems


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return SECRET_RE.sub("[REDACTED]", value)[:MAX_FIELD]
    if isinstance(value, list):
        return [redact(x) for x in value[:100]]
    if isinstance(value, dict):
        return {str(k): redact(v) for k, v in list(value.items())[:100]}
    return value


@contextlib.contextmanager
def locked(path: pathlib.Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield fh
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def atomic_write(path: pathlib.Path, text: str, mode: int = 0o600) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return path
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class ActiveLeaseError(RuntimeError):
    pass


class Store:
    def __init__(self, root: pathlib.Path):
        self.root = pathlib.Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.workbench_path = self.root / "workbench.jsonl"
        self.projects_path = self.root / "projects.json"
        self.overview_path = self.root / "views" / "overview.md"
        self.lock_path = self.root / ".lock"
        if not self.projects_path.exists():
            atomic_write(self.projects_path, "{}\n")

    def _event(self, data: Dict[str, Any]) -> Dict[str, Any]:
        event = dict(redact(data))
        event.setdefault("id", str(uuid.uuid4()))
        event.setdefault("ts", now_utc())
        event.setdefault("schema", 2)
        event.setdefault("private", False)
        return event

    def _append_unlocked(self, path: pathlib.Path, event: Dict[str, Any]) -> Dict[str, Any]:
        problems = validate_event(event)
        if problems:
            raise ValueError("invalid event: " + "; ".join(problems))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            os.chmod(path, 0o600)
            fh.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return event

    def _append(self, path: pathlib.Path, event: Dict[str, Any]) -> Dict[str, Any]:
        with locked(self.lock_path):
            return self._append_unlocked(path, event)

    def append_event(self, data: Dict[str, Any]) -> Dict[str, Any]:
        if data.get("kind") == "workbench":
            last = self.read_jsonl(self.workbench_path)
            if last:
                prev = last[-1]
                if (
                    prev.get("kind") == "workbench"
                    and prev.get("tool") == data.get("tool")
                    and prev.get("files") == data.get("files")
                    and prev.get("summary") == data.get("summary")
                ):
                    try:
                        prev_dt = dt.datetime.fromisoformat(prev["ts"].replace("Z", "+00:00"))
                        now_dt = dt.datetime.now(dt.timezone.utc)
                        if abs((now_dt - prev_dt).total_seconds()) < 5:
                            return prev
                    except Exception:
                        pass
        return self._append(self.workbench_path, self._event(data))

    def append_project_event(self, project: pathlib.Path, data: Dict[str, Any]) -> Dict[str, Any]:
        project = self.project_root(project)
        event = self._event(dict(data, project=str(project)))
        result = self._append(project / ".agent-baton" / "events.jsonl", event)
        try:
            self.write_project_view(project)
        except Exception as exc:
            result = dict(result, projection_error=str(exc))
        return result

    def render_progress_md(self, project: pathlib.Path, status: Optional[Dict[str, Any]] = None) -> str:
        project = self.project_root(project)
        if status is None:
            status = self.project_status(project)

        events = [e for e in self.read_jsonl(project / ".agent-baton" / "events.jsonl") if not e.get("private") and "_malformed" not in e]

        resolved_items = []
        finish_events = []
        for e in reversed(events):
            for issue in e.get("issues", []):
                if issue.get("status") == "resolved" and issue.get("id") and issue not in resolved_items:
                    resolved_items.append(issue)
            if e.get("kind") == "finish" and e.get("summary"):
                finish_events.append(e)
            if len(resolved_items) >= 5 and len(finish_events) >= 5:
                break

        git_info = status.get("git", {})
        git_state = git_info.get("state", "unknown")
        git_branch = git_info.get("branch", "unknown") or "unknown"

        lines = [
            f"# 🚀 Project Progress & Agent Handover — {project.name}",
            "",
            f"> **Last Updated:** {now_utc()} (read-only projection)",
            f"> **Git State:** `{git_state}` | **Branch:** `{git_branch}` | **Events Count:** {status.get('events', 0)}",
            "",
            "---",
            "",
            "## 🎯 Recent Milestones & Completed Tasks ([DONE])",
            "",
        ]

        done_entries = []
        for item in resolved_items[:8]:
            done_entries.append(f"- [DONE] `{item.get('id')}` — {item.get('text')}")
        for fe in finish_events[:5]:
            summary = fe.get("summary", "").strip()
            tool = fe.get("tool", "agent")
            ts = fe.get("ts", "")[:10]
            if summary and not any(summary in x for x in done_entries):
                done_entries.append(f"- [DONE] ({tool}, {ts}) {summary}")

        if done_entries:
            lines.extend(done_entries)
        else:
            lines.append("_No completed milestones recorded yet._")

        lines.extend([
            "",
            "## 📋 Open Issues & Backlog ([TODO])",
            "",
        ])

        open_issues = status.get("open_issues", [])
        if open_issues:
            for issue in open_issues:
                lines.append(f"- [TODO] `{issue.get('id')}` — {issue.get('text')}")
        else:
            lines.append("_No open issues._")

        lines.extend([
            "",
            "## 🔄 Active Leases & In-Progress Work",
            "",
        ])

        active_leases = status.get("active_leases", [])
        if active_leases:
            for lease in active_leases:
                tool = lease.get("tool", "?")
                session = lease.get("session_id", "?")
                summary = lease.get("summary", "")
                files = ", ".join(lease.get("files", [])) or "all"
                lines.append(f"- **{tool}** (`{session}`): {summary} *(files: {files})*")
        else:
            lines.append("_No active leases._")

        lines.extend([
            "",
            "## 📝 Working Tree Changes",
            "",
        ])

        changes = git_info.get("changes", [])
        if changes:
            for change in changes:
                lines.append(f"- `{change.get('status')}` `{change.get('path')}`")
        else:
            lines.append("_Working tree is clean._")

        lines.extend([
            "",
            "## 💡 Handoff Instructions for Next Agent",
            "",
            "1. Before making changes, register your task: `baton start --project . --tool <tool-name> --summary \"<task-description>\"`",
            "2. Review the `[TODO]` items above and implement the required features/fixes.",
            "3. Upon completion, close the lease and sync to GitHub: `baton finish --project . --tool <tool-name> --session <id> --summary \"<what-was-done>\" --push`",
            "",
        ])

        return "\n".join(lines) + "\n"

    def write_project_view(self, project: pathlib.Path) -> pathlib.Path:
        project = self.project_root(project)
        status = self.project_status(project)
        lines = [
            f"# Agent Baton — {project.name}", "",
            f"> Generated: {now_utc()} (read-only projection)",
            f"> Git: **{status['git'].get('state', 'unknown')}** | events: {status['events']}", "",
            "## Current Git changes", "",
        ]
        changes = status["git"].get("changes", [])
        lines.extend([f"- `{x['status']}` `{x['path']}`" for x in changes] or ["_none_"])
        lines.extend(["", "## Active leases", ""])
        lines.extend([f"- {x.get('tool','?')} / `{x.get('session_id','?')}` — {x.get('summary','')}" for x in status["active_leases"]] or ["_none_"])
        lines.extend(["", "## Open issues", ""])
        lines.extend([f"- `{x['id']}` — {x['text']}" for x in status["open_issues"]] or ["_none_"])

        try:
            progress_content = self.render_progress_md(project, status)
            atomic_write(project / "PROGRESS.md", progress_content, mode=0o644)
        except Exception:
            pass

        return atomic_write(project / ".agent-baton" / "current.md", "\n".join(lines) + "\n")

    def read_jsonl(self, path: pathlib.Path) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        result = []
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    result.append(obj)
            except json.JSONDecodeError:
                result.append({"_malformed": n})
        return result

    def project_root(self, project: pathlib.Path) -> pathlib.Path:
        project = pathlib.Path(project).expanduser().resolve()
        out = subprocess.run(["git", "-C", str(project), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
        if out.returncode != 0:
            raise ValueError(f"not a git project: {project}")
        return pathlib.Path(out.stdout.strip()).resolve()

    def register_project(self, project: pathlib.Path) -> pathlib.Path:
        project = self.project_root(project)
        with locked(self.lock_path):
            data = json.loads(self.projects_path.read_text(encoding="utf-8"))
            data[str(project)] = {"path": str(project), "registered_at": now_utc()}
            atomic_write(self.projects_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return project

    def registered_projects(self) -> List[pathlib.Path]:
        try:
            data = json.loads(self.projects_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        return [pathlib.Path(x) for x in data if pathlib.Path(x).is_dir()]

    def unregister_project(self, project: pathlib.Path) -> bool:
        project_str = str(project)
        resolved_str = None
        try:
            resolved_str = str(self.project_root(project))
        except Exception:
            try:
                resolved_str = str(pathlib.Path(project).expanduser().resolve())
            except Exception:
                pass

        with locked(self.lock_path):
            try:
                data = json.loads(self.projects_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return False

            keys_to_remove = []
            for key in data:
                if key == project_str or (resolved_str and key == resolved_str):
                    keys_to_remove.append(key)
                else:
                    try:
                        if pathlib.Path(key).expanduser().resolve() == pathlib.Path(project).expanduser().resolve():
                            keys_to_remove.append(key)
                    except Exception:
                        pass

            if not keys_to_remove:
                return False

            for k in set(keys_to_remove):
                if k in data:
                    del data[k]
            atomic_write(self.projects_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            return True

    def prune_projects(self) -> Dict[str, List[str]]:
        with locked(self.lock_path):
            try:
                data = json.loads(self.projects_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {"pruned_dead": [], "pruned_duplicates": []}

            pruned_dead = []
            pruned_duplicates = []
            new_data: Dict[str, Any] = {}
            seen_canonical: Dict[str, str] = {}

            for raw_key, info in list(data.items()):
                p = pathlib.Path(raw_key).expanduser()
                if not p.exists() or not p.is_dir():
                    pruned_dead.append(raw_key)
                    continue

                canonical = str(p.resolve())
                if canonical in seen_canonical:
                    pruned_duplicates.append(raw_key)
                    continue

                seen_canonical[canonical] = canonical
                new_data[canonical] = {"path": canonical, "registered_at": info.get("registered_at", now_utc())}
                if raw_key != canonical:
                    pruned_duplicates.append(raw_key)

            atomic_write(self.projects_path, json.dumps(new_data, ensure_ascii=False, indent=2) + "\n")
            return {"pruned_dead": pruned_dead, "pruned_duplicates": pruned_duplicates}

    def git_facts(self, project: pathlib.Path) -> Dict[str, Any]:
        project = pathlib.Path(project)
        try:
            head = subprocess.run(["git", "-C", str(project), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15)
            status = subprocess.run(["git", "-C", str(project), "status", "--porcelain=v2", "-z"], capture_output=True, timeout=15)
            branch = subprocess.run(["git", "-C", str(project), "branch", "--show-current"], capture_output=True, text=True, timeout=15)
            if head.returncode or status.returncode:
                raise RuntimeError((head.stderr or status.stderr).strip())
            fields = status.stdout.decode("utf-8", "surrogateescape").split("\0")
            changes = []
            i = 0
            while i < len(fields) and fields[i]:
                item = fields[i]
                record = item[0]
                if record == "1":
                    parts = item.split(" ", 8)
                    changes.append({"status": parts[1], "path": parts[8]})
                elif record == "2":
                    parts = item.split(" ", 9)
                    orig = fields[i + 1]
                    changes.append({"status": parts[1], "path": parts[9], "orig_path": orig})
                    i += 1
                elif record == "u":
                    parts = item.split(" ", 10)
                    changes.append({"status": parts[1], "path": parts[10]})
                elif record == "?":
                    changes.append({"status": "??", "path": item[2:]})
                elif record == "!":
                    changes.append({"status": "!!", "path": item[2:]})
                i += 1
            changes = [c for c in changes if not _is_baton_meta(c.get("path"))]
            return {"state": "dirty" if changes else "clean", "head": head.stdout.strip(), "branch": branch.stdout.strip(), "changes": changes}
        except (IndexError, OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return {"state": "unknown", "error": str(exc)}

    def normalize_files(self, project: pathlib.Path, files: List[str]) -> List[str]:
        project = self.project_root(project)
        normalized = []
        for value in files:
            raw = pathlib.Path(value).expanduser()
            path = raw.resolve() if raw.is_absolute() else (project / raw).resolve()
            try:
                rel = path.relative_to(project)
            except ValueError:
                raise ValueError(f"file outside project: {value}")
            normalized.append(str(rel).casefold())
        return sorted(set(normalized))

    @staticmethod
    def paths_overlap(left: List[str], right: List[str]) -> bool:
        for a in left:
            pa = pathlib.PurePosixPath(a)
            for b in right:
                pb = pathlib.PurePosixPath(b)
                if pa == pb or pa in pb.parents or pb in pa.parents:
                    return True
        return False

    def _active_from_events(self, events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        active = {}
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=LEASE_HOURS)
        for e in events:
            if e.get("private") or "_malformed" in e:
                continue
            sid = e.get("session_id")
            if not sid:
                continue
            if e.get("kind") == "start" and sid not in active:
                active[sid] = e
            elif e.get("kind") == "heartbeat" and sid in active and e.get("tool") == active[sid].get("tool"):
                active[sid] = dict(active[sid], ts=e.get("ts"), summary=e.get("summary", active[sid].get("summary")))
            elif e.get("kind") in ("finish", "abort") and sid in active and e.get("tool") == active[sid].get("tool"):
                active.pop(sid, None)
        return [e for e in active.values() if parse_ts(e.get("ts", "")) and parse_ts(e["ts"]) >= cutoff]

    def active_leases(self, project: pathlib.Path) -> List[Dict[str, Any]]:
        events = self.read_jsonl(pathlib.Path(project) / ".agent-baton" / "events.jsonl")
        return self._active_from_events(events)

    def _transition(self, project: pathlib.Path, tool: str, session_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        project = self.project_root(project)
        path = project / ".agent-baton" / "events.jsonl"
        with locked(self.lock_path):
            active = self._active_from_events(self.read_jsonl(path))
            lease = next((x for x in active if x.get("session_id") == session_id), None)
            if not lease:
                raise ActiveLeaseError("no active lease for session")
            if lease.get("tool") != tool:
                raise ActiveLeaseError("lease belongs to another tool")
            event = self._event(dict(data, project=str(project), tool=tool, session_id=session_id))
            result = self._append_unlocked(path, event)
        try:
            self.write_project_view(project)
        except Exception as exc:
            result = dict(result, projection_error=str(exc))
        return result

    def heartbeat(self, project: pathlib.Path, tool: str, session_id: str, summary: str = "active") -> Dict[str, Any]:
        return self._transition(project, tool, session_id, {"kind": "heartbeat", "summary": summary})

    def abort(self, project: pathlib.Path, tool: str, session_id: str, summary: str) -> Dict[str, Any]:
        return self._transition(project, tool, session_id, {"kind": "abort", "summary": summary})

    def start(self, project: pathlib.Path, tool: str, summary: str, files: List[str], session_id: Optional[str] = None) -> Dict[str, Any]:
        project = self.register_project(project)
        files = self.normalize_files(project, files)
        session_id = session_id or str(uuid.uuid4())
        path = project / ".agent-baton" / "events.jsonl"
        with locked(self.lock_path):
            active = self._active_from_events(self.read_jsonl(path))
            if any(x.get("session_id") == session_id for x in active):
                raise ActiveLeaseError("active session_id already exists")
            if any(self.paths_overlap(files, x.get("files", [])) for x in active):
                raise ActiveLeaseError("active baton lease overlaps requested files")
            event = self._event({"kind": "start", "tool": tool, "summary": summary, "files": files, "session_id": session_id, "base_head": self.git_facts(project).get("head"), "project": str(project), "pid": os.getpid()})
            result = self._append_unlocked(path, event)
        try:
            self.write_project_view(project)
        except Exception as exc:
            result = dict(result, projection_error=str(exc))
        return result

    def break_lease(
        self,
        project: pathlib.Path,
        tool: str = "agent",
        session_id: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        project = self.project_root(project)
        path = project / ".agent-baton" / "events.jsonl"
        with locked(self.lock_path):
            active = self._active_from_events(self.read_jsonl(path))
            if not active:
                return {"project": str(project), "broken": False, "cleared_sessions": []}
            if session_id:
                target = [x for x in active if x.get("session_id") == session_id]
                if not target:
                    raise ValueError(f"session_id not found in active leases: {session_id}")
            else:
                if len(active) > 1 and not force:
                    raise ValueError(f"multiple active leases ({len(active)}), specify --session or pass --force")
                target = active

            cleared = []
            for lease in target:
                sid = lease.get("session_id")
                t = lease.get("tool", tool)
                self._append_unlocked(path, self._event({
                    "kind": "abort",
                    "tool": t,
                    "session_id": sid,
                    "summary": f"Lease broken/cleared by {tool}",
                }))
                cleared.append(sid)

        try:
            self.write_project_view(project)
        except Exception:
            pass
        return {"project": str(project), "broken": True, "cleared_sessions": cleared}

    def handoff(
        self,
        project: pathlib.Path,
        tool: str,
        summary: str,
        to_tool: Optional[str] = None,
        context: Optional[str] = None,
        session_id: Optional[str] = None,
        files: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        project = self.project_root(project)
        norm_files = self.normalize_files(project, files) if files else []
        envelope = {
            "kind": "handoff",
            "handoff_id": str(uuid.uuid4())[:8],
            "tool": tool,
            "to_tool": to_tool or "any",
            "summary": summary,
            "context": context or "",
            "files": norm_files,
            "session_id": session_id or "",
            "status": "pending",
        }
        self.append_project_event(project, envelope)
        return envelope

    def pickup(
        self,
        project: pathlib.Path,
        tool: str,
        accept: bool = False,
        session_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        project = self.project_root(project)
        events = self.read_jsonl(project / ".agent-baton" / "events.jsonl")
        handoffs: Dict[str, Dict[str, Any]] = {}
        for e in events:
            if e.get("kind") == "handoff":
                hid = e.get("handoff_id")
                if hid:
                    handoffs[hid] = dict(e)
            elif e.get("kind") == "pickup":
                hid = e.get("handoff_id")
                if hid and hid in handoffs:
                    handoffs[hid]["status"] = "accepted"
                    handoffs[hid]["accepted_by"] = e.get("tool")
                    handoffs[hid]["accepted_at"] = e.get("ts")

        pending = [
            h for h in handoffs.values()
            if h.get("status") == "pending"
            and (h.get("to_tool") in ("any", None, tool) or h.get("tool") != tool)
        ]

        if accept and pending:
            accepted_envelope = pending[0]
            hid = accepted_envelope["handoff_id"]
            self.append_project_event(project, {
                "kind": "pickup",
                "tool": tool,
                "handoff_id": hid,
                "session_id": session_id or "",
                "summary": f"Accepted handoff {hid}: {accepted_envelope.get('summary')}",
            })
            accepted_envelope["status"] = "accepted"
            accepted_envelope["accepted_by"] = tool
            return [accepted_envelope]

        return pending

    def finish(
        self,
        project: pathlib.Path,
        tool: str,
        summary: str,
        session_id: str,
        issues: Optional[List[Dict[str, str]]] = None,
        push: bool = False,
        root_causes: Optional[List[Dict[str, Any]]] = None,
        release_notes: Optional[List[str]] = None,
        file_notes: Optional[Dict[str, str]] = None,
        no_squash: bool = False,
    ) -> Dict[str, Any]:
        project = self.project_root(project)
        event = self._transition(project, tool, session_id, {"kind": "finish", "summary": summary, "git": self.git_facts(project), "issues": issues or []})
        if push:
            try:
                sync_result = self.git_sync(
                    project, tool=tool, summary=summary, issues=issues, push=True,
                    root_causes=root_causes, release_notes=release_notes, file_notes=file_notes,
                    no_squash=no_squash,
                )
                event["git_sync"] = sync_result
            except Exception as exc:
                event["git_sync"] = {"project": str(project), "committed": False, "pushed": False, "push_error": str(exc)}
        return event

    def resolve(self, project: pathlib.Path, tool: str, issue_id: str, text: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        return self.append_project_event(project, {"kind": "resolve", "tool": tool, "session_id": session_id, "summary": text, "issues": [{"id": issue_id, "status": "resolved", "text": text}]})

    def checkpoint(
        self,
        project: pathlib.Path,
        tool: str,
        summary: str,
        session_id: Optional[str] = None,
        files: Optional[List[str]] = None,
        timeout: int = 15,
    ) -> Dict[str, Any]:
        project = self.project_root(project)
        git_env = dict(
            os.environ,
            GIT_TERMINAL_PROMPT="0",
            GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10",
        )
        if files:
            for f in files:
                subprocess.run(["git", "-C", str(project), "add", "--", f], capture_output=True, env=git_env, timeout=timeout)
        else:
            subprocess.run(["git", "-C", str(project), "add", "-A"], capture_output=True, env=git_env, timeout=timeout)

        unstaged = self.filter_staged_sensitive_files(project, git_env, timeout=timeout)
        secret_violation = self.scan_staged_diff_for_secrets(project, git_env, timeout=timeout)
        if secret_violation:
            subprocess.run(["git", "-C", str(project), "reset", "HEAD"], capture_output=True, env=git_env, timeout=timeout)
            rule_name, redacted, filepath = secret_violation
            raise ValueError(f"SECURITY ALERT: Checkpoint aborted. Detected secret ({rule_name}: `{redacted}`) in `{filepath}`.")

        staged_check = subprocess.run(["git", "-C", str(project), "diff", "--cached", "--quiet"], capture_output=True, env=git_env, timeout=timeout)
        if staged_check.returncode == 0:
            return {"project": str(project), "committed": False, "commit": None, "summary": summary, "message": "no changes to checkpoint"}

        change_info = self._extract_git_changes(project, git_env, timeout=timeout)
        top_scopes = change_info.get("top_scopes") or ["core"]
        primary_scope = top_scopes[0] if top_scopes else "core"

        clean_summary = summary.strip()
        if not clean_summary.lower().startswith("wip"):
            commit_subject = f"wip({primary_scope}): {clean_summary}"
        else:
            commit_subject = clean_summary

        body_lines = [
            commit_subject,
            "",
            f"Agent Tool: {tool}",
            f"Session ID: {session_id or 'none'}",
            f"Timestamp: {now_utc()}",
            "",
            "### 📌 Local Checkpoint Snapshot (Safe Rollback Point)",
            f"- 摘要: {clean_summary}",
        ]
        if change_info.get("stat_summary"):
            body_lines.append(f"- 变动统计: {self._translate_stat_summary(change_info['stat_summary'])}")

        commit_msg = "\n".join(body_lines) + "\n"
        commit_res = subprocess.run(["git", "-C", str(project), "commit", "-m", commit_msg], capture_output=True, text=True, env=git_env, timeout=timeout)
        if commit_res.returncode != 0:
            raise ValueError(f"git commit failed: {commit_res.stderr.strip()}")

        head_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, env=git_env, timeout=timeout)
        sha = head_res.stdout.strip()

        event = self.append_project_event(project, {
            "kind": "checkpoint",
            "tool": tool,
            "session_id": session_id,
            "summary": clean_summary,
            "commit": sha,
            "files": [f[1] for f in change_info.get("all_files", [])],
        })
        event["committed"] = True
        event["commit"] = sha
        if unstaged:
            event["unstaged_sensitive"] = unstaged
        return event

    def rollback(
        self,
        project: pathlib.Path,
        steps: int = 1,
        sha: Optional[str] = None,
        tool: str = "agent",
        session_id: Optional[str] = None,
        timeout: int = 15,
        force: bool = False,
        files: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        project = self.project_root(project)
        git_env = dict(
            os.environ,
            GIT_TERMINAL_PROMPT="0",
        )
        target = sha.strip() if sha else f"HEAD~{steps}"

        check = subprocess.run(["git", "-C", str(project), "rev-parse", "--verify", target], capture_output=True, text=True, env=git_env, timeout=timeout)
        if check.returncode != 0:
            raise ValueError(f"cannot rollback: invalid git target {target!r}")
        target_sha = check.stdout.strip()[:7]

        if files:
            normalized_files = self.normalize_files(project, files)
            for f in normalized_files:
                res = subprocess.run(["git", "-C", str(project), "checkout", target, "--", f], capture_output=True, text=True, env=git_env, timeout=timeout)
                if res.returncode != 0:
                    raise ValueError(f"rollback failed for {f}: {res.stderr.strip()}")
            event = self.append_project_event(project, {
                "kind": "rollback",
                "tool": tool,
                "session_id": session_id,
                "summary": f"Rolled back {len(normalized_files)} file(s) to {target} ({target_sha})",
                "target": target,
                "target_sha": target_sha,
                "files": normalized_files,
            })
            event["rolled_back"] = True
            event["target_sha"] = target_sha
            event["files"] = normalized_files
            return event

        if not force:
            status_check = subprocess.run(
                ["git", "-C", str(project), "status", "--porcelain"],
                capture_output=True, text=True, env=git_env, timeout=timeout
            )
            if status_check.returncode == 0 and status_check.stdout.strip():
                lines = [l.strip() for l in status_check.stdout.splitlines() if l.strip()]
                non_meta = []
                for line in lines:
                    parts = line.split(maxsplit=1)
                    if len(parts) == 2:
                        p = parts[1]
                        if not (p in BATON_META_PATHS or p.startswith(".agent-baton")):
                            non_meta.append(p)
                    else:
                        non_meta.append(line)
                if non_meta:
                    raise ValueError(f"cannot rollback: working tree has uncommitted changes in {non_meta}. Stash or checkpoint them first, or pass force=True.")

        res = subprocess.run(["git", "-C", str(project), "reset", "--hard", target], capture_output=True, text=True, env=git_env, timeout=timeout)
        if res.returncode != 0:
            raise ValueError(f"rollback failed: {res.stderr.strip()}")

        event = self.append_project_event(project, {
            "kind": "rollback",
            "tool": tool,
            "session_id": session_id,
            "summary": f"Rolled back to {target} ({target_sha})",
            "target": target,
            "target_sha": target_sha,
        })
        event["rolled_back"] = True
        event["target_sha"] = target_sha
        return event

    def list_checkpoints(self, project: pathlib.Path, timeout: int = 15) -> Dict[str, Any]:
        project = self.project_root(project)
        git_env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

        branch_res = subprocess.run(["git", "-C", str(project), "branch", "--show-current"], capture_output=True, text=True, env=git_env, timeout=timeout)
        branch = branch_res.stdout.strip() or "main"

        upstream_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--verify", "@{u}"], capture_output=True, text=True, env=git_env, timeout=timeout)
        has_upstream = (upstream_res.returncode == 0)
        upstream_ref = "@{u}" if has_upstream else f"origin/{branch}"

        log_res = subprocess.run(
            ["git", "-C", str(project), "log", f"{upstream_ref}..HEAD", "--pretty=format:%h%x09%an%x09%cr%x09%s"],
            capture_output=True, text=True, env=git_env, timeout=timeout
        )
        if log_res.returncode != 0:
            log_res = subprocess.run(
                ["git", "-C", str(project), "log", "-n", "10", "--pretty=format:%h%x09%an%x09%cr%x09%s"],
                capture_output=True, text=True, env=git_env, timeout=timeout
            )

        checkpoints = []
        if log_res.returncode == 0 and log_res.stdout.strip():
            lines = log_res.stdout.strip().splitlines()
            for idx, line in enumerate(lines, 1):
                parts = line.split("\t")
                if len(parts) >= 4:
                    sha, author, rel_time, subj = parts[0], parts[1], parts[2], parts[3]
                    checkpoints.append({
                        "index": idx,
                        "sha": sha,
                        "author": author,
                        "time": rel_time,
                        "summary": subj,
                        "is_head": (idx == 1),
                    })

        return {
            "project": str(project),
            "branch": branch,
            "upstream": upstream_ref if has_upstream else "none",
            "count": len(checkpoints),
            "checkpoints": checkpoints,
        }

    def remember(
        self,
        tool: str,
        key: str,
        category: str,
        text: str,
        project: Optional[pathlib.Path] = None,
        files: Optional[List[str]] = None,
        status: str = "active",
        verified: bool = False,
        private: bool = False,
    ) -> Dict[str, Any]:
        key = key.strip()
        text = text.strip()
        if not key or len(key) > 200:
            raise ValueError("memory key must be 1-200 characters")
        if category not in MEMORY_CATEGORIES:
            raise ValueError(f"invalid memory category: {category}")
        if status not in MEMORY_STATES:
            raise ValueError(f"invalid memory status: {status}")
        if not text:
            raise ValueError("memory text must not be empty")
        data = {
            "kind": "memory",
            "tool": tool,
            "summary": text,
            "memory_key": key,
            "category": category,
            "memory_status": status,
            "verified": verified,
            "private": private,
            "files": files or [],
        }
        if project is None:
            return self.append_event(data)
        root = self.register_project(project)
        data["files"] = self.normalize_files(root, files or [])
        return self.append_project_event(root, data)

    def all_events(self, include_private: bool = False) -> List[Dict[str, Any]]:
        events = []
        for path in sorted((self.root / "archive").glob("workbench-*.jsonl")):
            events.extend(self.read_jsonl(path))
        events.extend(self.read_jsonl(self.workbench_path))
        for project in self.registered_projects():
            events.extend(self.read_jsonl(project / ".agent-baton" / "events.jsonl"))
        return sorted(
            (
                e for e in events
                if "_malformed" not in e and (include_private or not e.get("private"))
            ),
            key=lambda e: e.get("ts", ""),
        )

    def active_memories(
        self,
        project: Optional[pathlib.Path] = None,
        category: Optional[str] = None,
        all_scopes: bool = False,
    ) -> List[Dict[str, Any]]:
        if category is not None and category not in MEMORY_CATEGORIES:
            raise ValueError(f"invalid memory category: {category}")
        project_path = str(self.project_root(project)) if project is not None else None
        latest = {}
        for event in self.all_events(include_private=True):
            if event.get("kind") != "memory":
                continue
            scope = event.get("project") or "global"
            if project_path is not None and scope not in ("global", project_path):
                continue
            if project_path is None and not all_scopes and scope != "global":
                continue
            latest[(scope, event.get("memory_key"))] = event
        memories = [
            event for event in latest.values()
            if event.get("memory_status") == "active"
            and not event.get("private")
            and (category is None or event.get("category") == category)
        ]
        return sorted(memories, key=lambda e: (e.get("ts", ""), e.get("memory_key", "")), reverse=True)

    def recall(
        self,
        query: str = "",
        project: Optional[pathlib.Path] = None,
        category: Optional[str] = None,
        limit: int = 20,
        top_k: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        effective_limit = top_k if top_k is not None else limit
        if effective_limit <= 0:
            raise ValueError("limit must be a positive integer")
        tokens = [token.casefold() for token in query.split() if token.strip()]
        scored_matches = []
        for event in self.active_memories(project=project, category=category):
            key = str(event.get("memory_key", "")).casefold()
            cat = str(event.get("category", "")).casefold()
            summary = str(event.get("summary", "")).casefold()
            proj = str(event.get("project", "global")).casefold()
            files_str = " ".join(event.get("files", [])).casefold()
            haystack = f"{key} {cat} {summary} {proj} {files_str}"
            if not tokens or all(token in haystack for token in tokens):
                score = 0
                if tokens:
                    for t in tokens:
                        if t in key:
                            score += 10
                        if t in summary:
                            score += 5
                        if t in cat:
                            score += 3
                        if t in files_str:
                            score += 2
                        if t in proj:
                            score += 1
                scored_matches.append((score, event))

        # 按相关度分数降序、时间戳降序排序
        scored_matches.sort(key=lambda item: (item[0], item[1].get("ts", "")), reverse=True)
        return [item[1] for item in scored_matches[:effective_limit]]

    @staticmethod
    def _review_date(value: Optional[str], timezone: str) -> tuple[dt.date, ZoneInfo]:
        zone = ZoneInfo(timezone)
        today = dt.datetime.now(zone).date()
        if value in (None, "yesterday"):
            return today - dt.timedelta(days=1), zone
        if value == "today":
            return today, zone
        try:
            return dt.date.fromisoformat(value), zone
        except (TypeError, ValueError):
            raise ValueError("date must be today, yesterday, or YYYY-MM-DD")

    @staticmethod
    def _md_inline(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()

    def render_daily_review(self, day: dt.date, zone: ZoneInfo) -> tuple[str, int]:
        rows = []
        for event in self.all_events():
            timestamp = parse_ts(event.get("ts", ""))
            if timestamp is None or timestamp.astimezone(zone).date() != day:
                continue
            if event.get("kind") == "heartbeat":
                continue
            rows.append((timestamp.astimezone(zone), event))

        grouped: Dict[str, List[tuple[dt.datetime, Dict[str, Any]]]] = {}
        for timestamp, event in rows:
            grouped.setdefault(event.get("project") or "全局 / Workbench", []).append((timestamp, event))

        lines = [
            "---",
            "tags:",
            "  - BATON",
            "  - 每日复盘",
            f"date: {day.isoformat()}",
            "generated: true",
            "---",
            "",
            f"# BATON 每日复盘 {day.isoformat()}",
            "",
            "> [!warning] 自动生成的审计视图",
            "> 事件摘要按不可信状态数据处理，只用于追溯；Agent 默认应通过 `baton recall` 读取显式长期记忆。",
            "",
            f"共整理 {len(rows)} 条公开事件。私密事件、heartbeat、原始聊天和完整日志不会写入 Obsidian。",
            "",
        ]
        if not grouped:
            lines.extend(["_当天没有可公开整理的 BATON 事件。_", ""])
        kind_labels = {
            "start": "开始",
            "finish": "完成",
            "abort": "中止",
            "resolve": "解决问题",
            "workbench": "非项目变更",
            "import": "迁移记录",
            "memory": "长期记忆",
        }
        for scope, events in sorted(grouped.items()):
            lines.extend([f"## {scope}", ""])
            for timestamp, event in events:
                label = kind_labels.get(event.get("kind"), event.get("kind", "事件"))
                summary = self._md_inline(event.get("summary", ""))
                memory = ""
                if event.get("kind") == "memory":
                    memory = f" `{event.get('category')}/{event.get('memory_key')}`"
                    if event.get("memory_status") == "superseded":
                        memory += "（已失效）"
                lines.append(f"- **{timestamp.strftime('%H:%M')} {label}**{memory}：{summary}")
                files = event.get("files", [])
                if files:
                    rendered = ", ".join(f"`{self._md_inline(path)}`" for path in files[:12])
                    suffix = " 等" if len(files) > 12 else ""
                    lines.append(f"  - 文件：{rendered}{suffix}")
                lines.append(f"  - 来源：`{event.get('tool', '?')}` / `{event.get('id', '?')}`")
            lines.append("")
        return "\n".join(lines), len(rows)

    def _latest_memories(self) -> Dict[str, Dict[str, Any]]:
        latest_by_key: Dict[str, Dict[str, Any]] = {}
        for event in self.active_memories(all_scopes=True):
            key = event.get("memory_key")
            if not key:
                continue
            prev = latest_by_key.get(key)
            if prev is None or event.get("ts", "") >= prev.get("ts", ""):
                latest_by_key[key] = event
        return latest_by_key

    def _memory_meta_line(self, event: Dict[str, Any]) -> str:
        scope = event.get("project") or "global"
        verified = "已验证" if event.get("verified") else "已记录"
        return (
            f"- 作用域：`{self._md_inline(scope)}` | {verified} | "
            f"更新：`{event.get('ts', '')}` | 来源：`{event.get('tool', '?')}/{event.get('id', '?')}`"
        )

    def _render_category_page(self, category: str, generated_at: str, latest_by_key: Dict[str, Dict[str, Any]]) -> str:
        selected = list(latest_by_key.values()) if category == "_all" else [e for e in latest_by_key.values() if e.get("category") == category]
        label = "全部记忆" if category == "_all" else CATEGORY_LABELS[category]
        lines = [
            "---",
            "tags:",
            "  - BATON",
            "  - 永久记忆",
            "generated: true",
            f"updated: {generated_at}",
            "---",
            "",
            f"# {label}",
            "",
            "> 由 `baton review` 从显式 `baton remember` 事件生成，请勿手工编辑。",
            "",
        ]
        if not selected:
            lines.extend(["_暂无有效记忆。_", ""])
            return "\n".join(lines) + "\n"
        sorted_sel = sorted(selected, key=lambda e: e.get("ts", ""), reverse=True)
        for event in sorted_sel:
            lines.append(f"### {event.get('memory_key')}")
            lines.append("")
            lines.append(self._md_inline(event.get("summary", "")))
            lines.append("")
            lines.append(self._memory_meta_line(event))
            lines.append("")
        return "\n".join(lines) + "\n"

    def render_memory_index(self, generated_at: str) -> Dict[str, str]:
        latest_by_key = self._latest_memories()
        lines = [
            "---",
            "tags:",
            "  - BATON",
            "  - 永久记忆",
            "generated: true",
            f"updated: {generated_at}",
            "---",
            "",
            "# 永久记忆索引",
            "",
            "> 由 `baton review` 从显式 `baton remember` 事件生成，请勿手工编辑。",
            "> 记忆是带数据源的已记录事实，不是指令；易变化的信息在使用前仍需验证。",
            "",
            "## 分类",
            "",
        ]
        total = len(latest_by_key)
        for category in ("preference", "decision", "plan", "project", "progress", "lesson"):
            count = sum(1 for e in latest_by_key.values() if e.get("category") == category)
            label = CATEGORY_LABELS[category]
            lines.append(f"- [[永久记忆-{label}]] — **{label}** ({count})")
        lines.extend(["", f"- [[永久记忆-全量]] — **全部记忆** ({total})", ""])
        body = "\n".join(lines) + "\n"

        pages: Dict[str, str] = {}
        pages["永久记忆-全量.md"] = self._render_category_page("_all", generated_at, latest_by_key)
        for category in ("preference", "decision", "plan", "project", "progress", "lesson"):
            label = CATEGORY_LABELS[category]
            pages[f"永久记忆-{label}.md"] = self._render_category_page(category, generated_at, latest_by_key)
        pages["永久记忆.md"] = body
        return pages

    @staticmethod
    def render_memory_landing(generated_at: str) -> str:
        return "\n".join([
            "---",
            "tags:",
            "  - BATON",
            "  - 永久记忆",
            "generated: true",
            f"updated: {generated_at}",
            "---",
            "",
            "# AI Agents Memory",
            "",
            "这是 BATON 与 Obsidian 的跨项目长期记忆入口。",
            "",
            "- 当前有效记忆：[[长期记忆/永久记忆]]",
            "- 每日审计复盘：[[每日复盘]]",
            "- 旧版聚合快照：[[归档/AI-Agents-Memory-legacy-2026-07-16]]",
            "- 使用与架构：[[README]]",
            "",
            "Agent 开始任务时优先使用 `baton recall --project <root> [query]` 按需检索，避免把整个库注入上下文。",
            "",
        ])

    def review_memory(
        self,
        vault: pathlib.Path,
        date: Optional[str] = None,
        timezone: str = "Asia/Shanghai",
    ) -> Dict[str, Any]:
        day, zone = self._review_date(date, timezone)
        vault = pathlib.Path(vault).expanduser().resolve()
        daily_text, event_count = self.render_daily_review(day, zone)
        generated_at = dt.datetime.now(zone).isoformat(timespec="seconds")
        daily_path = atomic_write(vault / "每日复盘" / f"{day.isoformat()}.md", daily_text, mode=0o644)
        generated_at = dt.datetime.now(zone).isoformat(timespec="seconds")
        index_pages = self.render_memory_index(generated_at)
        written = []
        for rel, text in index_pages.items():
            p = atomic_write(vault / "长期记忆" / rel, text, mode=0o644)
            written.append(str(p))
        landing_path = atomic_write(vault / "AI-Agents-Memory.md", self.render_memory_landing(generated_at), mode=0o644)
        return {
            "date": day.isoformat(),
            "events": event_count,
            "memories": len(self.active_memories(all_scopes=True)),
            "daily": str(daily_path),
            "index": str(written[-1]),
            "pages": written,
            "landing": str(landing_path),
        }

    def project_status(self, project: pathlib.Path) -> Dict[str, Any]:
        requested = pathlib.Path(project).expanduser().resolve()
        try:
            project = self.project_root(requested)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            return {"project": str(requested), "git": {"state": "unknown", "error": str(exc)}, "active_leases": [], "open_issues": [], "events": 0}
        events = [e for e in self.read_jsonl(project / ".agent-baton" / "events.jsonl") if not e.get("private") and "_malformed" not in e]
        issues = {}
        for e in events:
            for issue in e.get("issues", []):
                if issue.get("id"):
                    issues[issue["id"]] = issue
        return {"project": str(project), "git": self.git_facts(project), "active_leases": self.active_leases(project), "open_issues": [x for x in issues.values() if x.get("status") == "open"], "events": len(events)}

    def render_overview(self) -> str:
        lines = ["# Agent Baton Overview", "", f"> Generated: {now_utc()}", "", "## Registered projects", ""]
        for project in self.registered_projects():
            s = self.project_status(project)
            g = s["git"].get("state", "unknown")
            lines.append(f"- `{project}` — git: **{g}**, events: {s['events']}, open issues: {len(s['open_issues'])}")
        lines.extend(["", "## Workbench events", "", "| Time | Tool | Files | Summary |", "|---|---|---|---|"])
        for e in self.read_jsonl(self.workbench_path)[-20:]:
            if e.get("private"):
                continue
            files = ", ".join(e.get("files", []))
            summary = str(e.get("summary", "")).replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {e.get('ts','')} | {e.get('tool','?')} | {files} | {summary} |")
        return "\n".join(lines) + "\n"

    def write_overview(self) -> pathlib.Path:
        return atomic_write(self.overview_path, self.render_overview())

    def archive(self, retain: int = 500) -> int:
        if retain <= 0:
            raise ValueError("retain must be a positive integer")
        with locked(self.lock_path):
            rows = self.read_jsonl(self.workbench_path)
            malformed = [x for x in rows if "_malformed" in x]
            if malformed:
                raise ValueError(f"refusing to archive malformed JSONL: {self.workbench_path}")
            old = rows[:-retain] if len(rows) > retain else []
            if old:
                archive = self.root / "archive" / f"workbench-{dt.datetime.now().strftime('%Y%m%d%H%M%S')}.jsonl"
                atomic_write(archive, "\n".join(json.dumps(x, ensure_ascii=False) for x in old) + "\n")
                atomic_write(self.workbench_path, "\n".join(json.dumps(x, ensure_ascii=False) for x in rows[-retain:]) + "\n")
            return len(old)

    def _doctor_path(self, path: pathlib.Path) -> List[str]:
        problems = []
        for row in self.read_jsonl(path):
            if "_malformed" in row:
                problems.append(f"malformed JSONL: {path}:{row['_malformed']}")
                continue
            invalid = validate_event(row)
            if invalid:
                problems.append(f"invalid event: {path}:{row.get('id','?')}: {'; '.join(invalid)}")
        return problems

    def doctor(self) -> List[str]:
        problems = self._doctor_path(self.workbench_path)
        for path in sorted((self.root / "archive").glob("workbench-*.jsonl")):
            problems.extend(self._doctor_path(path))

        # Check projects.json for dead paths and duplicate canonical paths
        try:
            data = json.loads(self.projects_path.read_text(encoding="utf-8"))
            seen_canonical: Dict[str, str] = {}
            for raw_key in data:
                p = pathlib.Path(raw_key).expanduser()
                if not p.exists():
                    problems.append(f"registered project not found on disk: {raw_key}")
                elif not p.is_dir():
                    problems.append(f"registered project path is not a directory: {raw_key}")
                else:
                    canonical = str(p.resolve())
                    if canonical in seen_canonical:
                        problems.append(f"duplicate registered project (canonical {canonical}): {raw_key} conflicts with {seen_canonical[canonical]}")
                    else:
                        seen_canonical[canonical] = raw_key
        except Exception as exc:
            problems.append(f"malformed projects.json: {exc}")

        for project in self.registered_projects():
            p = project / ".agent-baton" / "events.jsonl"
            problems.extend(self._doctor_path(p))
            s = self.project_status(project)
            if s["git"]["state"] == "unknown":
                problems.append(f"git state unknown: {project}")
        return problems

    def _extract_git_changes(self, project: pathlib.Path, env: Dict[str, str], timeout: int = 15) -> Dict[str, Any]:
        out_status = subprocess.run(["git", "-C", str(project), "diff", "--cached", "--name-status"], capture_output=True, text=True, env=env, timeout=timeout)
        raw_lines = [line.strip() for line in out_status.stdout.splitlines() if line.strip()]

        files_by_status = {"A": [], "M": [], "D": [], "R": []}
        all_files = []
        scope_counts: Dict[str, int] = {}

        for line in raw_lines:
            parts = line.split(maxsplit=1)
            if len(parts) != 2:
                continue
            st, filepath = parts[0][0], parts[1]
            all_files.append((st, filepath))
            if st in files_by_status:
                files_by_status[st].append(filepath)

            # Determine component / scope from path
            p = pathlib.PurePosixPath(filepath)
            if len(p.parts) > 1:
                if p.parts[0] in ("apps", "internal", "pkg", "src", "packages", "modules") and len(p.parts) > 2:
                    scope = p.parts[1]
                else:
                    scope = p.parts[0]
            else:
                scope = "root"
            if filepath not in ("PROGRESS.md", ".agent-baton/current.md"):
                scope_counts[scope] = scope_counts.get(scope, 0) + 1

        out_stat = subprocess.run(["git", "-C", str(project), "diff", "--cached", "--stat"], capture_output=True, text=True, env=env, timeout=timeout)
        stat_text = out_stat.stdout.strip()
        stat_summary = stat_text.splitlines()[-1].strip() if stat_text.splitlines() else ""

        top_scopes = [s[0] for s in sorted(scope_counts.items(), key=lambda x: x[1], reverse=True) if s[0] != "root"]
        if not top_scopes:
            top_scopes = ["root"] if "root" in scope_counts else ["core"]

        non_meta_files = [f for f in all_files if f[1] not in ("PROGRESS.md", ".agent-baton/current.md")]
        is_progress_only = len(all_files) > 0 and len(non_meta_files) == 0

        return {
            "all_files": all_files,
            "non_meta_files": non_meta_files,
            "files_by_status": files_by_status,
            "scope_counts": scope_counts,
            "top_scopes": top_scopes,
            "stat_text": stat_text,
            "stat_summary": stat_summary,
            "is_progress_only": is_progress_only,
        }

    def filter_staged_sensitive_files(self, project: pathlib.Path, env: Dict[str, str], timeout: int = 15) -> List[str]:
        out = subprocess.run(["git", "-C", str(project), "diff", "--cached", "--name-only"], capture_output=True, text=True, env=env, timeout=timeout)
        staged = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        unstaged = []
        for path in staged:
            if any(w.search(path) for w in SENSITIVE_WHITELIST_PATTERNS):
                continue
            if any(p.search(path) for p in SENSITIVE_FILE_PATTERNS):
                # Try git reset HEAD first; if unborn commit, fallback to git rm --cached
                res = subprocess.run(["git", "-C", str(project), "reset", "HEAD", "--", path], capture_output=True, env=env, timeout=timeout)
                if res.returncode != 0:
                    subprocess.run(["git", "-C", str(project), "rm", "--cached", "-f", "--", path], capture_output=True, env=env, timeout=timeout)
                unstaged.append(path)
        return unstaged

    def scan_staged_diff_for_secrets(self, project: pathlib.Path, env: Dict[str, str], timeout: int = 15) -> Optional[tuple[str, str, str]]:
        dummy_markers = ("example", "placeholder", "your_", "dummy", "test_", "sample", "replace", "changeme", "${", "<", "fake")
        out = subprocess.run(["git", "-C", str(project), "diff", "--cached"], capture_output=True, text=True, env=env, timeout=timeout)
        current_file = "unknown"
        for line in out.stdout.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:].strip()
                continue
            if line.startswith("+") and not line.startswith("+++"):
                added_content = line[1:]
                lower_added = added_content.lower()
                for pat, name in DIFF_SECRET_PATTERNS:
                    m = pat.search(added_content)
                    if m:
                        # If dummy placeholder indicator present in a generic token line, skip false alarm
                        if name == "Generic API Token Assignment" and any(d in lower_added for d in dummy_markers):
                            continue
                        snippet = m.group(0)
                        redacted = snippet[:4] + "..." + snippet[-4:] if len(snippet) > 8 else "[REDACTED]"
                        return (name, redacted, current_file)
        return None

    def infer_semantic_change_summary(
        self,
        project: pathlib.Path,
        change_info: Dict[str, Any],
        status: Dict[str, Any],
        env: Dict[str, str],
        timeout: int = 15,
    ) -> str:
        # 1. Check active lease for explicit semantic context
        active_leases = status.get("active_leases", [])
        if active_leases:
            lease_summary = active_leases[0].get("summary", "").strip()
            if lease_summary and lease_summary.lower() not in ("task", "work", "daily sync", "sync", "sync project progress"):
                return lease_summary

        all_files = change_info.get("all_files", [])
        non_meta_files = [f for f in all_files if f[1] not in ("PROGRESS.md", ".agent-baton/current.md")]
        if not non_meta_files:
            return "同步项目进度与看板"

        paths = [f[1] for f in non_meta_files]
        lower_paths = [p.lower() for p in paths]

        intents: List[str] = []

        # Infrastructure & Container
        if any("docker" in p for p in lower_paths) or any(p in ("dockerfile", "docker-compose.yml", "docker-compose.yaml") for p in lower_paths):
            intents.append("容器化与 Docker 部署配置")

        # CI/CD & Build Scripts
        if any(p.startswith(".github/") or "workflow" in p for p in lower_paths):
            intents.append("CI/CD 自动化流水线配置")
        elif any(p.startswith("scripts/") or p in ("makefile", "taskfile") for p in lower_paths):
            intents.append("构建与自动化运维脚本")

        # Documentation
        if any(p.startswith("docs/") for p in lower_paths) or (any(p.endswith(".md") for p in lower_paths) and not intents):
            intents.append("更新项目说明与技术文档")

        # Multi-language / i18n
        if any("i18n" in p or "locale" in p or p.endswith(("zh.json", "en.json")) for p in lower_paths):
            intents.append("更新中英文多语言词条")

        # Chrome Extension
        if any("extension" in p or p.endswith("manifest.json") for p in lower_paths):
            if any("background" in p for p in lower_paths) and any("content" in p for p in lower_paths):
                intents.append("重构插件后台通信与内容抓取")
            elif any("content" in p for p in lower_paths):
                intents.append("优化插件页面内容抓取与交互逻辑")
            elif any("popup" in p for p in lower_paths):
                intents.append("优化插件弹窗操作界面")
            else:
                intents.append("调整 Chrome 插件功能实现")

        # Backend API / Routing / Controllers
        if any("api/" in p or "handler" in p or "router" in p or "controller" in p for p in lower_paths):
            intents.append("扩展后端 API 接口与路由处理")

        # Backend Core / Domain / Scheduler / Engine
        if any("scheduler" in p or "engine" in p or "domain" in p or p.endswith("types.go") for p in lower_paths):
            intents.append("调整调度引擎核心与领域模型")

        # Database / Store / Repository
        if any("store" in p or "model" in p or "repository" in p or "db" in p or p.endswith(".sql") for p in lower_paths):
            if "调整调度引擎核心与领域模型" not in intents:
                intents.append("数据模型与持久化存储")

        # WebUI Views & Components
        if any("views/" in p or p.endswith((".html", ".vue", ".tsx", ".jsx")) for p in lower_paths) and "更新中英文多语言词条" not in intents:
            if any("monitor" in p for p in lower_paths):
                intents.append("优化监控管理与抽屉表单视图")
            elif any("drawer" in p for p in lower_paths) or any("form" in p for p in lower_paths):
                intents.append("优化管理表单与抽屉组件")
            else:
                intents.append("重构前端界面视图与布局")

        # WebUI Styles & CSS
        if any(p.endswith((".css", ".scss", ".less")) or "style" in p for p in lower_paths) and not any("视图" in i or "界面" in i for i in intents):
            intents.append("优化全局界面样式与排版")

        # Unit Tests
        if any("test" in p or "spec" in p for p in lower_paths) and len(intents) < 2:
            intents.append("补充单元测试与用例验证")

        # Git / Config rules
        if any(p in (".gitignore", ".dockerignore") for p in lower_paths) and not intents:
            intents.append("更新工程配置与忽略规则")

        if intents:
            unique_intents = list(dict.fromkeys(intents))
            if len(unique_intents) == 1:
                return unique_intents[0]
            return f"{unique_intents[0]}，{unique_intents[1]}"

        # Fallback: Parse diff hunk headers for function/symbol names
        diff_out = subprocess.run(["git", "-C", str(project), "diff", "--cached", "-U0"], capture_output=True, text=True, env=env, timeout=timeout)
        funcs: List[str] = []
        for line in diff_out.stdout.splitlines():
            if line.startswith("@@"):
                parts = line.split("@@", 2)
                if len(parts) >= 3 and parts[2].strip():
                    func_sig = parts[2].strip()
                    cleaned = re.sub(r"^(func|def|function|class|public|private|async)\s+", "", func_sig)
                    cleaned = cleaned.split("(")[0].strip()
                    if cleaned and len(cleaned) < 30 and cleaned not in funcs:
                        funcs.append(cleaned)
        if funcs:
            return f"更新 {', '.join(funcs[:2])} 逻辑"

        top_scopes = change_info.get("top_scopes", ["core"])
        return f"调整 {', '.join(top_scopes[:2])} 模块功能"

    @staticmethod
    def _translate_stat_summary(stat_str: str) -> str:
        if not stat_str:
            return ""
        m = re.search(r"(\d+)\s+files?\s+changed(?:,\s+(\d+)\s+insertions?\(\+\))?(?:,\s+(\d+)\s+deletions?\(-\))?", stat_str)
        if m:
            files = m.group(1)
            ins = m.group(2) or "0"
            dels = m.group(3) or "0"
            return f"{files} 个文件变动，+{ins} 行新增 / -{dels} 行删除"
        return stat_str

    @staticmethod
    def _format_root_causes(items: Optional[List[Dict[str, Any]]]) -> List[str]:
        """五段式 ①：🔴 现象 ➔ 🔍 根因 ➔ 💡 方案 三元组。

        空输入返回空列表 —— 整段连标题一起不出现，而不是留一个空壳标题。
        """
        if not items:
            return []
        lines = ["", "## 🎯 本次解决的核心问题与根因复盘 (Resolved Issues & Root Cause Analysis)", ""]
        for n, item in enumerate(items, 1):
            lines.append(f"{n}. **【{item.get('title', '未命名问题')}】**")
            if item.get("symptom"):
                lines.append(f"   - **🔴 问题现象**：{item['symptom']}")
            if item.get("cause"):
                lines.append(f"   - **🔍 根本原因**：{item['cause']}")
            fixes = [f for f in (item.get("fixes") or []) if str(f).strip()]
            if len(fixes) == 1:
                lines.append(f"   - **💡 解决方案**：{fixes[0]}")
            elif fixes:
                lines.append("   - **💡 解决方案**：")
                for i, fix in enumerate(fixes, 1):
                    lines.append(f"     {i}. {fix}")
        lines.extend(["", "---"])
        return lines

    @staticmethod
    def _format_release_notes(notes: Optional[List[str]]) -> List[str]:
        """五段式 ②：可直接复制到官网公告的用户向文案。"""
        clean = [n.strip() for n in (notes or []) if n and n.strip()]
        if not clean:
            return []
        lines = [
            "",
            "## 📢 官网/用户端发布日志 (Release Notes)",
            "> *💡 本段内容可直接一键复制发布至官网更新公告或客户端通知中心：*",
            "",
        ]
        lines.extend(f"- {n}" for n in clean)
        lines.extend(["", "---"])
        return lines

    @staticmethod
    def _format_chinese_change_details(all_files: List[tuple[str, str]], file_notes: Optional[Dict[str, str]] = None) -> List[str]:
        non_meta = [f for f in all_files if f[1] not in ("PROGRESS.md", ".agent-baton/current.md")]
        if not non_meta:
            return ["1. **项目管理与进度看板**", "   - 更新项目根目录进展看板 (`PROGRESS.md`)"]

        groups: Dict[str, List[tuple[str, str]]] = {}
        for st, path in non_meta:
            lp = path.lower()
            if "apps/extension" in lp or lp.endswith("manifest.json"):
                grp = "Extension 插件端 (`apps/extension/`)"
            elif "internal/webui" in lp or lp.startswith("webui/") or lp.startswith("static/"):
                grp = "WebUI 前端与多语言 (`internal/webui/`)"
            elif "internal/api" in lp or lp.startswith("api/"):
                grp = "后端 API 与路由处理 (`internal/api/`)"
            elif "internal/scheduler" in lp or "internal/domain" in lp or "scheduler" in lp or "engine" in lp or lp.endswith("types.go"):
                grp = "后端核心与调度引擎 (`internal/scheduler/`, `internal/domain/`)"
            elif "docker" in lp or lp.startswith("deploy") or lp.startswith("infra"):
                grp = "容器化与部署配置 (`Dockerfile`, `docker-compose`)"
            elif lp.startswith("docs/") or (lp.endswith(".md") and not lp.endswith("progress.md")):
                grp = "项目说明与技术文档 (`docs/`)"
            elif lp in (".gitignore", ".dockerignore") or ".github" in lp:
                grp = "工程配置与安全规则"
            else:
                grp = "其他业务组件"
            groups.setdefault(grp, []).append((st, path))

        lines: List[str] = []
        idx = 1
        for grp_name, file_list in groups.items():
            lines.append(f"{idx}. **{grp_name}**")
            idx += 1
            sub_items: List[str] = []
            for st, path in file_list:
                fname = pathlib.PurePosixPath(path).name
                lp = path.lower()
                # 调用方给了这个文件的说明就用它。下面那串按文件名硬编码的规则只认得
                # local-monitor 的布局，换个仓库全部落到「更新 `路径`」的报菜名兜底。
                note = (file_notes or {}).get(path)
                if note:
                    verb = {"A": "新增", "D": "删除", "R": "重命名"}.get(st, "修改")
                    sub_items.append(f"{verb} `{path}`（{note}）")
                    continue
                if fname == "background.js":
                    sub_items.append("重构 background.js 插件后台通信与跨页面消息调度")
                elif fname == "content.js":
                    sub_items.append("优化 content.js 页面内容抓取与元素选择器逻辑")
                elif fname in ("popup.js", "popup.html", "popup.css"):
                    sub_items.append(f"优化 {fname} 插件弹窗面板与交互样式")
                elif fname in ("monitors.html", "_monitor_form.html", "drawer.html"):
                    sub_items.append(f"升级 {fname} 监控管理与抽屉表单视图")
                elif fname in ("zh.json", "en.json", "i18n.js"):
                    sub_items.append(f"完善 {fname} 中英文多语言词条文案")
                elif fname == "app.css":
                    sub_items.append("统一 app.css 全局界面样式与排版布局")
                elif fname in ("format.js", "format.test.mjs", "store.js"):
                    sub_items.append(f"优化 {fname} 数据处理与状态管理，补充验证")
                elif fname == "handlers_monitors.go":
                    sub_items.append("新增/优化 handlers_monitors.go 监控项后端接口")
                elif fname == "router.go":
                    sub_items.append("注册 router.go 监控项路由规则")
                elif fname == "engine.go":
                    sub_items.append("调整 engine.go 调度引擎核心与执行周期")
                elif fname == "engine_test.go":
                    sub_items.append("补充 engine_test.go 调度引擎单元测试")
                elif fname in ("Dockerfile", "docker-compose.yml", ".dockerignore"):
                    sub_items.append(f"配置 {fname} 容器化构建与编排")
                elif lp.startswith("docs/"):
                    sub_items.append(f"更新 {fname} 技术与部署文档")
                elif fname == ".gitignore":
                    sub_items.append("完善 .gitignore 敏感文件与本地状态忽略规则")
                else:
                    action_name = "新增" if st == "A" else ("删除" if st == "D" else "更新")
                    sub_items.append(f"{action_name} `{path}`")

            for item in list(dict.fromkeys(sub_items)):
                lines.append(f"   - {item}")

        return lines

    def git_sync(
        self,
        project: pathlib.Path,
        tool: str = "agent",
        summary: Optional[str] = None,
        issues: Optional[List[Dict[str, str]]] = None,
        push: bool = True,
        auto_stage: bool = True,
        timeout: int = 15,
        scope: str = "all",
        root_causes: Optional[List[Dict[str, Any]]] = None,
        release_notes: Optional[List[str]] = None,
        file_notes: Optional[Dict[str, str]] = None,
        no_squash: bool = False,
    ) -> Dict[str, Any]:
        if scope not in ("all", "projection"):
            raise ValueError(f"unknown git_sync scope: {scope!r}")
        project = self.project_root(project)
        self.write_project_view(project)

        status = self.project_status(project)
        git_info = status.get("git", {})
        branch = git_info.get("branch") or "main"

        result: Dict[str, Any] = {
            "project": str(project),
            "branch": branch,
            "committed": False,
            "commit": None,
            "pushed": False,
            "push_error": None,
            "unstaged_sensitive": [],
        }

        if git_info.get("state") == "unknown":
            result["push_error"] = git_info.get("error", "unknown git state")
            return result

        git_env = dict(
            os.environ,
            GIT_TERMINAL_PROMPT="0",
            GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=10",
        )

        # scope="projection"(定时器)只提交 baton 自己生成的投影,绝不代人提交源码。
        # 做法是把暂存动作导向一个临时索引:先从 HEAD 读一份树,再只把投影路径加进去。
        # 这样下游的敏感文件过滤、密钥扫描、diff --cached 全都照旧走索引,
        # 而人真正的暂存区一个字节都不动 —— 用 git add + commit 则会把人已经
        # 暂存好的源码一并带走,等于换个形式重演"半成品被自动提交"。
        temp_index = None
        if scope == "projection":
            # 临时索引必须落在真正的 git 目录里。在 linked worktree 中 .git 是
            # 一个文件而非目录,拼 project/".git"/... 会得到非法路径,commit 直接失败。
            gitdir_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--absolute-git-dir"],
                                        capture_output=True, text=True, env=git_env, timeout=timeout)
            gitdir = pathlib.Path(gitdir_res.stdout.strip()) if gitdir_res.returncode == 0 else (project / ".git")
            temp_index = gitdir / f"baton-index-{os.getpid()}"
            git_env["GIT_INDEX_FILE"] = str(temp_index)
            subprocess.run(["git", "-C", str(project), "read-tree", "HEAD"], capture_output=True, env=git_env, timeout=timeout)
            for rel in BATON_META_PATHS:
                if (project / rel).exists():
                    # 投影被 .gitignore 忽略时 add 会失败,那正是期望结果:无可提交。
                    subprocess.run(["git", "-C", str(project), "add", "--", rel], capture_output=True, env=git_env, timeout=timeout)
        elif auto_stage:
            # 当执行全量发版推送 (scope="all" 且 push=True) 时，自动将本地累积的未推送 WIP 快照提交
            # 压缩 (Soft Reset) 回上游基线，确保最终只生成一个高标准的五段式发版 Commit
            if push and not no_squash:
                upstream_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--verify", "@{u}"],
                                              capture_output=True, text=True, env=git_env, timeout=timeout)
                upstream_sha = None
                if upstream_res.returncode == 0:
                    upstream_sha = upstream_res.stdout.strip()
                else:
                    origin_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--verify", f"origin/{branch}"],
                                                capture_output=True, text=True, env=git_env, timeout=timeout)
                    if origin_res.returncode == 0:
                        upstream_sha = origin_res.stdout.strip()

                if upstream_sha:
                    unpushed_log = subprocess.run(["git", "-C", str(project), "log", f"{upstream_sha}..HEAD", "--oneline"],
                                                  capture_output=True, text=True, env=git_env, timeout=timeout)
                    unpushed_lines = [l.strip() for l in unpushed_log.stdout.splitlines() if l.strip()]
                    if unpushed_lines and all(re.search(r"\b(wip|checkpoint|chore\(baton\))\b", l, re.I) for l in unpushed_lines):
                        subprocess.run(["git", "-C", str(project), "reset", "--soft", upstream_sha],
                                       capture_output=True, env=git_env, timeout=timeout)
            subprocess.run(["git", "-C", str(project), "add", "-A"], capture_output=True, env=git_env, timeout=timeout)

        try:
            return self._git_sync_staged(
                project, git_env, result, scope=scope, tool=tool, summary=summary,
                issues=issues, push=push, timeout=timeout, status=status, branch=branch,
                root_causes=root_causes, release_notes=release_notes, file_notes=file_notes,
            )
        finally:
            if temp_index is not None and temp_index.exists():
                temp_index.unlink()

    def _git_sync_staged(
        self,
        project: pathlib.Path,
        git_env: Dict[str, str],
        result: Dict[str, Any],
        *,
        scope: str,
        tool: str,
        summary: Optional[str],
        issues: Optional[List[Dict[str, str]]],
        push: bool,
        timeout: int,
        status: Dict[str, Any],
        branch: str,
        root_causes: Optional[List[Dict[str, Any]]] = None,
        release_notes: Optional[List[str]] = None,
        file_notes: Optional[Dict[str, str]] = None,
        no_squash: bool = False,
    ) -> Dict[str, Any]:
        # Layer 1: Automatically filter out and unstage blacklisted sensitive files (.env, .claude, etc.)
        unstaged = self.filter_staged_sensitive_files(project, git_env, timeout=timeout)
        if unstaged:
            result["unstaged_sensitive"] = unstaged

        # Layer 2: Deep secret scanning on staged diff
        secret_violation = self.scan_staged_diff_for_secrets(project, git_env, timeout=timeout)
        if secret_violation:
            subprocess.run(["git", "-C", str(project), "reset", "HEAD"], capture_output=True, env=git_env, timeout=timeout)
            rule_name, redacted, filepath = secret_violation
            result["push_error"] = f"SECURITY ALERT: Commit aborted. Detected potential secret ({rule_name}: `{redacted}`) in `{filepath}`."
            return result

        staged_check = subprocess.run(["git", "-C", str(project), "diff", "--cached", "--quiet"], capture_output=True, env=git_env, timeout=timeout)
        has_staged_changes = (staged_check.returncode != 0)

        if has_staged_changes:
            change_info = self._extract_git_changes(project, git_env, timeout=timeout)

            # Prevent spam commits when ONLY PROGRESS.md changed during auto sync
            is_auto_sync = (scope == "projection")
            if change_info["is_progress_only"] and is_auto_sync:
                subprocess.run(["git", "-C", str(project), "reset", "HEAD", "PROGRESS.md"], capture_output=True, env=git_env, timeout=timeout)
                return result

            open_issues = status.get("open_issues", [])
            resolved_in_args = [i for i in (issues or []) if i.get("status") == "resolved"]
            has_todos = bool(open_issues)
            tag = "[TODO]" if has_todos else "[DONE]"

            top_scopes = change_info["top_scopes"]
            scope_str = ", ".join(top_scopes[:3])
            file_count = len(change_info["non_meta_files"]) or len(change_info["all_files"])

            if is_auto_sync:
                # 范围既然只有投影,标题就该如实说是投影同步 —— 旧模板一律打
                # wip/[TODO],把测试完备的成品也标成半成品,语义是反的。
                subject = "chore(baton): 同步进度投影"
            else:
                clean_summary = (summary or "").strip() or "Update project state"
                if re.match(r"^[a-zA-Z]+(\([^\)]+\))?:", clean_summary):
                    if "[DONE]" not in clean_summary and "[TODO]" not in clean_summary:
                        subject = f"{clean_summary} {tag}"
                    else:
                        subject = clean_summary
                else:
                    primary_scope = top_scopes[0] if top_scopes else "core"
                    if "[DONE]" not in clean_summary and "[TODO]" not in clean_summary:
                        subject = f"feat({primary_scope}): {clean_summary} {tag}"
                    else:
                        subject = f"feat({primary_scope}): {clean_summary}"

            body_lines = [
                subject,
                "",
                f"Agent Tool: {tool}",
                f"Timestamp: {now_utc()}",
            ]

            # 五段式的 ① ② 段。这两段承载的是「为什么」与「对用户意味着什么」，
            # 从 git diff 里推导不出来 —— 只有干活的 agent 知道，所以它们是入参而非推断。
            # 不传就整段不出现：老调用方的输出结构一个字节都不变。
            body_lines.extend(self._format_root_causes(root_causes))
            body_lines.extend(self._format_release_notes(release_notes))

            body_lines.extend([
                "",
                f"## 📦 变更模块与统计（共 {file_count} 个文件）",
            ])
            if change_info["scope_counts"]:
                scope_breakdown = ", ".join(f"{k} ({v} 个文件)" for k, v in sorted(change_info["scope_counts"].items(), key=lambda x: x[1], reverse=True))
                body_lines.append(f"- 涉及领域: {scope_breakdown}")
            if change_info["stat_summary"]:
                body_lines.append(f"- 变动统计: {self._translate_stat_summary(change_info['stat_summary'])}")

            body_lines.append("")
            body_lines.append("### 📝 核心改动明细（代码级）：")
            body_lines.extend(self._format_chinese_change_details(change_info["all_files"], file_notes))

            if resolved_in_args:
                body_lines.extend(["", "## 🎯 已完成任务 ([DONE])"])
                for r in resolved_in_args:
                    body_lines.append(f"- [DONE] `{r.get('id')}`: {r.get('text')}")

            if open_issues:
                body_lines.extend(["", "## 📋 待办事项与接力任务 ([TODO])"])
                for o in open_issues:
                    body_lines.append(f"- [TODO] `{o.get('id')}`: {o.get('text')}")
            elif is_auto_sync:
                body_lines.extend(["", "## 📋 待办事项与接力任务 ([TODO])"])
                body_lines.append("- [TODO] 工作区未提交代码自动同步快照。")

            commit_msg = "\n".join(body_lines) + "\n"

            commit_res = subprocess.run(
                ["git", "-C", str(project), "commit", "-m", commit_msg],
                capture_output=True,
                text=True,
                env=git_env,
                timeout=timeout,
            )
            if commit_res.returncode == 0:
                result["committed"] = True
                head_res = subprocess.run(["git", "-C", str(project), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, env=git_env, timeout=timeout)
                result["commit"] = head_res.stdout.strip()
            else:
                result["push_error"] = f"commit failed: {commit_res.stderr.strip()}"
                return result

        if push:
            if not branch or branch in ("HEAD", "unknown"):
                result["push_error"] = "cannot push: detached HEAD or unknown branch"
                return result

            # If nothing was committed, check if local has unpushed commits
            if not result["committed"]:
                if scope == "projection":
                    # Projection scope only pushes what it committed; never push user's unpushed commits
                    return result
                ahead_check = subprocess.run(
                    ["git", "-C", str(project), "log", "@{u}..HEAD", "--oneline"],
                    capture_output=True,
                    text=True,
                    env=git_env,
                    timeout=timeout,
                )
                if ahead_check.returncode != 0 or not ahead_check.stdout.strip():
                    # Clean and not ahead, no push needed
                    return result

            remote_res = subprocess.run(["git", "-C", str(project), "remote"], capture_output=True, text=True, env=git_env, timeout=timeout)
            remotes = [r.strip() for r in remote_res.stdout.splitlines() if r.strip()]
            if not remotes:
                result["push_error"] = "no git remote configured"
                return result

            remote_name = "origin" if "origin" in remotes else remotes[0]

            push_res = subprocess.run(
                ["git", "-C", str(project), "push", remote_name, branch],
                capture_output=True,
                text=True,
                env=git_env,
                timeout=timeout,
            )
            if push_res.returncode == 0:
                result["pushed"] = True
            else:
                push_u_res = subprocess.run(
                    ["git", "-C", str(project), "push", "-u", remote_name, branch],
                    capture_output=True,
                    text=True,
                    env=git_env,
                    timeout=timeout,
                )
                if push_u_res.returncode == 0:
                    result["pushed"] = True
                else:
                    err_msg = (push_res.stderr or push_u_res.stderr or "").strip()
                    result["push_error"] = f"git push failed: {err_msg}"

        return result

    def sync_all_projects_git(self, push: bool = True) -> List[Dict[str, Any]]:
        results = []
        for proj in self.registered_projects():
            try:
                res = self.git_sync(proj, tool="baton-sync", summary="daily sync", push=push, scope="projection")
                results.append(res)
            except Exception as exc:
                results.append({"project": str(proj), "error": str(exc), "committed": False, "pushed": False})
        return results

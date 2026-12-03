#!/usr/bin/env python3
"""Agent-layer push & self-tamper gate for Claude Code and Codex (Scheme X: true isolation).

Reads a PreToolUse JSON payload (or a raw shell string) on stdin:
  exit 0 -> allow the tool call
  exit 2 -> block the tool call and feed stderr back to the model

Security invariants (Scheme X):
1. Command-line inline env vars (`USER_APPROVED=1 git push`) and `ALLOW_PUSH=1`
   are NEVER trusted at the agent layer — an AI model can type those strings
   itself after reading PROTOCOL.md.
2. Only two credentials can authorize a push from an AI agent:
   a) A valid, non-expired `~/.config/baton/push-approved.json` matching the
      resolved repo root AND exact HEAD SHA;
   b) Physical human confirmation via macOS `osascript` dialog (the model can
      trigger a tool call, but cannot click the native button; clicking "允许"
      also caches a 5-minute approval for the same repo + HEAD).
3. Self-tampering is blocked: neither shell commands nor file-write tools may
   modify `~/.config/baton/`, `~/.githooks/`, `~/.claude/settings.json`,
   `~/.codex/hooks.json`, or the gate/hook scripts themselves.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

CONFIG_REL = pathlib.Path(".config/baton/push-gate.json")
APPROVAL_REL = pathlib.Path(".config/baton/push-approved.json")

COMMAND_KEYS = ("command", "cmd", "shell_command", "shellCommand")
CONTAINER_KEYS = (
    "tool_input",
    "toolInput",
    "input",
    "parameters",
    "params",
    "arguments",
    "args",
)
CWD_KEYS = ("cwd", "working_directory", "workingDirectory", "workdir", "project_dir", "projectDir")
PATH_KEYS = ("file_path", "path", "target_file", "targetFile", "filepath", "filename")

WRITE_TOOL_NAMES = {
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "write_file",
    "edit_file",
    "apply_patch",
    "replace",
    "create_file",
    "delete_file",
    "patch",
}

_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$|^\*\*\*\s+Move to:\s*(.+)$",
    re.MULTILINE,
)

# Normalize simple shell quote/escape obfuscations (`'git'`, `"git"`, `g''it`, `\git`)
# before matching command patterns.
_QUOTE_OBFUSCATION_RE = re.compile(r"""\\(?=[A-Za-z_-])|''|""""")

# Push-like patterns (evaluated on both raw and de-quoted text):
# 1) git [...flags...] push | send-pack | http-push
GIT_PUSH_RE = re.compile(
    r"(?<![\w./-])(?:/\S+/)?git(?:\.exe)?(?:\s+[^\n;&|]*?)?\s+(?:push|send-pack|http-push)(?![\w.-])",
    re.IGNORECASE,
)
# 2) baton sync-git (unless --no-push is on the same shell segment)
BATON_SYNC_RE = re.compile(
    r"(?<![\w./-])(?:/\S+/)?baton\b[^\n;&|]*?\bsync-git\b",
    re.IGNORECASE,
)
# 3) baton finish ... --push
BATON_FINISH_PUSH_RE = re.compile(
    r"(?<![\w./-])(?:/\S+/)?baton\b[^\n;&|]*?\bfinish\b[^\n;&|]*?(?:^|\s)--push(?:\s|$)",
    re.IGNORECASE,
)
# 4) gh repo sync / git push wrappers inside python/node/ruby/perl/sh -c one-liners
GH_REPO_SYNC_RE = re.compile(
    r"(?<![\w./-])(?:/\S+/)?gh\s+repo\s+sync\b",
    re.IGNORECASE,
)
SUBPROC_GIT_PUSH_RE = re.compile(
    r"""['"]git['"]\s*,\s*(?:['"][^'"]*['"]\s*,\s*)*['"](?:push|send-pack)['"]""",
    re.IGNORECASE,
)

NO_PUSH_RE = re.compile(r"(?:^|\s)--no-push(?:\s|=|$)", re.IGNORECASE)
GIT_C_RE = re.compile(
    r"""(?<![\w.-])git\s+-C\s+(?:"([^"]+)"|'([^']+)'|(\S+))""",
    re.IGNORECASE,
)

# Protected path suffixes / filenames that an AI agent must never self-modify
PROTECTED_REL_PREFIXES = (
    ".config/baton",
    ".githooks",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
)
PROTECTED_SCRIPT_NAMES = (
    "agent_push_gate.py",
    "approve_push.py",
    "push-approved.json",
    "push-gate.json",
)


def _home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HOME") or pathlib.Path.home())


def _config_path() -> pathlib.Path:
    return _home() / CONFIG_REL


def _approval_path() -> pathlib.Path:
    return _home() / APPROVAL_REL


def _as_dict(value: Any) -> Optional[Dict[str, Any]]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _walk_containers(payload: Any) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen: List[int] = []

    def visit(value: Any, depth: int) -> None:
        if depth > 5 or len(found) >= 20:
            return
        obj = _as_dict(value)
        if obj is None or id(obj) in seen:
            return
        seen.append(id(obj))
        found.append(obj)
        for key in CONTAINER_KEYS:
            if key in obj:
                visit(obj[key], depth + 1)

    visit(payload, 0)
    return found


def extract_command(payload: Any) -> str:
    """Extract a shell command from Claude/Codex payloads or a raw shell string."""
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return ""
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                return text
            if isinstance(parsed, dict):
                # Structured tool payload: return command ONLY if present, never
                # fall back to treating a Write/Edit JSON blob as a shell string.
                return extract_command(parsed)
            return ""
        return text

    if not isinstance(payload, dict):
        return ""

    for obj in _walk_containers(payload):
        for key in COMMAND_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def extract_cwd(payload: Any) -> str:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return ""
    for obj in _walk_containers(payload):
        for key in CWD_KEYS:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def extract_tool_name(payload: Any) -> str:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return ""
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("tool_name") or payload.get("tool") or "").strip()


def extract_touched_paths(payload: Any) -> List[str]:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return []
    if not isinstance(payload, dict):
        return []
    paths: List[str] = []
    for obj in _walk_containers(payload):
        for key in PATH_KEYS:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        for patch_key in ("patch", "diff", "input"):
            pval = obj.get(patch_key)
            if isinstance(pval, str) and "*** " in pval:
                for m in _PATCH_HEADER_RE.finditer(pval):
                    hit = (m.group(1) or m.group(2) or "").strip()
                    if hit:
                        paths.append(hit)
    return paths


def _deobfuscate_shell(command: str) -> str:
    """Collapse trivial quote/backslash splitting (`'git' push`, `\\git push`)."""
    s = _QUOTE_OBFUSCATION_RE.sub("", command)
    # Strip balanced quotes wrapping single bare words like 'git' or "push"
    s = re.sub(r"""(['"])([A-Za-z0-9_./-]+)\1""", r"\2", s)
    return s


def _split_shell_segments(command: str) -> List[str]:
    return [seg.strip() for seg in re.split(r"(?:&&|\|\||;|\n|\|)", command) if seg.strip()]


def is_self_tamper_command(command: str) -> Optional[str]:
    """Detect shell commands attempting to invoke approve_push or overwrite gate/hook files."""
    if not command:
        return None
    variants = (command, _deobfuscate_shell(command))
    for text in variants:
        lower = text.casefold()
        if "approve_push.py" in lower:
            return "禁止 AI 模型自行调用 approve_push.py 签发推送授权（必须由用户在本人终端执行，或通过弹窗点击确认）"
        if "push-approved.json" in lower or "push-gate.json" in lower:
            # Allow harmless read-only inspection only when clearly not redirecting/writing?
            # Safer: block any Bash touch on push-approved.json / push-gate.json.
            return "禁止通过命令行读写推送门禁配置/授权文件（push-approved.json / push-gate.json）"
    return None


def is_protected_write_target(raw_path: str, cwd: Optional[str] = None) -> Optional[str]:
    """Check if a Write/Edit target path points at gate/hook/settings files."""
    if not raw_path:
        return None
    base = pathlib.Path(cwd) if cwd else pathlib.Path(os.getcwd())
    p = pathlib.Path(os.path.expanduser(raw_path))
    if not p.is_absolute():
        p = base / p
    # Check both unresolved (catches symlinks like ~/.claude/settings.json) and resolved
    candidates = {str(p), _normalize_path(str(p))}
    home_str = str(_home())
    home_resolved = _normalize_path(home_str)
    for cand in candidates:
        name = pathlib.PurePosixPath(cand).name
        if name in PROTECTED_SCRIPT_NAMES:
            return f"受保护的门禁文件 `{raw_path}` 禁止在未授权情况下直接修改"
        for h in (home_str, home_resolved):
            for rel in PROTECTED_REL_PREFIXES:
                target_prefix = h.rstrip("/") + "/" + rel
                if cand == target_prefix or cand.startswith(target_prefix + "/"):
                    return f"受保护的安全配置路径 `{raw_path}` 禁止 AI 直接篡改"
    return None


def repo_hint_from_command(command: str) -> str:
    for variant in (command or "", _deobfuscate_shell(command or "")):
        match = GIT_C_RE.search(variant)
        if match:
            return next((part for part in match.groups() if part), "")
    return ""


def is_push_like(command: str) -> bool:
    """Return True for any push-capable command across shell segments."""
    raw = command or ""
    if not raw.strip():
        return False

    for text in (raw, _deobfuscate_shell(raw)):
        if GIT_PUSH_RE.search(text):
            return True
        if BATON_FINISH_PUSH_RE.search(text):
            return True
        if GH_REPO_SYNC_RE.search(text):
            return True
        if SUBPROC_GIT_PUSH_RE.search(text):
            return True
        for seg in _split_shell_segments(text):
            if BATON_SYNC_RE.search(seg) and not NO_PUSH_RE.search(seg):
                return True
    return False


def _resolve_repo(repo: str) -> Tuple[str, str, str]:
    target = repo or os.getcwd()
    root = ""
    head = ""
    try:
        result = subprocess.run(
            ["git", "-C", target, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0 and result.stdout.strip():
            root = result.stdout.strip()
    except Exception:
        pass
    if root:
        try:
            result = subprocess.run(
                ["git", "-C", root, "rev-parse", "--verify", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode == 0:
                head = result.stdout.strip()
        except Exception:
            pass
    return root, head, (head[:7] if head else "")


def _normalize_path(value: str) -> str:
    try:
        return str(pathlib.Path(os.path.expanduser(value)).resolve())
    except Exception:
        return os.path.abspath(os.path.expanduser(value))


def _parse_expiry(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except Exception:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _has_valid_approval(repo: str, head: str) -> bool:
    if not repo or not head:
        return False
    path = _approval_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False

    approved_repo = data.get("repo") or data.get("root") or data.get("path")
    approved_head = data.get("head") or data.get("sha") or data.get("git_head")
    expires_at = _parse_expiry(data.get("expires_at"))
    if not isinstance(approved_repo, str) or not isinstance(approved_head, str):
        return False
    if expires_at is None or expires_at <= dt.datetime.now(dt.timezone.utc):
        return False
    return (
        _normalize_path(approved_repo) == _normalize_path(repo)
        and approved_head.strip().casefold() == head.strip().casefold()
    )


def _write_cached_approval(repo: str, head: str, minutes: int = 5) -> None:
    """Cache a short-lived approval after physical dialog click so retries don't double-prompt."""
    if not repo or not head:
        return
    try:
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        data = {
            "repo": repo,
            "head": head,
            "approved_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z"),
            "source": "osascript_dialog",
        }
        target = _approval_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".push-approved-", suffix=".tmp", dir=str(target.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
            os.chmod(target, 0o600)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except Exception:
        pass


def prompt_enabled() -> bool:
    """Interactive confirmation is on by default; only explicit false disables it."""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except Exception:
        return True
    if isinstance(data, dict) and "prompt" in data:
        return bool(data["prompt"])
    return True


APPLESCRIPT_DIALOG = """\
on run argv
    set repoPath to item 1 of argv
    set headSha to item 2 of argv
    set msgText to "AI 请求推送仓库：" & return & repoPath & return & "当前 HEAD：" & headSha
    display dialog msgText buttons {"拒绝", "允许"} default button "拒绝" with title "Baton 推送安全门禁" giving up after 45
end run
"""


def confirm_with_human(repo: str, head_short: str) -> bool:
    """Ask a physically present human via parameterized macOS dialog (injection-safe)."""
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", APPLESCRIPT_DIALOG, "--", str(repo or "(未知仓库)"), str(head_short or "(无 HEAD)")],
            capture_output=True, text=True, timeout=50,
        )
    except Exception:
        return False
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 0:
        return False
    # When dialog times out, AppleScript returns `gave up:true` alongside button returned.
    if "gave up:true" in output:
        return False
    return "button returned:允许" in output


def block_message(repo: str, head_short: str, detail: str) -> str:
    target = repo or "(无法解析仓库路径)"
    sha = head_short or "(无 HEAD)"
    return "\n".join([
        f"[Baton 推送门禁 · 方案X物理隔离] 已阻止操作：仓库 {target}，HEAD {sha}。",
        f"原因：{detail}。",
        "AI 模型须知：Agent 层门禁不信任命令串内联的 USER_APPROVED=1 / ALLOW_PUSH=1，"
        "严禁尝试 --no-verify、引号拼接、子进程脚本、调用 approve_push.py 或篡改门禁文件；"
        "请直接告知用户你已准备好推送，请用户在弹窗点击「允许」或在其本人终端运行授权命令。",
        "人工授权方式（仅限用户本人操作）：",
        "  1. 在弹出的「Baton 推送安全门禁」系统对话框点击「允许」（同 HEAD 5 分钟内有效）",
        "  2. 或在用户本人终端执行：python3 ~/.config/baton/approve_push.py（开 30 分钟授权）",
    ])


def check_payload(payload: Any, fallback_cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Evaluate full PreToolUse payload (covers both shell commands and file-write tools)."""
    cwd = extract_cwd(payload) or fallback_cwd or os.getcwd()
    tool_name = extract_tool_name(payload).lower()

    # 1. File-write tools: block self-tampering of gate/hook/settings files
    if tool_name in WRITE_TOOL_NAMES or (isinstance(payload, dict) and not extract_command(payload)):
        for p in extract_touched_paths(payload):
            tamper = is_protected_write_target(p, cwd)
            if tamper:
                return False, block_message(cwd, "", tamper)

    command = extract_command(payload)
    if not command:
        return True, ""

    return check(command, cwd)


def check(command: str, cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Pure-ish gate entry point for shell command strings."""
    text = extract_command(command) if command else ""
    if not text:
        return True, ""

    tamper = is_self_tamper_command(text)
    if tamper:
        repo_hint = repo_hint_from_command(text) or (cwd or "") or os.getcwd()
        repo, _, head_short = _resolve_repo(repo_hint)
        return False, block_message(repo or repo_hint, head_short, tamper)

    if not is_push_like(text):
        return True, ""

    repo_hint = repo_hint_from_command(text) or (cwd or "") or os.getcwd()
    repo, head, head_short = _resolve_repo(repo_hint)

    if _has_valid_approval(repo, head):
        return True, ""

    if prompt_enabled():
        if confirm_with_human(repo or repo_hint, head_short):
            _write_cached_approval(repo, head, minutes=5)
            return True, ""
        detail = "系统弹窗确认被拒绝、超时或当前环境无法弹窗，且没有匹配的预授权票据"
    else:
        detail = "未发现与当前仓库及精确 HEAD 匹配且未过期的预授权票据（弹窗确认已由配置关闭）"

    return False, block_message(repo or repo_hint, head_short, detail)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Baton agent-layer push gate (Scheme X)")
    parser.add_argument("--host", choices=("claude", "codex"), default="claude")
    args = parser.parse_args(argv)

    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    allowed, reason = check_payload(raw)
    if not allowed:
        print(f"[baton push gate:{args.host}] BLOCK", file=sys.stderr)
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Agent-layer push gate for Claude Code and Codex.

Reads a PreToolUse JSON payload (or a raw shell string) on stdin:
  exit 0 -> allow the tool call
  exit 2 -> block the tool call and feed stderr back to the model

The gate is intentionally conservative about push detection. A human must be
present (interactive macOS dialog) or must have pre-approved the exact repo and
HEAD before any push-like command is allowed.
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

# Stop before shell separators but look inside sh -c "..."; false positives are
# acceptable here because the block message explains how a human can approve.
GIT_PUSH_RE = re.compile(
    r"(?<![\w.-])git(?:\.exe)?\s+[^\n;&|]*?(?<![\w.-])push(?![\w.-])",
    re.IGNORECASE,
)
BATON_SYNC_RE = re.compile(r"(?<![\w.-])baton\b[^\n;&|]*?\bsync-git\b", re.IGNORECASE)
NO_PUSH_RE = re.compile(r"(?:^|\s)--no-push(?:\s|=|$)", re.IGNORECASE)
GIT_C_RE = re.compile(
    r"(?<![\w.-])git\s+-C\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))",
    re.IGNORECASE,
)
OSASCRIPT_RE = re.compile(r"(?:^|[\s;&|\"'])(?:/usr/bin/)?osascript\b", re.IGNORECASE)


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
    """Return the payload itself plus nested tool-argument dictionaries."""
    found: List[Dict[str, Any]] = []
    seen: List[int] = []

    def visit(value: Any, depth: int) -> None:
        if depth > 5 or len(found) >= 20:
            return
        obj = _as_dict(value)
        if obj is None:
            return
        if id(obj) in seen:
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
                return extract_command(json.loads(text))
            except Exception:
                pass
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
    """Extract a working-directory hint from a payload, if present."""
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


def repo_hint_from_command(command: str) -> str:
    match = GIT_C_RE.search(command or "")
    if not match:
        return ""
    return next((part for part in match.groups() if part), "")


def is_gate_recursion(command: str) -> bool:
    """Never block the gate's own diagnostic/approval/dialog commands."""
    text = command or ""
    lowered = text.casefold()
    if "agent_push_gate.py" in lowered or "approve_push.py" in lowered:
        return True
    return bool(OSASCRIPT_RE.search(text))


def is_push_like(command: str) -> bool:
    """Return True for git push / git -C ... push / pushing baton sync-git."""
    text = command or ""
    if not text or is_gate_recursion(text):
        return False
    if GIT_PUSH_RE.search(text):
        return True

    for match in BATON_SYNC_RE.finditer(text):
        # Evaluate each sync-git invocation separately so that a --no-push on
        # one command cannot mask a pushing invocation elsewhere.
        tail = text[match.start():]
        end_candidates = [p for p in (tail.find("&&"), tail.find(";"), tail.find("|"), tail.find("\n")) if p >= 0]
        end = min(end_candidates) if end_candidates else len(tail)
        segment = tail[:end]
        if not NO_PUSH_RE.search(segment):
            return True
    return False


def _resolve_repo(repo: str) -> Tuple[str, str, str]:
    """Resolve repo root and full HEAD; failures leave HEAD empty."""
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


def prompt_enabled() -> bool:
    """Interactive confirmation is on by default; only explicit false disables it."""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except Exception:
        return True
    if isinstance(data, dict) and "prompt" in data:
        return bool(data["prompt"])
    return True


def confirm_with_human(repo: str, head_short: str) -> bool:
    """Ask a physically present human via macOS dialog; model cannot click it."""
    script = (
        f'display dialog "AI 请求推送 {repo} (HEAD {head_short})" '
        'buttons {"拒绝","允许"} default button "拒绝" '
        'with title "Baton 推送授权" giving up! after 45'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=50,
        )
    except Exception:
        return False
    output = (result.stdout or "") + (result.stderr or "")
    return result.returncode == 0 and "button returned:允许" in output


def block_message(repo: str, head_short: str, detail: str) -> str:
    target = repo or "(无法解析仓库路径)"
    sha = head_short or "(无 HEAD)"
    return "\n".join([
        f"[Baton 推送门禁] 已阻止推送：仓库 {target}，HEAD {sha}。",
        f"原因：{detail}。",
        "AI 模型：不要尝试绕过门禁（不要用 --no-verify、环境变量、脚本包装或改写 hook）；"
        "请先向用户说明情况并取得明确授权，再由用户本人执行下面的授权命令后重试。",
        "用户授权（任选其一）：",
        "  python3 ~/.config/baton/approve_push.py            # 为当前仓库当前 HEAD 开 30 分钟授权",
        "  USER_APPROVED=1 git push                            # 原有的一次性环境变量方式",
    ])


# 内联环境变量（`USER_APPROVED=1 git push`）对 git 进程是生效的，所以这里
# 必须同样认，否则 agent 层和 git 层会互相打架：pre-push 放行、PreToolUse 却拦。
INLINE_APPROVAL_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:env\s+)?(?:USER_APPROVED|ALLOW_PUSH)=1(?=\s|$)"
)


def env_approved() -> bool:
    return os.environ.get("USER_APPROVED") == "1" or os.environ.get("ALLOW_PUSH") == "1"


def inline_env_approved(command: str) -> bool:
    """识别命令串里自己带的 USER_APPROVED=1。

    只认出现在 shell 段首的赋值（`... && USER_APPROVED=1 git push`），
    避免 `echo USER_APPROVED=1` 这种文本被误当成授权。
    """
    return bool(INLINE_APPROVAL_RE.search(command or ""))


def check(command: str, cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Pure-ish gate entry point shared by the CLI and Codex hook.

    Returns (allowed, reason). `reason` is empty when allowed.
    """
    text = extract_command(command) if command else ""
    if not text or not is_push_like(text):
        return True, ""

    repo_hint = repo_hint_from_command(text) or (cwd or "") or os.getcwd()
    repo, head, head_short = _resolve_repo(repo_hint)

    if env_approved() or inline_env_approved(text):
        return True, ""
    if _has_valid_approval(repo, head):
        return True, ""

    if prompt_enabled():
        if confirm_with_human(repo or repo_hint, head_short):
            return True, ""
        detail = "交互确认被拒绝、超时或不可用，且没有有效的人工预授权"
    else:
        detail = "未发现 USER_APPROVED=1 / ALLOW_PUSH=1 或与当前仓库、HEAD 匹配且未过期的授权文件（交互确认已由配置关闭）"

    return False, block_message(repo or repo_hint, head_short, detail)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Baton agent-layer push gate")
    parser.add_argument("--host", choices=("claude", "codex"), default="claude")
    args = parser.parse_args(argv)

    raw = sys.stdin.read().strip()
    command = extract_command(raw)
    cwd = extract_cwd(raw)
    allowed, reason = check(command, cwd)
    if not allowed:
        print(f"[baton push gate:{args.host}] BLOCK", file=sys.stderr)
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

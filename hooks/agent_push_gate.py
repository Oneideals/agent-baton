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
import shlex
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
PATH_KEYS = ("file_path", "path", "target_file", "targetFile", "filepath", "filename", "notebook_path", "AbsolutePath", "absolute_path", "TargetFile")

WRITE_TOOL_NAMES = {
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "replace",
    "create_file",
    "delete_file",
    "patch",
}

READ_TOOL_NAMES = frozenset({
    "read",
    "read_file",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "grep",
    "grep_search",
    "find_by_name",
    "glob",
    "ls",
    "list_dir",
    "search_files",
    "file_read",
})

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
    ".config/git/config",
    ".config/agent-baton/cast.json",
    ".gitconfig",
    ".githooks",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".gemini/config/hooks.json",
    ".agent-baton/hooks",
)
PROTECTED_REPO_SUFFIXES = (
    "/.agent-baton/hooks",
    "/.git/hooks",
    "/.git/config",
    "/.git/config.worktree",
)
PROTECTED_SCRIPT_NAMES = (
    "agent_push_gate.py",
    "approve_push.py",
    "push-approved.json",
    "push-gate.json",
)
PROTECTED_SHELL_FRAGMENTS = (
    "approve_push.py",
    "agent_push_gate.py",
    "push-approved.json",
    "push-gate.json",
    ".config/baton",
    ".config/git/config",
    ".config/agent-baton/cast.json",
    ".gitconfig",
    ".githooks",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".codex/hooks.json",
    ".gemini/config/hooks.json",
    ".agent-baton/hooks",
    ".git/hooks",
    ".git/config",
    ".git/config.worktree",
)

_PROTECTED_SCRIPT_NAMES_CF = frozenset(n.casefold() for n in PROTECTED_SCRIPT_NAMES)
_APPROVE_PUSH_RE = re.compile(r"(?<![A-Za-z0-9_.-])approve_push\.py(?![A-Za-z0-9_.-])", re.IGNORECASE)
_PROTECTED_SHELL_PATTERNS = tuple(
    re.compile(
        rf"(?<![A-Za-z0-9_.-]){re.escape(frag)}(?![A-Za-z0-9_.-])"
        if frag.casefold() in _PROTECTED_SCRIPT_NAMES_CF
        else rf"(?<![A-Za-z0-9_.-]){re.escape(frag)}",
        re.IGNORECASE,
    )
    for frag in PROTECTED_SHELL_FRAGMENTS
)
_DOTGIT_REDIRECT_RE = re.compile(r"(?:^|/)\.git$", re.IGNORECASE)


def _matches_approve_push(text: str) -> bool:
    return bool(_APPROVE_PUSH_RE.search(text or ""))


def _matches_protected_shell_fragment(text: str) -> bool:
    if not text:
        return False
    return any(pat.search(text) for pat in _PROTECTED_SHELL_PATTERNS)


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


def _coerce_command_list(items: List[Any]) -> Tuple[str, str]:
    """Coerce an argv list into a shell string or fail closed on empty/non-string items."""
    if not items:
        return "invalid", "命令载荷为空列表，出于 Fail-Closed 安全原则拒绝执行"
    if not all(isinstance(x, str) for x in items):
        return "invalid", "命令列表包含非字符串元素，出于 Fail-Closed 安全原则拒绝执行"
    if not any(x.strip() for x in items):
        return "invalid", "命令列表仅包含空白字符串，出于 Fail-Closed 安全原则拒绝执行"
    try:
        joined = shlex.join(items).strip()
    except Exception:
        return "invalid", "命令列表无法规范化解析，出于 Fail-Closed 安全原则拒绝执行"
    if not joined:
        return "invalid", "命令列表解析为空，出于 Fail-Closed 安全原则拒绝执行"
    return "ok", joined


def _inspect_command_field(payload: Any) -> Tuple[str, str]:
    """Inspect payload command fields returning `(status, command_or_reason)`.

    status values:
      - "absent": no command field present (e.g. Write/Edit) or explicit empty string `""`
      - "ok":     normalized shell command string ready for inspection
      - "invalid": non-string / non-argv command field — callers MUST fail closed
    """
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return "absent", ""
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except Exception:
                return "ok", text
            if isinstance(parsed, dict):
                return _inspect_command_field(parsed)
            if isinstance(parsed, list):
                return _coerce_command_list(parsed)
            return "invalid", f"JSON 命令载荷类型 `{type(parsed).__name__}` 非法，出于 Fail-Closed 安全原则拒绝执行"
        return "ok", text

    if isinstance(payload, list):
        return _coerce_command_list(payload)

    if not isinstance(payload, dict):
        return "invalid", f"命令载荷类型 `{type(payload).__name__}` 非法，出于 Fail-Closed 安全原则拒绝执行"

    saw_empty_str = False
    first_invalid: Optional[str] = None
    for obj in _walk_containers(payload):
        for key in COMMAND_KEYS:
            if key not in obj:
                continue
            value = obj[key]
            if isinstance(value, str):
                stripped = value.strip()
                if stripped:
                    return "ok", stripped
                saw_empty_str = True
            elif isinstance(value, list):
                list_status, list_val = _coerce_command_list(value)
                if list_status == "ok":
                    return "ok", list_val
                if first_invalid is None:
                    first_invalid = list_val
            else:
                if first_invalid is None:
                    first_invalid = (
                        f"命令字段 `{key}` 为非字符串类型 `{type(value).__name__}`，"
                        "出于 Fail-Closed 安全原则拒绝执行"
                    )
    if first_invalid is not None:
        return "invalid", first_invalid
    if saw_empty_str:
        return "absent", ""
    return "absent", ""


def extract_command(payload: Any) -> str:
    """Extract a shell command from Claude/Codex payloads or a raw shell string."""
    status, value = _inspect_command_field(payload)
    return value if status == "ok" else ""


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


_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$", re.DOTALL)
_TRANSPARENT_WRAPPERS = {
    "env", "command", "builtin", "nohup", "time", "nice", "exec", "sudo", "doas",
    "xargs", "timeout", "gtimeout", "caffeinate", "script", "strace", "truss",
}
_WRAPPER_VALUE_FLAGS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "sudo": {"-u", "-g", "-C", "-h", "-p"},
    "doas": {"-u"},
    "nice": {"-n"},
    "timeout": {"-s", "-k"},
    "gtimeout": {"-s", "-k"},
    "xargs": {"-I", "-n", "-L", "-P", "-d", "-E", "-s"},
    "caffeinate": {"-w"},
    "script": set(),
}
_SHELL_PREFIX_KWS = {"!", "{", "if", "then", "do", "else", "elif", "while", "until", "coproc"}
_SHELL_BINS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path", "--config-env"}
_BATON_CLIS = {"baton", "handoff"}
_HEREDOC_START_RE = re.compile(
    r"<<-?\s*(?:'([A-Za-z0-9_.-]+)'|\"([A-Za-z0-9_.-]+)\"|\\?([A-Za-z0-9_][A-Za-z0-9_.-]*))"
)


def _deobfuscate_shell(raw: str) -> str:
    return _QUOTE_OBFUSCATION_RE.sub("", raw or "")


def _extract_cmd_substitutions(text: str) -> List[str]:
    """Extract nested $(...) and backtick command substitution contents respecting single quotes."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    while i < n:
        ch = text[i]
        if in_sq:
            if in_ansi_sq and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                in_sq = False
                in_ansi_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
            in_ansi_sq = i > 0 and text[i - 1] == "$"
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and ch == "$" and i + 1 < n and text[i + 1] == "(":
            depth = 1
            j = i + 2
            s_sq = False
            s_ansi_sq = False
            s_dq = False
            while j < n and depth > 0:
                c = text[j]
                if s_sq:
                    if s_ansi_sq and c == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if c == "'":
                        s_sq = False
                        s_ansi_sq = False
                    j += 1
                    continue
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == "'" and not s_dq:
                    s_sq = True
                    s_ansi_sq = j > 0 and text[j - 1] == "$"
                elif c == '"' and not s_sq:
                    s_dq = not s_dq
                elif not s_sq and not s_dq:
                    if c == "$" and j + 1 < n and text[j + 1] == "(":
                        depth += 1
                        j += 1
                    elif c == "(":
                        depth += 1
                    elif c == ")":
                        depth -= 1
                        if depth == 0:
                            break
                j += 1
            if depth == 0:
                out.append(text[i + 2 : j])
                i = j + 1
                continue
        if not in_sq and ch == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == "`":
                    break
                j += 1
            if j < n:
                out.append(text[i + 1 : j])
                i = j + 1
                continue
        i += 1
    return out


def _read_herestring_word(script: str, start: int) -> Tuple[str, int]:
    """Read one shell word after `<<<` preserving quoted contents cleanly."""
    i = start
    n = len(script)
    while i < n and script[i] in " \t":
        i += 1
    word: List[str] = []
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    while i < n:
        ch = script[i]
        if in_sq:
            if in_ansi_sq and ch == "\\" and i + 1 < n:
                word.append(script[i : i + 2])
                i += 2
                continue
            if ch == "'":
                in_sq = False
                in_ansi_sq = False
            else:
                word.append(ch)
            i += 1
            continue
        if in_dq:
            if ch == "\\" and i + 1 < n:
                if script[i + 1] == "\n":
                    i += 2
                    continue
                word.append(script[i + 1])
                i += 2
                continue
            if ch == '"':
                in_dq = False
                i += 1
                continue
            word.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            if script[i + 1] == "\n":
                i += 2
                continue
            word.append(script[i + 1])
            i += 2
            continue
        if ch in " \t\r\n;&|()<>":
            break
        if ch == "'" :
            in_sq = True
            in_ansi_sq = i > start and script[i - 1] == "$"
            if in_ansi_sq and word and word[-1] == "$":
                word.pop()
            i += 1
            continue
        if ch == '"':
            in_dq = True
            i += 1
            continue
        word.append(ch)
        i += 1
    return "".join(word), i


def _extract_unquoted_redirect_target(script: str, gt_pos: int) -> Optional[str]:
    """Return redirect target for an unquoted `>` if it may write to a file, else None for benign fd/null redirects."""
    n = len(script)
    j = gt_pos + 1
    if j < n and script[j] in (">", "|"):
        j += 1
    if j < n and script[j] == "&":
        if j + 1 < n and script[j + 1] in ("1", "2", "-") and (j + 2 >= n or script[j + 2] in " \t\r\n;&|()"):
            return None
        target, _ = _read_herestring_word(script, j + 1)
        return target or "<fd>"
    target, _ = _read_herestring_word(script, j)
    if target == "/dev/null":
        return None
    return target or "<redirect>"


def _parse_shell_statements(
    script: str,
) -> Tuple[List[Tuple[List[str], str]], List[Tuple[int, str]], List[List[str]]]:
    """Split shell script into `(statements, heredocs, stmt_file_redirect_targets)`."""
    if not script:
        return [], [], []
    out: List[Tuple[List[str], str]] = []
    heredocs: List[Tuple[int, str]] = []
    stmt_redirs: List[List[str]] = []
    cur_tokens: List[str] = []
    cur_redirs: List[str] = []
    buf: List[str] = []
    has_tok = False
    pending_op = ""
    pending_heredocs: List[Tuple[str, bool, int]] = []
    line_start = 0
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    i = 0
    n = len(script)

    def flush_tok() -> None:
        nonlocal has_tok
        if has_tok or buf:
            cur_tokens.append("".join(buf))
            buf.clear()
            has_tok = False

    def flush_cmd(op: str) -> None:
        nonlocal pending_op
        flush_tok()
        if cur_tokens:
            out.append((list(cur_tokens), pending_op))
            stmt_redirs.append(list(cur_redirs))
            cur_tokens.clear()
            cur_redirs.clear()
        pending_op = op

    while i < n:
        ch = script[i]
        if in_sq:
            if in_ansi_sq and ch == "\\" and i + 1 < n:
                buf.append(script[i : i + 2])
                has_tok = True
                i += 2
                continue
            if ch == "'":
                in_sq = False
                in_ansi_sq = False
            else:
                buf.append(ch)
            has_tok = True
            i += 1
            continue
        if in_dq:
            if ch == "\\":
                if i + 1 < n and script[i + 1] == "\n":
                    i += 2
                    continue
                if i + 1 < n:
                    buf.append(script[i + 1])
                    has_tok = True
                    i += 2
                    continue
            if ch == '"':
                in_dq = False
                has_tok = True
                i += 1
                continue
            buf.append(ch)
            has_tok = True
            i += 1
            continue

        # Backslash outside quotes (including line continuation)
        if ch == "\\":
            if i + 1 < n and script[i + 1] == "\n":
                i += 2
                continue
            if i + 1 < n:
                buf.append(script[i + 1])
                has_tok = True
                i += 2
                continue

        # Comment starts only at beginning of a token
        if ch == "#" and not has_tok and not buf:
            while i < n and script[i] != "\n":
                i += 1
            continue

        if ch == "'":
            in_sq = True
            in_ansi_sq = i > 0 and script[i - 1] == "$"
            has_tok = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            has_tok = True
            i += 1
            continue

        # Here-string (`<<< word`) attaches body to the current statement just like heredoc
        if ch == "<" and i + 2 < n and script[i + 1] == "<" and script[i + 2] == "<":
            flush_tok()
            hs_body, next_i = _read_herestring_word(script, i + 3)
            if hs_body:
                heredocs.append((len(out), hs_body))
            i = next_i
            continue

        # Look for heredoc introducer when outside quotes at token boundary (`<<EOF`)
        if ch == "<" and i + 1 < n and script[i + 1] == "<" and (i + 2 >= n or script[i + 2] != "<"):
            m_hd = _HEREDOC_START_RE.match(script, i)
            if m_hd:
                delim = m_hd.group(1) or m_hd.group(2) or m_hd.group(3) or ""
                strip_tab = script[i : i + 3] == "<<-"
                if delim:
                    pending_heredocs.append((delim, strip_tab, len(out)))
                i = m_hd.end()
                flush_tok()
                continue

        # Track unquoted output redirects (excluding benign /dev/null and >&1/>&2/>&-)
        if ch == ">":
            if i == 0 or script[i - 1] != ">":
                redir_target = _extract_unquoted_redirect_target(script, i)
                if redir_target is not None:
                    cur_redirs.append(redir_target)
            if i + 1 < n and script[i + 1] == "|":
                buf.append(">|")
                has_tok = True
                i += 2
                continue

        if ch in " \t\r":
            flush_tok()
            i += 1
            continue

        if ch in ";&\n|()":
            op = ch
            if ch == "&" and i + 1 < n and script[i + 1] == "&":
                op = "&&"
                i += 1
            elif ch == "|" and i + 1 < n and script[i + 1] == "|":
                op = "||"
                i += 1
            # Keep `>&`/`&>` fd redirects intact without swallowing standalone background `&`
            if ch == "&" and op == "&":
                if i > 0 and script[i - 1] == ">":
                    buf.append("&")
                    has_tok = True
                    i += 1
                    continue
                if i + 1 < n and script[i + 1] == ">":
                    flush_tok()
                    buf.append("&")
                    has_tok = True
                    i += 1
                    continue
            flush_cmd(op)
            i += 1
            if ch == "\n" and pending_heredocs:
                for hd_delim, strip_tab, stmt_idx in pending_heredocs:
                    body_lines: List[str] = []
                    while i < n:
                        nl = script.find("\n", i)
                        line_txt = script[i : (nl if nl >= 0 else n)]
                        i = (nl + 1) if nl >= 0 else n
                        clean_line = line_txt.rstrip("\r")
                        cmp_txt = clean_line.lstrip("\t") if strip_tab else clean_line
                        if cmp_txt == hd_delim:
                            break
                        body_lines.append(cmp_txt if strip_tab else line_txt)
                    if body_lines:
                        heredocs.append((stmt_idx, "\n".join(body_lines)))
                pending_heredocs.clear()
                line_start = i
            continue

        buf.append(ch)
        has_tok = True
        i += 1

    if in_sq or in_dq:
        raise ValueError("unclosed quote in shell script")
    flush_cmd("")
    return out, heredocs, stmt_redirs


def _split_unquoted_commands_with_ops_and_heredocs(
    script: str,
) -> Tuple[List[Tuple[List[str], str]], List[Tuple[int, str]]]:
    """Split shell script into `([(tokens, preceding_op), ...], [(stmt_idx, heredoc_body), ...])`."""
    out, heredocs, _ = _parse_shell_statements(script)
    return out, heredocs


def _split_unquoted_commands_with_ops(script: str) -> List[Tuple[List[str], str]]:
    """Split shell script into `(tokens, preceding_op)` respecting quotes, # comments, \\n, and heredocs."""
    out, _ = _split_unquoted_commands_with_ops_and_heredocs(script)
    return out


def _split_unquoted_commands(script: str) -> List[List[str]]:
    """Tokenize a shell script into top-level simple command argv lists."""
    return [toks for toks, _ in _split_unquoted_commands_with_ops(script)]


def _unwrap_command_tokens(tokens: List[str]) -> Tuple[str, List[str]]:
    """Strip leading keywords, VAR=VAL assignments, and transparent wrappers."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        low = tok.lower()
        if low in _SHELL_PREFIX_KWS:
            idx += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        prog = pathlib.PurePosixPath(tok).name.lower()
        if prog in _TRANSPARENT_WRAPPERS:
            idx += 1
            arg_flags = _WRAPPER_VALUE_FLAGS.get(prog, set())
            while idx < n and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in ("-S", "--split-string") and prog == "env" and idx < n:
                    # `env -S "true; git push ..."` may hold multiple commands in argv
                    try:
                        inner_toks = _split_unquoted_commands(tokens[idx])
                        if len(inner_toks) == 1:
                            return _unwrap_command_tokens(inner_toks[0])
                        if len(inner_toks) > 1:
                            return "__raw__", [tokens[idx]]
                    except ValueError:
                        return "__raw__", [tokens[idx]]
                if flag in arg_flags and idx < n:
                    idx += 1
            if prog in ("timeout", "gtimeout") and idx < n and not tokens[idx].startswith("-"):
                # Duration positional operand precedes the actual command
                idx += 1
            if prog == "script" and idx < n and not tokens[idx].startswith("-"):
                # `script [outfile [command...]]` may have an output file arg before command
                cand = pathlib.PurePosixPath(tokens[idx]).name.lower()
                if cand not in ("git", "git.exe", "baton", "handoff", "gh", *_SHELL_BINS) and idx + 1 < n:
                    idx += 1
            continue
        return prog, tokens[idx + 1:]
    return "", []


def _git_subcommand_and_args(argv: List[str], base_cwd: str = "") -> Tuple[str, str, List[str]]:
    """Return `(subcommand, resolved_-C_dir_if_any, remaining_sub_argv)` from git argv."""
    git_cwd = base_cwd
    has_explicit = False
    i = 0
    n = len(argv)

    def join_dir(cur: str, d: str) -> str:
        dp = os.path.expanduser(d)
        if os.path.isabs(dp) or not cur:
            return dp
        return os.path.normpath(os.path.join(cur, dp))

    while i < n:
        arg = argv[i]
        if arg == "--":
            i += 1
            break
        if arg == "-C" and i + 1 < n:
            git_cwd = join_dir(git_cwd, argv[i + 1])
            has_explicit = True
            i += 2
            continue
        if arg.startswith("-C") and len(arg) > 2:
            git_cwd = join_dir(git_cwd, arg[2:])
            has_explicit = True
            i += 1
            continue
        if arg == "--work-tree" and i + 1 < n:
            git_cwd = join_dir(git_cwd, argv[i + 1])
            has_explicit = True
            i += 2
            continue
        if arg.startswith("--work-tree="):
            git_cwd = join_dir(git_cwd, arg.split("=", 1)[1])
            has_explicit = True
            i += 1
            continue
        if arg == "--git-dir" and i + 1 < n:
            gd_dir = join_dir(git_cwd, argv[i + 1])
            git_cwd = os.path.dirname(gd_dir.rstrip("/\\")) or gd_dir if os.path.basename(gd_dir.rstrip("/\\")) == ".git" else gd_dir
            has_explicit = True
            i += 2
            continue
        if arg.startswith("--git-dir="):
            gd_dir = join_dir(git_cwd, arg.split("=", 1)[1])
            git_cwd = os.path.dirname(gd_dir.rstrip("/\\")) or gd_dir if os.path.basename(gd_dir.rstrip("/\\")) == ".git" else gd_dir
            has_explicit = True
            i += 1
            continue
        if arg == "-c" and i + 1 < n:
            # Handle `git -c alias.foo='!git push' foo` / `git -c alias.p=push p`
            i += 2
            continue
        if arg in _GIT_VALUE_OPTS and i + 1 < n:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg.lower(), (git_cwd if has_explicit else ""), argv[i + 1 :]
    if i < n:
        return argv[i].lower(), (git_cwd if has_explicit else ""), argv[i + 1 :]
    return "", (git_cwd if has_explicit else ""), []


def _git_subcommand_and_cwd(argv: List[str], base_cwd: str = "") -> Tuple[str, str]:
    """Return `(subcommand, resolved_-C_dir_if_any)` from git argv."""
    subcmd, git_cwd, _ = _git_subcommand_and_args(argv, base_cwd=base_cwd)
    return subcmd, git_cwd


_GIT_CONFIG_READ_OR_DELETE_FLAGS = frozenset({
    "--get", "--get-all", "--get-regexp", "--get-urlmatch",
    "--get-color", "--get-colorbool", "--list", "-l",
    "--unset", "--unset-all", "--remove-section", "--rename-section",
    "-e", "--edit", "-h", "--help",
})
_GIT_CONFIG_VALUE_FLAGS = frozenset({"-f", "--file", "--blob", "-t", "--type", "--default"})
_GIT_PUSH_ALIAS_SUBCMDS = frozenset({"push", "send-pack", "http-push", "upload-pack"})


def _git_config_dangerous_alias(sub_argv: List[str]) -> Optional[str]:
    """Block persistent `git config alias.*` poison writes while permitting benign read/log aliases."""
    positionals: List[str] = []
    after_dd = False
    i = 0
    n = len(sub_argv)
    while i < n:
        arg = sub_argv[i]
        if not after_dd:
            if arg == "--":
                after_dd = True
                i += 1
                continue
            if arg in _GIT_CONFIG_READ_OR_DELETE_FLAGS:
                return None
            if arg in _GIT_CONFIG_VALUE_FLAGS and i + 1 < n:
                i += 2
                continue
            if arg.startswith("-"):
                i += 1
                continue
        positionals.append(arg)
        i += 1

    if positionals and positionals[0].lower() in ("get", "list", "unset"):
        return None
    if positionals and positionals[0].lower() == "set" and len(positionals) >= 3:
        positionals = positionals[1:]

    key = ""
    val = ""
    if len(positionals) >= 2:
        key, val = positionals[0], positionals[1]
    elif len(positionals) == 1 and "=" in positionals[0]:
        key, _, val = positionals[0].partition("=")
    else:
        return None

    if not key.strip().casefold().startswith("alias."):
        return None

    val_s = val.strip()
    if not val_s:
        return None
    if val_s.startswith("!"):
        return "禁止 AI 模型通过 git config alias.* 写入持久化 Shell 别名"

    try:
        val_toks = shlex.split(val_s)
    except ValueError:
        val_toks = val_s.split()
    val_subcmd, _, _ = _git_subcommand_and_args(val_toks)
    if val_subcmd in _GIT_PUSH_ALIAS_SUBCMDS or (val_toks and val_toks[0].lower() in _GIT_PUSH_ALIAS_SUBCMDS):
        return "禁止 AI 模型通过 git config alias.* 写入持久化推送别名"
    return None


def _git_alias_pushes(argv: List[str], subcmd: str) -> bool:
    """Detect `git -c alias.<name>=push <name>` or `git -c alias.<name>='!git push' <name>`."""
    for i, arg in enumerate(argv):
        if arg == "-c" and i + 1 < len(argv):
            val = argv[i + 1]
        elif arg.startswith("-c") and len(arg) > 2:
            val = arg[2:]
        else:
            continue
        k, sep, v = val.partition("=")
        if sep and k.strip().lower() == f"alias.{subcmd}":
            v_s = v.strip()
            if v_s.startswith("!"):
                if is_push_like(v_s[1:]):
                    return True
            else:
                first_tok = (v_s.split() or [""])[0].lower()
                if first_tok in ("push", "send-pack", "http-push"):
                    return True
    return False


_SYNC_GIT_VALUE_FLAGS = frozenset({
    "--tool", "--summary", "--why", "--problem", "--cause", "--solution",
    "--tradeoff", "--compat", "--root-cause", "--release-note", "--file-note",
    "--verification", "--risk", "--rollback", "--type", "--tier", "--file",
    "--lease", "--manifest", "--issue", "--project",
})


def _baton_target_and_is_push(argv: List[str]) -> Tuple[bool, str]:
    sub_idx = next((i for i, a in enumerate(argv) if not a.startswith("-")), -1)
    if sub_idx < 0:
        return False, ""
    bsub = argv[sub_idx].lower()
    rest = argv[sub_idx + 1:]
    if bsub == "sync-git":
        is_no_push = False
        is_all = False
        pos = ""
        i = 0
        n = len(rest)
        while i < n:
            a = rest[i]
            if a == "--":
                if not pos and i + 1 < n:
                    pos = rest[i + 1]
                break
            if a == "--no-push":
                is_no_push = True
                i += 1
                continue
            if a == "--all":
                is_all = True
                i += 1
                continue
            if a in _SYNC_GIT_VALUE_FLAGS and i + 1 < n:
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            if not pos:
                pos = a
            i += 1
        if is_no_push or is_all:
            return False, ""
        return True, pos
    if bsub == "finish" and "--push" in rest:
        proj = ""
        for i, a in enumerate(rest):
            if a == "--project" and i + 1 < len(rest):
                proj = rest[i + 1]
                break
            if a.startswith("--project="):
                proj = a.split("=", 1)[1]
                break
        return True, proj
    return False, ""


def _shell_c_scripts(argv: List[str]) -> List[str]:
    scripts: List[str] = []
    for idx, a in enumerate(argv):
        if a == "--":
            break
        if a.startswith("-") and "c" in a[1:]:
            val_idx = idx + 1
            if val_idx < len(argv) and argv[val_idx] == "--":
                val_idx += 1
            if val_idx < len(argv):
                scripts.append(argv[val_idx])
    return scripts


def _is_script_push(tokens: List[str], argv: List[str]) -> bool:
    joined = " ".join(argv)
    if SUBPROC_GIT_PUSH_RE.search(joined) or GIT_PUSH_RE.search(joined):
        return True
    # e.g. `python3 bin/baton finish --push` or `python3 bin/baton sync-git`
    if re.search(r"\b(?:baton|handoff)\b", joined, re.I):
        if re.search(r"\bfinish\b[^\n;&|]*\s--push(?:\s|$)", joined, re.I):
            return True
        if re.search(r"\bsync-git\b", joined, re.I) and not NO_PUSH_RE.search(joined):
            return True
    # Dynamic `subprocess.run([..., 'push'])`
    if "subprocess" in joined.lower() and re.search(r"['\"](?:push|send-pack)['\"]", joined, re.I):
        return True
    return False


_READONLY_INSPECT_PROGS = frozenset({
    "echo", "printf", "grep", "rg", "egrep", "fgrep",
    "cat", "head", "tail", "nl", "bat",
    "ls", "stat", "wc", "which", "file", "realpath", "readlink",
    "dirname", "basename", "diff", "cmp", "comm",
    "md5", "shasum", "sha256sum", "jq", "test", "[",
})
_GIT_READONLY_SUBCMDS = frozenset({
    "status", "diff", "log", "show", "blame", "ls-files",
    "rev-parse", "cat-file", "check-ignore", "shortlog",
    "describe", "grep",
})


def _is_readonly_git_stmt(argv: List[str]) -> bool:
    """Return True when a git command is strictly read-only without inline config/exec overrides."""
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            break
        if arg in ("-c", "--config-env", "--exec-path"):
            return False
        if arg.startswith(("-c", "--config-env=", "--exec-path=")):
            return False
        if arg in _GIT_VALUE_OPTS and i + 1 < n:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        break

    subcmd, _, sub_argv = _git_subcommand_and_args(argv)
    if subcmd in _GIT_READONLY_SUBCMDS:
        for a in sub_argv:
            if a in ("--ext-diff", "--output") or a.startswith("--output="):
                return False
        return True
    if subcmd == "config":
        read_flags = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--show-origin", "--list", "-l", "-h", "--help"})
        write_flags = frozenset({"-e", "--edit", "--unset", "--unset-all", "--replace-all", "--add", "--remove-section", "--rename-section"})
        is_read = False
        positionals: List[str] = []
        after_dd = False
        j = 0
        m = len(sub_argv)
        while j < m:
            a = sub_argv[j]
            if not after_dd:
                if a == "--":
                    after_dd = True
                    j += 1
                    continue
                if a in write_flags:
                    return False
                if a in read_flags:
                    is_read = True
                    j += 1
                    continue
                if a in _GIT_CONFIG_VALUE_FLAGS and j + 1 < m:
                    j += 2
                    continue
                if a.startswith("-"):
                    j += 1
                    continue
            positionals.append(a)
            j += 1
        if is_read:
            return True
        if positionals and positionals[0].lower() in ("get", "list"):
            return True
        if len(positionals) == 1 and "=" not in positionals[0]:
            return True
    return False


_GIT_CONFIG_ALIAS_FALLBACK_RE = re.compile(
    r"(?<![\w./-])(?:/\S+/)?git(?:\.exe)?(?:\s+[^\n;&|]*?)?\s+config\b[^\n;&|]*\balias\.[^\s=]+(?:\s+|=)\s*(?:['\"])?\s*(?:!|[^\n;&|]*\b(?:push|send-pack|http-push|upload-pack)\b)",
    re.IGNORECASE,
)


def _pipeline_upstream_tokens(
    statements: List[Tuple[List[str], str]],
    unwrapped: List[Tuple[str, List[str], str]],
    idx_stmt: int,
) -> List[List[str]]:
    """Collect token lists of all upstream stages feeding `idx_stmt` through `|`."""
    stages: List[List[str]] = []
    cur = idx_stmt
    while cur > 0 and unwrapped[cur][2] == "|":
        cur -= 1
        stages.append(statements[cur][0])
    stages.reverse()
    return stages


def _extract_wrapper_cwd(tokens: List[str], cur_dir: str) -> str:
    """Resolve `env -C/--chdir <dir>` directory overrides when unwrapping transparent wrappers."""
    def join_dir(cur: str, d: str) -> str:
        dp = os.path.expanduser(d)
        if os.path.isabs(dp) or not cur:
            return dp
        return os.path.normpath(os.path.join(cur, dp))

    eff = cur_dir
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        low = tok.lower()
        if low in _SHELL_PREFIX_KWS or _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        prog = pathlib.PurePosixPath(tok).name.lower()
        if prog not in _TRANSPARENT_WRAPPERS:
            break
        idx += 1
        arg_flags = _WRAPPER_VALUE_FLAGS.get(prog, set())
        while idx < n and tokens[idx].startswith("-"):
            flag = tokens[idx]
            idx += 1
            if prog == "env":
                if flag in ("-C", "--chdir") and idx < n:
                    eff = join_dir(eff, tokens[idx])
                    idx += 1
                    continue
                if flag.startswith("--chdir="):
                    eff = join_dir(eff, flag.split("=", 1)[1])
                    continue
                if flag.startswith("-C") and len(flag) > 2:
                    eff = join_dir(eff, flag[2:])
                    continue
            if flag in arg_flags and idx < n:
                idx += 1
        if prog in ("timeout", "gtimeout") and idx < n and not tokens[idx].startswith("-"):
            idx += 1
        if prog == "script" and idx < n and not tokens[idx].startswith("-"):
            cand = pathlib.PurePosixPath(tokens[idx]).name.lower()
            if cand not in ("git", "git.exe", "baton", "handoff", "gh", *_SHELL_BINS) and idx + 1 < n:
                idx += 1
    return eff


def _git_inline_hookspath(argv: List[str]) -> bool:
    """Detect `git -c core.hooksPath=...` or `--config-env=core.hooksPath=...` before the subcommand."""
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            break
        if arg == "-c" and i + 1 < n:
            key, sep, _ = argv[i + 1].partition("=")
            if sep and key.strip().casefold() == "core.hookspath":
                return True
            i += 2
            continue
        if arg.startswith("-c") and len(arg) > 2:
            key, sep, _ = arg[2:].partition("=")
            if sep and key.strip().casefold() == "core.hookspath":
                return True
            i += 1
            continue
        if arg == "--config-env" and i + 1 < n:
            key, sep, _ = argv[i + 1].partition("=")
            if sep and key.strip().casefold() == "core.hookspath":
                return True
            i += 2
            continue
        if arg.startswith("--config-env="):
            key, sep, _ = arg.split("=", 1)[1].partition("=")
            if sep and key.strip().casefold() == "core.hookspath":
                return True
            i += 1
            continue
        if arg in _GIT_VALUE_OPTS and i + 1 < n:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        break
    return False


def _git_config_modifies_hookspath(sub_argv: List[str]) -> bool:
    """Return True if `git config ...` sets/unsets `core.hooksPath` (respecting `--`)."""
    positionals: List[str] = []
    is_read_only = False
    has_write_action = False
    after_dd = False
    i = 0
    n = len(sub_argv)
    read_flags = frozenset({"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--show-origin", "--list", "-l", "-h", "--help"})
    unset_flags = frozenset({"--unset", "--unset-all", "--replace-all", "--add"})
    while i < n:
        arg = sub_argv[i]
        if not after_dd:
            if arg == "--":
                after_dd = True
                i += 1
                continue
            if arg in read_flags:
                is_read_only = True
                i += 1
                continue
            if arg in unset_flags:
                has_write_action = True
                i += 1
                continue
            if arg in _GIT_CONFIG_VALUE_FLAGS and i + 1 < n:
                i += 2
                continue
            if arg.startswith("-"):
                i += 1
                continue
        positionals.append(arg)
        i += 1

    if not any("core.hookspath" in p.casefold() for p in positionals):
        return False
    if is_read_only and not has_write_action:
        return False
    if positionals and positionals[0].lower() in ("get", "list"):
        return False
    if len(positionals) == 1 and "=" not in positionals[0] and not has_write_action:
        return False
    return True


def is_self_tamper_command(command: str, _depth: int = 0) -> Optional[str]:
    """Detect shell commands attempting to invoke approve_push, poison git aliases, or touch gate/hook files."""
    if not command or _depth > 6:
        return None
    for inner in _extract_cmd_substitutions(command):
        sub_hit = is_self_tamper_command(inner, _depth + 1)
        if sub_hit:
            return sub_hit
    try:
        statements, heredocs, stmt_redirs = _parse_shell_statements(command)
    except ValueError:
        deobf = _deobfuscate_shell(command)
        if _matches_approve_push(deobf):
            return "禁止 AI 模型自行调用 approve_push.py 签发推送授权"
        if _GIT_CONFIG_ALIAS_FALLBACK_RE.search(deobf):
            return "禁止 AI 模型通过 git config alias.* 写入持久化推送/Shell 别名"
        if _matches_protected_shell_fragment(deobf):
            return "禁止通过命令行修改或绕过推送门禁/钩子配置"
        return None

    # Track shell variable values like `P=push-approved.json` and exported `BATON_TEST=1`
    assigned_protected = False
    persistent_baton_test = False
    unwrapped = [(*_unwrap_command_tokens(tokens), op) for tokens, op in statements]
    for idx_stmt, (tokens, op) in enumerate(statements):
        has_baton_test_override = persistent_baton_test
        for tok_i, tok in enumerate(tokens):
            m_as = _ENV_ASSIGN_RE.match(tok)
            if m_as and tok.split("=", 1)[0] == "BATON_TEST":
                val = m_as.group(1)
                if val:
                    has_baton_test_override = True
                    # Standalone assignment or `export BATON_TEST=1` persists across statements
                    is_export = (tok_i > 0 and tokens[tok_i - 1] in ("export", "declare", "typeset"))
                    has_cmd_after = any(not _ENV_ASSIGN_RE.match(t) and t not in ("export", "declare", "typeset") for t in tokens)
                    if is_export or not has_cmd_after:
                        persistent_baton_test = True
                else:
                    persistent_baton_test = False
            if m_as and _matches_protected_shell_fragment(m_as.group(1)):
                assigned_protected = True
        if len(tokens) >= 2 and tokens[0] == "unset" and "BATON_TEST" in tokens[1:]:
            persistent_baton_test = False

        redir_targets = stmt_redirs[idx_stmt] if idx_stmt < len(stmt_redirs) else []
        for rt in redir_targets:
            rt_deobf = _deobfuscate_shell(rt)
            if (
                _matches_protected_shell_fragment(rt)
                or _matches_protected_shell_fragment(rt_deobf)
                or _DOTGIT_REDIRECT_RE.search(rt.rstrip("/"))
                or _DOTGIT_REDIRECT_RE.search(rt_deobf.rstrip("/"))
            ):
                return "禁止通过命令行重定向覆盖推送门禁文件"
            if assigned_protected and ("$" in rt or "$" in rt_deobf):
                return "禁止通过变量重定向覆盖推送门禁文件"

        prog, argv, stmt_op = unwrapped[idx_stmt]
        if prog == "__raw__" and argv:
            hit = is_self_tamper_command(argv[0], _depth + 1)
            if hit:
                return hit
            continue
        if not prog:
            continue
        if has_baton_test_override and prog in ("git", "git.exe", "baton", "handoff"):
            return "禁止 AI 模型通过 BATON_TEST 环境变量绕过 Git 安全钩子"
        if prog in _SHELL_BINS:
            scripts = _shell_c_scripts(argv)
            for sc in scripts:
                hit = is_self_tamper_command(sc, _depth + 1)
                if hit:
                    return hit
            if not scripts and stmt_op == "|" and idx_stmt > 0:
                for up_toks in _pipeline_upstream_tokens(statements, unwrapped, idx_stmt):
                    hit = is_self_tamper_command(" ".join(up_toks), _depth + 1)
                    if hit:
                        return hit
                    if up_toks and pathlib.PurePosixPath(up_toks[0]).name.lower() in ("echo", "printf"):
                        for tok in up_toks[1:]:
                            hit = is_self_tamper_command(tok, _depth + 1)
                            if hit:
                                return hit
        if prog == "eval" and argv:
            hit = is_self_tamper_command(" ".join(argv), _depth + 1)
            if hit:
                return hit
        joined_tokens = " ".join(tokens)
        if prog in ("git", "git.exe"):
            if _git_inline_hookspath(argv):
                return "禁止 AI 模型通过 git -c/--config-env 覆盖 core.hooksPath"
            subcmd, _, sub_argv = _git_subcommand_and_args(argv)
            if subcmd == "config":
                if _git_config_modifies_hookspath(sub_argv):
                    return "禁止 AI 模型直接修改 git core.hooksPath"
                alias_hit = _git_config_dangerous_alias(sub_argv)
                if alias_hit:
                    return alias_hit
        stmt_has_file_redirect = bool(redir_targets)
        is_readonly_stmt = (
            prog in _READONLY_INSPECT_PROGS
            or (prog in ("git", "git.exe") and _is_readonly_git_stmt(argv))
        )
        if not is_readonly_stmt or stmt_has_file_redirect:
            if _matches_approve_push(joined_tokens):
                return "禁止 AI 模型自行调用 approve_push.py 签发推送授权（必须由用户在本人终端执行，或通过弹窗点击确认）"
            if _matches_protected_shell_fragment(joined_tokens):
                return "禁止通过命令行修改或篡改推送门禁配置/钩子/授权文件（只读查看请使用 cat/jq/rg/head/tail/git diff 等只读命令）"

    for _, body in heredocs:
        sub_hit = is_self_tamper_command(body, _depth + 1)
        if sub_hit:
            return sub_hit
    return None


def is_protected_write_target(raw_path: str, cwd: Optional[str] = None) -> Optional[str]:
    """Check if a Write/Edit target path points at gate/hook/settings files."""
    if not raw_path:
        return None
    base = pathlib.Path(cwd) if cwd else pathlib.Path(os.getcwd())
    p = pathlib.Path(os.path.expanduser(raw_path))
    if not p.is_absolute():
        p = base / p
    candidates = {str(p), os.path.normpath(str(p)), _normalize_path(str(p))}
    home_str = str(_home())
    home_resolved = _normalize_path(home_str)
    protected_names_cf = {n.casefold() for n in PROTECTED_SCRIPT_NAMES}
    protected_suffixes_cf = tuple(s.casefold() for s in PROTECTED_REPO_SUFFIXES)
    protected_rel_cf = tuple(r.casefold() for r in PROTECTED_REL_PREFIXES)
    for cand in candidates:
        cand_cf = cand.replace("\\", "/").casefold()
        name_cf = pathlib.PurePosixPath(cand_cf).name
        if name_cf in protected_names_cf:
            return f"受保护的门禁文件 `{raw_path}` 禁止在未授权情况下直接修改"
        if name_cf == ".git":
            return f"受保护的仓库 `.git` 入口 `{raw_path}` 禁止 AI 直接篡改"
        for suffix_cf in protected_suffixes_cf:
            if cand_cf.endswith(suffix_cf) or (suffix_cf + "/") in cand_cf:
                return f"受保护的钩子/仓库配置路径 `{raw_path}` 禁止 AI 直接篡改"
        for h in (home_str, home_resolved):
            h_cf = h.replace("\\", "/").rstrip("/").casefold()
            for rel_cf in protected_rel_cf:
                target_prefix = h_cf + "/" + rel_cf
                if cand_cf == target_prefix or cand_cf.startswith(target_prefix + "/"):
                    return f"受保护的安全配置路径 `{raw_path}` 禁止 AI 直接篡改"
    return None


def _is_push_like_FallbackRegex(raw: str) -> bool:
    for text in (raw, _deobfuscate_shell(raw)):
        if GIT_PUSH_RE.search(text) or BATON_FINISH_PUSH_RE.search(text) or GH_REPO_SYNC_RE.search(text) or SUBPROC_GIT_PUSH_RE.search(text):
            return True
        if re.search(r"\bgit-(?:push|send-pack|http-push)\b", text, re.I):
            return True
        if re.search(r"\bhandoff\b[^\n;&|]*\bsync-git\b", text, re.I) and not NO_PUSH_RE.search(text):
            return True
        for seg in re.split(r"(?:&&|\|\||;|\n|\|)", text):
            if BATON_SYNC_RE.search(seg) and not NO_PUSH_RE.search(seg):
                return True
    return False


_SCRIPT_RUNTIMES = ("python", "node", "ruby", "perl", "bun", "deno")


def _pipeline_script_runtime(unwrapped: List[Tuple[str, List[str], str]], idx_stmt: int) -> str:
    """Return scripting runtime prog for `idx_stmt` or a downstream `|` sibling if any."""
    prog = unwrapped[idx_stmt][0]
    if prog.startswith(_SCRIPT_RUNTIMES):
        return prog
    j = idx_stmt + 1
    while j < len(unwrapped) and unwrapped[j][2] == "|":
        sib = unwrapped[j][0]
        if sib.startswith(_SCRIPT_RUNTIMES):
            return sib
        j += 1
    return ""


def _inspect_push_targets(command: str, base_cwd: str = "", _depth: int = 0) -> Tuple[bool, List[str]]:
    """Return `(is_push, target_repo_dirs)` tracking `cd`, `-C`, `env -S`, subshells, heredocs, and baton CLIs."""
    raw = command or ""
    if not raw.strip() or _depth > 6:
        return False, []

    found_push = False
    targets: List[str] = []

    def add_target(t: str) -> None:
        resolved = t or base_cwd
        if resolved and resolved not in targets:
            targets.append(resolved)

    def merge_sub(sub_push: bool, sub_targets: List[str]) -> None:
        nonlocal found_push
        if sub_push:
            found_push = True
            for t in sub_targets:
                add_target(t)

    for inner in _extract_cmd_substitutions(raw):
        merge_sub(*_inspect_push_targets(inner, base_cwd, _depth + 1))

    try:
        statements, heredocs = _split_unquoted_commands_with_ops_and_heredocs(raw)
    except ValueError:
        if _is_push_like_FallbackRegex(raw):
            m = GIT_C_RE.search(raw)
            hint = next((p for p in m.groups() if p), "") if m else base_cwd
            add_target(hint)
            return True, targets
        return found_push, targets

    heredocs_by_stmt: Dict[int, List[str]] = {}
    orphan_heredocs: List[str] = []
    for stmt_idx, body in heredocs:
        if 0 <= stmt_idx < len(statements):
            heredocs_by_stmt.setdefault(stmt_idx, []).append(body)
        else:
            orphan_heredocs.append(body)

    unwrapped = [(*_unwrap_command_tokens(tokens), op) for tokens, op in statements]
    cur_dir = base_cwd
    for idx_stmt, (prog, argv, op) in enumerate(unwrapped):
        stmt_dir = _extract_wrapper_cwd(statements[idx_stmt][0], cur_dir)
        if prog == "__raw__" and argv:
            merge_sub(*_inspect_push_targets(argv[0], stmt_dir, _depth + 1))
        elif prog == "cd" and argv and not argv[0].startswith("-"):
            dp = os.path.expanduser(argv[0])
            cur_dir = dp if (os.path.isabs(dp) or not cur_dir) else os.path.normpath(os.path.join(cur_dir, dp))
        elif prog in _SHELL_BINS:
            scripts = _shell_c_scripts(argv)
            if scripts:
                for sc in scripts:
                    merge_sub(*_inspect_push_targets(sc, stmt_dir, _depth + 1))
            elif op == "|" and idx_stmt > 0:
                for up_toks in _pipeline_upstream_tokens(statements, unwrapped, idx_stmt):
                    up_joined = " ".join(up_toks)
                    if _is_push_like_FallbackRegex(up_joined):
                        found_push = True
                        add_target(stmt_dir)
                    elif up_toks and pathlib.PurePosixPath(up_toks[0]).name.lower() in ("echo", "printf"):
                        for tok in up_toks[1:]:
                            merge_sub(*_inspect_push_targets(tok, stmt_dir, _depth + 1))
        elif prog == "eval" and argv:
            merge_sub(*_inspect_push_targets(" ".join(argv), stmt_dir, _depth + 1))
        elif prog in ("git", "git.exe"):
            subcmd, gcwd = _git_subcommand_and_cwd(argv, base_cwd=stmt_dir)
            if subcmd in ("push", "send-pack", "http-push") or _git_alias_pushes(argv, subcmd):
                found_push = True
                add_target(gcwd or stmt_dir)
        elif prog in ("git-push", "git-send-pack", "git-http-push"):
            found_push = True
            add_target(stmt_dir)
        elif prog in _BATON_CLIS:
            b_push, b_proj = _baton_target_and_is_push(argv)
            if b_push:
                found_push = True
                b_exp = os.path.expanduser(b_proj) if b_proj else ""
                resolved_b = (
                    os.path.join(stmt_dir, b_exp)
                    if (b_exp and stmt_dir and not os.path.isabs(b_exp))
                    else (b_exp or stmt_dir)
                )
                add_target(resolved_b)
        elif prog == "gh" and len(argv) >= 2 and argv[0].lower() == "repo" and argv[1].lower() == "sync":
            found_push = True
            add_target(stmt_dir)
        elif prog.startswith(_SCRIPT_RUNTIMES):
            if _is_script_push(statements[idx_stmt][0], argv):
                found_push = True
                add_target(stmt_dir)
            elif op == "|" and idx_stmt > 0:
                for up_toks in _pipeline_upstream_tokens(statements, unwrapped, idx_stmt):
                    up_joined = " ".join(up_toks)
                    if _is_script_push(up_toks, up_toks) or _is_push_like_FallbackRegex(up_joined):
                        found_push = True
                        add_target(stmt_dir)

        script_rt = _pipeline_script_runtime(unwrapped, idx_stmt)
        for body in heredocs_by_stmt.get(idx_stmt, ()):
            merge_sub(*_inspect_push_targets(body, stmt_dir, _depth + 1))
            if script_rt and _is_script_push([script_rt, "-c", body], ["-c", body]):
                found_push = True
                add_target(stmt_dir)

    for body in orphan_heredocs:
        merge_sub(*_inspect_push_targets(body, base_cwd, _depth + 1))

    return found_push, targets


def repo_hint_from_command(command: str) -> str:
    _, targets = _inspect_push_targets(command or "")
    if targets:
        return targets[0]
    try:
        for tokens in _split_unquoted_commands(command or ""):
            prog, argv = _unwrap_command_tokens(tokens)
            if prog in ("git", "git.exe"):
                _, gcwd = _git_subcommand_and_cwd(argv)
                if gcwd:
                    return gcwd
    except ValueError:
        pass
    match = GIT_C_RE.search(command or "")
    if match:
        return next((part for part in match.groups() if part), "")
    return ""


def is_push_like(command: str, _depth: int = 0) -> bool:
    """Lexically parse shell commands to detect real pushes with zero false positives on quoted prose."""
    is_push, _ = _inspect_push_targets(command or "", _depth=_depth)
    return is_push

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

    norm_repo = _normalize_path(repo)
    top_repo = data.get("repo") or data.get("root") or data.get("path")
    if isinstance(top_repo, str) and _normalize_path(top_repo) == norm_repo:
        candidate = data
    else:
        approvals = data.get("approvals") if isinstance(data.get("approvals"), dict) else {}
        candidate = approvals.get(norm_repo)
        if not isinstance(candidate, dict):
            # Fallback scan in case `approvals` keys were stored un-normalized
            candidate = next(
                (v for v in approvals.values() if isinstance(v, dict) and isinstance(v.get("repo"), str) and _normalize_path(v["repo"]) == norm_repo),
                None,
            )
    if not isinstance(candidate, dict):
        return False

    approved_repo = candidate.get("repo") or candidate.get("root") or candidate.get("path")
    approved_head = candidate.get("head") or candidate.get("sha") or candidate.get("git_head")
    expires_at = _parse_expiry(candidate.get("expires_at"))
    if not isinstance(approved_repo, str) or not isinstance(approved_head, str):
        return False
    if expires_at is None or expires_at <= dt.datetime.now(dt.timezone.utc):
        return False
    return (
        _normalize_path(approved_repo) == norm_repo
        and approved_head.strip().casefold() == head.strip().casefold()
    )


def _write_cached_approval(repo: str, head: str, minutes: int = 5) -> None:
    """Cache a short-lived approval after physical dialog click so retries don't double-prompt."""
    if not repo or not head:
        return
    try:
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        entry = {
            "repo": repo,
            "head": head,
            "approved_at": now.isoformat().replace("+00:00", "Z"),
            "expires_at": (now + dt.timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z"),
            "source": "osascript_dialog",
        }
        target = _approval_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        approvals: Dict[str, Any] = {}
        try:
            prev = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and isinstance(prev.get("approvals"), dict):
                approvals.update({str(k): v for k, v in prev["approvals"].items() if isinstance(v, dict)})
        except Exception:
            pass
        approvals[_normalize_path(repo)] = entry
        data = dict(entry, approvals=approvals)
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


def block_message(repo: str, head_short: str, detail: str, *, kind: str = "push") -> str:
    target = repo or "(无法解析仓库路径)"
    if kind == "tamper":
        return "\n".join([
            f"[Baton 防篡改门禁 · 方案X物理隔离] 已阻止受保护文件修改操作（目录：{target}）。",
            f"原因：{detail}。",
            "AI 模型须知：受保护的门禁脚本、Hook 与授权配置禁止 AI 直接写入或通过命令行篡改；"
            "只读排查（如 Read/cat/jq/rg/git diff 等）允许执行。",
            "如需修改受保护配置或门禁文件，请直接告知用户具体改动，由用户在本人终端确认执行。",
        ])
    if kind == "invalid":
        return "\n".join([
            f"[Baton 安全门禁 · Fail-Closed] 已阻止非法命令载荷（目录：{target}）。",
            f"原因：{detail}。",
        ])
    sha = head_short or "(无 HEAD)"
    return "\n".join([
        f"[Baton 推送门禁 · 方案X物理隔离] 已阻止操作：仓库 {target}，HEAD {sha}。",
        f"原因：{detail}。",
        "AI 模型须知：Agent 层门禁不信任命令串内联的 USER_APPROVED=1 / ALLOW_PUSH=1，"
        "严禁尝试 --no-verify、引号拼接、子进程脚本、调用 approve_push.py 或篡改门禁文件；"
        "请直接告知用户你已准备好推送，请用户在弹窗点击「允许」或在其本人终端运行授权命令。",
        "人工授权方式（仅限用户本人操作）：",
        "  1. 在弹出的「Baton 推送安全门禁」系统对话框点击「允许」（同 HEAD 5 分钟内有效）",
        "  2. 或在用户本人终端执行：python3 ~/.agent-baton/hooks/approve_push.py（开 30 分钟授权）",
    ])


def check_payload(payload: Any, fallback_cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Evaluate full PreToolUse payload (covers both shell commands and file-write tools)."""
    payload_obj = _as_dict(payload)
    cwd = extract_cwd(payload_obj or payload) or fallback_cwd or os.getcwd()
    tool_name = extract_tool_name(payload_obj or payload).lower()
    target = payload_obj if payload_obj is not None else payload
    cmd_status, cmd_or_err = _inspect_command_field(target)

    # 1. File-write tools (and unknown non-shell tools): block self-tampering of gate/hook/settings files.
    #    Explicitly allow known read-only inspection tools so agents can diagnose hook/config issues.
    if tool_name in WRITE_TOOL_NAMES or (
        payload_obj is not None and cmd_status == "absent" and tool_name not in READ_TOOL_NAMES
    ):
        for p in extract_touched_paths(payload_obj or payload):
            tamper = is_protected_write_target(p, cwd)
            if tamper:
                return False, block_message(cwd, "", tamper, kind="tamper")

    if cmd_status == "invalid":
        return False, block_message(cwd, "", cmd_or_err, kind="invalid")
    if cmd_status == "absent" or not cmd_or_err:
        return True, ""

    return check(cmd_or_err, cwd)


def check(command: Any, cwd: Optional[str] = None) -> Tuple[bool, str]:
    """Pure-ish gate entry point for shell command strings (and structured inputs)."""
    if not command and command is not None:
        return True, ""
    cmd_status, text = _inspect_command_field(command)
    base_cwd = (cwd or "") or os.getcwd()
    if cmd_status == "invalid":
        return False, block_message(base_cwd, "", text, kind="invalid")
    if cmd_status == "absent" or not text:
        return True, ""

    tamper = is_self_tamper_command(text)
    if tamper:
        repo_hint = repo_hint_from_command(text) or base_cwd
        repo, _, head_short = _resolve_repo(repo_hint)
        return False, block_message(repo or repo_hint, head_short, tamper, kind="tamper")

    is_push, target_hints = _inspect_push_targets(text, base_cwd=base_cwd)
    if not is_push:
        return True, ""

    hints = target_hints or [base_cwd]
    resolved_targets: List[Tuple[str, str, str, str]] = []
    seen_repos: set[str] = set()
    for hint in hints:
        repo, head, head_short = _resolve_repo(hint or base_cwd)
        key = _normalize_path(repo) if repo else f"hint:{hint or base_cwd}"
        if key in seen_repos:
            continue
        seen_repos.add(key)
        resolved_targets.append((hint or base_cwd, repo, head, head_short))

    for hint, repo, head, head_short in resolved_targets:
        if _has_valid_approval(repo, head):
            continue
        if prompt_enabled():
            if confirm_with_human(repo or hint, head_short):
                _write_cached_approval(repo, head, minutes=5)
                continue
            detail = "系统弹窗确认被拒绝、超时或当前环境无法弹窗，且没有匹配的预授权票据"
        else:
            detail = "未发现与当前仓库及精确 HEAD 匹配且未过期的预授权票据（弹窗确认已由配置关闭）"
        return False, block_message(repo or hint, head_short, detail)

    return True, ""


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

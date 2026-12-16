#!/usr/bin/env python3
"""Agent-layer lightweight safety net for Claude Code, Codex, and Antigravity.

Replaces popup / block-heavy gates with non-blocking reversibility guarantees:
1. Write/Edit tools automatically ensure an idempotent `pre-turn` ref baseline when dirty.
2. Destructive local git commands (`reset --hard|--merge`, `clean -f`, `checkout --|-f`,
   `restore` without `--staged`-only) save a `refs/baton/undo/*` safety backup before running.
3. All normal edits, protected config files, commit heredocs, and default pushes proceed
   without `osascript` popups (remote protection lives in git `pre-push`).
4. Optional opt-in push blocking via `BATON_AGENT_BLOCK_PUSH=1` or
   `~/.config/baton/push-gate.json` (`{"block_push": true}`).
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple


WRITE_TOOLS = frozenset({
    "write",
    "write_file",
    "edit",
    "multiedit",
    "notebookedit",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "patch",
    "create_file",
    "edit_file",
    "replace",
    "delete_file",
})

SHELL_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
SCRIPT_RUNNERS = frozenset({"python", "python2", "python3", "node", "ruby", "perl"})
PRODUCERS = frozenset({"echo", "printf", "cat"})
FLOW_KEYWORDS = frozenset({
    "{", "}", "(", ")", "!", "if", "then", "elif", "else", "fi",
    "while", "until", "do", "done", "time", "command", "builtin", "exec", "nohup",
})
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC_START_RE = re.compile(
    r"(?<!<)<<(?!<)(-)?\s*(?:(['\"])([^\n'\"]+)\2|\\([A-Za-z0-9_.:/-]+)|([A-Za-z_][A-Za-z0-9_.:/-]*))"
)
GIT_VALUE_GLOBAL_FLAGS = frozenset({
    "-c", "-C", "--git-dir", "--work-tree", "--namespace",
    "--exec-path", "--super-prefix", "--config-env", "--list-cmds",
})
MAX_EVAL_DEPTH = 6


def _find_baton() -> str:
    """Locate baton binary, preferring BATON_BIN then sibling repo/install bins."""
    here = pathlib.Path(__file__).resolve()
    candidates = [
        os.environ.get("BATON_BIN", ""),
        str(here.parents[1] / "bin" / "baton") if len(here.parents) > 1 else "",
        str(here.parents[2] / "bin" / "baton") if len(here.parents) > 2 else "",
        os.path.expanduser("~/.local/bin/baton"),
        os.path.expanduser("~/.agent-baton/bin/baton"),
        shutil.which("baton") or "",
    ]
    for cand in candidates:
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def _config_blocks_push() -> bool:
    """Check whether BATON_AGENT_BLOCK_PUSH=1 or ~/.config/baton/push-gate.json opts in."""
    if os.environ.get("BATON_AGENT_BLOCK_PUSH", "").strip() == "1":
        return True
    cfg_path = pathlib.Path(os.path.expanduser("~/.config/baton/push-gate.json"))
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("block_push") is True:
                return True
        except Exception:
            pass
    return False


def _segment_target_cmd(tokens: List[str]) -> str:
    """Resolve the underlying command basename after flow keywords, assignments, and `env` wrappers."""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in FLOW_KEYWORDS or ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base == "env":
            i += 1
            while i < len(tokens):
                et = tokens[i]
                if et == "--":
                    i += 1
                    break
                if et in ("-u", "-C", "--chdir", "-S", "--split-string") and i + 1 < len(tokens):
                    i += 2
                    continue
                if et.startswith("-") or ENV_ASSIGN_RE.match(et):
                    i += 1
                    continue
                break
            continue
        return base
    return ""


def _line_is_shell_heredoc(line: str, heredoc_match_start: int) -> bool:
    """Return True if the heredoc feeds a shell interpreter directly or via pipeline."""
    prefix = line[:heredoc_match_start]
    # Look at the last statement segment on this line
    seg = re.split(r"[;|&(]", prefix)[-1].strip()
    if seg and _segment_target_cmd(seg.split()) in SHELL_INTERPRETERS:
        return True
    # Also detect `cat <<'EOF' | sh` or `cat <<'EOF' | env -i sh` on the same line
    tail = line[heredoc_match_start:]
    stmt_tail = re.split(r"(?:&&|\|\||;|\n)", tail, maxsplit=1)[0]
    if "|" in stmt_tail:
        for piped in stmt_tail.split("|")[1:]:
            ptoks = piped.strip().split()
            if ptoks and _segment_target_cmd(ptoks) in SHELL_INTERPRETERS:
                return True
    return False


def _strip_heredoc_bodies(script: str) -> str:
    """Strip non-shell heredoc bodies (such as multiline `cat <<'EOF'` commits) before parsing.

    Never strips `<<<` here-strings, and preserves shell-interpreter stdin heredocs (`sh <<EOF`).
    Only consumes lines when a matching closing delimiter line actually exists later in `script`.
    """
    if "<<" not in script:
        return script
    lines = script.splitlines(keepends=True)
    out: List[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        pending: List[Tuple[str, bool]] = []
        for m in HEREDOC_START_RE.finditer(line):
            delim = m.group(3) or m.group(4) or m.group(5) or ""
            if delim and not _line_is_shell_heredoc(line, m.start()):
                pending.append((delim, bool(m.group(1))))
        if not pending:
            out.append(line)
            idx += 1
            continue

        # Verify all pending delimiters exist on subsequent lines before stripping
        scan_idx = idx + 1
        matched_end: Optional[int] = None
        rem = list(pending)
        while scan_idx < len(lines) and rem:
            cand = lines[scan_idx].rstrip("\r\n")
            delim, strip_tabs = rem[0]
            cmp_val = cand.lstrip("\t") if strip_tabs else cand
            if cmp_val == delim:
                rem.pop(0)
                if not rem:
                    matched_end = scan_idx
                    break
            scan_idx += 1

        if matched_end is None:
            out.append(line)
            idx += 1
            continue

        out.append(line)
        # Skip body + closing delimiter lines cleanly while keeping newline spacing
        idx = matched_end + 1
    return "".join(out)


def _extract_balanced(text: str, start: int, open_ch: str, close_ch: str) -> Tuple[str, int]:
    """Extract balanced `$(...)` or `` `...` `` expression starting right after opener."""
    depth = 1
    i = start
    n = len(text)
    in_sq = False
    in_dq = False
    buf: List[str] = []
    while i < n:
        ch = text[i]
        if in_sq:
            buf.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and (in_dq or open_ch == "`"):
            buf.append(ch)
            if i + 1 < n:
                buf.append(text[i + 1])
                i += 2
            else:
                i += 1
            continue
        if in_dq:
            buf.append(ch)
            if ch == '"':
                in_dq = False
            elif ch == "$" and i + 1 < n and text[i + 1] == "(":
                sub_body, next_i = _extract_balanced(text, i + 2, "(", ")")
                buf.append("(" + sub_body + ")")
                i = next_i
                continue
            i += 1
            continue
        if ch == "'":
            in_sq = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = True
            buf.append(ch)
            i += 1
            continue
        if ch == open_ch and open_ch != close_ch:
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == close_ch:
            depth -= 1
            if depth == 0:
                return "".join(buf), i + 1
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1
    return "".join(buf), n


class _ParsedCmd:
    __slots__ = ("argv", "here_strings", "cwd_hint")

    def __init__(self, argv: List[str], here_strings: List[str], cwd_hint: str = "") -> None:
        self.argv = argv
        self.here_strings = here_strings
        self.cwd_hint = cwd_hint


def _tokenize_pipelines(script: str) -> Tuple[List[List[_ParsedCmd]], List[str]]:
    """Lex POSIX shell into list of pipelines (`[[_ParsedCmd, ...], ...]`) and command-subs."""
    cleaned = _strip_heredoc_bodies(script)
    pipelines: List[List[_ParsedCmd]] = []
    cur_pipeline: List[_ParsedCmd] = []
    cur_tokens: List[str] = []
    cur_here: List[str] = []
    cmdsubs: List[str] = []

    buf: List[str] = []
    has_token = False
    expect_redir_target = False
    expect_here_string = False

    def flush_token() -> None:
        nonlocal has_token, expect_redir_target, expect_here_string
        if not has_token:
            return
        tok = "".join(buf)
        buf.clear()
        has_token = False
        if expect_here_string:
            cur_here.append(tok)
            expect_here_string = False
            expect_redir_target = False
        elif expect_redir_target:
            expect_redir_target = False
        else:
            cur_tokens.append(tok)

    def flush_cmd() -> None:
        flush_token()
        if cur_tokens or cur_here:
            cur_pipeline.append(_ParsedCmd(list(cur_tokens), list(cur_here)))
            cur_tokens.clear()
            cur_here.clear()

    def flush_pipeline() -> None:
        flush_cmd()
        if cur_pipeline:
            pipelines.append(list(cur_pipeline))
            cur_pipeline.clear()

    i = 0
    n = len(cleaned)
    while i < n:
        ch = cleaned[i]
        # Comment outside quotes at word boundary
        if ch == "#" and not has_token:
            while i < n and cleaned[i] != "\n":
                i += 1
            continue
        if ch in (" ", "\t", "\r"):
            flush_token()
            i += 1
            continue
        if ch in ("\n", ";", "(", ")", "{", "}"):
            flush_pipeline()
            i += 1
            continue
        if ch == "&":
            if i + 1 < n and cleaned[i + 1] == ">":
                flush_token()
                expect_redir_target = True
                i += 2
                continue
            flush_pipeline()
            i += 2 if (i + 1 < n and cleaned[i + 1] == "&") else 1
            continue
        if ch == "|":
            if i + 1 < n and cleaned[i + 1] == "|":
                flush_pipeline()
                i += 2
            else:
                flush_cmd()
                i += 1
            continue
        if ch in (">", "<"):
            # Strip trailing fd digit attached right before `>`/`<`
            if ch == "<" and cleaned[i : i + 3] == "<<<":
                flush_token()
                expect_here_string = True
                i += 3
                continue
            flush_token()
            expect_redir_target = True
            if i + 1 < n and cleaned[i + 1] == ch:
                i += 2
            else:
                i += 1
            continue
        if ch == "$" and i + 1 < n and cleaned[i + 1] == "'":
            # ANSI-C $'...' where backslash escapes next character
            has_token = True
            i += 2
            while i < n:
                sc = cleaned[i]
                if sc == "'":
                    i += 1
                    break
                if sc == "\\" and i + 1 < n:
                    buf.append(cleaned[i + 1])
                    i += 2
                    continue
                buf.append(sc)
                i += 1
            continue
        if ch == "'":
            has_token = True
            i += 1
            while i < n and cleaned[i] != "'":
                buf.append(cleaned[i])
                i += 1
            if i < n:
                i += 1
            continue
        if ch == '"':
            has_token = True
            i += 1
            while i < n:
                dc = cleaned[i]
                if dc == '"':
                    i += 1
                    break
                if dc == "\\" and i + 1 < n and cleaned[i + 1] in ('"', "\\", "$", "`", "\n"):
                    if cleaned[i + 1] != "\n":
                        buf.append(cleaned[i + 1])
                    i += 2
                    continue
                if dc == "$" and i + 1 < n and cleaned[i + 1] == "(":
                    sub_body, next_i = _extract_balanced(cleaned, i + 2, "(", ")")
                    cmdsubs.append(sub_body)
                    i = next_i
                    continue
                if dc == "`":
                    sub_body, next_i = _extract_balanced(cleaned, i + 1, "`", "`")
                    cmdsubs.append(sub_body)
                    i = next_i
                    continue
                buf.append(dc)
                i += 1
            continue
        if ch == "$" and i + 1 < n and cleaned[i + 1] == "(":
            has_token = True
            sub_body, next_i = _extract_balanced(cleaned, i + 2, "(", ")")
            cmdsubs.append(sub_body)
            i = next_i
            continue
        if ch == "`":
            has_token = True
            sub_body, next_i = _extract_balanced(cleaned, i + 1, "`", "`")
            cmdsubs.append(sub_body)
            i = next_i
            continue
        if ch == "\\" and i + 1 < n:
            if cleaned[i + 1] == "\n":
                i += 2
                continue
            has_token = True
            buf.append(cleaned[i + 1])
            i += 2
            continue
        has_token = True
        buf.append(ch)
        i += 1

    flush_pipeline()
    return pipelines, cmdsubs


def _strip_wrappers_and_prefixes(argv: List[str]) -> List[str]:
    tokens = list(argv)
    while tokens and (tokens[0] in FLOW_KEYWORDS or ENV_ASSIGN_RE.match(tokens[0])):
        tokens.pop(0)
    return tokens


def _expand_commands(script: str, cwd: str, depth: int = 0) -> List[Tuple[str, List[str]]]:
    """Expand a shell snippet into normalized `(effective_cwd, argv)` command tuples."""
    if depth >= MAX_EVAL_DEPTH or not script.strip():
        return []
    pipelines, cmdsubs = _tokenize_pipelines(script)
    out: List[Tuple[str, List[str]]] = []
    cur_cwd = cwd

    for sub in cmdsubs:
        out.extend(_expand_commands(sub, cur_cwd, depth + 1))

    for pipeline in pipelines:
        pipe_strings: List[str] = []
        for idx, pcmd in enumerate(pipeline):
            tokens = _strip_wrappers_and_prefixes(pcmd.argv)
            for hs in pcmd.here_strings:
                base = os.path.basename(tokens[0]) if tokens else ""
                if base in SHELL_INTERPRETERS:
                    out.extend(_expand_commands(hs, cur_cwd, depth + 1))
                elif base in SCRIPT_RUNNERS and _looks_like_inline_push(hs):
                    out.append((cur_cwd, ["git", "push"]))
            if not tokens:
                continue

            base = os.path.basename(tokens[0])
            if base == "cd":
                for arg in tokens[1:]:
                    if arg == "--":
                        continue
                    if arg.startswith("-"):
                        continue
                    cur_cwd = os.path.normpath(os.path.join(cur_cwd, os.path.expanduser(arg)))
                    break
                continue

            # Collect producer literals along pipelines (`echo "..." | cat | sh`)
            if base in PRODUCERS and idx < len(pipeline) - 1:
                pipe_strings.extend(t for t in tokens[1:] if not t.startswith("-"))

            if idx > 0 and pipe_strings:
                if base in SHELL_INTERPRETERS:
                    out.extend(_expand_commands("\n".join(pipe_strings), cur_cwd, depth + 1))
                elif base in SCRIPT_RUNNERS and _looks_like_inline_push("\n".join(pipe_strings)):
                    out.append((cur_cwd, ["git", "push"]))

            out.extend(_unwrap_argv(tokens, cur_cwd, depth))
    return out


def _looks_like_inline_push(text: str) -> bool:
    return bool(re.search(
        r"(?:\bgit\s+(?:push|send-pack)\b|['\"]git['\"]\s*,\s*['\"](?:push|send-pack)['\"])",
        text,
    ))


def _unwrap_argv(tokens: List[str], cwd: str, depth: int) -> List[Tuple[str, List[str]]]:
    """Resolve `env`, `sh -c`, `eval`, `xargs`, `python -c` into `(cwd, argv)` entries."""
    if depth >= MAX_EVAL_DEPTH or not tokens:
        return []
    tokens = _strip_wrappers_and_prefixes(tokens)
    if not tokens:
        return []
    base = os.path.basename(tokens[0])
    target_cwd = cwd

    if base == "env":
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                i += 1
                break
            if tok in ("-C", "--chdir") and i + 1 < len(tokens):
                target_cwd = os.path.normpath(os.path.join(target_cwd, os.path.expanduser(tokens[i + 1])))
                i += 2
                continue
            if tok.startswith("--chdir="):
                target_cwd = os.path.normpath(os.path.join(target_cwd, os.path.expanduser(tok.split("=", 1)[1])))
                i += 1
                continue
            if tok in ("-S", "--split-string") and i + 1 < len(tokens):
                return _expand_commands(tokens[i + 1], target_cwd, depth + 1)
            if tok.startswith("-S") and len(tok) > 2:
                return _expand_commands(tok[2:], target_cwd, depth + 1)
            if tok.startswith("--split-string="):
                return _expand_commands(tok.split("=", 1)[1], target_cwd, depth + 1)
            if tok == "-u" and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("-") or ENV_ASSIGN_RE.match(tok):
                i += 1
                continue
            break
        return _unwrap_argv(tokens[i:], target_cwd, depth + 1) if i < len(tokens) else []

    if base in SHELL_INTERPRETERS:
        saw_c = False
        for i, tok in enumerate(tokens[1:], start=1):
            if tok == "--":
                if saw_c and i + 1 < len(tokens):
                    return _expand_commands(tokens[i + 1], target_cwd, depth + 1)
                break
            if tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]):
                saw_c = True
                continue
            if saw_c:
                return _expand_commands(tok, target_cwd, depth + 1)
        return [(target_cwd, tokens)]

    if base == "eval" and len(tokens) > 1:
        return _expand_commands(" ".join(tokens[1:]), target_cwd, depth + 1)

    if base in SCRIPT_RUNNERS:
        for i, tok in enumerate(tokens[1:], start=1):
            if tok == "-c" and i + 1 < len(tokens):
                if _looks_like_inline_push(tokens[i + 1]):
                    return [(target_cwd, ["git", "push"])]
                break

    if base == "xargs":
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok.startswith("-"):
                i += 2 if tok in ("-I", "-L", "-n", "-P", "-d") else 1
                continue
            return _unwrap_argv(tokens[i:], target_cwd, depth + 1)

    return [(target_cwd, tokens)]


def _parse_git_invocation(argv: List[str], base_cwd: str) -> Tuple[str, Optional[str], str, List[str]]:
    """For git command `argv`, return `(repo_hint, explicit_git_dir, subcmd, rest)`."""
    if not argv or os.path.basename(argv[0]) != "git":
        return base_cwd, None, "", []
    i = 1
    repo_dir = base_cwd
    work_tree: Optional[str] = None
    git_dir: Optional[str] = None
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok == "-C" and i + 1 < len(argv):
            repo_dir = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(argv[i + 1])))
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            repo_dir = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(tok[2:])))
            i += 1
            continue
        if tok == "--git-dir" and i + 1 < len(argv):
            git_dir = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(argv[i + 1])))
            i += 2
            continue
        if tok.startswith("--git-dir="):
            git_dir = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(tok.split("=", 1)[1])))
            i += 1
            continue
        if tok == "--work-tree" and i + 1 < len(argv):
            work_tree = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(argv[i + 1])))
            i += 2
            continue
        if tok.startswith("--work-tree="):
            work_tree = os.path.normpath(os.path.join(repo_dir, os.path.expanduser(tok.split("=", 1)[1])))
            i += 1
            continue
        if tok in GIT_VALUE_GLOBAL_FLAGS and i + 1 < len(argv):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    subcmd = argv[i].lower() if i < len(argv) else ""
    rest = argv[i + 1 :] if i + 1 <= len(argv) else []
    if work_tree:
        hint = work_tree
    elif git_dir and os.path.basename(git_dir) == ".git":
        hint = os.path.dirname(git_dir)
    else:
        hint = repo_dir
    return hint, git_dir, subcmd, rest


def _is_push_argv(argv: List[str]) -> bool:
    if not argv:
        return False
    base = os.path.basename(argv[0])
    if base == "git":
        _, _, sub, _ = _parse_git_invocation(argv, ".")
        return sub in ("push", "send-pack", "receive-pack")
    if base == "gh":
        return len(argv) >= 3 and argv[1] == "repo" and argv[2] == "sync"
    if base == "baton":
        sub = ""
        for tok in argv[1:]:
            if not tok.startswith("-"):
                sub = tok
                break
        if sub == "finish":
            return "--push" in argv[1:]
        if sub == "sync-git":
            return "--no-push" not in argv[1:] and "--all" not in argv[1:]
    return False


def _is_destructive_git_argv(argv: List[str]) -> bool:
    if not argv or os.path.basename(argv[0]) != "git":
        return False
    _, _, sub, rest = _parse_git_invocation(argv, ".")
    if not sub or "-h" in rest or "--help" in rest:
        return False
    if sub == "reset":
        return any(tok in ("--hard", "--merge") for tok in rest)
    if sub == "clean":
        has_dry = False
        has_force = False
        for tok in rest:
            if tok == "--":
                break
            if tok in ("-n", "--dry-run"):
                has_dry = True
            elif tok in ("-f", "--force"):
                has_force = True
            elif tok.startswith("-") and not tok.startswith("--"):
                flags = tok[1:]
                if "n" in flags:
                    has_dry = True
                if "f" in flags:
                    has_force = True
        return has_force and not has_dry
    if sub == "checkout":
        if "--" in rest:
            return True
        return any(tok in ("-f", "--force", "--ours", "--theirs", ".") for tok in rest)
    if sub == "restore":
        has_staged = False
        has_worktree = False
        for tok in rest:
            if tok == "--":
                break
            if tok == "--staged":
                has_staged = True
            elif tok == "--worktree":
                has_worktree = True
            elif tok.startswith("-") and not tok.startswith("--"):
                if "S" in tok[1:]:
                    has_staged = True
                if "W" in tok[1:]:
                    has_worktree = True
        return not has_staged or has_worktree
    return False


def _commands_from_input(command: Any, cwd: str) -> List[Tuple[str, List[str]]]:
    if isinstance(command, list):
        return _unwrap_argv([str(x) for x in command], cwd, 0)
    if isinstance(command, str):
        return _expand_commands(command, cwd, 0)
    return []


_CONTAINER_KEYS = ("tool_input", "parameters", "toolInput", "input", "arguments", "args", "params")
_CWD_KEYS = ("cwd", "working_directory", "workingDirectory", "workdir", "project_dir", "projectDir")
_PATH_KEYS = (
    "file_path", "AbsolutePath", "TargetFile", "path", "file",
    "target", "target_file", "targetFile", "filepath", "filename", "notebook_path",
)
_PATCH_PATH_RE = re.compile(
    r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$|^\*\*\*\s+Move to:\s*(.+)$",
    re.M,
)


def _iter_payload_dicts(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ckey in _CONTAINER_KEYS:
        val = payload.get(ckey)
        if isinstance(val, dict):
            out.append(val)
        elif isinstance(val, str) and val.lstrip().startswith("{"):
            try:
                parsed = json.loads(val)
                if isinstance(parsed, dict):
                    out.append(parsed)
            except Exception:
                pass
    return out


def extract_command(payload: Dict[str, Any]) -> Any:
    """Extract shell command from tool payload (`tool_input.command`, `parameters.command`, or `command`)."""
    if not isinstance(payload, dict):
        return ""
    for container in _iter_payload_dicts(payload):
        if "command" in container:
            return container["command"]
    if "command" in payload:
        return payload["command"]
    return ""


def is_push_like(command: Any, cwd: str = ".") -> bool:
    """Return True when command contains an actual remote push operation."""
    for _, argv in _commands_from_input(command, cwd):
        if _is_push_argv(argv):
            return True
    return False


def is_destructive_git_command(command: Any, cwd: str = ".") -> bool:
    """Return True when command discards uncommitted working-tree edits or untracked files."""
    for _, argv in _commands_from_input(command, cwd):
        if _is_destructive_git_argv(argv):
            return True
    return False


def _resolve_git_root(path_hint: str, git_dir_hint: Optional[str] = None) -> str:
    if git_dir_hint:
        gd = pathlib.Path(git_dir_hint)
        if gd.name == ".git" and gd.parent.is_dir():
            path_hint = str(gd.parent)
    p = pathlib.Path(path_hint or ".").expanduser()
    while not p.exists() and p != p.parent:
        p = p.parent
    start_dir = str(p if p.is_dir() else p.parent)
    try:
        res = subprocess.run(
            ["git", "-C", start_dir, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def _repo_is_dirty(repo_root: str) -> bool:
    try:
        res = subprocess.run(
            ["git", "-C", repo_root, "-c", "core.quotepath=false", "status", "--porcelain"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        return res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        return False


def _run_checkpoint(repo_root: str, host: str, phase: str, summary: str, timeout: float) -> None:
    if os.environ.get("BATON_AUTO_CHECKPOINT") == "0":
        return
    baton_bin = _find_baton()
    if not baton_bin or not repo_root:
        return
    try:
        subprocess.run(
            [
                baton_bin, "checkpoint", "--project", repo_root, "--tool", host,
                "--mode", "ref", "--auto", "--phase", phase, "--summary", summary, "--json",
            ],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except Exception:
        pass


def _git_turn_state(repo_root: str) -> Tuple[str, str, str]:
    """Return `(git_dir, branch, head_or_UNBORN)` for `repo_root`, or empty strings on error."""
    try:
        gd_res = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "--git-dir"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        if gd_res.returncode != 0 or not gd_res.stdout.strip():
            return "", "", ""
        gd = pathlib.Path(gd_res.stdout.strip())
        if not gd.is_absolute():
            gd = pathlib.Path(repo_root) / gd
        head_res = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        has_head = head_res.returncode == 0
        expected_base = head_res.stdout.strip() if has_head else "UNBORN"
        br_res = subprocess.run(
            ["git", "-C", repo_root, "branch", "--show-current"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        branch = br_res.stdout.strip()
        if not branch and not has_head:
            sym = subprocess.run(
                ["git", "-C", repo_root, "symbolic-ref", "--short", "HEAD"],
                capture_output=True, text=True, errors="replace", timeout=1.5,
            )
            branch = sym.stdout.strip()
        if not branch:
            branch = "DETACHED" if has_head else "main"
        return str(gd), branch, expected_base
    except Exception:
        return "", "", ""


def _turn_lock_matches(git_dir: str, branch: str, expected_base: str) -> bool:
    if not git_dir or not branch or not expected_base:
        return False
    lp = pathlib.Path(git_dir) / "baton-pre-turn.lock"
    if not lp.is_file():
        return False
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("branch") == branch and data.get("base") == expected_base
    except Exception:
        return False


def _write_clean_turn_lock(git_dir: str, branch: str, expected_base: str) -> None:
    if not git_dir or not branch or not expected_base:
        return
    lp = pathlib.Path(git_dir) / "baton-pre-turn.lock"
    try:
        lp.write_text(
            json.dumps({"branch": branch, "base": expected_base, "kind": "clean"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.chmod(lp, 0o600)
        subprocess.run(
            ["git", "--git-dir", git_dir, "update-ref", "-d", f"refs/baton/pre-turn/{branch.strip('/') or 'main'}"],
            capture_output=True, text=True, errors="replace", timeout=1.0,
        )
    except Exception:
        pass


def _ensure_pre_turn_baseline(repo_root: str, host: str) -> None:
    if not repo_root or os.environ.get("BATON_AUTO_CHECKPOINT") == "0":
        return
    git_dir, branch, expected_base = _git_turn_state(repo_root)
    if _turn_lock_matches(git_dir, branch, expected_base):
        return
    if _repo_is_dirty(repo_root):
        _run_checkpoint(repo_root, host, "pre-turn", "auto pre-turn baseline", timeout=2.0)
    else:
        _write_clean_turn_lock(git_dir, branch, expected_base)


def _target_path_from_payload(payload: Dict[str, Any], fallback_cwd: str) -> str:
    cwd_hint = ""
    for key in _CWD_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            cwd_hint = val.strip()
            break
    if not cwd_hint:
        for container in _iter_payload_dicts(payload):
            for key in _CWD_KEYS:
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    cwd_hint = val.strip()
                    break
            if cwd_hint:
                break
    base_cwd = str(cwd_hint or fallback_cwd or os.getcwd())
    for container in _iter_payload_dicts(payload):
        for key in _PATH_KEYS:
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                p = os.path.expanduser(val.strip())
                return p if os.path.isabs(p) else os.path.normpath(os.path.join(base_cwd, p))
        for pkey in ("patch", "diff", "input"):
            pval = container.get(pkey)
            if isinstance(pval, str) and "*** " in pval:
                m = _PATCH_PATH_RE.search(pval)
                if m:
                    raw_p = (m.group(1) or m.group(2) or "").strip()
                    if raw_p:
                        p = os.path.expanduser(raw_p)
                        return p if os.path.isabs(p) else os.path.normpath(os.path.join(base_cwd, p))
    return base_cwd


def _canonical_host(host: str) -> str:
    h = (host or "claude").strip().lower()
    return h if h else "claude"


def check_payload(
    payload: Dict[str, Any],
    fallback_cwd: str = "",
    host: Optional[str] = None,
) -> Tuple[bool, str]:
    """Inspect a tool payload, creating safety baselines/backups cleanly and blocking only opt-in pushes."""
    if not isinstance(payload, dict):
        return True, ""
    effective_host = _canonical_host(host or os.environ.get("BATON_TOOL") or "claude")
    cwd = ""
    for key in _CWD_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            cwd = val.strip()
            break
    if not cwd:
        for container in _iter_payload_dicts(payload):
            for key in _CWD_KEYS:
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    cwd = val.strip()
                    break
            if cwd:
                break
    cwd = str(cwd or fallback_cwd or os.getcwd())
    tool_name = str(payload.get("tool_name") or payload.get("tool") or payload.get("toolName") or "").strip().lower()

    if tool_name in WRITE_TOOLS:
        target_hint = _target_path_from_payload(payload, cwd)
        repo_root = _resolve_git_root(target_hint)
        if repo_root:
            _ensure_pre_turn_baseline(repo_root, effective_host)
        return True, ""

    raw_cmd = extract_command(payload)
    has_cmd_field = ("command" in payload) or any("command" in c for c in _iter_payload_dicts(payload))
    if has_cmd_field and raw_cmd is not None and not isinstance(raw_cmd, (str, list)):
        return False, "baton: Bash tool payload 含非字符串 command，已拒绝执行。"
    if not raw_cmd:
        return True, ""

    parsed_cmds = _commands_from_input(raw_cmd, cwd)

    # Save reversible undo backup before destructive workspace commands
    seen_roots: set[str] = set()
    for cmd_cwd, argv in parsed_cmds:
        if _is_destructive_git_argv(argv):
            hint, git_dir_hint, sub, _ = _parse_git_invocation(argv, cmd_cwd)
            repo_root = _resolve_git_root(hint, git_dir_hint)
            if repo_root and repo_root not in seen_roots:
                seen_roots.add(repo_root)
                _run_checkpoint(
                    repo_root,
                    effective_host,
                    "pre-destructive",
                    f"pre-destructive backup before git {sub}",
                    timeout=3.0,
                )

    if _config_blocks_push() and any(_is_push_argv(argv) for _, argv in parsed_cmds):
        return (
            False,
            "baton: 已开启严格推送拦截 (BATON_AGENT_BLOCK_PUSH=1 或 ~/.config/baton/push-gate.json block_push=true)。"
            "请先提交并验证本地改动，由用户自行执行 git push 或关闭严格模式。",
        )
    return True, ""


def check(command: Any, cwd: str = "", host: Optional[str] = None) -> Tuple[bool, str]:
    """Compatibility wrapper accepting a raw shell command string or argv list."""
    return check_payload({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": cwd or os.getcwd()}, cwd, host=host)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Agent Baton non-blocking safety net hook")
    parser.add_argument("--host", default="claude")
    args, _ = parser.parse_known_args(argv)

    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except Exception:
        return 0
    if not isinstance(payload, dict):
        return 0

    allowed, reason = check_payload(payload, fallback_cwd=os.getcwd(), host=args.host)
    if not allowed:
        if reason:
            print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

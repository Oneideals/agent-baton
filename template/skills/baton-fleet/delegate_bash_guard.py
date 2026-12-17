#!/usr/bin/env python3
"""PreToolUse(Bash) allowlist for a restricted Baton delegate subagent.

Attach this hook only to a dedicated delegate subagent (never the main session).
It permits exactly one bare ``baton fleet ask`` or ``baton fleet job start``
command, with no shell pipeline, redirection, separators, substitutions,
environment prefixes, or wrapper programs. ``--verify`` and ``--allow-nested``
are denied so a delegate cannot turn the wrapper into arbitrary shell execution
or bypass the recursion guard. Paths in ``--project``/``--output-schema`` must
stay inside the hook's cwd; output schemas must be inline JSON.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import sys
from typing import Optional

BLOCK_MSG = (
    "[baton-delegate] blocked: this subagent may only run one bare "
    "`baton fleet ask` or `baton fleet job start` command. No other programs, "
    "pipelines, redirection, separators, substitutions, environment prefixes, "
    "or unquoted newlines. Verification and nested dispatch are not allowed from "
    "this restricted wrapper; use the main coordinator for those."
)

# Mirrors the options accepted by `baton fleet ask` and
# `baton fleet job start` (excluding denied flags handled below).
VALUE_OPTIONS = {
    "--to", "--me", "--scene", "--resume", "--diff", "--model", "--effort",
    "--transport", "--output-schema", "--verify-timeout", "--fixups",
    "--depends-on", "--tests", "--project",
}
BOOLEAN_OPTIONS = {"--json", "--background"}
DANGEROUS_FLAGS = {
    "--verify", "--allow-nested", "--allow-dirty", "--force",
}
DANGEROUS_FLAGS_WITH_VALUE = {"--verify", "--output-schema", "--project", "--depends-on"}
CHAR_NAMES = {
    ";": "' ; ' (command separator)",
    "&": "' & ' (background/chaining)",
    "<": "' < ' (redirection)",
    ">": "' > ' (redirection)",
    "(": "'(' (subshell)",
    ")": "')' (subshell)",
    "#": "'#' (comment)",
}


def _deny(reason: str) -> None:
    sys.stderr.write(f"[baton-delegate] reason: {reason}\n")
    sys.stderr.write(BLOCK_MSG + "\n")
    raise SystemExit(2)


def _scan(command: str) -> list[str]:
    """Quote-aware single-segment scan; reject code-like shell metacharacters."""
    segs: list[str] = []
    cur: list[str] = []
    quote = ""
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        if escaped:
            cur.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            cur.append(ch)
            escaped = True
            i += 1
            continue
        if quote:
            if ch == quote:
                quote = ""
            elif quote == "'":
                pass
            elif ch == "`":
                _deny("backtick command substitution")
            elif ch == "$":
                _deny("shell expansion inside double quotes")
            cur.append(ch)
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "|":
            segs.append("".join(cur))
            cur = []
            i += 1
            continue
        if ch in ";&<>()#":
            _deny("unquoted " + CHAR_NAMES.get(ch, repr(ch)))
        if ch == "\n":
            _deny("an unquoted newline (two commands)")
        if ch == "`":
            _deny("backtick command substitution")
        if ch == "$":
            _deny("shell variable, command, or ANSI-C expansion")
        if ch in "{}":
            _deny("unquoted brace expansion or grouping")
        if ch in "*?[]":
            _deny("unquoted pathname glob expansion")
        cur.append(ch)
        i += 1
    if quote:
        _deny("unterminated quote")
    segs.append("".join(cur))
    if len(segs) != 1:
        _deny("a pipeline")
    return segs


def _base(token: str) -> Optional[str]:
    if "/" in token or "\\" in token:
        return None
    return token[:-3] if token.endswith(".sh") else token


def _within(path_value: str, cwd: pathlib.Path) -> bool:
    try:
        candidate = pathlib.Path(path_value).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        return candidate.resolve().is_relative_to(cwd.resolve())
    except (OSError, ValueError):
        return False


def evaluate(payload: dict) -> None:
    if payload.get("tool_name") != "Bash":
        return
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = tool_input.get("command") if isinstance(tool_input.get("command"), str) else ""
    if not command or not command.strip():
        _deny("empty command")
    cwd_raw = payload.get("cwd") or os.getcwd()
    try:
        cwd = pathlib.Path(str(cwd_raw)).expanduser().resolve()
    except OSError:
        _deny("invalid cwd")
    command = command.strip()
    if command.startswith(("=", " ")) or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", command):
        _deny("environment assignment prefixes")
    if "\x00" in command:
        _deny("NUL byte")
    segment = _scan(command)[0]
    try:
        tokens = shlex.split(segment)
    except ValueError:
        _deny("unparseable shell quoting")
    if not tokens:
        _deny("empty command")
    if _base(tokens[0]) != "baton":
        _deny("the first command is not a bare `baton`")
    if len(tokens) < 3 or tokens[1] != "fleet":
        _deny("only `baton fleet ask` or `baton fleet job start` is allowed")
    verb = tokens[2]
    if verb == "job":
        if len(tokens) < 4 or tokens[3] != "start":
            _deny("only `baton fleet job start` is allowed for job commands")
        start = 4
    elif verb == "ask":
        start = 3
    else:
        _deny("only `baton fleet ask` or `baton fleet job start` is allowed")

    i = start
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok.startswith("--"):
            key, sep, value = tok.partition("=")
            if key in DANGEROUS_FLAGS:
                _deny(f"{key} is not allowed from a restricted delegate")
            if key == "--project" or key == "--output-schema":
                if not sep:
                    if i + 1 >= len(tokens):
                        _deny(f"{key} requires a value")
                    value = tokens[i + 1]
                    i += 1
                    if value == "--" or (key == "--project" and value.startswith("-")):
                        _deny(f"{key} value cannot be {value!r}")
                if key == "--project" and not _within(value, cwd):
                    _deny("--project must stay inside the hook cwd")
                if key == "--output-schema" and not value.strip().startswith("{"):
                    _deny("--output-schema must be inline JSON from a restricted delegate")
            elif key == "--depends-on":
                _deny("--depends-on is not allowed from a restricted delegate")
            elif key in BOOLEAN_OPTIONS:
                if sep:
                    _deny(f"{key} must not take a value")
            elif key not in VALUE_OPTIONS:
                _deny(f"unsupported option {key}")
            elif not sep and i + 1 < len(tokens) and tokens[i + 1] == "--":
                _deny(f"{key} value cannot be '--'")
        elif tok.startswith("-"):
            _deny(f"unsupported short option {tok}")
        i += 1


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except (ValueError, UnicodeError):
        _deny("unparseable hook payload (fail closed)")
    if not isinstance(payload, dict):
        _deny("hook payload must be an object (fail closed)")
    evaluate(payload)
    return


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""Opt-in Claude Code display-policy guard, not a shell security boundary.

Reads local hook JSON only; never executes, rewrites or grants a tool call.
Supports direct Baton commands, simple env/command/timeout and sh -c wrappers.
Arbitrary scripts, aliases, substitutions and other agent harnesses are outside
its coverage. User intent comes only from the latest non-meta human message.
"""
from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path

POLICY = (
    "Baton 显示路由：未指定显示方式时（包括单 worker、询问、调研、审查）使用 "
    "fleet dispatch --split，并显式选择可见 hc/tmux 后端；明确浮窗使用 "
    "dispatch --float --backend hc；明确无头才使用 fleet ask 或 dispatch --bg。"
    "场景/任务类型不决定显示方式；缺少可见后端时报告前提，不静默降级。"
)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
VALUE_OPTIONS = {
    "--goal", "--worker", "--scene", "--task-type", "--context-file", "--note",
    "--project", "--run-id", "--backend", "--on", "--parent", "--machine",
    "--to", "--diff", "--resume", "--timeout", "--max-rounds", "--web-domain",
    "--model", "--effort", "--me", "--transport", "--output-schema",
    "--verify", "--tests", "--verify-timeout", "--fixups", "--depends-on",
    "--watch-notify", "--close-grace-seconds", "--final-evidence", "--token-policy",
    "--cancel",
}


def shell_segments(command: str) -> list[str]:
    """Separate shell statements without treating quoted prompt text as code."""
    segments, start, quote, escaped = [], 0, "", False
    for i, char in enumerate(command):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in ";&|\n":
            segments.append(command[start:i])
            start = i + 1
    segments.append(command[start:])
    return segments


def invocations(command: str, depth: int = 0) -> list[tuple[str, list[str]]]:
    if depth > 3:
        return []
    calls = []
    for segment in shell_segments(command):
        try:
            args = shlex.split(segment, comments=True)
        except ValueError:
            continue  # Not a general shell validator; the shell owns syntax errors.
        while args and (ASSIGNMENT.match(args[0]) or args[0] in {"exec", "command"}):
            args.pop(0)
        if args and Path(args[0]).name == "env":
            args.pop(0)
            while args and (ASSIGNMENT.match(args[0]) or args[0] == "--"):
                args.pop(0)
        if args and Path(args[0]).name == "timeout":
            args = args[2:]
        if args and Path(args[0]).name in {"sh", "bash", "zsh"}:
            if len(args) >= 3 and args[1] in {"-c", "-lc"}:
                calls.extend(invocations(args[2], depth + 1))
            continue
        if args and Path(args[0]).name in {"python", "python3"}:
            args.pop(0)
            while args and args[0] in {"-I", "-B", "-u"}:
                args.pop(0)
        if len(args) >= 3 and Path(args[0]).name == "baton" and args[1] == "fleet":
            calls.append((args[2], args[3:]))
    return calls


def options(args: list[str]) -> dict[str, str | bool]:
    """Skip option values and positional tasks, including values named --bg."""
    found: dict[str, str | bool] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg.startswith("--"):
            key, sep, value = arg.partition("=")
            if key in VALUE_OPTIONS:
                if not sep and i + 1 < len(args):
                    i += 1
                    value = args[i]
                found[key] = value
            elif key in {"--split", "--float", "--bg", "--open", "--help"}:
                found[key] = value if sep else True
        elif arg == "-h":
            found["--help"] = True
        i += 1
    return found


# Match a directive, not just a mode name somewhere in a task or explanation.
# Keep the vocabulary shared between positive requests and explicit exclusions.
DISPLAY_MODE = re.compile(
    r"(?P<headless>无头|\bheadless\b)|(?P<float>浮窗|悬浮窗口|\bfloating\s+window\b)|"
    r"(?P<split>分屏|\bsplit\b)", re.I,
)
NEGATION = re.compile(
    r"禁止|严禁|禁用|不|别|勿|无需|避免|拒绝|"
    r"\b(?:no|not|never|without|avoid|forbid(?:den)?|prohibit(?:ed)?|\w+n['’]t)\b", re.I,
)
AGENT = r"(?:baton|codex|claude|workers?|agents?)(?![a-z0-9_])"
DIRECTIVE_PREFIX = re.compile(
    r"(?:本次|这次)?\s*(?:请|please\s+)?\s*(?:帮我\s*)?"
    rf"(?:(?:让|调用|启动|run|launch|dispatch)\s*{AGENT}\s*)?"
    r"(?:改用|使用|采用|通过|选择|打开|启动|用|以|(?:run|use|in|with|open|launch)(?:\s+in)?(?:\s+a)?)?", re.I,
)
DIRECTIVE_SUFFIX = re.compile(
    r"(?:模式|mode\b)?\s*(?:$|调用|运行|执行|派单|派发|启动|调研|调查|审查|去|跑|"
    rf"(?:让|with|for|(?:to\s+)?run)\s*(?:the\s+)?{AGENT}|(?:to\s+)?(?:dispatch|launch|delegate)\b|"
    r"for\s+this\s+(?:task|run)\b|instead$)", re.I,
)
NON_DISPATCH = re.compile(
    r"[?？]|[吗么呢]\s*$|有什么|怎么样|好不好|是否|"
    r"^(?:模式|mode\b)?\s*(?:运行|执行|启动|调用|跑)\s*(?:浏览器|测试|chrome|chromium|playwright|selenium|firefox)", re.I,
)


def _launch_verb(verb: str, args: list[str]) -> tuple[str, dict[str, str | bool]] | None:
    if verb in {"ask", "dispatch"}:
        opts = options(args)
        return None if "--help" in opts else (verb, opts)
    if verb == "job" and args and args[0] == "start":
        opts = options(args[1:])
        return None if "--help" in opts else ("job_start", opts)
    return None


SIMPLE_SHELL_COMMANDS = {
    "pwd", "ls", "cd", "git", "make", "npm", "pnpm", "yarn", "cargo", "go",
    "pytest", "true", "false", "echo", "printf", "mkdir", "rm", "cp", "mv",
    "touch", "cat", "test", "export", "source",
}


def _raw_command_prefix(segment: str) -> bool:
    """Return True when the leading segment looks like a shell command, not prose."""
    try:
        args = shlex.split(segment, comments=True)
    except ValueError:
        return False
    while args and (ASSIGNMENT.match(args[0]) or args[0] in {"exec", "command"}):
        args.pop(0)
    if args and Path(args[0]).name == "env":
        args.pop(0)
        while args and (ASSIGNMENT.match(args[0]) or args[0] == "--"):
            args.pop(0)
    if not args:
        return False
    head = args[0]
    if not re.fullmatch(r"[A-Za-z0-9_./~:+@-]+", head):
        return False
    return len(args) > 1 or head in SIMPLE_SHELL_COMMANDS or "/" in head


def requested_mode(text: str) -> str:
    # An actual raw command request is authoritative; quoted task material is not.
    raw = re.sub(r"^(?:请)?(?:执行|运行|run|execute)\s*[:：]?\s*", "", text.strip(), flags=re.I)
    raw = raw.strip("`")
    first = shell_segments(raw)[0]
    calls = invocations(raw) if (invocations(first) or _raw_command_prefix(first)) else []
    modes = set()
    for verb, args in calls:
        launch = _launch_verb(verb, args)
        if launch is None:
            continue
        launch_verb, opts = launch
        if launch_verb in {"ask", "job_start"} or (launch_verb == "dispatch" and "--bg" in opts):
            modes.add("headless")
        elif launch_verb == "dispatch" and "--float" in opts:
            modes.add("float")
        elif launch_verb == "dispatch":
            modes.add("split")
    # Do not mine logs, quoted examples, or fenced pasted content for authorization.
    text = re.sub(r"```[\s\S]*?```|<pasted_content[^>]*>[\s\S]*?</pasted_content[^>]*>", "", text)
    text = re.sub(r"“[^”]*”|‘[^’]*’|\"[^\"]*\"|(?<![a-zA-Z])'[^']*'|`[^`]*`", "", text)
    if modes:
        if re.search(r"[?？]\s*$", text):
            return "split"
        # Ignore command arguments, but honor separate instructions after it.
        text = "".join(re.split(r"[，,。;；!！\n]", text, maxsplit=1)[1:])
    excluded = set()
    for clause in re.split(r"[，,。.;；!！\n]|但是?|而是|\bbut\b|\band\s+(?=do not|don['’]t|never)", text, flags=re.I):
        first = DISPLAY_MODE.search(clause)
        if not first:
            continue
        if NEGATION.search(clause[:first.start()]) or re.search(
            r"(?:禁止|禁用|不允许|\b(?:forbidden|prohibited|not allowed)\b)", clause, re.I
        ):
            # An exclusion wins even if another clause requests the same mode.
            excluded.update(match.lastgroup for match in DISPLAY_MODE.finditer(clause))
            continue
        choices = set()
        for choice in re.split(r"或者?|\bor\b", clause, flags=re.I):
            match = DISPLAY_MODE.search(choice)
            if not match:
                break
            before, after = choice[:match.start()].strip(), choice[match.end():].strip()
            if not DIRECTIVE_PREFIX.fullmatch(before) or not DIRECTIVE_SUFFIX.match(after) or NON_DISPATCH.search(after):
                break
            choices.add(match.lastgroup)
        else:
            modes.update(choices)
    modes.difference_update(excluded)
    return modes.pop() if len(modes) == 1 else ("ambiguous" if modes else "split")


def latest_prompt(path: str) -> str:
    """Bounded backwards local read; ignore tool results and injected meta users."""
    try:
        with Path(path).open("rb") as stream:
            end = stream.seek(0, 2)
            data = b""
            for _ in range(64):  # At most 4 MiB; no transcript content is logged.
                start = max(0, end - 65536)
                stream.seek(start)
                data = stream.read(end - start) + data
                lines = data.split(b"\n")
                complete = lines if start == 0 else lines[1:]
                for line in reversed(complete):
                    try:
                        entry = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(entry, dict) or entry.get("type") != "user" or entry.get("isMeta"):
                        continue
                    message = entry.get("message", {})
                    if not isinstance(message, dict):
                        continue
                    content = message.get("content", [])
                    if isinstance(content, str):
                        return content
                    if isinstance(content, list):
                        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
                        if texts:
                            return "\n".join(texts)
                if start == 0:
                    break
                data = lines[0]
                end = start
    except (OSError, TypeError):
        pass
    return ""  # Missing evidence never authorizes hidden execution.


def evaluate(payload: dict) -> dict:
    event = payload.get("hook_event_name", "PreToolUse")
    if event == "SessionStart":
        return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": POLICY}}
    if event != "PreToolUse":
        return {}
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input", {})
    if not isinstance(tool_input, dict):
        return {}
    if tool == "Bash":
        command = tool_input.get("command", "")
        calls = invocations(command) if isinstance(command, str) else []
    elif isinstance(tool, str) and tool.startswith("mcp__") and (
        tool.endswith("__fleet_ask") or tool.endswith("__fleet_job_start")
    ):
        calls = [("ask", [])] if tool.endswith("__fleet_ask") else [("job", ["start"])]
    else:
        return {}
    launches = []
    for verb, args in calls:
        launch = _launch_verb(verb, args)
        if launch is not None:
            launches.append(launch)
    if not launches:
        return {}
    mode = requested_mode(latest_prompt(payload.get("transcript_path", "")))
    for verb, opts in launches:
        displays = {flag for flag in ("--split", "--float", "--bg") if flag in opts}
        valid = mode == "headless" and (verb in {"ask", "job_start"} or displays == {"--bg"})
        valid |= mode == "float" and verb == "dispatch" and displays == {"--float"} and opts.get("--backend") == "hc" and not ({"--open", "--on"} & opts.keys())
        valid |= mode == "split" and verb == "dispatch" and displays == {"--split"} and opts.get("--backend") in {"hc", "tmux"} and "--open" not in opts
        if not valid:
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": POLICY + " 当前人类请求识别为：" + mode +
                "。请修正派单命令；如果无法确认用户的明确例外，先说明原因。此 Hook 不自动改写或重发。",
            }}
    return {}  # No allow decision: existing permission and safety gates still apply.


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        result = evaluate(payload) if isinstance(payload, dict) else {}
    except (ValueError, UnicodeError):
        result = {}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

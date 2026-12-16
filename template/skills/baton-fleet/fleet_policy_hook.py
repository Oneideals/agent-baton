#!/usr/bin/env python3
"""Optional Claude Code policy hook for Baton Fleet (SessionStart / UserPromptSubmit).

It only injects concise routing/cost/verification guidance and a fixed bulk-work
nudge; it never runs baton, mutates configuration, or echoes user prompt text.
"""
from __future__ import annotations

import json
import re
import sys

POLICY = """[baton-fleet policy] Default to visible split dispatch when the user asks to delegate; use `baton fleet ask` / `baton fleet job start` only for explicit headless work. Stay cost-aware: route judgement to the coordinator and bulk/repetitive work above the break-even to the cheaper member, ask for a DIGEST instead of raw dumps, and batch delegations. Use `--output-schema` for machine-checkable reports, `--verify`/`--tests` for write-scene verification and protected tests, and `baton fleet verify` before `fleet apply`. Never trust a worker's self-reported GREEN: verify claims against real code and the recorded command evidence. Native transport (`--transport native`) is preferred for real codex/agy binaries when available; PTY remains the visible/sandboxed path."""

BULK_RE = re.compile(
    r"(all files|every file|across the codebase|entire codebase|whole repo|"
    r"\bmigrate\b|\bmigration\b|generate tests|test coverage|exhaustive test|"
    r"scaffold|boilerplate|deep research|web search|"
    r"全仓|批量|迁移|大量|测试覆盖|所有文件)",
    re.I,
)

NUDGE = (
    "[baton-fleet policy] 这个请求看起来适合评估是否委派批量工作："
    "可考虑用 baton fleet 的分屏 dispatch 或（仅在明确无头时）fleet job start，"
    "要求返回 digest，随后由主助手按代码与命令证据核验。判断权仍在主助手："
    "小范围、强判断或上下文密集的任务直接自己做。"
)


def policy_payload() -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": POLICY,
        }
    }


def nudge_payload(prompt: str) -> dict | None:
    if not prompt or "baton fleet" in prompt:
        return None
    if not BULK_RE.search(prompt):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": NUDGE,
        }
    }


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in ("session-start", "user-prompt"):
        sys.stderr.write("usage: fleet_policy_hook.py <session-start|user-prompt>\n")
        return 2
    if argv[1] == "session-start":
        print(json.dumps(policy_payload(), ensure_ascii=False))
        return 0
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw or "{}")
        prompt = payload.get("prompt", "") if isinstance(payload, dict) else ""
    except Exception:
        return 0
    out = nudge_payload(str(prompt or ""))
    if out:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

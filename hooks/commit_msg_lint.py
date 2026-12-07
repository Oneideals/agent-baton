#!/usr/bin/env python3
"""Five-section release commit message linter (stdlib only).

Faithful, data-driven port of the historical shell commit-msg hook.
Usage: python3 hooks/commit_msg_lint.py <path-to-COMMIT_EDITMSG>
Exit 0 accept, exit 1 reject.
"""
# 兼容系统自带 Python 3.9：注解不在此处求值，`X | None` 写法才不会炸。
from __future__ import annotations
import os
import re
import sys

# Only explicit BATON_TEST (non-empty) bypasses the gate.
BYPASS_ENV = "BATON_TEST"

# First-line-only exemptions, matched case-insensitively.
EXEMPT_FIRST_LINE = re.compile(
    r"^(Merge\b|fixup!|squash!|wip(\([^)]+\))?:|checkpoint(\([^)]+\))?:|chore\(baton\):)",
    re.IGNORECASE,
)

SCISSORS_LINE_RE = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")
GIT_COMMENT_LINE_RE = re.compile(r"^#(?:\s|$)")

META_LINE = re.compile(r"^(Agent Tool|Session ID):", re.IGNORECASE)
# `\s*` before the anchor: `.match()` with a bare `^` was defeated by a single
# leading space, which git does NOT strip from trailers. The vendor list is
# widened to a generic "any AI/agent co-author" shape so a custom agent name
# cannot slip through either.
AGENT_COAUTHOR = re.compile(
    r"^\s*Co-Authored-By:.*(claude|codex|antigravity|agy|alma|workbuddy|qoder|zcode|hunyuan|deepseek|copilot|gemini|cursor|智能体"
    r"|\bagent\b|\bbot\b|\bassistant\b|noreply@anthropic\.com)",
    re.IGNORECASE,
)

# Heading text is regex-escaped; the shell hook matched leading whitespace and
# required whitespace-or-end-of-line after the heading.
SECTIONS = (
    ("## 1. 变更摘要", "第 1 段"),
    ("## 2. 根因与决策", "第 2 段"),
    ("## 3. 官网/用户端发布日志", "第 3 段"),
    ("## 4. 实现与验证", "第 4 段"),
    ("## 5. 风险、回滚与待办", "第 5 段"),
)

MARKERS = (
    ("🔴 问题现象", "问题现象"),
    ("🔍 根本原因", "根本原因"),
    ("💡 解决方案", "解决方案"),
)

# Section 3 internal-term rule (case-insensitive pytest, standalone word).
SECTION3_INTERNAL = re.compile(
    r"(hooks/|tests/|lib/|bin/|PROTOCOL\.md|(^|[^a-zA-Z0-9_])pytest([^a-zA-Z0-9_]|$))",
    re.IGNORECASE,
)
SECTION2_HEADING = re.compile(r"^\s*## 2\. 根因与决策(\s|$)")
SECTION3_HEADING = re.compile(r"^\s*## 3\. 官网/用户端发布日志(\s|$)")
NEXT_SECTION_HEADING = re.compile(r"^\s*## [0-9]+\.")

HEADER = "❌ [COMMIT REJECTED] 本项目强制执行【5段式发版级提交规范】！"
HINT = "📋 请参考 AGENTS.md 或 .gitmessage 标准模版补全后重新提交。"


def _strip_comments_and_verbose_diff(message: str) -> str:
    """Strip git `#` comment lines and everything at/below the `-- >8 --` verbose diff cut line."""
    kept: list[str] = []
    for line in message.splitlines():
        if SCISSORS_LINE_RE.match(line):
            break
        if GIT_COMMENT_LINE_RE.match(line):
            continue
        kept.append(line)
    return "\n".join(kept)


def _numbered_section_body(message: str, heading_re: re.Pattern[str]) -> str:
    """Return text between a numbered section heading and the next numbered heading."""
    lines: list[str] = []
    in_section = False
    for line in message.splitlines():
        if heading_re.match(line):
            in_section = True
            continue
        if in_section and NEXT_SECTION_HEADING.match(line):
            in_section = False
        if in_section:
            lines.append(line)
    return "\n".join(lines)


def _section3_body(message: str) -> str:
    """Return text between the Section 3 heading and the next numbered heading."""
    return _numbered_section_body(message, SECTION3_HEADING)


def _check_universal_hygiene(message: str) -> list[str]:
    """Enforce encoding integrity and human-only attribution even on exempted subjects."""
    violations: list[str] = []
    if "\ufffd" in message:
        violations.append("  - 提交正文包含损坏编码字符（U+FFFD），请修正编码后重新提交。")
    lines = message.splitlines()
    if any(META_LINE.match(line) for line in lines):
        violations.append("  - 提交正文不得包含智能体工具或会话元信息。")
    if any(AGENT_COAUTHOR.match(line) for line in lines):
        violations.append("  - 协作者只能是 GitHub 账户本人，不得添加智能体共同作者。")
    return violations


def lint(message: str) -> list[str]:
    """Return human-facing violation strings; empty list means accept."""
    cleaned = _strip_comments_and_verbose_diff(message)
    violations = _check_universal_hygiene(cleaned)
    lines = cleaned.splitlines()

    for heading, label in SECTIONS:
        pattern = re.compile(r"^\s*" + re.escape(heading) + r"(\s|$)")
        if not any(pattern.match(line) for line in lines):
            violations.append(f"  - 缺少{label}：【{heading}】")

    section2 = _numbered_section_body(cleaned, SECTION2_HEADING)
    for marker, label in MARKERS:
        if marker not in section2:
            violations.append(f"  - 缺少第 2 段必需标记：【{marker}】（{label}）")

    section3 = _section3_body(cleaned)
    if section3 and SECTION3_INTERNAL.search(section3):
        violations.append(
            "  - 第 3 段（官网/用户端发布日志）不得出现内部路径或测试词"
            "（hooks/、tests/、lib/、bin/、PROTOCOL.md、pytest）"
        )

    return violations


def lint_message(message: str) -> tuple[bool, list[str]]:
    """Return (accepted, violations), applying the first-line exemption after hygiene checks."""
    cleaned = _strip_comments_and_verbose_diff(message)
    lines = cleaned.splitlines()
    first_line = lines[0] if lines else ""
    if EXEMPT_FIRST_LINE.match(first_line):
        violations = _check_universal_hygiene(cleaned)
        return (not violations), violations
    violations = lint(cleaned)
    return (not violations), violations


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        args = sys.argv[1:]
    else:
        args = argv
    if len(args) != 1:
        print("用法: python3 commit_msg_lint.py <path-to-COMMIT_EDITMSG>", file=sys.stderr)
        return 1

    if os.environ.get(BYPASS_ENV):
        return 0

    path = args[0]
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        print(f"❌ [COMMIT REJECTED] 无法读取提交信息文件：{exc}", file=sys.stderr)
        return 1
    try:
        message = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"❌ [COMMIT REJECTED] 提交信息不是有效 UTF-8 编码：{exc}", file=sys.stderr)
        return 1

    accepted, violations = lint_message(message)
    if accepted:
        return 0

    print(HEADER)
    print("当前 Commit Message 缺失以下必填区块：" + "".join("\n" + v for v in violations))
    print(HINT)
    return 1


if __name__ == "__main__":
    sys.exit(main())

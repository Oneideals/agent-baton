#!/usr/bin/env python3
"""Tiered commit message linter (Tier 1 compact / Tier 2 5-section release, stdlib only).

Usage: python3 hooks/commit_msg_lint.py <path-to-COMMIT_EDITMSG>
Exit 0 accept, exit 1 reject.
"""
# 兼容系统自带 Python 3.9：注解不在此处求值，`X | None` 写法才不会炸。
from __future__ import annotations
import os
import pathlib
import re
import shlex
import subprocess
import sys
from typing import Any, NamedTuple, Optional

# Only explicit BATON_TEST (non-empty) bypasses the gate.
BYPASS_ENV = "BATON_TEST"

# First-line-only exemptions, matched case-insensitively.
EXEMPT_FIRST_LINE = re.compile(
    r"^(Merge\b|fixup!|squash!|wip(\([^)]+\))?:|checkpoint(\([^)]+\))?:|chore\(baton\):)",
    re.IGNORECASE,
)

HEADER_PREFIX_RE = re.compile(r"^([a-zA-Z]+)(?:\([^\)]+\))?(!)?:\s+\S")
COMPACT_TYPES = frozenset({
    "docs", "test", "tests", "chore", "style", "ci", "build", "refactor", "fix",
    "feat", "perf", "revert",
})
FULL_TYPES = frozenset()
KNOWN_TRAILER_RE = re.compile(
    r"^(?:Signed-off-by|Co-Authored-By|Baton-Trace|Change-Id|Reviewed-by|Acked-by):\s+",
    re.IGNORECASE,
)
PLACEHOLDER_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:[^：\n:]{0,40}[：:]\s*)?未提供(?:根因信息|用户向发布日志|验证证据|风险说明|兼容性说明)?[。.]?\s*$"
)
ANY_FIVE_SECTION_HEADING = re.compile(r"^\s*## [1-5]\.\s")

SCISSORS_LINE_RE = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")
GIT_COMMENT_LINE_RE = re.compile(r"^#(?:\s|$)")
GIT_ANY_COMMENT_LINE_RE = re.compile(r"^#")

META_LINE = re.compile(r"^\s*(Agent Tool|Session ID):", re.IGNORECASE)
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

HEADER = "❌ [COMMIT REJECTED] Commit Message 未通过 Baton 分级规范校验！"
HINT = (
    "📋 Tier 1（docs/test/chore/style/ci/build/refactor/fix/feat/perf/revert）需 Conventional 标题 + 实质正文；"
    "Tier 2（[RELEASE] / --release）需完整【5段式提交规范】且禁止 `未提供` 占位。"
    "详见 AGENTS.md / PROTOCOL.md，或直接使用 `baton commit`。"
)


class _CleanupSpec(NamedTuple):
    mode: str  # legacy | strip | whitespace | verbatim | scissors
    comment_char: str = "#"
    scissors: bool = False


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


def _process_argv(pid: int) -> list[str]:
    """Return the exact argv of `pid` (Linux /proc, macOS KERN_PROCARGS2)."""
    if pid <= 0:
        return []
    proc_cmdline = f"/proc/{pid}/cmdline"
    try:
        import pathlib

        p = pathlib.Path(proc_cmdline)
        if p.is_file():
            raw = p.read_bytes()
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
            args: list[str] = []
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
    try:
        import pathlib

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


def _split_git_command(argv: list[str]) -> tuple[str, list[str]]:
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


def _parse_git_invocation(argv: list[str]) -> dict[str, Any]:
    command, args = _split_git_command(argv)
    info: dict[str, Any] = {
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


def _invoking_git_info() -> Optional[dict[str, Any]]:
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


def _store_config(values: dict[str, str], key: str, value: str) -> None:
    lk = key.strip().lower()
    values[lk] = value
    if lk in ("core.commentchar", "core.commentstring"):
        # Both names map to Git's single effective comment string; last wins.
        values["core.comment"] = value


def _git_config_values(repo_dir: Optional[pathlib.Path] = None) -> dict[str, str]:
    values: dict[str, str] = {}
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
        m = re.match(r"^([#;@!$%^&|:]+) (?:Please enter the commit message|With ')", line)
        if m:
            template_marker = m.group(1)
            break
    if template_marker:
        return template_marker
    for candidate in "#;@!$%^&|:":
        if not any(line.startswith(candidate) for line in message.splitlines()):
            return candidate
    return "#"


def _editor_used(info: dict[str, Any]) -> bool:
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
    """Match Git's cleanup semantics for the invoking commit invocation.

    Git cleans the message according to `commit.cleanup`
    (strip/whitespace/verbatim/scissors) and `core.commentString` /
    `core.commentChar`, with the default depending on whether an editor ran.
    `git commit -v` always cuts at the scissors line, even when
    cleanup=verbatim.  Outside a Git hook (direct test/helper calls) keep the
    historical GIT_EDITOR heuristic.
    """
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
    return _CleanupSpec(cleanup, comment_char, scissors)


def _is_scissors_line(line: str, comment_char: str) -> bool:
    if not line.startswith(comment_char):
        return False
    rest = line[len(comment_char):]
    return bool(re.match(r"^\s*-+\s*>8\s*-+\s*$", rest))


def _strip_comments_and_verbose_diff(message: str, comment_mode: Any = "legacy") -> str:
    """Apply Git's cleanup semantics to a candidate commit message."""
    spec = _coerce_cleanup_spec(comment_mode)
    kept: list[str] = []
    for line in message.splitlines():
        if spec.scissors and _is_scissors_line(line, spec.comment_char):
            break
        if spec.mode == "strip" and line.startswith(spec.comment_char):
            continue
        if spec.mode == "legacy" and GIT_COMMENT_LINE_RE.match(line):
            continue
        kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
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


def _find_placeholder_violations(lines: list[str]) -> list[str]:
    for line in lines:
        if PLACEHOLDER_LINE_RE.match(line):
            return ["  - 提交正文包含空模板占位符（`未提供...`），请补充真实工程说明或降级为 Tier 1 提交。"]
    return []


def lint_compact(message: str, comment_mode: str = "legacy") -> list[str]:
    """Validate Tier 1 compact commit: hygiene + substantive body + no empty placeholders."""
    cleaned = _strip_comments_and_verbose_diff(message, comment_mode)
    violations = _check_universal_hygiene(cleaned)
    lines = cleaned.splitlines()
    body_lines = [
        line.strip()
        for line in lines[1:]
        if line.strip() and not KNOWN_TRAILER_RE.match(line.strip())
    ]
    if not body_lines or sum(len(x) for x in body_lines) < 8:
        violations.append(
            "  - Tier 1 提交禁止单行无说明提交，请在空行后补充变更动机与改动摘要（或使用 `baton commit`）。"
        )
    violations.extend(_find_placeholder_violations(lines))
    return violations


def lint(message: str, comment_mode: str = "legacy") -> list[str]:
    """Return Tier 2 five-section violation strings; empty list means accept."""
    cleaned = _strip_comments_and_verbose_diff(message, comment_mode)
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

    violations.extend(_find_placeholder_violations(lines))
    return violations


def classify_tier(cleaned_message: str) -> str:
    """Return 'exempt', 'compact' (Tier 1), or 'full' (Tier 2)."""
    lines = cleaned_message.splitlines()
    first_line = lines[0] if lines else ""
    if EXEMPT_FIRST_LINE.match(first_line):
        return "exempt"
    m = HEADER_PREFIX_RE.match(first_line)
    has_five_section_heading = any(ANY_FIVE_SECTION_HEADING.match(line) for line in lines[1:])
    if m:
        ctype = m.group(1).lower()
        if "[RELEASE]" in first_line.upper() or has_five_section_heading:
            return "full"
        if ctype in COMPACT_TYPES:
            return "compact"
    return "full"


def lint_message(message: str, comment_mode: str = "legacy") -> tuple[bool, list[str]]:
    """Return (accepted, violations), enforcing Tier 1 or Tier 2 rules after hygiene checks."""
    cleaned = _strip_comments_and_verbose_diff(message, comment_mode)
    tier = classify_tier(cleaned)
    if tier == "exempt":
        violations = _check_universal_hygiene(cleaned)
        return (not violations), violations
    if tier == "compact":
        violations = lint_compact(cleaned, comment_mode)
        return (not violations), violations
    violations = lint(cleaned, comment_mode)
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

    repo_dir = pathlib.Path(os.getcwd())
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, errors="replace", timeout=2,
        )
        if res.returncode == 0 and res.stdout.strip():
            repo_dir = pathlib.Path(res.stdout.strip())
    except Exception:
        pass
    accepted, violations = lint_message(message, comment_mode=_git_comment_mode(message, repo_dir))
    if accepted:
        return 0

    print(HEADER)
    print("当前 Commit Message 缺失以下必填区块：" + "".join("\n" + v for v in violations))
    print(HINT)
    return 1


if __name__ == "__main__":
    sys.exit(main())

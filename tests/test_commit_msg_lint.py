"""Unit tests for the standalone commit-msg linter and its shell wrapper."""
import importlib.util
import os
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
LINT_PATH = ROOT / "hooks" / "commit_msg_lint.py"
WRAPPER = ROOT / "hooks" / "commit-msg"

spec = importlib.util.spec_from_file_location("commit_msg_lint", LINT_PATH)
lint_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lint_mod)
lint = lint_mod.lint
lint_message = lint_mod.lint_message

VALID = (
    "feat(lint): 重排五段式正文\n\n"
    "## 1. 变更摘要\n本次重排正式发版正文。\n\n"
    "## 2. 根因与决策\n"
    "- 🔴 问题现象：旧正文口径不一致。\n"
    "- 🔍 根本原因：标题和正文段混算。\n"
    "- 💡 解决方案：统一为五段正文。\n\n"
    "## 3. 官网/用户端发布日志\n- 提交更容易阅读。\n\n"
    "## 4. 实现与验证\n- 更新钩子与生成器。\n\n"
    "## 5. 风险、回滚与待办\n- 风险：旧脚本需更新。\n- 回滚：git revert <sha>。\n"
)

HEADINGS = [
    "## 1. 变更摘要",
    "## 2. 根因与决策",
    "## 3. 官网/用户端发布日志",
    "## 4. 实现与验证",
    "## 5. 风险、回滚与待办",
]
MARKERS = ["🔴 问题现象", "🔍 根本原因", "💡 解决方案"]


def test_valid_full_five_section_message_passes():
    assert lint(VALID) == []
    assert lint_message(VALID) == (True, [])


@pytest.mark.parametrize("heading", HEADINGS)
def test_each_missing_heading_is_reported(heading):
    message = VALID.replace(heading + "\n", "", 1)
    violations = lint(message)
    assert any(heading in violation for violation in violations)


@pytest.mark.parametrize("marker", MARKERS)
def test_each_missing_marker_is_reported(marker):
    message = "\n".join(line for line in VALID.splitlines() if marker not in line) + "\n"
    violations = lint(message)
    assert any(marker in violation for violation in violations)


@pytest.mark.parametrize("term", ["hooks/", "tests/", "lib/", "bin/", "PROTOCOL.md", "pytest"])
def test_section3_internal_terms_fail(term):
    message = VALID.replace("- 提交更容易阅读。", f"- 修改了 {term}。")
    assert any("第 3 段" in violation for violation in lint(message))


@pytest.mark.parametrize("term", ["hooks/", "pytest"])
def test_section4_internal_terms_pass(term):
    message = VALID.replace("- 更新钩子与生成器。", f"- 更新 {term}。")
    assert lint(message) == []


@pytest.mark.parametrize("subject", [
    "Merge branch 'main' into feature",
    "fixup! feat: 修补",
    "squash! feat: 压缩",
    "wip(x): 临时",
    "wip: 临时",
    "checkpoint: 锚点",
    "checkpoint(lint): 锚点",
    "chore(baton): 同步",
])
def test_first_line_exemptions_pass(subject):
    assert lint_message(subject + "\n") == (True, [])


def test_exemption_only_applies_to_first_line():
    message = "feat(auth): 正常主题\n\nMerge branch 'main'\nAgent Tool: claude\n"
    assert lint_message(message)[0] is False


@pytest.mark.parametrize("meta", ["Agent Tool: claude", "session id: s1"])
def test_metadata_lines_rejected(meta):
    assert any("智能体工具或会话元信息" in v for v in lint(VALID + meta + "\n"))


def test_agent_coauthor_rejected_human_coauthor_accepted():
    assert any("协作者只能是 GitHub 账户本人" in v
               for v in lint(VALID + "Co-Authored-By: Claude <c@example.com>\n"))
    assert lint(VALID + "Co-Authored-By: Alice <a@b.com>\n") == []


def test_u_fffd_rejected():
    assert any("U+FFFD" in v for v in lint(VALID.replace("摘要", "摘�要")))


def _write_msg(path, message):
    path.write_text(message, encoding="utf-8")
    return str(path)


def test_wrapper_cli_accept_reject_and_baton_test_bypass(tmp_path):
    msg = tmp_path / "MSG"
    env = dict(os.environ)
    env.pop("BATON_TEST", None)

    _write_msg(msg, VALID)
    ok = subprocess.run(["sh", str(WRAPPER), str(msg)], env=env, capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr

    _write_msg(msg, "feat: 缺五段式\n")
    bad = subprocess.run(["sh", str(WRAPPER), str(msg)], env=env, capture_output=True, text=True)
    assert bad.returncode == 1
    assert "❌ [COMMIT REJECTED] 本项目强制执行【5段式发版级提交规范】！" in bad.stdout
    assert "AGENTS.md" in bad.stdout

    env["BATON_TEST"] = "1"
    bypassed = subprocess.run(["sh", str(WRAPPER), str(msg)], env=env, capture_output=True, text=True)
    assert bypassed.returncode == 0

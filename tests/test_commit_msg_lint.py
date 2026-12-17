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
    assert "❌ [COMMIT REJECTED] Commit Message 未通过 Baton 分级规范校验！" in bad.stdout
    assert "5段式" in bad.stdout
    assert "AGENTS.md" in bad.stdout

    env["BATON_TEST"] = "1"
    bypassed = subprocess.run(["sh", str(WRAPPER), str(msg)], env=env, capture_output=True, text=True)
    assert bypassed.returncode == 0


def test_lint_rejects_merge_prefix_lookalike_wip_mojibake_and_misplaced_markers(tmp_path):
    assert lint_message("Merged broken PR\n")[0] is False
    assert lint_message("wip: 损坏\ufffd\n")[0] is False
    assert lint_message("wip: ok\n\nCo-Authored-By: Claude <c@example.com>\n")[0] is False
    assert lint_message("checkpoint: ok\nAgent Tool: claude\n")[0] is False

    # Markers only in Section 3 (missing from Section 2) must fail
    bad_markers = (
        "feat(lint): test\n\n"
        "## 1. 变更摘要\nok\n\n"
        "## 2. 根因与决策\n没有标记\n\n"
        "## 3. 官网/用户端发布日志\n🔴 问题现象\n🔍 根本原因\n💡 解决方案\n\n"
        "## 4. 实现与验证\nok\n\n"
        "## 5. 风险、回滚与待办\nok\n"
    )
    assert lint_message(bad_markers)[0] is False

    # Verbose git commit comments / >8 diff block must not trigger false Section 3 or U+FFFD rejection
    with_verbose = (
        VALID
        + "\n# 请为您的变更输入提交说明。\n"
        + "# ------------------------ >8 ------------------------\n"
        + "# Do not modify or remove the line above.\n"
        + "+ modified hooks/pre-push and pytest\n"
        + "+ bad \ufffd byte in diff\n"
    )
    assert lint_message(with_verbose) == (True, [])

    # Non-UTF-8 bytes in commit message file return exit 1 cleanly without unhandled UnicodeDecodeError
    raw_msg = tmp_path / "RAW_BAD"
    raw_msg.write_bytes(b"feat: bad\n\xff\xfe")
    res = subprocess.run(
        [os.environ.get("PYTHON", "python3"), str(LINT_PATH), str(raw_msg)],
        env={k: v for k, v in os.environ.items() if k != "BATON_TEST"},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "Traceback" not in res.stderr


@pytest.mark.parametrize("ctype", ["docs", "test", "chore", "style", "ci", "build", "refactor", "fix", "feat", "perf", "revert"])
def test_tier1_compact_commit_accepts_substantive_body_and_rejects_oneliners(ctype):
    good = f"{ctype}(cli): tighten arg parsing [DONE]\n\n变更动机：统一校验输入路径并防止空参数。\n\nBaton-Trace: refs/notes/baton\n"
    assert lint_message(good) == (True, [])

    bad_oneliner = f"{ctype}(cli): quick tweak\n"
    accepted, violations = lint_message(bad_oneliner)
    assert accepted is False
    assert any("单行无说明" in v for v in violations)

    bad_trailer_only = f"{ctype}(cli): quick tweak\n\nBaton-Trace: refs/notes/baton\n"
    assert lint_message(bad_trailer_only)[0] is False


@pytest.mark.parametrize("bad_line", [
    "- 未提供根因信息。",
    "- 🔴 问题现象：未提供。",
    "- 未提供用户向发布日志。",
    "  - 未提供验证证据。",
    "- 未提供风险说明。",
    "- 兼容：未提供兼容性说明。",
])
def test_placeholder_lines_rejected_in_tier1_and_tier2(bad_line):
    msg_t2 = VALID.replace("- 提交更容易阅读。", bad_line)
    ok2, v2 = lint_message(msg_t2)
    assert ok2 is False
    assert any("占位符" in v for v in v2)

    msg_t1 = f"fix(core): real fix\n\n变更动机：真实说明。\n{bad_line}\n"
    ok1, v1 = lint_message(msg_t1)
    assert ok1 is False
    assert any("占位符" in v for v in v1)


def test_real_word_containing_unprovided_is_not_false_positive():
    msg = (
        "fix(cli): 修复未提供 --file 参数时未提示的问题 [DONE]\n\n"
        "变更动机：未提供目标路径时应提示用户显式传入文件或 --all。\n"
    )
    assert lint_message(msg) == (True, [])


def test_fix_with_five_section_headings_still_checked_under_tier2():
    incomplete = "fix(auth): edge fix\n\n## 1. 变更摘要\n只写了第 1 段。\n"
    ok, v = lint_message(incomplete)
    assert ok is False
    assert any("缺少第 2 段" in x for x in v)


def test_daily_feat_compact_and_release_tag_requires_five_sections():
    feat_compact = "feat(core): 新增双锚点快照\n\n变更动机：支持改前安全回退。\n"
    assert lint_message(feat_compact) == (True, [])
    assert lint_mod.classify_tier(feat_compact) == "compact"

    release_bad = "feat(core): 发版 [RELEASE]\n\n只有一行说明\n"
    ok_rel, v_rel = lint_message(release_bad)
    assert ok_rel is False
    assert v_rel
    assert lint_mod.classify_tier(release_bad) == "full"


def test_leading_comment_and_blank_lines_stripped_before_classification():
    msg = "# git edit comment\n\nfix(a): ok\n\n变更动机：剥离前导注释与空行后再判定级别。\n"
    assert lint_message(msg) == (True, [])


def test_editor_mode_strips_every_hash_line_like_git_cleanup():
    # Git editor cleanup=strip removes any line beginning with `#` (no space needed),
    # so a message whose only body line is `#comment...` becomes body-less.
    msg = "fix(core): editor subject\n#this-is-a-comment-like-body-line\n"
    ok, violations = lint_message(msg, comment_mode="all")
    assert ok is False
    assert any("单行无说明" in v for v in violations)
    # Real body + non-space comment still passes; comment is dropped by Git anyway.
    with_body = "fix(core): editor subject\n\nreal body text here\n#comment-no-space\n"
    assert lint_message(with_body, comment_mode="all") == (True, [])


def test_non_editor_mode_keeps_hash_prefixed_body_lines():
    # `git commit -m ... -m "#not-a-comment"` uses cleanup=whitespace: Git keeps
    # the `#` line verbatim, so lint must count it as substantive body.
    msg = "fix(core): compact\n\n#not-a-comment\n"
    assert lint_message(msg, comment_mode="none") == (True, [])
    # `##` Tier 2 headings also survive `-m`/`baton commit` (cleanup=whitespace).
    assert lint_message(VALID, comment_mode="none") == (True, [])


def test_wrapper_hook_uses_git_editor_env_for_comment_semantics(tmp_path):
    msg = tmp_path / "MSG"
    _write_msg(msg, "fix(core): editor subject\n#this-is-a-comment-like-body-line\n")
    base_env = {k: v for k, v in os.environ.items() if k != "BATON_TEST"}

    editor_env = dict(base_env, GIT_EDITOR="vim")
    rejected = subprocess.run(["sh", str(WRAPPER), str(msg)], env=editor_env, capture_output=True, text=True)
    assert rejected.returncode == 1

    msg_none = tmp_path / "MSG2"
    _write_msg(msg_none, "fix(core): compact\n\n#not-a-comment\n")
    no_editor_env = dict(base_env, GIT_EDITOR=":")
    accepted = subprocess.run(["sh", str(WRAPPER), str(msg_none)], env=no_editor_env, capture_output=True, text=True)
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr

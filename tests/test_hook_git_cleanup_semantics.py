"""End-to-end tests for Git cleanup semantics in the prepare-commit-msg and commit-msg hooks."""
from __future__ import annotations

import importlib.util
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOKS_DIR = ROOT / "hooks"

VALID_TIER2 = (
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


class HookGitCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-hook-cleanup-")
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.xdg = self.root / "xdg-empty"
        self.xdg.mkdir()
        self.env = dict(
            os.environ,
            HOME=str(self.root),
            XDG_CONFIG_HOME=str(self.xdg),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="Test User",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test User",
            GIT_COMMITTER_EMAIL="test@example.com",
            BATON_TEST="",
        )
        for key in ("GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_CONFIG_PARAMETERS",
                    "GIT_CONFIG_COUNT", "BATON_SKIP_PREPARE_MSG", "BATON_FORCE_PREPARE_MSG",
                    "BATON_AMEND", "BATON_CHECKPOINT_MODE"):
            self.env.pop(key, None)
        self._git("init", "-q", "-b", "main")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test User")
        self._install_local_hooks()
        (self.repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        self._git("add", "seed.txt")
        self._git("commit", "--no-verify", "-qm", "chore(init): seed")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=env or self.env,
            text=True,
            capture_output=True,
            check=check,
        )

    def _install_local_hooks(self) -> None:
        hooks_dst = self.repo / ".git" / "hooks"
        hooks_dst.mkdir(parents=True, exist_ok=True)
        for name in ("prepare-commit-msg", "commit_msg_prepare.py", "commit-msg", "commit_msg_lint.py"):
            src = HOOKS_DIR / name
            if src.exists():
                dst = hooks_dst / name
                shutil.copy2(src, dst)
                if name in ("prepare-commit-msg", "commit-msg"):
                    dst.chmod(0o755)
        self._git("config", "core.hooksPath", str(hooks_dst))

    def _editor(self, name: str, message: str) -> pathlib.Path:
        payload = self.root / f"{name}.msg"
        # Simulate Git's editor file, including the user's drafted message.
        payload.write_text(message, encoding="utf-8")
        script = self.root / name
        script.write_text(
            "#!/bin/sh\ncat " + shlex.quote(str(payload)) + ' > "$1"\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def _stage_new(self, name: str, content: str = "x = 1\n") -> None:
        (self.repo / name).write_text(content, encoding="utf-8")
        self._git("add", name)

    def test_editor_mode_uses_strip_cleanup_and_git_scissors_rules(self) -> None:
        # Exercise the commit-msg cleanup rules on the raw message, without
        # prepare-commit-msg sanitizing co-authors first.
        self.env["BATON_SKIP_PREPARE_MSG"] = "1"
        self._stage_new("a.py")
        # Plain editor mode keeps non-comment text after a scissors line, so a
        # disallowed agent co-author there must still be rejected.
        editor = self._editor(
            "editor-fail",
            "fix(core): 普通编辑器提交\n\n"
            "变更动机：验证非 verbose 编辑器不会截断剪刀线后的内容。\n"
            "Co-Authored-By: Claude <c@example.com>\n"
            "# ------------------------ >8 ------------------------\n"
            "plain text after scissors\n",
        )
        self._git("config", "core.editor", str(editor))
        bad = self._git("commit", check=False)
        self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)

        # core.editor is used, so Git leaves GIT_EDITOR unset in the hook; the
        # hook must still apply cleanup=strip for all '#'-prefixed lines,
        # including the no-space form that only strip removes.
        editor = self._editor("editor-comment", "fix(core): 编辑器注释提交\n#nospace-only-body\n")
        self._git("config", "core.editor", str(editor))
        rejected = self._git("commit", check=False)
        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)

        editor = self._editor(
            "editor-ok",
            "fix(core): 编辑器正文提交\n\n"
            "变更动机：说明编辑器模式下有效正文会被保留。\n"
            "# this comment is stripped by Git\n",
        )
        self._git("config", "core.editor", str(editor))
        ok = self._git("commit", check=False)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        body = self._git("log", "-1", "--format=%B").stdout
        self.assertIn("编辑器正文提交", body)
        self.assertNotIn("this comment is stripped", body)

        # `git commit -v`/explicit scissors truncates at the scissors line, so
        # a co-author in the verbose diff must not cause a false rejection.
        self._stage_new("b.py", "y = 1\n")
        editor = self._editor(
            "editor-verbose",
            "fix(core): 详细提交模式\n\n"
            "变更动机：验证 verbose 剪刀线之后的 diff 不参与校验。\n"
            "# ------------------------ >8 ------------------------\n"
            "diff --git a/b.py b/b.py\n"
            "+Co-Authored-By: Claude <c@example.com>\n",
        )
        self._git("config", "core.editor", str(editor))
        verbose = self._git("commit", "-v", check=False)
        self.assertEqual(verbose.returncode, 0, verbose.stdout + verbose.stderr)
        verbose_body = self._git("log", "-1", "--format=%B").stdout
        self.assertNotIn("noreply", verbose_body)
        self.assertNotIn("Co-Authored-By: Claude", verbose_body)

        self._stage_new("c.py", "z = 1\n")
        editor = self._editor(
            "editor-scissors",
            "fix(core): 显式剪刀清理\n\n"
            "变更动机：编辑器显式 scissors 模式会截断剪刀线之后的内容。\n"
            "# ------------------------ >8 ------------------------\n"
            "Co-Authored-By: Claude <c@example.com>\n",
        )
        self._git("config", "core.editor", str(editor))
        scissors = self._git("commit", "--cleanup=scissors", check=False)
        self.assertEqual(scissors.returncode, 0, scissors.stdout + scissors.stderr)
        self.assertNotIn("Co-Authored-By: Claude", self._git("log", "-1", "--format=%B").stdout)

        # With -m (no editor), `--cleanup=scissors` does not truncate in Git,
        # so a disallowed co-author after the scissors line must be rejected.
        self._stage_new("d.py", "w = 1\n")
        no_editor_scissors = self._git(
            "commit", "--cleanup=scissors", "-m",
            "fix(core): 无编辑器剪刀模式\n\n"
            "变更动机：-m 下 scissors 模式不会截断，仍需校验后续内容。\n"
            "Co-Authored-By: Claude <c@example.com>\n"
            "# ------------------------ >8 ------------------------\n"
            "after\n",
            check=False,
        )
        self.assertNotEqual(no_editor_scissors.returncode, 0, no_editor_scissors.stdout + no_editor_scissors.stderr)

    def test_cleanup_modes_and_core_comment_char_match_git(self) -> None:
        self.env["BATON_SKIP_PREPARE_MSG"] = "1"
        self._stage_new("a.py")
        # core.commentChar=';' with cleanup=strip: Git keeps the '##' Tier 2
        # headings while stripping ';' comments, and the hook must agree.
        self._git("config", "core.commentChar", ";")
        ok = self._git(
            "commit", "--cleanup=strip", "-m",
            VALID_TIER2 + "; 这是分号注释\n",
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        body = self._git("log", "-1", "--format=%B").stdout
        self.assertIn("## 1. 变更摘要", body)
        self.assertNotIn("分号注释", body)

        self._stage_new("b.py")
        rejected = self._git(
            "commit", "--cleanup=strip", "-m",
            "fix(core): 仅分号注释\n;comment-only-body\n",
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0, rejected.stdout + rejected.stderr)
        self._git("config", "--unset", "core.commentChar")

        # commit.cleanup=strip applies Git's default no-editor whitespace mode
        # override, so a '#'-only body must be rejected rather than counted.
        self._git("config", "commit.cleanup", "strip")
        rejected2 = self._git("commit", "-m", "fix(core): 配置清理\n#comment-only-body\n", check=False)
        self.assertNotEqual(rejected2.returncode, 0, rejected2.stdout + rejected2.stderr)
        self._git("config", "--unset", "commit.cleanup")

        # cleanup=verbatim keeps '#' lines as substantive body content.
        verbatim = self._git(
            "commit", "--cleanup=verbatim", "-m",
            "fix(core): 原样保留正文\n#hash-line-is-real-body\n",
            check=False,
        )
        self.assertEqual(verbatim.returncode, 0, verbatim.stdout + verbatim.stderr)
        self.assertIn("#hash-line-is-real-body", self._git("log", "-1", "--format=%B").stdout)

    def test_comment_string_multichar_and_auto_comment_marker_match_git(self) -> None:
        self.env["BATON_SKIP_PREPARE_MSG"] = "1"
        # core.commentString='//': Git keeps '#' lines as content and strips
        # only '//' lines; the hook must agree.
        self._git("config", "core.commentString", "//")
        self._stage_new("cstr_a.py")
        ok = self._git(
            "commit", "--cleanup=strip", "-m",
            VALID_TIER2 + "// trailing comment\n",
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        body = self._git("log", "-1", "--format=%B").stdout
        self.assertIn("## 1. 变更摘要", body)
        self.assertNotIn("trailing comment", body)

        # Git keeps '#' lines as content under commentString='//', so a
        # hash-prefixed body must satisfy Tier 1 while a //-only body is
        # stripped away and rejected as an empty body.
        self._stage_new("cstr_b.py")
        hash_body = self._git(
            "commit", "--cleanup=strip", "-m",
            "fix(core): hash body\n\n# real body line kept\n",
            check=False,
        )
        self.assertEqual(hash_body.returncode, 0, hash_body.stdout + hash_body.stderr)
        self.assertIn("# real body line kept", self._git("log", "-1", "--format=%B").stdout)

        self._stage_new("cstr_b2.py")
        slash_only = self._git(
            "commit", "--cleanup=strip", "-m",
            "fix(core): slash comment only\n\n// stripped comment\n",
            check=False,
        )
        self.assertNotEqual(slash_only.returncode, 0, slash_only.stdout + slash_only.stderr)
        self._git("reset", "-q")

        # A single '/' line is not a comment under the multi-character marker.
        self._git("reset", "-q")
        self._stage_new("cstr_c.py")
        single_slash = self._git(
            "commit", "--cleanup=strip", "-m",
            "fix(core): slash content\n\n/single-slash-is-real-body\n",
            check=False,
        )
        self.assertEqual(single_slash.returncode, 0, single_slash.stdout + single_slash.stderr)
        self.assertIn("/single-slash-is-real-body", self._git("log", "-1", "--format=%B").stdout)
        self._git("config", "--unset", "core.commentString")

        # core.commentChar accepts the same multi-character alias.
        self._git("config", "core.commentChar", "//")
        self._stage_new("cstr_d.py")
        alias = self._git(
            "commit", "--cleanup=strip", "-m",
            "fix(core): alias slash content\n\n/single-slash-via-alias\n",
            check=False,
        )
        self.assertEqual(alias.returncode, 0, alias.stdout + alias.stderr)
        self.assertIn("/single-slash-via-alias", self._git("log", "-1", "--format=%B").stdout)
        self._git("config", "--unset", "core.commentChar")

        # auto with a template whose line starts with '#' selects ';' as the
        # comment marker, so a '#' line in the edited message is real body.
        auto_tmpl = self.root / "auto-msg-template.txt"
        auto_tmpl.write_text("# template comment line\n", encoding="utf-8")
        auto_editor = self._editor(
            "auto-editor",
            "fix(core): auto template\n\n# real body line kept\n",
        )
        self._git("config", "core.commentChar", "auto")
        self._git("config", "commit.template", str(auto_tmpl))
        self._git("config", "core.editor", str(auto_editor))
        self._stage_new("auto_a.py")
        auto_ok = self._git("commit", "--cleanup=strip", check=False)
        self.assertEqual(auto_ok.returncode, 0, auto_ok.stdout + auto_ok.stderr)
        self.assertIn("# real body line kept", self._git("log", "-1", "--format=%B").stdout)
        self._git("config", "--unset", "core.commentChar")
        self._git("config", "--unset", "commit.template")
        self._git("config", "--unset", "core.editor")

    def test_prepare_hook_preserves_editor_templates_for_non_strip_cleanup(self) -> None:
        noop_editor = self.root / "noop-editor.sh"
        noop_editor.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        noop_editor.chmod(0o755)
        self._git("config", "core.editor", str(noop_editor))

        # Untouched Git templates must stay untouched (never rewritten into a
        # conventional subject) for every cleanup mode.
        for mode in ("whitespace", "verbatim", "scissors"):
            with self.subTest(untouched=mode):
                self._stage_new(f"untouched_{mode}.py")
                r = self._git("commit", f"--cleanup={mode}", check=False)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                raw = (self.repo / ".git" / "COMMIT_EDITMSG").read_text(encoding="utf-8")
                self.assertTrue(raw.lstrip().startswith("#"), raw[:200])
                self.assertNotIn("feat(", raw)
                self.assertNotIn("改动文件（", raw)
                self._git("reset", "-q")

        # CommentString template with // must not be rewritten either.
        self._git("config", "core.commentString", "//")
        self._stage_new("untouched_cstring.py")
        r_cs = self._git("commit", check=False)
        self.assertNotEqual(r_cs.returncode, 0, r_cs.stdout + r_cs.stderr)
        raw_cs = (self.repo / ".git" / "COMMIT_EDITMSG").read_text(encoding="utf-8")
        self.assertIn("// Please enter the commit message", raw_cs)
        self.assertNotIn("feat(", raw_cs)
        self._git("reset", "-q")
        self._git("config", "--unset", "core.commentString")

        # auto with a template containing '#' selects ';' for Git's hints.
        tmpl = self.root / "auto-template.txt"
        tmpl.write_text("# template comment line\n", encoding="utf-8")
        self._git("config", "commit.template", str(tmpl))
        self._git("config", "core.commentChar", "auto")
        self._stage_new("untouched_auto.py")
        r_auto = self._git("commit", check=False)
        self.assertEqual(r_auto.returncode, 0, r_auto.stdout + r_auto.stderr)
        raw_auto = (self.repo / ".git" / "COMMIT_EDITMSG").read_text(encoding="utf-8")
        self.assertIn("; Please enter the commit message", raw_auto)
        subject_auto = self._git("log", "-1", "--format=%s").stdout.strip()
        self.assertIn("# template comment line", subject_auto)
        self.assertNotIn("Please enter", subject_auto)
        self._git("config", "--unset", "core.commentChar")
        self._git("config", "--unset", "commit.template")

        # With real user text from commit.template, template comments are
        # isolated after the auto file block, not mixed into user body.
        user_tmpl = self.root / "user-template.txt"
        user_tmpl.write_text(
            "feat(hooks): 修复模板隔离\n\n真实说明文字足够长。\n",
            encoding="utf-8",
        )
        self._git("config", "commit.template", str(user_tmpl))
        for mode in ("whitespace", "verbatim", "scissors"):
            with self.subTest(user_template=mode):
                self._stage_new(f"user_{mode}.py")
                r = self._git("commit", f"--cleanup={mode}", check=False)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                body = self._git("log", "-1", "--format=%B").stdout
                self.assertIn("feat(hooks): 修复模板隔离", body)
                self.assertIn("真实说明文字足够长。", body)
                self.assertIn("改动文件（", body)
                if mode != "scissors":
                    self.assertLess(body.index("改动文件（"), body.index("# Please enter"))
        self._git("config", "--unset", "commit.template")

    def test_reuse_message_and_literal_amend_message_are_not_amends(self) -> None:
        self._stage_new("a.py")
        first = self._git("commit", "-m", "新增模块 a", check=False)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)

        # `git commit -C HEAD` reuses HEAD's message but is not an amend; the
        # auto file block must describe only the newly staged file.
        self._stage_new("b.py")
        reused = self._git("commit", "-C", "HEAD", check=False)
        self.assertEqual(reused.returncode, 0, reused.stdout + reused.stderr)
        reused_body = self._git("log", "-1", "--format=%B").stdout
        self.assertEqual(reused_body.count("改动明细（"), 1, reused_body)
        self.assertIn("改动明细（1 个文件", reused_body)
        self.assertIn("`b.py`", reused_body)
        self.assertNotIn("`a.py`", reused_body)

        # A literal `-m` value of `--amend` is message content, not the amend option.
        self._stage_new("c.py")
        literal = self._git(
            "commit", "-m", "--amend\n\n变更动机：验证字面消息不会被当作 amend 参数。\n",
            check=False,
        )
        self.assertEqual(literal.returncode, 0, literal.stdout + literal.stderr)
        count = self._git("rev-list", "--count", "HEAD").stdout.strip()
        self.assertEqual(count, "4")
        literal_body = self._git("log", "-1", "--format=%B").stdout
        self.assertEqual(literal_body.count("改动明细（") + literal_body.count("改动文件（"), 1, literal_body)
        self.assertRegex(literal_body, r"改动(?:明细|文件)（1 个文件")
        self.assertIn("`c.py`", literal_body)
        self.assertNotIn("`a.py`", literal_body)

    def test_re_enrichment_replaces_previous_remainder_marker(self) -> None:
        for idx in range(27):
            (self.repo / f"f_{idx:02d}.py").write_text(f"v = {idx}\n", encoding="utf-8")
        self._git("add", ".")
        first = self._git("commit", "-m", "批量添加测试文件", check=False)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        first_body = self._git("log", "-1", "--format=%B").stdout
        self.assertIn("改动明细（27 个文件", first_body)
        self.assertIn("- ... 等其余 2 个文件", first_body)

        (self.repo / "f_27.py").write_text("v = 27\n", encoding="utf-8")
        self._git("add", "f_27.py")
        amended = self._git("commit", "--amend", "--no-edit", check=False)
        self.assertEqual(amended.returncode, 0, amended.stdout + amended.stderr)
        amended_body = self._git("log", "-1", "--format=%B").stdout
        self.assertEqual(amended_body.count("改动明细（"), 1, amended_body)
        self.assertEqual(amended_body.count("等其余"), 1, amended_body)
        self.assertIn("改动明细（28 个文件", amended_body)
        self.assertIn("- ... 等其余 3 个文件", amended_body)
        self.assertNotIn("等其余 2 个文件", amended_body)

    def test_hook_config_resolution_targets_repo_dir_from_another_cwd(self) -> None:
        self._git("config", "commit.cleanup", "verbatim")
        self._git("config", "core.commentString", "//")
        outside = self.root / "outside"
        outside.mkdir()
        env = dict(self.env)
        env.pop("GIT_CONFIG_PARAMETERS", None)
        env.pop("GIT_CONFIG_COUNT", None)
        original_cwd = os.getcwd()
        try:
            os.chdir(outside)
            with mock.patch.dict(os.environ, env, clear=True):
                for filename in ("commit_msg_lint.py", "commit_msg_prepare.py"):
                    with self.subTest(hook=filename):
                        mod_name = "baton_hook_" + filename.replace(".", "_")
                        spec = importlib.util.spec_from_file_location(mod_name, HOOKS_DIR / filename)
                        module = importlib.util.module_from_spec(spec)
                        assert spec and spec.loader
                        spec.loader.exec_module(module)
                        values = module._git_config_values(self.repo)
                        self.assertEqual(values.get("commit.cleanup"), "verbatim")
                        self.assertEqual(values.get("core.comment"), "//")
                        info = {
                            "cleanup": None,
                            "verbose": False,
                            "explicit_edit": True,
                            "message_supplied": False,
                            "amend": False,
                        }
                        with mock.patch.object(module, "_invoking_git_info", return_value=info):
                            spec_res = module._git_comment_mode("hello", self.repo)
                        self.assertEqual(spec_res.mode, "verbatim")
                        self.assertEqual(spec_res.comment_char, "//")
        finally:
            os.chdir(original_cwd)


if __name__ == "__main__":
    unittest.main()

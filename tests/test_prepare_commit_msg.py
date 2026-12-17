"""Tests for hooks/prepare-commit-msg and hooks/commit_msg_prepare.py.

Covers:
1. Single-line commit auto-prefix inference, AI metadata stripping (preserving human Co-Authored-By),
   and staged per-file line diff listing passing real commit-msg validation.
2. Unborn HEAD first commit compatibility (Review Focus #1).
3. Verbose `git commit -v` scissors line (`# ------------------------ >8 ------------------------`) preservation
   and isolation from body length/trailer checks (Review Focus #2).
4. `git commit --amend` idempotency refreshing existing file list block in place (Review Focus #3).
5. Hand-written multiline commit body preservation (`改动文件（...` inserted before trailers).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO / "hooks"

sys.path.insert(0, str(HOOKS_DIR))
try:
    import commit_msg_prepare as prep_mod  # noqa: E402
except ImportError:  # Expected during Task 3 RED step
    prep_mod = None  # type: ignore[assignment]


class PrepareCommitMsgTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-prep-msg-")
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.xdg = self.root / "xdg-empty"
        self.xdg.mkdir(parents=True)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.base_env = dict(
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
        self.base_env.pop("BATON_SKIP_PREPARE_MSG", None)
        self.base_env.pop("BATON_FORCE_PREPARE_MSG", None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, repo: pathlib.Path, *args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            env=env or self.base_env,
            text=True,
            capture_output=True,
            check=check,
        )

    def _install_local_hooks(self, repo: pathlib.Path) -> None:
        hooks_dst = repo / ".git" / "hooks"
        hooks_dst.mkdir(parents=True, exist_ok=True)
        for name in ("prepare-commit-msg", "commit_msg_prepare.py", "commit-msg", "commit_msg_lint.py"):
            src = HOOKS_DIR / name
            if src.exists():
                dst = hooks_dst / name
                shutil.copy2(src, dst)
                if name in ("prepare-commit-msg", "commit-msg"):
                    dst.chmod(0o755)
        self._git(repo, "config", "core.hooksPath", str(hooks_dst))

    def test_single_line_commit_strips_ai_coauthor_infers_prefix_and_lists_files(self) -> None:
        self._git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("line1\n", encoding="utf-8")
        self._git(self.repo, "add", "a.txt")
        self._git(self.repo, "commit", "-qm", "chore: init baseline")

        self._install_local_hooks(self.repo)
        (self.repo / "lib").mkdir()
        (self.repo / "lib" / "helper.py").write_text("def ok():\n    return True\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("line1\nline2\n", encoding="utf-8")
        self._git(self.repo, "add", "lib/helper.py", "a.txt")

        raw_msg = (
            "修复单行提交缺少前缀的问题\n\n"
            "Agent Tool: claude\n"
            "Session ID: sess-123\n"
            "Co-Authored-By: Claude Sonnet 4 <noreply@anthropic.com>\n"
            "Co-Authored-By: Alice <alice@example.com>\n"
        )
        r = self._git(self.repo, "commit", "-m", raw_msg, check=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        body = self._git(self.repo, "log", "-1", "--format=%B").stdout
        first_line = body.splitlines()[0]
        self.assertRegex(first_line, r"^fix(?:\([^\)]+\))?:\s+修复单行提交缺少前缀的问题")
        self.assertNotIn("Agent Tool:", body)
        self.assertNotIn("Session ID:", body)
        self.assertNotIn("noreply@anthropic.com", body)
        self.assertIn("Co-Authored-By: Alice <alice@example.com>", body)
        self.assertIn("改动明细（2 个文件", body)
        self.assertIn("`a.txt`", body)
        self.assertIn("`lib/helper.py`", body)

        # Also verify multiline hand-written body keeps author prose + appends 改动文件（
        (self.repo / "a.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        self._git(self.repo, "add", "a.txt")
        r2 = self._git(
            self.repo,
            "commit",
            "-m",
            "refactor(lib): 简化解析分支\n\n抽离通用扫描辅助函数以降低圈复杂度。\n\n"
            "Co-Authored-By: Codex <codex@openai.com>\n"
            "Co-Authored-By: Bob <bob@example.com>\n",
            check=False,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        body2 = self._git(self.repo, "log", "-1", "--format=%B").stdout
        self.assertIn("抽离通用扫描辅助函数以降低圈复杂度。", body2)
        self.assertIn("改动文件（1 个文件", body2)
        self.assertNotIn("codex@openai.com", body2)
        self.assertIn("Co-Authored-By: Bob <bob@example.com>", body2)
        self.assertLess(body2.index("改动文件（"), body2.index("Co-Authored-By: Bob <bob@example.com>"))

    def test_verbose_scissors_comments_unborn_head_and_amend_idempotency(self) -> None:
        self.assertIsNotNone(prep_mod, "hooks/commit_msg_prepare.py is not implemented yet")

        # 1) Review Focus #1: unborn HEAD initial commit
        unborn = self.root / "unborn"
        unborn.mkdir()
        self._git(unborn, "init", "-q", "-b", "main")
        self._install_local_hooks(unborn)
        (unborn / "app.py").write_text("print('hi')\nprint('two')\n", encoding="utf-8")
        self._git(unborn, "add", "app.py")

        r_init = self._git(unborn, "commit", "-m", "新增核心模块", check=False)
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
        init_body = self._git(unborn, "log", "-1", "--format=%B").stdout
        self.assertRegex(init_body.splitlines()[0], r"^feat(?:\([^\)]+\))?:\s+新增核心模块")
        self.assertIn("改动明细（1 个文件", init_body)
        self.assertIn("`app.py`", init_body)
        self.assertIn("+2", init_body)

        # 2) Review Focus #2: `git commit -v` scissors + `#` comments preserved verbatim
        (unborn / "app.py").write_text("print('hi')\nprint('two')\nprint('three')\n", encoding="utf-8")
        self._git(unborn, "add", "app.py")
        verbose_tail = (
            "# ------------------------ >8 ------------------------\n"
            "# Do not modify or remove the line above.\n"
            "diff --git a/app.py b/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "+Agent Tool: fake-inside-diff\n"
            "+print('three')\n"
        )
        raw_verbose = (
            "修复缓存穿透\n"
            "# Please enter the commit message for your changes.\n"
            "#\n"
            + verbose_tail
        )
        prepared_v = prep_mod.prepare_message(raw_verbose, unborn, commit_source="")
        self.assertTrue(prepared_v.endswith(verbose_tail), f"scissors diff mutated:\n{prepared_v}")
        above_scissors = prepared_v.split("# ------------------------ >8 ------------------------", 1)[0]
        self.assertRegex(above_scissors.splitlines()[0], r"^fix(?:\([^\)]+\))?:\s+修复缓存穿透")
        self.assertIn("变更动机：", above_scissors)
        self.assertIn("改动明细（1 个文件", above_scissors)
        self.assertIn("# Please enter the commit message", above_scissors)

        # 3) Review Focus #3: `git commit --amend` idempotency replaces file block in place
        (unborn / "extra.py").write_text("x = 1\n", encoding="utf-8")
        self._git(unborn, "add", "extra.py")
        r_amend = self._git(unborn, "commit", "--amend", "--no-edit", check=False)
        self.assertEqual(r_amend.returncode, 0, r_amend.stdout + r_amend.stderr)
        amended_body = self._git(unborn, "log", "-1", "--format=%B").stdout
        self.assertEqual(amended_body.count("改动明细（"), 1, f"duplicate file list on amend:\n{amended_body}")
        self.assertIn("改动明细（2 个文件", amended_body)
        self.assertIn("`extra.py`", amended_body)

        # Idempotent also when amending multiline 改动文件（...） directly via prepare_message
        twice_multiline = prep_mod.prepare_message(
            "refactor(core): 优化结构\n\n手写说明保留至少八个字。\n\n改动文件（1 个文件，+1 / -0 行）：\n- [M] `old.py` (+1 / -0)\n",
            unborn,
            commit_source="commit",
        )
        self.assertEqual(twice_multiline.count("改动文件（"), 1)
        self.assertNotIn("old.py", twice_multiline)
        self.assertIn("`extra.py`", twice_multiline)

        # Merge source keeps merge message while still stripping AI metadata
        merged = prep_mod.prepare_message(
            "Merge branch 'feat/x'\n\nAgent Tool: codex\n",
            unborn,
            commit_source="merge",
        )
        self.assertEqual(merged.strip(), "Merge branch 'feat/x'")

        # BATON_SKIP_PREPARE_MSG=1 leaves message untouched via hook CLI
        msg_file = self.root / "SKIP_MSG"
        msg_file.write_text("raw untouched\n", encoding="utf-8")
        skip_env = dict(self.base_env, BATON_SKIP_PREPARE_MSG="1")
        r_skip = subprocess.run(
            ["sh", str(HOOKS_DIR / "prepare-commit-msg"), str(msg_file), "message"],
            cwd=unborn,
            env=skip_env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(r_skip.returncode, 0)
        self.assertEqual(msg_file.read_text(encoding="utf-8"), "raw untouched\n")

    def test_amend_with_new_file_preserves_original_commit_files_and_aligns_prefix_rules(self) -> None:
        self.assertIsNotNone(prep_mod)
        sys.path.insert(0, str(HOOKS_DIR))
        import commit_msg_lint as lint_mod  # noqa: E402

        self._git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(self.repo, "add", "base.txt")
        self._git(self.repo, "commit", "-qm", "chore: seed")

        self._install_local_hooks(self.repo)
        (self.repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        self._git(self.repo, "add", "a.py")
        r1 = self._git(self.repo, "commit", "-m", "新增模块 a", check=False)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        # Stage only b.py and amend: both a.py and b.py must appear in 改动明细
        (self.repo / "b.py").write_text("b = 2\n", encoding="utf-8")
        self._git(self.repo, "add", "b.py")
        r_amend = self._git(self.repo, "commit", "--amend", "--no-edit", check=False)
        self.assertEqual(r_amend.returncode, 0, r_amend.stdout + r_amend.stderr)
        amended_body = self._git(self.repo, "log", "-1", "--format=%B").stdout
        self.assertIn("改动明细（2 个文件", amended_body)
        self.assertIn("`a.py`", amended_body)
        self.assertIn("`b.py`", amended_body)

        # Prefix normalization matches commit_msg_lint rules
        for raw_subj in ("Note: clarify config", "fix:no-space"):
            prepared = prep_mod.prepare_message(raw_subj + "\n", self.repo, commit_source="message")
            ok, violations = lint_mod.lint_message(prepared)
            self.assertTrue(ok, f"{raw_subj} failed lint after prepare:\n{prepared}\n{violations}")

        # More than 25 staged files collapses tail
        for idx in range(27):
            (self.repo / f"f_{idx:02d}.py").write_text(f"v = {idx}\n", encoding="utf-8")
        self._git(self.repo, "add", ".")
        many_msg = prep_mod.prepare_message("批量添加测试文件\n", self.repo, commit_source="message")
        self.assertIn("改动明细（27 个文件", many_msg)
        self.assertIn("- ... 等其余 2 个文件", many_msg)

    def test_editor_vs_message_comment_modes(self) -> None:
        self.assertIsNotNone(prep_mod)
        self._git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "seed.py").write_text("seed = 1\n", encoding="utf-8")
        self._git(self.repo, "add", "seed.py")
        self._git(self.repo, "commit", "-qm", "chore: seed")
        (self.repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        self._git(self.repo, "add", "a.py")

        # Editor mode (cleanup=strip): `#comment` without a space is a comment; it
        # must not count as substantive body, so prepare injects the auto body.
        edited = prep_mod.prepare_message(
            "fix(core): subject\n#hash-comment-without-space\n",
            self.repo,
            commit_source="",
            comment_mode="all",
        )
        self.assertIn("变更动机：", edited)
        self.assertIn("改动明细（1 个文件", edited)
        self.assertIn("`a.py`", edited)
        self.assertIn("#hash-comment-without-space", edited)

        # `-m` mode (cleanup=whitespace): `#not-a-comment` is real body content and
        # must stay in the body instead of being treated as a stripped comment.
        compact = prep_mod.prepare_message(
            "fix(core): subject\n#not-a-comment\n",
            self.repo,
            commit_source="message",
            comment_mode="none",
        )
        self.assertIn("#not-a-comment", compact)
        self.assertLess(compact.index("#not-a-comment"), compact.index("改动文件（"))

    def test_amend_with_minus_m_detects_amend_and_lists_both_files(self) -> None:
        self.assertIsNotNone(prep_mod)
        self._git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self._git(self.repo, "add", "base.txt")
        self._git(self.repo, "commit", "-qm", "chore: seed")
        self._install_local_hooks(self.repo)

        (self.repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        self._git(self.repo, "add", "a.py")
        r1 = self._git(self.repo, "commit", "-m", "新增模块 a", check=False)
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        # `git commit --amend -m` passes prepare-commit-msg source=message/empty sha;
        # the hook must still detect amend and diff the index against HEAD~1.
        (self.repo / "b.py").write_text("b = 2\n", encoding="utf-8")
        self._git(self.repo, "add", "b.py")
        r_amend = self._git(self.repo, "commit", "--amend", "-m", "更新功能", check=False)
        self.assertEqual(r_amend.returncode, 0, r_amend.stdout + r_amend.stderr)
        amended_body = self._git(self.repo, "log", "-1", "--format=%B").stdout
        self.assertIn("改动明细（2 个文件", amended_body)
        self.assertIn("`a.py`", amended_body)
        self.assertIn("`b.py`", amended_body)
        self.assertIn("更新功能", amended_body)


class ActiveLeaseSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-lease-summary-")
        self.repo = pathlib.Path(self.tmp.name).resolve()
        (self.repo / ".agent-baton").mkdir(parents=True)
        self.events = self.repo / ".agent-baton" / "events.jsonl"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write(self, rows: list[dict]) -> None:
        self.events.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )

    def _iso(self, hours_ago: float) -> str:
        ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
        return ts.isoformat().replace("+00:00", "Z")

    def test_expired_lease_is_ignored(self) -> None:
        self.assertIsNotNone(prep_mod)
        self._write([
            {"kind": "start", "session_id": "s-old", "tool": "codex",
             "ts": self._iso(5), "summary": "stale work"},
        ])
        self.assertEqual(prep_mod._active_lease_summary(self.repo), "")

    def test_heartbeat_renews_expiry_preserves_summary_and_matches_alias(self) -> None:
        self.assertIsNotNone(prep_mod)
        self._write([
            {"kind": "start", "session_id": "s1", "tool": "claude-code",
             "ts": self._iso(6), "summary": "实现租约续期"},
            {"kind": "heartbeat", "session_id": "s1", "tool": "cc",
             "ts": self._iso(1), "summary": ""},
        ])
        self.assertEqual(prep_mod._active_lease_summary(self.repo), "实现租约续期")

    def test_private_malformed_and_wrong_tool_finish_are_ignored(self) -> None:
        self.assertIsNotNone(prep_mod)
        self._write([
            {"kind": "start", "session_id": "s-private", "tool": "codex",
             "ts": self._iso(0.1), "summary": "private work", "private": True},
            {"_malformed": 1, "raw": "broken"},
            {"kind": "start", "session_id": "s1", "tool": "claude-code",
             "ts": self._iso(0.5), "summary": "真实工作"},
            {"kind": "finish", "session_id": "s1", "tool": "codex",
             "ts": self._iso(0.4), "summary": "wrong tool"},
            {"kind": "heartbeat", "session_id": "s1", "tool": "gemini",
             "ts": self._iso(0.2), "summary": "other tool"},
        ])
        self.assertEqual(prep_mod._active_lease_summary(self.repo), "真实工作")

        self._write([
            {"kind": "start", "session_id": "s1", "tool": "agy",
             "ts": self._iso(0.5), "summary": "real work"},
            {"kind": "finish", "session_id": "s1", "tool": "antigravity",
             "ts": self._iso(0.4)},
        ])
        self.assertEqual(prep_mod._active_lease_summary(self.repo), "")


if __name__ == "__main__":
    unittest.main()

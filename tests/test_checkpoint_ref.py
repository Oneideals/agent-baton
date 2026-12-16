"""Tests for opt-in ref-mode checkpoints that never touch HEAD or the index."""
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"


class RefCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-ref-checkpoint-")
        self.home = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ)
        self.env["BATON_TEST"] = "1"
        self.env["AGENT_BATON_HOME"] = str(self.home / ".agent-baton")
        self.env["HOME"] = str(self.home)
        self.env["XDG_CONFIG_HOME"] = str(self.home / "xdg")
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.env["GIT_CONFIG_SYSTEM"] = os.devnull
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.git(["init", "-q"], env=self.env)
        self.git(["config", "user.email", "test@example.com"], env=self.env)
        self.git(["config", "user.name", "Test"], env=self.env)
        (self.repo / "a.txt").write_text("original\n")
        self.git(["add", "a.txt"], env=self.env)
        self.git(["commit", "-qm", "init"], env=self.env)
        subprocess.run([str(CLI), "init", str(self.repo)], env=self.env,
                       capture_output=True, text=True, check=True)

    def git(self, args, env=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], env=env or os.environ,
                              capture_output=True, text=True)

    def run_cli(self, *args, env=None):
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env or self.env,
                              capture_output=True, text=True)

    def index_tree(self):
        """Snapshot the real index into a tree using a separate temp index."""
        fd, path = tempfile.mkstemp(prefix="baton-verify-index-")
        os.close(fd)
        os.unlink(path)
        env = dict(os.environ, GIT_INDEX_FILE=path)
        try:
            self.git(["read-tree", "HEAD"], env=env)
            r = self.git(["write-tree"], env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.strip()
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def test_ref_checkpoint_leaves_head_and_index_untouched(self):
        head_before = self.git(["rev-parse", "HEAD"]).stdout.strip()
        index_before = self.index_tree()
        (self.repo / "a.txt").write_text("changed\n")
        (self.repo / "new.txt").write_text("new\n")

        r = self.run_cli("checkpoint", "--tool", "claude", "--summary", "snapshot",
                         "--mode", "ref", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["committed"])
        self.assertEqual(data["mode"], "ref")
        self.assertTrue(data["ref"].startswith("refs/baton/checkpoints/"))

        self.assertEqual(self.git(["rev-parse", "HEAD"]).stdout.strip(), head_before)
        self.assertEqual(self.index_tree(), index_before)
        # Worktree changes remain uncommitted.
        self.assertEqual((self.repo / "a.txt").read_text(), "changed\n")

        refs = self.git(["for-each-ref", "--format=%(refname)", "refs/baton/checkpoints"])
        self.assertIn(data["ref"], refs.stdout.splitlines())

    def test_checkpoints_lists_ref_snapshots(self):
        (self.repo / "a.txt").write_text("for listing\n")
        r = self.run_cli("checkpoint", "--tool", "claude", "--summary", "ref snapshot",
                         "--mode", "ref", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        r = self.run_cli("checkpoints", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        listing = json.loads(r.stdout)
        refs = [c for c in listing["checkpoints"] if c.get("mode") == "ref"]
        self.assertTrue(refs)
        self.assertEqual(refs[0]["ref"], data["ref"])
        text = self.run_cli("checkpoints").stdout
        self.assertIn("[ref]", text)
        self.assertIn(data["ref"], text)

    def test_rollback_ref_restores_contents_and_removes_added_file(self):
        (self.repo / "a.txt").write_text("snapshot version\n")
        r = self.run_cli("checkpoint", "--tool", "claude", "--summary", "base",
                         "--mode", "ref", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        ref = json.loads(r.stdout)["ref"]
        head_before = self.git(["rev-parse", "HEAD"]).stdout.strip()

        # Post-snapshot changes: modify tracked file, add new file.
        (self.repo / "a.txt").write_text("later change\n")
        (self.repo / "added-after.txt").write_text("should be removed\n")
        rb = self.run_cli("rollback", "--checkpoint", ref, "--force", "--json")
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        rb_data = json.loads(rb.stdout)
        self.assertTrue(rb_data["rolled_back"])
        self.assertEqual(rb_data["mode"], "ref")

        self.assertEqual((self.repo / "a.txt").read_text(), "snapshot version\n")
        self.assertFalse((self.repo / "added-after.txt").exists())
        self.assertEqual(self.git(["rev-parse", "HEAD"]).stdout.strip(), head_before)

        events = self.run_cli("timeline", "--json")
        self.assertIn('"mode": "ref"', events.stdout)

    def test_ref_mode_supports_unborn_head_and_rollback(self):
        empty = self.home / "empty-repo"
        empty.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=empty, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=empty, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=empty, check=True)
        (empty / "first.py").write_text("v = 1\n")
        r = subprocess.run(
            [str(CLI), "checkpoint", "--tool", "claude", "--summary", "unborn snap", "--mode", "ref", "--json"],
            cwd=empty, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["committed"])
        self.assertEqual(data["mode"], "ref")
        ref = data["ref"]

        # Modify post-snapshot and restore back onto the snapshot even before first commit
        (empty / "first.py").write_text("v = 999\n")
        (empty / "extra.tmp").write_text("temp\n")
        rb = subprocess.run(
            [str(CLI), "rollback", "--checkpoint", ref, "--force", "--json"],
            cwd=empty, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual((empty / "first.py").read_text(), "v = 1\n")
        self.assertFalse((empty / "extra.tmp").exists())

    def test_default_mode_is_ref_and_commit_mode_still_supported(self):
        from sys import path as sys_path
        sys_path.insert(0, str(ROOT / "lib"))
        from baton_core import Store
        store = Store(pathlib.Path(self.env["AGENT_BATON_HOME"]))
        self.assertEqual(store.checkpoint_mode(), "ref")
        head_before = self.git(["rev-parse", "HEAD"]).stdout.strip()
        (self.repo / "a.txt").write_text("default mode\n")
        r = self.run_cli("checkpoint", "--tool", "claude", "--summary", "default", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data.get("mode"), "ref")
        self.assertEqual(self.git(["rev-parse", "HEAD"]).stdout.strip(), head_before)

        # Explicit --mode commit remains available when requested
        (self.repo / "b.txt").write_text("explicit commit mode\n")
        rc = self.run_cli("checkpoint", "--tool", "claude", "--summary", "explicit", "--mode", "commit", "--json")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        cdata = json.loads(rc.stdout)
        self.assertEqual(cdata.get("mode"), "commit")
        self.assertNotEqual(self.git(["rev-parse", "HEAD"]).stdout.strip(), head_before)

    def test_rollback_ref_single_file_and_untracked_backup(self):
        (self.repo / "a.txt").write_text("snap-a\n")
        (self.repo / "b.txt").write_text("snap-b\n")
        r = self.run_cli("checkpoint", "--tool", "claude", "--summary", "two-files",
                         "--mode", "ref", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        ref = json.loads(r.stdout)["ref"]

        # 1) Single-file rollback leaves other modified files untouched
        (self.repo / "a.txt").write_text("dirty-a\n")
        (self.repo / "b.txt").write_text("dirty-b\n")
        rb_one = self.run_cli("rollback", "--checkpoint", ref, "--file", "a.txt", "--json")
        self.assertEqual(rb_one.returncode, 0, rb_one.stdout + rb_one.stderr)
        self.assertEqual((self.repo / "a.txt").read_text(), "snap-a\n")
        self.assertEqual((self.repo / "b.txt").read_text(), "dirty-b\n")

        # 2) Full --force rollback backs up post-snapshot untracked files before removing them
        (self.repo / "draft-notes.md").write_text("valuable draft\n")
        rb_full = self.run_cli("rollback", "--checkpoint", ref, "--force", "--json")
        self.assertEqual(rb_full.returncode, 0, rb_full.stdout + rb_full.stderr)
        rb_info = json.loads(rb_full.stdout)
        self.assertFalse((self.repo / "draft-notes.md").exists())
        backup_dir = pathlib.Path(rb_info["backed_up_untracked"])
        self.assertEqual((backup_dir / "draft-notes.md").read_text(), "valuable draft\n")

    def test_secret_false_positive_all_caps_marker_and_single_file_isolation(self):
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from baton_core import Store
        store = Store(pathlib.Path(self.env["AGENT_BATON_HOME"]))

        # 1) ALL_CAPS_SNAKE_CASE 常量赋值与路径赋值不再误报为 Generic API Token Assignment
        marker_line = "secret_" + 'marker = "SECRET_USER_PROMPT_MARKER"\n'
        path_line = "token_" + 'path = "/Users/dev/project/token_store.json"\n'
        (self.repo / "test_fixture.py").write_text(marker_line + path_line, encoding="utf-8")
        cp_clean = store.checkpoint(self.repo, "codex", "fixture constants", phase="pre-turn")
        self.assertTrue(cp_clean["committed"])
        self.assertEqual(cp_clean["phase"], "pre-turn")
        self.assertFalse(cp_clean.get("excluded_secret_files"))

        # 2) 某单个文件含真实 sk-... 密钥时，ref 快照仅剔除该文件并保护其余干净文件
        fake_sk = "sk-" + ("A1b2C3d4" * 4)
        (self.repo / "leaked.py").write_text(f'API_KEY = "{fake_sk}"\n', encoding="utf-8")
        (self.repo / "safe_feature.py").write_text("x = 42\n", encoding="utf-8")
        cp_iso = store.checkpoint(self.repo, "codex", "isolate secret file", phase="post-turn")
        self.assertTrue(cp_iso["committed"])
        self.assertIn("leaked.py", cp_iso.get("excluded_secret_files", []))
        tree_files = self.git(["ls-tree", "--name-only", "-r", cp_iso["full_commit"]], env=self.env).stdout.splitlines()
        self.assertIn("safe_feature.py", tree_files)
        self.assertNotIn("leaked.py", tree_files)

        # 3) Review Focus #4: 若唯一新增脏文件是真实密钥，剔除后树与上一快照一致，返回 committed=False 而非崩溃
        cp_all_sec = store.checkpoint(self.repo, "codex", "only secret dirty")
        self.assertFalse(cp_all_sec["committed"])
        self.assertIn("leaked.py", cp_all_sec.get("excluded_secret_files", []))

        # 4) 正式 baton commit 面对真实密钥依然严格报错中止
        with self.assertRaises(ValueError):
            store.commit(self.repo, tool="codex", summary="must block real secret", stage_all=True)
        (self.repo / "leaked.py").unlink()

        # 5) 含 `=` 或 `:` 的明文密钥不可借助末尾大写段绕过 _scan_text_for_secret
        self.assertIsNotNone(store._scan_text_for_secret("api_" + "key = abc12345=CONST_NAME"))
        self.assertIsNotNone(store._scan_text_for_secret("api_" + 'key = "abc12345:CONST_NAME"'))

        # 6) 干净工作树执行 save_pre_destructive_backup 也保存当前 HEAD 的 undo 快照
        clean_repo = self.home / "clean-destr"
        clean_repo.mkdir()
        subprocess.run(["git", "-C", str(clean_repo), "init", "-q", "-b", "main"], env=self.env, check=True)
        subprocess.run(["git", "-C", str(clean_repo), "config", "user.email", "t@t.t"], env=self.env, check=True)
        subprocess.run(["git", "-C", str(clean_repo), "config", "user.name", "T"], env=self.env, check=True)
        (clean_repo / "k.py").write_text("k = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(clean_repo), "add", "k.py"], env=self.env, check=True)
        subprocess.run(["git", "-C", str(clean_repo), "commit", "-qm", "seed"], env=self.env, check=True)
        store.register_project(clean_repo)
        bk = store.save_pre_destructive_backup(clean_repo, "git reset --hard HEAD~1")
        self.assertTrue(bk["backed_up"])
        self.assertTrue(bk.get("undo_ref"))

    def test_pre_turn_and_uncheckpointed_dirty_rollback_plus_unborn_head(self):
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from baton_core import Store
        store = Store(pathlib.Path(self.env["AGENT_BATON_HOME"]))

        # 工作区原有未提交好代码 -> pre-turn 基线
        (self.repo / "a.txt").write_text("user-dirty-good\n", encoding="utf-8")
        cp_pre = store.checkpoint(self.repo, "antigravity", "auto pre-turn", auto=True, phase="pre-turn")
        self.assertEqual(cp_pre["phase"], "pre-turn")

        # Agent 改到一半改坏文件且未打 post-turn 快照，直接裸跑 rollback(steps=1) 免 force 退回 cp_pre
        (self.repo / "a.txt").write_text("broken-mid-turn\n", encoding="utf-8")
        (self.repo / "stray.py").write_text("bad\n", encoding="utf-8")
        rb_mid = store.rollback(self.repo, steps=1)
        self.assertTrue(rb_mid["rolled_back"])
        self.assertTrue(rb_mid.get("undo_ref"))
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "user-dirty-good\n")
        self.assertFalse((self.repo / "stray.py").exists())

        # Agent 完整跑完一轮并打了 post-turn 快照，--pre-turn 一步跨过 post-turn 退回 cp_pre
        (self.repo / "a.txt").write_text("turn-finished-wrong\n", encoding="utf-8")
        store.checkpoint(self.repo, "antigravity", "post turn", auto=True, phase="post-turn")
        rb_pre = store.rollback(self.repo, pre_turn=True)
        self.assertTrue(rb_pre["rolled_back"])
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "user-dirty-good\n")

        # Review Focus #1: unborn HEAD 空仓库执行 rollback --pre-turn 先存 undo 再清空工作区
        unborn = self.home / "unborn-rb"
        unborn.mkdir()
        subprocess.run(["git", "-C", str(unborn), "init", "-q", "-b", "main"], env=self.env, check=True)
        store.register_project(unborn)
        (unborn / "draft.py").write_text("draft = 1\n", encoding="utf-8")
        rb_unborn = store.rollback(unborn, pre_turn=True)
        self.assertTrue(rb_unborn["rolled_back"])
        self.assertFalse((unborn / "draft.py").exists())
        store.rollback(unborn, undo=True, force=True)
        self.assertEqual((unborn / "draft.py").read_text(encoding="utf-8"), "draft = 1\n")


if __name__ == "__main__":
    unittest.main()

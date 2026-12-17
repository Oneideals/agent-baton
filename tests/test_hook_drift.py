"""Tests for read-only `baton doctor --hooks` drift detection."""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
CANONICAL_DIR = ROOT / "hooks"


class HookDriftTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-hook-drift-")
        self.home = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.env = dict(os.environ)
        self.env["BATON_TEST"] = "1"
        self.env["AGENT_BATON_HOME"] = str(self.home / ".agent-baton")
        self.env["HOME"] = str(self.home)
        self.env["XDG_CONFIG_HOME"] = str(self.home / "xdg")
        self.env["GIT_CONFIG_GLOBAL"] = str(self.home / "gitconfig")
        self.env["GIT_CONFIG_SYSTEM"] = os.devnull
        self.env.pop("GIT_CONFIG_NOSYSTEM", None)
        # A global hooksPath in an isolated HOME; never touch the real ~/.githooks.
        self.global_hooks = self.home / ".githooks"
        self.global_hooks.mkdir(parents=True)
        sys.path.insert(0, str(ROOT / "lib"))
        from baton_core import Store

        for name, req_exec in Store.GIT_HOOK_SPECS:
            src = CANONICAL_DIR / name
            if src.exists():
                dst = self.global_hooks / name
                shutil.copyfile(src, dst)
                dst.chmod(0o755 if req_exec else 0o644)
        self._git(["config", "--global", "core.hooksPath", str(self.global_hooks)])
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git(["init", "-q"], cwd=self.repo)
        self._git(["config", "user.email", "test@example.com"], cwd=self.repo)
        self._git(["config", "user.name", "Test"], cwd=self.repo)
        (self.repo / "a").write_text("x")
        self._git(["add", "a"], cwd=self.repo)
        self._git(["commit", "-qm", "init"], cwd=self.repo)

    def _git(self, args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.home, env=self.env,
                              capture_output=True, text=True)

    def run_doctors(self, *extra):
        return subprocess.run([str(CLI), "doctor", "--hooks", *extra], cwd=self.repo,
                              env=self.env, capture_output=True, text=True)

    def register(self):
        r = subprocess.run([str(CLI), "init", str(self.repo)], cwd=self.repo,
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_matching_hooks_are_ok(self):
        self.register()
        r = self.run_doctors()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("overall: ok", r.stdout)
        self.assertIn("pre-push=ok", r.stdout)
        self.assertIn("prepare-commit-msg=ok", r.stdout)
        self.assertIn("post-commit=ok", r.stdout)
        j = self.run_doctors("--json")
        self.assertEqual(j.returncode, 0, j.stderr)
        report = json.loads(j.stdout)
        self.assertEqual(report["overall"], "ok")
        self.assertFalse(report["drift"])
        self.assertEqual(report["projects"][0]["files"].get("post-commit"), "ok")
        self.assertEqual(report["projects"][0]["files"].get("commit_msg_prepare.py"), "ok")

    def test_drifted_copy_is_detected(self):
        self.register()
        (self.global_hooks / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        r = self.run_doctors()
        self.assertEqual(r.returncode, 1)
        self.assertIn("pre-push=drift", r.stdout)
        self.assertIn("overall: drift", r.stdout)
        j = self.run_doctors("--json")
        report = json.loads(j.stdout)
        self.assertTrue(report["drift"])
        self.assertEqual(report["projects"][0]["files"]["pre-push"], "drift")

    def test_non_executable_hook_is_drift(self):
        self.register()
        (self.global_hooks / "pre-push").chmod(0o644)
        r = self.run_doctors()
        self.assertEqual(r.returncode, 1)
        self.assertIn("pre-push=drift", r.stdout)
        self.assertIn("overall: drift", r.stdout)

    def test_non_executable_python_helper_is_not_drift(self):
        self.register()
        (self.global_hooks / "commit_msg_lint.py").chmod(0o644)
        r = self.run_doctors()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_no_local_hookspath_inherits_global(self):
        self.register()
        # No local core.hooksPath set; global one still applies.
        local = self._git(["config", "--local", "--get", "core.hooksPath"], cwd=self.repo)
        self.assertNotEqual(local.returncode, 0)
        r = self.run_doctors("--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertIn(str(self.global_hooks), report["projects"][0]["hooks_dir"])
        self.assertEqual(report["projects"][0]["files"]["pre-push"], "ok")

    def test_stale_git_dir_hooks_shadowed_by_hookspath(self):
        self.register()
        legacy = self.repo / ".git" / "hooks"
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        r = self.run_doctors()
        # shadowed 是「当前不生效的潜在风险」，算警告而不是 drift：
        # 全机遍地 .git/hooks 残留时若算失败，这条检查就进不了 cron。
        self.assertEqual(r.returncode, 0)
        self.assertIn("pre-push:shadowed(stale)", r.stdout)
        j = self.run_doctors("--json")
        report = json.loads(j.stdout)
        self.assertIn("pre-push:shadowed(stale)", report["projects"][0]["shadowed"])
        self.assertTrue(report["has_warnings"])
        self.assertFalse(report["drift"])

    def test_missing_effective_hook_is_reported(self):
        self.register()
        (self.global_hooks / "commit-msg").unlink()
        r = self.run_doctors()
        self.assertEqual(r.returncode, 1)
        self.assertIn("commit-msg=missing", r.stdout)

    def test_drifted_linter_py_and_shadowed_does_not_mask_drift(self):
        self.register()
        # Tamper with commit_msg_lint.py while commit-msg wrapper stays intact,
        # AND plant a stale .git/hooks/commit_msg_lint.py to verify shadowed never masks drift.
        (self.global_hooks / "commit_msg_lint.py").write_text("# drifted\n")
        legacy = self.repo / ".git" / "hooks"
        legacy.mkdir(parents=True, exist_ok=True)
        (legacy / "commit_msg_lint.py").write_text("# stale\n")
        r = self.run_doctors("--json")
        self.assertEqual(r.returncode, 1)
        report = json.loads(r.stdout)
        self.assertTrue(report["drift"])
        self.assertEqual(report["projects"][0]["files"]["commit_msg_lint.py"], "drift")


if __name__ == "__main__":
    unittest.main()

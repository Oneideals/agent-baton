import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BATON = ROOT / "bin" / "baton"
HOME_DIR = ROOT / "hooks" / "codex"


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-installer-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.env = dict(os.environ, HOME=str(self.home), BATON_TEST="1")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [str(BATON), *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True,
        )

    def test_install_user_creates_cli_symlink_and_codes_hooks(self):
        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.home / ".local" / "bin" / "baton").is_symlink())
        hooks_dir = self.home / ".agent-baton" / "hooks" / "codex"
        for name in ("pre_tool_use.sh", "post_tool_use.sh", "stop.sh"):
            self.assertTrue((hooks_dir / name).exists(), name)

    def test_install_project_sets_hooks_path_and_gitignore(self):
        r = self.run_cli("install", "--project")
        self.assertEqual(r.returncode, 0, r.stderr)
        hooks_path = subprocess.run(
            ["git", "config", "--local", "--get", "core.hooksPath"],
            cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertTrue(hooks_path)
        ignored = (self.repo / ".gitignore").read_text()
        self.assertIn("PROGRESS.md", ignored)
        self.assertIn(".agent-baton/", ignored)

    def test_install_does_not_overwrite_without_force(self):
        target = self.home / ".local" / "bin" / "baton"
        target.parent.mkdir(parents=True)
        target.write_text("custom\n")
        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(target.read_text(), "custom\n")
        self.assertIn("refusing to overwrite", r.stderr)
        forced = self.run_cli("install", "--user", "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertTrue(target.is_symlink())
        self.assertTrue(any(".bak" in str(p) for p in target.parent.iterdir()))

    def test_doctor_fix_is_idempotent(self):
        broken = subprocess.run(
            ["git", "config", "--local", "core.hooksPath", ".git/hooks"],
            cwd=self.repo, check=True,
        )
        (self.repo / ".gitignore").unlink(missing_ok=True)
        first = self.run_cli("doctor", "--fix", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.run_cli("doctor", "--fix")
        self.assertEqual(second.returncode, 0, second.stderr)
        before = (self.repo / ".gitignore").read_text()
        self.run_cli("doctor", "--fix")
        self.assertEqual((self.repo / ".gitignore").read_text(), before)
        state = json.loads(first.stdout)
        self.assertTrue(state["fixed"])


class AgentsRouterTests(unittest.TestCase):
    def test_agents_template_is_a_compact_router(self):
        content = (ROOT / "template" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLess(len(content), 4000)
        self.assertIn("docs/runbooks/session-start.md", content)
        self.assertIn("docs/runbooks/release.md", content)
        self.assertIn("docs/runbooks/handoff.md", content)
        self.assertNotIn("## 4. 命令参考", content)

    def test_runbooks_exist(self):
        for name in ("session-start.md", "release.md", "handoff.md"):
            path = ROOT / "docs" / "runbooks" / name
            self.assertTrue(path.exists(), f"missing {path}")
            self.assertTrue(len(path.read_text(encoding="utf-8")) > 100)


if __name__ == "__main__":
    unittest.main()

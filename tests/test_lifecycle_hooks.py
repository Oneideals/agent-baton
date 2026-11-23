import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks" / "codex"


class LifecycleHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-hooks-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "init"], cwd=self.repo, check=True,
                       env=dict(os.environ, BATON_TEST="1"))
        self.env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"),
                        BATON_PROJECT=str(self.repo), BATON_TEST="1")
        subprocess.run([str(ROOT / "bin" / "baton"), "init", str(self.repo)], env=self.env,
                       capture_output=True, text=True, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, name, payload, extra_env=None):
        env = dict(self.env)
        env.update(extra_env or {})
        return subprocess.run(["sh", str(HOOKS / name)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, cwd=self.repo)

    def test_pre_tool_use_without_lease_warns_by_default(self):
        r = self.run_hook("pre_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0)
        self.assertIn("no active lease", r.stdout)

    def test_pre_tool_use_strict_blocks_without_lease(self):
        r = self.run_hook("pre_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}},
                          {"BATON_STRICT_LEASE": "1"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("blocked", r.stdout)

    def test_post_tool_use_records_touched_files(self):
        r = self.run_hook("post_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0)
        event_file = self.home / ".agent-baton" / "workbench.jsonl"
        self.assertTrue(event_file.exists())
        self.assertIn("src/a.py", event_file.read_text())

    def test_post_tool_use_detects_lease_drift(self):
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "claude", "--summary", "edit", "--file", "src/a.py",
            "--session", "s1", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        self.run_hook("post_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        r = self.run_hook("post_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("lease drift", r.stdout)
        events = (self.repo / ".agent-baton" / "events.jsonl").read_text()
        self.assertIn('"kind":"lease_drift"', events)

    def test_compact_and_stop_hooks_emit_context(self):
        for name in ("pre_compact.sh", "post_compact.sh", "stop.sh", "session_end.sh"):
            r = self.run_hook(name, {"session_id": "s1"})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(r.stdout.strip())


if __name__ == "__main__":
    unittest.main()

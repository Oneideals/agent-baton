import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BATON = ROOT / "bin" / "baton"


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-observability-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"), BATON_TEST="1")
        self.run_cli("init", str(self.repo))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [str(BATON), *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True,
        )

    def test_events_get_monotonic_seq_and_actor(self):
        self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "edit", "--file", "a.txt", "--session", "s1")
        self.run_cli("finish", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "done", "--session", "s1")
        events = [json.loads(x) for x in (self.repo / ".agent-baton" / "events.jsonl").read_text().splitlines()]
        self.assertEqual([event["seq"] for event in events], [1, 2])
        self.assertTrue(all(event["actor"] for event in events))

    def test_timeline_orders_events_and_includes_key_fields(self):
        self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "first", "--file", "a.txt", "--session", "s1")
        self.run_cli("remember", "--tool", "codex", "--key", "policy",
                     "--category", "decision", "--text", "Keep local", "--project", str(self.repo))
        r = self.run_cli("timeline", "--project", str(self.repo), "--json", "--limit", "10")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = json.loads(r.stdout)
        self.assertEqual([row["summary"] for row in rows], ["Keep local", "first"])
        self.assertTrue(all("seq" in row and "ts" in row for row in rows))

    def test_export_redacts_secrets_and_private_events_by_default(self):
        self.run_cli("workbench", "--tool", "codex", "--summary", "token sk-abcdefghijklmnop", "--private")
        redacted = self.run_cli("export", "--json")
        self.assertEqual(redacted.returncode, 0, redacted.stderr)
        text = redacted.stdout
        self.assertNotIn("sk-abcdefghijklmnop", text)
        self.assertNotIn("token", text)
        full = self.run_cli("export", "--json", "--include-private")
        self.assertIn("token", full.stdout)

    def test_doctor_security_reports_world_readable_events(self):
        events = self.repo / ".agent-baton" / "events.jsonl"
        events.parent.mkdir(parents=True, exist_ok=True)
        events.write_text("")
        events.chmod(0o644)
        r = self.run_cli("doctor", "--security", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertTrue(any("permissions" in issue for issue in report["issues"]))

    def test_timeline_works_when_index_is_corrupt(self):
        self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "survive corruption", "--file", "a.txt", "--session", "s1")
        index = self.repo / ".agent-baton" / "index.sqlite3"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text("not sqlite\n")
        r = self.run_cli("timeline", "--project", str(self.repo), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("survive corruption", r.stdout)

    def test_index_is_rebuilt_from_jsonl_after_deletion_and_invalidates_on_append(self):
        self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "index me", "--file", "a.txt", "--session", "s1")
        self.run_cli("index", "rebuild", "--project", str(self.repo))
        index = self.repo / ".agent-baton" / "index.sqlite3"
        self.assertTrue(index.exists())
        index.unlink()
        r = self.run_cli("timeline", "--project", str(self.repo), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(index.exists())
        self.assertIn("index me", r.stdout)

        # Appending another event invalidates stale index and updates SQLite query result
        self.run_cli("finish", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "second indexed", "--session", "s1")
        r2 = self.run_cli("timeline", "--project", str(self.repo), "--json")
        self.assertEqual(len(json.loads(r2.stdout)), 2)

        # Global timeline stores index directly under $AGENT_BATON_HOME/index.sqlite3
        rg = self.run_cli("timeline", "--json")
        self.assertEqual(rg.returncode, 0, rg.stderr)
        self.assertTrue((self.home / ".agent-baton" / "index.sqlite3").exists())
        self.assertFalse((self.home / ".agent-baton" / ".agent-baton").exists())

        # Corrupt index.sqlite3 triggers automatic rebuild without crashing timeline()
        (self.home / ".agent-baton" / "index.sqlite3").write_bytes(b"not a valid sqlite database")
        rg2 = self.run_cli("timeline", "--json")
        self.assertEqual(rg2.returncode, 0, rg2.stderr)
        self.assertIsInstance(json.loads(rg2.stdout), list)


if __name__ == "__main__":
    unittest.main()

import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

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
        # Business rows carry the local JSONL envelope (seq/ts); service memory
        # rows project Memory API v1 and carry ts plus memory_id/revision/
        # source_id instead of a local seq.
        business = [row for row in rows if row.get("kind") != "memory"]
        memories = [row for row in rows if row.get("kind") == "memory"]
        self.assertTrue(business and memories)
        self.assertTrue(all("seq" in row and "ts" in row for row in business))
        self.assertTrue(all("ts" in row and "memory_id" in row for row in memories))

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
        # M6's timeline reads business JSONL plus the service, so it neither
        # needs nor recreates the disposable index.
        r = self.run_cli("timeline", "--project", str(self.repo), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(index.exists())
        self.assertIn("index me", r.stdout)

        # Appending another event is visible immediately; the stale index is
        # never consulted, so correctness never depends on a rebuild.
        self.run_cli("finish", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "second indexed", "--session", "s1")
        r2 = self.run_cli("timeline", "--project", str(self.repo), "--json")
        self.assertEqual(len(json.loads(r2.stdout)), 2)

        # An explicit rebuild still indexes the current business events.
        self.run_cli("index", "rebuild", "--project", str(self.repo))
        self.assertTrue(index.exists())

        # The global timeline is a list too, and a corrupt index never breaks it.
        rg = self.run_cli("timeline", "--json")
        self.assertEqual(rg.returncode, 0, rg.stderr)
        self.assertIsInstance(json.loads(rg.stdout), list)
        self.assertFalse((self.home / ".agent-baton" / ".agent-baton").exists())

        (self.home / ".agent-baton" / "index.sqlite3").write_bytes(b"not a valid sqlite database")
        rg2 = self.run_cli("timeline", "--json")
        self.assertEqual(rg2.returncode, 0, rg2.stderr)
        self.assertIsInstance(json.loads(rg2.stdout), list)

    def test_doctor_security_checks_hooks_and_project_secret_files(self):
        hook_dir = self.repo / ".agent-baton" / "hooks"
        hook_dir.mkdir(parents=True, exist_ok=True)
        bad_hook = hook_dir / "pre-push"
        bad_hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        bad_hook.chmod(0o666)  # writable + non-executable
        subprocess.run(["git", "-C", str(self.repo), "config", "--local", "core.hooksPath", str(hook_dir)], check=True)
        (self.repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
        (self.repo / ".env.prod.example").write_text("SECRET=example\n", encoding="utf-8")
        docs_dir = self.repo / "docs"
        docs_dir.mkdir(exist_ok=True)
        (docs_dir / "credentials.md").write_text("# Docs\n", encoding="utf-8")

        env = dict(self.env, HOME=str(self.home))
        r = subprocess.run([str(BATON), "doctor", "--security", "--json"], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        issues = json.loads(r.stdout)["issues"]
        self.assertTrue(any("pre-push" in iss for iss in issues), issues)
        self.assertTrue(any(iss.endswith("/.env") for iss in issues), issues)
        self.assertFalse(any(".env.prod.example" in iss for iss in issues), issues)
        self.assertFalse(any("credentials.md" in iss for iss in issues), issues)

    def test_doctor_fix_repairs_cli_symlink_outside_git_repo(self):
        non_git = self.home / "outside_dir"
        non_git.mkdir()
        env = dict(self.env, HOME=str(self.home))
        r = subprocess.run([str(BATON), "doctor", "--fix", "--json"], cwd=non_git, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertIn("cli_symlink", data["fixed"])
        self.assertTrue((self.home / ".local" / "bin" / "baton").is_symlink())

    def test_doctor_warns_when_recent_activity_has_no_recent_remember(self):
        env = dict(
            self.env,
            HOME=str(self.home),
            BATON_CONVO_DB=str(self.home / "convo-index.sqlite3"),
        )
        # 1. Fresh repo with no recent baton activity -> no idle-remember warning.
        r_empty = subprocess.run(
            [str(BATON), "doctor", "--json"], cwd=self.repo, env=env, capture_output=True, text=True,
        )
        self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
        empty_warnings = json.loads(r_empty.stdout)["warnings"]
        self.assertFalse(any("no durable memories recorded" in w for w in empty_warnings), empty_warnings)

        # 2. Recent baton activity without any `remember` -> advisory warning (still exit 0).
        self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "work", "--file", "a.txt", "--session", "s-idle")
        self.run_cli("finish", "--project", str(self.repo), "--tool", "claude",
                     "--summary", "done", "--session", "s-idle")
        r_idle = subprocess.run(
            [str(BATON), "doctor", "--json"], cwd=self.repo, env=env, capture_output=True, text=True,
        )
        self.assertEqual(r_idle.returncode, 0, r_idle.stderr)
        idle_data = json.loads(r_idle.stdout)
        self.assertEqual(idle_data["problems"], [])
        self.assertTrue(any("no durable memories recorded in the last 7 days" in w for w in idle_data["warnings"]), idle_data["warnings"])

        # 3. Opt-out via BATON_DOCTOR_REMEMBER_IDLE_DAYS=0 and unreachable service fail open silently.
        r_off = subprocess.run(
            [str(BATON), "doctor", "--json"], cwd=self.repo,
            env=dict(env, BATON_DOCTOR_REMEMBER_IDLE_DAYS="0"), capture_output=True, text=True,
        )
        self.assertEqual(r_off.returncode, 0, r_off.stderr)
        self.assertFalse(any("no durable memories recorded" in w for w in json.loads(r_off.stdout)["warnings"]))

        r_down = subprocess.run(
            [str(BATON), "doctor", "--json"], cwd=self.repo,
            env=dict(env, BATON_MEMORY_URL="http://127.0.0.1:1"), capture_output=True, text=True,
        )
        self.assertEqual(r_down.returncode, 0, r_down.stderr)
        self.assertFalse(any("no durable memories recorded" in w for w in json.loads(r_down.stdout)["warnings"]))

        # 4. Recording a durable memory clears the idle warning.
        self.run_cli("remember", "--tool", "claude", "--key", "k1", "--category", "decision",
                     "--text", "Keep verified fact", "--project", str(self.repo))
        r_ok = subprocess.run(
            [str(BATON), "doctor", "--json"], cwd=self.repo, env=env, capture_output=True, text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertFalse(any("no durable memories recorded" in w for w in json.loads(r_ok.stdout)["warnings"]))

    def test_has_recent_memory_checks_cutoff_and_empty_scope_grant(self):
        import datetime as dt
        import sys
        sys.path.insert(0, str(ROOT / "lib"))
        from baton_core import Store
        from baton_memory_port import make_port

        self.run_cli("remember", "--tool", "claude", "--key", "aged-key", "--category", "decision",
                     "--text", "Recorded decision", "--project", str(self.repo))
        store = Store(self.home / ".agent-baton")
        with mock.patch.dict(os.environ, {"AGENT_BATON_HOME": str(self.home / ".agent-baton")}):
            port = make_port(store, timeout=2.0, retries=0)
            now = dt.datetime.now(dt.timezone.utc)
            self.assertTrue(port.has_recent_memory(now - dt.timedelta(days=1)))
            self.assertFalse(port.has_recent_memory(now + dt.timedelta(minutes=5)))

        with mock.patch.dict(os.environ, {"AGENT_BATON_HOME": str(self.home / ".agent-baton"), "BATON_MEMORY_SCOPES": ""}):
            denied_port = make_port(store, timeout=2.0, retries=0)
            self.assertIsNone(denied_port.has_recent_memory(now - dt.timedelta(days=1)))


if __name__ == "__main__":
    unittest.main()

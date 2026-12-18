import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-cli-test-")
        self.home = pathlib.Path(self.tmp.name)
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[key] = os.devnull
            self.addCleanup(os.environ.pop, key, None)
        xdg = self.home / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        (self.repo / "a").write_text("x")
        subprocess.run(["git", "add", "a"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.repo, check=True)
        self.env = dict(os.environ, HOME=str(self.home), AGENT_BATON_HOME=str(self.home / ".agent-baton"))

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, cwd=None):
        return subprocess.run([str(CLI), *args], cwd=cwd, env=self.env, capture_output=True, text=True)

    def test_sync_git_help_shows_new_five_section_inputs(self):
        r = self.run_cli("sync-git", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for flag in ("--verification", "--risk", "--rollback"):
            self.assertIn(flag, r.stdout)
        self.assertIn("官网/用户端发布日志", r.stdout)
        self.assertIn("风险、回滚与待办", r.stdout)

    def test_cli_init_and_status(self):
        r = self.run_cli("init", str(self.repo))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.repo / "AGENTS.md").exists())
        r = self.run_cli("status", str(self.repo), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["git"]["state"], "clean")

    def test_cli_start_finish_resolve(self):
        self.run_cli("init", str(self.repo))
        r = self.run_cli("start", "--project", str(self.repo), "--tool", "claude", "--summary", "edit", "--file", "a", "--session", "s1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "s1")
        (self.repo / "a").write_text("y")
        r = self.run_cli("finish", "--project", str(self.repo), "--tool", "claude", "--summary", "partial", "--session", "s1", "--issue", "todo:open:add test")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("resolve", "todo", "--project", str(self.repo), "--tool", "hermes", "--text", "done")
        self.assertEqual(r.returncode, 0, r.stderr)
        status = json.loads(self.run_cli("status", str(self.repo), "--json").stdout)
        self.assertEqual(status["open_issues"], [])

    def test_cli_workbench_private_and_overview(self):
        self.run_cli("workbench", "--tool", "codex", "--summary", "visible", "--file", "/tmp/x")
        self.run_cli("workbench", "--tool", "codex", "--summary", "hidden", "--private")
        r = self.run_cli("overview")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = pathlib.Path(r.stdout.strip()).read_text()
        self.assertIn("visible", text)
        self.assertNotIn("hidden", text)

    def test_cli_workbench_project_scopes_event_and_files(self) -> None:
        self.run_cli("init", str(self.repo))
        r = self.run_cli(
            "workbench", "--project", str(self.repo), "--tool", "codex",
            "--summary", "project visible", "--file", "a",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [
            json.loads(line)
            for line in (self.repo / ".agent-baton" / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        hits = [row for row in rows if row.get("summary") == "project visible"]
        self.assertEqual(len(hits), 1, rows)
        self.assertEqual(hits[0]["kind"], "workbench")
        self.assertEqual(hits[0]["project"], str(self.repo.resolve()))
        self.assertEqual(hits[0]["files"], ["a"])
        global_path = pathlib.Path(self.env["AGENT_BATON_HOME"]) / "workbench.jsonl"
        self.assertNotIn("project visible", global_path.read_text(encoding="utf-8") if global_path.exists() else "")

    def test_doctor_fails_on_malformed_jsonl(self):
        home = pathlib.Path(self.env["AGENT_BATON_HOME"])
        home.mkdir(parents=True)
        (home / "workbench.jsonl").write_text("bad\n")
        r = self.run_cli("doctor")
        self.assertEqual(r.returncode, 1)
        self.assertIn("malformed", r.stdout)

    def test_migrate_is_idempotent_and_skips_current_view(self):
        self.run_cli("init", str(self.repo))
        d = self.repo / ".agent-baton"; d.mkdir()
        (d / "old.md").write_text("tool: claude\ntime: 2026-07-16 12:00\n\n## 改动的文件\n\n| 文件 | 操作 | 状态 |\n|---|---|---|\n| a | edit | done |\n")
        (d / "current.md").write_text("generated")
        self.assertEqual(self.run_cli("migrate", str(self.repo)).stdout.strip(), "1")
        self.assertEqual(self.run_cli("migrate", str(self.repo)).stdout.strip(), "0")
        rows = [json.loads(x) for x in (d / "events.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["ts"].endswith("Z"))

    def test_cli_finish_forwards_commit_body_flags(self):
        remote = self.home / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin", str(remote)], check=True)
        self.run_cli("init", str(self.repo))

        # Tier 1 (--why only): why lands in the compact body as 变更动机
        r_start = self.run_cli(
            "start", "--project", str(self.repo), "--tool", "claude",
            "--summary", "fix a", "--file", "a", "--session", "s-finish-why",
        )
        self.assertEqual(r_start.returncode, 0, r_start.stderr)
        (self.repo / "a").write_text("patched for finish why")
        r_why = self.run_cli(
            "finish", "--project", str(self.repo), "--tool", "claude",
            "--summary", "调整配置", "--session", "s-finish-why", "--push",
            "--why", "WHY-MARKER-123",
        )
        self.assertEqual(r_why.returncode, 0, r_why.stdout + r_why.stderr)
        body_why = subprocess.run(
            ["git", "-C", str(self.repo), "log", "-1", "--format=%B"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("WHY-MARKER-123", body_why)

        # Tier 2 (structured flags): every flag value must reach its section
        r_start2 = self.run_cli(
            "start", "--project", str(self.repo), "--tool", "claude",
            "--summary", "fix a more", "--file", "a", "--session", "s-finish-full",
        )
        self.assertEqual(r_start2.returncode, 0, r_start2.stderr)
        (self.repo / "a").write_text("patched for finish full flags")
        r = self.run_cli(
            "finish", "--project", str(self.repo), "--tool", "claude",
            "--summary", "修复配置加载", "--session", "s-finish-full", "--push",
            "--problem", "PROBLEM-MARKER-123",
            "--cause", "CAUSE-MARKER-123",
            "--solution", "SOLUTION-MARKER-123",
            "--tradeoff", "TRADEOFF-MARKER-123",
            "--compat", "COMPAT-MARKER-123",
            "--release-note", "RELNOTE-MARKER-123",
            "--verification", "VERIFY-MARKER-123",
            "--risk", "RISK-MARKER-123",
            "--rollback", "ROLLBACK-MARKER-123",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        body = subprocess.run(
            ["git", "-C", str(self.repo), "log", "-1", "--format=%B"],
            capture_output=True, text=True, check=True,
        ).stdout
        for marker in (
            "PROBLEM-MARKER-123", "CAUSE-MARKER-123",
            "SOLUTION-MARKER-123", "TRADEOFF-MARKER-123", "COMPAT-MARKER-123",
            "RELNOTE-MARKER-123", "VERIFY-MARKER-123", "RISK-MARKER-123",
            "ROLLBACK-MARKER-123",
        ):
            self.assertIn(marker, body)
        # A single structured root cause must not be emitted twice
        self.assertEqual(body.count("PROBLEM-MARKER-123"), 1)

    def test_cli_amend_from_context_collects_lease_summary_and_why(self):
        self.run_cli("init", str(self.repo))
        r_start = self.run_cli(
            "start", "--project", str(self.repo), "--tool", "codex",
            "--summary", "CTX-AMEND-SUMMARY-MARKER", "--file", "a", "--session", "s-ctx",
        )
        self.assertEqual(r_start.returncode, 0, r_start.stderr)
        (self.repo / "a").write_text("context amend content\n")
        r = self.run_cli(
            "amend", "--project", str(self.repo), "--tool", "codex",
            "--from-context", "--json",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        body = subprocess.run(
            ["git", "-C", str(self.repo), "log", "-1", "--format=%B"],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("CTX-AMEND-SUMMARY-MARKER", body)
        self.assertIn("变更动机：", body)

    def test_cli_remember_recall_and_review(self):
        r = self.run_cli(
            "remember", "--tool", "codex", "--key", "language", "--category", "preference",
            "--text", "Use Chinese",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("recall", "Chinese", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)[0]["memory_key"], "language")

        vault = self.home / "vault"
        r = self.run_cli("review", "--date", "today", "--vault", str(vault), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        result = json.loads(r.stdout)
        self.assertTrue(pathlib.Path(result["index"]).exists())
        pages = "".join(pathlib.Path(p).read_text() for p in result["pages"])
        self.assertIn("language", pages)

    def test_finish_prints_remember_hint_and_accepts_remember_flag(self):
        self.run_cli("init", str(self.repo))
        r = self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                         "--summary", "edit", "--file", "a", "--session", "s-hint")
        self.assertEqual(r.returncode, 0, r.stderr)
        (self.repo / "a").write_text("y")
        r = self.run_cli(
            "finish", "--project", str(self.repo), "--tool", "claude",
            "--summary", "done", "--session", "s-hint",
            "--remember", "decision:finish-remember:finish flag stores the verified fact",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("baton remember", r.stderr)
        self.assertIn("remembered: ", r.stdout)
        rr = self.run_cli("recall", "finish", "--project", str(self.repo), "--json")
        self.assertEqual(rr.returncode, 0, rr.stderr)
        self.assertIn("finish-remember", [m["memory_key"] for m in json.loads(rr.stdout)])

        # a bad spec is reported but does not fail the finish
        r = self.run_cli("start", "--project", str(self.repo), "--tool", "claude",
                         "--summary", "edit2", "--file", "a", "--session", "s-hint2")
        self.assertEqual(r.returncode, 0, r.stderr)
        r2 = self.run_cli("finish", "--project", str(self.repo), "--tool", "claude",
                          "--summary", "done2", "--session", "s-hint2",
                          "--remember", "not-a-valid-spec")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("remember-warning", r2.stderr)

    def test_cli_finish_and_sync_git(self):
        self.run_cli("init", str(self.repo))
        self.run_cli("start", "--project", str(self.repo), "--tool", "trae", "--summary", "add feature", "--file", "a", "--session", "s1")
        (self.repo / "a").write_text("updated content")
        
        # Test sync-git with --no-push
        r = self.run_cli("sync-git", str(self.repo), "--tool", "trae", "--summary", "add feature", "--no-push", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["committed"])
        self.assertIsNotNone(data["commit"])

        # Ensure PROGRESS.md is present and committed
        self.assertTrue((self.repo / "PROGRESS.md").exists())
        progress_text = (self.repo / "PROGRESS.md").read_text(encoding="utf-8")
        self.assertIn("trae", progress_text)

    def test_cli_unregister_and_prune(self):
        self.run_cli("init", str(self.repo))
        r = self.run_cli("status", str(self.repo))
        self.assertEqual(r.returncode, 0)

        # Prune with nothing to prune
        r = self.run_cli("prune", "--json")
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertEqual(data["pruned_dead"], [])

        # Unregister
        r = self.run_cli("unregister", str(self.repo))
        self.assertEqual(r.returncode, 0)
        self.assertIn("unregistered", r.stdout)

        # Unregister again -> fails
        r = self.run_cli("unregister", str(self.repo))
        self.assertNotEqual(r.returncode, 0)

    def test_cli_install_hooks_git(self):
        self.run_cli("init", str(self.repo))
        r = self.run_cli("install-hooks", "--project", str(self.repo), "--git")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push").exists())
        self.assertTrue((self.repo / ".git" / "hooks" / "commit-msg").exists())

    def test_cli_lease_break(self):
        self.run_cli("init", str(self.repo))
        self.run_cli("start", "--project", str(self.repo), "--tool", "cli_tool", "--summary", "work", "--file", "app.py", "--session", "s-break")
        r = self.run_cli("lease-break", "--project", str(self.repo), "--session", "s-break", "--json")
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertTrue(data["broken"])
        self.assertIn("s-break", data["cleared_sessions"])

    def test_cli_handoff_and_pickup(self):
        self.run_cli("init", str(self.repo))
        # Create handoff
        r = self.run_cli("handoff", "--project", str(self.repo), "--tool", "claude", "--summary", "need tests", "--to", "codex", "--context", "run pytest", "--json")
        self.assertEqual(r.returncode, 0)
        envelope = json.loads(r.stdout)
        self.assertEqual(envelope["summary"], "need tests")

        # Pickup
        r2 = self.run_cli("pickup", "--project", str(self.repo), "--tool", "codex", "--accept", "--json")
        self.assertEqual(r2.returncode, 0)
        accepted = json.loads(r2.stdout)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["status"], "accepted")

    def test_cli_rollback_file(self):
        self.run_cli("init", str(self.repo))
        (self.repo / "f1.txt").write_text("orig1")
        (self.repo / "f2.txt").write_text("orig2")
        self.run_cli("checkpoint", "--project", str(self.repo), "--tool", "cli_tool", "--summary", "cp1")

        (self.repo / "f1.txt").write_text("mod1")
        (self.repo / "f2.txt").write_text("mod2")
        self.run_cli("checkpoint", "--project", str(self.repo), "--tool", "cli_tool", "--summary", "cp2")

        # Roll back f1 only
        r = self.run_cli("rollback", "--project", str(self.repo), "--file", "f1.txt", "--json")
        self.assertEqual(r.returncode, 0)
        self.assertEqual((self.repo / "f1.txt").read_text(), "orig1")
        self.assertEqual((self.repo / "f2.txt").read_text(), "mod2")

    def test_cli_recall_top_k(self):
        self.run_cli("remember", "--tool", "cli_tool", "--key", "redis-cache", "--category", "decision", "--text", "use redis for cache")
        self.run_cli("remember", "--tool", "cli_tool", "--key", "memcached-old", "--category", "lesson", "--text", "redis is better than memcached")
        r = self.run_cli("recall", "redis", "--top-k", "1", "--json")
        self.assertEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertEqual(len(data), 1)

    def test_cli_remember_fields_and_why(self):
        first = self.run_cli(
            "remember", "--tool", "codex", "--key", "architecture", "--category", "decision",
            "--text", "Store is source of truth", "--project", str(self.repo),
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        # Memory API v1 has one active revision per key/scope: a revision
        # supersedes the previous one, and the legacy status/field spellings
        # are rejected explicitly instead of being silently dropped.
        second = self.run_cli(
            "remember", "--tool", "codex", "--key", "architecture", "--category", "decision",
            "--text", "SQLite is an adapter", "--project", str(self.repo),
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        for legacy in (["--scope", "project"], ["--source-session", "session-2"],
                       ["--confidence", "high"], ["--verified"]):
            with self.subTest(field=legacy[0]):
                rejected = self.run_cli(
                    "remember", "--tool", "codex", "--key", "architecture", "--category", "decision",
                    "--text", "legacy field", "--project", str(self.repo), *legacy,
                )
                self.assertEqual(rejected.returncode, 2)
                self.assertIn("cannot persist legacy remember field", rejected.stderr)
        # A non-active status is its own explicit refusal.
        rejected = self.run_cli(
            "remember", "--tool", "codex", "--key", "architecture", "--category", "decision",
            "--text", "legacy status", "--project", str(self.repo), "--status", "superseded",
        )
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("non-active memory status", rejected.stderr)

        r = self.run_cli("why", "architecture", "--project", str(self.repo), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual([entry["summary"] for entry in data["chain"]], [
            "Store is source of truth", "SQLite is an adapter",
        ])
        self.assertEqual(data["chain"][0]["project"], str(self.repo.resolve()))
        self.assertEqual([entry["memory_status"] for entry in data["chain"]], ["superseded", "active"])

    def test_cli_project_defaults_work_without_dot_and_remain_dot_compatible(self):
        self.run_cli("init", str(self.repo))
        sub = self.repo / "sub"
        sub.mkdir()

        # status and sessions omit `.` cleanly from a subdirectory and match explicit `.`
        st_no_dot = json.loads(self.run_cli("status", "--json", cwd=sub).stdout)
        st_dot = json.loads(self.run_cli("status", ".", "--json", cwd=sub).stdout)
        self.assertEqual(st_no_dot["project"], st_dot["project"])

        r_sess_no_dot = self.run_cli("sessions", "--json", cwd=sub)
        r_sess_dot = self.run_cli("sessions", ".", "--json", cwd=sub)
        self.assertEqual(r_sess_no_dot.returncode, 0, r_sess_no_dot.stderr)
        self.assertEqual(r_sess_dot.returncode, 0, r_sess_dot.stderr)
        self.assertEqual(json.loads(r_sess_no_dot.stdout), json.loads(r_sess_dot.stdout))

        # checkpoints hint omits bare `.`
        remote_dir = self.home / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=self.repo, check=True, capture_output=True)
        branch = subprocess.run(["git", "branch", "--show-current"], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip() or "master"
        subprocess.run(["git", "push", "-u", "origin", branch], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "a").write_text("changed\n")
        r_cp_mk = self.run_cli("checkpoint", "--tool", "claude", "--summary", "cp1", cwd=self.repo)
        self.assertEqual(r_cp_mk.returncode, 0, r_cp_mk.stderr)
        r_cp = self.run_cli("checkpoints", cwd=sub)
        self.assertEqual(r_cp.returncode, 0, r_cp.stderr)
        self.assertIn("cp1", r_cp.stdout)
        self.assertIn("baton sync-git", r_cp.stdout)
        self.assertIn("--summary", r_cp.stdout)
        self.assertNotIn("baton sync-git .", r_cp.stdout)

        # pickup hint omits bare `.`
        r_ho = self.run_cli("handoff", "--tool", "claude", "--to", "codex", "--summary", "next work", cwd=self.repo)
        self.assertEqual(r_ho.returncode, 0, r_ho.stderr)
        r_pu = self.run_cli("pickup", "--tool", "codex", cwd=sub)
        self.assertEqual(r_pu.returncode, 0, r_pu.stderr)
        self.assertIn("next work", r_pu.stdout)
        self.assertIn("baton resume --tool", r_pu.stdout)
        self.assertNotIn("baton resume .", r_pu.stdout)

    def test_cli_help_documents_current_directory_default_only_where_applicable(self):
        cwd_default_cmds = (
            "init", "unregister", "install-hooks", "status", "start", "finish",
            "heartbeat", "abort", "resolve", "sync-git", "commit", "amend", "trace",
            "checkpoint", "rollback",
            "lease-break", "sessions", "handoff", "handoff-dismiss", "pickup", "resume", "transcript",
            "checkpoints", "lease-drift", "index", "migrate",
        )
        for cmd in cwd_default_cmds:
            with self.subTest(cmd=cmd):
                r = self.run_cli(cmd, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("default: current directory", r.stdout)

        non_cwd_cmds = ("log", "remember", "recall", "why", "timeline")
        for cmd in non_cwd_cmds:
            with self.subTest(cmd=cmd):
                r = self.run_cli(cmd, "--help")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("default: current directory", r.stdout)

    def test_cli_sessions_exclude_resume_auto_and_handoff_dismiss(self):
        iso_env = dict(
            self.env,
            BATON_TEST="1",
            CLAUDE_CONFIG_DIR=str(self.home / "iso_cc"),
            CODEX_HOME=str(self.home / "iso_cx"),
            ANTIGRAVITY_HOME=str(self.home / "iso_agy"),
            OPENCODE_DATA_HOME=str(self.home / "iso_oc"),
            ALMA_DATA_DIR=str(self.home / "iso_alma"),
            OPENBOT_DATA_DIR=str(self.home / "iso_ob"),
            GROK_HOME=str(self.home / "iso_grok"),
            PI_HOME=str(self.home / "iso_pi"),
            OMP_HOME=str(self.home / "iso_omp"),
        )
        cc_proj = self.home / "iso_cc" / "projects" / "-repo"
        cc_proj.mkdir(parents=True)
        (cc_proj / "cc-cli-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-cli-1", "cwd": str(self.repo.resolve()),
                "timestamp": "2026-11-30T10:00:00Z",
                "message": {"role": "user", "content": "修复 CLI 会话过滤与自动救援"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        subprocess.run([str(CLI), "init", str(self.repo)], env=iso_env, capture_output=True, text=True, check=True)
        r_ex = subprocess.run(
            [str(CLI), "sessions", str(self.repo), "--exclude-session", "cc-cli-1", "--json"],
            env=iso_env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r_ex.stdout), [])

        r_auto = subprocess.run(
            [str(CLI), "resume", str(self.repo), "--tool", "codex", "--session", "cx-cli-1", "--auto", "--json"],
            env=iso_env, capture_output=True, text=True, check=True,
        )
        res_auto = json.loads(r_auto.stdout)
        self.assertEqual(res_auto["status"], "rescued")
        self.assertEqual(res_auto["handoff"]["session_id"], "cc-cli-1")

        # handoff-dismiss clears pending handoff by id
        r_ho = subprocess.run(
            [str(CLI), "handoff", "--project", str(self.repo), "--tool", "claude", "--session", "cc-cli-2",
             "--summary", "dismiss me", "--no-transcript", "--json"],
            env=iso_env, capture_output=True, text=True, check=True,
        )
        hid = json.loads(r_ho.stdout)["handoff_id"]
        r_dis = subprocess.run(
            [str(CLI), "handoff-dismiss", hid, "--project", str(self.repo), "--json"],
            env=iso_env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r_dis.stdout)["dismissed"], [hid])
        r_pu = subprocess.run(
            [str(CLI), "pickup", "--project", str(self.repo), "--tool", "codex", "--json"],
            env=iso_env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r_pu.stdout), [])

    def test_stream2_cli_commit_args_json_exit_codes_install_and_sync_script(self):
        # 1. --verification / --risk / --rollback MUST allow tests/, hooks/, pytest
        self.run_cli("init", str(self.repo))
        (self.repo / "work.py").write_text("x = 1\n", encoding="utf-8")
        r_sync = self.run_cli(
            "sync-git", str(self.repo), "--tool", "codex", "--summary", "feat(core): fix lint [DONE]",
            "--root-cause", json.dumps({"title": "bad validator", "fixes": ["split validators"]}),
            "--release-note", "修复发布说明校验误杀验证命令的问题",
            "--file-note", "work.py=新增功能模块",
            "--verification", "pytest tests/test_cli.py -q 通过",
            "--risk", "hooks/ 兼容旧调用",
            "--rollback", "git checkout HEAD~1 -- hooks/pre-push",
            "--no-push", "--json",
        )
        self.assertEqual(r_sync.returncode, 0, r_sync.stderr)
        self.assertTrue(json.loads(r_sync.stdout)["committed"])

        # 2. sync-git --json when push fails (no remote) MUST return exit code 3
        (self.repo / "work.py").write_text("x = 2\n", encoding="utf-8")
        r_push_fail = self.run_cli(
            "sync-git", str(self.repo), "--tool", "codex", "--summary", "feat(core): push fail [DONE]",
            "--root-cause", json.dumps({"title": "push test", "fixes": ["exit code"]}),
            "--release-note", "测试推送失败返回码",
            "--file-note", "work.py=更新字段",
            "--verification", "单测通过",
            "--json",
        )
        self.assertEqual(r_push_fail.returncode, 3, r_push_fail.stdout + r_push_fail.stderr)
        self.assertTrue(json.loads(r_push_fail.stdout).get("push_error"))

        # 3. install-hooks failing on non-git dir returns non-zero instead of 0
        non_git = self.home / "non_git_dir"
        non_git.mkdir()
        r_ih_fail = self.run_cli("install-hooks", "--project", str(non_git), "--git")
        self.assertNotEqual(r_ih_fail.returncode, 0)

        # 4. install-hooks --antigravity backs up corrupted hooks.json instead of wiping silently
        cfg_dir = self.home / ".gemini" / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "hooks.json").write_text("{corrupt json", encoding="utf-8")
        r_agy = self.run_cli("install-hooks", "--antigravity")
        self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
        self.assertTrue(any(".bak" in p.name for p in cfg_dir.iterdir()))


if __name__ == "__main__":
    unittest.main()



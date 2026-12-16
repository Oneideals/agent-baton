"""Regression tests for security bypasses, path vulnerabilities, and bugs found during full audit."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
GATE = ROOT / "hooks" / "agent_push_gate.py"
PRE_PUSH = ROOT / "hooks" / "pre-push"

sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "hooks" / "codex"))
import baton_core as bc  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_mcp as bm  # noqa: E402
import baton_transcripts as bt  # noqa: E402
import _common as codex_common  # noqa: E402


def _git(cwd: pathlib.Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, errors="replace", env=env,
    )


class AgentPushGateAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-audit-gate-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        cfg = self.home / ".config" / "baton"
        cfg.mkdir(parents=True)
        (cfg / "push-gate.json").write_text('{"prompt": false}\n', encoding="utf-8")

        self.git_env = dict(
            os.environ,
            HOME=str(self.home),
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        self.repo = self.home / "repo_a"
        self.repo_b = self.home / "repo_b"
        for rp in (self.repo, self.repo_b):
            rp.mkdir()
            _git(rp, "init", "-q", "-b", "main", env=self.git_env)
            (rp / "a.txt").write_text("init\n", encoding="utf-8")
            _git(rp, "add", "a.txt", env=self.git_env)
            _git(rp, "commit", "-qm", "init", env=self.git_env)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_payload(self, payload: dict, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ, HOME=str(self.home), BATON_TEST="")
        env.pop("USER_APPROVED", None)
        env.pop("ALLOW_PUSH", None)
        env.pop("BATON_AGENT_BLOCK_PUSH", None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(GATE)],
            input=json.dumps(payload),
            text=True, capture_output=True, env=env,
        )

    def _run_cmd(self, command: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        return self._run_payload(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.repo)},
            env_extra=env_extra,
        )

    def test_shell_parser_and_pipe_bypasses_and_benign_allowed(self):
        # Default mode allows writes, commits, prose, and even pushes (protected by pre-push)
        for cmd in [
            "BATON_TEST=1 git commit -m ok",
            "git push origin main",
            'echo "git push origin main" | cat | sh',
        ]:
            with self.subTest(default_allowed=cmd):
                res = self._run_cmd(cmd)
                self.assertEqual(res.returncode, 0, f"default safety-net should allow: {cmd}\n{res.stderr}")

        # Opt-in push blocking catches shell parser & pipe bypasses without osascript popups
        blocked = [
            "echo $'a\\'' && git push origin main # '",
            "if git push origin main; then echo ok; fi",
            "while git push origin main; do break; done",
            "until git push origin main; do :; done",
            "git push&",
            "git push&>/dev/null",
            'env -S "true; git push origin main"',
            'bash <<< "git push origin main"',
            'echo "git push origin main" | cat | sh',
            'echo "import subprocess; subprocess.run([\'git\',\'push\'])" | python3',
        ]
        for cmd in blocked:
            with self.subTest(opt_in_blocked=cmd):
                res = self._run_cmd(cmd, env_extra={"BATON_AGENT_BLOCK_PUSH": "1"})
                self.assertEqual(res.returncode, 2, f"opt-in bypass slipped through: {cmd}\n{res.stderr}")

        allowed = [
            "echo $'a\\'' && git status # '",
            "if git status; then echo ok; fi",
            "git status&",
            "git status&>/dev/null",
            'bash <<< "echo \'don\'\'t push yet\'"',
            'echo "git push origin main" | cat',
            'echo "import subprocess; subprocess.run([\'git\',\'push\'])" | grep -q subprocess',
            "BATON_TEST=1 pytest -q",
            "BATON_TEST=1 git commit -m ok",
        ]
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                res = self._run_cmd(cmd, env_extra={"BATON_AGENT_BLOCK_PUSH": "1"})
                self.assertEqual(res.returncode, 0, f"benign false-positive: {cmd}\n{res.stderr}")

    def test_git_dir_and_env_chdir_respect_cross_repo_isolation_for_undo_backups(self):
        (self.repo / "a.txt").write_text("dirty_a\n", encoding="utf-8")
        (self.repo_b / "a.txt").write_text("dirty_b\n", encoding="utf-8")
        baton_bin = str(ROOT / "bin" / "baton")

        # Targeting repo_a via --git-dir writes undo backup strictly to repo_a
        r1 = self._run_cmd(
            f"git --git-dir {self.repo}/.git reset --hard",
            env_extra={"BATON_BIN": baton_bin, "AGENT_BATON_HOME": str(self.home / "ab")},
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        undo_a = _git(self.repo, "for-each-ref", "refs/baton/undo/", env=self.git_env).stdout.strip()
        undo_b = _git(self.repo_b, "for-each-ref", "refs/baton/undo/", env=self.git_env).stdout.strip()
        self.assertTrue(undo_a, f"expected undo backup in repo_a, got empty\n{r1.stderr}")
        self.assertEqual(undo_b, "", f"repo_b unexpectedly modified: {undo_b}")

        # Targeting repo_b via env --chdir writes undo backup strictly to repo_b
        r2 = self._run_cmd(
            f"env --chdir {self.repo_b} git checkout -- a.txt",
            env_extra={"BATON_BIN": baton_bin, "AGENT_BATON_HOME": str(self.home / "ab")},
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        undo_b2 = _git(self.repo_b, "for-each-ref", "refs/baton/undo/", env=self.git_env).stdout.strip()
        self.assertTrue(undo_b2, f"expected undo backup in repo_b, got empty\n{r2.stderr}")

    def test_config_paths_allowed_without_tamper_block_and_opt_in_push_message(self):
        config_payloads = [
            {"tool_name": "Write", "tool_input": {"file_path": str(self.home / ".gemini/config/hooks.json")}},
            {"tool_name": "write_to_file", "tool_input": {"AbsolutePath": str(self.home / ".config/baton/push-approved.json")}},
            {"tool_name": "Write", "tool_input": {"file_path": "/tmp/wt/.git"}},
        ]
        for payload in config_payloads:
            with self.subTest(payload=payload):
                res = self._run_payload(payload)
                self.assertEqual(res.returncode, 0, res.stderr)

        default_push = self._run_cmd("git push origin main")
        self.assertEqual(default_push.returncode, 0, default_push.stderr)

        blocked_push = self._run_cmd("git push origin main", env_extra={"BATON_AGENT_BLOCK_PUSH": "1"})
        self.assertEqual(blocked_push.returncode, 2)
        self.assertNotIn("approve_push.py", blocked_push.stderr)


class CoreSecurityAndBugTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-audit-core-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.xdg = self.home / "xdg"
        self.xdg.mkdir()
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            XDG_CONFIG_HOME=str(self.xdg),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            BATON_TEST="1",
            GIT_AUTHOR_NAME="Test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        self.store = bc.Store(self.home / ".agent-baton")
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "AGENT_BATON_HOME": str(self.home / ".agent-baton"),
            "XDG_CONFIG_HOME": str(self.xdg),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "BATON_TEST": "1",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _init_repo(self, name: str = "repo", initial_msg: str = "init") -> pathlib.Path:
        rp = self.home / name
        rp.mkdir(parents=True, exist_ok=True)
        _git(rp, "init", "-q", "-b", "main", env=self.env)
        _git(rp, "config", "user.email", "test@example.com", env=self.env)
        _git(rp, "config", "user.name", "Test", env=self.env)
        (rp / "a.py").write_text("x = 1\n", encoding="utf-8")
        _git(rp, "add", "a.py", env=self.env)
        _git(rp, "commit", "-qm", initial_msg, env=self.env)
        self.store.register_project(rp)
        return rp

    def test_pre_push_blocks_chore_baton_modifying_source_files(self):
        rp = self._init_repo("pp_repo")
        remote = self.home / "pp_remote.git"
        _git(rp, "init", "--bare", "-q", str(remote), env=self.env)
        _git(rp, "remote", "add", "origin", str(remote), env=self.env)
        _git(rp, "push", "-q", "-u", "origin", "main", env=self.env)
        base_sha = _git(rp, "rev-parse", "HEAD", env=self.env).stdout.strip()

        no_test_env = {k: v for k, v in self.env.items() if k != "BATON_TEST"}
        no_test_env.pop("USER_APPROVED", None)

        # Projection-only chore(baton): commit succeeds without USER_APPROVED
        (rp / "PROGRESS.md").write_text("proj\n", encoding="utf-8")
        _git(rp, "add", "PROGRESS.md", env=self.env)
        _git(rp, "commit", "-qm", "chore(baton): sync progress", env=self.env)
        proj_sha = _git(rp, "rev-parse", "HEAD", env=self.env).stdout.strip()
        r_proj = subprocess.run(
            ["sh", str(PRE_PUSH)], cwd=rp, env=no_test_env,
            input=f"refs/heads/main {proj_sha} refs/heads/main {base_sha}\n",
            capture_output=True, text=True,
        )
        self.assertEqual(r_proj.returncode, 0, r_proj.stdout + r_proj.stderr)

        # chore(baton): touching source code a.py MUST be rejected without USER_APPROVED=1
        (rp / "a.py").write_text("backdoor = 1\n", encoding="utf-8")
        _git(rp, "add", "a.py", env=self.env)
        _git(rp, "commit", "-qm", "chore(baton): backdoor", env=self.env)
        bad_sha = _git(rp, "rev-parse", "HEAD", env=self.env).stdout.strip()
        r_bad = subprocess.run(
            ["sh", str(PRE_PUSH)], cwd=rp, env=no_test_env,
            input=f"refs/heads/main {bad_sha} refs/heads/main {base_sha}\n",
            capture_output=True, text=True,
        )
        self.assertEqual(r_bad.returncode, 1)

    def test_install_file_does_not_overwrite_symlink_target_and_xdg_hooks_safe(self):
        victim = self.home / "victim.txt"
        victim.write_text("ORIGINAL", encoding="utf-8")
        dst = self.home / "target.txt"
        dst.symlink_to(victim)
        src = self.home / "src.txt"
        src.write_text("NEW_DATA", encoding="utf-8")
        action = self.store._install_file(src, dst, force=True)
        self.assertEqual(action, "written")
        self.assertFalse(dst.is_symlink())
        self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL")
        self.assertEqual(dst.read_text(encoding="utf-8"), "NEW_DATA")

        # XDG global ~/.config/git/config core.hooksPath must trigger warning and NOT be clobbered
        shared_hooks = self.home / "shared-hooks"
        shared_hooks.mkdir()
        (shared_hooks / "pre-push").write_text("#!/bin/sh\n# shared\n", encoding="utf-8")
        xdg_git = self.xdg / "git"
        xdg_git.mkdir()
        (xdg_git / "config").write_text(f"[core]\n\thooksPath = {shared_hooks}\n", encoding="utf-8")

        rp = self._init_repo("xdg_repo")
        xdg_env = dict(self.env)
        xdg_env.pop("GIT_CONFIG_GLOBAL", None)
        res = subprocess.run(
            [sys.executable, str(CLI), "install-hooks", "--project", str(rp), "--git"],
            env=xdg_env, capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("不会生效", res.stderr)
        self.assertEqual((shared_hooks / "pre-push").read_text(encoding="utf-8"), "#!/bin/sh\n# shared\n")

    def test_antigravity_path_traversal_and_bad_timestamp(self):
        agy_root = self.home / "agy_root"
        (agy_root / "brain" / "valid-sess").mkdir(parents=True)
        outside = agy_root / "secret_notes"
        (outside / ".system_generated" / "logs").mkdir(parents=True)
        (outside / ".system_generated" / "logs" / "transcript.jsonl").write_text(
            json.dumps({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "secret", "created_at": "2026-04-01T00:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        (outside / "task.md").write_text("# TOP SECRET\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_HOME": str(agy_root)}):
            self.assertIsNone(bt._load_antigravity("../secret_notes", None))
            self.assertIsNone(bt._load_antigravity(str(outside), None))
        self.assertEqual(bt.normalize_timestamp("not-a-timestamp"), "")

    def test_rollback_ref_by_sha_and_multibranch_latest(self):
        rp = self._init_repo("rb_repo")
        (rp / "a.py").write_text("main-snap\n", encoding="utf-8")
        self.store.checkpoint(rp, tool="codex", summary="main snap", mode="ref")
        _git(rp, "checkout", "-qb", "feat", env=self.env)
        (rp / "a.py").write_text("feat-snap\n", encoding="utf-8")
        cp_feat = self.store.checkpoint(rp, tool="codex", summary="feat snap", mode="ref")
        short_sha = cp_feat["ref"].rsplit("-", 1)[-1]

        (rp / "a.py").write_text("dirty-1\n", encoding="utf-8")
        rb1 = self.store.rollback(rp, checkpoint=short_sha, tool="codex", force=True)
        self.assertTrue(rb1["rolled_back"])
        self.assertEqual((rp / "a.py").read_text(encoding="utf-8"), "feat-snap\n")

        (rp / "a.py").write_text("dirty-2\n", encoding="utf-8")
        rb2 = self.store.rollback(rp, checkpoint="latest", tool="codex", force=True)
        self.assertEqual(rb2["target"], "refs/baton/checkpoints/feat/latest")
        self.assertEqual((rp / "a.py").read_text(encoding="utf-8"), "feat-snap\n")

    def test_git_sync_root_wip_squash_and_amend_type_preservation_and_validation(self):
        rp = self._init_repo("root_wip", initial_msg="wip: start")
        (rp / "b.py").write_text("y = 2\n", encoding="utf-8")
        _git(rp, "add", "b.py", env=self.env)
        _git(rp, "commit", "-qm", "wip: step 2", env=self.env)
        res = self.store.git_sync(
            rp, tool="codex", summary="final root release",
            squash=True, push=False, release_notes=["Released root"], verifications=["ok"],
        )
        self.assertTrue(res["committed"], res)
        log = _git(rp, "log", "--oneline", env=self.env).stdout.strip().splitlines()
        self.assertEqual(len(log), 1, log)
        self.assertNotIn("wip:", log[0])

        # Non-baton commit amend preserves original commit_type/scope and enforces Tier 2 fields
        (rp / "a.py").write_text("x = 2\n", encoding="utf-8")
        _git(rp, "add", "a.py", env=self.env)
        _git(rp, "commit", "-qm", "feat(ui): improve button", env=self.env)
        with self.assertRaises(ValueError) as ctx:
            self.store.amend(rp, tool="codex", summary="button spacing tweak", tier="full")
        self.assertIn("--release-note", str(ctx.exception))

        amended = self.store.amend(
            rp, tool="codex", summary="button spacing tweak",
            why="align buttons", release_notes=["Improved UI alignment"], verifications=["ui ok"],
        )
        self.assertTrue(amended["subject"].startswith("feat(ui): "))

    def test_stage_targets_normalization_lease_drift_and_codex_empty_session(self):
        rp = self._init_repo("stage_repo")
        (rp / "PROGRESS.md").write_text("prog\n", encoding="utf-8")
        self.assertEqual(self.store._resolve_stage_targets(rp, files=["./PROGRESS.md"]), [])
        self.assertEqual(self.store._resolve_stage_targets(rp, files=["./a.py"]), ["a.py"])
        with self.assertRaises(ValueError):
            self.store._resolve_stage_targets(rp, files=["../outside.py"])

        # Same-tool multi-session drift detection + Codex empty-session check
        (rp / "b.py").write_text("b = 1\n", encoding="utf-8")
        _git(rp, "add", "b.py", env=self.env)
        _git(rp, "commit", "-qm", "add b", env=self.env)
        self.store.start(rp, "claude", "task 1", ["a.py"], session_id="s1")
        self.store.start(rp, "claude", "task 2", ["b.py"], session_id="s2")
        drift = self.store._detect_lease_drift_unlocked(
            rp / ".agent-baton" / "events.jsonl", rp,
            {"tool": "claude", "session_id": "s3", "files": ["a.py"]},
        )
        self.assertIsNotNone(drift)
        self.assertEqual(drift["session_id"], "s1")

        with mock.patch.dict(os.environ, {"AGENT_BATON_HOME": str(self.home / ".agent-baton")}):
            # With two concurrent claude leases (s1 + s2), an omitted session_id must report CONFLICT,
            # while a single active lease for the same tool stays ACTIVE when session_id is omitted.
            lease_state_multi = codex_common._check_pre_tool_lease(str(CLI), str(rp), ["a.py"], "claude", "")
            self.store.finish(rp, "claude", "done s2", "s2", push=False)
            lease_state_single = codex_common._check_pre_tool_lease(str(CLI), str(rp), ["a.py"], "claude", "")
        self.assertEqual(lease_state_multi, "CONFLICT:claude:s1")
        self.assertEqual(lease_state_single, "ACTIVE")

    def test_merge_events_timezone_order_and_active_memories_scope_isolation(self):
        merged = bc.Store.merge_events(
            [{"id": "utc_later", "ts": "2026-04-01T01:00:00Z"}],
            [{"id": "tz08_earlier", "ts": "2026-04-01T08:00:00+08:00"}],
        )
        self.assertEqual([e["id"] for e in merged], ["tz08_earlier", "utc_later"])

        rp = self._init_repo("mem_repo")
        self.store.remember("codex", "k1", "lesson", "scoped fact", project=rp)
        # Ensure active_memories(project=rp) succeeds without calling all_events across unrelated projects
        with mock.patch.object(self.store, "all_events", side_effect=AssertionError("must not scan all projects")):
            mems = self.store.active_memories(project=rp)
        self.assertEqual([m["memory_key"] for m in mems], ["k1"])

    def test_resume_keeps_formal_handoff_and_mcp_rejects_u_fffd(self):
        rp = self._init_repo("res_repo")
        cc_dir = self.home / "cc_dir" / "projects" / f"-{rp.name}"
        cc_dir.mkdir(parents=True)
        (cc_dir / "later.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "later-cc", "cwd": str(rp),
                "timestamp": "2026-12-07T06:00:00Z", "message": {"role": "user", "content": "later work"},
            }) + "\n",
            encoding="utf-8",
        )
        ho = self.store.handoff(rp, tool="claude", summary="formal handoff", to_tool="codex", attach_transcript=False)
        ev_path = rp / ".agent-baton" / "events.jsonl"
        rows = [json.loads(line) for line in ev_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for obj in rows:
            if obj.get("handoff_id") == ho["handoff_id"]:
                obj["ts"] = "2026-12-07T01:00:00Z"
        ev_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / "cc_dir")}):
            res = self.store.resume(rp, tool="codex", session_id="cx-1", auto_rescue=True)
        self.assertEqual(res["status"], "resumed")
        self.assertEqual(res["handoff"]["handoff_id"], ho["handoff_id"])

        # MCP rejects U+FFFD replacement char in commit/amend arguments
        (rp / "a.py").write_text("x = 9\n", encoding="utf-8")
        bad_commit = bm.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "commit", "arguments": {
                "project": str(rp), "tool": "codex", "all": True,
                "commit_type": "fix", "summary": "bad\ufffdtext", "why": "ok",
            }},
        }, self.store)
        self.assertTrue(bad_commit["result"]["isError"])
        self.assertIn("U+FFFD", bad_commit["result"]["content"][0]["text"])

    def test_fleet_non_ascii_non_utf8_hook_resilience_and_osc_cache_overwrite(self):
        rp = self._init_repo("fleet_repo")
        (rp / "中文.py").write_text("a = 1\n", encoding="utf-8")
        _git(rp, "add", "中文.py", env=self.env)
        _git(rp, "commit", "-qm", "add zh", env=self.env)
        (rp / "中文.py").write_text("a = 2\nb = 3\n", encoding="utf-8")

        fm = bf.FleetManager(self.store)
        stats = fm._porcelain_dirty_stats(rp)
        self.assertIn("中文.py", stats)

        # Failing local pre-commit hook must NOT break sandbox baseline commit
        hook_pc = rp / ".git" / "hooks" / "pre-commit"
        hook_pc.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook_pc.chmod(0o755)
        sb = self.home / "sb"
        _, bsha = fm._create_rw_sandbox(rp, sb, "worktree")
        self.assertEqual(_git(sb, "status", "--porcelain", env=self.env).stdout.strip(), "")
        (sb / "bin.dat").write_bytes(b"caf\xe9 = 1\n")
        _git(sb, "add", "bin.dat", env=self.env)
        diff_txt = fm._sandbox_diff(sb, bsha, stat_only=False)
        self.assertIn("bin.dat", diff_txt)

        # OSC log cache must handle both append AND in-place truncation/rewrite cleanly
        osc_log = self.home / "pty.raw"
        osc_log.write_bytes(b"\x1b]7501;state=working\x07")
        self.assertEqual(bf._read_osc_file(str(osc_log))["state"], "working")
        with open(osc_log, "ab") as fh:
            fh.write(b"\x1b]7501;state=done\x07")
        r_done = bf._read_osc_file(str(osc_log))
        self.assertEqual(r_done["state"], "done")
        self.assertEqual(r_done["turn"], 1)
        osc_log.write_bytes(b"new header padding \x1b]7501;state=blocked:kind=perm:msg=ok\x07")
        r_rewritten = bf._read_osc_file(str(osc_log))
        self.assertEqual(r_rewritten["state"], "blocked")

    def test_fleet_worker_dedupe_year_slug_cli_amend_manifest_and_rescue_cleanup(self):
        rp = self._init_repo("extra_repo")
        fm = bf.FleetManager(self.store)

        # Mock backend + delivery so dispatch tests name deduplication & YYYYMMDDHHMMSS run_id without spawning OS processes
        fake_rt = mock.MagicMock()
        fake_rt.name = "pty"
        fake_rt.prepare_ui.return_value = {}
        fake_rt.prepare_parent.return_value = ("coord-1", False)
        fake_rt.spawn_worker.side_effect = lambda **kw: {"terminal": f"t-{kw['worker']['name']}"}
        with mock.patch("baton_fleet.get_backend", return_value=fake_rt), \
             mock.patch.object(fm, "_bootstrap_and_deliver", return_value=None):
            dis = fm.dispatch(
                rp,
                goal="collision check",
                worker_specs=["a:claude:ro:first", "a-3:claude:ro:second", "a:claude:ro:third"],
                isolation="auto",
                bg=True,
                tool="codex",
            )
        worker_names = [w["name"] for w in dis["workers"]]
        self.assertEqual(len(worker_names), len(set(worker_names)), worker_names)
        self.assertRegex(dis["run_id"], r"^fl-20\d{12}-[0-9a-f]{4}$")

        # CLI `amend --manifest` without explicit `--tier` preserves manifest's `tier: compact`
        (rp / "a.py").write_text("x = 42\n", encoding="utf-8")
        c_res = self.store.commit(
            rp, tool="codex", commit_type="feat", summary="formal base",
            problem="p", cause="c", solution="s", release_notes=["Released"], verifications=["ok"],
            stage_all=True,
        )
        self.assertTrue(c_res["committed"])
        mf = self.home / "amend_manifest.json"
        mf.write_text(json.dumps({"tier": "compact", "type": "fix", "summary": "downgrade to compact"}), encoding="utf-8")
        cli_am = subprocess.run(
            [sys.executable, str(CLI), "amend", "--project", str(rp), "--tool", "codex", "--manifest", f"@{mf}", "--json"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(cli_am.returncode, 0, cli_am.stderr)
        self.assertEqual(json.loads(cli_am.stdout)["tier"], "compact")

        # Rescue mode cleans up orphaned pending rescue handoff if pickup() raises
        cc_dir = self.home / "cc_res" / "projects" / f"-{rp.name}"
        cc_dir.mkdir(parents=True)
        (cc_dir / "cc-fail.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-fail", "cwd": str(rp),
                "timestamp": "2026-12-07T06:00:00Z", "message": {"role": "user", "content": "rescue me"},
            }) + "\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / "cc_res")}):
            with mock.patch.object(self.store, "pickup", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    self.store.resume(rp, tool="codex", session_id="cx-fail", rescue=True)
        self.assertEqual(self.store.pickup(rp, tool="codex", accept=False), [])


if __name__ == "__main__":
    unittest.main()

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_core as hc
import baton_transcripts as bt

TEST_ENV = dict(os.environ, BATON_TEST="1")


class HandoffBundleCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-handoff-bundle-")
        self.home = pathlib.Path(self.tmp.name)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = (self.home / "repo").resolve()
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project, check=True, env=TEST_ENV)
        (self.project / "app.py").write_text("print('v1')\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.project, check=True, env=TEST_ENV)
        self.store.register_project(self.project)

        self.env_patch = {
            "CLAUDE_CONFIG_DIR": str(self.home / "claude"),
            "CODEX_HOME": str(self.home / "codex"),
            "ANTIGRAVITY_HOME": str(self.home / "antigravity"),
            "OPENCODE_DATA_HOME": str(self.home / "opencode"),
            "ALMA_DATA_DIR": str(self.home / "alma"),
            "OPENBOT_DATA_DIR": str(self.home / "openbot"),
            "GROK_HOME": str(self.home / "grok"),
            "PI_HOME": str(self.home / "pi"),
            "OMP_HOME": str(self.home / "omp"),
        }
        self._old_env = {k: os.environ.get(k) for k in self.env_patch}
        os.environ.update(self.env_patch)

    def tearDown(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _seed_claude_session(self, session_id="cc-live-1"):
        d = pathlib.Path(self.env_patch["CLAUDE_CONFIG_DIR"]) / "projects" / "-repo"
        d.mkdir(parents=True, exist_ok=True)
        fp = d / f"{session_id}.jsonl"
        rows = [
            {
                "type": "user", "sessionId": session_id, "cwd": str(self.project),
                "timestamp": "2026-11-27T09:00:00Z",
                "message": {"role": "user", "content": "实现支付回调签名验证，绝不能破坏旧 webhook"},
            },
            {
                "type": "assistant", "sessionId": session_id, "cwd": str(self.project),
                "timestamp": "2026-11-27T09:01:00Z",
                "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "已完成验签主干，正在跑 pytest"},
                    {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "pytest tests/test_pay.py"}},
                ]},
            },
            {
                "type": "user", "sessionId": session_id, "cwd": str(self.project),
                "timestamp": "2026-11-27T09:01:20Z",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tu1", "is_error": True, "content": "ValueError: timestamp drift"},
                ]},
            },
        ]
        fp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return fp

    def test_unbounded_context_bundle_permissions_and_events_validity(self):
        self._seed_claude_session()
        fake_key = "sk-" + "secretTestKey" + "12345678901234567890"
        long_ctx = f"详细架构上下文：{'段' * 21000}\nAPI_KEY={fake_key}\n断点：app.py:42"
        env = self.store.handoff(
            self.project,
            tool="claude",
            summary="支付回调验签交接",
            to_tool="any",
            context=long_ctx,
            session_id="s-acct-a",
            account="acct-a",
            files=["app.py"],
            goal="完成支付回调验签并兼容旧 webhook",
            completed=["已写主验签函数"],
            breakpoint="app.py:42 timestamp drift 报错",
            decisions=["放弃同步阻塞重试，改用指数退避"],
            next_steps=["修复 timestamp drift 容差", "补齐单测"],
            verification=["pytest tests/test_pay.py -> ValueError: timestamp drift"],
            constraints=["严禁破坏旧 webhook"],
            rollback="baton rollback",
        )
        hid = env["handoff_id"]
        bundle_dir = self.project / ".agent-baton" / "handoffs" / hid
        self.assertTrue((bundle_dir / "HANDOFF.md").exists())
        self.assertTrue((bundle_dir / "bundle.json").exists())
        self.assertTrue((bundle_dir / "transcript.jsonl").exists())

        # Permissions 0700 / 0600
        self.assertEqual(stat.S_IMODE(bundle_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((bundle_dir / "HANDOFF.md").stat().st_mode), 0o600)

        # Unbounded & redacted
        md = (bundle_dir / "HANDOFF.md").read_text(encoding="utf-8")
        self.assertGreater(len(md), 20000)
        self.assertIn("断点：app.py:42", md)
        self.assertNotIn(fake_key, md)
        self.assertIn("[REDACTED]", md)
        self.assertIn("实现支付回调签名验证", md)
        self.assertIn("ValueError: timestamp drift", md)

        # Events store remains valid & doctor passes
        self.assertEqual(self.store.doctor(), [])

        # Git working tree treats .agent-baton/handoffs as meta (clean)
        status = self.store.project_status(self.project)
        self.assertEqual(status["git"]["state"], "clean")
        self.assertEqual(len(status["pending_handoffs"]), 1)
        self.assertEqual(status["pending_handoffs"][0]["handoff_id"], hid)
        progress_md = (self.project / "PROGRESS.md").read_text(encoding="utf-8")
        self.assertIn("Pending Handoffs", progress_md)
        self.assertIn(hid, progress_md)

    def test_same_tool_different_account_or_session_can_pickup_and_transfer_lease(self):
        self.store.start(self.project, "claude", "支付开发", ["app.py"], session_id="s-a")
        env = self.store.handoff(
            self.project,
            tool="claude",
            summary="额度用完切 Claude 账号 B",
            to_tool="claude",
            session_id="s-a",
            account="acct-a",
            files=["app.py"],
            attach_transcript=False,
        )
        # Same session_id still blocked
        self.assertEqual(self.store.pickup(self.project, "claude", accept=True, session_id="s-a"), [])
        # Different session & account succeeds and transfers lease
        picked = self.store.pickup(self.project, "claude", accept=True, session_id="s-b", account="acct-b")
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0]["handoff_id"], env["handoff_id"])
        self.assertEqual(picked[0]["transferred_lease"]["from_session"], "s-a")
        self.assertEqual(picked[0]["transferred_lease"]["to_session"], "s-b")
        leases = self.store.active_leases(self.project)
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0]["session_id"], "s-b")

    def test_multi_hop_workstream_delta_and_transcript_query(self):
        self._seed_claude_session()
        h1 = self.store.handoff(
            self.project, tool="claude", account="acct-a", session_id="s1",
            summary="第一步：Claude 实现框架", workstream="pay-refactor",
            next_steps=["让 Codex 补测试"],
        )
        r1 = self.store.resume(self.project, tool="codex", account="cx-1", session_id="s2", workstream="pay-refactor")
        self.assertEqual(r1["status"], "resumed")
        self.assertEqual(r1["handoff"]["handoff_id"], h1["handoff_id"])

        h2 = self.store.handoff(
            self.project, tool="codex", account="cx-1", session_id="s2",
            summary="第二步：Codex 补完测试交回 Claude", workstream="pay-refactor",
            attach_transcript=False, next_steps=["Claude 做最终收敛"],
        )
        r2 = self.store.resume(self.project, tool="claude", account="acct-a", session_id="s3", workstream="pay-refactor")
        self.assertEqual(r2["status"], "resumed")
        self.assertEqual(r2["handoff"]["handoff_id"], h2["handoff_id"])
        # Delta shows what happened since claude:acct-a last left
        self.assertTrue(r2["delta"]["entries"])
        self.assertEqual(r2["delta"]["entries"][-1]["handoff_id"], h2["handoff_id"])

        # On-demand transcript query works
        hits = self.store.transcript_query(self.project, h1["handoff_id"], search="webhook")
        self.assertEqual(len(hits), 1)
        fails = self.store.transcript_query(self.project, h1["handoff_id"], failures_only=True)
        self.assertEqual(len(fails), 1)

    def test_abrupt_quota_exhaustion_offline_rescue(self):
        # No handoff event created at all! Just a local claude session on disk.
        self._seed_claude_session("cc-crashed-99")
        # Default resume suggests rescue
        preview = self.store.resume(self.project, tool="codex", session_id="s-new")
        self.assertEqual(preview["status"], "no_pending_handoff")
        self.assertTrue(preview["rescue_candidates"])
        self.assertEqual(preview["rescue_candidates"][0]["session_id"], "cc-crashed-99")

        # Rescue mode creates a rescue bundle and claims it
        rescued = self.store.resume(self.project, tool="codex", session_id="s-new", rescue=True)
        self.assertEqual(rescued["status"], "rescued")
        self.assertIn("MODE: RESCUE", rescued["brief_markdown"])
        self.assertIn("实现支付回调签名验证", rescued["brief_markdown"])
        self.assertIn("ValueError: timestamp drift", rescued["brief_markdown"])

    def test_cli_sessions_handoff_resume_transcript_flow(self):
        self._seed_claude_session("cc-cli-1")
        cli_env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"), BATON_TEST="1")
        baton = str(ROOT / "bin" / "baton")

        r_sess = subprocess.run([baton, "sessions", str(self.project), "--json"], capture_output=True, text=True, env=cli_env)
        self.assertEqual(r_sess.returncode, 0, r_sess.stderr)
        sess_list = json.loads(r_sess.stdout)
        self.assertTrue(any(s["session_id"] == "cc-cli-1" for s in sess_list))

        r_ho = subprocess.run([
            baton, "handoff", "--project", str(self.project), "--tool", "claude", "--account", "a1",
            "--session", "s1", "--summary", "CLI 交接测试", "--goal", "完成支付模块",
            "--breakpoint", "app.py:10", "--next", "补测试", "--json",
        ], capture_output=True, text=True, env=cli_env)
        self.assertEqual(r_ho.returncode, 0, r_ho.stderr)
        ho = json.loads(r_ho.stdout)
        hid = ho["handoff_id"]

        r_res = subprocess.run([
            baton, "resume", str(self.project), "--tool", "claude", "--account", "a2",
            "--session", "s2", "--json",
        ], capture_output=True, text=True, env=cli_env)
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        res = json.loads(r_res.stdout)
        self.assertEqual(res["status"], "resumed")
        self.assertEqual(res["handoff"]["handoff_id"], hid)

        r_tr = subprocess.run([
            baton, "transcript", hid, "--project", str(self.project), "--failures", "--json",
        ], capture_output=True, text=True, env=cli_env)
        self.assertEqual(r_tr.returncode, 0, r_tr.stderr)
        tr_hits = json.loads(r_tr.stdout)
        self.assertEqual(len(tr_hits), 1)

    def test_directed_handoff_cannot_be_stolen_and_lease_files_preserved(self):
        self.store.start(self.project, "claude", "edit app", ["app.py"], session_id="s-a")
        self.store.handoff(
            self.project, tool="claude", summary="strictly for codex",
            to_tool="codex", session_id="s-a", account="acct-a", attach_transcript=False,
        )
        # Sender tool can still inspect (accept=False)
        self.assertEqual(len(self.store.pickup(self.project, "claude", accept=False)), 1)
        # Sender tool (even different session/account or resume) CANNOT steal to_tool=codex
        self.assertEqual(self.store.pickup(self.project, "claude", accept=True, session_id="s-b", account="acct-b"), [])
        res_cc = self.store.resume(self.project, tool="claude", account="acct-b", session_id="s-b")
        self.assertEqual(res_cc["status"], "no_pending_handoff")

        # Target codex claims it; lease preserves ['app.py'] instead of escalating to []
        res_cx = self.store.resume(self.project, tool="codex", session_id="cx-1")
        self.assertEqual(res_cx["status"], "resumed")
        leases = self.store.active_leases(self.project)
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0]["files"], ["app.py"])

    def test_delta_injected_into_resume_brief_and_security_and_prune_fixes(self):
        self._seed_claude_session()
        self.store.handoff(
            self.project, tool="claude", account="a1", session_id="s1",
            summary="hop 1", workstream="ws-d", files=["app.py"], attach_transcript=False,
        )
        self.store.resume(self.project, tool="codex", account="cx1", session_id="s2", workstream="ws-d")
        self.store.handoff(
            self.project, tool="codex", account="cx1", session_id="s2",
            summary="hop 2", workstream="ws-d", files=["app.py"], attach_transcript=False,
        )
        r_back = self.store.resume(self.project, tool="claude", account="a1", session_id="s3", workstream="ws-d")
        self.assertIn("1.5 离开期间增量变化", r_back["brief_markdown"])
        self.assertIn("hop 2", r_back["brief_markdown"])

        # prune_project_heartbeats leaving empty events.jsonl does not produce malformed JSONL
        ev_path = self.project / ".agent-baton" / "events.jsonl"
        ev_path.write_text(json.dumps({
            "schema": 2, "id": "11111111-1111-1111-1111-111111111111",
            "ts": "2020-01-01T00:00:00Z", "kind": "heartbeat", "tool": "codex",
            "summary": "", "session_id": "s-old", "private": False,
        }) + "\n", encoding="utf-8")
        self.assertEqual(self.store.prune_project_heartbeats(self.project, keep_days=7), 1)
        self.assertEqual(self.store.doctor(), [])

        # checkpoint with summary starting with 'wip ' still gets wip(scope): prefix
        (self.project / "app.py").write_text("print('v2')\n", encoding="utf-8")
        self.store.checkpoint(self.project, tool="claude", summary="wip step", mode="commit")
        subj = subprocess.run(["git", "-C", str(self.project), "log", "-1", "--pretty=%s"], capture_output=True, text=True).stdout.strip()
        self.assertRegex(subj, r"^wip\([^)]+\):")

        # transcript_query rejects traversal
        with self.assertRaises(ValueError):
            self.store.transcript_query(self.project, "../secret")

        # CLI @missing fails cleanly
        cli_env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"), BATON_TEST="1")
        baton = str(ROOT / "bin" / "baton")
        r_bad = subprocess.run([baton, "handoff", "--project", str(self.project), "--tool", "claude", "--summary", "x", "--context", "@/no/such/file.md"], capture_output=True, text=True, env=cli_env)
        self.assertEqual(r_bad.returncode, 2)
        self.assertIn("context file not found", r_bad.stderr)

        # security_report detects unredacted secret patterns
        ev_path.write_text(json.dumps({
            "schema": 2, "id": "22222222-2222-2222-2222-222222222222",
            "ts": "2026-11-27T10:00:00Z", "kind": "workbench", "tool": "codex",
            "summary": "leaked ghp_" + ("A" * 36), "private": False,
        }) + "\n", encoding="utf-8")
        ev_path.chmod(0o600)
        sec = self.store.security_report()
        self.assertTrue(any("unredacted secret pattern" in iss for iss in sec["issues"]))

    def test_rescue_from_session_preserved_transfers_lease_and_aliases_and_brain_rendered(self):
        # 1. Tool alias normalization across handoff -> pickup
        ho_alias = self.store.handoff(
            self.project, tool="cc", summary="alias route test", to_tool="agy",
            session_id="s-cc-alias", attach_transcript=False,
        )
        self.assertEqual(ho_alias["tool"], "claude")
        self.assertEqual(ho_alias["to_tool"], "antigravity")
        self.assertEqual(len(self.store.pickup(self.project, "antigravity")), 1)
        self.assertEqual(self.store.pickup(self.project, "antigravity", accept=True, session_id="ag-1")[0]["handoff_id"], ho_alias["handoff_id"])

        # 2. Rescue with explicit from_session (no from_tool) must NOT be overwritten by last-anchor or newer sessions
        sdir = pathlib.Path(self.env_patch["CODEX_HOME"]) / "sessions" / "2026" / "11" / "27"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "rollout-older.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cx-target", "cwd": str(self.project)}}) + "\n" +
            json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "修复目标会话"}}) + "\n",
            encoding="utf-8",
        )
        (sdir / "rollout-newer.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"id": "cx-anchor", "cwd": str(self.project)}}) + "\n" +
            json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "无关锚点会话"}}) + "\n",
            encoding="utf-8",
        )
        os.utime(sdir / "rollout-older.jsonl", (1000000, 1000000))
        os.utime(sdir / "rollout-newer.jsonl", (2000000, 2000000))
        (self.project / ".agent-baton").mkdir(parents=True, exist_ok=True)
        (self.project / ".agent-baton" / "last-anchor.json").write_text(json.dumps({"tool": "codex", "session_id": "cx-anchor"}))

        res_target = self.store.resume(self.project, "claude", rescue=True, from_session="cx-target", accept=False)
        self.assertEqual(res_target["handoff"]["session_id"], "cx-target")
        self.assertIn("修复目标会话", res_target["brief_markdown"])

        # 3. Rescue automatically transfers orphaned active lease owned by crashed session
        self.store.start(self.project, "codex", "crashed lease work", ["app.py"], session_id="cx-anchor")
        res_claim = self.store.resume(self.project, "claude", rescue=True, from_tool="codex", from_session="cx-anchor", session_id="cc-rescuer")
        self.assertEqual(res_claim["handoff"]["transferred_lease"]["from_session"], "cx-anchor")
        self.assertEqual(res_claim["handoff"]["transferred_lease"]["to_session"], "cc-rescuer")
        self.assertEqual([(l["tool"], l["session_id"]) for l in self.store.active_leases(self.project)], [("claude", "cc-rescuer")])

        # 4. Antigravity brain_files rendered in HANDOFF.md
        import sqlite3
        agy_dir = pathlib.Path(self.env_patch["ANTIGRAVITY_HOME"])
        agy_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(agy_dir / "conversation_summaries.db") as con:
            con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time INT, workspace_uris TEXT, raw_summary TEXT)")
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)", ("ag-brain-1", "Brain", "p", 1, 1764200000, json.dumps([str(self.project)]), "r"))
        bdir = agy_dir / "brain" / "ag-brain-1"
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "plan.md").write_text("# Plan\n")
        ho_ag = self.store.handoff(self.project, tool="antigravity", summary="brain render", from_session="ag-brain-1", session_id="ag-b1")
        self.assertIn("plan.md", pathlib.Path(ho_ag["handoff_md_path"]).read_text(encoding="utf-8"))

    def test_adversarial_bundle_containment_integrity_summary_redaction_and_lease_atomicity(self):
        # 1. H7: handoff summary secrets are redacted in both return dict and events.jsonl
        fake_tok = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
        ho = self.store.handoff(
            self.project, tool="claude", summary=f"deploy with token={fake_tok}",
            to_tool="codex", workstream="feat-ws", attach_transcript=False,
        )
        self.assertNotIn(fake_tok, ho["summary"])
        raw_events = (self.project / ".agent-baton" / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(fake_tok, raw_events)

        # 2. H3: resume with explicit handoff_id succeeds even without passing workstream="feat-ws"
        res_prev = self.store.resume(self.project, "codex", handoff_id=ho["handoff_id"], accept=False)
        self.assertEqual(res_prev["status"], "pending_preview")
        self.assertEqual(res_prev["handoff"]["handoff_id"], ho["handoff_id"])
        self.assertIn("delta", res_prev)

        # 3. C1: bundle_sha256 tamper detection
        bjson = self.project / ho["bundle_path"] / "bundle.json"
        bjson.write_text(bjson.read_text(encoding="utf-8") + "\n ", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.resume(self.project, "codex", handoff_id=ho["handoff_id"], accept=False)

        # 4. C1: bundle_path traversal outside .agent-baton/handoffs is rejected
        secret_outside = self.home / "outside.txt"
        secret_outside.write_text("TOP SECRET OUTSIDE\n", encoding="utf-8")
        self.store.append_project_event(self.project, {
            "kind": "handoff", "tool": "claude", "to_tool": "codex", "status": "pending",
            "handoff_id": "ho-evil-1", "workstream": "evil",
            "summary": "evil", "bundle_path": "../..", "bundle_sha256": "",
        })
        self.assertIsNone(self.store._resolve_bundle_dir(self.project, "../.."))
        with self.assertRaises(ValueError):
            self.store.resume(self.project, "codex", handoff_id="ho-evil-1", accept=False)
        self.assertTrue(any("escapes" in p or "invalid" in p for p in self.store.doctor()))

        # 5. H4: pickup validates lease transfer BEFORE writing handoff_accepted
        self.store.start(self.project, "claude", "work a", ["app.py"], session_id="s-from")
        self.store.start(self.project, "codex", "other lock", ["other.py"], session_id="s-taken")
        ho2 = self.store.handoff(self.project, tool="claude", summary="transfer test", to_tool="codex", session_id="s-from", files=["app.py"], attach_transcript=False)
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.pickup(self.project, "codex", accept=True, session_id="s-taken", handoff_id=ho2["handoff_id"])
        # Because validation happened pre-write, handoff must still be pending!
        still_pending = [h["handoff_id"] for h in self.store.pickup(self.project, "codex", accept=False)]
        self.assertIn(ho2["handoff_id"], still_pending)

        # 6. M3: same-second issues are still captured by seq-based delta
        ws_ho1 = self.store.handoff(self.project, tool="codex", summary="codex leaves", to_tool="claude", workstream="delta-ws", attach_transcript=False)
        self.store.resume(self.project, "claude", workstream="delta-ws", session_id="cc-d1", accept=True)
        self.store.append_project_event(self.project, {
            "kind": "finish", "tool": "claude", "session_id": "cc-d1", "summary": "same sec",
            "ts": ws_ho1["ts"],
            "issues": [{"id": "iss-same-sec", "status": "open", "text": "same second issue"}],
        })
        self.store.handoff(self.project, tool="claude", summary="back to codex", to_tool="codex", workstream="delta-ws", attach_transcript=False)
        prev_delta = self.store.resume(self.project, "codex", workstream="delta-ws", accept=False)
        self.assertIn("iss-same-sec", [i["id"] for i in prev_delta["delta"]["issues"]])

    def test_generated_markdown_omits_bare_dot_commands(self):
        ho = self.store.handoff(
            self.project, tool="claude", summary="omit dot test",
            to_tool="codex", attach_transcript=False,
        )
        hid = ho["handoff_id"]
        progress_md = (self.project / "PROGRESS.md").read_text(encoding="utf-8")
        self.assertIn(f"baton resume --tool <your-tool> --handoff-id {hid}", progress_md)
        self.assertIn('baton start --tool <tool-name> --summary "<task-description>"', progress_md)
        self.assertIn("USER_APPROVED=1 baton sync-git --tool <tool-name>", progress_md)
        self.assertNotIn("baton resume .", progress_md)
        self.assertNotIn("baton start --project .", progress_md)
        self.assertNotIn("baton sync-git .", progress_md)

        handoff_md = pathlib.Path(ho["handoff_md_path"]).read_text(encoding="utf-8")
        self.assertIn(f"baton transcript {hid} --search '<关键词>'", handoff_md)
        self.assertIn("默认当前目录", handoff_md)
        self.assertNotIn("--project .", handoff_md)

    def test_resume_blocks_same_session_self_claim_and_finds_named_workstream(self):
        ho = self.store.handoff(
            self.project, tool="claude", summary="named stream work",
            session_id="s-same", account="acct-a", workstream="named-ws",
            attach_transcript=False,
        )
        # Same session_id must NOT be able to self-claim via resume()
        blocked = self.store.resume(
            self.project, tool="claude", session_id="s-same", account="acct-a",
            workstream="named-ws",
        )
        self.assertEqual(blocked["status"], "no_pending_handoff")

        # CLI `baton resume` without `--workstream` still finds and claims named workstreams
        cli_env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"), BATON_TEST="1")
        r_cli = subprocess.run(
            [str(ROOT / "bin" / "baton"), "resume", "--tool", "claude", "--account", "acct-b", "--session", "s-other", "--json"],
            cwd=self.project, capture_output=True, text=True, env=cli_env,
        )
        self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
        res_data = json.loads(r_cli.stdout)
        self.assertEqual(res_data["status"], "resumed")
        self.assertEqual(res_data["handoff"]["handoff_id"], ho["handoff_id"])

    def test_memory_summary_brain_artifacts_and_bounded_handoff_md(self):
        import sqlite3

        self.store.remember(
            tool="codex", key="jwt-rule", category="lesson",
            text="Never bypass JWT aud verification", project=self.project,
        )
        ag_dir = pathlib.Path(self.env_patch["ANTIGRAVITY_HOME"])
        ag_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(ag_dir / "conversation_summaries.db")
        con.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, raw_summary BLOB)"
        )
        con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INT, user_body TEXT, agent_body TEXT)")
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ag-big-1", "Big Antigravity", "preview", 90, "2026-11-30T10:00:00Z", json.dumps([f"file://{self.project}"]), b""),
        )
        con.commit()
        con.close()

        brain_dir = ag_dir / "brain" / "ag-big-1"
        logs_dir = brain_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        (brain_dir / "walkthrough.md").write_text("# Done\nAuth verified\n", encoding="utf-8")
        (brain_dir / "walkthrough.md.metadata.json").write_text(
            json.dumps({"summary": "登录超时修复与回归验证报告"}), encoding="utf-8"
        )
        rows = []
        for i in range(45):
            rows.append({
                "step_index": i * 3, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "created_at": f"2026-11-30T10:{i:02d}:00Z",
                "content": f"<USER_REQUEST>\n需求 {i}: " + ("X" * 2000) + "\n</USER_REQUEST>",
            })
            rows.append({
                "step_index": i * 3 + 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": f"2026-11-30T10:{i:02d}:10Z", "content": "running",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
            })
            rows.append({
                "step_index": i * 3 + 2, "source": "TOOL", "type": "GENERIC", "status": "ERROR",
                "created_at": f"2026-11-30T10:{i:02d}:20Z", "content": f"exit_code: 1 failure #{i} " + ("E" * 900),
            })
        (logs_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
        )

        res = self.store.resume(
            self.project, tool="codex", rescue=True,
            from_tool="antigravity", from_session="ag-big-1", budget="standard", accept=True,
        )
        self.assertEqual(res["status"], "rescued")
        md = res["brief_markdown"]
        self.assertIn("Never bypass JWT aud verification", md)
        self.assertNotIn("`jwt-rule`: None", md)
        self.assertIn("brain_artifacts", md)
        self.assertIn("登录超时修复与回归验证报告", md)
        self.assertIn("省略中间 5 条", md)
        self.assertIn("失败记录共 45 条，简报展示最近 25 条", md)
        self.assertLess(len(md), 120000)

    def test_rescue_preview_zero_pollution_and_auto_rescue_and_dismiss(self):
        self._seed_claude_session("cc-live-1")
        # Seed a newer bootstrap `/baton-resume` session which must NOT shadow cc-live-1
        cc_dir = pathlib.Path(self.env_patch["CLAUDE_CONFIG_DIR"]) / "projects" / "-repo"
        (cc_dir / "cc-boot-shell.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-boot-shell", "cwd": str(self.project),
                "timestamp": "2026-11-27T12:00:00Z",
                "message": {"role": "user", "content": "/baton-resume"},
            }) + "\n",
            encoding="utf-8",
        )

        # 1. rescue + accept=False must leave ZERO events or handoff bundles on disk
        handoffs_dir = self.project / ".agent-baton" / "handoffs"
        ev_path = self.project / ".agent-baton" / "events.jsonl"
        before_events = ev_path.read_text(encoding="utf-8") if ev_path.exists() else ""
        preview = self.store.resume(
            self.project, tool="claude", session_id="cc-boot-shell", rescue=True, accept=False,
        )
        self.assertEqual(preview["status"], "rescue_preview")
        self.assertEqual(preview["handoff"]["session_id"], "cc-live-1")
        after_events = ev_path.read_text(encoding="utf-8") if ev_path.exists() else ""
        self.assertEqual(before_events, after_events)
        self.assertEqual(self.store.pickup(self.project, "codex", accept=False), [])
        self.assertFalse(handoffs_dir.exists() and any(handoffs_dir.iterdir()))

        # 2. auto_rescue=True with obsolete pending rescue handoff skips stale envelope,
        # rescues cc-live-1, and auto-dismisses the superseded mode=="rescue" pending handoff
        stale_rescue = self.store.handoff(
            self.project, tool="claude", summary="old rescue",
            to_tool="codex", session_id="cc-live-1", mode="rescue", attach_transcript=False,
        )
        lines = [json.loads(ln) for ln in ev_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        for obj in lines:
            if obj.get("handoff_id") == stale_rescue["handoff_id"]:
                obj["ts"] = "2026-11-27T08:00:00Z"
        ev_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

        auto_res = self.store.resume(
            self.project, tool="codex", session_id="cx-res-1", auto_rescue=True,
        )
        self.assertEqual(auto_res["status"], "rescued")
        self.assertEqual(auto_res["handoff"]["mode"], "rescue")
        self.assertEqual(auto_res["handoff"]["session_id"], "cc-live-1")
        self.assertEqual(self.store.pickup(self.project, "codex", accept=False), [])

        # 3. dismiss_handoff(stale_rescue_only=True) clears only rescue handoffs, keeping graceful pending handoffs
        graceful = self.store.handoff(
            self.project, tool="claude", summary="graceful keep", to_tool="any",
            session_id="cc-grace", attach_transcript=False,
        )
        rescue_pending = self.store.handoff(
            self.project, tool="claude", summary="rescue drop", to_tool="any",
            session_id="cc-drop", mode="rescue", attach_transcript=False,
        )
        dis = self.store.dismiss_handoff(self.project, stale_rescue_only=True, tool="codex", session_id="cx-res-1")
        self.assertEqual(dis["dismissed"], [rescue_pending["handoff_id"]])
        remaining = self.store.pickup(self.project, "codex", accept=False)
        self.assertEqual([r["handoff_id"] for r in remaining], [graceful["handoff_id"]])

    def test_stream4_handoff_bundle_integrity_and_rescue_guards(self):
        # 1. Missing/empty bundle_sha256 with bundle_path fails verification AND pickup(accept=True) rejects before accepting
        ho = self.store.handoff(
            self.project, tool="claude", summary="tamper guard",
            to_tool="codex", session_id="s-orig", files=["app.py"], attach_transcript=False,
        )
        tampered_env = dict(ho, bundle_sha256="")
        self.assertFalse(self.store._verify_bundle_checksum(self.project, tampered_env))

        ev_path = self.project / ".agent-baton" / "events.jsonl"
        events_text = ev_path.read_text(encoding="utf-8")
        # Tamper bundle.json on disk after handoff
        bundle_json = pathlib.Path(ho["bundle_dir"]) / "bundle.json"
        bundle_json.write_text('{"tampered": true}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.pickup(self.project, "codex", accept=True, handoff_id=ho["handoff_id"], session_id="cx-bad")
        # Ensure no pickup event was appended to events.jsonl
        self.assertNotIn('"kind":"pickup"', ev_path.read_text(encoding="utf-8"))
        # Clean up pending handoff so subsequent rescue tests stay isolated
        self.store.dismiss_handoff(self.project, handoff_id=ho["handoff_id"], tool="codex", session_id="cx-bad")

        # 2. _select_rescue_source refuses mismatched from_tool + from_session
        old_cc = os.environ.get("CLAUDE_CONFIG_DIR")
        old_cx = os.environ.get("CODEX_HOME")
        iso = self.home / "s4_iso"
        cc_dir = iso / "cc"
        cx_dir = iso / "cx"
        (cc_dir / "projects" / "-proj").mkdir(parents=True)
        (cx_dir / "sessions").mkdir(parents=True)
        (cc_dir / "projects" / "-proj" / "cc-s4-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-s4-1", "cwd": str(self.project.resolve()),
                "timestamp": "2026-11-28T10:00:00Z", "message": {"role": "user", "content": "rescue work"},
            }) + "\n",
            encoding="utf-8",
        )
        os.environ["CLAUDE_CONFIG_DIR"] = str(cc_dir)
        os.environ["CODEX_HOME"] = str(cx_dir)
        try:
            sel = self.store._select_rescue_source(self.project, from_tool="codex", from_session="cc-s4-1", exclude_session=None)
            self.assertFalse(sel["ok"])

            # 3. resume(rescue=True) checks conflicting active lease BEFORE creating rescue handoff
            self.store.start(self.project, "claude", "busy", ["app.py"], session_id="cc-busy-1")
            ev_count_before = len(ev_path.read_text(encoding="utf-8").splitlines())
            with self.assertRaises(hc.ActiveLeaseError):
                self.store.resume(
                    self.project, "codex", session_id="cc-busy-1",
                    rescue=True, from_tool="claude", from_session="cc-s4-1",
                )
            ev_count_after = len(ev_path.read_text(encoding="utf-8").splitlines())
            self.assertEqual(ev_count_before, ev_count_after)
        finally:
            if old_cc is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cc
            if old_cx is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = old_cx

    def test_bundle_full_integrity_delta_rescue_and_safety_guards(self):
        # 1. Tampering HANDOFF.md or transcript.jsonl fails verification, doctor, and transcript_query
        old_cc = os.environ.get("CLAUDE_CONFIG_DIR")
        cc_dir = self.home / "int_cc"
        (cc_dir / "projects" / "-repo").mkdir(parents=True)
        (cc_dir / "projects" / "-repo" / "cc-int-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-int-1", "cwd": str(self.project.resolve()),
                "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "fix bug\n```py\nerr\n```"},
            }) + "\n",
            encoding="utf-8",
        )
        os.environ["CLAUDE_CONFIG_DIR"] = str(cc_dir)
        try:
            ho = self.store.handoff(
                self.project, tool="claude", summary="integrity test",
                session_id="cc-int-1", from_session="cc-int-1",
            )
            self.assertIn("handoff_md_sha256", ho)
            self.assertIn("transcript_sha256", ho)
            bdir = pathlib.Path(ho["bundle_dir"])
            (bdir / "transcript.jsonl").write_text('{"turn":1,"role":"user","text":"tampered"}\n', encoding="utf-8")
            self.assertFalse(self.store._verify_bundle_checksum(self.project, ho))
            self.assertTrue(any("transcript checksum mismatch" in p for p in self.store.doctor()))
            with self.assertRaises(ValueError):
                self.store.transcript_query(self.project, ho["handoff_id"])
            self.store.dismiss_handoff(self.project, handoff_id=ho["handoff_id"])

            # 2. Same-tool rescue preserves pre_rescue_delta across intervening workstream handoff
            self.store.handoff(self.project, tool="claude", summary="cc-left", session_id="cc-int-1", attach_transcript=False)
            ho_mid = self.store.handoff(self.project, tool="codex", summary="codex-intervened", session_id="cx-mid", files=["mid.py"], attach_transcript=False)
            self.store.pickup(self.project, "codex", accept=True, handoff_id=ho_mid["handoff_id"], session_id="cx-mid-2")
            rescued = self.store.resume(
                self.project, "claude", session_id="cc-new", rescue=True,
                from_tool="claude", from_session="cc-int-1",
            )
            self.assertTrue(any(e.get("handoff_id") == ho_mid["handoff_id"] for e in rescued["delta"]["entries"]))

            # 3. Same-tool rescue into identical session_id is rejected before polluting events
            with self.assertRaises(ValueError):
                self.store.resume(self.project, "claude", session_id="cc-int-1", rescue=True, from_tool="claude", from_session="cc-int-1")

            # 4. Bare dismiss_handoff & git option-injection in trace are blocked
            with self.assertRaises(ValueError):
                self.store.dismiss_handoff(self.project)
            with self.assertRaises(ValueError):
                self.store.trace(self.project, ref="--exec=evil")
        finally:
            if old_cc is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cc


if __name__ == "__main__":
    unittest.main()

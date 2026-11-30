import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_core as hc
import baton_mcp as bm

TEST_ENV = dict(os.environ, BATON_TEST="1")


class McpProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-mcp-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project, check=True, env=TEST_ENV)

    def tearDown(self):
        self.tmp.cleanup()

    def test_initialize_returns_protocol_server_info_and_capabilities(self):
        response = bm.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": bm.PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }, self.store)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        result = response["result"]
        self.assertEqual(result["protocolVersion"], bm.PROTOCOL_VERSION)
        self.assertEqual(result["serverInfo"]["name"], "agent-baton")
        self.assertIn("tools", result["capabilities"])
        self.assertIn("resources", result["capabilities"])
        self.assertIn("prompts", result["capabilities"])

    def test_notification_and_unknown_method(self):
        notice = bm.handle_request({
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
        }, self.store)
        self.assertIsNone(notice)
        error = bm.handle_request({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "does/not/exist",
        }, self.store)
        self.assertEqual(error["error"]["code"], -32601)

    def test_stdio_loop_survives_malformed_json(self):
        env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"), BATON_TEST="1")
        req = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "initialize",
            "params": {"protocolVersion": bm.PROTOCOL_VERSION},
        })
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bin" / "baton-mcp")],
            input="{bad json\n" + req + "\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"]["serverInfo"]["name"], "agent-baton")


class McpSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-mcp-surface-")
        self.home = pathlib.Path(self.tmp.name)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project, check=True, env=TEST_ENV)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "init"], cwd=self.project, check=True, env=TEST_ENV)
        self.store.register_project(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def test_tools_and_resources_and_prompts_lists(self):
        tools = bm.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.store)
        resources = bm.handle_request({"jsonrpc": "2.0", "id": 2, "method": "resources/list"}, self.store)
        prompts = bm.handle_request({"jsonrpc": "2.0", "id": 3, "method": "prompts/list"}, self.store)
        tool_names = [tool["name"] for tool in tools["result"]["tools"]]
        self.assertIn("status", tool_names)
        self.assertIn("remember", tool_names)
        self.assertIn("sessions", tool_names)
        self.assertIn("resume", tool_names)
        self.assertIn("transcript", tool_names)
        by_name = {tool["name"]: tool for tool in tools["result"]["tools"]}
        for tname in ("status", "start", "heartbeat", "finish", "checkpoint", "checkpoints", "rollback", "handoff", "pickup", "resume", "transcript"):
            self.assertNotIn("project", by_name[tname]["inputSchema"].get("required", []), tname)
        self.assertEqual(len(resources["result"]["resources"]), 6)
        self.assertIn("baton://handoffs", [r["uri"] for r in resources["result"]["resources"]])
        self.assertEqual(len(prompts["result"]["prompts"]), 3)

    def test_tool_call_status_remember_recall(self):
        remembered = bm.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "remember", "arguments": {
                "tool": "codex", "key": "mcp-test", "category": "lesson", "text": "MCP works",
            }},
        }, self.store)
        self.assertFalse(remembered["result"]["isError"])
        recalled = bm.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "recall", "arguments": {"query": "mcp-test"}},
        }, self.store)
        self.assertIn("MCP works", json.dumps(recalled, ensure_ascii=False))
        status = bm.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "status", "arguments": {"project": str(self.project)}},
        }, self.store)
        self.assertFalse(status["result"]["isError"])

    def test_resource_read_and_no_private_leak(self):
        self.store.append_event({
            "kind": "workbench", "tool": "codex", "summary": "secret note",
            "text": "secret note", "private": True,
        })
        response = bm.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "resources/read",
            "params": {"uri": "baton://memories"},
        }, self.store)
        payload = json.dumps(response, ensure_ascii=False)
        self.assertNotIn("secret note", payload)
        self.assertIn("baton://memories", payload)

    def test_prompt_get(self):
        response = bm.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "prompts/get",
            "params": {"name": "session-start"},
        }, self.store)
        self.assertIn("baton recall", json.dumps(response, ensure_ascii=False))

    def test_handoff_resume_sessions_transcript_and_handoffs_resource(self):
        old_cc = os.environ.get("CLAUDE_CONFIG_DIR")
        cc_dir = self.home / "cc_mcp"
        proj_dir = cc_dir / "projects" / "-repo"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "cc-mcp-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-mcp-1", "cwd": str(self.project.resolve()),
                "timestamp": "2026-11-27T10:00:00Z",
                "message": {"role": "user", "content": "MCP 交接测试需求：确保签名逻辑幂等"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.environ["CLAUDE_CONFIG_DIR"] = str(cc_dir)
        try:
            sess = bm.handle_request({
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": "sessions", "arguments": {"project": str(self.project), "tools": ["claude"]}},
            }, self.store)
            self.assertFalse(sess["result"]["isError"])
            self.assertIn("cc-mcp-1", sess["result"]["content"][0]["text"])

            ho = bm.handle_request({
                "jsonrpc": "2.0", "id": 11, "method": "tools/call",
                "params": {"name": "handoff", "arguments": {
                    "project": str(self.project), "tool": "claude", "account": "a1", "session": "s1",
                    "summary": "MCP 交接", "goal": "保持幂等", "next_steps": ["写单测"],
                }},
            }, self.store)
            self.assertFalse(ho["result"]["isError"])
            ho_data = json.loads(ho["result"]["content"][0]["text"])
            hid = ho_data["handoff_id"]

            res_ho = bm.handle_request({
                "jsonrpc": "2.0", "id": 12, "method": "resources/read",
                "params": {"uri": "baton://handoffs"},
            }, self.store)
            self.assertIn(hid, json.dumps(res_ho, ensure_ascii=False))

            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 13, "method": "tools/call",
                "params": {"name": "resume", "arguments": {
                    "project": str(self.project), "tool": "claude", "account": "a2", "session": "s2",
                }},
            }, self.store)
            self.assertFalse(res["result"]["isError"])
            res_data = json.loads(res["result"]["content"][0]["text"])
            self.assertEqual(res_data["status"], "resumed")
            self.assertEqual(res_data["handoff"]["handoff_id"], hid)

            # baton://handoffs still surfaces recent completed handoff index after pickup
            res_ho_after = bm.handle_request({
                "jsonrpc": "2.0", "id": 15, "method": "resources/read",
                "params": {"uri": "baton://handoffs"},
            }, self.store)
            self.assertIn(hid, json.dumps(res_ho_after, ensure_ascii=False))

            tr = bm.handle_request({
                "jsonrpc": "2.0", "id": 14, "method": "tools/call",
                "params": {"name": "transcript", "arguments": {
                    "project": str(self.project), "handoff_id": hid, "search": "幂等",
                }},
            }, self.store)
            self.assertFalse(tr["result"]["isError"])
            self.assertIn("确保签名逻辑幂等", tr["result"]["content"][0]["text"])
        finally:
            if old_cc is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cc

    def test_mcp_resources_real_state_and_string_false_accept(self):
        self.store.start(self.project, "claude", "lease-mcp", ["a.py"], session_id="s-mcp")
        self.store.finish(self.project, "claude", "done", "s-mcp", issues=[{"id": "iss-1", "status": "open", "text": "real open bug"}])
        self.store.start(self.project, "codex", "active-mcp", ["a.py"], session_id="s-mcp-2")

        res_leases = json.loads(bm.handle_request({"jsonrpc": "2.0", "id": 20, "method": "resources/read", "params": {"uri": "baton://leases"}}, self.store)["result"]["contents"][0]["text"])
        self.assertEqual(res_leases[0]["active_leases"][0]["session_id"], "s-mcp-2")

        res_issues = json.loads(bm.handle_request({"jsonrpc": "2.0", "id": 21, "method": "resources/read", "params": {"uri": "baton://issues"}}, self.store)["result"]["contents"][0]["text"])
        self.assertEqual(res_issues["issues"][0]["id"], "iss-1")

        # String "false" for resume accept should preview, not claim
        self.store.handoff(self.project, tool="codex", summary="preview test", session_id="s-mcp-2", attach_transcript=False)
        res_prev = bm.handle_request({
            "jsonrpc": "2.0", "id": 22, "method": "tools/call",
            "params": {"name": "resume", "arguments": {"project": str(self.project), "tool": "claude", "accept": "false"}},
        }, self.store)
        self.assertEqual(json.loads(res_prev["result"]["content"][0]["text"])["status"], "pending_preview")

        # Added MCP tools: why, timeline, checkpoints, doctor + owner private resource channel
        self.store.remember("codex", "mcp-why-k", "decision", "v1", project=self.project, status="superseded", superseded_by="mcp-why-k2")
        r_why = bm.handle_request({"jsonrpc": "2.0", "id": 23, "method": "tools/call", "params": {"name": "why", "arguments": {"key": "mcp-why-k"}}}, self.store)
        self.assertFalse(r_why["result"]["isError"])
        self.assertEqual(json.loads(r_why["result"]["content"][0]["text"])["chain"][0]["superseded_by"], "mcp-why-k2")
        r_tl = bm.handle_request({"jsonrpc": "2.0", "id": 24, "method": "tools/call", "params": {"name": "timeline", "arguments": {"project": str(self.project)}}}, self.store)
        self.assertFalse(r_tl["result"]["isError"])
        r_doc = bm.handle_request({"jsonrpc": "2.0", "id": 25, "method": "tools/call", "params": {"name": "doctor", "arguments": {}}}, self.store)
        self.assertFalse(r_doc["result"]["isError"])
        self.store.remember("codex", "priv-k", "lesson", "owner only fact", private=True)
        priv_res = bm.handle_request({"jsonrpc": "2.0", "id": 26, "method": "resources/read", "params": {"uri": "baton://memories?include_private=true"}}, self.store)
        self.assertIn("owner only fact", json.dumps(priv_res, ensure_ascii=False))

    def test_mcp_malformed_requests_and_strict_arg_parsing(self):
        # Non-dict JSON-RPC payload and malformed params/arguments return JSON-RPC errors without crashing
        self.assertEqual(bm.handle_request([1, 2, 3], self.store)["error"]["code"], -32600)
        self.assertEqual(bm.handle_request({"jsonrpc": "2.0", "id": 30, "method": "tools/call", "params": []}, self.store)["error"]["code"], -32602)
        self.assertEqual(bm.handle_request({"jsonrpc": "2.0", "id": 31, "method": "tools/call", "params": {"name": "status", "arguments": "bad"}}, self.store)["error"]["code"], -32602)

        # Non-string project arg is caught inside _call_tool as tool error
        bad_proj = bm.handle_request({
            "jsonrpc": "2.0", "id": 32, "method": "tools/call",
            "params": {"name": "status", "arguments": {"project": 12345}},
        }, self.store)
        self.assertTrue(bad_proj["result"]["isError"])

        # Reversed turn range and non-positive limit rejected cleanly
        bad_turn = bm.handle_request({
            "jsonrpc": "2.0", "id": 33, "method": "tools/call",
            "params": {"name": "transcript", "arguments": {"project": str(self.project), "handoff_id": "x", "turn": "5..2"}},
        }, self.store)
        self.assertTrue(bad_turn["result"]["isError"])

        bad_limit = bm.handle_request({
            "jsonrpc": "2.0", "id": 34, "method": "tools/call",
            "params": {"name": "sessions", "arguments": {"project": str(self.project), "limit": 0}},
        }, self.store)
        self.assertTrue(bad_limit["result"]["isError"])

        # String "false" for user_only / failures_only does not filter out non-matching turns
        ho = self.store.handoff(self.project, tool="claude", summary="bool test", attach_transcript=False)
        tr_path = self.project / ho["bundle_path"] / "transcript.jsonl"
        tr_path.write_text(json.dumps({"turn": 1, "role": "assistant", "ts": "2026-11-27T10:00:00Z", "text": "hello assistant", "tool_calls": []}) + "\n", encoding="utf-8")
        ok_tr = bm.handle_request({
            "jsonrpc": "2.0", "id": 35, "method": "tools/call",
            "params": {"name": "transcript", "arguments": {
                "project": str(self.project), "handoff_id": ho["handoff_id"],
                "user_only": "false", "failures_only": "false",
            }},
        }, self.store)
        self.assertFalse(ok_tr["result"]["isError"])
        self.assertEqual(len(json.loads(ok_tr["result"]["content"][0]["text"])), 1)

    def test_mcp_auto_rescue_exclude_sessions_and_handoff_dismiss(self):
        tools = bm.handle_request({"jsonrpc": "2.0", "id": 40, "method": "tools/list"}, self.store)
        tool_names = [tool["name"] for tool in tools["result"]["tools"]]
        self.assertIn("handoff_dismiss", tool_names)

        env_patch = {
            "CLAUDE_CONFIG_DIR": str(self.home / "iso_cc"),
            "CODEX_HOME": str(self.home / "iso_cx"),
            "ANTIGRAVITY_HOME": str(self.home / "iso_agy"),
            "OPENCODE_DATA_HOME": str(self.home / "iso_oc"),
            "ALMA_DATA_DIR": str(self.home / "iso_alma"),
            "OPENBOT_DATA_DIR": str(self.home / "iso_ob"),
            "GROK_HOME": str(self.home / "iso_grok"),
            "PI_HOME": str(self.home / "iso_pi"),
            "OMP_HOME": str(self.home / "iso_omp"),
        }
        old_env = {k: os.environ.get(k) for k in env_patch}
        os.environ.update(env_patch)
        try:
            cc_proj = pathlib.Path(env_patch["CLAUDE_CONFIG_DIR"]) / "projects" / "-repo"
            cc_proj.mkdir(parents=True)
            (cc_proj / "cc-mcp-1.jsonl").write_text(
                json.dumps({
                    "type": "user", "sessionId": "cc-mcp-1", "cwd": str(self.project.resolve()),
                    "timestamp": "2026-11-30T10:00:00Z",
                    "message": {"role": "user", "content": "MCP auto rescue work"},
                }) + "\n",
                encoding="utf-8",
            )

            s_res = bm.handle_request({
                "jsonrpc": "2.0", "id": 41, "method": "tools/call",
                "params": {"name": "sessions", "arguments": {
                    "project": str(self.project), "exclude_sessions": ["cc-mcp-1"],
                }},
            }, self.store)
            self.assertFalse(s_res["result"]["isError"])
            self.assertEqual(json.loads(s_res["result"]["content"][0]["text"]), [])

            r_res = bm.handle_request({
                "jsonrpc": "2.0", "id": 42, "method": "tools/call",
                "params": {"name": "resume", "arguments": {
                    "project": str(self.project), "tool": "codex", "session": "cx-mcp-1", "auto_rescue": "true",
                }},
            }, self.store)
            self.assertFalse(r_res["result"]["isError"])
            r_payload = json.loads(r_res["result"]["content"][0]["text"])
            self.assertEqual(r_payload["status"], "rescued")
            self.assertEqual(r_payload["handoff"]["session_id"], "cc-mcp-1")

            ho = self.store.handoff(
                self.project, tool="claude", summary="mcp dismiss target", session_id="cc-mcp-2", attach_transcript=False
            )
            d_res = bm.handle_request({
                "jsonrpc": "2.0", "id": 43, "method": "tools/call",
                "params": {"name": "handoff_dismiss", "arguments": {
                    "project": str(self.project), "handoff_id": ho["handoff_id"], "tool": "codex", "session": "cx-mcp-1",
                }},
            }, self.store)
            self.assertFalse(d_res["result"]["isError"])
            self.assertEqual(json.loads(d_res["result"]["content"][0]["text"])["dismissed"], [ho["handoff_id"]])
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()

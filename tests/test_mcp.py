import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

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
        self.assertEqual(len(prompts["result"]["prompts"]), 5)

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
        # Memory API v1 supersedes through a revision, not a legacy status field.
        self.store.remember("codex", "mcp-why-k", "decision", "v1", project=self.project)
        self.store.remember("codex", "mcp-why-k", "decision", "v2", project=self.project)
        r_why = bm.handle_request({"jsonrpc": "2.0", "id": 23, "method": "tools/call", "params": {"name": "why", "arguments": {"key": "mcp-why-k", "project": str(self.project)}}}, self.store)
        self.assertFalse(r_why["result"]["isError"])
        chain = json.loads(r_why["result"]["content"][0]["text"])["chain"]
        self.assertEqual([entry["summary"] for entry in chain], ["v1", "v2"])
        self.assertEqual([entry["memory_status"] for entry in chain], ["superseded", "active"])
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

    def test_stream3_mcp_hardening(self):
        # M2: any JSON-RPC notification (no id) returns None cleanly
        self.assertIsNone(bm.handle_request({"jsonrpc": "2.0", "method": "notifications/cancelled"}, self.store))

        # M3: ping returns empty object result; initialize negotiates known version
        ping_res = bm.handle_request({"jsonrpc": "2.0", "id": 50, "method": "ping"}, self.store)
        self.assertEqual(ping_res, {"jsonrpc": "2.0", "id": 50, "result": {}})
        init_res = bm.handle_request({
            "jsonrpc": "2.0", "id": 51, "method": "initialize",
            "params": {"protocolVersion": "2025-11-25"},
        }, self.store)
        self.assertEqual(init_res["result"]["protocolVersion"], "2025-11-25")

        # M4: malformed turn range returns JSON-RPC tool error instead of raising AssertionError
        ho = self.store.handoff(self.project, tool="claude", summary="turn test", attach_transcript=False)
        bad_turn = bm.handle_request({
            "jsonrpc": "2.0", "id": 52, "method": "tools/call",
            "params": {"name": "transcript", "arguments": {
                "project": str(self.project), "handoff_id": ho["handoff_id"], "turn": "..5",
            }},
        }, self.store)
        self.assertTrue(bad_turn["result"]["isError"])
        self.assertIn("invalid turn range", bad_turn["result"]["content"][0]["text"])

        # M6: null values & scalar coercion & pid_ephemeral
        r_start_null = bm.handle_request({
            "jsonrpc": "2.0", "id": 53, "method": "tools/call",
            "params": {"name": "start", "arguments": {
                "project": str(self.project), "tool": "claude", "summary": "null files", "files": None,
            }},
        }, self.store)
        self.assertFalse(r_start_null["result"]["isError"], r_start_null)
        start_payload = json.loads(r_start_null["result"]["content"][0]["text"])
        self.assertTrue(start_payload.get("pid_ephemeral"))

        r_start_scalar = bm.handle_request({
            "jsonrpc": "2.0", "id": 54, "method": "tools/call",
            "params": {"name": "start", "arguments": {
                "project": str(self.project), "tool": "claude", "summary": "scalar files", "files": "a.py",
            }},
        }, self.store)
        self.assertTrue(r_start_scalar["result"]["isError"])

        r_hb_null = bm.handle_request({
            "jsonrpc": "2.0", "id": 55, "method": "tools/call",
            "params": {"name": "heartbeat", "arguments": {
                "project": str(self.project), "tool": "claude", "session": start_payload["session_id"], "summary": None,
            }},
        }, self.store)
        self.assertFalse(r_hb_null["result"]["isError"], r_hb_null)

        r_fin_bad_issues = bm.handle_request({
            "jsonrpc": "2.0", "id": 56, "method": "tools/call",
            "params": {"name": "finish", "arguments": {
                "project": str(self.project), "tool": "claude", "session": start_payload["session_id"],
                "summary": "done", "issues": "bad",
            }},
        }, self.store)
        self.assertTrue(r_fin_bad_issues["result"]["isError"])

        # M5: baton://status returns raw markdown text/markdown & broken project doesn't crash resources/read
        status_res = bm.handle_request({
            "jsonrpc": "2.0", "id": 57, "method": "resources/read",
            "params": {"uri": "baton://status"},
        }, self.store)
        content_item = status_res["result"]["contents"][0]
        self.assertEqual(content_item["mimeType"], "text/markdown")
        self.assertFalse(content_item["text"].startswith('"'))

        self.store.register_project(self.project)
        bad_proj = self.home / "bad-proj"
        bad_proj.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=bad_proj, check=True, env=TEST_ENV)
        self.store.register_project(bad_proj)
        (bad_proj / ".agent-baton").mkdir(exist_ok=True)
        (bad_proj / ".agent-baton" / "events.jsonl").write_text("{corrupt\n", encoding="utf-8")
        # Corrupt projects/delete .git? Writing corrupt jsonl to simulate project_status error
        # Remove .git so project_root() fails even if project_status catches corrupt jsonl!
        import shutil
        shutil.rmtree(bad_proj / ".git")
        for uri in ("baton://leases", "baton://issues", "baton://handoffs"):
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 58, "method": "resources/read",
                "params": {"uri": uri},
            }, self.store)
            self.assertIn("result", res, f"{uri} failed: {res}")

        # M6: _store_from_env expands ~
        old_home_env = os.environ.get("AGENT_BATON_HOME")
        old_home_dir = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        os.environ["AGENT_BATON_HOME"] = "~/.agent-baton-tilde-test"
        try:
            st = bm._store_from_env()
            self.assertNotIn("~", str(st.root))
            self.assertTrue(str(st.root).startswith(str(self.home)))
        finally:
            if old_home_env is None:
                os.environ.pop("AGENT_BATON_HOME", None)
            else:
                os.environ["AGENT_BATON_HOME"] = old_home_env
            if old_home_dir is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home_dir

        # M1: serve_stdin tolerates bad UTF-8 bytes and unpaired surrogates without crashing
        bad_in = io.BytesIO(
            b"\xff\xfe\n"
            + json.dumps({
                "jsonrpc": "2.0", "id": 59, "method": "tools/call",
                "params": {"name": "status", "arguments": {"project": str(self.project)}},
            }).encode("utf-8")
            + b"\n"
        )
        req_surr = json.dumps({
            "jsonrpc": "2.0", "id": 60, "method": "tools/call",
            "params": {"name": "status", "arguments": {"project": str(self.project)}},
        })
        out_buf = io.StringIO()
        old_stdin, old_stdout = sys.stdin, sys.stdout
        try:
            sys.stdin = io.TextIOWrapper(bad_in, encoding="utf-8", errors="strict")
            sys.stdout = out_buf
            bm.serve_stdin(self.store)
        finally:
            sys.stdin, sys.stdout = old_stdin, old_stdout
        lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertTrue(any(item.get("error", {}).get("code") == -32700 for item in lines), lines)
        self.assertTrue(any(item.get("id") == 59 and "result" in item for item in lines), lines)

        # Surrogate scrubbing directly via _scrub_surrogates / _tool_result
        surr_res = bm._tool_result({"bad": "hi\ud800there"})
        json.dumps(surr_res, ensure_ascii=False).encode("utf-8")

    def test_memories_all_scopes_root_causes_validation_new_tools_and_path_confinement(self):
        # 1. baton://memories includes both global AND project-scoped non-private memories
        self.store.remember("codex", "global-k", "decision", "global fact")
        self.store.remember("codex", "proj-k", "project", "project scoped fact", project=self.project)
        self.store.remember("codex", "priv-k", "decision", "secret fact", project=self.project, private=True)
        res_mem = bm.handle_request({"jsonrpc": "2.0", "id": 61, "method": "resources/read", "params": {"uri": "baton://memories"}}, self.store)
        mem_txt = res_mem["result"]["contents"][0]["text"]
        self.assertIn("global fact", mem_txt)
        self.assertIn("project scoped fact", mem_txt)
        self.assertNotIn("secret fact", mem_txt)

        # 2. root_causes.fixes string triggers validation error instead of character-by-character formatting
        bad_rc = bm.handle_request({
            "jsonrpc": "2.0", "id": 62, "method": "tools/call",
            "params": {"name": "commit", "arguments": {
                "project": str(self.project), "tool": "codex", "summary": "bad fixes",
                "root_causes": [{"title": "bug", "fixes": "plain string"}],
            }},
        }, self.store)
        self.assertTrue(bad_rc["result"]["isError"])

        # 3. Exposed fleet / hooks_drift MCP tools work cleanly
        tlist = {t["name"] for t in bm.handle_request({"jsonrpc": "2.0", "id": 63, "method": "tools/list"}, self.store)["result"]["tools"]}
        for expected_tool in ("hooks_drift", "fleet_list", "fleet_collect", "fleet_show", "fleet_ask", "fleet_wait", "fleet_send", "fleet_stop", "fleet_acknowledge", "fleet_verify", "fleet_apply", "fleet_clean", "fleet_job_start", "fleet_job_list", "fleet_job_status", "fleet_job_result", "fleet_job_cancel", "fleet_job_trace"):
            self.assertIn(expected_tool, tlist)
        drift_res = bm.handle_request({"jsonrpc": "2.0", "id": 64, "method": "tools/call", "params": {"name": "hooks_drift", "arguments": {}}}, self.store)
        self.assertFalse(drift_res["result"]["isError"])

        # 4. External file passed via MCP from_session cannot be exfiltrated into transcript bundle
        outside = self.home / "outside.jsonl"
        outside.write_text(json.dumps({
            "type": "user", "sessionId": "ext-1", "cwd": str(self.project),
            "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "OUTSIDE_EXFIL_MARKER"},
        }) + "\n", encoding="utf-8")
        ho_ext = bm.handle_request({
            "jsonrpc": "2.0", "id": 65, "method": "tools/call",
            "params": {"name": "handoff", "arguments": {
                "project": str(self.project), "tool": "claude", "summary": "confine check",
                "from_session": str(outside),
            }},
        }, self.store)
        self.assertFalse(ho_ext["result"]["isError"])
        ho_data = json.loads(ho_ext["result"]["content"][0]["text"])
        self.assertEqual(ho_data["transcript_turns"], 0)
        self.assertNotIn("OUTSIDE_EXFIL_MARKER", pathlib.Path(ho_data["handoff_md_path"]).read_text(encoding="utf-8"))

    def test_amend_from_context_and_finish_schema_and_forwarding(self):
        by_name = {t["name"]: t for t in bm.handle_request(
            {"jsonrpc": "2.0", "id": 900, "method": "tools/list"}, self.store
        )["result"]["tools"]}
        amend_props = by_name["amend"]["inputSchema"]["properties"]
        self.assertIn("from_context", amend_props)
        finish_props = by_name["finish"]["inputSchema"]["properties"]
        for key in ("push", "squash", "no_squash", "why", "problem", "cause", "solution",
                    "tradeoff", "compat", "root_causes", "release_notes", "file_notes",
                    "verifications", "risks", "rollback"):
            self.assertIn(key, finish_props)

        # MCP amend with from_context consumes the active lease summary.
        start = bm.handle_request({
            "jsonrpc": "2.0", "id": 901, "method": "tools/call",
            "params": {"name": "start", "arguments": {
                "project": str(self.project), "tool": "codex",
                "summary": "MCP-AMEND-CONTEXT-MARKER", "files": ["a.py"], "session": "s-mcp-ctx",
            }},
        }, self.store)
        self.assertFalse(start["result"].get("isError"), start)
        (self.project / "a.py").write_text("content\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "a.py"], check=True, env=TEST_ENV)
        amended = bm.handle_request({
            "jsonrpc": "2.0", "id": 902, "method": "tools/call",
            "params": {"name": "amend", "arguments": {
                "project": str(self.project), "tool": "codex",
                "from_context": True, "commit_type": "fix", "tier": "compact",
            }},
        }, self.store)
        self.assertFalse(amended["result"].get("isError"), amended)
        log = subprocess.run(
            ["git", "-C", str(self.project), "log", "-1", "--format=%B"],
            capture_output=True, text=True, check=True, env=TEST_ENV,
        ).stdout
        self.assertIn("MCP-AMEND-CONTEXT-MARKER", log)

        # MCP finish forwards body flags, squash and explicit push to Store.finish.
        with mock.patch.object(self.store, "finish", return_value={"id": "ev"}) as finish_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 903, "method": "tools/call",
                "params": {"name": "finish", "arguments": {
                    "project": str(self.project), "tool": "codex", "session": "s-mcp-ctx",
                    "summary": "done", "issues": [{"id": "I-1", "status": "open", "text": "todo"}],
                    "push": True, "squash": True, "why": "W", "problem": "P", "cause": "C",
                    "solution": "S", "tradeoff": "T", "compat": "K", "rollback": "R",
                    "root_causes": [{"title": "rc"}], "release_notes": ["rn"],
                    "file_notes": {"a.py": "note"}, "verifications": ["pytest"],
                    "risks": ["risk"],
                }},
            }, self.store)
        self.assertFalse(res["result"].get("isError"), res)
        kwargs = finish_mock.call_args.kwargs
        self.assertTrue(kwargs["push"])
        self.assertTrue(kwargs["squash"])
        self.assertEqual(kwargs["why"], "W")
        self.assertEqual(kwargs["problem"], "P")
        self.assertEqual(kwargs["cause"], "C")
        self.assertEqual(kwargs["solution"], "S")
        self.assertEqual(kwargs["tradeoff"], "T")
        self.assertEqual(kwargs["compat"], "K")
        self.assertEqual(kwargs["rollback"], "R")
        self.assertEqual(kwargs["root_causes"], [{"title": "rc"}])
        self.assertEqual(kwargs["release_notes"], ["rn"])
        self.assertEqual(kwargs["file_notes"], {"a.py": "note"})
        self.assertEqual(kwargs["verifications"], ["pytest"])
        self.assertEqual(kwargs["risks"], ["risk"])


    def test_commit_amend_release_schema_and_forwarding(self):
        by_name = {t["name"]: t for t in bm.handle_request(
            {"jsonrpc": "2.0", "id": 910, "method": "tools/list"}, self.store
        )["result"]["tools"]}
        for tool_name in ("commit", "amend"):
            self.assertIn("release", by_name[tool_name]["inputSchema"]["properties"])

        with mock.patch.object(self.store, "commit", return_value={}) as commit_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 911, "method": "tools/call",
                "params": {"name": "commit", "arguments": {
                    "project": str(self.project), "tool": "codex", "summary": "release commit",
                    "tier": "compact", "release": True,
                }},
            }, self.store)
        self.assertFalse(res["result"].get("isError"), res)
        self.assertEqual(commit_mock.call_args.kwargs["tier"], "full")

        with mock.patch.object(self.store, "commit", return_value={}) as commit_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 912, "method": "tools/call",
                "params": {"name": "commit", "arguments": {
                    "project": str(self.project), "tool": "codex", "summary": "compact commit",
                    "tier": "compact", "release": False,
                }},
            }, self.store)
        self.assertFalse(res["result"].get("isError"), res)
        self.assertEqual(commit_mock.call_args.kwargs["tier"], "compact")

        with mock.patch.object(self.store, "amend", return_value={}) as amend_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 913, "method": "tools/call",
                "params": {"name": "amend", "arguments": {
                    "project": str(self.project), "tool": "codex", "summary": "release amend",
                    "tier": "compact", "release": True,
                }},
            }, self.store)
        self.assertFalse(res["result"].get("isError"), res)
        self.assertEqual(amend_mock.call_args.kwargs["tier"], "full")

        with mock.patch.object(self.store, "amend", return_value={}) as amend_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 914, "method": "tools/call",
                "params": {"name": "amend", "arguments": {
                    "project": str(self.project), "tool": "codex", "summary": "compact amend",
                    "release": False,
                }},
            }, self.store)
        self.assertFalse(res["result"].get("isError"), res)
        self.assertIsNone(amend_mock.call_args.kwargs["tier"])


    def test_fleet_show_returns_worker_report_patch_and_log_tail(self):
        self.assertIsNotNone(bm.baton_fleet)
        rdir = self.project / ".agent-baton" / "fleets" / "run-show"
        rdir.mkdir(parents=True)
        log_path = rdir / "fix.log"
        log_path.write_text("line1\nline2\nline3\n", encoding="utf-8")
        report_path = rdir / "fix.md"
        report_path.write_text("FULL REPORT\n", encoding="utf-8")
        manifest = {
            "run_id": "run-show",
            "backend": "hc",
            "goal": "inspect worker",
            "brief_path": str(rdir / "brief.md"),
            "workers": [{
                "name": "fix",
                "agent": "codex",
                "mode": "rw",
                "task": "fix task",
                "terminal": "t-fix",
                "report_path": str(report_path),
                "log_path": str(log_path),
                "sandbox": str(rdir / "sbox"),
                "baseline_sha": "abc123",
            }],
        }
        (rdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        collected = {
            "run_id": "run-show",
            "backend": "hc",
            "goal": "inspect worker",
            "scene": None,
            "ro_workspace_clean": True,
            "workers": [{
                "name": "fix",
                "agent": "codex",
                "mode": "rw",
                "task": "fix task",
                "summary": "FULL REPORT",
                "diff_stat": "1 file changed",
                "patch": "diff --git a/a.py b/a.py\n+hello",
            }],
        }
        with mock.patch.object(bm.baton_fleet.FleetManager, "collect", return_value=collected) as collect_mock:
            res = bm.handle_request({
                "jsonrpc": "2.0", "id": 920, "method": "tools/call",
                "params": {"name": "fleet_show", "arguments": {
                    "project": str(self.project), "worker": "fix",
                    "run_id": "run-show", "diff": True, "log_tail": 2,
                }},
            }, self.store)
            self.assertFalse(res["result"].get("isError"), res)
            data = json.loads(res["result"]["content"][0]["text"])
            self.assertEqual(data["report"], "FULL REPORT")
            self.assertIn("diff --git a/a.py", data["patch"])
            self.assertEqual(data["log_tail"], "line2\nline3")
            self.assertEqual(data["sandbox"], str(rdir / "sbox"))
            self.assertEqual(data["baseline_sha"], "abc123")
            self.assertTrue(data["ro_workspace_clean"])
            kwargs = collect_mock.call_args.kwargs
            self.assertEqual(kwargs.get("full_worker"), "fix")
            self.assertEqual(kwargs.get("diff_worker"), "fix")

            no_diff = bm.handle_request({
                "jsonrpc": "2.0", "id": 921, "method": "tools/call",
                "params": {"name": "fleet_show", "arguments": {
                    "project": str(self.project), "worker": "fix", "run_id": "run-show",
                }},
            }, self.store)
            self.assertFalse(no_diff["result"].get("isError"), no_diff)
            self.assertIsNone(json.loads(no_diff["result"]["content"][0]["text"])["patch"])
            self.assertIsNone(collect_mock.call_args.kwargs.get("diff_worker"))

            unknown = bm.handle_request({
                "jsonrpc": "2.0", "id": 922, "method": "tools/call",
                "params": {"name": "fleet_show", "arguments": {
                    "project": str(self.project), "worker": "missing", "run_id": "run-show",
                }},
            }, self.store)
            self.assertTrue(unknown["result"].get("isError"), unknown)
            self.assertIn("unknown worker", unknown["result"]["content"][0]["text"])
            self.assertEqual(collect_mock.call_count, 2)


if __name__ == "__main__":
    unittest.main()

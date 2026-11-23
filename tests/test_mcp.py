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
        self.assertIn("status", [tool["name"] for tool in tools["result"]["tools"]])
        self.assertIn("remember", [tool["name"] for tool in tools["result"]["tools"]])
        self.assertEqual(len(resources["result"]["resources"]), 5)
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


if __name__ == "__main__":
    unittest.main()

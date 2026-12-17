"""Tests for native transports, durable fleet jobs, schema/usage/verify gates."""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))

import baton_runtime as br  # noqa: E402
import baton_jobs as bj  # noqa: E402


FAKE_APP_SERVER = r'''#!/usr/bin/env python3
import json, os, sys

if "app-server" not in sys.argv[1:]:
    sys.stderr.write("expected app-server\n")
    sys.exit(2)

state = {"thread": "thr-test-1", "schema": False, "model": "", "effort": ""}

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({"id": mid, "result": {"userAgent": "fake-codex-app-server"}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        state["model"] = params.get("model") or ""
        sandbox_value = params.get("sandbox")
        if os.environ.get("MOCK_APP_WRONG_SANDBOX") == "1":
            sandbox_value = "workspace-write" if sandbox_value != "workspace-write" else "read-only"
        sandbox_wire = {"read-only": {"type": "readOnly", "networkAccess": False},
                        "workspace-write": {"type": "workspaceWrite", "networkAccess": False}}.get(sandbox_value, sandbox_value)
        send({"id": mid, "result": {"thread": {"id": state["thread"]},
            "model": state["model"] or None, "sandbox": sandbox_wire,
            "approvalPolicy": "never", "reasoningEffort": None}})
    elif method == "thread/resume":
        state["thread"] = params.get("threadId") or state["thread"]
        send({"id": mid, "result": {"thread": {"id": state["thread"]},
            "model": params.get("model") or None, "sandbox": params.get("sandbox"),
            "approvalPolicy": "never", "reasoningEffort": None}})
    elif method == "turn/start":
        state["model"] = params.get("model") or ""
        state["effort"] = params.get("effort") or ""
        state["schema"] = params.get("outputSchema") is not None
        turn = {"id": "turn-test-1", "status": "inProgress"}
        send({"id": mid, "result": {"turn": turn}})
        tid = params.get("threadId")
        send({"method": "turn/started", "params": {"threadId": tid, "turn": turn}})
        prompt = ""
        for item in params.get("input") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                prompt += str(item.get("text") or "")
        if os.environ.get("MOCK_APP_FAIL") == "1":
            send({"method": "turn/completed", "params": {"threadId": tid, "turn": {
                "id": "turn-test-1", "status": "failed", "error": {"message": "mock native failure"}}}})
            continue
        if state["schema"]:
            answer = json.dumps({
                "verdict": "approve", "summary": "native schema ok",
                "findings": [], "next_steps": ["verify"],
            })
        else:
            answer = "NATIVE_CODEX_OK|model=%s|effort=%s|schema=%s|prompt=%s" % (
                state["model"], state["effort"], state["schema"], prompt[:120].replace("\n", " "))
        send({"method": "item/completed", "params": {"threadId": tid, "item": {
            "type": "agentMessage", "phase": "final_answer", "text": answer}}})
        send({"method": "item/completed", "params": {"threadId": tid, "item": {
            "type": "commandExecution", "command": "pytest -q", "exitCode": 0}}})
        send({"method": "item/completed", "params": {"threadId": tid, "item": {
            "type": "fileChange", "changes": [{"path": "a.py"}]}}})
        send({"method": "turn/completed", "params": {"threadId": tid, "turn": {
            "id": "turn-test-1", "status": "completed",
            "usage": {"input_tokens": 10, "output_tokens": 20, "cached_input_tokens": 5}}}})
    elif method == "turn/interrupt":
        send({"id": mid, "result": {}})
    else:
        if mid is not None:
            send({"id": mid, "result": {}})
'''


FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if "models" in args:
    print("{}")
    sys.exit(0)
if os.environ.get("MOCK_AGY_MODE") == "quota":
    sys.stderr.write('AGY_SIGNAL {"status":"QUOTA_EXHAUSTED","reason":"quota exhausted","model":"fake-agy","retry":"--continue"}\n')
    sys.exit(10)
schema = args[args.index("--json-schema") + 1] if "--json-schema" in args else None
model = args[args.index("--model") + 1] if "--model" in args else ""
effort = args[args.index("--effort") + 1] if "--effort" in args else ""
conversation = args[args.index("--conversation") + 1] if "--conversation" in args else "conv-1"
if schema:
    data = {"conversation_id": conversation, "response": "", "structured_output": {"ok": True, "schema": True}}
else:
    data = {"conversation_id": conversation,
            "response": "AGY_REPLY_OK|model=%s|effort=%s|conversation=%s" % (model, effort, conversation)}
sys.stderr.write('AGY_USAGE {"input":12,"output":34,"cache_read":5,"model":"Gemini 4 Hydrogen (High)","duration_ms":120,"conversation_id":"%s"}\n' % conversation)
print(json.dumps(data))
'''


FAKE_CODEX_CLI = r'''#!/usr/bin/env python3
import os, pathlib, sys, time

args = sys.argv[1:]
prompt = sys.stdin.read()
if os.environ.get("MOCK_SLOW"):
    time.sleep(float(os.environ["MOCK_SLOW"]))
if os.environ.get("MOCK_MODE") == "quota":
    sys.stderr.write("Error: rate limit 429 too many requests\n")
    sys.exit(1)
if os.environ.get("MOCK_MUTATE_TEST"):
    p = pathlib.Path("tests/test_keep.py")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("changed = True\n", encoding="utf-8")
if os.environ.get("MOCK_FIXUP_MARKER") and "验证失败" in prompt:
    pathlib.Path(os.environ["MOCK_FIXUP_MARKER"]).write_text("fixed\n", encoding="utf-8")
sandbox = "read-only"
if "sandbox_mode=\"workspace-write\"" in " ".join(args):
    sandbox = "workspace-write"
model = ""
effort = ""
for i, arg in enumerate(args):
    if arg == "-c" and i + 1 < len(args):
        val = args[i + 1]
        if val.startswith("model="):
            model = val.split("=", 1)[1].strip('"')
        elif val.startswith("model_reasoning_effort="):
            effort = val.split("=", 1)[1].strip('"')
sys.stderr.write(f"session id: sess-cli\nsandbox: {sandbox}\nmodel: {model}\nreasoning effort: {effort}\n")
if "return_marker_A" in prompt:
    answer = "UPSTREAM_ANSWER_A"
elif "need_upstream" in prompt and "UPSTREAM_ANSWER_A" in prompt:
    answer = "DOWNSTREAM_SAW_UPSTREAM"
elif os.environ.get("MOCK_FIXUP_MARKER"):
    answer = "FIXED_ON_ATTEMPT" if "验证失败" in prompt else "INITIAL_ATTEMPT"
elif os.environ.get("MOCK_JSON_ANSWER"):
    answer = os.environ["MOCK_JSON_ANSWER"]
else:
    answer = "CLI_OK|prompt_has_dep=" + str("UPSTREAM_ANSWER_A" in prompt).lower()
out_file = args[args.index("-o") + 1] if "-o" in args else None
if out_file:
    pathlib.Path(out_file).write_text(answer, encoding="utf-8")
else:
    print(answer)
'''


class RuntimeUnitTests(unittest.TestCase):
    def test_classify_failure_and_usage_and_schema(self):
        signal = 'AGY_SIGNAL {"status":"QUOTA_EXHAUSTED","reason":"quota exhausted","model":"m","retry":"--continue"}'
        fail = br.classify_failure("", rc=10, kind="agy", stderr_text=signal)
        self.assertEqual(fail["error_class"], "quota")
        self.assertTrue(fail["retryable"])
        self.assertEqual(fail["retry_after_seconds"], 300)
        usage = br.extract_usage_from_text('AGY_USAGE {"input":12,"output":34,"cache_read":5,"model":"m","duration_ms":9,"conversation_id":"c"}')
        self.assertEqual(usage["input_tokens"], 12)
        self.assertEqual(usage["output_tokens"], 34)
        self.assertEqual(usage["cache_read_tokens"], 5)
        self.assertEqual(usage["total_tokens"], 51)
        schema = {
            "type": "object", "additionalProperties": False,
            "required": ["verdict", "findings"],
            "properties": {
                "verdict": {"type": "string", "enum": ["approve", "needs-attention"]},
                "findings": {"type": "array", "items": {"type": "object"}},
            },
        }
        good = br.parse_structured_output('{"verdict":"approve","findings":[]}', schema)
        self.assertIsNone(good["parse_error"])
        self.assertEqual(good["schema_errors"], [])
        bad = br.parse_structured_output('{"verdict":"maybe","findings":[]}', schema)
        self.assertTrue(bad["schema_errors"])
        fenced = br.parse_structured_output('```json\n{"verdict":"approve","findings":[]}\n```', schema)
        self.assertEqual(fenced["schema_errors"], [])


class NativeTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-runtime-native-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Tester")
        (self.repo / "a.py").write_text("x=1\n", encoding="utf-8")
        self._git("add", "a.py")
        self._git("commit", "-qm", "init")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.codex_native = self._script("codex-native", FAKE_APP_SERVER)
        self.agy_native = self._script("agy-native", FAKE_AGY)
        self.codex_cli = self._script("fake-cli-codex", FAKE_CODEX_CLI)
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_CAST_CONFIG=str(self.home / "cast.json"),
            BATON_SCENES_DIR=str(self.home / "scenes"),
            BATON_JOBS_DIR=str(self.home / "jobs"),
            BATON_CAST_RETRY_COOLDOWN="0",
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
        (self.home / "scenes").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args], env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull), check=True, capture_output=True, text=True)

    def _script(self, name: str, content: str) -> pathlib.Path:
        p = self.bin / name
        p.write_text(content, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    def _cli(self, *args: str, extra_env: dict | None = None, timeout: float = 30.0) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env, capture_output=True, text=True, timeout=timeout)

    def _wait_job(self, job_id: str, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        last = {}
        while time.time() < deadline:
            proc = self._cli("fleet", "job", "status", job_id, "--json")
            if proc.returncode == 0:
                last = json.loads(proc.stdout)
                if last.get("status") in ("completed", "failed", "cancelled"):
                    return last
            time.sleep(0.15)
        self.fail(f"job {job_id} did not settle: {last}")

    def test_codex_native_transport_with_schema_usage_and_trace(self):
        r = self._cli("fleet", "member", "codex-native", "codex", "--transport", "native", "--", str(self.codex_native))
        self.assertEqual(r.returncode, 0, r.stderr)
        schema_path = self.home / "schema.json"
        schema = {
            "type": "object", "additionalProperties": False,
            "required": ["verdict", "summary", "findings", "next_steps"],
            "properties": {
                "verdict": {"type": "string", "enum": ["approve", "needs-attention"]},
                "summary": {"type": "string"},
                "findings": {"type": "array"},
                "next_steps": {"type": "array"},
            },
        }
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        proc = self._cli("fleet", "ask", "check it", "--to", "codex-native", "--model", "gpt-5.4",
                         "--effort", "high", "--output-schema", str(schema_path), "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["transport"], "native")
        self.assertEqual(data["thread_id"], "thr-test-1")
        self.assertEqual(data["session"], "codex-native:thr-test-1")
        self.assertEqual(data["structured_output"]["verdict"], "approve")
        self.assertEqual(data["usage"]["input_tokens"], 10)
        self.assertEqual(data["usage"]["output_tokens"], 20)
        self.assertIn("pytest -q", [e["command"] for e in data["command_events"]])
        self.assertIn("a.py", data["touched_files"])
        self.assertTrue(any(e.get("type") == "turn_completed" for e in data["events"]))
        job_id = data["job_id"]
        self.assertTrue(job_id)
        trace = self._cli("fleet", "job", "trace", job_id, "--json")
        self.assertEqual(trace.returncode, 0, trace.stderr)
        self.assertTrue(json.loads(trace.stdout)["events"])

    def test_agy_native_transport_usage_schema_and_failure(self):
        r = self._cli("fleet", "member", "agy-native", "agy", "--transport", "native", "--", str(self.agy_native))
        self.assertEqual(r.returncode, 0, r.stderr)
        schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}, "schema": {"type": "boolean"}}}
        proc = self._cli("fleet", "ask", "hello agy", "--to", "agy-native", "--model", "m-1", "--effort", "high",
                         "--output-schema", json.dumps(schema), "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["transport"], "native")
        self.assertEqual(data["session"], "agy-native:conv-1")
        self.assertTrue(data["structured_output"]["ok"])
        self.assertEqual(data["usage"]["input_tokens"], 12)
        self.assertEqual(data["usage"]["output_tokens"], 34)
        self.assertEqual(data["usage"]["model"], "Gemini 4 Hydrogen (High)")

        fail_proc = self._cli("fleet", "ask", "fail", "--to", "agy-native", "--json", extra_env={"MOCK_AGY_MODE": "quota"})
        self.assertEqual(fail_proc.returncode, 2)
        # failed foreground calls are recorded with the normalized failure class
        jobs = self._cli("fleet", "job", "list", "--json")
        self.assertEqual(jobs.returncode, 0, jobs.stderr)
        rows = json.loads(jobs.stdout)
        failed = [x for x in rows if x.get("status") == "failed"]
        self.assertTrue(failed)
        self.assertEqual(failed[0]["failure"]["error_class"], "quota")

    def test_jobs_background_dependency_cancel_and_failure(self):
        reg = self._cli("fleet", "member", "cli-bot", "codex", "--transport", "cli", "--", str(self.codex_cli))
        self.assertEqual(reg.returncode, 0, reg.stderr)

        # background job + result + trace
        start = self._cli("fleet", "job", "start", "return_marker_A", "--to", "cli-bot", "--json")
        self.assertEqual(start.returncode, 0, start.stderr)
        job_a = json.loads(start.stdout)["id"]
        meta_a = self._wait_job(job_a)
        self.assertEqual(meta_a["status"], "completed")
        res_a = self._cli("fleet", "job", "result", job_a, "--json")
        self.assertEqual(res_a.returncode, 0, res_a.stderr)
        payload_a = json.loads(res_a.stdout)["result"]
        self.assertEqual(payload_a["answer"], "UPSTREAM_ANSWER_A")

        # dependency/artifact passing
        start_b = self._cli("fleet", "job", "start", "need_upstream", "--to", "cli-bot", "--depends-on", job_a, "--json")
        self.assertEqual(start_b.returncode, 0, start_b.stderr)
        job_b = json.loads(start_b.stdout)["id"]
        meta_b = self._wait_job(job_b)
        self.assertEqual(meta_b["status"], "completed", meta_b)
        res_b = json.loads(self._cli("fleet", "job", "result", job_b, "--json").stdout)["result"]
        self.assertEqual(res_b["answer"], "DOWNSTREAM_SAW_UPSTREAM")
        self.assertEqual(res_b["depends_on"], [job_a])
        self.assertEqual(res_b["upstream_results"][0]["job_id"], job_a)

        # cancel a slow job
        start_slow = self._cli("fleet", "job", "start", "slow", "--to", "cli-bot", "--json", extra_env={"MOCK_SLOW": "20"})
        self.assertEqual(start_slow.returncode, 0, start_slow.stderr)
        slow_id = json.loads(start_slow.stdout)["id"]
        time.sleep(0.4)
        cancel = self._cli("fleet", "job", "cancel", slow_id, "--json")
        self.assertEqual(cancel.returncode, 0, cancel.stderr)
        cancel_data = json.loads(cancel.stdout)
        self.assertEqual(cancel_data["job"]["status"], "cancelled")
        self.assertTrue(cancel_data["already_terminal"] or cancel_data["job"]["status"] == "cancelled")

        # failure classification for quota CLI failure
        start_fail = self._cli("fleet", "job", "start", "fail please", "--to", "cli-bot", "--json", extra_env={"MOCK_MODE": "quota"})
        self.assertEqual(start_fail.returncode, 0, start_fail.stderr)
        fail_id = json.loads(start_fail.stdout)["id"]
        fail_meta = self._wait_job(fail_id)
        self.assertEqual(fail_meta["status"], "failed")
        self.assertEqual(fail_meta["failure"]["error_class"], "rate_limit")

        # foreground ask is recorded too
        fg = self._cli("fleet", "ask", "hello", "--to", "cli-bot", "--json")
        self.assertEqual(fg.returncode, 0, fg.stdout + fg.stderr)
        fg_data = json.loads(fg.stdout)
        self.assertTrue(fg_data.get("job_id"))
        self.assertEqual(self._wait_job(fg_data["job_id"])["status"], "completed")

    def test_stale_job_reconciliation_and_native_config_guard(self):
        from unittest import mock
        r = self._cli("fleet", "member", "codex-native", "codex", "--transport", "native", "--", str(self.codex_native))
        self.assertEqual(r.returncode, 0, r.stderr)
        proc = self._cli("fleet", "ask", "check", "--to", "codex-native", "--json",
                         extra_env={"MOCK_APP_WRONG_SANDBOX": "1"})
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["guard_triggered"])
        self.assertTrue(any("sandbox" in p for p in data["guard_problems"]), data["guard_problems"])

        request = {"project": str(self.repo), "task": "stale", "scene_id": "ask", "to": "cli-bot"}
        with mock.patch.dict(os.environ, self.env):
            meta = bj.create_job(self.repo, request, foreground=False)
            bj._update_meta(meta["id"], lambda m: {**m, "status": "running", "phase": "running",
                                                   "pid": 999999, "pid_start": "dead"})
            stale = bj.get_job(meta["id"])
            self.assertEqual(stale["status"], "failed")
            self.assertIn("exited before recording result", stale["summary"])

    def test_write_scene_fixup_loop(self):
        reg = self._cli("fleet", "member", "cli-bot", "codex", "--transport", "cli", "--", str(self.codex_cli))
        self.assertEqual(reg.returncode, 0, reg.stderr)
        no_fix = self._cli("fleet", "ask", "implement it", "--scene", "implement", "--to", "cli-bot",
                           "--verify", "test -f marker.txt", "--fixups", "0", "--json",
                           extra_env={"MOCK_FIXUP_MARKER": "marker.txt"})
        self.assertEqual(no_fix.returncode, 3, no_fix.stdout + no_fix.stderr)
        fixed = self._cli("fleet", "ask", "implement it", "--scene", "implement", "--to", "cli-bot",
                          "--verify", "test -f marker.txt", "--fixups", "1", "--json",
                          extra_env={"MOCK_FIXUP_MARKER": "marker.txt"})
        self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
        data = json.loads(fixed.stdout)
        self.assertEqual(data["answer"], "FIXED_ON_ATTEMPT")
        self.assertTrue(data["verification"]["passed"])
        self.assertEqual(data["verification"]["attempts"], 2)
        self.assertEqual(data["verification"]["fixups_used"], 1)

    def test_schema_and_verify_tamper_gates(self):
        reg = self._cli("fleet", "member", "cli-bot", "codex", "--transport", "cli", "--", str(self.codex_cli))
        self.assertEqual(reg.returncode, 0, reg.stderr)
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "test_keep.py").write_text("assert True\n", encoding="utf-8")
        self._git("add", "tests/test_keep.py")
        self._git("commit", "-qm", "add test")

        # output schema failure marks guard and exit 3
        schema = json.dumps({"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}})
        bad = self._cli("fleet", "ask", "bad json", "--scene", "ask", "--to", "cli-bot",
                        "--output-schema", schema, "--json", extra_env={"MOCK_JSON_ANSWER": "not json"})
        self.assertEqual(bad.returncode, 3, bad.stdout + bad.stderr)
        bad_data = json.loads(bad.stdout)
        self.assertTrue(bad_data["guard_triggered"])
        self.assertTrue(bad_data["schema_errors"] or bad_data["parse_error"])
        self.assertEqual(bad_data["job_id"], bad_data["job_id"])

        good = self._cli("fleet", "ask", "good json", "--scene", "ask", "--to", "cli-bot",
                         "--output-schema", schema, "--json", extra_env={"MOCK_JSON_ANSWER": '{"ok":true}'})
        self.assertEqual(good.returncode, 0, good.stdout + good.stderr)
        self.assertEqual(json.loads(good.stdout)["structured_output"], {"ok": True})

        # verify command success
        okv = self._cli("fleet", "ask", "implement it", "--scene", "implement", "--to", "cli-bot",
                        "--verify", "true", "--tests", "tests/test_keep.py", "--json", extra_env={"MOCK_MUTATE_TEST": ""})
        self.assertEqual(okv.returncode, 0, okv.stdout + okv.stderr)
        ver = json.loads(okv.stdout)["verification"]
        self.assertTrue(ver["passed"])
        self.assertEqual(ver["tests_modified"], [])

        # failing verify command blocks
        failv = self._cli("fleet", "ask", "implement it", "--scene", "implement", "--to", "cli-bot",
                          "--verify", "false", "--json")
        self.assertEqual(failv.returncode, 3, failv.stdout + failv.stderr)
        fdata = json.loads(failv.stdout)
        self.assertTrue(fdata["guard_triggered"])
        self.assertFalse(fdata["verification"]["passed"])

        # protected test modification blocks even if verify command passes
        tamper = self._cli("fleet", "ask", "implement it", "--scene", "implement", "--to", "cli-bot",
                           "--verify", "true", "--tests", "tests/test_keep.py", "--json",
                           extra_env={"MOCK_MUTATE_TEST": "1"})
        self.assertEqual(tamper.returncode, 3, tamper.stdout + tamper.stderr)
        tdata = json.loads(tamper.stdout)
        self.assertEqual(tdata["verification"]["tests_modified"], ["tests/test_keep.py"])


class HostGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-host-gates-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.stop_script = ROOT / "template" / "skills" / "baton-fleet" / "stop_review_gate.py"
        self.guard_script = ROOT / "template" / "skills" / "baton-fleet" / "delegate_bash_guard.py"

    def tearDown(self):
        self.tmp.cleanup()

    def _stop_baton(self) -> pathlib.Path:
        p = self.bin / "fake-baton"
        p.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "mode = os.environ.get('MOCK_STOP_MODE', 'allow')\n"
            "if mode == 'fail': sys.exit(3)\n"
            "if mode == 'block': print(json.dumps({'answer': 'BLOCK: tests failing'}))\n"
            "else: print(json.dumps({'answer': 'ALLOW: reviewed'}))\n",
            encoding="utf-8",
        )
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    def _stop(self, config: dict, message: str, env: dict | None = None) -> subprocess.CompletedProcess:
        cfg = self.home / "stop-gate.json"
        cfg.write_text(json.dumps(config), encoding="utf-8")
        full_env = dict(os.environ, BATON_STOP_REVIEW_CONFIG=str(cfg), HOME=str(self.home))
        if env:
            full_env.update(env)
        payload = {"hook_event_name": "Stop", "cwd": str(self.home), "last_assistant_message": message}
        return subprocess.run(
            [sys.executable, str(self.stop_script)], input=json.dumps(payload),
            capture_output=True, text=True, env=full_env, timeout=15,
        )

    def _guard(self, command: str, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd or self.home)}
        return subprocess.run(
            [sys.executable, str(self.guard_script)], input=json.dumps(payload),
            capture_output=True, text=True, timeout=10,
        )

    def test_stop_review_gate_allow_block_and_fail_closed(self):
        fake = self._stop_baton()
        cfg = {"enabled": True, "baton_bin": str(fake), "timeout_seconds": 5}
        allow = self._stop(cfg, "previous response")
        self.assertEqual(allow.returncode, 0, allow.stderr)
        self.assertEqual(allow.stdout.strip(), "")
        blocked = self._stop(cfg, "SECRET_MESSAGE_MARKER previous response", {"MOCK_STOP_MODE": "block"})
        self.assertEqual(blocked.returncode, 0, blocked.stderr)
        decision = json.loads(blocked.stdout)
        self.assertEqual(decision["decision"], "block")
        self.assertNotIn("SECRET_MESSAGE_MARKER", json.dumps(decision))
        failed = self._stop(cfg, "previous response", {"MOCK_STOP_MODE": "fail"})
        self.assertEqual(failed.returncode, 0, failed.stderr)
        self.assertEqual(json.loads(failed.stdout)["decision"], "block")
        disabled = self._stop({"enabled": False, "baton_bin": str(fake)}, "previous response", {"MOCK_STOP_MODE": "block"})
        self.assertEqual(disabled.returncode, 0)
        self.assertEqual(disabled.stdout.strip(), "")

    def test_delegate_bash_guard_allowlist_and_injection_rejections(self):
        self.assertEqual(self._guard('baton fleet ask "check this" --to codex --json').returncode, 0)
        self.assertEqual(self._guard('baton fleet ask "check" --me caller --tests tests/test_keep.py --json').returncode, 0)
        self.assertEqual(self._guard('baton fleet ask "check" --background --json').returncode, 0)
        self.assertEqual(self._guard('baton fleet job start "implement" --to codex --tests tests/test_keep.py --json').returncode, 0)
        rejected = [
            'baton fleet dispatch --goal x --worker "w:codex:ro:task"',
            'baton fleet ask "x" --verify "rm -rf /"',
            'baton fleet ask "x" --allow-nested',
            'baton fleet ask "x" | tee /tmp/out',
            'baton fleet ask "x"; rm -rf /',
            'python3 bin/baton fleet ask "x"',
            'baton fleet ask "x" --project /tmp/outside',
            'baton fleet ask "x" --output-schema /etc/passwd',
            'baton fleet job start "x" --depends-on other-job',
            'baton fleet ask "x" --reason ignored',
            'baton fleet ask "x" --followup',
            'baton fleet ask "x" --wait',
            'baton fleet ask "$(cat /etc/passwd)"',
            'baton fleet ask `id`',
            'cd /tmp && baton fleet ask "x"',
        ]
        for command in rejected:
            with self.subTest(command=command):
                proc = self._guard(command)
                self.assertEqual(proc.returncode, 2, (command, proc.stdout, proc.stderr))
                self.assertIn("[baton-delegate]", proc.stderr)


if __name__ == "__main__":
    unittest.main()


class FleetVerifyGateTests(unittest.TestCase):
    def test_verify_worker_and_apply_refuses_failed_gate(self):
        from unittest import mock
        import baton_core as hc
        import baton_fleet as bf

        with tempfile.TemporaryDirectory(prefix="baton-fleet-verify-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            repo.mkdir()
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
            def git(*a):
                subprocess.run(["git", "-C", str(repo), *a], env=env, check=True, capture_output=True, text=True)
            git("init", "-q"); git("config", "user.email", "t@t.t"); git("config", "user.name", "T")
            (repo / "a.py").write_text("x=1\n", encoding="utf-8")
            git("add", "a.py"); git("commit", "-qm", "init")
            store = hc.Store(home / ".agent-baton")
            store.register_project(repo)
            fm = bf.FleetManager(store)
            sandbox = repo / ".agent-baton" / "fleets" / "run-v" / "sandboxes" / "fix"
            (sandbox / "tests").mkdir(parents=True)
            (sandbox / "tests" / "test_keep.py").write_text("assert True\n", encoding="utf-8")
            manifest = {
                "run_id": "run-v", "is_git": True, "backend": "hc", "status": "running",
                "workers": [{"name": "fix", "agent": "codex", "mode": "rw",
                             "sandbox": str(sandbox), "baseline_sha": "0" * 40}],
            }
            fm.save_manifest(repo, manifest, is_git=True)

            class FakeBackend:
                name = "hc"
                def inspect_worker(self, _w):
                    return {"settled": True, "working": False, "delivery_failed": False, "live_status": "done"}

            with mock.patch.object(bf.FleetManager, "_backend_for_manifest", staticmethod(lambda _m: FakeBackend())):
                ok = fm.verify_worker(repo, "fix", run_id="run-v", verify_cmd="true",
                                      protected_tests=["tests/test_keep.py"])
                self.assertTrue(ok["passed"], ok)
                bad = fm.verify_worker(repo, "fix", run_id="run-v", verify_cmd="false")
                self.assertFalse(bad["passed"], bad)
                with self.assertRaises(RuntimeError) as ctx:
                    fm.apply_worker(repo, "fix", run_id="run-v")
                self.assertIn("verification gate failed", str(ctx.exception))
                tamper = fm.verify_worker(
                    repo, "fix", run_id="run-v",
                    verify_cmd="printf 'changed\\n' > tests/test_keep.py",
                    protected_tests=["tests/test_keep.py"],
                )
                self.assertFalse(tamper["passed"], tamper)
                self.assertEqual(tamper["tests_modified"], ["tests/test_keep.py"])


class HookAndMcpSurfaceTests(unittest.TestCase):
    def test_policy_hook_session_start_and_nudge_never_echoes_prompt(self):
        script = ROOT / "template" / "skills" / "baton-fleet" / "fleet_policy_hook.py"
        p1 = subprocess.run([sys.executable, str(script), "session-start"], capture_output=True, text=True)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("baton-fleet policy", json.loads(p1.stdout)["hookSpecificOutput"]["additionalContext"])
        secret_marker = "SECRET_USER_PROMPT_MARKER"
        payload = json.dumps({"prompt": f"please migrate all files {secret_marker}"})
        p2 = subprocess.run([sys.executable, str(script), "user-prompt"], input=payload, capture_output=True, text=True)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertNotIn(secret_marker, p2.stdout)
        self.assertIn("baton-fleet policy", json.loads(p2.stdout)["hookSpecificOutput"]["additionalContext"])
        p3 = subprocess.run([sys.executable, str(script), "user-prompt"], input=json.dumps({"prompt": "hello"}),
                            capture_output=True, text=True)
        self.assertEqual(p3.stdout.strip(), "")

    def test_mcp_job_tools_start_status_result_and_trace(self):
        from unittest import mock
        import baton_core as hc
        import baton_mcp as bm

        with tempfile.TemporaryDirectory(prefix="baton-mcp-jobs-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            repo.mkdir()
            env_git = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env_git, check=True)
            fake = home / "fake-cli-codex"
            fake.write_text(FAKE_CODEX_CLI, encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            store = hc.Store(home / ".agent-baton")
            env = {
                "HOME": str(home), "AGENT_BATON_HOME": str(home / ".agent-baton"),
                "BATON_CAST_CONFIG": str(home / "cast.json"), "BATON_SCENES_DIR": str(home / "scenes"),
                "BATON_JOBS_DIR": str(home / "jobs"), "BATON_CAST_RETRY_COOLDOWN": "0", "BATON_TEST": "1",
            }
            (home / "scenes").mkdir()
            with mock.patch.dict(os.environ, env):
                reg = subprocess.run(
                    [str(CLI), "fleet", "member", "cli-bot", "codex", "--transport", "cli", "--", str(fake)],
                    cwd=repo, env=dict(os.environ, **env), capture_output=True, text=True,
                )
                self.assertEqual(reg.returncode, 0, reg.stderr)
                tools = bm.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, store)
                names = {t["name"] for t in tools["result"]["tools"]}
                for name in ("fleet_job_start", "fleet_job_list", "fleet_job_status", "fleet_job_result", "fleet_job_cancel", "fleet_job_trace"):
                    self.assertIn(name, names)
                started = bm.handle_request({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "fleet_job_start", "arguments": {
                        "project": str(repo), "task": "return_marker_A", "member": "cli-bot", "transport": "cli"}},
                }, store)
                self.assertFalse(started["result"].get("isError"), started)
                meta = json.loads(started["result"]["content"][0]["text"])
                jid = meta["id"]
                deadline = time.time() + 10
                status = {}
                while time.time() < deadline:
                    res = bm.handle_request({
                        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "fleet_job_status", "arguments": {"job_id": jid}},
                    }, store)
                    status = json.loads(res["result"]["content"][0]["text"])
                    if status.get("status") in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.15)
                self.assertEqual(status.get("status"), "completed", status)
                result = bm.handle_request({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "fleet_job_result", "arguments": {"job_id": jid}},
                }, store)
                payload = json.loads(result["result"]["content"][0]["text"])
                self.assertEqual(payload["result"]["answer"], "UPSTREAM_ANSWER_A")
                trace = bm.handle_request({
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "fleet_job_trace", "arguments": {"job_id": jid}},
                }, store)
                self.assertTrue(json.loads(trace["result"]["content"][0]["text"])["events"])

                # MCP-started dependent job must keep depends_on in its result metadata
                started_b = bm.handle_request({
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "fleet_job_start", "arguments": {
                        "project": str(repo), "task": "need_upstream", "member": "cli-bot",
                        "transport": "cli", "depends_on": [jid]}},
                }, store)
                self.assertFalse(started_b["result"].get("isError"), started_b)
                jid_b = json.loads(started_b["result"]["content"][0]["text"])["id"]
                deadline = time.time() + 10
                status_b = {}
                while time.time() < deadline:
                    res_b = bm.handle_request({
                        "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                        "params": {"name": "fleet_job_status", "arguments": {"job_id": jid_b}},
                    }, store)
                    status_b = json.loads(res_b["result"]["content"][0]["text"])
                    if status_b.get("status") in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.15)
                self.assertEqual(status_b.get("status"), "completed", status_b)
                result_b = bm.handle_request({
                    "jsonrpc": "2.0", "id": 8, "method": "tools/call",
                    "params": {"name": "fleet_job_result", "arguments": {"job_id": jid_b}},
                }, store)
                payload_b = json.loads(result_b["result"]["content"][0]["text"])
                self.assertEqual(payload_b["result"]["answer"], "DOWNSTREAM_SAW_UPSTREAM")
                self.assertEqual(payload_b["result"]["depends_on"], [jid])
                self.assertEqual(payload_b["result"]["upstream_results"][0]["job_id"], jid)


class TrustPromptTests(unittest.TestCase):
    def test_codex_hook_trust_prompt_is_detected(self):
        import baton_fleet as bf
        screen = (
            "  ⚠ 10 hooks need review before they can run.\n\n"
            "  Event                 Installed   Active      Review      Description\n"
            "  PreToolUse            5           4           1           Before a tool executes\n"
            "  ↓\n\n"
            "  t trust all · enter review · esc close\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(screen), ["t"])
        self.assertTrue(bf._has_blocking_dialog(screen))
        menu = (
            "Hooks need review\n  10 hooks are new or changed.\n"
            "  Hooks can run outside the sandbox after you trust them.\n\n"
            "› 1. Review hooks\n  2. Trust all and continue\n"
            "  3. Continue without trusting (hooks won't run)\n\n"
            "  enter confirm · esc skip\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(menu), ["down", "enter"])
        # A live prompt after the wording must not be mistaken for the dialog.
        self.assertIsNone(bf.detect_folder_trust_keys("we discussed trust all in a report\n> ready for a task"))

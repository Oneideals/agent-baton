"""Regression tests verifying all 10 findings from the fleet/runtime code review."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "template" / "skills" / "baton-fleet"
sys.path.insert(0, str(ROOT / "lib"))

import baton_cast as bc  # noqa: E402
import baton_core as hc  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_jobs as bj  # noqa: E402
import baton_runtime as br  # noqa: E402


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SKILL_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


delegate_guard = _load_script("delegate_bash_guard")
display_route = _load_script("fleet_display_route")
display_installer = _load_script("install_display_hooks")
stop_gate = _load_script("stop_review_gate")


def _pid_alive_raw(pid: int) -> bool:
    try:
        os.waitpid(pid, os.WNOHANG)
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class DelegateGuardExpansionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-guard-exp-")
        self.addCleanup(self.tmp.cleanup)
        self.cwd = pathlib.Path(self.tmp.name).resolve()

    def _run_guard(self, command: str) -> subprocess.CompletedProcess:
        payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.cwd)}
        return subprocess.run(
            [sys.executable, str(SKILL_DIR / "delegate_bash_guard.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_rejects_bash_expansions_and_allows_safe_literals(self):
        rejected = [
            'baton fleet ask {--verify,pytest,} "task"',
            'baton fleet ask --to=codex{,--verify} "task"',
            'baton fleet ask --{allow-nested,json} "task"',
            "baton fleet ask $'--verify' 'task'",
            "baton fleet ask $'\\x2d\\x2dallow-nested' 'task'",
            'baton fleet ask $"--verify" "task"',
            'baton fleet ask $FLAG "task"',
            'baton fleet ask ${FLAG} "task"',
            'baton fleet ask "$FLAG" "task"',
            'baton fleet ask "${FLAG}" "task"',
            'baton fleet ask "hello $SECRET" --to codex',
            'baton fleet ask * "task"',
            'baton fleet ask [--]verify "task"',
            'baton fleet ask ?--verify "task"',
            'baton fleet ask "task" --project --verify',
            'baton fleet ask "task" --to --',
        ]
        for cmd in rejected:
            with self.subTest(cmd=cmd):
                res = self._run_guard(cmd)
                self.assertEqual(res.returncode, 2, (cmd, res.stdout, res.stderr))
                self.assertIn("[baton-delegate]", res.stderr)

        allowed = [
            "baton fleet ask '$VAR {not_brace}' --to codex --json",
            'baton fleet ask "cost is \\$5" --to codex --json',
            'baton fleet ask "check" --output-schema \'{"type":"object","properties":{"ok":{"type":"boolean"}}}\' --json',
            'baton fleet job start "implement" --output-schema "{\\"type\\":\\"object\\"}" --json',
        ]
        for cmd in allowed:
            with self.subTest(cmd=cmd):
                res = self._run_guard(cmd)
                self.assertEqual(res.returncode, 0, (cmd, res.stdout, res.stderr))


class ExecFalseEnforcementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-exec-false-")
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@t.t"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "T"], env=git_env, check=True)
        (self.repo / "a.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "a.py"], env=git_env, check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "init"], env=git_env, check=True)
        self.bin_dir = self.home / "bin"
        self.bin_dir.mkdir()
        self.env_patch = {
            "HOME": str(self.home),
            "AGENT_BATON_HOME": str(self.home / ".agent-baton"),
            "BATON_CAST_CONFIG": str(self.home / "cast.json"),
            "BATON_SCENES_DIR": str(self.home / "scenes"),
            "BATON_JOBS_DIR": str(self.home / "jobs"),
            "BATON_CAST_RETRY_COOLDOWN": "0",
            "BATON_TEST": "1",
        }
        (self.home / "scenes").mkdir()

    def _script(self, name: str, body: str) -> pathlib.Path:
        p = self.bin_dir / name
        p.write_text(body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    def test_codex_cli_and_native_mechanically_enforce_exec_false(self):
        argv_log = self.home / "codex_cli_argv.json"
        codex_cli = self._script(
            "fake-codex-cli",
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "args = sys.argv[1:]\n"
            "out = args[args.index('-o') + 1]\n"
            "sys.stderr.write('session id: s1\\nsandbox: read-only\\n')\n"
            "pathlib.Path(out).write_text('OK', encoding='utf-8')\n",
        )
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log_f:
            res_cli = bc.call_codex(
                {"cmd": [str(codex_cli)]},
                model="", effort="", folder=self.repo, prompt="review",
                write=False, exec_allowed=False, resume=None,
                env=dict(os.environ), log=log_f, deadline=time.time() + 10,
            )
        self.assertEqual(res_cli["answer"], "OK")
        argv = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertIn("features.shell_tool=false", argv)
        self.assertIn("features.unified_exec=false", argv)

        # Native app-server: verify approvalPolicy != never, server command approval request is declined,
        # and rogue commandExecution completion triggers guard failure.
        app_log = self.home / "app_req.json"
        fake_app = self._script(
            "fake-app-exec",
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "def send(obj): sys.stdout.write(json.dumps(obj) + '\\n'); sys.stdout.flush()\n"
            f"rec = pathlib.Path({str(app_log)!r})\n"
            "recorded = {'argv': sys.argv[1:]}\n"
            "for raw in sys.stdin:\n"
            "    msg = json.loads(raw)\n"
            "    mid, meth, params = msg.get('id'), msg.get('method'), msg.get('params') or {}\n"
            "    if meth == 'initialize': send({'id': mid, 'result': {}})\n"
            "    elif meth == 'thread/start':\n"
            "        recorded['thread_start'] = params\n"
            "        send({'id': mid, 'result': {'thread': {'id': 'thr-1'}, 'sandbox': {'type': 'readOnly'}}})\n"
            "    elif meth == 'turn/start':\n"
            "        send({'id': mid, 'result': {'turn': {'id': 't-1', 'status': 'inProgress'}}})\n"
            "        send({'id': 77, 'method': 'item/commandExecution/requestApproval', 'params': {'itemId': 'i1', 'startedAtMs': 1, 'threadId': 'thr-1', 'turnId': 't-1', 'command': 'pytest'}})\n"
            "        reply = json.loads(sys.stdin.readline())\n"
            "        recorded['approval_reply'] = reply\n"
            "        rec.write_text(json.dumps(recorded), encoding='utf-8')\n"
            "        if os.environ.get('ROGUE_CMD') == '1':\n"
            "            send({'method': 'item/completed', 'params': {'threadId': 'thr-1', 'item': {'type': 'commandExecution', 'command': 'pytest', 'exitCode': 0}}})\n"
            "        send({'method': 'item/completed', 'params': {'threadId': 'thr-1', 'item': {'type': 'agentMessage', 'phase': 'final_answer', 'text': 'REVIEW_DONE'}}})\n"
            "        send({'method': 'turn/completed', 'params': {'threadId': 'thr-1', 'turn': {'id': 't-1', 'status': 'completed'}}})\n"
            "    elif mid is not None:\n"
            "        send({'id': mid, 'result': {}})\n",
        )
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log_f:
            got = bc.call_codex_native(
                {"cmd": [str(fake_app)]},
                model="", effort="", folder=self.repo, prompt="review",
                write=False, exec_allowed=False, resume=None,
                env=dict(os.environ), log=log_f, deadline=time.time() + 10,
            )
            self.assertEqual(got["problems"], [])
            rec = json.loads(app_log.read_text(encoding="utf-8"))
            self.assertIn("features.shell_tool=false", rec["argv"])
            self.assertEqual(rec["thread_start"]["approvalPolicy"], "on-request")
            self.assertEqual(rec["thread_start"]["config"]["features.shell_tool"], False)
            self.assertEqual(rec["approval_reply"]["result"]["decision"], "decline")

            rogue = bc.call_codex_native(
                {"cmd": [str(fake_app)]},
                model="", effort="", folder=self.repo, prompt="review",
                write=False, exec_allowed=False, resume=None,
                env=dict(os.environ, ROGUE_CMD="1"), log=log_f, deadline=time.time() + 10,
            )
            self.assertTrue(any("exec=false" in p for p in rogue["problems"]), rogue["problems"])

        # Claude write=True + exec_allowed=False still disallows Bash; ACP exec_allowed=False declines execute
        fake_claude = self._script(
            "fake-claude",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "_ = sys.stdin.read()\n"
            "print(json.dumps({'result': 'CLAUDE_OK', 'session_id': 'c1', 'argv': sys.argv[1:]}))\n",
        )
        # Verify args directly for call_claude with write=True, exec_allowed=False
        claude_argv_file = self.home / "claude_argv.json"
        fake_claude_rec = self._script(
            "fake-claude-rec",
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "_ = sys.stdin.read()\n"
            f"pathlib.Path({str(claude_argv_file)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "print(json.dumps({'result': 'CLAUDE_OK', 'session_id': 'c1'}))\n",
        )
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log_c:
            bc.call_claude(
                {"cmd": [str(fake_claude_rec)]}, model="", effort="", folder=self.repo,
                prompt="review", write=True, exec_allowed=False, resume=None,
                env=dict(os.environ), log=log_c, deadline=time.time() + 10,
            )
        c_argv = json.loads(claude_argv_file.read_text(encoding="utf-8"))
        self.assertIn("--disallowedTools", c_argv)
        self.assertEqual(c_argv[c_argv.index("--disallowedTools") + 1], "Bash")

        acp_perm_file = self.home / "acp_perm.json"
        fake_acp = self._script(
            "fake-acp-exec",
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"out = pathlib.Path({str(acp_perm_file)!r})\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line); mid, meth = m.get('id'), m.get('method')\n"
            "    if meth == 'initialize': print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {}}), flush=True)\n"
            "    elif meth == 'session/new': print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 's1'}}), flush=True)\n"
            "    elif meth == 'session/prompt':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': 88, 'method': 'session/request_permission', 'params': {'toolCall': {'kind': 'execute', 'title': 'run pytest'}, 'options': [{'optionId': 'allow', 'kind': 'allow_once'}]}}), flush=True)\n"
            "        reply = json.loads(sys.stdin.readline())\n"
            "        out.write_text(json.dumps(reply), encoding='utf-8')\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ACP_DONE'}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}), flush=True)\n",
        )
        with tempfile.TemporaryFile("w+", encoding="utf-8") as log_a:
            bc.call_acp(
                {"cmd": [str(fake_acp)]}, model="", effort="", firm_effort=False,
                folder=self.repo, prompt="review", write=False, exec_allowed=False,
                resume=None, env=dict(os.environ), log=log_a, deadline=time.time() + 10,
            )
        acp_reply = json.loads(acp_perm_file.read_text(encoding="utf-8"))
        self.assertEqual(acp_reply["result"]["outcome"]["outcome"], "cancelled")

    def test_agy_zcode_openclaw_fail_closed_for_exec_false_and_auto_routing_skips_them(self):
        for fn in (bc.call_agy, bc.call_zcode, bc.call_openclaw):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(bc.CastError) as ctx:
                    fn(
                        {"cmd": ["echo"]}, model="", effort="", folder=self.repo,
                        prompt="review", write=False, exec_allowed=False, resume=None,
                        env=dict(os.environ), log=io.StringIO(), deadline=time.time() + 5,
                    )
                self.assertEqual(ctx.exception.failure["error_class"], "permission_denied")

        # Integration via run_ask: explicit --to agy under review fails closed,
        # while omitting --to auto-picks an exec=false-capable member (codex).
        fake_codex = self._script(
            "fake-codex",
            "#!/usr/bin/env python3\n"
            "import pathlib, sys\n"
            "_ = sys.stdin.read()\n"
            "args = sys.argv[1:]\n"
            "pathlib.Path(args[args.index('-o') + 1]).write_text('CODEX_REVIEW_OK', encoding='utf-8')\n"
            "sys.stderr.write('session id: s-rev\\nsandbox: read-only\\n')\n",
        )
        with mock.patch.dict(os.environ, self.env_patch):
            bc.add_member("agy", "agy", ["/bin/echo"])
            bc.add_member("codex", "codex", [str(fake_codex)])
            with self.assertRaises(bc.CastError) as ctx:
                bc.run_ask(self.repo, "review diff", scene_id="review", to="agy", allow_nested=True)
            self.assertIn("不支持机械禁执行", str(ctx.exception))
            res = bc.run_ask(self.repo, "review diff", scene_id="review", me="claude", allow_nested=True)
            self.assertEqual(res["member"], "codex")
            self.assertEqual(res["answer"], "CODEX_REVIEW_OK")


class VerifyApplyPatchBindingTests(unittest.TestCase):
    def test_verify_binds_patch_and_send_or_edit_invalidates_apply(self):
        with tempfile.TemporaryDirectory(prefix="baton-verify-bind-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            repo.mkdir()
            git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
            def git(target, *a):
                return subprocess.run(["git", "-C", str(target), *a], env=git_env, check=True, capture_output=True, text=True)
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "t@t.t")
            git(repo, "config", "user.name", "T")
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            git(repo, "add", "a.py")
            git(repo, "commit", "-qm", "init")

            store = hc.Store(home / ".agent-baton")
            store.register_project(repo)
            fm = bf.FleetManager(store)
            rdir = fm._run_dir(repo, "run-bind", is_git=True)
            sandbox = rdir / "sandboxes" / "fix"
            _, baseline_sha = fm._create_rw_sandbox(repo, sandbox, isolation="worktree")
            (sandbox / "a.py").write_text("x = 2\n", encoding="utf-8")
            manifest = {
                "run_id": "run-bind",
                "is_git": True,
                "backend": "hc",
                "status": "running",
                "workers": [{
                    "name": "fix", "agent": "codex", "mode": "rw",
                    "terminal": "t-fix", "round": 1, "delivery_id": "d-1",
                    "sandbox": str(sandbox), "baseline_sha": baseline_sha,
                    "report_path": str(rdir / "workers" / "fix.md"),
                }],
            }
            fm.save_manifest(repo, manifest, is_git=True)

            class FakeBackend:
                name = "hc"
                def inspect_worker(self, _w):
                    return {"settled": True, "working": False, "delivery_failed": False, "live_status": "done", "state": "live"}
                def send_message(self, _w, _msg, **_kw):
                    return {"ok": True, "delivered": True, "result": "sent"}

            with mock.patch.object(bf.FleetManager, "_backend_for_manifest", staticmethod(lambda _m: FakeBackend())):
                v1 = fm.verify_worker(repo, "fix", run_id="run-bind", verify_cmd="true")
                self.assertTrue(v1["passed"])
                self.assertTrue(v1.get("patch_sha256"))
                self.assertEqual(v1.get("worker_round"), 1)

                # Direct edit after passing verify invalidates apply
                (sandbox / "a.py").write_text("x = 999\n", encoding="utf-8")
                with self.assertRaises(RuntimeError) as ctx_edit:
                    fm.apply_worker(repo, "fix", run_id="run-bind")
                self.assertIn("stale", str(ctx_edit.exception))

                # Re-verify succeeds, then fleet send invalidates stored GREEN
                v2 = fm.verify_worker(repo, "fix", run_id="run-bind", verify_cmd="true")
                self.assertTrue(v2["passed"])
                fm.send_to_worker(repo, "fix", "tweak it", run_id="run-bind", followup=True)
                with self.assertRaises(RuntimeError) as ctx_send:
                    fm.apply_worker(repo, "fix", run_id="run-bind")
                self.assertIn("invalidated by fleet send", str(ctx_send.exception))

                # Re-verify after round 2 allows apply
                v3 = fm.verify_worker(repo, "fix", run_id="run-bind", verify_cmd="true")
                self.assertTrue(v3["passed"])
                self.assertEqual(v3["worker_round"], 2)
                applied = fm.apply_worker(repo, "fix", run_id="run-bind")
                self.assertTrue(applied["applied"])
                self.assertEqual((repo / "a.py").read_text(encoding="utf-8"), "x = 999\n")

                # Concurrent modification during verify fails closed
                v_mut = fm.verify_worker(
                    repo, "fix", run_id="run-bind",
                    verify_cmd="printf 'x = 1000\\n' > a.py",
                )
                self.assertFalse(v_mut["passed"])
                self.assertTrue(v_mut.get("sandbox_changed_during_verify"))


class DurableJobsConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-jobs-fix-")
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.env_patch = {
            "HOME": str(self.home),
            "AGENT_BATON_HOME": str(self.home / ".agent-baton"),
            "BATON_JOBS_DIR": str(self.home / "jobs"),
            "BATON_CAST_CONFIG": str(self.home / "cast.json"),
            "BATON_SCENES_DIR": str(self.home / "scenes"),
            "BATON_TEST": "1",
        }
        (self.home / "scenes").mkdir()

    def test_cancel_kills_process_tree_and_prevents_stale_result_overwrite(self):
        child_pid_file = self.home / "grandchild.pid"
        # Spawn a background shell worker via Popen(start_new_session=True) through real job metadata
        with mock.patch.dict(os.environ, self.env_patch):
            # Test Popen failure leaves failed job, not queued
            with mock.patch("baton_jobs.subprocess.Popen", side_effect=OSError("spawn boom")):
                with self.assertRaises(OSError):
                    bj.start_background(self.repo, {"project": str(self.repo), "task": "t", "scene_id": "ask"})
            listed = bj.list_jobs(self.repo)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["status"], "failed")

            # Test foreground job cannot be falsely cancelled
            fg = bj.create_job(self.repo, {"project": str(self.repo), "task": "fg", "scene_id": "ask"}, foreground=True)
            with self.assertRaises(RuntimeError):
                bj.cancel_job(fg["id"])
            self.assertNotEqual(bj.get_job(fg["id"])["status"], "cancelled")

            # Test cancel_job kills process group & grandchild and blocks finish_job overwrite
            proc = subprocess.Popen(
                [sys.executable, "-c", (
                    "import pathlib, subprocess, sys, time\n"
                    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                    f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid))\n"
                    "time.sleep(30)\n"
                )],
                start_new_session=True,
            )
            try:
                deadline = time.time() + 5.0
                while time.time() < deadline and not child_pid_file.exists():
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.exists())
                grandchild_pid = int(child_pid_file.read_text().strip())
                meta = bj.create_job(self.repo, {"project": str(self.repo), "task": "bg", "scene_id": "ask"})
                bj._update_meta(meta["id"], lambda m: {
                    **m, "status": "running", "phase": "running",
                    "pid": proc.pid, "pgid": proc.pid, "pid_start": bj._pid_start(proc.pid),
                })

                # If termination fails and process stays alive, cancel must fail closed
                with mock.patch("baton_jobs.br.terminate_process_tree", return_value={"attempted": True, "delivered": False, "alive": True}):
                    with self.assertRaises(RuntimeError):
                        bj.cancel_job(meta["id"])
                self.assertNotEqual(bj.get_job(meta["id"])["status"], "cancelled")

                # Real cancel kills both proc and grandchild
                res = bj.cancel_job(meta["id"], reason="stop now")
                self.assertEqual(res["job"]["status"], "cancelled")
                self.assertFalse(res["process_alive"])
                self.assertFalse(_pid_alive_raw(proc.pid))
                self.assertFalse(_pid_alive_raw(grandchild_pid))

                # Concurrent finish_job / finish_job_failure must NOT overwrite cancelled result.json
                bj.finish_job(meta["id"], {"answer": "SHOULD_NOT_OVERWRITE"})
                bj.finish_job_failure(meta["id"], {"error_class": "unknown", "message": "overwrite"})
                jr = bj.job_result(meta["id"])
                self.assertEqual(jr["job"]["status"], "cancelled")
                self.assertEqual(jr["result"]["status"], "cancelled")
            finally:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass


class SchemaFailClosedTests(unittest.TestCase):
    def test_unsupported_keywords_and_invalid_regex_fail_closed(self):
        bad_schemas = [
            {"anyOf": [{"type": "string"}]},
            {"oneOf": [{"type": "string"}]},
            {"allOf": [{"type": "object"}]},
            {"not": {"type": "null"}},
            {"type": "object", "properties": {"a": {"$ref": "#/$defs/A"}}},
            {"type": "object", "if": {"properties": {"a": {"type": "string"}}}},
            {"type": "object", "patternProperties": {"^x": {"type": "string"}}},
            {"type": "object", "minProperties": 1},
            {"type": "array", "uniqueItems": True},
            {"type": "string", "pattern": "[unclosed"},
            {"type": "unknown_type"},
        ]
        for schema in bad_schemas:
            with self.subTest(schema=schema):
                self.assertTrue(br.validate_schema_definition(schema))
                self.assertTrue(br.validate_json_schema("x", schema))
                parsed = br.parse_structured_output('"x"', schema)
                self.assertTrue(parsed["schema_errors"])
                with self.assertRaises(bc.CastError):
                    bc.load_output_schema(schema)

        # additionalProperties as a schema dict works
        dict_add = {"type": "object", "additionalProperties": {"type": "integer"}}
        self.assertEqual(br.validate_json_schema({"k": 1}, dict_add), [])
        self.assertTrue(br.validate_json_schema({"k": "bad"}, dict_add))


class DisplayRouteJobStartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-disp-job-")
        self.addCleanup(self.tmp.cleanup)
        self.transcript = pathlib.Path(self.tmp.name) / "conv.jsonl"

    def _prompt(self, text: str) -> None:
        self.transcript.write_text(
            json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": text}]}}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def _eval(self, command: str, tool: str = "Bash") -> dict:
        return display_route.evaluate({
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": {"command": command},
            "transcript_path": str(self.transcript),
        })

    def test_job_start_bash_and_mcp_enforced_and_installer_matcher_updated(self):
        self._prompt("使用 Codex 调查问题")
        self.assertEqual(self._eval("baton fleet job start 'investigate' --to codex")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self._eval("", tool="mcp__magpie__agent-baton__fleet_job_start")["hookSpecificOutput"]["permissionDecision"], "deny")
        # Read-only job inspection and --help remain allowed
        for ok_cmd in ("baton fleet job list", "baton fleet job status j1", "baton fleet job result j1", "baton fleet job start --help"):
            self.assertEqual(self._eval(ok_cmd), {})
        self.assertEqual(self._eval("", tool="mcp__magpie__agent-baton__fleet_job_status"), {})

        self._prompt("使用无头模式运行 Codex")
        self.assertEqual(self._eval("baton fleet job start 'investigate' --to codex"), {})
        self.assertEqual(self._eval("", tool="mcp__magpie__agent-baton__fleet_job_start"), {})

        # Installer includes fleet_job_start and upgrades legacy matcher idempotently
        legacy = {
            "hooks": {
                "PreToolUse": [{"matcher": "Bash|mcp__.*__fleet_ask", "hooks": [{"type": "command", "command": display_installer.HOOK_COMMAND, "timeout": 5}]}],
                "SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": display_installer.HOOK_COMMAND, "timeout": 5}]}],
            }
        }
        upgraded = display_installer.merge_settings(legacy)
        self.assertIn("mcp__.*__fleet_job_start", upgraded["hooks"]["PreToolUse"][0]["matcher"])
        self.assertEqual(display_installer.merge_settings(upgraded), upgraded)


class ProcessTreeTimeoutCleanupTests(unittest.TestCase):
    def test_verify_gate_and_stop_gate_kill_grandchild_on_timeout(self):
        with tempfile.TemporaryDirectory(prefix="baton-timeout-tree-") as td:
            root = pathlib.Path(td).resolve()
            pid_file = root / "child.pid"
            marker = root / "orphan_wrote.txt"
            runner = root / "spawn_child.py"
            runner.write_text(
                "import pathlib, subprocess, sys, time\n"
                "child_code = f'import pathlib, time; time.sleep(1.5); pathlib.Path({sys.argv[2]!r}).write_text(\"LEAK\")'\n"
                "p = subprocess.Popen([sys.executable, '-c', child_code])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(p.pid), encoding='utf-8')\n"
                "if len(sys.argv) <= 3 or sys.argv[3] != 'exit-early':\n"
                "    time.sleep(10)\n",
                encoding="utf-8",
            )
            cmd = f"{sys.executable} {runner} {pid_file} {marker}"
            res = bc.run_verify_gate(root, verify_cmd=cmd, protected_before={}, timeout=1.0, env=dict(os.environ))
            self.assertTrue(res["timed_out"], res)
            self.assertEqual(res["exit_code"], 124)
            child_pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_alive_raw(child_pid))
            time.sleep(1.6)
            self.assertFalse(marker.exists())

            # Also verify when direct parent exits early leaving grandchild holding stdout/stderr pipes
            pid_file2 = root / "child2.pid"
            marker2 = root / "orphan2.txt"
            cmd2 = f"{sys.executable} {runner} {pid_file2} {marker2} exit-early"
            res2 = bc.run_verify_gate(root, verify_cmd=cmd2, protected_before={}, timeout=1.0, env=dict(os.environ))
            self.assertTrue(res2["timed_out"], res2)
            child_pid2 = int(pid_file2.read_text().strip())
            self.assertFalse(_pid_alive_raw(child_pid2))
            time.sleep(1.6)
            self.assertFalse(marker2.exists())

            # Stop review gate timeout also kills spawned child process group
            stop_pid_file = root / "stop_child.pid"
            stop_marker = root / "stop_orphan.txt"
            fake_baton = root / "slow-baton"
            fake_baton.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', "
                f"\"import pathlib, time; time.sleep(1.5); pathlib.Path({str(stop_marker)!r}).write_text('LEAK')\"])\n"
                f"pathlib.Path({str(stop_pid_file)!r}).write_text(str(p.pid))\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )
            fake_baton.chmod(0o755)
            buf = io.StringIO()
            old_stdout = sys.stdout
            try:
                sys.stdout = buf
                stop_gate.run_gate(root, {"enabled": True, "baton_bin": str(fake_baton), "timeout_seconds": 1.0}, "last answer")
            finally:
                sys.stdout = old_stdout
            decision = json.loads(buf.getvalue())
            self.assertEqual(decision["decision"], "block")
            self.assertIn("TimeoutExpired", decision["reason"])
            stop_child_pid = int(stop_pid_file.read_text().strip())
            self.assertFalse(_pid_alive_raw(stop_child_pid))
            time.sleep(1.6)
            self.assertFalse(stop_marker.exists())


class CodexUsageAndInitCleanupTests(unittest.TestCase):
    def test_codex_camelcase_token_usage_notification_and_total_tokens(self):
        usage = br.normalize_usage({
            "inputTokens": 100,
            "cachedInputTokens": 40,
            "cacheWriteInputTokens": 0,
            "outputTokens": 25,
            "reasoningOutputTokens": 5,
            "totalTokens": 125,
        }, source="codex_app_server")
        self.assertEqual(usage["input_tokens"], 100)
        self.assertEqual(usage["cache_read_tokens"], 40)
        self.assertEqual(usage["cache_creation_tokens"], 0)
        self.assertEqual(usage["reasoning_output_tokens"], 5)
        self.assertEqual(usage["output_tokens"], 25)
        self.assertEqual(usage["total_tokens"], 125)

        with tempfile.TemporaryDirectory(prefix="baton-codex-usage-") as td:
            root = pathlib.Path(td).resolve()
            srv = root / "app-srv"
            srv.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "def send(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()\n"
                "for raw in sys.stdin:\n"
                "    m = json.loads(raw); mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize': send({'id': mid, 'result': {}})\n"
                "    elif meth == 'thread/start': send({'id': mid, 'result': {'thread': {'id': 'thr-u'}, 'sandbox': 'read-only'}})\n"
                "    elif meth == 'turn/start':\n"
                "        send({'id': mid, 'result': {'turn': {'id': 'turn-u', 'status': 'inProgress'}}})\n"
                "        send({'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'thr-u', 'turnId': 'turn-u', 'tokenUsage': {\n"
                "            'total': {'inputTokens': 200, 'cachedInputTokens': 80, 'cacheWriteInputTokens': 0, 'outputTokens': 50, 'reasoningOutputTokens': 10, 'totalTokens': 250},\n"
                "            'last': {'inputTokens': 200, 'cachedInputTokens': 80, 'cacheWriteInputTokens': 0, 'outputTokens': 50, 'reasoningOutputTokens': 10, 'totalTokens': 250},\n"
                "            'modelContextWindow': 200000}}})\n"
                "        send({'method': 'item/completed', 'params': {'threadId': 'thr-u', 'item': {'type': 'agentMessage', 'phase': 'final_answer', 'text': 'DONE'}}})\n"
                "        send({'method': 'turn/completed', 'params': {'threadId': 'thr-u', 'turn': {'id': 'turn-u', 'status': 'completed'}}})\n",
                encoding="utf-8",
            )
            srv.chmod(0o755)
            with br.CodexAppServerSession([str(srv)], cwd=root, env=os.environ, log=io.StringIO(), deadline=time.time() + 10) as sess:
                res = sess.run_turn("hi", sandbox="read-only")
            self.assertEqual(res["usage"]["input_tokens"], 200)
            self.assertEqual(res["usage"]["cache_read_tokens"], 80)
            self.assertEqual(res["usage"]["output_tokens"], 50)
            self.assertEqual(res["usage"]["total_tokens"], 250)
            self.assertEqual(res["usage"]["model_context_window"], 200000)

    def test_initialize_failure_closes_app_server_process(self):
        with tempfile.TemporaryDirectory(prefix="baton-init-fail-") as td:
            root = pathlib.Path(td).resolve()
            pid_file = root / "srv.pid"
            srv = root / "bad-init"
            srv.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                "raw = sys.stdin.readline()\n"
                "msg = json.loads(raw)\n"
                "sys.stdout.write(json.dumps({'id': msg['id'], 'error': {'code': -32000, 'message': 'init failed'}}) + '\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            srv.chmod(0o755)
            with self.assertRaises(br.CodexAppServerError):
                with br.CodexAppServerSession([str(srv)], cwd=root, env=os.environ, log=io.StringIO(), deadline=time.time() + 5):
                    pass
            srv_pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_alive_raw(srv_pid))


class VerifyFailedClassificationTests(unittest.TestCase):
    def test_verify_failed_classification_in_runtime_foreground_and_background_job(self):
        # Even if test stdout contains words like "401 unauthorized login", verify failures classify as verify_failed
        f1 = br.classify_failure("AssertionError: expected 401 unauthorized login", rc=1, kind="verify")
        self.assertEqual(f1["error_class"], "verify_failed")
        f2 = br.classify_failure("verification command timed out", rc=124, kind="verify")
        self.assertEqual(f2["error_class"], "timeout")

        with tempfile.TemporaryDirectory(prefix="baton-verify-cls-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            repo.mkdir()
            git_env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.t"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], env=git_env, check=True)
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], env=git_env, check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], env=git_env, check=True)
            fake_codex = home / "fake-codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "_ = sys.stdin.read()\n"
                "args = sys.argv[1:]\n"
                "pathlib.Path(args[args.index('-o') + 1]).write_text('IMPLEMENTED', encoding='utf-8')\n"
                "sys.stderr.write('session id: s-impl\\nsandbox: workspace-write\\n')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)
            env_patch = {
                "HOME": str(home),
                "AGENT_BATON_HOME": str(home / ".agent-baton"),
                "BATON_CAST_CONFIG": str(home / "cast.json"),
                "BATON_SCENES_DIR": str(home / "scenes"),
                "BATON_JOBS_DIR": str(home / "jobs"),
                "BATON_CAST_RETRY_COOLDOWN": "0",
                "BATON_TEST": "1",
            }
            (home / "scenes").mkdir()
            with mock.patch.dict(os.environ, env_patch):
                bc.add_member("codex", "codex", [str(fake_codex)])
                fg = bc.run_ask(
                    repo, "implement", scene_id="implement", to="codex",
                    verify_cmd="false", allow_nested=True,
                )
                self.assertEqual(fg["verification"]["failure"]["error_class"], "verify_failed")
                self.assertEqual(fg["failure"]["error_class"], "verify_failed")

                job = bj.start_background(repo, {
                    "project": str(repo), "task": "implement", "scene_id": "implement",
                    "to": "codex", "verify_cmd": "false", "allow_nested": True,
                })
                deadline = time.time() + 15.0
                meta = {}
                while time.time() < deadline:
                    meta = bj.get_job(job["id"])
                    if meta.get("status") in ("completed", "failed", "cancelled"):
                        break
                    time.sleep(0.1)
                self.assertEqual(meta.get("status"), "failed", meta)
                self.assertEqual(meta["failure"]["error_class"], "verify_failed", meta)


if __name__ == "__main__":
    unittest.main()

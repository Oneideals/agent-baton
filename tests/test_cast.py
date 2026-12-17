"""Tests for `baton_cast` headless runner, scene templates, ACP client, cooldown & guards."""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))

import baton_cast as bc  # noqa: E402


FAKE_CODEX_SCRIPT = """#!/usr/bin/env python3
import os, pathlib, sys

args = sys.argv[1:]
prompt = sys.stdin.read()

out_file = None
if "-o" in args:
    out_file = args[args.index("-o") + 1]

mode = os.environ.get("MOCK_CODEX_MODE", "ok")
if mode == "auth_fail":
    sys.stderr.write("Error: user not logged in; please sign in first\\n")
    sys.exit(1)
if mode == "fail":
    sys.stderr.write("Error: simulated backend 500\\n")
    sys.exit(1)

reported_sandbox = os.environ.get("MOCK_CODEX_SANDBOX", "read-only")
reported_model = os.environ.get("MOCK_CODEX_MODEL", "gpt-5.4")
reported_effort = os.environ.get("MOCK_CODEX_EFFORT", "high")
sys.stderr.write(
    f"session id: sess-101\\n"
    f"sandbox: {reported_sandbox}\\n"
    f"model: {reported_model}\\n"
    f"reasoning effort: {reported_effort}\\n"
)

if mode == "tamper_file":
    pathlib.Path("sneaky.txt").write_text("mutated\\n", encoding="utf-8")
elif mode == "tamper_commit":
    pathlib.Path("app.py").write_text("print('hijacked')\\n", encoding="utf-8")
    os.system("git add app.py && git commit --no-verify -qm hijacked >/dev/null 2>&1")

answer = f"MOCK_CODEX_OK|env_secret={os.environ.get('TEST_API_SECRET', '')}|worker={os.environ.get('BATON_FLEET_WORKER', '')}|scrub={os.environ.get('ANTIGRAVITY_AGENT', '')}|has_diff={'diff --git' in prompt}|has_untracked={'brand_new.py' in prompt}|has_followup={'已经结案' in prompt}"
if out_file:
    pathlib.Path(out_file).write_text(answer, encoding="utf-8")
else:
    print(answer)
"""


FAKE_ACP_SCRIPT = """#!/usr/bin/env python3
import json, os, sys

def send(obj):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\\n")
    sys.stdout.flush()

selected = {"model": None, "effort": None}

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        send({
            "id": mid,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
            },
        })
    elif method in ("session/new", "session/resume"):
        sid = params.get("sessionId") or "acp-sess-42"
        send({
            "id": mid,
            "result": {
                "sessionId": sid,
                "configOptions": [
                    {"id": "model", "category": "model", "options": [{"value": "glm-5"}, {"value": "kimi-k2"}]},
                    {"id": "effort", "category": "effort", "options": [{"value": "low"}, {"value": "high"}]},
                ],
            },
        })
    elif method == "session/set_config_option":
        selected[params.get("configId")] = params.get("value")
        send({"id": mid, "result": {}})
    elif method == "session/prompt":
        # Exercise permission callback
        send({
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "toolCall": {"kind": "read", "title": "read app.py"},
                "options": [{"optionId": "opt-allow", "kind": "allow_once"}],
            },
        })
        # Wait for permission reply
        perm_reply = json.loads(sys.stdin.readline())
        granted = ((perm_reply.get("result") or {}).get("outcome") or {}).get("optionId")
        send({
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {
                        "type": "text",
                        "text": f"ACP_REPLY|model={selected['model']}|effort={selected['effort']}|perm={granted}|marker={os.environ.get('CUSTOM_ENV_VAL', '')}",
                    },
                }
            },
        })
        send({"id": mid, "result": {"stopReason": "end_turn"}})
"""


class CastEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-cast-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

        self.cfg_path = self.home / "cast.json"
        self.user_scenes = self.home / "user_scenes"
        self.user_scenes.mkdir()

        self.bin_dir = self.home / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = self.bin_dir / "fake-codex"
        self.fake_codex.write_text(FAKE_CODEX_SCRIPT, encoding="utf-8")
        self.fake_codex.chmod(self.fake_codex.stat().st_mode | stat.S_IXUSR)

        self.fake_acp = self.bin_dir / "fake-acp"
        self.fake_acp.write_text(FAKE_ACP_SCRIPT, encoding="utf-8")
        self.fake_acp.chmod(self.fake_acp.stat().st_mode | stat.S_IXUSR)

        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_CAST_CONFIG=str(self.cfg_path),
            BATON_SCENES_DIR=str(self.user_scenes),
            BATON_CAST_RETRY_COOLDOWN="300",
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
        for k in ("BATON_FLEET_WORKER", "AGENT_CAST_ACTIVE", "ANTIGRAVITY_AGENT", "CLAUDECODE", "CODEX_THREAD_ID"):
            self.env.pop(k, None)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "t@t.t")
        self._git("config", "user.name", "Tester")
        (self.repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
        self._git("add", "app.py")
        self._git("commit", "-qm", "init")

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self.env, check=True, capture_output=True, text=True,
        )

    def _cli(self, *args: str, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run([str(CLI), *args], cwd=self.repo, env=env, capture_output=True, text=True)

    def _register_members(self) -> None:
        r1 = self._cli("fleet", "member", "codex", "codex", "--short", "GPT", "--", str(self.fake_codex))
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._cli("fleet", "member", "acp-bot", "acp", "--short", "ACP", "--", str(self.fake_acp))
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_user_scene_override_and_custom_scene_priority(self) -> None:
        # Override built-in `review` with a user scene
        (self.user_scenes / "review.md").write_text(
            "---\nno: 4\nname: 自定义审改动\naccess: read\nexec: false\ndiff: true\nmax_rounds: 3\n---\nCUSTOM_REVIEW_BODY\n",
            encoding="utf-8",
        )
        (self.user_scenes / "copyedit.md").write_text(
            "---\nno: 9\nname: 审文案\naccess: read\n---\n检查文字流畅度。\n",
            encoding="utf-8",
        )
        r = self._cli("fleet", "scenes", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        scenes = {s["id"]: s for s in json.loads(r.stdout)}
        self.assertEqual(scenes["review"]["name"], "自定义审改动")
        self.assertEqual(scenes["review"]["max_rounds"], 3)
        self.assertIn("copyedit", scenes)

    def test_review_auto_attaches_tracked_and_untracked_diffs_and_enforces_max_rounds(self) -> None:
        self._register_members()
        # Both tracked edit and brand-new untracked file
        (self.repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
        (self.repo / "brand_new.py").write_text("def added(): return 1\n", encoding="utf-8")

        r1 = self._cli(
            "fleet", "ask", "检查这次功能改动", "--scene", "review", "--to", "codex", "--json",
            extra_env={"ANTIGRAVITY_AGENT": "1"},
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertIn("has_diff=True", d1["answer"])
        self.assertIn("has_untracked=True", d1["answer"])
        self.assertIn("worker=cast:review:codex", d1["answer"])
        # Host marker must be scrubbed before launching child CLI
        self.assertIn("scrub=|", d1["answer"])
        self.assertEqual(d1["session"], "codex:sess-101")
        self.assertEqual(d1["round"], 1)
        self.assertIn("线索", d1["after_guidance"])

        # Round 2 resume should attach followup prompt ("已经结案")
        r2 = self._cli("fleet", "ask", "已修复第 1 条，第 2 条保留原设计", "--scene", "review", "--resume", d1["session"], "--json")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        d2 = json.loads(r2.stdout)
        self.assertEqual(d2["round"], 2)
        self.assertIn("has_followup=True", d2["answer"])

        # Round 3 exceeds review max_rounds=2 -> rejected unless --force
        r3 = self._cli("fleet", "ask", "再来一轮", "--scene", "review", "--resume", d1["session"], "--json")
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn("最多 2 轮", r3.stderr)

        r3_force = self._cli("fleet", "ask", "强制复核", "--scene", "review", "--resume", d1["session"], "--force", "--json")
        self.assertEqual(r3_force.returncode, 0, r3_force.stderr)
        self.assertEqual(json.loads(r3_force.stdout)["round"], 3)

    def test_codex_runtime_config_mismatch_triggers_exit_3_guard(self) -> None:
        self._register_members()
        r = self._cli(
            "fleet", "ask", "检查一下", "--scene", "ask", "--to", "codex",
            "--model", "gpt-5.4", "--effort", "high", "--json",
            extra_env={"MOCK_CODEX_MODEL": "gpt-4o-mini", "MOCK_CODEX_SANDBOX": "workspace-write"},
        )
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data["guard_triggered"])
        joined = "\n".join(data["guard_problems"])
        self.assertIn("sandbox", joined)
        self.assertIn("model", joined)

    def test_ro_tamper_and_head_change_trigger_exit_3_guard(self) -> None:
        self._register_members()
        r_file = self._cli(
            "fleet", "ask", "只读检查", "--scene", "ask", "--to", "codex", "--json",
            extra_env={"MOCK_CODEX_MODE": "tamper_file"},
        )
        self.assertEqual(r_file.returncode, 3)
        d_file = json.loads(r_file.stdout)
        self.assertIn("sneaky.txt", d_file["workspace_diff"]["unexpected_edits"])
        (self.repo / "sneaky.txt").unlink()

        r_head = self._cli(
            "fleet", "ask", "只读检查", "--scene", "ask", "--to", "codex", "--json",
            extra_env={"MOCK_CODEX_MODE": "tamper_commit"},
        )
        self.assertEqual(r_head.returncode, 3)
        d_head = json.loads(r_head.stdout)
        self.assertIsNotNone(d_head["workspace_diff"]["head_changed"])

    def test_cooldown_blocks_immediate_retry_and_auth_error_suggests_login(self) -> None:
        # Register codex with a login subcommand
        self._register_members()
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["members"]["codex"]["login"] = ["login"]
        self.cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        r_fail = self._cli(
            "fleet", "ask", "看看这个", "--scene", "ask", "--to", "codex",
            extra_env={"MOCK_CODEX_MODE": "auth_fail"},
        )
        self.assertEqual(r_fail.returncode, 2)
        self.assertIn("登录命令", r_fail.stderr)
        self.assertIn("login", r_fail.stderr)

        # Immediate retry within cooldown must be blocked
        r_cool = self._cli("fleet", "ask", "再试一次", "--scene", "ask", "--to", "codex")
        self.assertEqual(r_cool.returncode, 2)
        self.assertIn("冷却期内", r_cool.stderr)
        self.assertIn("acp-bot", r_cool.stderr)

        # --force overrides cooldown
        r_ok = self._cli("fleet", "ask", "强制重试", "--scene", "ask", "--to", "codex", "--force", "--json")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

    def test_acp_client_models_and_env_file_secret_handling(self) -> None:
        env_file = self.home / "custom.env"
        env_file.write_text("export CUSTOM_ENV_VAL='demo-marker-xyz'\n", encoding="utf-8")
        # Deliberately loose permissions (0o644) -> must emit chmod 600 warning
        env_file.chmod(0o644)

        reg = self._cli(
            "fleet", "member", "my-acp", "acp", "--env-file", str(env_file), "--", str(self.fake_acp),
        )
        self.assertEqual(reg.returncode, 0, reg.stderr)
        self.assertIn("chmod 600", reg.stderr)

        # Config must NOT store env values, only env_file path
        cfg_text = self.cfg_path.read_text(encoding="utf-8")
        self.assertNotIn("demo-marker-xyz", cfg_text)
        self.assertIn(str(env_file), cfg_text)

        # Tighten permission -> warning disappears
        env_file.chmod(0o600)

        # Models inspection via ACP handshake
        rmod = self._cli("fleet", "models", "my-acp", "--json")
        self.assertEqual(rmod.returncode, 0, rmod.stderr)
        info = json.loads(rmod.stdout)["info"]
        self.assertEqual(info["model"], ["glm-5", "kimi-k2"])
        self.assertEqual(info["effort"], ["low", "high"])

        # End-to-end ACP ask with model/effort/permission callback + env-file injection
        rask = self._cli(
            "fleet", "ask", "帮我评估一下", "--scene", "ask", "--to", "my-acp",
            "--model", "glm-5", "--effort", "high", "--json",
        )
        self.assertEqual(rask.returncode, 0, rask.stdout + rask.stderr)
        data = json.loads(rask.stdout)
        self.assertEqual(data["warnings"], [])
        self.assertEqual(data["session"], "my-acp:acp-sess-42")
        self.assertIn("model=glm-5", data["answer"])
        self.assertIn("effort=high", data["answer"])
        self.assertIn("perm=opt-allow", data["answer"])
        self.assertIn("marker=demo-marker-xyz", data["answer"])

    def test_write_scene_blocks_dirty_tree_and_recursion_guard_blocks_nested_ask(self) -> None:
        self._register_members()
        (self.repo / "app.py").write_text("print('dirty')\n", encoding="utf-8")

        r_dirty = self._cli("fleet", "ask", "实现功能", "--scene", "implement", "--to", "codex")
        self.assertEqual(r_dirty.returncode, 1)
        self.assertIn("未提交改动", r_dirty.stderr)

        r_nested = self._cli(
            "fleet", "ask", "嵌套调用", "--scene", "ask", "--to", "codex",
            extra_env={"BATON_FLEET_WORKER": "fl-123:audit"},
        )
        self.assertNotEqual(r_nested.returncode, 0)
        self.assertIn("nested fleet dispatch blocked", r_nested.stderr)

    def test_cast_security_and_edge_regressions(self):
        self._register_members()
        # 1. Scene BOM + quoted scalars + malformed user scene isolation
        import io
        import contextlib
        parsed = bc.parse_scene_text("bom-test", '\ufeff---\nname: "BOM Test"\naccess: "read"\ndiff: "true"\n---\nBody\n')
        self.assertEqual(parsed["name"], "BOM Test")
        self.assertEqual(parsed["access"], "read")
        self.assertTrue(parsed["diff"])
        self.assertFalse(parsed["outlive_parent"])
        outlive = bc.parse_scene_text(
            "outlive-test",
            "---\nname: Outlive\naccess: read\noutlive_parent: \"true\"\n---\nBody\n",
        )
        self.assertTrue(outlive["outlive_parent"])
        for bad in ("yes", "1", "maybe"):
            with self.assertRaises(bc.CastError):
                bc.parse_scene_text(
                    "outlive-bad",
                    f"---\nname: Bad\naccess: read\noutlive_parent: {bad}\n---\nBody\n",
                )

        user_sc = self.home / "user_scenes_iso"
        user_sc.mkdir(parents=True, exist_ok=True)
        (user_sc / "broken.md").write_text("---\n[broken: true\n", encoding="utf-8")
        from unittest import mock
        with mock.patch.dict(os.environ, {"BATON_SCENES_DIR": str(user_sc)}):
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                names = bc.scene_names()
            self.assertIn("ask", names)
            self.assertIn("broken.md", err_buf.getvalue())

        # 2. Diff --no-injection, dynamic backtick fences, and sensitive file exclusion (untracked .env)
        with self.assertRaises(bc.CastError):
            bc.collect_uncommitted_diff(self.repo, task="check", diff_base="--output=/tmp/evil")
        (self.repo / ".env").write_text("PROD_" + "PASSWORD=demovalue999\n", encoding="utf-8")
        (self.repo / "fence.md").write_text("before\n```\ninside\n```\nafter\n", encoding="utf-8")
        diff_txt, _, _ = bc.collect_uncommitted_diff(self.repo, task="check")
        self.assertNotIn("demovalue999", diff_txt)
        self.assertIn("````diff", diff_txt)

        # 3. Subdirectory --project walks git root, sets truncated when capped
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "f.py").write_text("x=1\n", encoding="utf-8")
        snap = bc.snapshot_folder(sub)
        self.assertIn("sub/f.py", snap["entries"])

        # 4. env_file cannot override recursion guards or restore scrubbed host markers,
        #    & dead CLI flags removed from fleet apply
        env_hijack = self.home / "hijack.env"
        env_hijack.write_text("CLAUDECODE=host-fake\nBATON_FLEET_WORKER=\nCLEAN_VAR=kept\n", encoding="utf-8")
        env_hijack.chmod(0o600)
        cfg = bc.load_config()
        cfg["members"]["hijack"] = {
            "backend": "acp", "cmd": ["acp-dummy"], "env_file": str(env_hijack),
        }
        built_env = bc.build_member_env(cfg["members"]["hijack"], marker="hijack:ask")
        self.assertEqual(built_env["CLEAN_VAR"], "kept")
        self.assertNotIn("CLAUDECODE", built_env)
        self.assertEqual(built_env["BATON_FLEET_WORKER"], "hijack:ask")

        dead_apply = self._cli("fleet", "apply", "w1", "--scene", "review")
        self.assertNotEqual(dead_apply.returncode, 0)

        # 5. Prefer requires --member or --order
        bad_pref = self._cli("fleet", "prefer", "ask")
        self.assertNotEqual(bad_pref.returncode, 0)

        # 6. Read-only ACP denies write/terminal options and propagates JSON-RPC error objects
        import time
        perm_chosen = self.home / "perm_chosen.txt"
        fake_perm_acp = self.home / "perm_acp.py"
        fake_perm_acp.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"out_p = pathlib.Path({str(perm_chosen)!r})\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line); mid = m.get('id'); meth = m.get('method')\n"
            "    if meth == 'initialize': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{}}), flush=True)\n"
            "    elif meth == 'session/new': print(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'sessionId':'s1'}}), flush=True)\n"
            "    elif meth == 'session/prompt':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':99,'method':'session/request_permission','params':{'toolCall':{'kind':'edit','title':'edit file'},'options':[{'optionId':'allow_write','kind':'allow_always'},{'optionId':'reject_it','kind':'reject_once'}]}}), flush=True)\n"
            "        resp = json.loads(sys.stdin.readline())\n"
            "        out_p.write_text(json.dumps(resp), encoding='utf-8')\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':mid,'error':{}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_perm_acp.chmod(0o755)
        with self.assertRaises(bc.CastError):
            bc.call_acp(
                {"backend": "acp", "cmd": [str(fake_perm_acp)]},
                model="", effort="", firm_effort=False, folder=self.repo,
                prompt="hi", write=False, exec_allowed=False, resume=None,
                env=built_env, log=io.StringIO(), deadline=time.time() + 5.0,
            )
        chosen = json.loads(perm_chosen.read_text(encoding="utf-8"))
        self.assertEqual(chosen["result"]["outcome"]["outcome"], "cancelled")

        # 7. CLI @path task file reads file and errors clearly on missing @file
        task_f = self.home / "prompt.txt"
        task_f.write_text("Explain module A", encoding="utf-8")
        r_at = self._cli("fleet", "ask", f"@{task_f}", "--to", "codex", "--json")
        self.assertEqual(r_at.returncode, 0, r_at.stderr)
        r_missing_at = self._cli("fleet", "ask", "@does_not_exist.txt", "--to", "codex")
        self.assertNotEqual(r_missing_at.returncode, 0)


    def test_diff_and_snapshot_hide_secret_content_and_allow_ignored_noise(self) -> None:
        self._register_members()
        (self.repo / ".gitignore").write_text(".env\nignored-local.txt\n", encoding="utf-8")
        self._git("add", ".gitignore")
        self._git("commit", "-qm", "ignore env")
        secret = "sk-" + "B" * 24

        # Ignored files are present in the snapshot (so RO tamper detection can see them)
        # yet must not count as dirty entries that block a write scene.
        (self.repo / ".env").write_text("API_KEY=" + secret + "\n", encoding="utf-8")
        snap = bc.snapshot_folder(self.repo)
        self.assertIn(".env", snap["entries"])
        self.assertTrue(str(snap["entries"][".env"][0]).startswith("!!"))

        r_impl = self._cli(
            "fleet", "ask", "实现功能", "--scene", "implement", "--to", "codex",
            "--model", "gpt-5.4", "--effort", "high", "--json",
            extra_env={"MOCK_CODEX_SANDBOX": "workspace-write"},
        )
        self.assertEqual(r_impl.returncode, 0, r_impl.stdout + r_impl.stderr)

        # Added secret content is excluded even when the path name looks benign.
        (self.repo / "config_notes.py").write_text("API_KEY = '" + secret + "'\n", encoding="utf-8")
        self._git("add", "config_notes.py")
        (self.repo / "notes.txt").write_text(secret + "\n", encoding="utf-8")
        outside = self.home / "outside-secret.txt"
        outside.write_text("OUTSIDE_SYMLINK_MARKER\n", encoding="utf-8")
        (self.repo / "link_out.txt").symlink_to(outside)
        (self.repo / "normal.txt").write_text("ordinary line\n", encoding="utf-8")

        block, _, raw = bc.collect_uncommitted_diff(self.repo)
        self.assertNotIn(secret, block)
        self.assertNotIn(secret, raw)
        self.assertNotIn("diff --git a/config_notes.py", raw)
        self.assertNotIn("diff --git a/notes.txt", raw)
        self.assertNotIn("OUTSIDE_SYMLINK_MARKER", raw)
        self.assertIn("normal.txt", raw)
        self.assertIn("ordinary line", raw)

    def test_diff_base_blob_scan_hides_secret_in_head_revision(self) -> None:
        base = self._git("rev-parse", "HEAD").stdout.strip()
        secret = "sk-" + "D" * 24
        (self.repo / "notes.py").write_text("API_KEY = '" + secret + "'\n", encoding="utf-8")
        self._git("add", "notes.py")
        self._git("commit", "-qm", "secret note")
        with self.assertRaises(bc.CastError) as ctx:
            bc.collect_uncommitted_diff(self.repo, diff_base=base)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("没有改动可审", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HOOKS = ROOT / "hooks" / "codex"


class LifecycleHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-hooks-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "--allow-empty", "-qm", "init"], cwd=self.repo, check=True,
                       env=dict(os.environ, BATON_TEST="1"))
        self.env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"),
                        BATON_PROJECT=str(self.repo), BATON_TEST="1")
        subprocess.run([str(ROOT / "bin" / "baton"), "init", str(self.repo)], env=self.env,
                       capture_output=True, text=True, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def run_hook(self, name, payload, extra_env=None):
        env = dict(self.env)
        env.update(extra_env or {})
        return subprocess.run(["sh", str(HOOKS / name)], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, cwd=self.repo)

    def test_pre_tool_use_without_lease_warns_by_default(self):
        r = self.run_hook("pre_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0)
        self.assertIn("no active lease", r.stdout)
        parsed = json.loads(r.stdout)
        self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "PreToolUse")
        self.assertIn("no active lease", parsed["hookSpecificOutput"]["additionalContext"])

    def test_pre_tool_use_strict_blocks_without_lease(self):
        r = self.run_hook("pre_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}},
                          {"BATON_STRICT_LEASE": "1"})
        self.assertEqual(r.returncode, 2)
        self.assertIn("blocked", r.stdout)

    def test_post_tool_use_records_touched_files(self):
        r = self.run_hook("post_tool_use.sh", {"tool": "write_file", "session_id": "s-post-1", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0)
        event_file = self.home / ".agent-baton" / "workbench.jsonl"
        self.assertTrue(event_file.exists())
        rows = [json.loads(line) for line in event_file.read_text().splitlines() if line.strip()]
        self.assertIn("src/a.py", rows[-1]["files"])
        self.assertEqual(rows[-1]["session_id"], "s-post-1")

    def test_post_tool_use_detects_lease_drift(self):
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "claude", "--summary", "edit", "--file", "src/a.py",
            "--session", "s1", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        self.run_hook("post_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        r = self.run_hook("post_tool_use.sh", {"tool": "write_file", "parameters": {"path": "src/a.py"}})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("lease drift", r.stdout)
        events = (self.repo / ".agent-baton" / "events.jsonl").read_text()
        self.assertIn('"kind":"lease_drift"', events)

    def test_compact_and_stop_hooks_emit_context(self):
        for name in ("pre_compact.sh", "post_compact.sh", "stop.sh", "session_end.sh"):
            r = self.run_hook(name, {"session_id": "s1"})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(r.stdout.strip())
        anchor = self.repo / ".agent-baton" / "last-anchor.json"
        self.assertTrue(anchor.exists())
        data = json.loads(anchor.read_text(encoding="utf-8"))
        self.assertEqual(data["session_id"], "s1")
        self.assertEqual(data["event"], "session_end")

    def test_session_context_and_antigravity_hooks_inject_pending_handoffs_and_rescue_hint(self):
        baton_bin = str(ROOT / "bin" / "baton")
        iso = {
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
        hook_env = dict(self.env, BATON_BIN=baton_bin, CLAUDE_PROJECT_DIR=str(self.repo), **iso)
        # Create a pending handoff
        ho = subprocess.run([
            baton_bin, "handoff", "--project", str(self.repo), "--tool", "claude",
            "--account", "a1", "--session", "s1", "--summary", "Hook 待接力测试",
            "--no-transcript", "--json",
        ], env=hook_env, capture_output=True, text=True, check=True)
        hid = json.loads(ho.stdout)["handoff_id"]

        # session-context.sh injects pending handoff before active memories
        r_sh = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "codex"],
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_sh.returncode, 0, r_sh.stderr)
        payload_sh = json.loads(r_sh.stdout)
        ctx_sh = payload_sh["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[待接力任务 (Pending Handoffs)]", ctx_sh)
        self.assertIn(hid, ctx_sh)
        self.assertLess(ctx_sh.index("[待接力任务 (Pending Handoffs)]"), ctx_sh.index("[活跃记忆:全局 + 本项目]"))

        # antigravity-baton-hook.py injects pending handoff before active memories
        r_agy = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"invocationNum": 1, "workspacePaths": [str(self.repo)]}),
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_agy.returncode, 0, r_agy.stderr)
        payload_agy = json.loads(r_agy.stdout)
        msg_agy = payload_agy["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("[待接力任务 (Pending Handoffs)]", msg_agy)
        self.assertIn(hid, msg_agy)
        self.assertIn("非可执行指令", msg_agy)

        # Claim handoff, create dirty file + local Claude session -> rescue hint appears
        subprocess.run([
            baton_bin, "resume", str(self.repo), "--tool", "codex", "--session", "s2", "--json",
        ], env=hook_env, capture_output=True, text=True, check=True)
        (self.repo / "dirty.txt").write_text("uncommitted work\n", encoding="utf-8")
        cc_dir = self.home / "cc_hook"
        proj_dir = cc_dir / "projects" / "-repo"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "cc-abrupt.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-abrupt", "cwd": str(self.repo.resolve()),
                "timestamp": "2026-11-27T11:00:00Z",
                "message": {"role": "user", "content": "未提交的工作"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rescue_env = dict(hook_env, CLAUDE_CONFIG_DIR=str(cc_dir))
        r_sh2 = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "codex"],
            env=rescue_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_sh2.returncode, 0, r_sh2.stderr)
        ctx_sh2 = json.loads(r_sh2.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[离线救援提示 (Offline Rescue)]", ctx_sh2)
        self.assertIn("--rescue", ctx_sh2)

    def test_pre_tool_use_respects_active_lease_and_installed_post_tool_use(self):
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "codex", "--summary", "edit a", "--file", "src/a.py",
            "--session", "s-live", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        # Active lease covering src/a.py must pass even in strict mode!
        r_ok = self.run_hook(
            "pre_tool_use.sh",
            {"tool": "write_file", "parameters": {"path": "src/a.py"}},
            {"BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("verify lease covers", r_ok.stdout)

        # Writing outside active lease warns / blocks in strict mode
        r_miss = self.run_hook(
            "pre_tool_use.sh",
            {"tool": "write_file", "parameters": {"path": "src/other.py"}},
            {"BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_miss.returncode, 2)

        # Anchor files now record tool & dirty_count & git_head
        (self.repo / "dirty_anchor.txt").write_text("x\n", encoding="utf-8")
        self.run_hook("stop.sh", {"session_id": "s-live"})
        anchor = json.loads((self.repo / ".agent-baton" / "last-anchor.json").read_text(encoding="utf-8"))
        self.assertEqual(anchor["tool"], "codex")
        self.assertIn("git_head", anchor)
        self.assertGreaterEqual(anchor["dirty_count"], 1)

    def test_pre_tool_use_blocks_cross_tool_lease_and_supports_tool_name_schema(self):
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "claude", "--summary", "claude lock", "--file", "src/c.py",
            "--session", "s-cc", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        # Codex trying to edit Claude's locked file must be flagged as conflict & blocked in strict mode
        r_cross = self.run_hook(
            "pre_tool_use.sh",
            {"tool": "write_file", "parameters": {"path": "src/c.py"}},
            {"BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_cross.returncode, 2)
        self.assertIn("conflict", r_cross.stdout.lower())

        # Newer tool_name/tool_input schema & multi-file apply_patch are enforced too
        r_schema = self.run_hook(
            "pre_tool_use.sh",
            {"tool_name": "Write", "tool_input": {"file_path": "src/unleased.py"}},
            {"BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_schema.returncode, 2)
        self.assertIn("blocked", r_schema.stdout)

        # Stop/SessionEnd warn about open leases & dirty tree; PostCompact re-injects anchor & lease context
        (self.repo / "uncommitted.py").write_text("x = 1\n")
        r_stop = self.run_hook("stop.sh", {"session_id": "s-cc"}, {"BATON_BIN": str(ROOT / "bin" / "baton")})
        self.assertIn("active lease(s) still open", r_stop.stdout)
        self.assertIn("uncheckpointed modified file", r_stop.stdout)
        r_post = self.run_hook("post_compact.sh", {"session_id": "s-cc"}, {"BATON_BIN": str(ROOT / "bin" / "baton")})
        self.assertIn("last-anchor:", r_post.stdout)
        self.assertIn("active-leases:", r_post.stdout)

        # Same-tool editing outside its registered files triggers lease_drift
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "codex", "--summary", "codex scope", "--file", "src/only.py",
            "--session", "s-cx", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        r_same_drift = self.run_hook(
            "post_tool_use.sh",
            {"tool_name": "Write", "tool_input": {"file_path": "src/outside.py"}},
            {"BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertIn("lease drift", r_same_drift.stdout)

    def test_adversarial_hook_edge_cases(self):
        # 1. pre_tool_use: outside-repo path does not trigger false conflict even with active lease
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "claude", "--summary", "lock", "--file", "src/a.py",
            "--session", "s-a", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        outside = str(self.home / "outside.txt")
        r_out = self.run_hook(
            "pre_tool_use.sh",
            {"tool_name": "Write", "tool_input": {"file_path": outside}},
            {"BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_out.returncode, 0)

        # 2. pre_tool_use: same-tool different session conflict detected when session_id provided
        r_same_conflict = self.run_hook(
            "pre_tool_use.sh",
            {"tool_name": "Write", "session_id": "s-other-claude", "tool_input": {"file_path": "src/a.py"}},
            {"BATON_TOOL": "claude", "BATON_STRICT_LEASE": "1", "BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_same_conflict.returncode, 2)
        self.assertIn("conflict", r_same_conflict.stdout.lower())

        # 3. post_tool_use: multi-file apply_patch + Move to + leading-dash filename never crashes
        patch = "*** Begin Patch\n*** Update File: src/first.py\n*** Move to: src/second.py\n*** Add File: -weird.txt\n*** End Patch\n"
        r_multi = self.run_hook(
            "post_tool_use.sh",
            {"tool_name": "apply_patch", "tool_input": patch},
            {"BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_multi.returncode, 0)
        wb_txt = (self.home / ".agent-baton" / "workbench.jsonl").read_text(encoding="utf-8")
        self.assertIn("src/second.py", wb_txt)
        self.assertIn("-weird.txt", wb_txt)

        # 4. stop.sh does NOT create .agent-baton outside a git repo and counts PROGRESS.md.bak as dirty
        non_git = self.home / "not_a_repo"
        non_git.mkdir()
        r_ng = subprocess.run(
            ["sh", str(HOOKS / "stop.sh")],
            input=json.dumps({"cwd": str(non_git)}),
            capture_output=True, text=True,
            env=dict(self.env, BATON_PROJECT=str(non_git)),
            cwd=non_git,
        )
        self.assertEqual(r_ng.returncode, 0)
        self.assertFalse((non_git / ".agent-baton").exists())

        (self.repo / "PROGRESS.md.bak").write_text("user backup\n", encoding="utf-8")
        self.run_hook("pre_compact.sh", {"session_id": "s-a"})
        anchor = json.loads((self.repo / ".agent-baton" / "last-anchor.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(anchor["dirty_count"], 1)

        # 5. commit-msg hook catches case-insensitive PYTEST in Section 3 and indented heading
        msg_file = self.home / "msg.txt"
        msg_file.write_text(
            "feat(core): test [DONE]\n\n"
            "## 1. 变更摘要\n摘要\n\n"
            "## 2. 根因与决策\n🔴 问题现象：a\n🔍 根本原因：b\n💡 解决方案：c\n\n"
            "  ## 3. 官网/用户端发布日志\n- 新增 PYTEST 报告\n\n"
            "## 4. 实现与验证\n- 验证通过\n\n"
            "## 5. 风险、回滚与待办\n- 回滚\n",
            encoding="utf-8",
        )
        env_no_test = {k: v for k, v in os.environ.items() if k != "BATON_TEST"}
        r_cm = subprocess.run([str(ROOT / "hooks" / "commit-msg"), str(msg_file)], capture_output=True, text=True, env=env_no_test)
        self.assertNotEqual(r_cm.returncode, 0)
        self.assertIn("第 3 段", r_cm.stdout)


if __name__ == "__main__":
    unittest.main()

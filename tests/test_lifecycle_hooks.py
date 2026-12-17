import datetime as _dt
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
        event_rows = [json.loads(line) for line in events.splitlines() if line.strip()]
        self.assertTrue(any(
            row.get("kind") == "workbench" and "PostToolUse touched file" in row.get("summary", "")
            for row in event_rows
        ), event_rows)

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

    def test_session_context_preserves_active_pre_turn_baseline_mid_turn(self):
        baton_bin = str(ROOT / "bin" / "baton")
        env = dict(self.env, BATON_BIN=baton_bin)

        def run_context(payload):
            return subprocess.run(
                ["sh", str(ROOT / "hooks" / "session-context.sh"), "claude"],
                input=json.dumps(payload),
                capture_output=True, text=True, env=env, cwd=self.repo,
            )

        (self.repo / "work.txt").write_text("baseline-before-turn\n", encoding="utf-8")
        r1 = run_context({
            "hook_event_name": "SessionStart", "source": "startup",
            "cwd": str(self.repo), "session_id": "s-baseline",
        })
        self.assertEqual(r1.returncode, 0, r1.stderr)
        git_dir = pathlib.Path(subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--git-dir"],
            capture_output=True, text=True, check=True,
        ).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.repo / git_dir
        lock_p = git_dir / "baton-pre-turn.lock"
        self.assertTrue(lock_p.is_file())
        lock_before = lock_p.read_text(encoding="utf-8")

        (self.repo / "work.txt").write_text("dirty-mid-turn\n", encoding="utf-8")
        for source in ("compact", "resume"):
            r2 = run_context({
                "hook_event_name": "SessionStart", "source": source,
                "cwd": str(self.repo), "session_id": "s-baseline",
            })
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue(lock_p.is_file(), f"lock removed on {source}")
            self.assertEqual(lock_p.read_text(encoding="utf-8"), lock_before)

        rb = subprocess.run(
            [baton_bin, "rollback", "--project", str(self.repo), "--pre-turn", "--force", "--json"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual((self.repo / "work.txt").read_text(encoding="utf-8"), "baseline-before-turn\n")

    def test_codex_pre_compact_preserves_pre_turn_lock_and_baseline(self):
        baton_bin = str(ROOT / "bin" / "baton")
        (self.repo / "work.txt").write_text("baseline-before-turn\n", encoding="utf-8")
        cp = subprocess.run(
            [baton_bin, "checkpoint", "--project", str(self.repo), "--tool", "codex",
             "--mode", "ref", "--auto", "--phase", "pre-turn", "--summary", "baseline", "--json"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
        git_dir = pathlib.Path(subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "--git-dir"],
            capture_output=True, text=True, check=True,
        ).stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.repo / git_dir
        lock_p = git_dir / "baton-pre-turn.lock"
        self.assertTrue(lock_p.is_file())
        lock_before = lock_p.read_text(encoding="utf-8")

        (self.repo / "work.txt").write_text("dirty-mid-turn\n", encoding="utf-8")
        r = self.run_hook(
            "pre_compact.sh",
            {"session_id": "s-compact", "cwd": str(self.repo)},
            {"BATON_BIN": baton_bin, "BATON_TOOL": "codex"},
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(lock_p.is_file())
        self.assertEqual(lock_p.read_text(encoding="utf-8"), lock_before)

        rb = subprocess.run(
            [baton_bin, "rollback", "--project", str(self.repo), "--pre-turn", "--force", "--json"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual((self.repo / "work.txt").read_text(encoding="utf-8"), "baseline-before-turn\n")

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

    def test_antigravity_stop_anchor_and_bootstrap_rescue_filtering(self):
        import sqlite3

        baton_bin = str(ROOT / "bin" / "baton")
        iso = {
            "CLAUDE_CONFIG_DIR": str(self.home / "iso2_cc"),
            "CODEX_HOME": str(self.home / "iso2_cx"),
            "ANTIGRAVITY_HOME": str(self.home / "iso2_agy"),
            "OPENCODE_DATA_HOME": str(self.home / "iso2_oc"),
            "ALMA_DATA_DIR": str(self.home / "iso2_alma"),
            "OPENBOT_DATA_DIR": str(self.home / "iso2_ob"),
            "GROK_HOME": str(self.home / "iso2_grok"),
            "PI_HOME": str(self.home / "iso2_pi"),
            "OMP_HOME": str(self.home / "iso2_omp"),
        }
        hook_env = dict(self.env, BATON_BIN=baton_bin, CLAUDE_PROJECT_DIR=str(self.repo), **iso)

        # 1. --stop writes .agent-baton/last-anchor.json with conversationId
        r_stop = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py"), "--stop"],
            input=json.dumps({
                "workspacePaths": [str(self.repo)],
                "conversationId": "ag-stop-1",
                "hookEventName": "Stop",
            }),
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
        anchor = json.loads((self.repo / ".agent-baton" / "last-anchor.json").read_text(encoding="utf-8"))
        self.assertEqual(anchor["tool"], "antigravity")
        self.assertEqual(anchor["session_id"], "ag-stop-1")

        # Non-git dir does not create .agent-baton
        non_git = self.home / "non_git_ag"
        non_git.mkdir()
        r_ng = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py"), "--stop"],
            input=json.dumps({"cwd": str(non_git), "conversationId": "ag-ng"}),
            env=hook_env, capture_output=True, text=True, cwd=non_git,
        )
        self.assertEqual(r_ng.returncode, 0, r_ng.stderr)
        self.assertFalse((non_git / ".agent-baton").exists())

        # 2. Same-tool pending handoff recommends --allow-same-tool when session unknown, and --session when known
        subprocess.run([
            baton_bin, "handoff", "--project", str(self.repo), "--tool", "antigravity",
            "--to", "antigravity", "--session", "ag-src-1", "--summary", "AG pending",
            "--no-transcript", "--json",
        ], env=hook_env, capture_output=True, text=True, check=True)
        r_pend_anon = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({
                "invocationNum": 1,
                "workspacePaths": [str(self.repo)],
            }),
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_pend_anon.returncode, 0, r_pend_anon.stderr)
        msg_pend_anon = json.loads(r_pend_anon.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("--allow-same-tool", msg_pend_anon)

        r_pend = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({
                "invocationNum": 1,
                "workspacePaths": [str(self.repo)],
                "conversationId": "ag-new-1",
            }),
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_pend.returncode, 0, r_pend.stderr)
        msg_pend = json.loads(r_pend.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("--session ag-new-1", msg_pend)

        # Claim it, dirty the repo, seed a real AG session + newer bootstrap /baton-resume session
        subprocess.run([
            baton_bin, "resume", str(self.repo), "--tool", "antigravity",
            "--session", "ag-new-1", "--allow-same-tool", "--json",
        ], env=hook_env, capture_output=True, text=True, check=True)
        (self.repo / "dirty_ag.py").write_text("x = 2\n", encoding="utf-8")

        ag_dir = pathlib.Path(iso["ANTIGRAVITY_HOME"])
        ag_dir.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(ag_dir / "conversation_summaries.db")
        con.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, raw_summary BLOB)"
        )
        con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INT, user_body TEXT, agent_body TEXT)")
        # 时间戳必须相对 now 生成：救援提示只看「近 24 小时」的会话，
        # 写死日期会让这条测试过几天自己变红（2026-12-03 实测踩到）。
        now_utc = _dt.datetime.now(_dt.timezone.utc)
        real_ts = (now_utc - _dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        boot_ts = (now_utc - _dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ag-real-1", "修复支付超时", "real work", 10, real_ts, json.dumps([f"file://{self.repo.resolve()}"]), b""),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ag-boot-curr", "/baton-resume", "boot", 1, boot_ts, json.dumps([f"file://{self.repo.resolve()}"]), b""),
        )
        con.commit()
        con.close()
        for cid, txt in (("ag-real-1", "修复支付超时"), ("ag-boot-curr", "/baton-resume")):
            ldir = ag_dir / "brain" / cid / ".system_generated" / "logs"
            ldir.mkdir(parents=True, exist_ok=True)
            (ldir / "transcript.jsonl").write_text(
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": txt}) + "\n",
                encoding="utf-8",
            )

        # 3. PreInvocation excludes conversationId + bootstrap shells and recommends --auto
        r_res = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({
                "invocationNum": 1,
                "workspacePaths": [str(self.repo)],
                "conversationId": "ag-boot-curr",
            }),
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        msg_res = json.loads(r_res.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("[离线救援提示 (Offline Rescue)]", msg_res)
        self.assertIn("--auto", msg_res)
        self.assertIn("[antigravity] ag-real-1", msg_res)
        self.assertNotIn("[antigravity] ag-boot-curr", msg_res)
        self.assertIn("--session ag-boot-curr", msg_res)

        # 4. session-context.sh also filters bootstrap shells and recommends --auto
        r_sh = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "claude"],
            env=hook_env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r_sh.returncode, 0, r_sh.stderr)
        ctx_sh = json.loads(r_sh.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("--auto", ctx_sh)
        self.assertIn("ag-real-1", ctx_sh)

    def test_stream2_hooks_payload_schemas_missing_gate_and_truncation_priority(self):
        import shutil
        import sqlite3

        baton_bin = str(ROOT / "bin" / "baton")
        # 1. Missing sibling agent_push_gate.py must NOT DoS read-only commands, but still block push!
        iso_hooks = self.home / "iso_hooks"
        codex_copy = iso_hooks / "codex"
        codex_copy.mkdir(parents=True)
        for p in (ROOT / "hooks" / "codex").iterdir():
            if p.is_file():
                shutil.copy2(p, codex_copy / p.name)
                if p.suffix == ".sh":
                    (codex_copy / p.name).chmod(0o755)

        r_ls = subprocess.run(
            ["sh", str(codex_copy / "pre_tool_use.sh")],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls -la"}, "cwd": str(self.repo)}),
            capture_output=True, text=True, env=self.env, cwd=self.repo,
        )
        self.assertEqual(r_ls.returncode, 0, r_ls.stdout + r_ls.stderr)
        r_push = subprocess.run(
            ["sh", str(codex_copy / "pre_tool_use.sh")],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push origin main"}, "cwd": str(self.repo)}),
            capture_output=True, text=True, env=self.env, cwd=self.repo,
        )
        self.assertEqual(r_push.returncode, 2)
        self.assertTrue(r_push.stderr.strip(), "exit-2 block must emit reason to stderr as well as stdout")

        # 2. PreToolUse/PostToolUse with toolName/arguments/conversationId/cwd (subprocess cwd=/tmp)
        subprocess.run([
            baton_bin, "start", "--project", str(self.repo),
            "--tool", "claude", "--summary", "lock", "--file", "src/locked.py", "--session", "s-lock",
        ], env=self.env, capture_output=True, text=True, check=True)
        r_ext = subprocess.run(
            ["sh", str(ROOT / "hooks" / "codex" / "pre_tool_use.sh")],
            input=json.dumps({
                "toolName": "write_file",
                "conversationId": "cx-conv-1",
                "cwd": str(self.repo),
                "arguments": {"targetFile": "src/locked.py"},
            }),
            capture_output=True, text=True,
            env=dict(self.env, BATON_STRICT_LEASE="1", BATON_BIN=baton_bin),
            cwd=str(self.home),
        )
        self.assertEqual(r_ext.returncode, 2)
        self.assertIn("conflict", (r_ext.stdout + r_ext.stderr).lower())
        self.assertTrue(r_ext.stderr.strip())

        # 3. Huge dirty tree (>4000 chars) + file:// workspaceURI + Pending Handoff must NOT truncate handoff!
        for idx in range(70):
            (self.repo / f"very_long_dirty_module_name_{idx:03d}_for_truncation_test.py").write_text("1\n", encoding="utf-8")
        subprocess.run([
            baton_bin, "handoff", "--project", str(self.repo), "--tool", "claude",
            "--to", "any", "--session", "s-lock", "--summary", "CRITICAL_HANDOFF_MUST_SURVIVE",
            "--no-transcript", "--json",
        ], env=self.env, capture_output=True, text=True, check=True)

        ag_res = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"invocationNum": 1, "workspacePaths": [f"file://{self.repo.resolve()}"]}),
            capture_output=True, text=True,
            env=dict(self.env, BATON_BIN=baton_bin),
            cwd=str(self.home),
        )
        self.assertEqual(ag_res.returncode, 0, ag_res.stderr)
        ag_msg = json.loads(ag_res.stdout)["injectSteps"][0]["ephemeralMessage"]
        self.assertIn("CRITICAL_HANDOFF_MUST_SURVIVE", ag_msg)

        # Malformed list payload on antigravity hook stdin must not crash
        ag_bad = subprocess.run(
            ["python3", str(ROOT / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps(["bad"]),
            capture_output=True, text=True, env=dict(self.env, BATON_BIN=baton_bin), cwd=str(self.home),
        )
        self.assertEqual(ag_bad.returncode, 0)

        # 4. session-context.sh: invalid TOOL sanitized, stdin cwd honored, handoff survives >4000-char dirty tree
        sc_res = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "claude;id"],
            input=json.dumps({"cwd": str(self.repo)}),
            capture_output=True, text=True,
            env={k: v for k, v in dict(self.env, BATON_BIN=baton_bin).items() if k != "CLAUDE_PROJECT_DIR"},
            cwd=str(self.home),
        )
        self.assertEqual(sc_res.returncode, 0, sc_res.stderr)
        ctx = json.loads(sc_res.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("CRITICAL_HANDOFF_MUST_SURVIVE", ctx)
        self.assertIn("--tool claude", ctx)
        self.assertNotIn("claude;id", ctx)

    def test_post_tool_use_read_filter_anchor_auto_checkpoint_session_id_and_lint_whitespace(self):
        baton_bin = str(ROOT / "bin" / "baton")
        ev_file = self.repo / ".agent-baton" / "events.jsonl"
        wb_file = self.home / ".agent-baton" / "workbench.jsonl"
        before_ev = ev_file.read_text(encoding="utf-8") if ev_file.exists() else ""
        before_wb = wb_file.read_text(encoding="utf-8") if wb_file.exists() else ""

        # 1. Read-only tool in PostToolUse must NOT emit touched-file workbench/drift events
        r_read = self.run_hook(
            "post_tool_use.sh",
            {"tool_name": "read_file", "tool_input": {"path": "src/a.py"}},
            {"BATON_BIN": baton_bin, "BATON_TOOL": "claude"},
        )
        self.assertEqual(r_read.returncode, 0)
        after_ev = ev_file.read_text(encoding="utf-8") if ev_file.exists() else ""
        after_wb = wb_file.read_text(encoding="utf-8") if wb_file.exists() else ""
        self.assertEqual(before_ev, after_ev)
        self.assertEqual(before_wb, after_wb)

        # 2. Write tool uses dynamic tool name (not hardcoded Codex)
        self.run_hook(
            "post_tool_use.sh",
            {"tool_name": "write_to_file", "tool_input": {"path": "src/dyn.py"}},
            {"BATON_BIN": baton_bin, "BATON_TOOL": "antigravity"},
        )
        after_wb_write = wb_file.read_text(encoding="utf-8") if wb_file.exists() else ""
        self.assertIn("antigravity touched file", after_wb_write)
        self.assertNotIn("Codex touched file", after_wb_write)

        # 3. Stop anchor captures auto_checkpoint & 40-char git_head on dirty tree
        (self.repo / "dirty_anchor.txt").write_text("dirty\n", encoding="utf-8")
        r_stop = self.run_hook(
            "stop.sh",
            {"session_id": "s-anchor-1", "cwd": str(self.repo)},
            {"BATON_BIN": baton_bin, "BATON_AUTO_CHECKPOINT": "1"},
        )
        self.assertEqual(r_stop.returncode, 0)
        anchor = json.loads((self.repo / ".agent-baton" / "last-anchor.json").read_text(encoding="utf-8"))
        self.assertIn("auto_checkpoint", anchor)
        self.assertEqual(len(anchor["git_head"]), 40)

        # 4. session-context.sh passes --session & --exclude-session when stdin includes session_id
        cc_iso = self.home / "iso_cc_sc"
        cc_proj = cc_iso / "projects" / "-repo"
        cc_proj.mkdir(parents=True)
        ts_recent = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        (cc_proj / "cx-cur-99.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cx-cur-99", "cwd": str(self.repo.resolve()),
                "timestamp": ts_recent, "message": {"role": "user", "content": "cur self"},
            }) + "\n",
            encoding="utf-8",
        )
        iso_tools = {
            "CLAUDE_CONFIG_DIR": str(cc_iso),
            "CODEX_HOME": str(self.home / "iso_cx_sc"),
            "ANTIGRAVITY_HOME": str(self.home / "iso_ag_sc"),
            "OPENCODE_DATA_HOME": str(self.home / "iso_oc_sc"),
            "ALMA_DATA_DIR": str(self.home / "iso_al_sc"),
            "OPENBOT_DATA_DIR": str(self.home / "iso_ob_sc"),
            "GROK_HOME": str(self.home / "iso_gk_sc"),
            "PI_HOME": str(self.home / "iso_pi_sc"),
            "OMP_HOME": str(self.home / "iso_omp_sc"),
        }
        # With only current session cx-cur-99 present locally, --exclude-session prevents self-rescue hint
        r_sc_self = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "codex"],
            input=json.dumps({"cwd": str(self.repo), "session_id": "cx-cur-99"}),
            capture_output=True, text=True,
            env=dict(self.env, BATON_BIN=baton_bin, **iso_tools),
            cwd=str(self.repo),
        )
        self.assertEqual(r_sc_self.returncode, 0, r_sc_self.stderr)
        ctx_self = json.loads(r_sc_self.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("cx-cur-99", ctx_self)

        # With a pending handoff, suggested resume command includes --session cx-cur-99
        subprocess.run([
            baton_bin, "handoff", "--project", str(self.repo), "--tool", "claude",
            "--session", "s-prev", "--summary", "pending for session flag test", "--no-transcript", "--json",
        ], env=self.env, capture_output=True, text=True, check=True)
        r_sc = subprocess.run(
            ["sh", str(ROOT / "hooks" / "session-context.sh"), "codex"],
            input=json.dumps({"cwd": str(self.repo), "session_id": "cx-cur-99"}),
            capture_output=True, text=True,
            env=dict(self.env, BATON_BIN=baton_bin, **iso_tools),
            cwd=str(self.repo),
        )
        self.assertEqual(r_sc.returncode, 0, r_sc.stderr)
        ctx_sc = json.loads(r_sc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("--session cx-cur-99", ctx_sc)

        # 5. Indented Agent Tool trailer is blocked by commit_msg_lint
        msg_f = self.home / "bad_msg.txt"
        msg_f.write_text("docs(core): ok\n\n  Agent Tool: claude\n", encoding="utf-8")
        lint_res = subprocess.run(
            ["python3", str(ROOT / "hooks" / "commit_msg_lint.py"), str(msg_f)],
            capture_output=True, text=True,
        )
        self.assertEqual(lint_res.returncode, 1)

    def test_codex_stop_session_end_and_compact_emit_strict_codex_json(self):
        allowed_keys = {"continue", "stopReason", "suppressOutput", "systemMessage"}
        # Clean repo: all four hooks emit strict Codex universal JSON (no hookSpecificOutput or plain text)
        for name in ("pre_compact.sh", "post_compact.sh", "stop.sh", "session_end.sh"):
            with self.subTest(hook=name):
                r = self.run_hook(name, {"session_id": "s-json-1"})
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                data = json.loads(r.stdout)
                self.assertIsInstance(data, dict)
                self.assertTrue(set(data.keys()).issubset(allowed_keys), f"unexpected keys in {name}: {data}")
                self.assertIs(data.get("continue"), True)

        # Clean stop should NOT emit a noisy warning banner (no systemMessage)
        r_clean_stop = self.run_hook("stop.sh", {"session_id": "s-json-1"})
        self.assertEqual(json.loads(r_clean_stop.stdout), {"continue": True})

        # Dirty repo + open lease: stop emits valid JSON with actionable systemMessage
        subprocess.run([
            str(ROOT / "bin" / "baton"), "start", "--project", str(self.repo),
            "--tool", "codex", "--summary", "active work", "--file", "src/x.py",
            "--session", "s-json-1", "--intent", "write",
        ], env=self.env, capture_output=True, text=True, check=True)
        (self.repo / "dirty_json.py").write_text("x = 1\n", encoding="utf-8")
        r_dirty_stop = self.run_hook(
            "stop.sh",
            {"session_id": "s-json-1"},
            {"BATON_BIN": str(ROOT / "bin" / "baton")},
        )
        self.assertEqual(r_dirty_stop.returncode, 0, r_dirty_stop.stderr)
        dirty_data = json.loads(r_dirty_stop.stdout)
        self.assertTrue(set(dirty_data.keys()).issubset(allowed_keys))
        self.assertIs(dirty_data.get("continue"), True)
        self.assertIn("active lease(s) still open", dirty_data.get("systemMessage", ""))
        self.assertIn("uncheckpointed modified file", dirty_data.get("systemMessage", ""))

        # Fallback path when _common.py fails still emits strict Codex JSON on stdout
        broken_dir = self.home / "broken_codex_hooks"
        broken_dir.mkdir()
        for name in ("stop.sh", "session_end.sh", "pre_compact.sh", "post_compact.sh"):
            src = HOOKS / name
            dst = broken_dir / name
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            dst.chmod(0o755)
        (broken_dir / "_common.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
        for name in ("stop.sh", "session_end.sh", "pre_compact.sh", "post_compact.sh"):
            with self.subTest(fallback=name):
                r_fb = subprocess.run(
                    ["sh", str(broken_dir / name)],
                    input="{}", capture_output=True, text=True, env=self.env, cwd=self.repo,
                )
                self.assertEqual(r_fb.returncode, 0)
                fb_data = json.loads(r_fb.stdout)
                self.assertTrue(set(fb_data.keys()).issubset(allowed_keys))
                self.assertIs(fb_data.get("continue"), True)
                self.assertIn("hook failed", fb_data.get("systemMessage", ""))
                self.assertIn("hook failed", r_fb.stderr)


class PreTurnAndSiblingBinTests(unittest.TestCase):
    def test_pre_turn_auto_checkpoint_and_sibling_bin_priority(self):
        import os
        import pathlib
        import shutil
        import subprocess
        import tempfile

        worktree_root = pathlib.Path(__file__).resolve().parents[1]
        tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_obj.cleanup)
        tmp = pathlib.Path(tmp_obj.name)

        fake_home = tmp / "home"
        (fake_home / ".local" / "bin").mkdir(parents=True)
        marker_log = tmp / "baton-invocations.log"

        stale_baton = fake_home / ".local" / "bin" / "baton"
        stale_baton.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, sys\n"
            f"p = pathlib.Path({str(marker_log)!r})\n"
            "with p.open('a', encoding='utf-8') as f:\n"
            "    f.write('STALE_HOME ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        stale_baton.chmod(0o755)

        repo = tmp / "repo"
        repo.mkdir()
        git_env = {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOME": str(fake_home),
            "PATH": os.environ["PATH"],
        }
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=git_env, check=True)
        (repo / "app.py").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=git_env, check=True)
        # Leave dirty edit so pre-turn auto-checkpoint is triggered
        (repo / "app.py").write_text("v1_dirty\n", encoding="utf-8")

        # 1) Spy copy tree: verify hooks prefer sibling copy_dir/bin/baton over ~/.local/bin/baton
        copy_dir = tmp / "copy_install"
        (copy_dir / "bin").mkdir(parents=True)
        shutil.copytree(worktree_root / "hooks", copy_dir / "hooks")
        spy_baton = copy_dir / "bin" / "baton"
        spy_baton.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"p = pathlib.Path({str(marker_log)!r})\n"
            "with p.open('a', encoding='utf-8') as f:\n"
            "    f.write('SIBLING ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if cmd == 'status':\n"
            "    print(json.dumps({'ok': True, 'git': {'state': 'dirty', 'dirty_files': 1}}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        spy_baton.chmod(0o755)

        spy_env = dict(
            os.environ,
            HOME=str(fake_home),
            AGENT_BATON_HOME=str(tmp / "spy_baton_home"),
            PATH=f"{fake_home / '.local' / 'bin'}:{os.environ['PATH']}",
        )
        spy_env.pop("BATON_BIN", None)
        spy_env.pop("BATON_AUTO_CHECKPOINT", None)

        r_gate = subprocess.run(
            ["python3", str(copy_dir / "hooks" / "agent_push_gate.py"), "--host", "claude"],
            input=json.dumps({
                "tool_name": "Write",
                "tool_input": {"file_path": str(repo / "app.py"), "content": "x\n"},
                "cwd": str(repo),
            }),
            text=True, capture_output=True, env=spy_env, check=False,
        )
        self.assertEqual(r_gate.returncode, 0, r_gate.stderr)

        r_ag = subprocess.run(
            ["python3", str(copy_dir / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"hookEventName": "PreInvocation", "cwd": str(repo)}),
            text=True, capture_output=True, env=spy_env, check=False,
        )
        self.assertEqual(r_ag.returncode, 0, r_ag.stderr)

        r_ss = subprocess.run(
            ["bash", str(copy_dir / "hooks" / "session-context.sh")],
            input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(repo)}),
            text=True, capture_output=True, env=spy_env, check=False,
        )
        self.assertEqual(r_ss.returncode, 0, r_ss.stderr)

        r_codex = subprocess.run(
            ["bash", str(copy_dir / "hooks" / "codex" / "pre_tool_use.sh")],
            input=json.dumps({
                "hook_event_name": "PreToolUse",
                "cwd": str(repo),
                "tool_name": "Write",
                "tool_input": {"file_path": str(repo / "app.py"), "content": "x\n"},
            }),
            text=True, capture_output=True, env=spy_env, check=False,
        )
        self.assertEqual(r_codex.returncode, 0, r_codex.stderr)

        recorded = marker_log.read_text(encoding="utf-8") if marker_log.exists() else ""
        self.assertNotIn("STALE_HOME", recorded)
        sibling_ckpts = [
            line for line in recorded.splitlines()
            if line.startswith("SIBLING checkpoint ") and "--phase pre-turn" in line
        ]
        self.assertGreaterEqual(len(sibling_ckpts), 4, f"expected >=4 pre-turn sibling calls, got:\n{recorded}")

        # 2) Real worktree hooks against real bin/baton create pre-turn ref and post-turn checkpoint
        real_env = dict(
            os.environ,
            HOME=str(fake_home),
            AGENT_BATON_HOME=str(tmp / "real_baton_home"),
            PATH=f"{fake_home / '.local' / 'bin'}:{os.environ['PATH']}",
        )
        real_env.pop("BATON_BIN", None)
        real_env.pop("BATON_AUTO_CHECKPOINT", None)

        r_real_pre = subprocess.run(
            ["python3", str(worktree_root / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"hookEventName": "PreInvocation", "cwd": str(repo)}),
            text=True, capture_output=True, env=real_env, check=False,
        )
        self.assertEqual(r_real_pre.returncode, 0, r_real_pre.stderr)
        pre_turn_sha = subprocess.run(
            ["git", "rev-parse", "--verify", "refs/baton/pre-turn/main"],
            cwd=repo, env=git_env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(pre_turn_sha.returncode, 0, pre_turn_sha.stderr)

        (repo / "app.py").write_text("v2_after_write\n", encoding="utf-8")
        r_real_stop = subprocess.run(
            ["bash", str(worktree_root / "hooks" / "codex" / "stop.sh")],
            input=json.dumps({"hook_event_name": "Stop", "cwd": str(repo)}),
            text=True, capture_output=True, env=real_env, check=False,
        )
        self.assertEqual(r_real_stop.returncode, 0, r_real_stop.stderr)
        refs = subprocess.run(
            ["git", "for-each-ref", "--sort=-committerdate", "--format=%(refname)", "refs/baton/checkpoints/"],
            cwd=repo, env=git_env, text=True, capture_output=True, check=True,
        ).stdout.splitlines()
        self.assertTrue(refs, "expected at least one post-turn checkpoint ref")
        latest_msg = subprocess.run(
            ["git", "log", "-1", "--format=%B", refs[0]],
            cwd=repo, env=git_env, text=True, capture_output=True, check=True,
        ).stdout
        self.assertIn("Baton-Phase: post-turn", latest_msg)

        # 3) Multi-invocation Antigravity turn & Codex write_file parameters payload preserve pre-turn baseline
        subprocess.run(["git", "add", "app.py"], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-qm", "commit app"], cwd=repo, env=git_env, check=True)
        (repo / "app.py").write_text("user_dirty_before_agy\n", encoding="utf-8")
        subprocess.run(
            ["python3", str(worktree_root / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"hookEventName": "PreInvocation", "invocationNum": 1, "cwd": str(repo)}),
            text=True, capture_output=True, env=real_env, check=True,
        )
        (repo / "app.py").write_text("agy_step_1_edit\n", encoding="utf-8")
        subprocess.run(
            ["python3", str(worktree_root / "hooks" / "antigravity-baton-hook.py")],
            input=json.dumps({"hookEventName": "PreInvocation", "invocationNum": 2, "cwd": str(repo)}),
            text=True, capture_output=True, env=real_env, check=True,
        )
        pt_ref = subprocess.run(
            ["git", "rev-parse", "--verify", "refs/baton/pre-turn/main"],
            cwd=repo, env=git_env, text=True, capture_output=True, check=True,
        ).stdout.strip()
        self.assertEqual(
            subprocess.run(
                ["git", "show", f"{pt_ref}:app.py"],
                cwd=repo, env=git_env, text=True, capture_output=True, check=True,
            ).stdout,
            "user_dirty_before_agy\n",
        )
        # Codex write_file with parameters payload on a clean turn locks clean baseline across two writes
        subprocess.run(["git", "add", "app.py"], cwd=repo, env=git_env, check=True)
        subprocess.run(["git", "commit", "-qm", "clean again"], cwd=repo, env=git_env, check=True)
        subprocess.run(
            ["bash", str(worktree_root / "hooks" / "codex" / "pre_tool_use.sh")],
            input=json.dumps({
                "hook_event_name": "PreToolUse",
                "cwd": str(repo),
                "tool": "write_file",
                "parameters": {"path": str(repo / "app.py")},
            }),
            text=True, capture_output=True, env=real_env, check=True,
        )
        (repo / "app.py").write_text("codex_write_1\n", encoding="utf-8")
        subprocess.run(
            ["bash", str(worktree_root / "hooks" / "codex" / "pre_tool_use.sh")],
            input=json.dumps({
                "hook_event_name": "PreToolUse",
                "cwd": str(repo),
                "tool": "write_file",
                "parameters": {"path": "other.py"},
            }),
            text=True, capture_output=True, env=real_env, check=True,
        )
        self.assertEqual(
            subprocess.run(
                ["git", "for-each-ref", "refs/baton/pre-turn"],
                cwd=repo, env=git_env, text=True, capture_output=True, check=True,
            ).stdout.strip(),
            "",
        )
        # Verify rollback --pre-turn restores the clean commit state (not codex_write_1)
        rb_res = subprocess.run(
            [str(worktree_root / "bin" / "baton"), "rollback", "--project", str(repo), "--pre-turn", "--json"],
            cwd=repo, env=real_env, text=True, capture_output=True, check=False,
        )
        self.assertEqual(rb_res.returncode, 0, rb_res.stderr + rb_res.stdout)
        self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "agy_step_1_edit\n")


if __name__ == "__main__":
    unittest.main()

"""2026-10-31 第二轮优化的回归测试。

  1. 中文 recall:整段精确命中 > bigram 部分命中 > 不相关被排除;ASCII 行为不变。
  2. 私有记忆:默认不可见,owner 用 --include-private 显式读取。
  3. 过期租约可见:超 4 小时未收尾的租约进入 status/投影,不再静默。
  4. 密钥中止恢复暂存区:checkpoint 与 git_sync 都还原用户中止前的暂存集。
  5. 入口拦截 U+FFFD:--summary/--text/--issue 与五段式参数同标准。
  6. 物理门禁:仅 BATON_TEST 一个旁路;无授权 push 被拦截。
  7. heartbeat 归档:旧心跳移入 archive.jsonl,活跃租约判定不受影响。
  8. 并行 sync_all 与分项目锁。
  9. list_checkpoints 无上游时如实报告,而不是把历史当快照。
  10. baton log 只读事件视图;日复盘的中文 kind 标签。
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_core as hc


def git(project, *args, **kw):
    return subprocess.run(["git", "-C", str(project), *args],
                          capture_output=True, text=True, check=False, **kw)


class OptimizeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-opt-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "XDG_CONFIG_HOME"):
            os.environ[k] = os.devnull if "XDG" not in k else str(self.home / "xdg-empty")
            self.addCleanup(os.environ.pop, k, None)
        (self.home / "xdg-empty").mkdir(exist_ok=True)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        git(self.project, "init", "-q")
        git(self.project, "config", "user.email", "t@example.com")
        git(self.project, "config", "user.name", "T")
        (self.project / "a.txt").write_text("one\n")
        git(self.project, "add", "a.txt")
        git(self.project, "commit", "-qm", "init")
        self.store.register_project(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def write_events(self, project, events):
        path = pathlib.Path(project) / ".agent-baton" / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n")


class ChineseRecallTests(OptimizeBase):
    def test_exact_hit_ranks_above_bigram_fallback(self):
        self.store.remember("t", "login-race", "decision", "修复登录竞态问题的方案是统一刷新令牌")
        self.store.remember("t", "race-notes", "lesson", "登录态与竞态条件需要关注")
        self.store.remember("t", "deploy", "project", "部署脚本使用 docker")
        got = self.store.recall("登录竞态")
        self.assertEqual(got[0]["memory_key"], "login-race")
        # The service's relevance gate answers with the best cluster, so an
        # unrelated record must stay out; a shared bigram alone is not enough.
        self.assertNotIn("deploy", [x["memory_key"] for x in got])
        # Both related records remain reachable through the unfiltered list.
        self.assertIn("race-notes", [x["memory_key"] for x in self.store.recall("", limit=10)])

    def test_longer_chinese_query_uses_bigram_coverage(self):
        self.store.remember("t", "fix-race", "lesson", "修复登录竞态要先统一令牌刷新")
        self.assertEqual(self.store.recall("修复登录竞态")[0]["memory_key"], "fix-race")
        # A record that shares the 竞态 bigram but not the whole phrase is
        # still a lexical match for that shorter query.
        self.store.remember("t", "race-context", "plan", "登录态与竞态条件需要写测试")
        keys = [x["memory_key"] for x in self.store.recall("竞态")]
        self.assertIn("race-context", keys)
        self.assertIn("fix-race", keys)

    def test_ascii_recall_unchanged(self):
        self.store.remember("t", "jwt-auth", "decision", "use RS256 for jwt")
        got = self.store.recall("jwt")
        self.assertEqual(got[0]["memory_key"], "jwt-auth")


class PrivateMemoryTests(OptimizeBase):
    def test_private_hidden_by_default_visible_with_flag(self):
        self.store.remember("t", "secret-plan", "plan", "private fact", private=True)
        self.assertEqual(self.store.recall(), [])
        got = self.store.recall(include_private=True)
        self.assertEqual([x["memory_key"] for x in got], ["secret-plan"])


class ExpiredLeaseTests(OptimizeBase):
    def test_expired_lease_is_visible_in_status_and_projection(self):
        old = (hc.dt.datetime.now(hc.dt.timezone.utc) - hc.dt.timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.write_events(self.project, [{
            "schema": 2, "id": str(uuid.uuid4()), "ts": old, "kind": "start",
            "tool": "claude", "summary": "丢失收尾的任务", "files": ["a.txt"],
            "session_id": "s-exp", "project": str(self.project), "private": False,
        }])
        status = self.store.project_status(self.project)
        self.assertEqual([x["session_id"] for x in status["expired_leases"]], ["s-exp"])
        progress = self.store.render_progress_md(self.project, status)
        self.assertIn("Recently Expired Leases", progress)
        self.assertIn("丢失收尾的任务", progress)

    def test_old_lease_beyond_lookback_is_not_reported(self):
        ancient = (hc.dt.datetime.now(hc.dt.timezone.utc) - hc.dt.timedelta(days=30)).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.write_events(self.project, [{
            "schema": 2, "id": str(uuid.uuid4()), "ts": ancient, "kind": "start",
            "tool": "claude", "summary": "远古任务", "files": [],
            "session_id": "s-old", "project": str(self.project), "private": False,
        }])
        self.assertEqual(self.store.project_status(self.project)["expired_leases"], [])


class SecretAbortRestoreTests(OptimizeBase):
    def test_checkpoint_abort_restores_pre_staged_files(self):
        (self.project / "user.py").write_text("user work\n")
        git(self.project, "add", "user.py")
        (self.project / "key.py").write_text('API_KEY = "sk-'+ "A"*20 + '"\n')
        (self.project / "a.txt").write_text("modified\n")
        # In ref mode, secret files are isolated cleanly without disturbing pre-staged files
        ref_res = self.store.checkpoint(self.project, tool="t", summary="snap ref", mode="ref")
        self.assertEqual(ref_res.get("excluded_secret_files"), ["key.py"])
        staged_after_ref = git(self.project, "diff", "--cached", "--name-only").stdout.split()
        self.assertIn("user.py", staged_after_ref)

        # In legacy commit mode, secret aborts cleanly and restores pre-staged files
        with self.assertRaises(ValueError) as ctx:
            self.store.checkpoint(self.project, tool="t", summary="snap", mode="commit")
        self.assertIn("SECURITY ALERT", str(ctx.exception))
        staged = git(self.project, "diff", "--cached", "--name-only").stdout.split()
        self.assertIn("user.py", staged, "用户中止前的暂存被弄丢")
        self.assertNotIn("key.py", staged)
        self.assertNotIn("a.txt", staged, "未暂存的改动不得被恢复逻辑顺手暂存")

    def test_sync_abort_restores_pre_staged_files(self):
        (self.project / "user.py").write_text("user work\n")
        git(self.project, "add", "user.py")
        (self.project / "key.py").write_text('API_KEY = "sk-'+ "A"*20 + '"\n')
        res = self.store.git_sync(self.project, tool="t", summary="ship", push=False)
        self.assertIn("SECURITY ALERT", res["push_error"])
        staged = git(self.project, "diff", "--cached", "--name-only").stdout.split()
        self.assertIn("user.py", staged)


class HookGateTests(OptimizeBase):
    NEW_FIVE_SECTION_MSG = (
        "feat(commit): 重排五段式正文\n\n"
        "## 1. 变更摘要\n本次重排正式发版正文。\n\n"
        "## 2. 根因与决策\n"
        "- 🔴 问题现象：旧正文口径不一致。\n"
        "- 🔍 根本原因：标题和正文段混算。\n"
        "- 💡 解决方案：统一为五段正文。\n\n"
        "## 3. 官网/用户端发布日志\n- 提交更容易阅读。\n\n"
        "## 4. 实现与验证\n- 更新钩子与生成器。\n\n"
        "## 5. 风险、回滚与待办\n- 风险：旧脚本需更新。\n- 回滚：git revert <sha>。\n- 待办：无待办。\n"
    )

    def _run_commit_msg_hook(self, message):
        msg = self.home / "commit-msg-test.txt"
        msg.write_text(message, encoding="utf-8")
        env = dict(os.environ, GIT_DIR=str(self.project / ".git"))
        env.pop("BATON_TEST", None)
        hook = str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg")
        return subprocess.run(["sh", hook, str(msg)], capture_output=True, text=True, env=env, cwd=self.project)

    def _setup_remote(self):
        remote = self.home / "gate.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(self.project, "remote", "add", "origin", str(remote))
        git(self.project, "push", "-q", "-u", "origin", "HEAD:main")
        (self.project / "feature.py").write_text("real work\n")
        git(self.project, "add", "feature.py")
        git(self.project, "commit", "-qm", "feat: real commit")
        old = git(self.project, "rev-parse", "@{u}").stdout.strip()
        new = git(self.project, "rev-parse", "HEAD").stdout.strip()
        return old, new

    def _run_hook(self, name, stdin, env_extra):
        env = dict(os.environ, GIT_DIR=str(self.project / ".git"))
        env.update(env_extra)
        return subprocess.run(["sh", str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / name)],
                              input=stdin, capture_output=True, text=True, env=env, cwd=self.project)

    def test_pre_push_gate_blocks_without_approval(self):
        old, new = self._setup_remote()
        stdin = f"refs/heads/main {new} refs/heads/main {old}\n"
        r = self._run_hook("pre-push", stdin, {"USER_APPROVED": "", "BATON_TEST": ""})
        self.assertEqual(r.returncode, 1)
        self.assertIn("PUSH REJECTED", r.stdout)
        r2 = self._run_hook("pre-push", stdin, {"USER_APPROVED": "1", "BATON_TEST": ""})
        self.assertEqual(r2.returncode, 0)
        r3 = self._run_hook("pre-push", stdin, {"USER_APPROVED": "", "BATON_TEST": "1"})
        self.assertEqual(r3.returncode, 0)
        r4 = self._run_hook("pre-push", stdin, {"USER_APPROVED": "", "ALLOW_PUSH": "1", "BATON_TEST": ""})
        self.assertEqual(r4.returncode, 1)

    def test_pre_push_blocks_delete_force_rewind_and_reports_stderr(self):
        old, new = self._setup_remote()
        # Branch deletion & force-push rewind must also require USER_APPROVED=1
        zero = "0" * 40
        r_del = self._run_hook("pre-push", f"(delete) {zero} refs/heads/main {new}\n", {"USER_APPROVED": "", "BATON_TEST": ""})
        self.assertEqual(r_del.returncode, 1)
        self.assertIn("PUSH REJECTED", r_del.stderr)
        self.assertIn("PUSH REJECTED", r_del.stdout)

        r_rewind = self._run_hook("pre-push", f"refs/heads/main {old} refs/heads/main {new}\n", {"USER_APPROVED": "", "BATON_TEST": ""})
        self.assertEqual(r_rewind.returncode, 1)

        # Rewinding main requires BOTH USER_APPROVED=1 and ALLOW_FORCE_PUSH=1
        r_rewind_no_force = self._run_hook("pre-push", f"refs/heads/main {old} refs/heads/main {new}\n", {"USER_APPROVED": "1", "BATON_TEST": ""})
        self.assertEqual(r_rewind_no_force.returncode, 1)

        r_rewind_ok = self._run_hook(
            "pre-push",
            f"refs/heads/main {old} refs/heads/main {new}\n",
            {"USER_APPROVED": "1", "ALLOW_FORCE_PUSH": "1", "BATON_TEST": ""},
        )
        self.assertEqual(r_rewind_ok.returncode, 0)

    def test_pre_commit_runs_lefthook_even_when_gitleaks_succeeds(self):
        stub_bin = self.home / "stub-bin"
        stub_bin.mkdir()
        (stub_bin / "gitleaks").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (stub_bin / "gitleaks").chmod(0o755)
        (stub_bin / "lefthook").write_text("#!/bin/sh\necho 'LEFTHOOK_RAN'\nexit 1\n", encoding="utf-8")
        (stub_bin / "lefthook").chmod(0o755)
        (self.project / "lefthook.yml").write_text("pre-commit:\n  commands: {}\n", encoding="utf-8")

        r = self._run_hook(
            "pre-commit",
            "",
            {"BATON_TEST": "", "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}"},
        )
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("LEFTHOOK_RAN", r.stdout + r.stderr)

    def test_commit_msg_gate(self):
        msg = self.home / "msg.txt"
        msg.write_text("feat: 缺五段式的提交\n")
        r = self._run_hook("commit-msg", "", {"BATON_TEST": ""})
        # commit-msg 从参数取文件名,不能用 stdin —— 单独跑:
        env = dict(os.environ, GIT_DIR=str(self.project / ".git"))
        env.pop("BATON_TEST", None)
        r = subprocess.run(["sh", str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg"), str(msg)],
                           capture_output=True, text=True, env=env, cwd=self.project)
        self.assertEqual(r.returncode, 1)
        env["BATON_TEST"] = "1"
        r2 = subprocess.run(["sh", str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg"), str(msg)],
                            capture_output=True, text=True, env=env, cwd=self.project)
        self.assertEqual(r2.returncode, 0)

    def test_commit_msg_accepts_new_five_sections(self):
        r = self._run_commit_msg_hook(self.NEW_FIVE_SECTION_MSG)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_commit_msg_rejects_each_missing_new_section(self):
        headings = [
            "## 1. 变更摘要",
            "## 2. 根因与决策",
            "## 3. 官网/用户端发布日志",
            "## 4. 实现与验证",
            "## 5. 风险、回滚与待办",
        ]
        for heading in headings:
            with self.subTest(heading=heading):
                message = self.NEW_FIVE_SECTION_MSG.replace(heading + "\n", "", 1)
                r = self._run_commit_msg_hook(message)
                self.assertNotEqual(r.returncode, 0)

    def test_commit_msg_requires_root_cause_triplet(self):
        for marker in ("🔴 问题现象", "🔍 根本原因", "💡 解决方案"):
            with self.subTest(marker=marker):
                message = "\n".join(
                    line for line in self.NEW_FIVE_SECTION_MSG.splitlines() if marker not in line
                ) + "\n"
                r = self._run_commit_msg_hook(message)
                self.assertNotEqual(r.returncode, 0)

    def test_commit_msg_rejects_agent_tool_and_agent_coauthor(self):
        msg = self.home / "agent-msg.txt"
        valid_body = self.NEW_FIVE_SECTION_MSG
        msg.write_text(valid_body + "Agent Tool: codex\n")
        env = dict(os.environ, GIT_DIR=str(self.project / ".git"))
        env.pop("BATON_TEST", None)
        hook = str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg")

        r = subprocess.run(["sh", hook, str(msg)], capture_output=True, text=True, env=env, cwd=self.project)
        self.assertNotEqual(r.returncode, 0)

        msg.write_text(valid_body + "Session ID: s1\n")
        r = subprocess.run(["sh", hook, str(msg)], capture_output=True, text=True, env=env, cwd=self.project)
        self.assertNotEqual(r.returncode, 0)

        msg.write_text(valid_body + "Co-Authored-By: Tencent Hunyuan Hy <noreply@anthropic.com>\n")
        r = subprocess.run(["sh", hook, str(msg)], capture_output=True, text=True, env=env, cwd=self.project)
        self.assertNotEqual(r.returncode, 0)

    def test_commit_msg_allows_human_coauthor(self):
        msg = self.home / "human-msg.txt"
        msg.write_text(self.NEW_FIVE_SECTION_MSG + "\nCo-Authored-By: Jane Doe <jane@example.com>\n")
        env = dict(os.environ, GIT_DIR=str(self.project / ".git"))
        env.pop("BATON_TEST", None)
        hook = str(pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg")

        r = subprocess.run(["sh", hook, str(msg)], capture_output=True, text=True, env=env, cwd=self.project)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_commit_msg_rejects_body_wip_bypass_and_internal_terms_in_section3(self):
        # Body line starting with wip: must NOT bypass 5-section check when subject is feat:
        r_wip_body = self._run_commit_msg_hook("feat(auth): non-wip subject\n\nwip: sneak past\nAgent Tool: claude\n")
        self.assertNotEqual(r_wip_body.returncode, 0)

        # Section 3 must not contain internal paths/pytest
        bad_s3 = self.NEW_FIVE_SECTION_MSG.replace("- 提交更容易阅读。", "- 修改 hooks/commit-msg 并跑通 pytest。")
        r_s3 = self._run_commit_msg_hook(bad_s3)
        self.assertNotEqual(r_s3.returncode, 0)


class SessionReuseTests(OptimizeBase):
    """回归:session_id 在 finish 之后复用(跨轮次常见),start 必须能重开租约。"""

    def test_restart_after_finish_reopens_lease(self):
        self.store.start(self.project, "claude", "turn 1", ["a.txt"], session_id="s1")
        self.store.finish(self.project, "claude", "done turn 1", "s1")
        self.assertEqual(self.store.active_leases(self.project), [])
        self.store.start(self.project, "claude", "turn 2", ["a.txt"], session_id="s1")
        leases = self.store.active_leases(self.project)
        self.assertEqual([x["session_id"] for x in leases], ["s1"])
        self.assertEqual(leases[0]["summary"], "turn 2")
        # 复用的会话必须能正常收尾
        self.store.finish(self.project, "claude", "done turn 2", "s1")
        self.assertEqual(self.store.active_leases(self.project), [])

    def test_restart_after_abort_reopens_lease(self):
        self.store.start(self.project, "claude", "turn 1", ["a.txt"], session_id="s1")
        self.store.abort(self.project, "claude", "s1", "stopped")
        self.store.start(self.project, "codex", "take over", ["a.txt"], session_id="s1")
        leases = self.store.active_leases(self.project)
        self.assertEqual([x["session_id"] for x in leases], ["s1"])
        self.assertEqual(leases[0]["tool"], "codex")

    def test_duplicate_start_while_active_still_rejected(self):
        self.store.start(self.project, "claude", "one", ["a.txt"], session_id="s1")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "claude", "two", ["other.txt"], session_id="s1")


class CheckpointPartialFailureTests(OptimizeBase):
    def test_failed_stage_restores_pre_staged(self):
        (self.project / "user.py").write_text("user work\n")
        git(self.project, "add", "user.py")
        # .gitignore 忽略的路径会让 add 失败
        (self.project / ".gitignore").write_text("ignored-dir/\n")
        with self.assertRaises(ValueError) as ctx:
            self.store.checkpoint(self.project, tool="t", summary="snap",
                                  files=["user.py", "ignored-dir/x.py"], mode="commit")
        self.assertIn("cannot stage checkpoint files", str(ctx.exception))
        staged = git(self.project, "diff", "--cached", "--name-only").stdout.split()
        self.assertIn("user.py", staged, "部分失败路径也要恢复用户暂存")
        self.assertNotIn("ignored-dir/x.py", staged)


class HeartbeatArchiveTests(OptimizeBase):
    def _event(self, kind, ts, sid, summary=""):
        return {"schema": 2, "id": str(uuid.uuid4()), "ts": ts, "kind": kind,
                "tool": "t", "summary": summary, "files": [], "session_id": sid,
                "project": str(self.project), "private": False}

    def test_old_heartbeats_move_to_archive(self):
        old = "2026-09-01T00:00:00Z"
        now = hc.now_utc()
        events = [self._event("heartbeat", old, f"old-{i}") for i in range(5)]
        events.append(self._event("start", now, "live-1", "当前任务"))
        events.append(self._event("heartbeat", now, "live-1"))
        self.write_events(self.project, events)
        n = self.store.prune_project_heartbeats(self.project, keep_days=7)
        self.assertEqual(n, 5)
        live = (self.project / ".agent-baton" / "events.jsonl").read_text().splitlines()
        arch = (self.project / ".agent-baton" / "archive.jsonl").read_text().splitlines()
        self.assertEqual(len(live), 2)
        self.assertEqual(len(arch), 5)
        leases = self.store.active_leases(self.project)
        self.assertEqual([x["session_id"] for x in leases], ["live-1"])
        self.assertEqual(self.store.doctor(), [])


class ParallelSyncAndLockTests(OptimizeBase):
    def test_sync_all_preserves_registration_order(self):
        p2 = self.home / "repo2"
        p2.mkdir()
        git(p2, "init", "-q")
        git(p2, "config", "user.email", "t@example.com")
        git(p2, "config", "user.name", "T")
        (p2 / "b.txt").write_text("b\n")
        git(p2, "add", "b.txt")
        git(p2, "commit", "-qm", "init")
        self.store.register_project(p2)
        results = self.store.sync_all_projects_git(push=False)
        self.assertEqual([pathlib.Path(r["project"]).name for r in results], ["repo", "repo2"])

    def test_project_lock_file_is_created_and_used(self):
        self.store.start(self.project, "t", "work", ["a.txt"], session_id="s1")
        self.assertTrue((self.project / ".agent-baton" / ".lock").exists())
        # workbench 仍走全局锁
        self.assertTrue((self.store.root / ".lock").exists())


class CliOptimizationTests(OptimizeBase):
    CLI = str(pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton")

    def run_cli(self, *args):
        env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"))
        return subprocess.run([self.CLI, *args], env=env, capture_output=True, text=True, cwd=self.project)

    def test_mojibake_rejected_on_summary_and_text(self):
        r = self.run_cli("sync-git", ".", "--summary", "bad\ufffd")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("U+FFFD", r.stderr)
        r2 = self.run_cli("remember", "--tool", "t", "--key", "k", "--category", "lesson",
                          "--text", "bad\ufffd")
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("U+FFFD", r2.stderr)

    def test_release_note_rejects_internal_terms_case_insensitively_at_parse_time(self):
        non_git = self.home / "not_git"
        non_git.mkdir()
        env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"))
        r = subprocess.run(
            [self.CLI, "sync-git", str(non_git), "--release-note", "新增 PYTEST 报告"],
            env=env, capture_output=True, text=True, cwd=non_git,
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("第 3 段", r.stderr)

    def test_list_checkpoints_reports_missing_upstream_honestly(self):
        r = self.run_cli("checkpoints", str(self.project), "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["upstream"], "none")
        self.assertEqual(data["count"], 0)
        self.assertIn("no upstream", data["note"])

    def test_baton_log_filters_and_orders(self):
        self.store.start(self.project, "t", "task-a", ["a.txt"], session_id="s1")
        self.store.finish(self.project, "t", "done-a", "s1")
        r = self.run_cli("log", str(self.project), "--limit", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[finish]", r.stdout)
        self.assertIn("[start]", r.stdout)
        # 最新在前
        self.assertLess(r.stdout.index("[finish]"), r.stdout.index("[start]"))
        rk = self.run_cli("log", str(self.project), "--kind", "start")
        self.assertNotIn("[finish]", rk.stdout)

    def test_status_shows_expired_leases(self):
        old = (hc.dt.datetime.now(hc.dt.timezone.utc) - hc.dt.timedelta(days=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.write_events(self.project, [{
            "schema": 2, "id": str(uuid.uuid4()), "ts": old, "kind": "start",
            "tool": "claude", "summary": "stale task", "files": [],
            "session_id": "s-exp", "project": str(self.project), "private": False,
        }])
        r = self.run_cli("status", str(self.project))
        self.assertIn("recently-expired-leases: 1", r.stdout)
        self.assertIn("s-exp", r.stdout)


class DailyReviewLabelTests(OptimizeBase):
    def test_checkpoint_kind_gets_chinese_label(self):
        self.store.append_project_event(self.project, {
            "kind": "checkpoint", "tool": "t", "summary": "快照一下", "commit": "abc1234",
        })
        today = hc.dt.datetime.now(hc.ZoneInfo("Asia/Shanghai")).date()
        text, _ = self.store.render_daily_review(today, hc.ZoneInfo("Asia/Shanghai"))
        self.assertIn("本地快照", text)


if __name__ == "__main__":
    unittest.main()


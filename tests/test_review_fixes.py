"""2026-10-31 全面 review 修复的回归测试。

每条测试钉一个修复,同时排除「修复退化回去」的实现:
  1. rollback --file 用仓库相对路径的原始大小写做 pathspec。
  2. squash 判定只看标题前缀:投影提交算 WIP、含关键词的真提交不算。
  3. 空 files 的租约覆盖全项目,任意新租约与之重叠。
  4. heartbeat 不续写时保留 start 的任务摘要。
  5. handoff 定向:第三方不可见,发起方不可自认领。
  6. projection 推送在 upstream..HEAD 含源码提交时抑制。
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_core as hc


def git(project, *args, **kw):
    return subprocess.run(["git", "-C", str(project), *args],
                          capture_output=True, text=True, check=False, **kw)


class CoreFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-fix-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[key] = os.devnull
            self.addCleanup(os.environ.pop, key, None)
        xdg = self.home / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = (self.home / "repo").resolve()
        self.project.mkdir()
        git(self.project, "init", "-q")
        git(self.project, "config", "user.email", "t@example.com")
        git(self.project, "config", "user.name", "T")
        (self.project / "README.md").write_text("orig\n")
        git(self.project, "add", "README.md")
        git(self.project, "commit", "-qm", "init")
        git(self.project, "branch", "-M", "main")

    def tearDown(self):
        self.tmp.cleanup()

    # ---- 1. normalize_files 保留原始大小写 ----

    def test_normalize_files_keeps_original_case(self):
        out = self.store.normalize_files(self.project, ["README.md", "src/Main.py"])
        self.assertIn("README.md", out)
        self.assertIn("src/Main.py", out)

    def test_normalize_files_dedups_case_insensitively(self):
        out = self.store.normalize_files(self.project, ["README.md", "readme.md"])
        self.assertEqual(len(out), 1)

    def test_rollback_file_finds_uppercase_files(self):
        """回归:macOS 上 git checkout <ref> -- <lowercase-pathspec> 不匹配。"""
        (self.project / "README.md").write_text("modified\n")
        git(self.project, "commit", "-qam", "mod")
        res = self.store.rollback(self.project, steps=1, files=["README.md"])
        self.assertTrue(res["rolled_back"])
        self.assertEqual((self.project / "README.md").read_text(), "orig\n")

    def test_rollback_rejects_nonpositive_steps(self):
        """回归:HEAD~0 会把「回退」执行成丢弃全部未提交改动的 reset。"""
        (self.project / "uncommitted.txt").write_text("precious")
        with self.assertRaises(ValueError):
            self.store.rollback(self.project, steps=0)
        with self.assertRaises(ValueError):
            self.store.rollback(self.project, steps=-2)
        self.assertTrue((self.project / "uncommitted.txt").exists(),
                        "报错路径不得碰工作区")

    # ---- 2. squash 判定 ----

    def _sync_after_commits(self, subjects):
        remote = self.home / "squash-remote.git"
        git(self.project, "init", "-q", "--bare", str(remote) if False else "")  # placeholder
        return None

    def test_projection_commit_counts_as_wip_for_squash(self):
        """回归:旧正则 \b...\b 在 'chore(baton):' 的 ':' 边界永不成立,
        导致未推送集合里混有投影提交时压缩整体失效。"""
        remote = self.home / "r1.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(self.project, "remote", "add", "origin", str(remote))
        git(self.project, "push", "-q", "-u", "origin", "HEAD:main")
        # a wip commit + a projection commit, both unpushed
        (self.project / "x.py").write_text("x\n")
        self.store.checkpoint(self.project, tool="t", summary="step 1", mode="commit")
        (self.project / "PROGRESS.md").write_text("proj\n")
        git(self.project, "add", "PROGRESS.md")
        git(self.project, "commit", "-qm", "chore(baton): 同步进度投影")
        unpushed_before = len(git(self.project, "log", "@{u}..HEAD", "--oneline").stdout.splitlines())
        self.assertEqual(unpushed_before, 2)
        # 压缩发生在发版推送路径(push=True),目标是本地 bare 仓库,不出网
        res = self.store.git_sync(self.project, tool="t", summary="feat: ship [DONE]", push=True, squash=True)
        self.assertTrue(res["committed"], res)
        self.assertTrue(res["pushed"], res)
        # squash+release 后:本地相对远端只剩刚推送的一条,本地未推送集为空
        unpushed_after = git(self.project, "log", "@{u}..HEAD", "--oneline").stdout.splitlines()
        self.assertEqual(len(unpushed_after), 0, unpushed_after)
        remote_log = git(remote, "log", "--pretty=format:%s", "main").stdout.splitlines()
        self.assertEqual(remote_log[0], "feat: ship [DONE]", remote_log)
        self.assertNotIn("wip(root): step 1", remote_log)
        self.assertNotIn("chore(baton): 同步进度投影", remote_log)

    def test_real_commit_with_checkpoint_word_is_not_squashed(self):
        """回归:'fix(core): checkpoint loader broke tests' 含单词 checkpoint,
        旧整行嗅探把它当 WIP 压掉,用户要保留的历史蒸发。"""
        remote = self.home / "r2.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(self.project, "remote", "add", "origin", str(remote))
        git(self.project, "push", "-q", "-u", "origin", "HEAD:main")
        (self.project / "loader.py").write_text("fixed\n")
        git(self.project, "add", "loader.py")
        git(self.project, "commit", "-qm", "fix(core): checkpoint loader broke tests")
        res = self.store.git_sync(self.project, tool="t", summary="feat: ship [DONE]", push=False)
        self.assertFalse(res["committed"], res)
        unpushed = git(self.project, "log", "@{u}..HEAD", "--pretty=format:%s").stdout
        self.assertIn("fix(core): checkpoint loader broke tests", unpushed)

    # ---- 3. 空文件租约 = 全项目 ----

    def test_empty_file_lease_blocks_any_new_lease(self):
        self.store.start(self.project, "claude", "full sweep", [], session_id="wide")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "codex", "touch one", ["README.md"], session_id="narrow")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "codex", "also empty", [], session_id="another-wide")

    def test_normal_file_leases_still_disjoint_ok(self):
        self.store.start(self.project, "claude", "a", ["README.md"], session_id="s1")
        (self.project / "other.py").write_text("o")
        ev = self.store.start(self.project, "codex", "b", ["other.py"], session_id="s2")
        self.assertEqual(ev["session_id"], "s2")

    # ---- 4. heartbeat 保语义 ----

    def test_heartbeat_without_summary_keeps_task_summary(self):
        self.store.start(self.project, "claude", "修复登录竞态", ["README.md"], session_id="s1")
        self.store.heartbeat(self.project, "claude", "s1")
        leases = self.store.active_leases(self.project)
        self.assertEqual(leases[0]["summary"], "修复登录竞态")

    # ---- 5. handoff 定向 ----

    def test_directed_handoff_invisible_to_third_party_and_self_accept_blocked(self):
        self.store.handoff(self.project, tool="claude", summary="jwt 重构", to_tool="codex")
        # 第三方 (hermes) 不该看到发给 codex 的信封
        self.assertEqual(self.store.pickup(self.project, tool="hermes"), [])
        # 目标方可见
        self.assertEqual(len(self.store.pickup(self.project, tool="codex")), 1)
        # 发起方可见(确认送达)但不能自认领
        self.assertEqual(len(self.store.pickup(self.project, tool="claude")), 1)
        self.assertEqual(self.store.pickup(self.project, tool="claude", accept=True), [])
        # 认领顺序:先进先出
        self.store.handoff(self.project, tool="claude", summary="更早的任务", to_tool="codex")
        got = self.store.pickup(self.project, tool="codex", accept=True)
        self.assertEqual(len(got), 1)
        self.assertEqual(self.store.pickup(self.project, tool="codex", accept=True)[0]["summary"], "更早的任务")

    def test_handoff_returns_persisted_id(self):
        env = self.store.handoff(self.project, tool="claude", summary="审计可追溯")
        self.assertRegex(env["id"], r"^[0-9a-f-]{36}$")
        self.assertTrue(env["ts"].endswith("Z"))

    def test_pickup_accept_appends_session_id_not_none(self):
        """validate_event 对 kind=pickup 没有 session_id 硬要求,但 CLI 传的
        None 会原样落盘 —— 现在锁内追加走 _event,pickup 事件带上了字段。"""
        self.store.handoff(self.project, tool="claude", summary="t", to_tool="codex")
        self.store.pickup(self.project, tool="codex", accept=True, session_id="s-7")
        rows = self.store.read_jsonl(self.project / ".agent-baton" / "events.jsonl")
        pk = [e for e in rows if e.get("kind") == "pickup"]
        self.assertEqual(len(pk), 1)
        self.assertEqual(pk[0]["session_id"], "s-7")

    # ---- 6. projection 推送抑制 ----

    def test_projection_push_suppressed_when_user_commits_pending(self):
        remote = self.home / "r3.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        git(self.project, "remote", "add", "origin", str(remote))
        git(self.project, "push", "-q", "-u", "origin", "HEAD:main")
        # 本地有一个未推送的源码提交(人的工作)
        (self.project / "human.py").write_text("secret sauce\n")
        git(self.project, "add", "human.py")
        git(self.project, "commit", "-qm", "feat(human): work in progress")
        # 投影有改动
        (self.project / "PROGRESS.md").write_text("projection\n")
        self.store.git_sync(self.project, tool="t", summary="daily sync",
                            push=True, scope="projection")
        remote_heads = git(remote, "ls-remote", "--heads").stdout
        self.assertNotIn("human", remote_heads)
        # 人的提交仍在本地
        self.assertIn("feat(human): work in progress",
                      git(self.project, "log", "@{u}..HEAD", "--pretty=%s").stdout)

    # ---- 7. 归档文件名带微秒,不互相覆盖 ----

    def test_archive_filenames_do_not_collide(self):
        for i in range(6):
            self.store.append_event({"kind": "workbench", "tool": "x", "summary": "s" + str(i)})
        a1 = self.store.archive(retain=1)
        for i in range(4):
            self.store.append_event({"kind": "workbench", "tool": "y", "summary": "t" + str(i)})
        a2 = self.store.archive(retain=1)
        self.assertGreater(a1 + a2, 0)
        files = sorted((self.store.root / "archive").glob("workbench-*.jsonl"))
        self.assertEqual(len(files), 2)
        # 两个归档合并后事件不丢
        total = 0
        for f in files:
            total += len(f.read_text().splitlines())
        self.assertEqual(total, a1 + a2)

    # ---- 8. 坏时区报 ValueError 不裸抛 ----

    def test_bad_timezone_raises_value_error(self):
        with self.assertRaises(ValueError):
            hc.Store._review_date("today", "Mars/Olympus")

    # ---- 9. 密钥扫描红action不泄漏 8 个原文字符 ----

    def test_secret_scan_redaction_hides_most_of_token(self):
        (self.project / "cfg.py").write_text("API_KEY = \"ghp_" + "A" * 36 + "\"\n")
        git(self.project, "add", "cfg.py")
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        hit = self.store.scan_staged_diff_for_secrets(self.project, env)
        self.assertIsNotNone(hit)
        rule, redacted, path = hit
        self.assertNotIn("A" * 4, redacted, f"泄漏面过大: {redacted}")


class InstallHooksTests(unittest.TestCase):
    """install-hooks 必须尊重 git 真正读取钩子的位置,且绝不无声覆盖共享全局目录。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-iq-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        (self.home / "fakehome").mkdir()
        self.env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"),
                        HOME=str(self.home / "fakehome"), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_SYSTEM=os.devnull)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", env=self.env)
        git(self.repo, "config", "user.email", "t@example.com", env=self.env)
        git(self.repo, "config", "user.name", "T", env=self.env)
        (self.repo / "a").write_text("x\n")
        git(self.repo, "add", "a", env=self.env)
        git(self.repo, "commit", "-qm", "init", env=self.env)
        self.cli = str(pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton")

    def tearDown(self):
        self.tmp.cleanup()

    def run_hooks_install(self, *extra):
        return subprocess.run([sys.executable, self.cli, "install-hooks", "--project", str(self.repo), "--git", *extra],
                              env=self.env, capture_output=True, text=True, cwd=self.repo)

    def env_with_global_hookspath(self, gdir):
        gitcfg = self.home / "fakehome" / ".gitconfig"
        gitcfg.write_text("[core]\n\thooksPath = " + str(gdir) + "\n")
        env = dict(self.env)
        env["GIT_CONFIG_GLOBAL"] = str(gitcfg)
        return env

    def test_installs_into_common_dir_by_default(self):
        r = self.run_hooks_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push").exists())
        self.assertTrue((self.repo / ".git" / "hooks" / "commit-msg").exists())

    def test_repo_local_hookspath_is_honored(self):
        git(self.repo, "config", "core.hooksPath", "my-hooks")
        r = self.run_hooks_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / "my-hooks" / "pre-push").exists(), r.stdout + r.stderr)

    def test_global_hookspath_is_not_silently_clobbered(self):
        """回归:曾把钩子直接写进全局 core.hooksPath,一次仓库级安装劫持全机
        所有仓库的提交与推送。现在装到 common dir,全局目录一个字节不动,并警告。"""
        gdir = self.home / "fakehome" / "githooks"
        gdir.mkdir()
        (gdir / "commit-msg").write_text("#!/bin/sh\nexit 0\n")
        env = self.env_with_global_hookspath(gdir)
        r = subprocess.run([sys.executable, self.cli, "install-hooks", "--project", str(self.repo), "--git"],
                           env=env, capture_output=True, text=True, cwd=self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("不会生效", r.stderr)
        self.assertEqual((gdir / "commit-msg").read_text(), "#!/bin/sh\nexit 0\n")
        self.assertFalse((gdir / "pre-push").exists())
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push").exists())

    def test_explicit_hooks_dir_matching_global_hookspath_does_not_warn(self):
        """显式接管 core.hooksPath 指向的全局目录时,钩子确实生效,不应误报。"""
        gdir = self.home / "fakehome" / "githooks"
        gdir.mkdir()
        (gdir / "commit-msg").write_text("#!/bin/sh\nexit 0\n")
        env = self.env_with_global_hookspath(gdir)
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo),
             "--git", "--hooks-dir", str(gdir)],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("WARNING", r.stderr)
        self.assertNotIn("不会生效", r.stderr)
        self.assertTrue((gdir / "pre-push").exists())
        self.assertEqual((gdir / "commit-msg.pre-baton.bak").read_text(), "#!/bin/sh\nexit 0\n")
        canonical_hook = pathlib.Path(__file__).resolve().parents[1] / "hooks" / "commit-msg"
        self.assertEqual((gdir / "commit-msg").read_text(), canonical_hook.read_text())

    def test_explicit_hooks_dir_different_from_global_hookspath_still_warns(self):
        gdir = self.home / "fakehome" / "githooks"
        gdir.mkdir()
        (gdir / "commit-msg").write_text("#!/bin/sh\nexit 0\n")
        other = self.home / "other-hooks"
        other.mkdir()
        env = self.env_with_global_hookspath(gdir)
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo),
             "--git", "--hooks-dir", str(other)],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("不会生效", r.stderr)
        self.assertTrue((other / "pre-push").exists())
        self.assertFalse((gdir / "pre-push").exists())
        self.assertEqual((gdir / "commit-msg").read_text(), "#!/bin/sh\nexit 0\n")

    def test_explicit_hooks_dir_symlink_alias_does_not_warn(self):
        real = self.home / "real-hooks"
        real.mkdir()
        alias = self.home / "alias-hooks"
        try:
            alias.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks unavailable: {exc}")
        env = self.env_with_global_hookspath(alias)
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo),
             "--git", "--hooks-dir", str(real)],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("不会生效", r.stderr)
        self.assertTrue((real / "pre-push").exists())

    def test_explicit_hooks_dir_case_alias_does_not_warn_on_case_insensitive_fs(self):
        gdir = self.home / "GitHooks"
        gdir.mkdir()
        alias = self.home / "githooks"
        if not alias.is_dir() or not os.path.samefile(gdir, alias):
            self.skipTest("filesystem is case-sensitive")
        env = self.env_with_global_hookspath(gdir)
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo),
             "--git", "--hooks-dir", str(alias)],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("不会生效", r.stderr)
        self.assertTrue((gdir / "pre-push").exists())

    def test_unresolvable_global_hooks_path_does_not_abort_explicit_install(self):
        env = self.env_with_global_hookspath("~baton-nosuchuser7f3a/.githooks")
        other = self.home / "explicit-hooks"
        other.mkdir()
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo),
             "--git", "--hooks-dir", str(other)],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((other / "pre-push").exists())
        self.assertIn("不会生效", r.stderr)

    def test_unresolvable_global_hooks_path_default_install_still_warns(self):
        env = self.env_with_global_hookspath("~baton-nosuchuser7f3a/.githooks")
        r = subprocess.run(
            [sys.executable, self.cli, "install-hooks", "--project", str(self.repo), "--git"],
            env=env, capture_output=True, text=True, cwd=self.repo,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push").exists())
        self.assertIn("不会生效", r.stderr)

    def test_existing_foreign_hook_is_backed_up(self):
        (self.repo / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\n# mine\n")
        r = self.run_hooks_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("backed up", r.stdout)
        self.assertTrue((self.repo / ".git" / "hooks" / "pre-push.pre-baton.bak").exists())


class PidAndVolumeTests(unittest.TestCase):
    """pid 存活感知与未挂载卷保护。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-pid-test-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        git(self.project, "init", "-q")
        git(self.project, "config", "user.email", "t@example.com")
        git(self.project, "config", "user.name", "T")
        (self.project / "a.txt").write_text("one\n")
        git(self.project, "add", "a.txt")
        git(self.project, "commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pid_alive_reflects_dead_process(self):
        ev = self.store.start(self.project, "claude", "t", ["a.txt"], session_id="s1")
        self.assertTrue(ev.get("pid"), "start 事件必须带 pid")
        leases = self.store.active_leases(self.project)
        self.assertIs(leases[0]["pid_alive"], True)
        # 伪造一个已死进程的租约
        dead = self.home / "dead"
        dead.mkdir()
        git(dead, "init", "-q")
        git(dead, "config", "user.email", "t@example.com")
        git(dead, "config", "user.name", "T")
        (dead / "b.txt").write_text("b")
        git(dead, "add", "b.txt")
        git(dead, "commit", "-qm", "i")
        self.store.register_project(dead)
        events = dead / ".agent-baton" / "events.jsonl"
        ev2 = self.store.start(dead, "codex", "crashed task", ["b.txt"], session_id="dead1")
        # 改写 pid 为不可能存在的值,模拟进程已消失
        rows = self.store.read_jsonl(events)
        rows[-1]["pid"] = 2 ** 22  # macOS pid_max 99999 之上
        events.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
        leases = self.store.active_leases(dead)
        self.assertIs(leases[0]["pid_alive"], False)
        # --stale 精准清掉死租约
        res = self.store.break_lease(dead, tool="admin", stale_only=True)
        self.assertEqual(res["cleared_sessions"], ["dead1"])
        self.assertEqual(self.store.active_leases(dead), [])
        # 存活的租约不受 --stale 影响
        res2 = self.store.break_lease(self.project, tool="admin", stale_only=True)
        self.assertEqual(res2["cleared_sessions"], [])
        self.assertEqual(len(self.store.active_leases(self.project)), 1)

    def test_prune_keeps_unmounted_volume_registrations(self):
        reg = self.store.projects_path
        data = json.loads(reg.read_text())
        ghost = "/Volumes/__baton_ghost_vol__/proj"
        data[ghost] = {"path": ghost, "registered_at": "2026-01-01T00:00:00Z"}
        reg.write_text(json.dumps(data))
        res = self.store.prune_projects()
        self.assertNotIn(ghost, res["pruned_dead"], "未挂载卷被当成失效项目误删")
        self.assertIn(ghost, json.loads(reg.read_text()))
        # 真正不存在的本地路径仍会被清
        data = json.loads(reg.read_text())
        dead_local = str(self.home / "really-gone")
        data[dead_local] = {"path": dead_local, "registered_at": "2026-01-01T00:00:00Z"}
        reg.write_text(json.dumps(data))
        res = self.store.prune_projects()
        self.assertIn(dead_local, res["pruned_dead"])
        # ghost 卷注册此时也终于被清(卷目录仍不存在,但 30 天宽限已过——
        # 这里直接断言它还在,因为宽限逻辑按 registered_at 判断,没到 30 天)
        self.assertIn(ghost, json.loads(reg.read_text()))

    def test_doctor_does_not_fail_on_unmounted_volume(self):
        reg = self.store.projects_path
        data = json.loads(reg.read_text())
        ghost = "/Volumes/__baton_ghost_vol2__/proj"
        data[ghost] = {"path": ghost, "registered_at": "2026-01-01T00:00:00Z"}
        reg.write_text(json.dumps(data))
        problems = self.store.doctor()
        self.assertFalse(any("__baton_ghost_vol2__" in p for p in problems))


class CliEdgeTests(unittest.TestCase):
    """CLI 边界:坏时区、退出码。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-cli-edge-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.env = dict(os.environ, AGENT_BATON_HOME=str(self.home / ".agent-baton"))
        self.cli = str(pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run([self.cli, *args], env=self.env, capture_output=True, text=True)

    def test_bad_timezone_is_a_clean_error(self):
        r = self.run_cli("review", "--date", "today", "--timezone", "Mars/Olympus")
        self.assertEqual(r.returncode, 2, (r.stdout, r.stderr))
        self.assertIn("Mars/Olympus", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_lease_break_stale_flag_reachable(self):
        repo = self.home / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        r = self.run_cli("lease-break", "--project", str(repo), "--stale", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("broken", r.stdout)

    def test_cli_start_uses_ephemeral_pid_and_survives_stale_break(self):
        repo = self.home / "repo-ephemeral"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        self.assertEqual(self.run_cli("init", str(repo)).returncode, 0)

        r_start = self.run_cli(
            "start", "--project", str(repo), "--tool", "claude",
            "--summary", "cli ephemeral task", "--file", "a.py", "--session", "s-cli-ephemeral",
        )
        self.assertEqual(r_start.returncode, 0, r_start.stderr)

        r_json = self.run_cli("status", str(repo), "--json")
        self.assertEqual(r_json.returncode, 0, r_json.stderr)
        st = json.loads(r_json.stdout)
        self.assertEqual(len(st["active_leases"]), 1)
        self.assertIs(st["active_leases"][0].get("pid_ephemeral"), True)
        self.assertIsNone(st["active_leases"][0].get("pid_alive"))

        r_human = self.run_cli("status", str(repo))
        self.assertEqual(r_human.returncode, 0, r_human.stderr)
        self.assertNotIn("stale: process gone", r_human.stdout)

        # Transient CLI leases must NOT be wiped by `lease-break --stale`
        r_break = self.run_cli("lease-break", "--project", str(repo), "--stale", "--json")
        self.assertEqual(r_break.returncode, 0, r_break.stderr)
        break_res = json.loads(r_break.stdout)
        self.assertFalse(break_res["broken"])
        self.assertEqual(break_res["cleared_sessions"], [])

        # Explicit `--pid` retains liveness tracking and IS broken when dead
        r_dead = self.run_cli(
            "start", "--project", str(repo), "--tool", "codex",
            "--summary", "dead daemon pid", "--file", "b.py", "--session", "s-dead-pid", "--pid", "999999",
        )
        self.assertEqual(r_dead.returncode, 0, r_dead.stderr)
        r_break2 = self.run_cli("lease-break", "--project", str(repo), "--stale", "--json")
        self.assertEqual(r_break2.returncode, 0, r_break2.stderr)
        break_res2 = json.loads(r_break2.stdout)
        self.assertTrue(break_res2["broken"])
        self.assertEqual(break_res2["cleared_sessions"], ["s-dead-pid"])


class PathsOverlapTests(unittest.TestCase):
    def test_case_insensitive_overlap(self):
        self.assertTrue(hc.Store.paths_overlap(["Readme.md"], ["readme.md"]))

    def test_dir_prefix_overlap(self):
        self.assertTrue(hc.Store.paths_overlap(["src"], ["src/app.py"]))
        self.assertTrue(hc.Store.paths_overlap(["src/app.py"], ["src"]))

    def test_disjoint(self):
        self.assertFalse(hc.Store.paths_overlap(["src/a.py"], ["src/b.py"]))


if __name__ == "__main__":
    unittest.main()

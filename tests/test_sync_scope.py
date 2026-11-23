"""定时器同步的提交范围与提交信息。

后果 1:定时器不得替人提交源码。
后果 2:提交信息必须跟着提交内容走,不能一律 wip/[TODO]。
后果 3:定时器不得动人的暂存区(否则 add 与 commit 之间会被截胡)。
"""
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


class SyncScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-scope-test-")
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        # GIT_CONFIG_GLOBAL 屏蔽不掉 XDG 默认忽略文件(~/.config/git/ignore):
        # core.excludesFile 一旦存在就会覆盖它,不存在就回落生效。测试要的是
        # 「没有全局忽略」的确定环境,所以连 XDG 目录一起指向空目录。
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)
        self.home = pathlib.Path(self.tmp.name)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        git(self.project, "init", "-q")
        git(self.project, "config", "user.email", "test@example.com")
        git(self.project, "config", "user.name", "Test")
        (self.project / "a.txt").write_text("one\n")
        git(self.project, "add", "a.txt")
        git(self.project, "commit", "-qm", "init")
        self.store.register_project(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def committed_files(self):
        """最新提交里都有哪些文件。仓库只有 init 提交时返回空集。"""
        out = git(self.project, "show", "--name-only", "--pretty=format:", "HEAD").stdout
        return {l.strip() for l in out.splitlines() if l.strip()}

    # ---- 后果 1:半成品不得被自动发布 ----

    def test_timer_does_not_commit_source_files(self):
        """排除:沿用 add -A 的实现 —— 那正是把未完成源码推上远端的那条路径。"""
        (self.project / "half_done.py").write_text("def broken(:\n")
        (self.project / "a.txt").write_text("edited but not ready\n")
        head_before = git(self.project, "rev-parse", "HEAD").stdout.strip()

        self.store.sync_all_projects_git(push=False)

        # 断言 HEAD 没动,而不是断言"新提交里没有 a.txt" —— a.txt 本来就在
        # 初始提交里,后者无论定时器做了什么都会通过。
        self.assertEqual(head_before, git(self.project, "rev-parse", "HEAD").stdout.strip())
        dirty = git(self.project, "status", "--porcelain").stdout
        self.assertIn("half_done.py", dirty, "源码应当仍留在工作区")
        self.assertIn("a.txt", dirty, "改动过的源码应当仍是未提交状态")

    def test_manual_sync_still_commits_source(self):
        """反向:显式的单项目 sync-git 是人主动发起的,必须照旧提交源码。
        少了这条,后果 1 的修复可以退化成"什么都不提交"而测试全绿。"""
        (self.project / "feature.py").write_text("def ok():\n    return 1\n")

        res = self.store.git_sync(self.project, tool="claude",
                                  summary="add feature", push=False)

        self.assertTrue(res["committed"], res)
        self.assertIn("feature.py", self.committed_files())

    def test_git_sync_never_commits_projection_files(self):
        (self.project / "PROGRESS.md").write_text("projection\n")
        git(self.project, "add", "PROGRESS.md")
        git(self.project, "commit", "-qm", "track projection")
        (self.project / ".agent-baton").mkdir()
        (self.project / ".agent-baton" / "current.md").write_text("local state\n")
        git(self.project, "add", ".agent-baton/current.md")
        git(self.project, "commit", "-qm", "track agent state")
        (self.project / "feature.py").write_text("real work\n")
        (self.project / "PROGRESS.md").write_text("new projection\n")
        (self.project / ".agent-baton" / "current.md").write_text("new local state\n")

        res = self.store.git_sync(
            self.project, tool="codex", summary="add feature", push=False
        )

        self.assertTrue(res["committed"])
        committed = self.committed_files()
        self.assertIn("feature.py", committed)
        self.assertNotIn("PROGRESS.md", committed)
        self.assertNotIn(".agent-baton/current.md", committed)

    def test_projection_sync_is_local_only(self):
        (self.project / "PROGRESS.md").write_text("projection\n")
        head_before = git(self.project, "rev-parse", "HEAD").stdout.strip()

        res = self.store.sync_all_projects_git(push=False)[0]

        self.assertFalse(res["committed"])
        self.assertFalse(res["pushed"])
        self.assertEqual(res["reason"], "projections are local-only")
        self.assertEqual(head_before, git(self.project, "rev-parse", "HEAD").stdout.strip())
        self.assertIn("PROGRESS.md", git(self.project, "status", "--porcelain").stdout)

    # ---- 后果 3:不得动人的暂存区 ----

    def test_timer_leaves_staged_index_untouched(self):
        """排除:用 add + commit 而非 commit --only 的实现 —— 它会把人已经
        暂存好的文件一并带走,等于把后果 1 换个形式重演。"""
        (self.project / "staged.py").write_text("ready\n")
        git(self.project, "add", "staged.py")

        self.store.sync_all_projects_git(push=False)

        staged = git(self.project, "diff", "--cached", "--name-only").stdout
        self.assertIn("staged.py", staged, "人暂存的文件被定时器动了")
        self.assertNotIn("staged.py", self.committed_files())

    # ---- 后果 2:信息跟着内容走 ----

    def test_manual_sync_without_open_issues_is_not_labelled_wip(self):
        """排除:靠 summary 字符串嗅探判定"自动"的实现 —— sync-git 的默认
        summary 恰好是 'sync project progress',于是人工同步也被打成 wip/[TODO]。"""
        (self.project / "feature.py").write_text("done\n")

        self.store.git_sync(self.project, tool="claude",
                            summary="sync project progress", push=False)

        msg = git(self.project, "log", "-1", "--pretty=%B").stdout
        self.assertNotIn("wip(", msg)
        self.assertNotIn("[TODO]", msg)

    def test_open_issue_still_produces_todo(self):
        """反向:真有未决问题时标题行的 [TODO] 必须还在,否则"去掉 wip"会顺手
        把真正的待办标记也一并删掉。

        断言必须只看标题行 —— 正文里本来就有一行 "[TODO] `x` — …" 列举未决
        问题,拿整条信息 grep "[TODO]" 的话,标题标签删没删都通过。"""
        self.store.start(self.project, "claude", "t", ["a.txt"], session_id="s1")
        (self.project / "a.txt").write_text("changed\n")
        self.store.finish(self.project, "claude", "partial", "s1",
                          issues=[{"id": "x", "status": "open", "text": "还没写测试"}],
                          push=False)

        self.store.git_sync(self.project, tool="claude", summary="partial", push=False)

        subject = git(self.project, "log", "-1", "--pretty=%s").stdout.strip()
        self.assertIn("[TODO]", subject, f"标题行丢了待办标记: {subject!r}")


class SyncScopeWorktreeTests(unittest.TestCase):
    """linked worktree 里 .git 是文件不是目录。

    这条是实跑真实项目时才暴露的:delta-hub 的 worktree 报 commit failed,
    因为临时索引被拼到了 <worktree>/.git/... —— 一个非法路径。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-wt-test-")
        self.home = pathlib.Path(self.tmp.name)
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        # GIT_CONFIG_GLOBAL 屏蔽不掉 XDG 默认忽略文件(~/.config/git/ignore):
        # core.excludesFile 一旦存在就会覆盖它,不存在就回落生效。测试要的是
        # 「没有全局忽略」的确定环境,所以连 XDG 目录一起指向空目录。
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)
        self.store = hc.Store(self.home / ".agent-baton")
        self.main = self.home / "repo"
        self.main.mkdir()
        git(self.main, "init", "-q")
        git(self.main, "config", "user.email", "test@example.com")
        git(self.main, "config", "user.name", "Test")
        (self.main / "a.txt").write_text("one\n")
        git(self.main, "add", "a.txt")
        git(self.main, "commit", "-qm", "init")
        self.wt = self.home / "wt"
        git(self.main, "worktree", "add", "-q", "-b", "side", str(self.wt))
        self.store.register_project(self.wt)

    def tearDown(self):
        self.tmp.cleanup()

    def test_projection_sync_in_worktree_does_not_error(self):
        """排除:把临时索引拼成 <project>/.git/... 的实现。
        断言 push_error 为空 —— 那条路径下 git 会报 commit failed。"""
        (self.wt / "wip.py").write_text("half\n")

        res = self.store.git_sync(self.wt, tool="baton-sync", summary="daily sync",
                                  push=False, scope="projection")

        self.assertIsNone(res["push_error"], res["push_error"])
        self.assertIn("wip.py", git(self.wt, "status", "--porcelain").stdout)


if __name__ == "__main__":
    unittest.main()

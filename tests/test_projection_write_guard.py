"""投影文件写入守门：内容没变就不落盘。

背景：PROGRESS.md 是 events 的只读投影，每次 append 事件都会重渲染一次。
旧实现直接 atomic_write 整文件，于是任何一次 baton 命令都会刷新 mtime——
编辑器/文件监视/同步工具把它当成本地改动，用户也会误以为「又冲掉了一条」。
时间戳差异不该算作内容变化。
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_core as hc  # noqa: E402


class ProjectionWriteGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-projection-guard-")
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)

        self.home = pathlib.Path(self.tmp.name).resolve()
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.project, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project, check=True)
        (self.project / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "add", "a.txt"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.project, check=True)

        self.progress = self.project / "PROGRESS.md"
        self.current = self.project / ".agent-baton" / "current.md"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_views(self) -> None:
        self.store.write_project_view(self.project)

    def test_second_projection_does_not_touch_files(self):
        self._write_views()
        self.assertTrue(self.progress.exists())
        before_p = (self.progress.stat().st_mtime_ns, self.progress.read_bytes())
        before_c = (self.current.stat().st_mtime_ns, self.current.read_bytes())

        # 模拟「只过了几毫秒、事件没有变化」的下一次调用
        with mock.patch.object(hc, "atomic_write", wraps=hc.atomic_write) as spy:
            self._write_views()
        writes = [c for c in spy.call_args_list if c.args and pathlib.Path(c.args[0]).name in ("PROGRESS.md", "current.md")]

        self.assertEqual(writes, [], f"内容未变却仍然写盘: {writes}")
        self.assertEqual(before_p, (self.progress.stat().st_mtime_ns, self.progress.read_bytes()))
        self.assertEqual(before_c, (self.current.stat().st_mtime_ns, self.current.read_bytes()))

    def test_real_change_rewrites(self):
        self._write_views()
        first = self.progress.read_text(encoding="utf-8")

        self.store.append_project_event(self.project, {
            "kind": "resolve", "tool": "test", "summary": "done",
            "issues": [{"id": "i-1", "status": "resolved", "text": "修复投影重复写盘"}],
        })
        second = self.progress.read_text(encoding="utf-8")
        self.assertNotEqual(first, second)
        self.assertIn("i-1", second)

    def test_timestamp_is_ignored_when_comparing(self):
        self._write_views()
        old = self.progress.read_text(encoding="utf-8")
        newer = old.replace("> **Last Updated:**", "> **Last Updated:** 2099-01-01T00:00:00Z ->")
        self.assertFalse(hc._projection_content_changed(self.progress, newer))

        changed = old + "\n- [DONE] 新增一条\n"
        self.assertTrue(hc._projection_content_changed(self.progress, changed))

    def test_projection_header_still_present(self):
        self._write_views()
        text = self.progress.read_text(encoding="utf-8")
        self.assertIn("> **Last Updated:**", text)
        self.assertIn("read-only projection", text)
        # 契约必须写在 agent 真能看到的地方：每次事件都重生，手改必丢。
        self.assertIn("手工编辑必被覆盖", text)
        self.assertIn("baton remember --category progress", text)


if __name__ == "__main__":
    unittest.main()

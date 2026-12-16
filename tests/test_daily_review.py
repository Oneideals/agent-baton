"""Deterministic scheduler regression tests, using isolated stores and vaults."""
import datetime as dt
import importlib.util
import json
import pathlib
import socket
import subprocess
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from conftest import is_memory_service_target

SPEC = importlib.util.spec_from_file_location(
    "baton_daily_review", pathlib.Path(__file__).resolve().parents[1] / "scripts/baton_daily_review.py")
daily = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(daily)


class DailyReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.root = self.base / "store"
        self.root.mkdir()
        (self.root / "projects.json").write_text("{}\n")
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self.state = self.base / "state/daily-review.json"
        self.now = dt.datetime(2026, 12, 12, 22, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.store = daily.Store(self.root)
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "公开事件", "ts": "2026-12-12T12:00:00Z"})
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "PRIVATE_EVENT_SENTINEL", "private": True, "ts": "2026-12-12T12:00:00Z"})
        self.store.remember("codex", "durable", "project", "稳定的 API 决策")

    def run_job(self, **kwargs):
        return daily.run(self.root, self.vault, self.state, now=self.now, **kwargs)

    def seed_day(self, day):
        path = self.vault / "每日复盘" / (day + ".md")
        path.parent.mkdir(exist_ok=True)
        path.write_text("---\ngenerated: true\n---\n\n# old\n", encoding="utf-8")
        return path

    def test_catches_up_and_reconciles_previous_day(self):
        self.seed_day("2026-12-09")
        result = self.run_job()
        self.assertEqual(result["days"], 4)
        self.assertEqual(result["through"], "2026-12-12")
        self.assertEqual(len(list((self.vault / "每日复盘").glob("*.md"))), 4)
        self.now += dt.timedelta(days=1)
        result = self.run_job()
        self.assertEqual(result["days"], 2)
        self.assertEqual(set(result["events"]), {"2026-12-12", "2026-12-13"})

    def test_before_22_only_completes_yesterday(self):
        self.now = self.now.replace(hour=21)
        result = self.run_job()
        self.assertEqual(result["through"], "2026-12-11")
        self.assertFalse((self.vault / "每日复盘/2026-12-12.md").exists())

    def test_successful_repeated_run_does_not_write(self):
        self.run_job()
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.vault.rglob("*.md")}
        state_before = self.state.read_bytes()
        with mock.patch.object(daily, "atomic_write", side_effect=AssertionError("unexpected write")):
            result = self.run_job()
        self.assertEqual(result["status"], "up-to-date")
        self.assertEqual(state_before, self.state.read_bytes())
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before})

    def test_unavailable_memory_preserves_pages_and_checkpoint_and_can_retry(self):
        self.run_job()
        before = {p: p.read_bytes() for p in self.vault.rglob('*.md')}
        checkpoint = self.state.read_bytes()
        source = self.root / 'workbench.jsonl'
        original = source.read_bytes()
        self.now += dt.timedelta(days=1)
        for bad in (original + b'{broken\n', original + b'\xff\n'):
            with self.subTest(bad=bad[-8:]):
                source.write_bytes(bad)
                with self.assertRaisesRegex(ValueError, 'memory_source_unavailable'):
                    self.run_job()
                self.assertEqual(before, {p: p.read_bytes() for p in self.vault.rglob('*.md')})
                self.assertEqual(self.state.read_bytes(), checkpoint)
        source.write_bytes(original)
        real_read = daily.Store.read_jsonl
        def denied(store, path, **kwargs):
            if path.resolve() == source.resolve():
                raise PermissionError('injected read failure')
            return real_read(store, path, **kwargs)
        with mock.patch.object(daily.Store, 'read_jsonl', denied), self.assertRaisesRegex(ValueError, 'memory_source_unavailable'):
            self.run_job()
        self.assertEqual(self.state.read_bytes(), checkpoint)
        self.assertEqual(self.run_job()['status'], 'completed')
        self.assertIn('稳定的 API 决策', (self.vault / '长期记忆/永久记忆-全量.md').read_text())

    def test_up_to_date_does_not_hide_corrupt_memory_source(self):
        self.run_job()
        source = self.root / 'workbench.jsonl'
        original = source.read_bytes()
        checkpoint = self.state.read_bytes()
        source.write_bytes(original + b'{broken\n')
        with self.assertRaisesRegex(ValueError, 'memory_source_unavailable'):
            self.run_job()
        self.assertEqual(self.state.read_bytes(), checkpoint)
        source.write_bytes(original)
        self.assertEqual(self.run_job()['status'], 'up-to-date')

    def test_archive_project_and_registry_failures_do_not_publish(self):
        project = (self.base / 'project').resolve()
        subprocess.run(['git', 'init', '-q', str(project)], check=True)
        state = project / '.agent-baton'
        state.mkdir()
        (state / 'events.jsonl').write_bytes(b'')
        self.store.register_project(project)
        self.store.remember('test', 'project-item', 'lesson', 'project memory', project=project)
        archive = self.root / 'archive'
        archive.mkdir()
        archived = archive / 'workbench-2000.jsonl'
        archived.write_bytes(self.store.workbench_path.read_bytes())
        self.run_job()
        self.now += dt.timedelta(days=1)
        before = {p: p.read_bytes() for p in self.vault.rglob('*.md')}
        checkpoint = self.state.read_bytes()
        for source in (archived, project / '.agent-baton/events.jsonl', self.store.projects_path):
            original = source.read_bytes()
            with self.subTest(source=source):
                source.write_bytes(original + b'{broken\n')
                with self.assertRaisesRegex(ValueError, 'memory_source_unavailable'):
                    self.run_job()
                self.assertEqual(self.state.read_bytes(), checkpoint)
                self.assertEqual(before, {p: p.read_bytes() for p in self.vault.rglob('*.md')})
                self.assertFalse(self.state.with_suffix('.pending.json').exists())
            source.write_bytes(original)
        self.assertEqual(self.run_job()['status'], 'completed')

    def test_missing_page_is_rebuilt(self):
        self.seed_day("2026-12-09")
        self.run_job()
        (self.vault / "每日复盘/2026-12-10.md").unlink()
        result = self.run_job()
        self.assertEqual(result["days"], 2)
        self.assertTrue((self.vault / "每日复盘/2026-12-10.md").exists())

    def test_frontmatter_layout_private_filter_and_no_memory_writeback(self):
        original = (self.root / "workbench.jsonl").read_bytes()
        # The local memory service is not "the network": only the port's own
        # loopback endpoint is allowed through.
        real_connect = socket.socket.connect
        def loopback_only(sock, address, *args, **kwargs):
            if not is_memory_service_target(address):
                raise AssertionError("network")
            return real_connect(sock, address, *args, **kwargs)
        with mock.patch.object(daily.Store, "remember", side_effect=AssertionError("memory writeback")), \
             mock.patch("socket.socket.connect", loopback_only):
            result = self.run_job()
        self.assertFalse(result["model_writeback"])
        self.assertEqual(original, (self.root / "workbench.jsonl").read_bytes())
        for path in self.vault.rglob("*.md"):
            text = path.read_text()
            for field in ("title:", "aliases:", "tags:", "category:", "status: active", "created:", "updated:", "generated: true"):
                self.assertIn(field, daily.frontmatter(text))
            for section in ("## 1. 一分钟速查", "## 2.", "## 5. 更新记录", "[!important]", "[!tip]", "[!warning]"):
                self.assertIn(section, text)
            self.assertTrue(text.startswith("---\n"))
            self.assertNotIn("PRIVATE_EVENT_SENTINEL", text)
            self.assertFalse(any(ord(c) > 0xffff for c in path.name))
        text = (self.vault / "长期记忆/永久记忆-全量.md").read_text()
        self.assertIn("稳定的 API 决策", text)

    def test_handwritten_target_aborts_entire_write_set(self):
        handmade = self.vault / "AI-Agents-Memory.md"
        handmade.write_text("# 手工笔记\n必须保留\n")
        with self.assertRaisesRegex(ValueError, "handwritten"):
            self.run_job()
        self.assertEqual(handmade.read_text(), "# 手工笔记\n必须保留\n")
        self.assertEqual(list(self.vault.rglob("*.md")), [handmade])
        self.assertFalse(self.state.exists())

    def test_generated_marker_in_body_does_not_authorize_overwrite(self):
        path = self.vault / "AI-Agents-Memory.md"
        path.write_text("# handwritten\ngenerated: true\n")
        with self.assertRaisesRegex(ValueError, "handwritten"):
            self.run_job()
        self.assertEqual(path.read_text(), "# handwritten\ngenerated: true\n")

    def test_tracked_manual_edit_is_preserved(self):
        self.run_job()
        path = self.vault / "长期记忆/永久记忆-全量.md"
        path.write_text(path.read_text() + "手工追加\n")
        state_before = self.state.read_bytes()
        self.now += dt.timedelta(days=1)
        with self.assertRaisesRegex(ValueError, "edited outside"):
            self.run_job()
        self.assertIn("手工追加", path.read_text())
        self.assertEqual(state_before, self.state.read_bytes())
        self.assertFalse((self.vault / "每日复盘/2026-12-13.md").exists())

    def test_backup_preserves_original_bytes_and_created_date(self):
        path = self.seed_day("2026-12-12")
        path.write_text("---\ngenerated: true\ncreated: 2026-01-02\n---\n\n# old\n")
        original = path.read_bytes()
        result = self.run_job()
        self.assertEqual((pathlib.Path(result["backup"]) / "每日复盘/2026-12-12.md").read_bytes(), original)
        self.assertIn("created: 2026-01-02", path.read_text())

    def test_missing_volume_creates_neither_vault_nor_state(self):
        self.vault.rmdir()
        with mock.patch.object(daily.os.path, "ismount", return_value=False):
            with self.assertRaisesRegex(ValueError, "not mounted"):
                self.run_job(require_mount=self.base)
        self.assertFalse(self.vault.exists())
        self.assertFalse(self.state.parent.exists())

    def test_missing_vault_is_not_created(self):
        self.vault.rmdir()
        with self.assertRaisesRegex(ValueError, "refusing to create"):
            self.run_job()
        self.assertFalse(self.vault.exists())

    def test_wrong_vault_checkpoint_rejected(self):
        self.run_job()
        data = json.loads(self.state.read_text())
        data["vault"] = str(self.base / "another-vault")
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.run_job()

    def test_corrupt_checkpoint_does_not_write_pages(self):
        self.state.parent.mkdir()
        self.state.write_text("{broken")
        with self.assertRaises(ValueError):
            self.run_job()
        self.assertFalse(any(self.vault.rglob("*.md")))

    def test_symlink_target_and_directory_are_rejected(self):
        outside = self.base / "outside.md"
        outside.write_text("outside")
        (self.vault / "AI-Agents-Memory.md").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.run_job()
        self.assertEqual(outside.read_text(), "outside")
        (self.vault / "AI-Agents-Memory.md").unlink()
        (self.vault / "每日复盘").symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.run_job()

    def test_write_failure_keeps_checkpoint_and_retry_recovers(self):
        self.run_job()
        before = self.state.read_bytes()
        self.now += dt.timedelta(days=1)
        real_write = daily.atomic_write
        fired = False

        def failing_write(path, text, **kwargs):
            nonlocal fired
            if path == self.vault.resolve() / "长期记忆/永久记忆-全量.md" and not fired:
                fired = True
                raise OSError("simulated disk failure")
            return real_write(path, text, **kwargs)

        with mock.patch.object(daily, "atomic_write", side_effect=failing_write):
            with self.assertRaisesRegex(OSError, "disk failure"):
                self.run_job()
        self.assertEqual(before, self.state.read_bytes())
        self.assertTrue(self.state.with_suffix(".pending.json").exists())
        result = self.run_job()
        self.assertEqual(result["through"], "2026-12-13")
        self.assertFalse(self.state.with_suffix(".pending.json").exists())

    def test_incomplete_checkpoint_cannot_claim_success(self):
        self.run_job()
        data = json.loads(self.state.read_text())
        data["hashes"] = {}
        self.state.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "incomplete checkpoint"):
            self.run_job()

    def test_backup_directory_cannot_redirect_outside_state(self):
        self.state.parent.mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        (self.state.parent / "backups").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "backup.*symlink"):
            self.run_job()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(any(self.vault.rglob("*.md")))

    def test_bare_url_is_semantically_linked_and_code_preserved(self):
        text = daily.note("---\ngenerated: true\n---\n\n# 标题\n参考 https://example.com/a?b=1，代码 `https://example.com/code`\n", "AI-Agents-Memory.md", self.now)
        self.assertIn("[参考链接](https://example.com/a?b=1)", text)
        self.assertIn("`https://example.com/code`", text)

    def test_memory_key_and_scope_headings_keep_literal_identity(self):
        text = daily.note("---\ngenerated: true\n---\n\n# 标题\n### plan/中文API\n## /tmp/中文API\n", "长期记忆/永久记忆-全量.md", self.now)
        self.assertIn("`plan/中文API`", text)
        self.assertIn("`/tmp/中文API`", text)

    def test_format_upgrade_refreshes_pages_without_bypassing_edit_guard(self):
        self.seed_day("2026-12-09")
        self.run_job()
        data = json.loads(self.state.read_text())
        data.pop("format_version")
        self.state.write_text(json.dumps(data))
        result = self.run_job()
        self.assertEqual(result["days"], 4)
        self.assertEqual(result["format_version"], daily.FORMAT_VERSION)
        data = json.loads(self.state.read_text())
        data["format_version"] = 0
        self.state.write_text(json.dumps(data))
        path = self.vault / "长期记忆/永久记忆-全量.md"
        path.write_text(path.read_text() + "handwritten edit\n")
        with self.assertRaisesRegex(ValueError, "edited outside"):
            self.run_job()
        self.assertIn("handwritten edit", path.read_text())

    def test_pangu_preserves_inline_code_paths(self):
        text = daily.note("---\ngenerated: true\n---\n\n# 标题\n中文API更新，路径 `中文API/a1.py`\n", "AI-Agents-Memory.md", self.now)
        self.assertIn("中文 API 更新", text)
        self.assertIn("`中文API/a1.py`", text)


if __name__ == "__main__":
    unittest.main()

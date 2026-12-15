"""Explicit local scope migration; no real runtime state or network."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store
import baton_semantic as semantic


class MemoryMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="baton-memory-move-")
        self.addCleanup(self.temp.cleanup)
        self.base = pathlib.Path(self.temp.name).resolve()
        self.store = Store(self.base / "state")
        self.project = self.base / "new" / "repo"
        self.other = self.base / "other" / "repo"
        for project in (self.project, self.other):
            project.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
            self.store.register_project(project)
        self.old = str(self.base / "old" / "repo")
        self.path = self.project / ".agent-baton" / "events.jsonl"
        self.legacy = self.add("legacy", self.old, "2024-01-01T00:00:00Z")

    def add(self, key, scope, ts, **kwargs):
        return self.store._append(self.path, self.store._event(dict(
            kind="memory", tool="test", project=scope, memory_key=key,
            category="lesson", summary="database readonly snapshot", memory_status="active",
            ts=ts, **kwargs)))

    def migrate(self, apply=True):
        return self.store.migrate_memory_scope(self.project, self.old, apply=apply)

    def test_dry_run_is_read_only_and_reports_collision_count(self):
        self.add("legacy", str(self.project), "2025-01-01T00:00:00Z")
        before = self.path.read_bytes()
        registry = self.store.projects_path.read_bytes()
        self.assertEqual(self.store.recall(project=self.project), [self.store.read_jsonl(self.path)[-1]])
        report = self.migrate(False)
        self.assertFalse(report["applied"])
        self.assertEqual(report["source_events"], 1)
        self.assertEqual(report["shared_keys"], 1)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(registry, self.store.projects_path.read_bytes())
        self.assertFalse((self.path.parent / "memory-scopes.json").exists())

    def test_apply_preserves_truth_and_restores_canonical_cli_mcp_sources(self):
        before = self.path.read_bytes()
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(self.migrate()["applied"])
        self.assertEqual(before, self.path.read_bytes())
        recalled = self.store.recall(project=self.project)
        self.assertEqual([e["id"] for e in recalled], [self.legacy["id"]])
        self.assertEqual(recalled[0]["project"], str(self.project))
        self.assertEqual(recalled[0]["original_project"], self.old)
        self.assertEqual(self.store.recall(), [])
        self.assertEqual(self.store.recall(project=self.other), [])
        self.assertEqual(semantic._project_sources(self.store, self.project), recalled)
        self.assertFalse((self.store.root / "semantic").exists())
        self.assertEqual(self.store.why("legacy", project=self.project)["chain"], recalled)
        self.assertEqual((self.path.parent / "memory-scopes.json").stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.migrate()["already_mapped"])

    def test_latest_is_selected_before_privacy_expiry_category_and_retirement(self):
        cases = [dict(private=True), dict(expires_at="2020-01-01T00:00:00Z"),
                 dict(memory_status="superseded"), dict(category="decision")]
        for index, replacement in enumerate(cases):
            key = "k" + str(index)
            self.add(key, self.old, "2024-01-01T00:00:00Z")
            event = dict(self.legacy, id=key, memory_key=key, project=str(self.project),
                         ts="2025-01-01T00:00:00Z", **replacement)
            event.pop("seq", None)
            self.store._append(self.path, event)
        self.migrate()
        recalled = self.store.recall(project=self.project, category="lesson")
        self.assertEqual([e["memory_key"] for e in recalled], ["legacy"])
        self.assertEqual(len(self.store.active_memories(all_scopes=True, category="lesson")), 1)
        self.assertEqual(len(self.store.recall(project=self.project, include_private=True, category="lesson")), 2)

    def test_newer_legacy_private_update_also_suppresses_current_public(self):
        self.add("same", str(self.project), "2024-01-01T00:00:00Z")
        self.add("same", self.old, "2025-01-01T00:00:00Z", private=True)
        self.migrate()
        self.assertNotIn("same", [e["memory_key"] for e in self.store.recall(project=self.project)])

    def test_mapping_only_changes_project_file_not_workbench_or_foreign_file(self):
        self.store._append(self.store.workbench_path, self.store._event(dict(
            self.legacy, id="global-spoof", memory_key="global-spoof")))
        self.store._append(self.other / ".agent-baton" / "events.jsonl", self.store._event(dict(
            self.legacy, id="foreign", memory_key="foreign")))
        with self.assertRaises(ValueError):
            self.migrate()
        (self.other / ".agent-baton" / "events.jsonl").write_text("")
        self.migrate()
        events = self.store.active_memories(all_scopes=True)
        spoof = next(e for e in events if e["id"] == "global-spoof")
        self.assertEqual(spoof["project"], self.old)
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])

    def test_existing_source_or_unobserved_scope_is_rejected(self):
        pathlib.Path(self.old).mkdir(parents=True)
        with self.assertRaises(ValueError):
            self.migrate()
        for old in (str(self.base / "unknown"), "repo", self.old + "/../repo", "/"):
            with self.subTest(old=old), self.assertRaises(ValueError):
                self.store.migrate_memory_scope(self.project, old, apply=True)

    def test_copied_metadata_cannot_grant_other_host_identity(self):
        self.migrate()
        other_path = self.other / ".agent-baton"
        other_path.mkdir(exist_ok=True)
        (other_path / "events.jsonl").write_bytes(self.path.read_bytes())
        (other_path / "memory-scopes.json").write_bytes((self.path.parent / "memory-scopes.json").read_bytes())
        self.assertEqual(self.store.recall(project=self.other), [])
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_corrupt_symlink_hardlink_metadata_fails_closed_without_truth_loss(self):
        self.migrate()
        meta = self.path.parent / "memory-scopes.json"
        original = meta.read_bytes()
        for mode in ("corrupt", "symlink", "hardlink"):
            with self.subTest(mode=mode):
                meta.unlink()
                if mode == "corrupt":
                    meta.write_text("[]")
                else:
                    target = self.base / mode
                    target.write_bytes(original)
                    if mode == "symlink":
                        meta.symlink_to(target)
                    else:
                        os.link(target, meta)
                self.assertEqual(self.store.recall(project=self.project), [])
                with self.assertRaises(ValueError):
                    self.migrate()
                self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_doctor_reports_unmapped_scope_and_stops_after_apply(self):
        self.assertTrue(any("unmapped memory scope" in p for p in self.store.doctor()))
        self.migrate()
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))

    def test_reappeared_source_fails_closed_until_review(self):
        self.migrate()
        pathlib.Path(self.old).mkdir(parents=True)
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_same_root_existing_symlink_is_allowed_but_retarget_is_not(self):
        alias = self.base / "same-root"
        alias.symlink_to(self.project, target_is_directory=True)
        self.add("alias", str(alias), "2024-01-01T00:00:00Z")
        self.store.migrate_memory_scope(self.project, str(alias), apply=True)
        self.assertEqual([e["memory_key"] for e in self.store.recall(project=self.project)], ["alias"])
        alias.unlink()
        alias.symlink_to(self.other, target_is_directory=True)
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_symlink_project_state_or_event_file_rejected(self):
        foreign = self.base / "foreign-events"
        foreign.write_bytes(self.path.read_bytes())
        self.path.unlink()
        self.path.symlink_to(foreign)
        with self.assertRaises(ValueError):
            self.migrate()
        self.path.unlink()
        self.path.write_bytes(foreign.read_bytes())
        state = self.path.parent
        renamed = self.base / "state-moved"
        state.rename(renamed)
        state.symlink_to(renamed, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.migrate()

    def test_atomic_failure_does_not_activate_mapping(self):
        with mock.patch("baton_memory_migration.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertFalse((self.path.parent / "memory-scopes.json").exists())

    def test_postpublication_durability_failure_reports_visible_commit(self):
        with mock.patch("baton_memory_migration.os.fsync", side_effect=[None, OSError("directory fsync")]):
            report = self.migrate()
        self.assertTrue(report["applied"])
        self.assertTrue(report["publication_warning"])
        self.assertEqual(self.store.recall(project=self.project)[0]["id"], self.legacy["id"])

    def test_dry_run_never_creates_or_opens_write_locks(self):
        for lock in (self.store.lock_path, self.path.parent / ".lock"):
            lock.unlink(missing_ok=True)
        real_open = os.open
        def guarded_open(path, flags, *args, **kwargs):
            if str(path) == ".lock" or pathlib.Path(path) == self.store.lock_path:
                raise PermissionError("read-only lock location")
            return real_open(path, flags, *args, **kwargs)
        with mock.patch("baton_memory_migration.os.open", side_effect=guarded_open):
            self.assertFalse(self.migrate(False)["applied"])
        self.assertFalse(self.store.lock_path.exists())
        self.assertFalse((self.path.parent / ".lock").exists())

    def test_same_global_and_project_lock_does_not_deadlock(self):
        env = dict(os.environ, AGENT_BATON_HOME=str(self.path.parent))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", self.old, "--apply", "--json"]
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["applied"])

    def test_apply_registers_unregistered_target_for_all_scope_consumers(self):
        self.store.unregister_project(self.project)
        self.assertEqual(self.store.active_memories(all_scopes=True), [])
        report = self.migrate()
        self.assertEqual([e["id"] for e in self.store.active_memories(all_scopes=True)], [self.legacy["id"]])
        self.assertTrue(report.get("target_registered"))
        self.assertEqual(self.store.why("legacy")["count"], 1)
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))

    def test_unrelated_invalid_utf8_cannot_revive_older_public_key(self):
        self.add("same", str(self.project), "2024-01-01T00:00:00Z")
        self.add("same", self.old, "2025-01-01T00:00:00Z", private=True)
        self.migrate()
        with self.path.open("ab") as stream:
            stream.write(b'{"kind":"workbench","summary":"bad ' + bytes([255]) + b' byte"}\n')
        self.assertNotIn("same", [e["memory_key"] for e in self.store.recall(project=self.project)])
        self.assertEqual(len([e for e in self.store.recall(project=self.project, include_private=True)
                              if e["memory_key"] == "same"]), 1)

    def test_alias_limit_refuses_publication_without_invalidating_old_aliases(self):
        aliases = [str(self.base / ("s" + str(i))) for i in range(1024)]
        meta = self.path.parent / "memory-scopes.json"
        meta.write_text(json.dumps(dict(version=1, project=str(self.project), old_projects=aliases)))
        supported = self.add("supported", aliases[0], "2024-01-01T00:00:00Z")
        before = meta.read_bytes()
        with self.assertRaises(ValueError):
            self.migrate()
        self.assertEqual(meta.read_bytes(), before)
        self.assertIn(supported["id"], [e["id"] for e in self.store.recall(project=self.project)])

    def test_source_symlink_loop_fails_closed_without_crashing_doctor(self):
        alias = self.base / "loop"
        alias.symlink_to(self.project, target_is_directory=True)
        self.add("alias", str(alias), "2024-01-01T00:00:00Z")
        self.store.migrate_memory_scope(self.project, str(alias), apply=True)
        alias.unlink()
        alias.symlink_to(alias)
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_repeated_migration_does_not_count_source_keys_as_collisions(self):
        self.assertEqual(self.migrate()["shared_keys"], 0)
        self.assertEqual(self.migrate(False)["shared_keys"], 0)

    def second_move(self):
        previous = self.project
        middle = self.add("middle", str(previous), "2025-01-01T00:00:00Z")
        self.migrate()
        current = self.base / "third" / "repo"
        current.parent.mkdir(parents=True)
        previous.rename(current)
        self.project = current
        self.path = current / ".agent-baton" / "events.jsonl"
        return previous, middle

    def assert_successive_second_move(self, middle_first):
        previous, middle = self.second_move()
        history = self.path.read_bytes()
        scopes = [str(previous), self.old] if middle_first else [self.old, str(previous)]
        expected_ids = [middle["id"], self.legacy["id"]] if middle_first else [self.legacy["id"], middle["id"]]
        metadata = self.path.parent / "memory-scopes.json"
        # Merely registering the new host cannot inherit the old host's aliases.
        self.store.register_project(self.project)
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(any("wrong-host" in p for p in self.store.doctor()))
        first = self.store.migrate_memory_scope(self.project, scopes[0], apply=True)
        self.assertTrue(first["rehosting"])
        self.assertEqual(first["previous_project"], str(previous))
        self.assertEqual(first["aliases_reset"], [self.old])
        self.assertEqual(first["aliases_after"], [scopes[0]])
        self.assertFalse(first["already_mapped"])
        self.assertEqual(json.loads(metadata.read_text())["project"], str(self.project))
        self.assertEqual(json.loads(metadata.read_text())["old_projects"], [scopes[0]])
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], expected_ids[:1])
        self.assertTrue(any("unmapped memory scope" in p for p in self.store.doctor()))
        second = self.store.migrate_memory_scope(self.project, scopes[1], apply=True)
        self.assertFalse(second["rehosting"])
        self.assertEqual(second["aliases_reset"], [])
        self.assertEqual(second["aliases_after"], sorted(scopes))
        self.assertEqual(json.loads(metadata.read_text())["old_projects"], sorted(scopes))
        recalled = self.store.recall(project=self.project)
        self.assertEqual({e["id"] for e in recalled}, set(expected_ids))
        self.assertEqual({e["original_project"] for e in recalled}, set(scopes))
        self.assertTrue(all(e["project"] == str(self.project) for e in recalled))
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))
        self.assertEqual(self.path.read_bytes(), history)
        self.assertEqual({e["project"] for e in self.store.read_jsonl(self.path)}, set(scopes))
        self.assertFalse((self.store.root / "semantic").exists())
        self.assertTrue(self.store.migrate_memory_scope(self.project, scopes[0], apply=True)["already_mapped"])

    def test_second_move_explicit_a_then_b_without_inheritance(self):
        self.assert_successive_second_move(middle_first=False)

    def test_second_move_explicit_b_then_a_without_inheritance(self):
        self.assert_successive_second_move(middle_first=True)

    def test_second_move_dry_run_reports_reset_without_bytes_or_lock_changes(self):
        previous, _ = self.second_move()
        self.add("legacy", str(previous), "2025-02-01T00:00:00Z")
        metadata = self.path.parent / "memory-scopes.json"
        watched = [self.path, metadata, self.store.projects_path]
        for lock in (self.store.lock_path, self.path.parent / ".lock"):
            lock.unlink(missing_ok=True)
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched}
        entries = sorted(self.path.parent.iterdir())
        real_open = os.open
        def guarded_open(path, flags, *args, **kwargs):
            if str(path) == ".lock" or pathlib.Path(path) == self.store.lock_path:
                raise AssertionError("dry-run opened a write lock")
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                raise AssertionError("dry-run opened a writable file")
            return real_open(path, flags, *args, **kwargs)
        with mock.patch("baton_memory_migration.os.open", side_effect=guarded_open):
            report = self.store.migrate_memory_scope(self.project, str(previous), apply=False)
        self.assertFalse(report["applied"])
        self.assertTrue(report["rehosting"])
        self.assertEqual(report["previous_project"], str(previous))
        self.assertEqual(report["aliases_reset"], [self.old])
        self.assertEqual(report["aliases_after"], [str(previous)])
        self.assertFalse(report["already_mapped"])
        # A is reset, so its matching key does not count as a current identity.
        self.assertEqual(report["shared_keys"], 0)
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched})
        self.assertEqual(entries, sorted(self.path.parent.iterdir()))
        self.assertFalse(self.store.lock_path.exists())
        self.assertFalse((self.path.parent / ".lock").exists())
        self.assertEqual(self.store.recall(project=self.project), [])

    def test_second_move_same_root_recorded_host_symlink_requires_explicit_rehosting(self):
        previous, _ = self.second_move()
        previous.symlink_to(self.project, target_is_directory=True)
        self.assertEqual(self.store.recall(project=self.project), [])
        report = self.migrate()
        self.assertTrue(report["rehosting"])
        self.assertEqual(report["aliases_after"], [self.old])
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])
        self.store.migrate_memory_scope(self.project, str(previous), apply=True)
        self.assertEqual(len(self.store.recall(project=self.project)), 2)

    def test_second_move_active_recorded_host_copy_is_rejected(self):
        previous, _ = self.second_move()
        # This can be an unregistered directory, not just a registered Git repo.
        previous.mkdir()
        metadata = self.path.parent / "memory-scopes.json"
        before = metadata.read_bytes()
        registry = self.store.projects_path.read_bytes()
        for apply in (False, True):
            for scope in (self.old, str(previous)):
                with self.subTest(apply=apply, scope=scope), self.assertRaises(ValueError):
                    self.store.migrate_memory_scope(self.project, scope, apply=apply)
        self.assertEqual(metadata.read_bytes(), before)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)
        self.assertEqual(self.store.recall(project=self.project), [])

    def test_second_move_retargeted_or_looping_recorded_host_is_rejected(self):
        previous, _ = self.second_move()
        for target in (self.other, previous):
            with self.subTest(target=target):
                previous.symlink_to(target, target_is_directory=True)
                try:
                    for apply in (False, True):
                        with self.assertRaises(ValueError):
                            self.migrate(apply)
                finally:
                    previous.unlink()

    def test_second_move_fully_validates_metadata_before_reset(self):
        previous, _ = self.second_move()
        metadata = self.path.parent / "memory-scopes.json"
        valid = json.loads(metadata.read_text())
        invalid = [[], dict(valid, version=2), dict(valid, project="relative"),
                   dict(valid, project="/"), dict(valid, project=str(previous) + "/../repo"),
                   dict(valid, old_projects="not a list"),
                   dict(valid, old_projects=[self.old, self.old]),
                   dict(valid, old_projects=[str(previous)]),
                   dict(valid, old_projects=["relative"]),
                   dict(valid, old_projects=[str(self.other)]),
                   dict(valid, old_projects=[str(self.base / ("alias" + str(i))) for i in range(1025)])]
        history = self.path.read_bytes()
        registry = self.store.projects_path.read_bytes()
        for value in invalid:
            with self.subTest(value=value):
                metadata.write_text(json.dumps(value))
                before = metadata.read_bytes()
                for apply in (False, True):
                    with self.assertRaises(ValueError):
                        self.migrate(apply)
                self.assertEqual(metadata.read_bytes(), before)
                self.assertEqual(self.store.recall(project=self.project), [])
        self.assertEqual(self.path.read_bytes(), history)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)

    def test_second_move_unsafe_or_oversized_metadata_still_rejected(self):
        self.second_move()
        metadata = self.path.parent / "memory-scopes.json"
        valid = metadata.read_bytes()
        history = self.path.read_bytes()
        for mode in ("symlink", "hardlink", "oversized", "corrupt"):
            with self.subTest(mode=mode):
                metadata.unlink()
                target = self.base / ("second-" + mode)
                target.write_bytes(valid)
                if mode == "symlink":
                    metadata.symlink_to(target)
                elif mode == "hardlink":
                    os.link(target, metadata)
                elif mode == "oversized":
                    metadata.write_bytes(valid + b" " * (256 * 1024))
                else:
                    metadata.write_bytes(b"{broken")
                before = metadata.read_bytes()
                for apply in (False, True):
                    with self.assertRaises(ValueError):
                        self.migrate(apply)
                self.assertEqual(metadata.read_bytes(), before)
                self.assertEqual(self.store.recall(project=self.project), [])
        self.assertEqual(self.path.read_bytes(), history)

    def test_second_move_unknown_scope_or_ambiguity_does_not_rehost(self):
        self.second_move()
        metadata = self.path.parent / "memory-scopes.json"
        before = metadata.read_bytes()
        registry = self.store.projects_path.read_bytes()
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "not present"):
                self.store.migrate_memory_scope(self.project, str(self.base / "unknown"), apply=apply)
        self.store._append(self.other / ".agent-baton" / "events.jsonl", self.legacy)
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                self.migrate(apply)
        self.assertEqual(metadata.read_bytes(), before)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)

    def test_second_move_failure_before_publication_preserves_wrong_host(self):
        self.second_move()
        metadata = self.path.parent / "memory-scopes.json"
        before = metadata.read_bytes()
        # Register first so the injected failure is only alias publication.
        self.store.register_project(self.project)
        with mock.patch("baton_memory_migration.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(metadata.read_bytes(), before)
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(any("wrong-host" in p for p in self.store.doctor()))

    def test_second_move_publication_warning_and_registration_are_preserved(self):
        self.second_move()
        history = self.path.read_bytes()
        # The first fsync publishes target registration, the next the metadata
        # file, and the final directory durability confirmation fails.
        with mock.patch("baton_memory_migration.os.fsync", side_effect=[None, None, OSError("directory fsync")]):
            report = self.migrate()
        self.assertTrue(report["applied"])
        self.assertTrue(report["target_registered"])
        self.assertTrue(report["publication_warning"])
        self.assertEqual(report["aliases_after"], [self.old])
        canonical = [e for e in self.store.active_memories(all_scopes=True)
                     if e.get("project") == str(self.project)]
        self.assertEqual([e["id"] for e in canonical], [self.legacy["id"]])
        self.assertEqual(self.path.read_bytes(), history)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_second_move_cli_preview_apply_and_recall_share_rehosting_plan(self):
        previous, middle = self.second_move()
        metadata = self.path.parent / "memory-scopes.json"
        before = metadata.read_bytes()
        history = self.path.read_bytes()
        env = dict(os.environ, AGENT_BATON_HOME=str(self.store.root))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", str(previous), "--json"]
        dry = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        plan = json.loads(dry.stdout)
        self.assertFalse(plan["applied"])
        self.assertTrue(plan["rehosting"])
        self.assertEqual(plan["aliases_reset"], [self.old])
        self.assertEqual(plan["aliases_after"], [str(previous)])
        self.assertEqual(metadata.read_bytes(), before)
        applied = subprocess.run(cmd + ["--apply"], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        report = json.loads(applied.stdout)
        self.assertTrue(report["applied"])
        for key in ("rehosting", "previous_project", "aliases_reset", "aliases_after", "shared_keys"):
            self.assertEqual(plan[key], report[key])
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "baton"), "recall",
                                 "--project", str(self.project), "--json"],
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([e["id"] for e in json.loads(result.stdout)], [middle["id"]])
        self.assertEqual(self.path.read_bytes(), history)

    def test_cli_dry_run_and_apply_share_recall_engine(self):
        env = dict(os.environ, AGENT_BATON_HOME=str(self.store.root))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", self.old, "--json"]
        dry = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(json.loads(dry.stdout)["applied"])
        applied = subprocess.run(cmd + ["--apply"], env=env, capture_output=True, text=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "baton"), "recall",
                                 "--project", str(self.project), "--json"],
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]["id"], self.legacy["id"])


if __name__ == "__main__":
    unittest.main()

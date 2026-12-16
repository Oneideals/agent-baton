"""Explicit local scope migration; no real runtime state or network.

M6 keeps memory truth in the Memory API v1 service, so these tests write
memories through ``Store.remember`` (which addresses the service by scope id)
instead of appending legacy ``events.jsonl`` memory records.  A memory that
"belongs to the old host" is written while that host still exists, then the
host is removed and only the alias published by ``migrate_memory_scope`` makes
it readable again through the project.
"""
import json
import os
import pathlib
import shutil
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
            self._init(project)
            self.store.register_project(project)
        self.old_path = self.base / "old" / "repo"
        self._init(self.old_path)
        self.old = str(self.old_path)
        self.path = self.project / ".agent-baton" / "events.jsonl"
        self.metadata = self.path.parent / "memory-scopes.json"
        # Memory truth lives in the service; the legacy event log stays empty.
        self.legacy = self.remember("legacy", self.old)

    def _init(self, project):
        project.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
        state = project / ".agent-baton"
        state.mkdir(exist_ok=True)
        (state / "events.jsonl").write_bytes(b"")

    @staticmethod
    def _bytes(path):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return b""

    def remember(self, key, project, text="database readonly snapshot", *, category="lesson", **kwargs):
        return self.store.remember("test", key, category, text,
                                   project=pathlib.Path(project), **kwargs)

    def add(self, key, scope, ts, **kwargs):
        """Seed a pre-retirement legacy event-log memory record in place.

        Normal writes now reject ``kind=memory``; only doctor's unmapped-scope
        scan still reads legacy JSONL, so tests append the old record directly.
        """
        event = self.store._event(dict(
            kind="memory", tool="test", project=scope, memory_key=key,
            category="lesson", summary="database readonly snapshot", memory_status="active",
            ts=ts, **kwargs))
        prior = self.store.read_jsonl(self.path)
        event["seq"] = max([int(x.get("seq", 0) or 0) for x in prior] + [0]) + 1
        event.setdefault("actor", event.get("tool") or "system")
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        return event

    def forget_old(self):
        if self.old_path.exists():
            shutil.rmtree(self.old_path)
            self.store.unregister_project(self.old_path)

    def migrate(self, apply=True):
        self.forget_old()
        return self.store.migrate_memory_scope(self.project, self.old, apply=apply)

    def test_dry_run_is_read_only_and_reports_collision_count(self):
        current = self.remember("legacy", str(self.project))
        self.forget_old()
        before = self.path.read_bytes()
        metadata = self.metadata.read_bytes()
        registry = self.store.projects_path.read_bytes()
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [current["id"]])
        report = self.migrate(False)
        self.assertFalse(report["applied"])
        self.assertEqual(report["source_events"], 1)
        self.assertEqual(report["shared_keys"], 1)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(metadata, self.metadata.read_bytes())
        self.assertEqual(registry, self.store.projects_path.read_bytes())

    def test_apply_preserves_truth_and_restores_canonical_cli_mcp_sources(self):
        before = self.path.read_bytes()
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertTrue(self.migrate()["applied"])
        self.assertEqual(before, self.path.read_bytes())
        recalled = self.store.recall(project=self.project)
        self.assertEqual([e["id"] for e in recalled], [self.legacy["id"]])
        self.assertEqual([e["memory_id"] for e in recalled], [self.legacy["memory_id"]])
        self.assertEqual(recalled[0]["project"], str(self.project))
        self.assertEqual(self.store.recall(), [])
        self.assertEqual(self.store.recall(project=self.other), [])
        self.assertEqual(semantic._project_sources(self.store, self.project), recalled)
        self.assertFalse((self.store.root / "semantic").exists())
        chain = self.store.why("legacy", project=self.project)["chain"]
        self.assertEqual([e["id"] for e in chain], [self.legacy["id"]])
        self.assertEqual(self.metadata.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.migrate()["already_mapped"])

    def test_expiry_private_and_category_are_enforced_per_scope(self):
        self.remember("k0", self.old)
        self.remember("k0", self.old, private=True)
        self.remember("k1", self.old, expires_at="2020-01-01T00:00:00Z")
        self.remember("k2", self.old, category="decision")
        self.remember("k3", self.old)
        self.migrate()
        keys = lambda **kw: sorted(e["memory_key"] for e in self.store.recall(project=self.project, **kw))
        self.assertEqual(keys(category="lesson"), ["k3", "legacy"])
        # The newer private revision replaces the public one in its own scope.
        self.assertEqual(keys(category="lesson", include_private=True), ["k0", "k3", "legacy"])
        self.assertEqual(keys(), ["k2", "k3", "legacy"])

    def test_private_alias_memory_is_hidden_from_public_reads(self):
        self.remember("same", str(self.project), "current public truth")
        self.remember("same", self.old, "legacy private truth", private=True)
        self.migrate()
        public = self.store.recall(project=self.project)
        self.assertEqual(sorted(e["memory_key"] for e in public), ["legacy", "same"])
        same = [e for e in public if e["memory_key"] == "same"]
        self.assertEqual(len(same), 1)
        self.assertFalse(same[0]["private"])
        # One active identity per key: the alias scope never doubles it.
        private = self.store.recall(project=self.project, include_private=True)
        self.assertEqual(sorted(e["memory_key"] for e in private), ["legacy", "same"])

    def test_mapping_only_changes_project_file_not_workbench_or_foreign_file(self):
        self.store._append(self.store.workbench_path, self.store._event(dict(
            kind="workbench", tool="test", summary="global workbench note")))
        foreign = self.remember("foreign", str(self.other))
        workbench = self._bytes(self.store.workbench_path)
        other_events = (self.other / ".agent-baton" / "events.jsonl").read_bytes()
        other_metadata = self.other / ".agent-baton" / "memory-scopes.json"
        other_metadata.write_text(json.dumps(dict(version=1, project=str(self.other),
                                                  old_projects=[self.old])))
        with self.assertRaises(ValueError):
            self.migrate()
        other_metadata.write_text(json.dumps(dict(version=1, project=str(self.other),
                                                  old_projects=[])))
        self.migrate()
        self.assertEqual(self._bytes(self.store.workbench_path), workbench)
        self.assertEqual((self.other / ".agent-baton" / "events.jsonl").read_bytes(), other_events)
        self.assertEqual([e["id"] for e in self.store.recall(project=self.other)], [foreign["id"]])
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])

    def test_existing_source_or_unobserved_scope_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.migrate_memory_scope(self.project, self.old, apply=True)
        self.forget_old()
        for old in (str(self.base / "unknown"), "repo", self.old + "/../repo", "/"):
            with self.subTest(old=old), self.assertRaises(ValueError):
                self.store.migrate_memory_scope(self.project, old, apply=True)

    def test_copied_metadata_cannot_grant_other_host_identity(self):
        self.migrate()
        (self.other / ".agent-baton" / "memory-scopes.json").write_bytes(self.metadata.read_bytes())
        with self.assertRaises(ValueError):
            self.store.recall(project=self.other)
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_corrupt_symlink_hardlink_metadata_fails_closed_without_truth_loss(self):
        self.migrate()
        original = self.metadata.read_bytes()
        for mode in ("corrupt", "symlink", "hardlink"):
            with self.subTest(mode=mode):
                self.metadata.unlink()
                if mode == "corrupt":
                    self.metadata.write_text("[]")
                else:
                    target = self.base / mode
                    target.write_bytes(original)
                    if mode == "symlink":
                        self.metadata.symlink_to(target)
                    else:
                        os.link(target, self.metadata)
                with self.assertRaises(ValueError):
                    self.store.recall(project=self.project)
                with self.assertRaises(ValueError):
                    self.migrate()
                self.assertTrue(any("memory scope" in p for p in self.store.doctor()))
        self.metadata.unlink()
        self.metadata.write_bytes(original)
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])

    def test_doctor_reports_unmapped_scope_and_stops_after_apply(self):
        self.add("legacy", self.old, "2024-01-01T00:00:00Z")
        self.assertTrue(any("unmapped memory scope" in p for p in self.store.doctor()))
        self.migrate()
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))

    def test_reappeared_source_fails_closed_until_review(self):
        self.migrate()
        pathlib.Path(self.old).mkdir(parents=True)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_same_root_existing_symlink_is_allowed_but_retarget_is_not(self):
        alias = self.base / "same-root"
        alias.symlink_to(self.project, target_is_directory=True)
        self.remember("alias", str(alias))
        self.store.migrate_memory_scope(self.project, str(alias), apply=True)
        self.assertEqual([e["memory_key"] for e in self.store.recall(project=self.project)], ["alias"])
        alias.unlink()
        alias.symlink_to(self.other, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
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
        self.forget_old()
        with mock.patch("baton_memory_migration.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(self.store.recall(project=self.project), [])
        self.assertFalse(self.metadata.exists())

    def test_postpublication_durability_failure_reports_visible_commit(self):
        self.forget_old()
        with mock.patch("baton_memory_migration.os.fsync", side_effect=[None, OSError("directory fsync")]):
            report = self.migrate()
        self.assertTrue(report["applied"])
        self.assertTrue(report["publication_warning"])
        self.assertEqual(self.store.recall(project=self.project)[0]["id"], self.legacy["id"])

    def test_dry_run_never_creates_or_opens_write_locks(self):
        self.forget_old()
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
        self.forget_old()
        env = dict(os.environ, AGENT_BATON_HOME=str(self.path.parent))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", self.old, "--apply", "--json"]
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["applied"])

    def test_apply_registers_unregistered_target_for_all_scope_consumers(self):
        self.forget_old()
        self.store.unregister_project(self.project)
        self.assertEqual(self.store.active_memories(all_scopes=True), [])
        report = self.migrate()
        self.assertTrue(report.get("target_registered"))
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], [self.legacy["id"]])
        self.assertEqual(self.store.why("legacy", project=self.project)["count"], 1)
        # An alias scope is read through its project only; all-scope enumeration
        # never widens to a scope no live project currently owns.
        self.assertEqual(self.store.active_memories(all_scopes=True), [])
        self.assertEqual(self.store.why("legacy")["count"], 0)
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))

    def test_legacy_log_bytes_cannot_change_service_truth(self):
        self.remember("same", str(self.project), "current public truth")
        self.remember("same", self.old, "legacy private truth", private=True)
        self.migrate()
        public = [e["id"] for e in self.store.recall(project=self.project)]
        with self.path.open("ab") as stream:
            stream.write(b'{"kind":"workbench","summary":"bad ' + bytes([255]) + b' byte"}\n')
        self.assertEqual([e["id"] for e in self.store.recall(project=self.project)], public)
        self.assertEqual(len([e for e in self.store.recall(project=self.project, include_private=True)
                              if e["memory_key"] == "same"]), 1)

    def test_alias_limit_refuses_publication_without_invalidating_old_aliases(self):
        aliases = [str(self.base / ("s" + str(i))) for i in range(1024)]
        supported = self.remember("supported", str(self.project))
        self.metadata.write_text(json.dumps(dict(version=1, project=str(self.project),
                                                 old_projects=aliases)))
        before = self.metadata.read_bytes()
        with self.assertRaises(ValueError):
            self.migrate()
        self.assertEqual(self.metadata.read_bytes(), before)
        self.assertIn(supported["id"], [e["id"] for e in self.store.recall(project=self.project)])

    def test_source_symlink_loop_fails_closed_without_crashing_doctor(self):
        alias = self.base / "loop"
        alias.symlink_to(self.project, target_is_directory=True)
        self.remember("alias", str(alias))
        self.store.migrate_memory_scope(self.project, str(alias), apply=True)
        alias.unlink()
        alias.symlink_to(alias)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
        self.assertTrue(any("memory scope" in p for p in self.store.doctor()))

    def test_repeated_migration_does_not_count_source_keys_as_collisions(self):
        self.assertEqual(self.migrate()["shared_keys"], 0)
        self.assertEqual(self.migrate(False)["shared_keys"], 0)

    def second_move(self):
        previous = self.project
        middle = self.remember("middle", str(previous))
        self.migrate()
        current = self.base / "third" / "repo"
        current.parent.mkdir(parents=True)
        previous.rename(current)
        self.project = current
        self.path = current / ".agent-baton" / "events.jsonl"
        self.metadata = self.path.parent / "memory-scopes.json"
        return previous, middle

    def assert_successive_second_move(self, middle_first):
        previous, middle = self.second_move()
        history = self.path.read_bytes()
        scopes = [str(previous), self.old] if middle_first else [self.old, str(previous)]
        expected_ids = [middle["id"], self.legacy["id"]] if middle_first else [self.legacy["id"], middle["id"]]
        # Merely registering the new host cannot inherit the old host's aliases.
        self.store.register_project(self.project)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
        self.assertTrue(any("wrong-host" in p for p in self.store.doctor()))
        first = self.store.migrate_memory_scope(self.project, scopes[0], apply=True)
        self.assertTrue(first["rehosting"])
        self.assertEqual(first["previous_project"], str(previous))
        self.assertEqual(first["aliases_reset"], [self.old])
        self.assertEqual(first["aliases_after"], [scopes[0]])
        self.assertFalse(first["already_mapped"])
        self.assertEqual(json.loads(self.metadata.read_text())["project"], str(self.project))
        self.assertEqual(json.loads(self.metadata.read_text())["old_projects"], [scopes[0]])
        # The moved project's own scope stays readable either way; adopting the
        # recorded host as an alias adds no second identity, while adopting the
        # unrelated old host makes the legacy memory readable immediately.
        first_ids = {e["id"] for e in self.store.recall(project=self.project)}
        self.assertEqual(first_ids, {middle["id"]} if middle_first else set(expected_ids))
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))
        second = self.store.migrate_memory_scope(self.project, scopes[1], apply=True)
        self.assertFalse(second["rehosting"])
        self.assertEqual(second["aliases_reset"], [])
        self.assertEqual(second["aliases_after"], sorted(scopes))
        self.assertEqual(json.loads(self.metadata.read_text())["old_projects"], sorted(scopes))
        recalled = self.store.recall(project=self.project)
        self.assertEqual({e["id"] for e in recalled}, set(expected_ids))
        self.assertTrue(all(e["project"] == str(self.project) for e in recalled))
        self.assertFalse(any("memory scope" in p for p in self.store.doctor()))
        self.assertEqual(self.path.read_bytes(), history)
        self.assertFalse((self.store.root / "semantic").exists())
        self.assertTrue(self.store.migrate_memory_scope(self.project, scopes[0], apply=True)["already_mapped"])

    def test_second_move_explicit_a_then_b_without_inheritance(self):
        self.assert_successive_second_move(middle_first=False)

    def test_second_move_explicit_b_then_a_without_inheritance(self):
        self.assert_successive_second_move(middle_first=True)

    def test_second_move_dry_run_reports_reset_without_bytes_or_lock_changes(self):
        previous, _ = self.second_move()
        watched = [self.path, self.metadata, self.store.projects_path]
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
        # A is reset, so its own scope is not a competing identity.
        self.assertEqual(report["shared_keys"], 0)
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in watched})
        self.assertEqual(entries, sorted(self.path.parent.iterdir()))
        self.assertFalse(self.store.lock_path.exists())
        self.assertFalse((self.path.parent / ".lock").exists())
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)

    def test_second_move_same_root_recorded_host_symlink_requires_explicit_rehosting(self):
        previous, middle = self.second_move()
        previous.symlink_to(self.project, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
        report = self.migrate()
        self.assertTrue(report["rehosting"])
        self.assertEqual(report["aliases_after"], [self.old])
        # The moved project keeps its own scope; the adopted old host adds the
        # legacy memory beside it.
        self.assertEqual({e["id"] for e in self.store.recall(project=self.project)},
                         {self.legacy["id"], middle["id"]})
        self.store.migrate_memory_scope(self.project, str(previous), apply=True)
        self.assertEqual(len(self.store.recall(project=self.project)), 2)

    def test_second_move_active_recorded_host_copy_is_rejected(self):
        previous, _ = self.second_move()
        # This can be an unregistered directory, not just a registered Git repo.
        previous.mkdir()
        before = self.metadata.read_bytes()
        registry = self.store.projects_path.read_bytes()
        for apply in (False, True):
            for scope in (self.old, str(previous)):
                with self.subTest(apply=apply, scope=scope), self.assertRaises(ValueError):
                    self.store.migrate_memory_scope(self.project, scope, apply=apply)
        self.assertEqual(self.metadata.read_bytes(), before)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)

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
        valid = json.loads(self.metadata.read_text())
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
                self.metadata.write_text(json.dumps(value))
                before = self.metadata.read_bytes()
                for apply in (False, True):
                    with self.assertRaises(ValueError):
                        self.migrate(apply)
                self.assertEqual(self.metadata.read_bytes(), before)
                with self.assertRaises(ValueError):
                    self.store.recall(project=self.project)
        self.assertEqual(self.path.read_bytes(), history)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)

    def test_second_move_unsafe_or_oversized_metadata_still_rejected(self):
        self.second_move()
        valid = self.metadata.read_bytes()
        history = self.path.read_bytes()
        for mode in ("symlink", "hardlink", "oversized", "corrupt"):
            with self.subTest(mode=mode):
                self.metadata.unlink()
                target = self.base / ("second-" + mode)
                target.write_bytes(valid)
                if mode == "symlink":
                    self.metadata.symlink_to(target)
                elif mode == "hardlink":
                    os.link(target, self.metadata)
                elif mode == "oversized":
                    self.metadata.write_bytes(valid + b" " * (256 * 1024))
                else:
                    self.metadata.write_bytes(b"{broken")
                before = self.metadata.read_bytes()
                for apply in (False, True):
                    with self.assertRaises(ValueError):
                        self.migrate(apply)
                self.assertEqual(self.metadata.read_bytes(), before)
                with self.assertRaises(ValueError):
                    self.store.recall(project=self.project)
        self.assertEqual(self.path.read_bytes(), history)

    def test_second_move_unknown_scope_or_ambiguity_does_not_rehost(self):
        self.second_move()
        before = self.metadata.read_bytes()
        registry = self.store.projects_path.read_bytes()
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "not present"):
                self.store.migrate_memory_scope(self.project, str(self.base / "unknown"), apply=apply)
        # A scope another project already published is never rehosted here.
        other_metadata = self.other / ".agent-baton" / "memory-scopes.json"
        other_metadata.write_text(json.dumps(dict(version=1, project=str(self.other),
                                                  old_projects=[self.old])))
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "already owned"):
                self.store.migrate_memory_scope(self.project, self.old, apply=apply)
        self.assertEqual(self.metadata.read_bytes(), before)
        self.assertEqual(self.store.projects_path.read_bytes(), registry)

    def test_second_move_failure_before_publication_preserves_wrong_host(self):
        self.second_move()
        before = self.metadata.read_bytes()
        # Register first so the injected failure is only alias publication.
        self.store.register_project(self.project)
        with mock.patch("baton_memory_migration.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.migrate()
        self.assertEqual(self.metadata.read_bytes(), before)
        with self.assertRaises(ValueError):
            self.store.recall(project=self.project)
        self.assertTrue(any("wrong-host" in p for p in self.store.doctor()))

    def test_second_move_publication_warning_and_registration_are_preserved(self):
        _, middle = self.second_move()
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
        self.assertEqual([e["id"] for e in canonical], [middle["id"]])
        self.assertEqual(self.path.read_bytes(), history)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_second_move_cli_preview_apply_and_recall_share_rehosting_plan(self):
        previous, middle = self.second_move()
        before = self.metadata.read_bytes()
        history = self.path.read_bytes()
        env = dict(os.environ, AGENT_BATON_HOME=str(self.store.root))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", str(previous), "--json"]
        dry = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        plan = json.loads(dry.stdout)
        self.assertFalse(plan["applied"])
        self.assertTrue(plan["rehosting"])
        self.assertEqual(plan["aliases_reset"], [self.old])
        self.assertEqual(plan["aliases_after"], [str(previous)])
        self.assertEqual(self.metadata.read_bytes(), before)
        applied = subprocess.run(cmd + ["--apply"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        report = json.loads(applied.stdout)
        self.assertTrue(report["applied"])
        for key in ("rehosting", "previous_project", "aliases_reset", "aliases_after", "shared_keys"):
            self.assertEqual(plan[key], report[key])
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "baton"), "recall",
                                 "--project", str(self.project), "--json"],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([e["id"] for e in json.loads(result.stdout)], [middle["id"]])
        self.assertEqual(self.path.read_bytes(), history)

    def test_cli_dry_run_and_apply_share_recall_engine(self):
        self.forget_old()
        env = dict(os.environ, AGENT_BATON_HOME=str(self.store.root))
        cmd = [sys.executable, "-I", str(ROOT / "bin" / "baton"), "migrate-memory",
               "--project", str(self.project), "--from", self.old, "--json"]
        dry = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(json.loads(dry.stdout)["applied"])
        applied = subprocess.run(cmd + ["--apply"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        result = subprocess.run([sys.executable, "-I", str(ROOT / "bin" / "baton"), "recall",
                                 "--project", str(self.project), "--json"],
                                env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)[0]["id"], self.legacy["id"])


if __name__ == "__main__":
    unittest.main()

"""M5b synthetic tests: snapshot, plan, import, reconcile, window, fallback."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import pathlib
import secrets
import shutil
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clients.memory_client import MemoryUnavailable  # noqa: E402
from migration.baton import cli, fallback, window  # noqa: E402
from migration.baton.common import MigrationError  # noqa: E402
from migration.baton.importer import ImportInterrupted, import_snapshot  # noqa: E402
from migration.baton.plan import build_plan, plan_summary  # noqa: E402
from migration.baton.reconcile import reconcile_snapshot  # noqa: E402
from migration.baton.source import (  # noqa: E402
    check_source_drift,
    create_source_snapshot,
    verify_snapshot,
)
from service.api.app import TokenRegistry  # noqa: E402
from service.api.server import build_server  # noqa: E402
from service.domain.service import MemoryService  # noqa: E402
from service.storage.ledger import DeletionLedger  # noqa: E402
from clients.memory_client import MemoryClient  # noqa: E402

ALIAS_NAME = "legacy-project-name"
EXPLICIT_SCOPE = "proj_0123456789abcdef01234567"


def event(event_id, key, ts, summary, *, status="active", category="lesson", seq=1, **extra):
    payload = {
        "schema": 2,
        "id": event_id,
        "ts": ts,
        "kind": "memory",
        "tool": "test",
        "summary": summary,
        "memory_key": key,
        "category": category,
        "memory_status": status,
        "private": False,
        "seq": seq,
    }
    payload.update(extra)
    return payload


class Fixture:
    def __init__(self, base: pathlib.Path, *, variant: str = "normal") -> None:
        self.base = base
        self.source = base / "legacy"
        self.source.mkdir(parents=True)
        (self.source / "archive").mkdir()
        self.project = base / "project"
        self.project.mkdir()
        self.empty_project = base / "empty-project"
        self.empty_project.mkdir()
        self.alias = str(base / ALIAS_NAME)
        state = self.project / ".agent-baton"
        state.mkdir()
        scope_id = EXPLICIT_SCOPE
        meta = {
            "version": 1,
            "project": str(self.project.resolve()),
            "old_projects": [self.alias],
            "scope_id": scope_id,
        }
        (state / "memory-scopes.json").write_text(json.dumps(meta), encoding="utf-8")
        registry = {
            str(self.project.resolve()): {"path": str(self.project.resolve())},
            str(self.empty_project.resolve()): {"path": str(self.empty_project.resolve())},
        }
        (self.source / "projects.json").write_text(json.dumps(registry), encoding="utf-8")

        arch = event(
            "ev_arch", "k_arch", "2026-01-01T00:00:00Z", "archive old public",
            status="superseded", category="decision", seq=1,
            superseded_by="ev_equal_new",
        )
        equal_old = event(
            "ev_equal_old", "k_eq", "2026-01-03T00:00:00Z", "equal timestamp archive",
            category="decision", seq=2,
        )
        archive_lines = [arch, equal_old]
        if variant == "conflict_id":
            archive_lines.append(event(
                "ev_arch", "k_arch", "2026-01-01T00:00:00Z", "conflicting duplicate",
                status="superseded", category="decision", seq=3,
            ))
        (self.source / "archive" / "workbench-20260101.jsonl").write_text(
            "\n".join(json.dumps(item) for item in archive_lines) + "\n", encoding="utf-8"
        )
        workbench = [
            {"schema": 2, "id": "nonmem_task", "ts": "2026-01-01T00:00:00Z", "kind": "checkpoint",
             "tool": "test", "summary": "checkpoint not memory", "seq": 0},
            arch,  # identical duplicate event id and content, separate occurrence
            event("ev_equal_new", "k_eq", "2026-01-03T00:00:00Z", "equal timestamp workbench",
                  category="decision", seq=2),
            event("ev_pub_v1", "k_pub", "2026-01-04T00:00:00Z", "public version one",
                  category="decision", seq=3),
            event("ev_pub_v2", "k_pub", "2026-01-05T00:00:00Z", "public version two",
                  category="lesson", seq=4, verified=True, confidence="high",
                  files=["README.md"], source_session="sess-pub"),
            event("ev_priv", "k_priv", "2026-01-06T00:00:00Z", "private secret value",
                  private=True, category="preference", seq=5),
            event("ev_exp", "k_exp", "2026-01-07T00:00:00Z", "expired value",
                  expires_at="2020-01-01T00:00:00Z", seq=6),
            event("ev_future", "k_future", "2026-01-08T00:00:00Z", "future expiring value",
                  expires_at="2099-01-01T00:00:00Z", seq=7),
            event("ev_rev", "k_rev", "2026-01-09T00:00:00Z", "revoked latest",
                  status="superseded", category="plan", seq=8),
            event("ev_mix_v1", "k_mix", "2026-01-10T00:00:00Z", "mixed version one public",
                  category="progress", seq=9),
            event("ev_mix_v2", "k_mix", "2026-01-11T00:00:00Z", "mixed version two private",
                  category="progress", private=True, seq=10),
        ]
        if variant == "private_public":
            workbench = [item for item in workbench if item.get("id") not in ("ev_mix_v1", "ev_mix_v2")]
            workbench.append(event(
                "ev_mix_v1", "k_mix", "2026-01-10T00:00:00Z", "mixed version one private",
                category="progress", private=True, seq=9,
            ))
            workbench.append(event(
                "ev_mix_v2", "k_mix", "2026-01-11T00:00:00Z", "mixed version two public",
                category="progress", private=False, seq=10,
            ))
        if variant == "dup_seq":
            workbench.append(event(
                "ev_dupseq", "k_dupseq", "2026-01-12T00:00:00Z", "duplicate seq", seq=4,
            ))
        text = "\n".join(json.dumps(item) for item in workbench) + "\n"
        if variant == "corrupt_json":
            text += "{not-json\n"
        (self.source / "workbench.jsonl").write_text(text, encoding="utf-8")

        project_events = [
            {"schema": 2, "id": "nonmem_proj", "ts": "2026-01-02T00:00:00Z", "kind": "handoff",
             "tool": "test", "summary": "handoff stays in BATON", "seq": 0},
            event(
                "ev_proj", "k_proj", "2026-01-02T12:00:00Z", "project memory with alias",
                project=self.alias, category="project", seq=1, files=["src/a.py"],
                verified=True, confidence="medium", source_session="sess-proj",
            ),
        ]
        if variant == "private_public":
            project_events.append(event(
                "ev_proj_host", "k_proj", "2026-01-02T13:00:00Z", "project host memory",
                project=str(self.project.resolve()), category="project", seq=2,
            ))
        if variant == "bad_alias":
            project_events.append(event(
                "ev_unmapped", "k_bad", "2026-01-12T00:00:00Z", "unknown project",
                project="/not/the/registered/project", category="project", seq=2,
            ))
        (state / "events.jsonl").write_text(
            "\n".join(json.dumps(item) for item in project_events) + "\n", encoding="utf-8"
        )


def source_hashes(source: pathlib.Path) -> dict[str, str]:
    import hashlib
    return {
        str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(source.rglob("*")) if path.is_file()
    }


class ServiceHarness:
    def __init__(self, root: pathlib.Path, scopes: list[str], *, write_gate_path=None) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.home = root / "service-home"
        self.owner_token = "tok_owner_" + secrets.token_urlsafe(18)
        self.public_token = "tok_public_" + secrets.token_urlsafe(18)
        token_path = root / "tokens.json"
        self.token_path = token_path
        token_path.write_text(json.dumps({"tokens": [
            {"token": self.owner_token, "tenant_id": "local", "can_read_private": True,
             "can_import": True, "actor": "owner"},
            {"token": self.public_token, "tenant_id": "local", "can_read_private": False,
             "scopes": scopes, "actor": "public"},
        ]}), encoding="utf-8")
        os.chmod(token_path, 0o600)
        with contextlib.redirect_stdout(sys.stderr):
            self.server = build_server(self.home, TokenRegistry.from_file(token_path),
                                       host="127.0.0.1", port=0, write_gate_path=write_gate_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self.owner = MemoryClient(self.url, self.owner_token)
        self.public = MemoryClient(self.url, self.public_token)
        self.stopped = False

    @property
    def db_path(self) -> pathlib.Path:
        return self.home / "governance.sqlite3"

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.server.service is not None:
            self.server.service.close()


def snapshot_of(fixture: Fixture, dest: pathlib.Path) -> dict:
    return create_source_snapshot(fixture.source, dest)


class SourceSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="m5b-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_snapshot_manifest_duplicates_non_memory_and_restore(self) -> None:
        fixture = Fixture(self.tmp / "f1")
        snapshot = self.tmp / "snap"
        manifest = snapshot_of(fixture, snapshot)
        self.assertEqual(manifest["counts"]["unique_memory_events"], 12)
        self.assertEqual(manifest["counts"]["duplicate_records"], 1)
        self.assertEqual(manifest["counts"]["non_memory_events"], 2)
        self.assertEqual(manifest["counts"]["projects"], 2)
        self.assertEqual(manifest["duplicates"][0]["event_id"], "ev_arch")
        self.assertEqual(len(manifest["duplicates"][0]["locations"]), 2)
        self.assertEqual(len(manifest["duplicates"][0]["duplicate_locations"]), 1)
        project = manifest["projects"][0]
        self.assertEqual(project["scope_id"], EXPLICIT_SCOPE)
        self.assertEqual(project["old_projects"], [fixture.alias])
        self.assertEqual(manifest["projects"][1]["events_present"], False)
        report = verify_snapshot(snapshot, restore_dir=self.tmp / "restore")
        self.assertTrue(report["ok"])
        self.assertEqual(report["files_verified"], 5)
        self.assertTrue(check_source_drift(snapshot, fixture.source)["ok"])
        plan = build_plan(snapshot)
        self.assertEqual(plan["counts"]["streams"], 9)
        self.assertEqual(plan["counts"]["revisions"], 12)
        self.assertEqual(plan["counts"]["private_streams"], 2)
        self.assertEqual(plan["counts"]["revoked_streams"], 2)
        summary_text = json.dumps(plan_summary(plan))
        self.assertNotIn("public version two", summary_text)
        self.assertNotIn("private secret value", summary_text)
        # Equal timestamp follows legacy read order: archive before workbench.
        equal = next(stream for stream in plan["streams"] if stream["key"] == "k_eq")
        self.assertEqual([e["event_id"] for e in equal["events"]], ["ev_equal_old", "ev_equal_new"])
        # Mixed public->private stream is imported fully private (privacy tightening).
        mixed = next(stream for stream in plan["streams"] if stream["key"] == "k_mix")
        self.assertEqual(mixed["visibility"], "private")
        self.assertTrue(mixed["original_privacy_mixed"])
        # Historical fields preserved in plan events.
        pub = next(stream for stream in plan["streams"] if stream["key"] == "k_pub")
        self.assertEqual(pub["category"], "lesson")
        self.assertEqual([e["category"] for e in pub["events"]], ["decision", "lesson"])
        self.assertEqual(pub["events"][1]["files"], ["README.md"])
        self.assertEqual(pub["events"][1]["confidence"], "high")
        self.assertEqual(pub["events"][1]["source_session"], "sess-pub")

    def test_source_missing_project_not_treated_as_empty(self) -> None:
        fixture = Fixture(self.tmp / "f2")
        shutil.rmtree(fixture.empty_project)
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture, self.tmp / "snap")
        self.assertEqual(ctx.exception.code, "source_missing")

    def test_source_corrupt_missing_lock_symlink_and_bad_alias(self) -> None:
        fixture = Fixture(self.tmp / "f3", variant="corrupt_json")
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture, self.tmp / "snap")
        self.assertEqual(ctx.exception.code, "source_corrupt")

        fixture2 = Fixture(self.tmp / "f4", variant="bad_alias")
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture2, self.tmp / "snap2")
        self.assertEqual(ctx.exception.code, "unmapped_project_scope")

        fixture3 = Fixture(self.tmp / "f5", variant="dup_seq")
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture3, self.tmp / "snap3")
        self.assertEqual(ctx.exception.code, "sequence_ambiguous")

        fixture4 = Fixture(self.tmp / "f6")
        (fixture4.source / "workbench.jsonl").unlink()
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture4, self.tmp / "snap4")
        self.assertEqual(ctx.exception.code, "source_missing")

        fixture5 = Fixture(self.tmp / "f7")
        live_alias = fixture5.base / ALIAS_NAME
        live_alias.mkdir()
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture5, self.tmp / "snap5")
        self.assertEqual(ctx.exception.code, "project_identity_ambiguous")

    def test_old_alias_symlink_to_current_host_is_tolerated(self) -> None:
        fixture = Fixture(self.tmp / "f_alias_self")
        live_alias = fixture.base / ALIAS_NAME
        live_alias.symlink_to(fixture.project.resolve())
        manifest = snapshot_of(fixture, self.tmp / "snap_alias_self")
        project = next(
            item for item in manifest["projects"]
            if item["registry_path"] == str(fixture.project.resolve())
        )
        self.assertEqual(project["old_projects"], [fixture.alias])

    def test_same_id_content_conflict_and_private_public_transition(self) -> None:
        fixture = Fixture(self.tmp / "f8", variant="conflict_id")
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture, self.tmp / "snap")
        self.assertEqual(ctx.exception.code, "same_id_content_conflict")

        fixture2 = Fixture(self.tmp / "f9", variant="private_public")
        snap = self.tmp / "snap2"
        snapshot_of(fixture2, snap)
        with self.assertRaises(MigrationError) as ctx:
            build_plan(snap)
        self.assertEqual(ctx.exception.code, "private_public_transition")

    def test_missing_seq_preserved_as_absent_and_manifest_tamper_detected(self) -> None:
        fixture = Fixture(self.tmp / "f_seq")
        raw = event("ev_no_seq", "k_no_seq", "2026-02-02T00:00:00Z", "no seq value", seq=0)
        raw.pop("seq")
        with (fixture.source / "workbench.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(raw) + "\n")
        snap = self.tmp / "snap_seq"
        manifest = snapshot_of(fixture, snap)
        record = next(item for item in manifest["records"] if item["event_id"] == "ev_no_seq")
        self.assertIsNone(record["seq"])
        plan = build_plan(snap)
        stream = next(item for item in plan["streams"] if item["key"] == "k_no_seq")
        self.assertIsNone(stream["events"][0]["seq"])
        # Tampering the manifest duplicate list invalidates the snapshot digest.
        import os
        manifest_path = snap / "manifest.json"
        os.chmod(manifest_path, 0o600)
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_data["duplicates"][0]["event_id"] = "tampered"
        manifest_path.write_text(json.dumps(manifest_data), encoding="utf-8")
        with self.assertRaises(MigrationError) as ctx:
            verify_snapshot(snap)
        self.assertEqual(ctx.exception.code, "snapshot_corrupt")

    def test_lock_busy_and_drift_detection(self) -> None:
        fixture = Fixture(self.tmp / "f10")
        lock_path = fixture.source / ".lock"
        lock_path.write_text("", encoding="utf-8")
        handle = open(lock_path, "r+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(MigrationError) as ctx:
                snapshot_of(fixture, self.tmp / "snap")
            self.assertEqual(ctx.exception.code, "source_busy")
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        snap = self.tmp / "snap"
        snapshot_of(fixture, snap)
        with (fixture.source / "workbench.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event("ev_later", "k_later", "2026-02-01T00:00:00Z", "later", seq=99)) + "\n")
        drift = check_source_drift(snap, fixture.source)
        self.assertFalse(drift["ok"])
        self.assertTrue(drift["drift"])
        self.assertTrue(drift["file_changes"])


    def test_empty_blank_global_sources_and_invalid_non_memory_rejected(self) -> None:
        cases = [
            ("empty_workbench", lambda f: (f.source / "workbench.jsonl").write_text("", encoding="utf-8")),
            ("blank_workbench", lambda f: (f.source / "workbench.jsonl").write_text("\n  \n", encoding="utf-8")),
            ("empty_archive", lambda f: (f.source / "archive" / "workbench-20260101.jsonl").write_text("", encoding="utf-8")),
            ("blank_archive", lambda f: (f.source / "archive" / "workbench-20260101.jsonl").write_text("\n  \n", encoding="utf-8")),
            ("invalid_kind", lambda f: (f.source / "workbench.jsonl").open("a", encoding="utf-8").write(
                json.dumps({"schema": 2, "id": "bad_kind", "ts": "2026-01-01T00:00:00Z", "kind": "task",
                            "tool": "test", "summary": "bad kind", "seq": 50}) + "\n"
            )),
            ("missing_tool", lambda f: (f.source / "workbench.jsonl").open("a", encoding="utf-8").write(
                json.dumps({"schema": 2, "id": "bad_tool", "ts": "2026-01-01T00:00:00Z", "kind": "checkpoint",
                            "summary": "missing tool", "seq": 51}) + "\n"
            )),
        ]
        for name, mutate in cases:
            with self.subTest(case=name):
                fixture = Fixture(self.tmp / name)
                mutate(fixture)
                with self.assertRaises(MigrationError) as ctx:
                    create_source_snapshot(fixture.source, self.tmp / f"snap-{name}")
                self.assertIn(ctx.exception.code, ("source_corrupt", "source_missing"))

    def test_empty_and_blank_project_events_are_zero_event_projects(self) -> None:
        fixture = Fixture(self.tmp / "f_zero_project_events")
        zero_projects = []
        registry = json.loads((fixture.source / "projects.json").read_text(encoding="utf-8"))
        for name, content in (("zero-project", ""), ("blank-project", "\n  \n")):
            project = self.tmp / name
            state = project / ".agent-baton"
            state.mkdir(parents=True)
            (state / "events.jsonl").write_text(content, encoding="utf-8")
            registry[str(project.resolve())] = {"path": str(project.resolve())}
            zero_projects.append(project)
        (fixture.source / "projects.json").write_text(json.dumps(registry), encoding="utf-8")

        snap = self.tmp / "snap-zero-project-events"
        manifest = snapshot_of(fixture, snap)
        self.assertEqual(manifest["counts"]["projects"], 4)
        self.assertEqual(manifest["counts"]["source_files"], 7)
        for project in zero_projects:
            entry = next(
                item for item in manifest["projects"]
                if item["registry_path"] == str(project.resolve())
            )
            self.assertTrue(entry["events_present"])
            self.assertIsNotNone(entry["events_source_id"])
            source_file = next(
                item for item in manifest["files"]
                if item["source_id"] == entry["events_source_id"]
            )
            self.assertEqual(source_file["role"], "project_events")
            self.assertEqual(source_file["events"], 0)
            self.assertEqual(source_file["memory_events"], 0)
            self.assertEqual(source_file["non_memory_events"], 0)
            self.assertEqual(
                source_file["bytes"],
                len((project / ".agent-baton" / "events.jsonl").read_bytes()),
            )
        self.assertTrue(verify_snapshot(snap)["ok"])
        restored = self.tmp / "restore-zero-project-events"
        self.assertTrue(verify_snapshot(snap, restore_dir=restored)["ok"])
        self.assertTrue(check_source_drift(snap, fixture.source)["ok"])
        plan = build_plan(restored)
        self.assertEqual(plan["counts"]["streams"], 9)
        self.assertEqual(plan["counts"]["revisions"], 12)
        self.assertEqual(len(plan["projects"]), 4)
        summary_projects = {
            item["host_project"]: item for item in plan_summary(plan)["projects"]
        }
        for project in zero_projects:
            self.assertTrue(summary_projects[str(project.resolve())]["events_present"])

    def test_registered_project_state_requires_events_file(self) -> None:
        fixture = Fixture(self.tmp / "f_missing_project_events")
        state = self.tmp / "missing-events-project" / ".agent-baton"
        state.mkdir(parents=True)
        project = state.parent
        registry = json.loads((fixture.source / "projects.json").read_text(encoding="utf-8"))
        registry[str(project.resolve())] = {"path": str(project.resolve())}
        (fixture.source / "projects.json").write_text(json.dumps(registry), encoding="utf-8")
        with self.assertRaises(MigrationError) as ctx:
            snapshot_of(fixture, self.tmp / "snap-missing-project-events")
        self.assertEqual(ctx.exception.code, "source_missing")

    def test_duplicate_explicit_scope_id_rejected(self) -> None:
        fixture = Fixture(self.tmp / "dup_scope")
        other = self.tmp / "other-project"
        state = other / ".agent-baton"
        state.mkdir(parents=True)
        (state / "memory-scopes.json").write_text(json.dumps({
            "version": 1, "project": str(other.resolve()), "old_projects": [],
            "scope_id": EXPLICIT_SCOPE,
        }), encoding="utf-8")
        (state / "events.jsonl").write_text(json.dumps({
            "schema": 2, "id": "other_nonmem", "ts": "2026-01-02T00:00:00Z", "kind": "checkpoint",
            "tool": "test", "summary": "non memory", "seq": 0,
        }) + "\n", encoding="utf-8")
        registry = json.loads((fixture.source / "projects.json").read_text(encoding="utf-8"))
        registry[str(other.resolve())] = {"path": str(other.resolve())}
        (fixture.source / "projects.json").write_text(json.dumps(registry), encoding="utf-8")
        with self.assertRaises(MigrationError) as ctx:
            create_source_snapshot(fixture.source, self.tmp / "snap-dup-scope")
        self.assertEqual(ctx.exception.code, "project_identity_ambiguous")
        with self.assertRaises(MigrationError) as ctx:
            create_source_snapshot(fixture.source, self.tmp / "snap-global-collision",
                                   global_scope_id=EXPLICIT_SCOPE)
        self.assertEqual(ctx.exception.code, "project_identity_ambiguous")

    def test_restore_is_complete_verifiable_and_rejects_symlinks(self) -> None:
        fixture = Fixture(self.tmp / "restore-ok")
        snap = self.tmp / "snap-restore-ok"
        snapshot_of(fixture, snap)
        restored = self.tmp / "restored-full"
        report = verify_snapshot(snap, restore_dir=restored)
        self.assertTrue(report["ok"])
        self.assertTrue((restored / "manifest.json").is_file())
        self.assertTrue(verify_snapshot(restored)["ok"])
        self.assertEqual(build_plan(restored)["counts"]["streams"], 9)
        # Tampered snapshot fails before creating a partial restore directory.
        fixture_bad = Fixture(self.tmp / "restore-bad")
        snap_bad = self.tmp / "snap-restore-bad"
        snapshot_of(fixture_bad, snap_bad)
        bad_file = snap_bad / "files" / "global" / "workbench.jsonl"
        os.chmod(bad_file, 0o600)
        bad_file.write_text("tampered\n", encoding="utf-8")
        failed_restore = self.tmp / "restored-bad"
        with self.assertRaises(MigrationError) as ctx:
            verify_snapshot(snap_bad, restore_dir=failed_restore)
        self.assertEqual(ctx.exception.code, "snapshot_corrupt")
        self.assertFalse(failed_restore.exists())
        # Symlinked snapshot files are rejected even when content matches.
        fixture_link = Fixture(self.tmp / "restore-link")
        snap_link = self.tmp / "snap-restore-link"
        snapshot_of(fixture_link, snap_link)
        link_target = snap_link / "files" / "global" / "workbench.jsonl"
        outside = self.tmp / "outside-workbench.jsonl"
        shutil.copy2(link_target, outside)
        os.unlink(link_target)
        os.symlink(outside, link_target)
        with self.assertRaises(MigrationError) as ctx:
            verify_snapshot(snap_link)
        self.assertEqual(ctx.exception.code, "snapshot_corrupt")
        # A symlinked intermediate directory must not escape the snapshot root.
        fixture_dir = Fixture(self.tmp / "restore-dirsym")
        snap_dir = self.tmp / "snap-restore-dirsym"
        snapshot_of(fixture_dir, snap_dir)
        project_dir = snap_dir / "files" / "projects" / "0000"
        outside_dir = self.tmp / "outside-project-dir"
        shutil.move(str(project_dir), str(outside_dir))
        os.symlink(outside_dir, project_dir)
        with self.assertRaises(MigrationError) as ctx:
            verify_snapshot(snap_dir)
        self.assertEqual(ctx.exception.code, "snapshot_corrupt")


class ImportReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="m5b-import-"))
        self.fixture = Fixture(self.tmp / "f")
        self.snapshot = self.tmp / "snapshot"
        self.manifest = snapshot_of(self.fixture, self.snapshot)
        self.plan = build_plan(self.snapshot)
        self.service = ServiceHarness(
            self.tmp,
            ["global"] + [project["scope_id"] for project in self.plan["projects"]],
        )
        self.workdir = self.tmp / "import-work"

    def tearDown(self) -> None:
        try:
            self.service.stop()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _reconcile(self):
        return reconcile_snapshot(
            self.snapshot, self.service.owner,
            public_client=self.service.public,
            service_db=self.service.db_path,
            batch_state=self.workdir / "batch-state.json",
        )

    def test_import_interrupt_resume_rerun_and_reconcile(self) -> None:
        with self.assertRaises(ImportInterrupted):
            import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir, max_operations=2)
        state = json.loads((self.workdir / "batch-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "interrupted")
        partial_memories = self.service.owner.status().body["backlog"]
        self.assertIsInstance(partial_memories, dict)

        result = import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        self.assertTrue(result["ok"])
        self.assertEqual(result["streams"], 9)
        self.assertEqual(result["revisions"], 12)
        self.assertEqual(result["duplicates_listed"], 1)
        final_state = json.loads((self.workdir / "batch-state.json").read_text(encoding="utf-8"))
        self.assertEqual(final_state["status"], "complete")
        self.assertEqual(sum(1 for op in final_state["operations"].values() if op["op"] == "revoke"), 2)
        report = self._reconcile()
        self.assertTrue(report["ok"], report["unexplained_differences"])
        self.assertEqual(report["counts"]["expected_effective_owner"], 6)
        self.assertEqual(report["counts"]["expected_effective_public"], 4)
        self.assertEqual(report["counts"]["projection_map_audited"], 12)
        self.assertEqual(report["duplicates"][0]["event_id"], "ev_arch")
        self.assertEqual(report["duplicates"][0]["duplicate_count"], 1)

        rerun = import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        self.assertEqual(rerun["streams"], 9)
        self.assertEqual(rerun["operations_run"], result["operations_run"])
        self.assertEqual(rerun["replayed_in_run"], result["operations_run"])
        report2 = self._reconcile()
        self.assertTrue(report2["ok"], report2["unexplained_differences"])
        self.assertEqual(report2["counts"]["revisions"], 12)
        # History has no extra revisions after rerun.
        history_total = 0
        for stream in report2["streams"]:
            response = self.service.owner.history(stream["memory_id"])
            history_total += len(response.body["revisions"])
        self.assertEqual(history_total, 12)
        # Public search/snapshot must not expose private, expired or revoked content.
        snapshot_public = self.service.public.snapshot({
            "scopes": [{"tenant_id": "local", "scope_id": "global", "scope_type": "global"}],
            "limit": 100,
        })
        self.assertEqual(snapshot_public.status_code, 200)
        keys = sorted(item["key"] for item in snapshot_public.body["items"])
        self.assertEqual(keys, ["k_eq", "k_future", "k_pub"])

    def test_lost_create_response_retry_is_idempotent(self) -> None:
        fresh = ServiceHarness(
            self.tmp / "lost-service",
            ["global"] + [project["scope_id"] for project in self.plan["projects"]],
        )
        try:
            class DropFirstCreate:
                def __init__(self, inner):
                    self.inner = inner
                    self.dropped = False

                def __getattr__(self, name):
                    attr = getattr(self.inner, name)
                    if name == "create_memory":
                        def wrapped(*args, **kwargs):
                            response = attr(*args, **kwargs)
                            if not self.dropped and not response.replayed:
                                self.dropped = True
                                raise MemoryUnavailable("synthetic lost response")
                            return response
                        return wrapped
                    return attr

            workdir2 = self.tmp / "import-work-lost"
            client = DropFirstCreate(fresh.owner)
            with self.assertRaises(MigrationError) as ctx:
                import_snapshot(self.snapshot, client, workdir=workdir2)
            self.assertEqual(ctx.exception.code, "service_unavailable")
            state = json.loads((workdir2 / "batch-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "interrupted")
            result = import_snapshot(self.snapshot, fresh.owner, workdir=workdir2)
            self.assertTrue(result["ok"])
            self.assertGreater(result["replayed_in_run"], 0)
            report = reconcile_snapshot(
                self.snapshot, fresh.owner, public_client=fresh.public,
                service_db=fresh.db_path, batch_state=workdir2 / "batch-state.json",
            )
            self.assertTrue(report["ok"], report["unexplained_differences"])
            self.assertEqual(report["counts"]["revisions"], 12)
        finally:
            fresh.stop()

    def test_reconcile_detects_introduced_difference(self) -> None:
        import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        report = self._reconcile()
        memory = next(stream for stream in report["streams"] if stream["key"] == "k_pub")
        response = self.service.owner.revise_memory(
            memory["memory_id"],
            {"expected_revision": 2, "text": "tampered outside import", "reason": "test"},
            idempotency_key="tamper-revise",
        )
        self.assertEqual(response.status_code, 201)
        tampered = self._reconcile()
        self.assertFalse(tampered["ok"])
        codes = {item["code"] for item in tampered["unexplained_differences"]}
        self.assertIn("visible_item_mismatch", codes)
        self.assertIn("memory_row_mismatch", codes)

    def test_revision_provenance_source_preserved(self) -> None:
        import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        plan = build_plan(self.snapshot)
        pub = next(stream for stream in plan["streams"] if stream["key"] == "k_pub")
        # Resolve via DB audit by state mapping.
        state = json.loads((self.workdir / "batch-state.json").read_text(encoding="utf-8"))
        memory_id = next(
            item["memory_id"] for item in state["streams"].values()
            if item["key"] == "k_pub" and item["scope_id"] == "global"
        )
        history = self.service.owner.history(memory_id).body
        self.assertEqual([r["source_id"] for r in history["revisions"]],
                         [e["event_id"] for e in pub["events"]])
        report = self._reconcile()
        self.assertTrue(report["ok"], report["unexplained_differences"])


    def test_reconcile_requires_public_client_and_service_db(self) -> None:
        import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        with self.assertRaises(MigrationError) as ctx:
            reconcile_snapshot(self.snapshot, self.service.owner)
        self.assertEqual(ctx.exception.code, "invalid_request")
        with self.assertRaises(MigrationError) as ctx:
            reconcile_snapshot(
                self.snapshot, self.service.owner, public_client=self.service.public,
            )
        self.assertEqual(ctx.exception.code, "invalid_request")

    def test_import_and_reconcile_with_zero_event_project(self) -> None:
        fixture = Fixture(self.tmp / "zero-events-fixture")
        zero_project = self.tmp / "zero-events-project"
        state = zero_project / ".agent-baton"
        state.mkdir(parents=True)
        (state / "events.jsonl").write_text("", encoding="utf-8")
        registry = json.loads((fixture.source / "projects.json").read_text(encoding="utf-8"))
        registry[str(zero_project.resolve())] = {"path": str(zero_project.resolve())}
        (fixture.source / "projects.json").write_text(json.dumps(registry), encoding="utf-8")
        snapshot = self.tmp / "snap-zero-events"
        manifest = create_source_snapshot(fixture.source, snapshot)
        plan = build_plan(snapshot)
        zero_entry = next(
            item for item in manifest["projects"]
            if item["registry_path"] == str(zero_project.resolve())
        )
        self.assertTrue(zero_entry["events_present"])
        service = ServiceHarness(
            self.tmp / "zero-events-service",
            ["global"] + [project["scope_id"] for project in plan["projects"]],
        )
        try:
            workdir = self.tmp / "zero-events-import-work"
            imported = import_snapshot(snapshot, service.owner, workdir=workdir)
            self.assertTrue(imported["ok"])
            self.assertEqual(imported["streams"], 9)
            self.assertEqual(imported["revisions"], 12)
            report = reconcile_snapshot(
                snapshot, service.owner, public_client=service.public,
                service_db=service.db_path, batch_state=workdir / "batch-state.json",
            )
            self.assertTrue(report["ok"], report["unexplained_differences"])
            self.assertEqual(report["counts"]["revisions"], 12)
        finally:
            service.stop()

    def test_legacy_metadata_history_and_time_boundaries(self) -> None:
        import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)
        state = json.loads((self.workdir / "batch-state.json").read_text(encoding="utf-8"))
        def memory_id_for(key: str) -> str:
            return next(
                item["memory_id"] for item in state["streams"].values()
                if item["key"] == key
            )
        pub_history = self.service.owner.history(memory_id_for("k_pub")).body["revisions"]
        self.assertEqual([r["category"] for r in pub_history], ["decision", "lesson"])
        self.assertEqual([r["visibility"] for r in pub_history], ["public", "public"])
        self.assertEqual(pub_history[0]["files"], [])
        self.assertFalse(pub_history[0]["verified"])
        self.assertEqual(pub_history[0]["legacy_status"], "active")
        self.assertFalse(pub_history[0]["legacy_private"])
        self.assertEqual(pub_history[1]["files"], ["README.md"])
        self.assertTrue(pub_history[1]["verified"])
        self.assertEqual(pub_history[1]["confidence"], "high")
        self.assertEqual(pub_history[1]["source_session"], "sess-pub")
        self.assertNotIn("superseded_by", pub_history[0])
        mix_history = self.service.owner.history(memory_id_for("k_mix")).body["revisions"]
        self.assertEqual([r["visibility"] for r in mix_history], ["private", "private"])
        self.assertEqual([r["legacy_private"] for r in mix_history], [False, True])
        # Reconcile checks the same metadata in API history and SQLite rows.
        report = self._reconcile()
        self.assertTrue(report["ok"], report["unexplained_differences"])
        self.assertIn("category", report["legacy_fields_preserved"]["preserved_in_revisions_and_history"])
        # valid_to exact boundary: instant includes it, date excludes it.
        instant = reconcile_snapshot(
            self.snapshot, self.service.owner, public_client=self.service.public,
            service_db=self.service.db_path, batch_state=self.workdir / "batch-state.json",
            as_of="2099-01-01T00:00:00Z", time_intent="instant",
        )
        self.assertTrue(instant["ok"], instant["unexplained_differences"])
        self.assertEqual(instant["counts"]["expected_effective_owner"], 6)
        self.assertEqual(instant["counts"]["expected_effective_public"], 4)
        date_mode = reconcile_snapshot(
            self.snapshot, self.service.owner, public_client=self.service.public,
            service_db=self.service.db_path, batch_state=self.workdir / "batch-state.json",
            as_of="2099-01-01T00:00:00Z", time_intent="date",
        )
        self.assertTrue(date_mode["ok"], date_mode["unexplained_differences"])
        self.assertEqual(date_mode["counts"]["expected_effective_owner"], 5)
        self.assertEqual(date_mode["counts"]["expected_effective_public"], 3)

    def test_server_write_gate_blocks_raw_http_and_allows_importer(self) -> None:
        window_dir = self.tmp / "gate-window"
        gate_path = window_dir / "write-gate.json"
        scopes = ["global"] + [project["scope_id"] for project in self.plan["projects"]]
        gated_service = ServiceHarness(self.tmp / "gate-service", scopes, write_gate_path=gate_path)
        try:
            gate_work = self.tmp / "gate-import-work"
            imported = import_snapshot(self.snapshot, gated_service.owner, workdir=gate_work)
            self.assertTrue(imported["ok"])
            ctx = gated_service.server.service.db.conn
            before = ctx.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            blocked_create = gated_service.owner.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "raw_blocked", "category": "lesson", "text": "must be blocked",
                "visibility": "public",
                "source": {"source_id": "src-raw-blocked", "source_type": "human"},
            }, idempotency_key="not-an-import-key")
            self.assertEqual(blocked_create.status_code, 403)
            self.assertEqual(blocked_create.body.get("code"), "forbidden")
            public_blocked = gated_service.public.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "public_blocked", "category": "lesson", "text": "must be blocked",
                "visibility": "public",
                "source": {"source_id": "src-public-blocked", "source_type": "human"},
            }, idempotency_key="mig_public_without_capability")
            self.assertEqual(public_blocked.status_code, 403)
            memory_id = ctx.execute(
                "SELECT memory_id FROM memories WHERE tenant_id = 'local' AND key = 'k_pub'"
            ).fetchone()[0]
            blocked_revise = gated_service.owner.revise_memory(
                memory_id,
                {"expected_revision": 1, "text": "blocked revise", "reason": "blocked"},
                idempotency_key="not-an-import-revise",
            )
            self.assertEqual(blocked_revise.status_code, 403)
            self.assertEqual(
                ctx.execute("SELECT COUNT(*) FROM memories").fetchone()[0], before
            )
            window.create_window(
                window_dir, snapshot_dir=self.snapshot,
                batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
            )
            for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
                window.transition(window_dir, target)
            drift = check_source_drift(self.snapshot, self.fixture.source)
            ready = window.check_switch_ready(
                window_dir, source_drift=drift, old_writes_stopped=True,
                backup_verified=True, recovery_ready=True, clients_ready=True,
                authorization_valid=True,
            )
            self.assertTrue(ready["ok"], ready["blockers"])
            window.record_switch(window_dir)
            still_blocked = gated_service.owner.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "blocked_after_switch", "category": "lesson", "text": "still closed",
                "visibility": "public",
                "source": {"source_id": "src-still-blocked", "source_type": "human"},
            }, idempotency_key="still-closed-key")
            self.assertEqual(still_blocked.status_code, 403)
            window.open_writes(window_dir)
            allowed = gated_service.owner.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "raw_allowed", "category": "lesson", "text": "open gate allows write",
                "visibility": "public",
                "source": {"source_id": "src-raw-allowed", "source_type": "human"},
            }, idempotency_key="open-gate-key")
            self.assertEqual(allowed.status_code, 201)
            gate_path.unlink()
            missing_gate = gated_service.owner.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "blocked_after_unlink", "category": "lesson", "text": "must fail closed",
                "visibility": "public",
                "source": {"source_id": "src-unlink-blocked", "source_type": "human"},
            }, idempotency_key="missing-gate-key")
            self.assertEqual(missing_gate.status_code, 403)
        finally:
            gated_service.stop()


class WindowAndFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="m5b-window-"))
        self.fixture = Fixture(self.tmp / "f")
        self.snapshot = self.tmp / "snapshot"
        self.manifest = snapshot_of(self.fixture, self.snapshot)
        self.plan = build_plan(self.snapshot)
        self.service = ServiceHarness(
            self.tmp,
            ["global"] + [project["scope_id"] for project in self.plan["projects"]],
        )
        self.workdir = self.tmp / "import-work"
        import_snapshot(self.snapshot, self.service.owner, workdir=self.workdir)

    def tearDown(self) -> None:
        try:
            self.service.stop()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)

    def test_window_gate_abort_and_failure_decisions(self) -> None:
        initial_hashes = source_hashes(self.fixture.source)
        window_dir = self.tmp / "window"
        record = window.create_window(
            window_dir, snapshot_dir=self.snapshot,
            batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
        )
        self.assertEqual(record["state"], "prepared")
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            record = window.transition(window_dir, target)
        drift = check_source_drift(self.snapshot, self.fixture.source)
        not_ready = window.check_switch_ready(window_dir, source_drift=drift)
        self.assertFalse(not_ready["ok"])
        ready = window.check_switch_ready(
            window_dir, source_drift=drift,
            old_writes_stopped=True, backup_verified=True, recovery_ready=True,
            clients_ready=True, authorization_valid=True,
        )
        self.assertTrue(ready["ok"], ready["blockers"])
        window.record_switch(window_dir)
        gated = window.GatedMemoryClient(self.service.owner, window_dir)
        self.assertFalse(window.writes_are_open(window_dir))
        with self.assertRaises(window.MaintenanceWriteBlocked):
            gated.create_memory({"scope": {"tenant_id": "local", "scope_id": "global",
                                           "scope_type": "global"},
                                 "key": "blocked", "category": "lesson", "text": "blocked",
                                 "visibility": "public",
                                 "source": {"source_id": "src-blocked", "source_type": "human"}},
                                idempotency_key="blocked-write")
        self.assertEqual(gated.blocked_write_attempts, 1)
        # Reads still work while writes are closed.
        self.assertEqual(gated.snapshot({"scopes": [{"tenant_id": "local", "scope_id": "global",
                                                     "scope_type": "global"}], "limit": 20}).status_code, 200)
        abort = window.pre_open_abort(window_dir, "rehearsal abort")
        self.assertEqual(abort["state"], "aborted")
        self.assertFalse(abort["writes_open"])
        self.assertTrue(abort["restore_actions"]["legacy_sources_unchanged"])
        self.assertEqual(source_hashes(self.fixture.source), initial_hashes)

        post = window.failure_decision(phase="after_open", kind="service")
        self.assertTrue(post["forbid_old_db_switch"])
        self.assertEqual(post["action"], "keep_new_write_point_with_compatible_fallback")
        engine = window.failure_decision(phase="after_open", kind="engine")
        self.assertTrue(engine["lexical_fallback"])
        uncertain = window.failure_decision(
            phase="uncertain", kind="governance", governance_uncertain=True,
            writes_maybe_accepted=True,
        )
        self.assertEqual(uncertain["action"], "pause_uncertain_reads_and_writes")
        self.assertTrue(uncertain["assume_post_open_if_writes_possible"])
        self.assertEqual(uncertain["replay"], ["later_changes", "deletes", "permission_changes"])
        pre = window.failure_decision(phase="before_open", kind="service")
        self.assertEqual(pre["action"], "abort_and_restore_old")
        self.assertTrue(pre["keep_new_closed"])

    def test_open_gate_and_readonly_fallback_filters(self) -> None:
        window_dir = self.tmp / "window2"
        window.create_window(
            window_dir, snapshot_dir=self.snapshot,
            batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
        )
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            window.transition(window_dir, target)
        with self.assertRaises(MigrationError):
            window.open_writes(window_dir)
        drift = check_source_drift(self.snapshot, self.fixture.source)
        ready = window.check_switch_ready(
            window_dir, source_drift=drift, old_writes_stopped=True,
            backup_verified=True, recovery_ready=True, clients_ready=True,
            authorization_valid=True,
        )
        self.assertTrue(ready["ok"])
        window.record_switch(window_dir)
        opened = window.open_writes(window_dir)
        self.assertEqual(opened["state"], "open")
        self.assertTrue(window.writes_are_open(window_dir))
        gated = window.GatedMemoryClient(self.service.owner, window_dir)
        # Post-open write (allowed), revise, and replay via same idempotency key.
        created = gated.create_memory({
            "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
            "key": "post_open", "category": "lesson", "text": "post open mutable value",
            "visibility": "public",
            "source": {"source_id": "src-post-open", "source_type": "human"},
        }, idempotency_key="post-open-create")
        self.assertEqual(created.status_code, 201)
        replay = self.service.owner.create_memory({
            "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
            "key": "post_open", "category": "lesson", "text": "post open mutable value",
            "visibility": "public",
            "source": {"source_id": "src-post-open", "source_type": "human"},
        }, idempotency_key="post-open-create")
        self.assertTrue(replay.replayed)
        memory_id = created.body["memory_id"]
        revised = gated.revise_memory(memory_id, {
            "expected_revision": 1, "text": "post open revised value", "reason": "post open update",
        }, idempotency_key="post-open-revise")
        self.assertEqual(revised.status_code, 201)
        # Revoke an imported public memory after open.
        report = reconcile_snapshot(
            self.snapshot, self.service.owner, public_client=self.service.public,
            service_db=self.service.db_path, batch_state=self.workdir / "batch-state.json",
        )
        pub_memory = next(item for item in report["streams"] if item["key"] == "k_future")
        revoked = gated.revoke_memory(
            pub_memory["memory_id"],
            {"expected_revision": 1, "reason": "post-open revocation test"},
            idempotency_key="post-open-revoke",
        )
        self.assertEqual(revoked.status_code, 200)
        # Stop the HTTP service and use the read-only fallback against the new DB.
        self.service.stop()
        public_result = fallback.fallback_query(
            self.service.db_path, token_file=self.service.token_path,
            token=self.service.public_token, tenant_id="local", mode="list", limit=50,
        )
        public_keys = {item["key"] for item in public_result["items"]}
        self.assertEqual(public_keys, {"k_eq", "k_pub", "k_proj", "post_open"})
        self.assertNotIn("k_priv", public_keys)
        self.assertNotIn("k_mix", public_keys)
        self.assertNotIn("k_exp", public_keys)
        self.assertNotIn("k_arch", public_keys)
        self.assertNotIn("k_rev", public_keys)
        self.assertNotIn("k_future", public_keys)
        self.assertFalse(public_result["writes_supported"])
        self.assertFalse(public_result["legacy_source_used"])
        owner_result = fallback.fallback_query(
            self.service.db_path, token_file=self.service.token_path,
            token=self.service.owner_token, tenant_id="local", mode="list",
        )
        self.assertIn("k_priv", {item["key"] for item in owner_result["items"]})
        search_result = fallback.fallback_query(
            self.service.db_path, token_file=self.service.token_path,
            token=self.service.public_token, tenant_id="local", query="revised", limit=10,
        )
        self.assertEqual([item["key"] for item in search_result["items"]], ["post_open"])
        listed = fallback.fallback_query(
            self.service.db_path, token_file=self.service.token_path,
            token=self.service.public_token, tenant_id="local", mode="list",
            scope_ids=[EXPLICIT_SCOPE],
        )
        self.assertEqual([item["key"] for item in listed["items"]], ["k_proj"])
        post_text = next(item for item in public_result["items"] if item["key"] == "post_open")
        self.assertEqual(post_text["text"], "post open revised value")


    def test_window_protected_transitions_and_incident_recovery(self) -> None:
        window_dir = self.tmp / "window-secure"
        window.create_window(
            window_dir, snapshot_dir=self.snapshot,
            batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
        )
        for target in ("old_paused", "snapshot_frozen", "imported"):
            window.transition(window_dir, target)
        drift = check_source_drift(self.snapshot, self.fixture.source)
        premature = window.check_switch_ready(
            window_dir, source_drift=drift, old_writes_stopped=True,
            backup_verified=True, recovery_ready=True, clients_ready=True,
            authorization_valid=True,
        )
        self.assertFalse(premature["ok"])
        self.assertTrue(any("expected reconciled" in blocker for blocker in premature["blockers"]))
        window.transition(window_dir, "reconciled")
        with self.assertRaises(MigrationError) as ctx:
            window.transition(window_dir, "switched")
        self.assertEqual(ctx.exception.code, "protected_transition")
        with self.assertRaises(MigrationError) as ctx:
            window.record_switch(window_dir)
        self.assertEqual(ctx.exception.code, "switch_not_ready")
        ready = window.check_switch_ready(
            window_dir, source_drift=drift, old_writes_stopped=True,
            backup_verified=True, recovery_ready=True, clients_ready=True,
            authorization_valid=True,
        )
        self.assertTrue(ready["ok"], ready["blockers"])
        window.record_switch(window_dir)
        with self.assertRaises(MigrationError) as ctx:
            window.transition(window_dir, "open")
        self.assertEqual(ctx.exception.code, "protected_transition")
        window.open_writes(window_dir)
        self.assertTrue(window.writes_are_open(window_dir))
        (window_dir / "write-gate.json").unlink()
        self.assertFalse(window.writes_are_open(window_dir))
        window.open_writes(window_dir)
        self.assertTrue(window.writes_are_open(window_dir))
        with self.assertRaises(MigrationError) as ctx:
            window.transition(window_dir, "post_open_incident")
        self.assertEqual(ctx.exception.code, "protected_transition")
        with self.assertRaises(MigrationError) as ctx:
            window.transition(window_dir, "recovered")
        self.assertEqual(ctx.exception.code, "protected_transition")
        incident = window.record_incident(window_dir, "synthetic post-open incident")
        self.assertEqual(incident["state"], "post_open_incident")
        self.assertFalse(window.writes_are_open(window_dir))
        with self.assertRaises(MigrationError) as ctx:
            window.open_writes(window_dir)
        self.assertEqual(ctx.exception.code, "open_not_ready")
        with self.assertRaises(MigrationError) as ctx:
            window.record_recovery(window_dir, checks={"integrity": False})
        self.assertEqual(ctx.exception.code, "recovery_not_verified")
        recovered = window.record_recovery(
            window_dir, checks={"integrity": True, "backup_verified": True},
        )
        self.assertEqual(recovered["state"], "recovered")
        self.assertFalse(window.writes_are_open(window_dir))
        reopened = window.open_writes(window_dir)
        self.assertEqual(reopened["state"], "open")
        self.assertTrue(window.writes_are_open(window_dir))

    def _run_window_cli(self, argv: list[str]):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(argv)
        return code, json.loads(buffer.getvalue())

    def test_window_protected_cli_commands(self) -> None:
        window_dir = self.tmp / "window-cli"
        code, created = self._run_window_cli([
            "window-create", "--dir", str(window_dir),
            "--snapshot", str(self.snapshot), "--operator", "cli-test",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(created["state"], "prepared")
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            code, record = self._run_window_cli([
                "window-transition", "--dir", str(window_dir), "--target", target,
            ])
            self.assertEqual(code, 0)
            self.assertEqual(record["state"], target)

        drift = check_source_drift(self.snapshot, self.fixture.source)
        drift_path = self.tmp / "drift-cli.json"
        drift_path.write_text(json.dumps(drift), encoding="utf-8")

        code, blocked = self._run_window_cli([
            "window-check-ready", "--dir", str(window_dir), "--drift", str(drift_path),
        ])
        self.assertEqual(code, 1)
        self.assertFalse(blocked["ok"])
        self.assertTrue(any("old_writes_stopped" in item for item in blocked["blockers"]))

        code, bad_check = self._run_window_cli([
            "window-check-ready", "--dir", str(window_dir), "--drift", str(drift_path),
            "--old-writes-stopped", "--check", "reconcile_ok=maybe",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(bad_check["error"]["code"], "invalid_request")

        code, not_ready = self._run_window_cli([
            "window-record-switch", "--dir", str(window_dir), "--note", "premature",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(not_ready["error"]["code"], "switch_not_ready")

        code, ready = self._run_window_cli([
            "window-check-ready", "--dir", str(window_dir), "--drift", str(drift_path),
            "--old-writes-stopped", "--backup-verified", "--recovery-ready",
            "--clients-ready", "--authorization-valid", "--check", "reconcile_ok=true",
        ])
        self.assertEqual(code, 0, ready)
        self.assertTrue(ready["ok"])
        self.assertEqual(ready["blockers"], [])
        self.assertIn("switch_readiness", window.get_window(window_dir)["evidence"])

        code, protected = self._run_window_cli([
            "window-transition", "--dir", str(window_dir), "--target", "switched",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(protected["error"]["code"], "protected_transition")

        code, switched = self._run_window_cli([
            "window-record-switch", "--dir", str(window_dir), "--note", "cli switch",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(switched["state"], "switched")
        self.assertFalse(window.writes_are_open(window_dir))

        code, opened = self._run_window_cli([
            "window-open", "--dir", str(window_dir), "--note", "cli open",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(opened["state"], "open")
        self.assertTrue(window.writes_are_open(window_dir))

        code, incident = self._run_window_cli([
            "window-record-incident", "--dir", str(window_dir),
            "--reason", "synthetic cli incident", "--note", "cli incident note",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(incident["state"], "post_open_incident")
        self.assertFalse(window.writes_are_open(window_dir))

        code, denied = self._run_window_cli([
            "window-record-recovery", "--dir", str(window_dir),
            "--check", "integrity=false",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(denied["error"]["code"], "recovery_not_verified")

        code, bad_recovery_check = self._run_window_cli([
            "window-record-recovery", "--dir", str(window_dir),
            "--check", "integrity=true", "--check", "integrity=true",
        ])
        self.assertEqual(code, 1)
        self.assertEqual(bad_recovery_check["error"]["code"], "invalid_request")

        code, recovered = self._run_window_cli([
            "window-record-recovery", "--dir", str(window_dir),
            "--check", "integrity=true", "--check", "backup_verified=true",
            "--note", "cli recovery verified",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(recovered["state"], "recovered")
        self.assertFalse(window.writes_are_open(window_dir))

        code, reopened = self._run_window_cli([
            "window-open", "--dir", str(window_dir), "--note", "cli reopen",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(reopened["state"], "open")
        self.assertTrue(window.writes_are_open(window_dir))

        code, decision = self._run_window_cli([
            "window-failure-decision", "--phase", "after_open", "--kind", "engine",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(decision["action"], "keep_new_write_point_with_lexical_fallback")

    def test_window_close_is_terminal_and_never_reopens(self) -> None:
        window_dir = self.tmp / "window-close"
        window.create_window(
            window_dir, snapshot_dir=self.snapshot,
            batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
        )
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            window.transition(window_dir, target)
        drift = check_source_drift(self.snapshot, self.fixture.source)
        ready = window.check_switch_ready(
            window_dir, source_drift=drift, old_writes_stopped=True,
            backup_verified=True, recovery_ready=True, clients_ready=True,
            authorization_valid=True,
        )
        self.assertTrue(ready["ok"], ready["blockers"])
        window.record_switch(window_dir)
        window.open_writes(window_dir)
        self.assertTrue(window.writes_are_open(window_dir))

        with self.assertRaises(MigrationError) as ctx:
            window.transition(window_dir, "closed")
        self.assertEqual(ctx.exception.code, "protected_transition")
        with self.assertRaises(MigrationError) as ctx:
            window.close_window(window_dir, "   ")
        self.assertEqual(ctx.exception.code, "invalid_request")

        closed = window.close_window(window_dir, "planned window end")
        self.assertEqual(closed["state"], "closed")
        self.assertFalse(closed["writes_open"])
        self.assertIn("planned_close", closed["evidence"])
        self.assertFalse(window.writes_are_open(window_dir))

        # A closed window is terminal: no path re-opens it, not even a repeat
        # open_writes that would otherwise treat a closed gate as crash recovery.
        for opener in (
            lambda: window.open_writes(window_dir),
            lambda: window.transition(window_dir, "open"),
            lambda: window.record_incident(window_dir, "late incident"),
            lambda: window.record_recovery(window_dir, checks={"integrity": True}),
        ):
            with self.assertRaises(MigrationError):
                opener()
        self.assertFalse(window.writes_are_open(window_dir))
        with self.assertRaises(MigrationError) as ctx:
            window.close_window(window_dir, "second close")
        self.assertEqual(ctx.exception.code, "close_not_open")

    def test_open_writes_does_not_reopen_a_deliberately_closed_gate(self) -> None:
        window_dir = self.tmp / "window-gate-manual"
        window.create_window(
            window_dir, snapshot_dir=self.snapshot,
            batch_id=self.manifest["batch_id"], snapshot_digest=self.manifest["snapshot_digest"],
        )
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            window.transition(window_dir, target)
        drift = check_source_drift(self.snapshot, self.fixture.source)
        window.check_switch_ready(
            window_dir, source_drift=drift, old_writes_stopped=True,
            backup_verified=True, recovery_ready=True, clients_ready=True,
            authorization_valid=True,
        )
        window.record_switch(window_dir)
        window.open_writes(window_dir)
        self.assertTrue(window.writes_are_open(window_dir))

        gate_path = window_dir / "write-gate.json"
        gate_path.write_text(
            json.dumps({
                "schema_version": 1,
                "writes_open": False,
                "window_id": window.get_window(window_dir)["window_id"],
                "reason": "operator closed the gate by hand",
            }),
            encoding="utf-8",
        )
        self.assertFalse(window.writes_are_open(window_dir))
        with self.assertRaises(MigrationError) as ctx:
            window.open_writes(window_dir)
        self.assertEqual(ctx.exception.code, "gate_deliberately_closed")
        self.assertFalse(window.writes_are_open(window_dir))

        # A missing gate file is still treated as the crash window and recovers.
        gate_path.unlink()
        self.assertFalse(window.writes_are_open(window_dir))
        window.open_writes(window_dir)
        self.assertTrue(window.writes_are_open(window_dir))

    def test_fallback_ledger_auth_and_time_boundaries(self) -> None:
        ctx = self.service.server.service.db.conn
        future_id = ctx.execute(
            "SELECT memory_id FROM memories WHERE tenant_id = 'local' AND key = 'k_future'"
        ).fetchone()[0]
        zh = self.service.owner.create_memory({
            "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
            "key": "k_zh", "category": "lesson", "text": "登录竞态条件修复",
            "visibility": "public",
            "source": {"source_id": "src-zh", "source_type": "human"},
        }, idempotency_key="fb-zh")
        self.assertEqual(zh.status_code, 201)
        rec = self.service.owner.create_memory({
            "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
            "key": "k_rec", "category": "lesson", "text": "recorded future value",
            "visibility": "public",
            "source": {"source_id": "src-rec", "source_type": "human"},
        }, idempotency_key="fb-rec-create")
        self.assertEqual(rec.status_code, 201)
        revised = self.service.owner.revise_memory(
            rec.body["memory_id"],
            {"expected_revision": 1, "text": "recorded future revised",
             "reason": "test recorded_at filter", "valid_from": "2020-01-01T00:00:00Z"},
            idempotency_key="fb-rec-revise",
        )
        self.assertEqual(revised.status_code, 201)
        self.service.stop()
        token_file = self.service.token_path
        public_token = self.service.public_token
        owner_token = self.service.owner_token
        db_path = self.service.db_path
        with self.assertRaises(MigrationError) as auth_ctx:
            fallback.fallback_query(db_path, mode="list")
        self.assertEqual(auth_ctx.exception.code, "invalid_request")
        with self.assertRaises(MigrationError) as auth_ctx:
            fallback.fallback_query(
                db_path, token_file=token_file, token="wrong_token_value_12345", mode="list",
            )
        self.assertEqual(auth_ctx.exception.code, "fallback_auth_failed")

        def public_query(**kwargs):
            return fallback.fallback_query(
                db_path, token_file=token_file, token=public_token, limit=100, **kwargs,
            )
        def keys(result):
            return {item["key"] for item in result["items"]}

        before_boundary = public_query(as_of="2098-12-31T23:59:59Z", mode="list")
        self.assertIn("k_future", keys(before_boundary))
        at_boundary = public_query(as_of="2099-01-01T00:00:00Z", mode="list")
        self.assertIn("k_future", keys(at_boundary))
        after_boundary = public_query(as_of="2099-01-01T00:00:01Z", mode="list")
        self.assertNotIn("k_future", keys(after_boundary))
        date_boundary = public_query(
            as_of="2099-01-01T00:00:00Z", time_intent="date", mode="list",
        )
        self.assertNotIn("k_future", keys(date_boundary))
        decision = public_query(category="decision", mode="list")
        self.assertIn("k_eq", keys(decision))
        self.assertTrue(all(item["category"] == "decision" for item in decision["items"]))
        zh_result = public_query(query="修复登录竞态", mode="search")
        self.assertIn("k_zh", keys(zh_result))
        not_recorded_yet = public_query(
            query="recorded future revised", mode="search", as_of="2021-01-01T00:00:00Z",
        )
        self.assertNotIn("k_rec", keys(not_recorded_yet))
        recorded_now = public_query(query="recorded future revised", mode="search")
        self.assertIn("k_rec", keys(recorded_now))
        self.assertNotIn("k_priv", keys(public_query(mode="list")))
        owner_list = fallback.fallback_query(
            db_path, token_file=token_file, token=owner_token, limit=100, mode="list",
        )
        self.assertIn("k_priv", keys(owner_list))
        restricted_token = "tok_restricted_" + secrets.token_urlsafe(12)
        restricted_file = self.tmp / "restricted-tokens.json"
        restricted_file.write_text(json.dumps({"tokens": [{
            "token": restricted_token, "tenant_id": "local", "scopes": ["global"],
            "actor": "restricted",
        }]}), encoding="utf-8")
        os.chmod(restricted_file, 0o600)
        restricted = fallback.fallback_query(
            db_path, token_file=restricted_file, token=restricted_token,
            limit=100, mode="list",
        )
        self.assertTrue(all(item["scope_id"] == "global" for item in restricted["items"]))
        self.assertNotIn("k_proj", keys(restricted))
        with self.assertRaises(MigrationError) as scope_ctx:
            fallback.fallback_query(
                db_path, token_file=restricted_file, token=restricted_token,
                scope_ids=[EXPLICIT_SCOPE], mode="list",
            )
        self.assertEqual(scope_ctx.exception.code, "forbidden")

        def copy_home(name: str) -> pathlib.Path:
            target = self.tmp / name
            target.mkdir()
            for path in self.service.home.glob("governance.sqlite3*"):
                shutil.copy2(path, target / path.name)
            for ledger_name in ("deletion-ledger.jsonl", "deletion-ledger.jsonl.head"):
                source = self.service.home / ledger_name
                if source.exists():
                    shutil.copy2(source, target / ledger_name)
            return target

        baseline = copy_home("ledger-baseline")
        baseline_result = fallback.fallback_query(
            baseline / "governance.sqlite3", token_file=token_file, token=public_token,
            limit=100, mode="list",
        )
        self.assertTrue(baseline_result["ok"])
        pending_entries = {
            "delete": {
                "action": "delete", "tenant_id": "local", "scope_id": "global",
                "memory_id": future_id, "key": "k_future", "recorded_at": "2026-12-15T00:00:00Z",
                "reason": "synthetic pending delete", "request_id": "req_test",
            },
            "revoke": {
                "action": "revoke", "tenant_id": "local", "scope_id": "global",
                "memory_id": future_id, "key": "k_future", "revision": 1,
                "recorded_at": "2026-12-15T00:00:00Z",
                "reason": "synthetic pending revoke", "request_id": "req_test",
            },
            "privatize": {
                "action": "privatize", "tenant_id": "local", "scope_id": "global",
                "memory_id": future_id, "key": "k_future", "revision": 2,
                "recorded_at": "2026-12-15T00:00:00Z",
                "reason": "synthetic pending privatize", "request_id": "req_test",
            },
        }
        for action, entry in pending_entries.items():
            case = copy_home(f"ledger-pending-{action}")
            ledger = DeletionLedger(case / "deletion-ledger.jsonl")
            ledger.initialize()
            ledger.append(entry)
            with self.assertRaises(fallback.FallbackUnavailable):
                fallback.fallback_query(
                    case / "governance.sqlite3", token_file=token_file, token=public_token,
                    limit=100, mode="list",
                )
            # A service restart must replay the ledger intent before serving;
            # stale public state must not survive a crash between ledger fsync
            # and database commit.
            with MemoryService.open(case) as restarted:
                mem_row = restarted.db.conn.execute(
                    "SELECT deleted_at, projection_status FROM memories WHERE memory_id = ?",
                    (future_id,),
                ).fetchone()
                if action == "delete":
                    self.assertIsNotNone(mem_row["deleted_at"])
                    self.assertEqual(mem_row["projection_status"], "deleted")
                    text_sum, = restarted.db.conn.execute(
                        "SELECT COALESCE(SUM(LENGTH(text)), 0) FROM revisions WHERE memory_id = ?",
                        (future_id,),
                    ).fetchone()
                    self.assertEqual(text_sum, 0)
                elif action == "revoke":
                    self.assertIsNone(mem_row["deleted_at"])
                    self.assertEqual(mem_row["projection_status"], "revoked")
                    self.assertEqual(restarted.db.conn.execute(
                        "SELECT COUNT(*) FROM revisions WHERE memory_id = ? AND status = 'active'",
                        (future_id,),
                    ).fetchone()[0], 0)
                else:
                    self.assertEqual(restarted.db.conn.execute(
                        "SELECT COUNT(*) FROM revisions WHERE memory_id = ?"
                        " AND revision <= 2 AND visibility != 'private'",
                        (future_id,),
                    ).fetchone()[0], 0)
                    self.assertEqual(restarted.db.conn.execute(
                        "SELECT COUNT(*) FROM projection_map WHERE memory_id = ?"
                        " AND revision <= 2 AND status IN ('pending', 'indexed')",
                        (future_id,),
                    ).fetchone()[0], 0)
                projection_version, outbox_count = restarted.db.conn.execute(
                    "SELECT projection_version,"
                    " (SELECT COUNT(*) FROM outbox WHERE aggregate_id = ?)"
                    " FROM memories WHERE memory_id = ?", (future_id, future_id),
                ).fetchone()
            # A second restart is idempotent: no new projection version/outbox.
            with MemoryService.open(case) as restarted_again:
                version_again, outbox_again = restarted_again.db.conn.execute(
                    "SELECT projection_version,"
                    " (SELECT COUNT(*) FROM outbox WHERE aggregate_id = ?)"
                    " FROM memories WHERE memory_id = ?", (future_id, future_id),
                ).fetchone()
            self.assertEqual(version_again, projection_version)
            self.assertEqual(outbox_again, outbox_count)
            reflected = fallback.fallback_query(
                case / "governance.sqlite3", token_file=token_file, token=public_token,
                limit=100, mode="list",
            )
            self.assertTrue(reflected["ok"])
            self.assertNotIn("k_future", {item["key"] for item in reflected["items"]})
        tampered = copy_home("ledger-tampered")
        (tampered / "deletion-ledger.jsonl.head").unlink()
        with self.assertRaises(fallback.FallbackUnavailable):
            fallback.fallback_query(
                tampered / "governance.sqlite3", token_file=token_file, token=public_token,
                limit=100, mode="list",
            )


if __name__ == "__main__":
    unittest.main()

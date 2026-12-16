"""M1 governance core acceptance tests.

Covers the plan's M1 exit criteria with synthetic data only:

* write, query, correct (revise), privatise, revoke, delete and history without an
  engine;
* concurrent/stale updates never lose a revision and a stale expected revision is
  a replayed 409;
* retry after a lost response does not duplicate the write (idempotency);
* deletion is fsynced to the independent ledger first and replaying a stale
  backup purges deleted text;
* a single writer is enforced; a missing/tampered ledger refuses startup.
"""
from __future__ import annotations

import pathlib
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from contracts.idempotency import canonical_request_hash, strip_idempotency_key
from contracts.schemas import get_schema
from contracts.validate import validate_document
from service.domain.service import MemoryService
from service.errors import DependencyUnavailable, InvalidRequest
from service.storage.database import AlreadyRunning, Database

HASH = "sha256:" + "a" * 64


def create_payload(**overrides) -> dict:
    payload = {
        "scope": {"tenant_id": "tenant-a", "scope_id": "proj-atlas", "scope_type": "project"},
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for the governance store",
        "visibility": "public",
        "source": {"source_id": "src-0001", "source_type": "human", "content_hash": HASH},
    }
    payload.update(overrides)
    return payload


class GovernanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-m1-")
        self.home = pathlib.Path(self._tmp.name)
        self.service = MemoryService.open(self.home)

    def tearDown(self) -> None:
        try:
            self.service.close()
        finally:
            self._tmp.cleanup()

    # helpers -------------------------------------------------------------
    def count(self, table: str) -> int:
        return int(self.service.db.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def scalar(self, sql: str, *args):
        return self.service.db.conn.execute(sql, args).fetchone()[0]

    def assert_schema(self, body: dict, name: str) -> None:
        errors = validate_document(body, get_schema(name))
        self.assertEqual(errors, [], f"{name} schema errors: {errors}")

    def create_default(self, **overrides) -> dict:
        result = self.service.create(create_payload(**overrides), idempotency_key="idem-create")
        self.assertEqual(result.status_code, 201, result.body)
        return result.body


class CreateAndQueryTest(GovernanceTestCase):
    def test_create_then_lookup_and_get(self) -> None:
        body = self.create_default()
        self.assert_schema(body, "CREATE_MEMORY_RESPONSE")
        self.assertEqual(body["revision"], 1)
        self.assertEqual(body["index_state"], "pending")
        memory_id = body["memory_id"]

        projection = self.service.get_memory(memory_id)
        self.assertEqual(projection["status"], "ok")
        self.assertEqual(projection["text"], "Use SQLite for the governance store")

        by_key = self.service.lookup("tenant-a", "proj-atlas", "project.database")
        self.assertEqual(by_key["status"], "ok")
        self.assertEqual(by_key["memory_id"], memory_id)

    def test_private_create_is_skipped_for_shared_index(self) -> None:
        body = self.create_default(visibility="private")
        self.assertEqual(body["index_state"], "skipped")
        status = self.scalar("SELECT status FROM projection_map WHERE memory_id = ?", body["memory_id"])
        self.assertEqual(status, "skipped")
        payload = self.scalar("SELECT payload_json FROM outbox WHERE aggregate_id = ?", body["memory_id"])
        self.assertIn('"skip_shared": true', payload)

    def test_duplicate_business_key_is_a_conflict(self) -> None:
        self.create_default()
        second = self.service.create(create_payload(text="different"), idempotency_key="idem-create-2")
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.body["code"], "revision_conflict")

    def test_scope_type_mismatch_rejected(self) -> None:
        self.create_default()
        payload = create_payload(
            key="other.key",
            scope={"tenant_id": "tenant-a", "scope_id": "proj-atlas", "scope_type": "personal"},
        )
        result = self.service.create(payload, idempotency_key="idem-scope")
        self.assertEqual(result.status_code, 422)
        self.assertEqual(result.body["code"], "invalid_request")

    def test_status_reports_backlog(self) -> None:
        self.create_default()
        status = self.service.status()
        self.assertEqual(status["status"], "ok")
        self.assertEqual(status["counts"]["memories"], 1)
        self.assertEqual(status["backlog"]["outbox_pending"], 1)
        self.assertEqual(status["backlog"]["deletion_ledger_seq"], 0)


class IdempotencyTest(GovernanceTestCase):
    def test_replay_returns_same_receipt_without_duplicate(self) -> None:
        first = self.service.create(create_payload(), idempotency_key="idem-replay")
        second = self.service.create(create_payload(), idempotency_key="idem-replay")
        self.assertTrue(second.replayed)
        self.assertEqual(first.body, second.body)
        self.assertEqual(self.count("revisions"), 1)
        self.assertEqual(self.count("outbox"), 1)
        self.assertEqual(self.count("audit"), 1)

    def test_same_key_different_payload_conflicts(self) -> None:
        self.service.create(create_payload(), idempotency_key="idem-x")
        result = self.service.create(create_payload(text="changed"), idempotency_key="idem-x")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.body["code"], "idempotency_conflict")
        self.assertEqual(self.count("revisions"), 1)

    def test_missing_idempotency_key_is_rejected(self) -> None:
        with self.assertRaises(InvalidRequest):
            self.service.create(create_payload(), idempotency_key=None)

    def test_body_only_legacy_key_is_accepted(self) -> None:
        first = self.service.create(create_payload(idempotency_key="legacy"), idempotency_key=None)
        second = self.service.create(create_payload(idempotency_key="legacy"), idempotency_key=None)
        self.assertEqual(first.status_code, 201)
        self.assertTrue(second.replayed)
        self.assertEqual(self.count("revisions"), 1)

    def test_hundred_replays_do_not_duplicate(self) -> None:
        first = self.service.create(create_payload(), idempotency_key="idem-100")
        for _ in range(100):
            again = self.service.create(create_payload(), idempotency_key="idem-100")
            self.assertEqual(again.status_code, 201)
            self.assertTrue(again.replayed)
            self.assertEqual(again.body, first.body)
        self.assertEqual(self.count("revisions"), 1)
        self.assertEqual(self.count("outbox"), 1)
        self.assertEqual(self.count("audit"), 1)

    def test_in_progress_row_returns_in_progress(self) -> None:
        payload = create_payload()
        request_hash = canonical_request_hash(
            "POST", "/v1/memories", "tenant-a", strip_idempotency_key(payload)
        )
        self.service.db.conn.execute(
            "INSERT INTO idempotency (tenant_id, key, operation, request_hash, state, attempts, created_at)"
            " VALUES (?, ?, ?, ?, 'in_progress', 1, ?)",
            ("tenant-a", "idem-in-progress", "POST /v1/memories", request_hash, "2026-01-01T00:00:00+00:00"),
        )
        result = self.service.create(payload, idempotency_key="idem-in-progress")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.body["code"], "idempotency_in_progress")
        self.assertEqual(self.count("revisions"), 0)

    def test_header_body_disagreement_is_rejected(self) -> None:
        with self.assertRaises(InvalidRequest):
            self.service.create(create_payload(idempotency_key="body-key"), idempotency_key="header-key")

    def test_stale_expected_revision_conflict_is_replayed(self) -> None:
        memory_id = self.create_default()["memory_id"]
        rev2 = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "v2", "reason": "correct"},
            idempotency_key="idem-rev",
        )
        self.assertEqual(rev2.status_code, 201)
        stale_payload = {"expected_revision": 1, "text": "v3", "reason": "stale"}
        first = self.service.revise(memory_id, stale_payload, idempotency_key="idem-stale")
        second = self.service.revise(memory_id, stale_payload, idempotency_key="idem-stale")
        self.assertEqual(first.status_code, 409)
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(first.body, second.body)
        self.assertEqual(first.body["code"], "revision_conflict")
        self.assertEqual(self.count("revisions"), 2)

    def test_same_key_on_another_endpoint_conflicts(self) -> None:
        memory_id = self.service.create(create_payload(), idempotency_key="shared").body["memory_id"]
        result = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "v2", "reason": "x"}, idempotency_key="shared"
        )
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.body["code"], "idempotency_conflict")

    def test_competing_updates_never_lose_a_revision(self) -> None:
        # Two clients both base their edit on revision 1.  The service is a single
        # writer: the first advances to revision 2, the second sees a stale
        # expected_revision and is rejected instead of silently overwriting it.
        memory_id = self.create_default()["memory_id"]
        first = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "alice edit", "reason": "a"}, idempotency_key="edit-a"
        )
        second = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "bob edit", "reason": "b"}, idempotency_key="edit-b"
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.body["code"], "revision_conflict")
        self.assertEqual(self.count("revisions"), 2)
        self.assertEqual([r["revision"] for r in self.service.history(memory_id)["revisions"]], [1, 2])



class LifecycleTest(GovernanceTestCase):
    def test_revise_advances_and_history(self) -> None:
        memory_id = self.create_default()["memory_id"]
        result = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "Use SQLite 3.55", "reason": "update"},
            idempotency_key="idem-rev",
        )
        self.assertEqual(result.status_code, 201, result.body)
        projection = self.service.get_memory(memory_id)
        self.assertEqual(projection["revision"], 2)
        self.assertEqual(projection["text"], "Use SQLite 3.55")
        history = self.service.history(memory_id)
        self.assert_schema(history, "HISTORY_RESPONSE")
        self.assertEqual([item["revision"] for item in history["revisions"]], [1, 2])
        self.assertEqual(history["revisions"][0]["status"], "superseded")
        self.assertEqual(history["revisions"][1]["status"], "active")
        self.assertEqual(history["revisions"][1]["supersedes"], 1)

    def test_privatise_writes_ledger_and_removes_shared_projection(self) -> None:
        memory_id = self.create_default()["memory_id"]
        result = self.service.set_visibility(
            memory_id, visibility="private", expected_revision=1, reason="contains secret",
            idempotency_key="idem-private",
        )
        self.assertEqual(result.status_code, 200, result.body)
        projection = self.service.get_memory(memory_id)
        self.assertEqual(projection["visibility"], "private")
        entries = self.service.ledger.entries()
        self.assertEqual([entry["action"] for entry in entries], ["privatize"])
        statuses = dict(self.service.db.conn.execute(
            "SELECT revision, status FROM projection_map WHERE memory_id = ?", (memory_id,)
        ).fetchall())
        self.assertEqual(statuses[1], "deleted")
        self.assertEqual(statuses[2], "skipped")

    def test_revoke_hides_current(self) -> None:
        memory_id = self.create_default()["memory_id"]
        result = self.service.revoke(
            memory_id, {"expected_revision": 1, "reason": "no longer true"}, idempotency_key="idem-revoke"
        )
        self.assertEqual(result.status_code, 200, result.body)
        self.assert_schema(result.body, "REVOKE_RESPONSE")
        projection = self.service.get_memory(memory_id)
        self.assertEqual(projection["status"], "empty")
        self.assertEqual(projection["reason"], "memory_revoked")
        history = self.service.history(memory_id)
        self.assertEqual(history["revisions"][0]["status"], "revoked")

    def test_revoked_memory_cannot_be_revived(self) -> None:
        memory_id = self.create_default()["memory_id"]
        self.service.revoke(memory_id, {"expected_revision": 1, "reason": "no longer true"}, idempotency_key="rv")
        revised = self.service.revise(
            memory_id, {"expected_revision": 1, "text": "resurrected", "reason": "x"}, idempotency_key="rv-revise"
        )
        self.assertEqual(revised.status_code, 409)
        self.assertEqual(revised.body["code"], "revision_conflict")
        changed = self.service.set_visibility(
            memory_id, visibility="private", expected_revision=1, reason="x", idempotency_key="rv-vis"
        )
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.body["code"], "revision_conflict")
        self.assertEqual(self.service.history(memory_id)["revisions"][0]["status"], "revoked")
        self.assertEqual(self.count("revisions"), 1)
        # Deleting a revoked memory stays allowed (it purges content).
        deleted = self.service.delete(memory_id, expected_revision=1, reason="purge", idempotency_key="rv-del")
        self.assertEqual(deleted.status_code, 200)

    def test_repeat_delete_with_new_key_is_not_found(self) -> None:
        memory_id = self.create_default()["memory_id"]
        first = self.service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="del-1")
        second = self.service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="del-2")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 404)
        self.assertEqual(second.body["code"], "not_found")

    def test_delete_purges_text_and_writes_ledger(self) -> None:
        memory_id = self.create_default()["memory_id"]
        result = self.service.delete(
            memory_id, expected_revision=1, reason="gdpr", idempotency_key="idem-delete"
        )
        self.assertEqual(result.status_code, 200, result.body)
        self.assert_schema(result.body, "DELETE_MEMORY_RESPONSE")
        self.assertTrue(result.body["deleted"])
        self.assertEqual(result.body["physical_cleanup"], "pending")
        self.assertEqual(self.service.get_memory(memory_id)["status"], "empty")
        self.assertEqual(self.scalar("SELECT text FROM revisions WHERE memory_id = ?", memory_id), "")
        entries = self.service.ledger.entries()
        self.assertEqual(entries[-1]["action"], "delete")
        self.assertEqual(self.count("deletions"), 1)


class RecoveryAndIsolationTest(GovernanceTestCase):
    def test_backup_has_integrity(self) -> None:
        self.create_default()
        report = self.service.backup(self.home / "backups" / "snapshot.sqlite3")
        self.assertTrue(report["integrity_ok"])
        self.assertEqual(len(report["sha256"]), 64)

    def test_startup_runs_integrity_check(self) -> None:
        self.create_default()
        self.service.close()
        with mock.patch.object(Database, "integrity_check", return_value=False):
            with self.assertRaises(DependencyUnavailable):
                MemoryService.open(self.home)

    def test_stale_backup_replayed_purges_deleted_text(self) -> None:
        first = self.create_default()["memory_id"]
        second = self.service.create(
            create_payload(key="project.owner", text="alice"), idempotency_key="idem-2"
        ).body["memory_id"]
        backup = self.service.backup(self.home / "backups" / "pre-delete.sqlite3")
        self.assertEqual(self.service.delete(first, expected_revision=1, reason="erase", idempotency_key="idem-del").status_code, 200)
        self.service.close()

        # Simulate loss of the live database: restore the pre-deletion snapshot.
        for suffix in ("", "-wal", "-shm"):
            candidate = self.home / f"governance.sqlite3{suffix}"
            if candidate.exists():
                candidate.unlink()
        shutil.copyfile(backup["path"], self.home / "governance.sqlite3")

        self.service = MemoryService.open(self.home)
        replayed = self.service.replay_deletion_ledger()
        self.assertEqual(replayed, 1)
        self.assertEqual(self.service.get_memory(first)["status"], "empty")
        self.assertEqual(self.scalar("SELECT text FROM revisions WHERE memory_id = ?", first), "")
        self.assertEqual(self.service.get_memory(second)["status"], "ok")

    def test_second_writer_is_refused(self) -> None:
        with self.assertRaises(AlreadyRunning):
            MemoryService.open(self.home)

    def test_populated_database_without_ledger_refuses_startup(self) -> None:
        self.create_default()
        self.service.close()
        for path in (self.home / "deletion-ledger.jsonl", self.home / "deletion-ledger.jsonl.head"):
            if path.exists():
                path.unlink()
        with self.assertRaises(DependencyUnavailable):
            MemoryService.open(self.home)

    def test_tampered_ledger_refuses_startup(self) -> None:
        memory_id = self.create_default()["memory_id"]
        self.service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="idem-del")
        self.service.close()
        ledger = self.home / "deletion-ledger.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines()
        import json
        entries = [json.loads(line) for line in lines if line.strip()]
        entries[0]["memory_id"] = "mem-tampered"
        ledger.write_text("".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in entries), encoding="utf-8")
        with self.assertRaises(DependencyUnavailable):
            MemoryService.open(self.home)


if __name__ == "__main__":
    unittest.main()

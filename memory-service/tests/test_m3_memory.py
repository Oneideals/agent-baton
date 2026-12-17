"""M3 intelligent memory tests (synthetic data only).

Covers the pinned Hindsight HTTP adapter, projection jobs/leases/generations,
worker protocol over loopback HTTP, and the governance-verified intelligent
retriever (hybrid ranking, evidence, multi-hop, conflict and abstention).
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from adapters.hindsight.banks import bank_for_scope, document_id_for
from adapters.hindsight.http_engine import HindsightHttpEngine
from adapters.hindsight.protocol import (
    EngineCapabilities,
    EngineDocument,
    EngineRecallHit,
    EngineRecallResult,
    EngineStatus,
)
from contracts.schemas import get_schema
from contracts.semantics import check_search_semantics
from contracts.validate import validate_document
from service.api.app import MemoryAPI, TokenEntry, TokenRegistry
from service.api.server import MemoryHTTPServer, _read_worker_token_file
from service.domain.projection import ProjectionError, ProjectionSync
from service.domain.service import MemoryService
from service.domain.viewer import Viewer
from workers.projection_worker import ProjectionWorker, StaleEpoch

HASH = "sha256:" + "c" * 64
SCOPE = {"tenant_id": "tenant-m3", "scope_id": "proj-m3", "scope_type": "project"}


def create_payload(**overrides) -> dict:
    payload = {
        "scope": dict(SCOPE),
        "key": "project.use",
        "category": "decision",
        "text": "Use SQLite for governance.",
        "visibility": "public",
        "source": {"source_id": "src-m3-1", "source_type": "human", "content_hash": HASH},
    }
    payload.update(overrides)
    return payload


class ServiceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-m3-")
        self.home = pathlib.Path(self._tmp.name)
        self.service = MemoryService.open(self.home)
        self._n = 0

    def tearDown(self) -> None:
        try:
            self.service.close()
        finally:
            self._tmp.cleanup()

    def viewer(self, *, can_read_private: bool = True) -> Viewer:
        return Viewer(
            tenant_id="tenant-m3",
            can_read_private=can_read_private,
            scopes=None,
            actor="tester",
        )

    def create(self, **overrides) -> dict:
        self._n += 1
        overrides.setdefault("idempotency_key", f"idem-m3-{self._n}")
        source = overrides.pop("source", None)
        if source is None:
            source = {
                "source_id": f"src-m3-{self._n}",
                "source_type": "human",
                "content_hash": HASH,
            }
        idem = overrides.pop("idempotency_key")
        result = self.service.create(create_payload(source=source, **overrides), idempotency_key=idem)
        self.assertIn(result.status_code, (200, 201), result.body)
        return result.body


# ---------------------------------------------------------------------------
# Hindsight HTTP adapter against a local stub (no upstream package/models)
# ---------------------------------------------------------------------------
class StubHindsight:
    def __init__(self) -> None:
        self.banks: set[str] = set()
        self.docs: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_retain = False
        self.version = "1.3.2"
        self.redirect_version = False
        self.operation_status = "completed"
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D401
                return

            def _reply(self, status: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}")

            def do_GET(self) -> None:
                parts = [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]
                stub.calls.append(("GET", self.path))
                if self.path == "/version":
                    if stub.redirect_version:
                        raw = b""
                        self.send_response(302)
                        self.send_header("Location", "http://example.com/version")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._reply(200, {"api_version": stub.version, "features": {"llm_configured": False}})
                    return
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 6 and parts[4] == "documents":
                    bank, doc_id = parts[3], parts[5]
                    doc = stub.docs.get((bank, doc_id))
                    if doc is None:
                        self._reply(404, {"detail": "not found"})
                    else:
                        self._reply(200, {
                            "original_text": doc["content"],
                            "document_metadata": doc["metadata"],
                        })
                    return
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 6 and parts[4] == "operations":
                    self._reply(200, {"status": stub.operation_status})
                    return
                self._reply(404, {"detail": "not found"})

            def do_PUT(self) -> None:
                parts = [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]
                stub.calls.append(("PUT", self.path))
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 4:
                    stub.banks.add(parts[3])
                    self._reply(200, {"success": True})
                    return
                self._reply(404, {"detail": "not found"})

            def do_POST(self) -> None:
                parts = [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]
                body = self._body()
                stub.calls.append(("POST", self.path))
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 5 and parts[4] == "memories":
                    if stub.fail_retain:
                        self._reply(200, {"success": False, "operation_id": "op-bad"})
                        return
                    bank = parts[3]
                    item = body["items"][0]
                    doc_id = item["document_id"]
                    meta = dict(item.get("metadata") or {})
                    stub.docs[(bank, doc_id)] = {"content": item["content"], "metadata": meta}
                    self._reply(200, {"success": True, "operation_id": "op-1"})
                    return
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 6 and parts[4] == "memories" and parts[5] == "recall":
                    bank = parts[3]
                    results = []
                    for (doc_bank, doc_id), doc in stub.docs.items():
                        if doc_bank != bank:
                            continue
                        results.append({
                            "document_id": doc_id,
                            "text": doc["content"],
                            "metadata": doc["metadata"],
                            "scores": {"reranker": 0.93, "final": 1.4, "semantic": 0.8, "keyword": 0.2},
                        })
                    self._reply(200, {"results": results})
                    return
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 5 and parts[4] == "reflect":
                    self._reply(200, {"text": "reflected answer"})
                    return
                self._reply(404, {"detail": "not found"})

            def do_DELETE(self) -> None:
                parts = [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]
                stub.calls.append(("DELETE", self.path))
                if parts[:3] == ["v1", "default", "banks"] and len(parts) == 6 and parts[4] == "documents":
                    bank, doc_id = parts[3], parts[5]
                    if (bank, doc_id) in stub.docs:
                        del stub.docs[(bank, doc_id)]
                        self._reply(200, {"success": True})
                    else:
                        self._reply(404, {"detail": "not found"})
                    return
                self._reply(404, {"detail": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class HindsightAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubHindsight()
        self.engine = HindsightHttpEngine(self.stub.url)

    def tearDown(self) -> None:
        self.stub.close()

    def test_loopback_only(self) -> None:
        for url in (
            "http://example.com:8080",
            "http://127.0.0.1@evil.example:8080",
            "https://127.0.0.1:8080",
            "http://localhost.evil.example:8080",
        ):
            with self.assertRaises(ValueError, msg=url):
                HindsightHttpEngine(url)

    def test_validation_rejects_base_path_query_and_collects_no_proxy(self) -> None:
        for url in (
            "http://127.0.0.1:8080/api",
            "http://127.0.0.1:8080/?x=1",
            "http://127.0.0.1:8080/#frag",
        ):
            with self.assertRaises(ValueError, msg=url):
                HindsightHttpEngine(url)
        with mock.patch.dict(
            os.environ,
            {
                "HTTP_PROXY": "http://127.0.0.1:9",
                "http_proxy": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9",
            },
            clear=True,
        ):
            engine = HindsightHttpEngine(self.stub.url)
            capabilities = engine.capabilities()
        self.assertTrue(capabilities.capabilities["recall"])

    def test_redirects_rejected_version_mismatch_fails_closed(self) -> None:
        self.stub.redirect_version = True
        caps = self.engine.capabilities()
        self.assertEqual(caps.version, "unavailable")
        self.assertFalse(any(caps.capabilities.values()))
        self.assertIn("redirect", caps.notes)
        self.stub.redirect_version = False
        self.stub.version = "2.0.0"
        mismatch = self.engine.capabilities()
        self.assertEqual(mismatch.version, "2.0.0")
        self.assertFalse(any(mismatch.capabilities.values()))
        self.assertTrue(mismatch.notes)

    def test_retain_invalid_metadata_is_normalized(self) -> None:
        bad = self.engine.retain(EngineDocument(
            memory_id="mem-bad", revision=1, text="bad metadata",
            metadata={"generation": "not-an-integer"},
        ))
        self.assertEqual(bad.status, EngineStatus.FAILED)
        self.assertIsNotNone(bad.error)
        self.assertEqual(bad.error.code, "invalid_metadata")
        self.assertFalse(bad.error.retryable)
        missing = self.engine.retain(EngineDocument(
            memory_id="mem-bad", revision=1, text="no bank", metadata={},
        ))
        self.assertEqual(missing.status, EngineStatus.FAILED)
        self.assertEqual(missing.error.code, "invalid_metadata")

    def test_capabilities_and_reflect_disabled(self) -> None:
        caps = self.engine.capabilities()
        self.assertEqual(caps.version, "1.3.2")
        self.assertTrue(caps.capabilities["recall"])
        self.assertFalse(caps.capabilities["reflect"])
        before = len(self.stub.calls)
        result = self.engine.reflect("question", scopes=[dict(SCOPE)])
        self.assertEqual(result.status, EngineStatus.FAILED)
        self.assertEqual(result.error.code, "reflect_disabled")
        self.assertEqual(len(self.stub.calls), before)

    def test_retain_recall_read_remove_and_sync_failure(self) -> None:
        bank = bank_for_scope("tenant-m3", "proj-m3", 1)
        doc_id = document_id_for("mem-m3", 1)
        op = self.engine.retain(EngineDocument(
            memory_id="mem-m3", revision=1, text="Atlas uses PostgreSQL.",
            metadata={"bank": bank, "document_id": doc_id, "generation": "1",
                      "memory_id": "mem-m3", "revision": "1",
                      "content_hash": HASH, "tenant_id": "tenant-m3", "scope_id": "proj-m3"},
        ))
        self.assertEqual(op.status, EngineStatus.OK)
        self.assertIn(bank, self.stub.banks)
        recall = self.engine.recall("PostgreSQL", scopes=[dict(SCOPE)])
        self.assertEqual(recall.status, EngineStatus.OK)
        self.assertEqual(len(recall.hits), 1)
        hit = recall.hits[0]
        self.assertEqual((hit.memory_id, hit.revision), ("mem-m3", 1))
        self.assertEqual(hit.metadata["_engine_reranker"], 0.93)
        self.assertEqual(hit.metadata["_engine_final"], 1.4)
        self.assertEqual(hit.score, 1.4)
        read = self.engine.read_document_in_bank(bank, doc_id)
        self.assertEqual(read.status, EngineStatus.OK)
        self.assertEqual(read.document.text, "Atlas uses PostgreSQL.")
        self.assertEqual(self.engine.read_document("mem-m3", 1).status, EngineStatus.OK)
        missing = self.engine.read_document_in_bank(bank, "nope__r1")
        self.assertEqual(missing.status, EngineStatus.EMPTY)
        self.assertEqual(self.engine.remove_document_in_bank(bank, "nope__r1").status, EngineStatus.OK)
        self.assertEqual(self.engine.remove_document("mem-m3", 1).status, EngineStatus.OK)
        self.assertEqual(self.engine.read_document_in_bank(bank, doc_id).status, EngineStatus.EMPTY)
        self.stub.fail_retain = True
        failed = self.engine.retain(EngineDocument("mem-m3", 2, "bad", {"bank": bank}))
        self.assertEqual(failed.status, EngineStatus.FAILED)
        self.assertEqual(failed.error.code, "engine_rejected")

    def test_reflect_enabled_calls_stub(self) -> None:
        engine = HindsightHttpEngine(self.stub.url, enable_reflect=True)
        result = engine.reflect("question", scopes=[dict(SCOPE)])
        self.assertEqual(result.status, EngineStatus.OK)
        self.assertEqual(result.text, "reflected answer")


# ---------------------------------------------------------------------------
# Projection jobs, leases, retries, late/out-of-order, generations
# ---------------------------------------------------------------------------
class ProjectionTest(ServiceCase):
    def setUp(self) -> None:
        super().setUp()
        self.now = 1000.0
        self.sync = ProjectionSync(self.service, clock=lambda: self.now)

    def materialize_and_claim(self, worker_id="worker-1", lease_seconds=120.0):
        self.sync.materialize()
        return self.sync.claim(
            worker_id=worker_id, target_id="hindsight-primary",
            generation=self.sync.generation(), lease_seconds=lease_seconds,
        )["jobs"]

    def test_materialize_public_skips_private_and_complete(self) -> None:
        public = self.create(key="project.public", text="Public database note.")
        private = self.create(key="project.private", text="Private database note.", visibility="private")
        result = self.sync.materialize()
        self.assertEqual(result["events"], 2)
        self.assertEqual(result["jobs_created"], 1)
        rows = self.service.db.conn.execute(
            "SELECT memory_id, status FROM projection_jobs ORDER BY memory_id"
        ).fetchall()
        self.assertEqual([(r["memory_id"], r["status"]) for r in rows], [(public["memory_id"], "pending")])
        jobs = self.materialize_and_claim()
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["operation"], "index_revision")
        self.assertEqual(job["bank"], bank_for_scope("tenant-m3", "proj-m3", 1))
        completed = self.sync.complete(
            job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
            target_id="hindsight-primary", generation=1, engine_document_id=job["document_id"],
        )
        self.assertEqual(completed["status"], "indexed")
        pm = self.service.db.conn.execute(
            "SELECT status, indexed_at FROM projection_map WHERE memory_id = ? AND revision = 1",
            (public["memory_id"],),
        ).fetchone()
        self.assertEqual(pm["status"], "indexed")
        self.assertIsNotNone(pm["indexed_at"])
        again = self.sync.complete(
            job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
            target_id="hindsight-primary", generation=1,
        )
        self.assertEqual(again["status"], "indexed")
        self.assertNotEqual(private["memory_id"], public["memory_id"])

    def test_lease_expiry_reclaim_and_wrong_or_expired_lease_rejected(self) -> None:
        self.create(key="project.lease", text="Lease database note.")
        first = self.materialize_and_claim(lease_seconds=10.0)[0]
        with self.assertRaises(ProjectionError) as wrong:
            self.sync.complete(
                first["job_id"], worker_id="other", lease_id=first["lease_id"],
                target_id="hindsight-primary", generation=1,
            )
        self.assertEqual(wrong.exception.code, "lease_rejected")
        self.now += 11.0
        with self.assertRaises(ProjectionError) as expired:
            self.sync.complete(
                first["job_id"], worker_id="worker-1", lease_id=first["lease_id"],
                target_id="hindsight-primary", generation=1,
            )
        self.assertEqual(expired.exception.code, "lease_rejected")
        second = self.materialize_and_claim(worker_id="worker-2")[0]
        self.assertEqual(second["attempt"], 2)
        self.assertNotEqual(second["lease_id"], first["lease_id"])

    def test_retry_backoff_and_dead_letter(self) -> None:
        self.create(key="project.retry", text="Retry database note.")
        job = self.materialize_and_claim(lease_seconds=60.0)[0]
        failed = self.sync.fail(
            job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
            target_id="hindsight-primary", generation=1,
            error_class="engine_timeout", retryable=True, message="boom",
        )
        self.assertEqual(failed["status"], "pending")
        self.assertEqual(failed["attempt"], 1)
        # Backoff is 2^(attempt-1)=1s. Before then claim returns nothing.
        self.now += 0.5
        self.assertEqual(self.materialize_and_claim(worker_id="worker-2"), [])
        self.now += 1.0
        for index in range(9):
            self.now += 400.0
            job = self.materialize_and_claim(worker_id="worker-2", lease_seconds=60.0)[0]
            failed = self.sync.fail(
                job["job_id"], worker_id="worker-2", lease_id=job["lease_id"],
                target_id="hindsight-primary", generation=1,
                error_class="engine_timeout", retryable=True, message=f"boom-{index}",
            )
        self.assertEqual(failed["status"], "dead_letter")
        status = self.sync.status()
        self.assertEqual(status["dead_letter"], 1)
        pm = self.service.db.conn.execute(
            "SELECT status, last_error FROM projection_map WHERE memory_id = ?",
            (job["memory_id"],),
        ).fetchone()
        self.assertEqual(pm["status"], "failed")
        self.assertTrue(pm["last_error"])

    def test_terminal_non_retryable_failure(self) -> None:
        self.create(key="project.bad", text="Bad database note.")
        job = self.materialize_and_claim()[0]
        failed = self.sync.fail(
            job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
            target_id="hindsight-primary", generation=1,
            error_class="engine_rejected", retryable=False, message="bad input",
        )
        self.assertEqual(failed["status"], "failed")
        pm = self.service.db.conn.execute(
            "SELECT status FROM projection_map WHERE memory_id = ?", (job["memory_id"],)
        ).fetchone()
        self.assertEqual(pm["status"], "failed")

    def test_late_completion_after_revoke_cancels_and_cleans_up(self) -> None:
        created = self.create(key="project.late", text="Late database note.")
        job = self.materialize_and_claim()[0]
        self.service.revoke(
            created["memory_id"], {"expected_revision": 1, "reason": "wrong"},
            idempotency_key="idem-m3-revoke",
        )
        cancelled = self.sync.complete(
            job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
            target_id="hindsight-primary", generation=1,
        )
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIn("late_completion_rejected", cancelled["last_error"])
        self.sync.materialize()
        cleanup = self.service.db.conn.execute(
            "SELECT operation, status FROM projection_jobs WHERE operation = 'delete_document'"
        ).fetchall()
        self.assertEqual([(r["operation"], r["status"]) for r in cleanup], [("delete_document", "pending")])

    def test_out_of_order_revoked_index_is_cancelled_with_cleanup(self) -> None:
        created = self.create(key="project.order", text="First database version.")
        self.sync.materialize()
        self.service.revoke(
            created["memory_id"], {"expected_revision": 1, "reason": "wrong"},
            idempotency_key="idem-m3-order-revoke",
        )
        jobs = self.sync.claim(
            worker_id="worker-1", target_id="hindsight-primary",
            generation=1, lease_seconds=60.0,
        )["jobs"]
        stale = self.service.db.conn.execute(
            "SELECT status, last_error FROM projection_jobs"
            " WHERE memory_id = ? AND revision = 1 AND operation = 'index_revision'",
            (created["memory_id"],),
        ).fetchone()
        self.assertEqual(stale["status"], "cancelled")
        self.assertEqual(stale["last_error"], "memory_revoked")
        self.assertTrue(any(job["operation"] == "delete_document" for job in jobs))

    def test_full_rebuild_and_stale_epoch(self) -> None:
        created = self.create(key="project.rebuild", text="Rebuild database note.")
        old_job = self.materialize_and_claim()[0]
        rebuild = self.sync.full_rebuild()
        self.assertEqual(rebuild["generation"], 2)
        self.assertEqual(rebuild["jobs_created"], 1)
        self.assertEqual(rebuild["cleanup_jobs_created"], 1)
        with self.assertRaises(ProjectionError) as stale:
            self.sync.complete(
                old_job["job_id"], worker_id="worker-1", lease_id=old_job["lease_id"],
                target_id="hindsight-primary", generation=1,
            )
        self.assertEqual(stale.exception.code, "stale_epoch")
        new_jobs = self.sync.claim(
            worker_id="worker-2", target_id="hindsight-primary", generation=2,
        )["jobs"]
        self.assertEqual(len(new_jobs), 2)
        by_operation = {job["operation"]: job for job in new_jobs}
        index_job = by_operation["index_revision"]
        cleanup_job = by_operation["delete_document"]
        self.assertEqual(index_job["generation"], 2)
        self.assertEqual(index_job["bank"], bank_for_scope("tenant-m3", "proj-m3", 2))
        self.assertEqual(cleanup_job["bank"], bank_for_scope("tenant-m3", "proj-m3", 1))
        self.assertTrue(cleanup_job["event_id"].startswith("rebuild_cleanup:"))
        self.assertEqual(cleanup_job["document_id"], document_id_for(created["memory_id"], 1))
        self.assertEqual(cleanup_job["metadata"].get("preserve_map"), "1")
        # Cleanup of the old generation must not clobber the new map or cancel
        # the new index job, and synthetic jobs finalize without a delivery FK.
        cleaned = self.sync.complete(
            cleanup_job["job_id"], worker_id="worker-2", lease_id=cleanup_job["lease_id"],
            target_id="hindsight-primary", generation=2,
        )
        self.assertEqual(cleaned["status"], "deleted")
        pm = self.service.db.conn.execute(
            "SELECT status, bank FROM projection_map WHERE memory_id = ?",
            (created["memory_id"],),
        ).fetchone()
        self.assertEqual(pm["status"], "pending")
        self.assertEqual(pm["bank"], bank_for_scope("tenant-m3", "proj-m3", 2))
        completed = self.sync.complete(
            index_job["job_id"], worker_id="worker-2", lease_id=index_job["lease_id"],
            target_id="hindsight-primary", generation=2,
        )
        self.assertEqual(completed["status"], "indexed")
        pm = self.service.db.conn.execute(
            "SELECT status, bank FROM projection_map WHERE memory_id = ?",
            (created["memory_id"],),
        ).fetchone()
        self.assertEqual(pm["status"], "indexed")
        self.assertEqual(pm["bank"], bank_for_scope("tenant-m3", "proj-m3", 2))
        with self.assertRaises(ProjectionError) as old_claim:
            self.sync.claim(worker_id="worker-1", target_id="hindsight-primary", generation=1)
        self.assertEqual(old_claim.exception.code, "stale_epoch")
        hb = self.sync.heartbeat(worker_id="worker-2", target_id="hindsight-primary", generation=2)
        self.assertEqual(hb["generation"], 2)
        self.assertNotEqual(created["memory_id"], "")

    def test_deleted_memory_cleanup_job_and_idempotent_404_worker(self) -> None:
        stub = StubHindsight()
        try:
            self.service.close()
            self.service = MemoryService.open(self.home)
            sync = ProjectionSync(self.service)
            created = self.create(key="project.delete", text="Delete database note.")
            sync.materialize()
            job = sync.claim(worker_id="worker-1", target_id="hindsight-primary", generation=1)["jobs"][0]
            engine = HindsightHttpEngine(stub.url)
            bank = job["bank"]
            doc_id = job["document_id"]
            engine.retain(EngineDocument(
                memory_id=created["memory_id"], revision=1, text=job["text"],
                metadata={"bank": bank, "document_id": doc_id, "content_hash": HASH,
                          "memory_id": created["memory_id"], "revision": "1"},
            ))
            self.assertIn((bank, doc_id), stub.docs)
            sync.complete(
                job["job_id"], worker_id="worker-1", lease_id=job["lease_id"],
                target_id="hindsight-primary", generation=1,
            )
            self.service.delete(
                created["memory_id"], expected_revision=1, reason="erase",
                idempotency_key="idem-m3-delete",
            )
            sync.materialize()
            delete_jobs = sync.claim(worker_id="worker-1", target_id="hindsight-primary", generation=1)["jobs"]
            self.assertEqual([j["operation"] for j in delete_jobs], ["delete_document"])
            removed = engine.remove_document_in_bank(delete_jobs[0]["bank"], delete_jobs[0]["document_id"])
            self.assertEqual(removed.status, EngineStatus.OK)
            sync.complete(
                delete_jobs[0]["job_id"], worker_id="worker-1", lease_id=delete_jobs[0]["lease_id"],
                target_id="hindsight-primary", generation=1,
            )
            pm = self.service.db.conn.execute(
                "SELECT status FROM projection_map WHERE memory_id = ?", (created["memory_id"],)
            ).fetchone()
            self.assertEqual(pm["status"], "deleted")
        finally:
            stub.close()


# ---------------------------------------------------------------------------
# Worker HTTP protocol + server integration
# ---------------------------------------------------------------------------
class WorkerProtocolTest(ServiceCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub = StubHindsight()
        self.worker_token = "worker-test-token-0123456789"
        self.tokens = TokenRegistry([
            TokenEntry(
                token="owner-test-token-0123456789",
                tenant_id="tenant-m3",
                can_read_private=True,
                scopes=None,
                actor="owner",
            )
        ])
        self.engine = HindsightHttpEngine(self.stub.url)
        api = MemoryAPI(self.service, self.tokens, engine=self.engine, worker_token=self.worker_token)
        self.server = MemoryHTTPServer(("127.0.0.1", 0), api, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self.engine = None
        finally:
            self.stub.close()
            super().tearDown()

    def test_worker_indexes_then_deletes_and_heartbeats(self) -> None:
        created = self.create(key="project.worker", text="Worker database note.")
        worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-http-1",
            generation=1,
            engine=self.engine,
            poll_interval=0.01,
            operation_timeout=1.0,
        )
        stats = worker.run_once()
        self.assertEqual(stats.claimed, 1)
        self.assertEqual(stats.indexed, 1)
        bank = bank_for_scope("tenant-m3", "proj-m3", 1)
        doc_id = document_id_for(created["memory_id"], 1)
        self.assertIn((bank, doc_id), self.stub.docs)
        status = self.service.status()
        self.assertEqual(status["backlog"]["projection_pending"], 0)
        heartbeat = self.service.db.conn.execute("SELECT COUNT(*) AS n FROM worker_heartbeats").fetchone()["n"]
        self.assertEqual(heartbeat, 1)
        self.service.delete(
            created["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-m3-worker-delete",
        )
        deletes = worker.run_once()
        self.assertEqual(deletes.claimed, 1)
        self.assertEqual(deletes.deleted, 1)
        self.assertNotIn((bank, doc_id), self.stub.docs)

    def test_lost_ack_uses_document_read_and_hash(self) -> None:
        created = self.create(key="project.lostack", text="Lost ack database note.")
        worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-lostack",
            generation=1,
            engine=self.engine,
            poll_interval=0.01,
            operation_timeout=1.0,
        )
        first = worker.run_once()
        self.assertEqual(first.indexed, 1)
        bank = bank_for_scope("tenant-m3", "proj-m3", 1)
        doc_id = document_id_for(created["memory_id"], 1)
        self.assertIn((bank, doc_id), self.stub.docs)
        # Simulate a lost acknowledgement: the engine already has the document
        # but the job was never completed, so it becomes claimable again.
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE projection_jobs SET status = 'pending', worker_id = NULL, lease_id = NULL,"
            " lease_until = NULL, done_at = NULL WHERE memory_id = ?",
            (created["memory_id"],),
        )
        conn.execute("UPDATE projection_map SET status = 'pending' WHERE memory_id = ?",
                     (created["memory_id"],))
        conn.execute("COMMIT")
        before = list(self.stub.calls)
        second = worker.run_once()
        after = list(self.stub.calls)
        self.assertEqual(second.indexed, 1)
        writes = [
            call for call in after[len(before):]
            if call[0] in ("POST", "DELETE") and not call[1].endswith("/recall")
        ]
        self.assertEqual(writes, [])
        self.assertEqual(second.cleaned, 0)

    def test_mismatched_existing_document_is_replaced(self) -> None:
        created = self.create(key="project.replace", text="Fresh database note.")
        sync = ProjectionSync(self.service)
        sync.materialize()
        job = sync.claim(
            worker_id="prep", target_id="hindsight-primary", generation=1, lease_seconds=60.0,
        )["jobs"][0]
        bank, doc_id = job["bank"], job["document_id"]
        self.stub.docs[(bank, doc_id)] = {
            "content": "Stale old text.",
            "metadata": {**job["metadata"], "content_hash": "sha256:" + "0" * 64},
        }
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE projection_jobs SET status = 'pending', worker_id = NULL, lease_id = NULL,"
            " lease_until = NULL WHERE job_id = ?", (job["job_id"],),
        )
        conn.execute("COMMIT")
        worker = ProjectionWorker(
            api_url=self.base_url, worker_token=self.worker_token,
            worker_id="worker-replace", generation=1, engine=self.engine,
            poll_interval=0.01, operation_timeout=1.0,
        )
        stats = worker.run_once()
        self.assertEqual(stats.indexed, 1)
        self.assertEqual(stats.cleaned, 1)
        self.assertEqual(self.stub.docs[(bank, doc_id)]["content"], "Fresh database note.")

    def test_internal_auth_token_epoch_and_stale_worker(self) -> None:
        request = urllib.request.Request(
            self.base_url + "/internal/v1/jobs/claim",
            data=json.dumps({"worker_id": "w", "target_id": "hindsight-primary",
                             "generation": 1, "limit": 1}).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong-token-0123456789"},
        )
        with self.assertRaises(urllib.error.HTTPError) as unauthorized:
            urllib.request.urlopen(request, timeout=2)
        self.assertEqual(unauthorized.exception.code, 403)
        worker = ProjectionWorker(
            api_url=self.base_url, worker_token=self.worker_token,
            worker_id="worker-epoch", generation=1, engine=self.engine,
        )
        worker.heartbeat()
        self.service_worker = worker
        with self.assertRaises(StaleEpoch):
            worker2 = ProjectionWorker(
                api_url=self.base_url, worker_token=self.worker_token,
                worker_id="worker-epoch", generation=2, engine=self.engine,
            )
            # Server epoch header and payload must agree with current generation.
            worker2.claim()
        # Bump the authoritative generation: old worker gets stale_epoch.
        ProjectionSync(self.service).full_rebuild()
        with self.assertRaises(StaleEpoch):
            worker.claim()

    def test_worker_rejects_non_loopback_api_url(self) -> None:
        for url in (
            "http://example.com:8080",
            "http://127.0.0.1@evil.example:8080",
            "http://localhost:8080/internal",
            "http://127.0.0.1:8080/?x=1",
            "https://127.0.0.1:8080",
        ):
            with self.assertRaises(ValueError, msg=url):
                ProjectionWorker(
                    api_url=url,
                    worker_token=self.worker_token,
                    worker_id="worker-url",
                    generation=1,
                    engine=self.engine,
                )

    def test_async_retain_pending_timeout_is_retryable(self) -> None:
        self.create(key="project.async", text="Async database note.")
        self.stub.operation_status = "pending"
        async_engine = HindsightHttpEngine(self.stub.url, async_retain=True)
        worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-async",
            generation=1,
            engine=async_engine,
            poll_interval=0.01,
            operation_timeout=0.05,
        )
        stats = worker.run_once()
        self.assertEqual(stats.claimed, 1)
        self.assertEqual(stats.failed_retryable, 1)
        self.assertEqual(stats.failed_terminal, 0)
        row = self.service.db.conn.execute(
            "SELECT status, attempt, last_error FROM projection_jobs"
            " WHERE operation = 'index_revision'"
        ).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempt"], 1)
        self.assertIn("operation_pending_timeout", row["last_error"])

    def test_full_rebuild_worker_cleans_old_bank_then_revoke_deletes_new(self) -> None:
        created = self.create(key="project.rebuildworker", text="Rebuild worker note.")
        old_bank = bank_for_scope("tenant-m3", "proj-m3", 1)
        old_doc = document_id_for(created["memory_id"], 1)
        old_worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-rb1",
            generation=1,
            engine=self.engine,
            poll_interval=0.01,
            operation_timeout=1.0,
        )
        first = old_worker.run_once()
        self.assertEqual(first.indexed, 1)
        self.assertIn((old_bank, old_doc), self.stub.docs)
        rebuild = ProjectionSync(self.service).full_rebuild()
        self.assertEqual(rebuild["generation"], 2)
        self.assertEqual(rebuild["cleanup_jobs_created"], 1)
        with self.assertRaises(StaleEpoch):
            old_worker.claim()
        new_bank = bank_for_scope("tenant-m3", "proj-m3", 2)
        new_doc = document_id_for(created["memory_id"], 1)
        new_worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-rb2",
            generation=2,
            engine=self.engine,
            poll_interval=0.01,
            operation_timeout=1.0,
        )
        second = new_worker.run_once()
        self.assertEqual(second.deleted, 1)
        self.assertEqual(second.indexed, 1)
        self.assertNotIn((old_bank, old_doc), self.stub.docs)
        self.assertIn((new_bank, new_doc), self.stub.docs)
        pm = self.service.db.conn.execute(
            "SELECT status, bank FROM projection_map WHERE memory_id = ?",
            (created["memory_id"],),
        ).fetchone()
        self.assertEqual(pm["status"], "indexed")
        self.assertEqual(pm["bank"], new_bank)
        # Second rebuild creates another cleanup for the now-current bank.
        third_rebuild = ProjectionSync(self.service).full_rebuild()
        self.assertEqual(third_rebuild["generation"], 3)
        self.assertEqual(third_rebuild["cleanup_jobs_created"], 1)
        third_worker = ProjectionWorker(
            api_url=self.base_url,
            worker_token=self.worker_token,
            worker_id="worker-rb3",
            generation=3,
            engine=self.engine,
            poll_interval=0.01,
            operation_timeout=1.0,
        )
        third = third_worker.run_once()
        self.assertEqual(third.deleted, 1)
        self.assertEqual(third.indexed, 1)
        self.assertNotIn((new_bank, new_doc), self.stub.docs)
        bank3 = bank_for_scope("tenant-m3", "proj-m3", 3)
        doc3 = document_id_for(created["memory_id"], 1)
        self.assertIn((bank3, doc3), self.stub.docs)
        self.service.delete(
            created["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-m3-rebuild-delete",
        )
        removed = third_worker.run_once()
        self.assertEqual(removed.deleted, 1)
        self.assertNotIn((bank3, doc3), self.stub.docs)

    def test_worker_token_file_permissions(self) -> None:
        path = self.home / "worker.token"
        path.write_text("worker-test-token-0123456789", encoding="utf-8")
        path.chmod(0o600)
        self.assertEqual(_read_worker_token_file(path), "worker-test-token-0123456789")
        path.chmod(0o644)
        with self.assertRaises(Exception):
            _read_worker_token_file(path)


# ---------------------------------------------------------------------------
# Intelligent retriever: hybrid ranking, evidence, conflict, abstention
# ---------------------------------------------------------------------------
class FakeEngine:
    def __init__(self, hits=None, *, fail=False):
        self.hits = list(hits or [])
        self.fail = fail
        self.calls = 0

    def capabilities(self):
        return EngineCapabilities(
            version="1.3.2",
            capabilities={"health": True, "recall": True, "retain": True},
        )

    def recall(self, query, *, scopes, top_k=10):
        self.calls += 1
        if self.fail:
            from adapters.hindsight.protocol import EngineError
            return EngineRecallResult(
                status=EngineStatus.UNAVAILABLE,
                error=EngineError("engine_unavailable", "offline", True),
            )
        return EngineRecallResult(status=EngineStatus.OK, hits=self.hits[:top_k])


class BlockingEngine(FakeEngine):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def recall(self, query, *, scopes, top_k=10):
        self.started.set()
        self.release.wait(2.0)
        return EngineRecallResult(status=EngineStatus.OK, hits=self.hits[:top_k])


class IntelligentRetrievalTest(ServiceCase):
    def search(self, api: MemoryAPI, query: str, **overrides) -> dict:
        viewer = overrides.pop("_viewer", None) or self.viewer()
        payload = {"query": query, "scopes": [dict(SCOPE)]}
        payload.update(overrides)
        response = api.handle(
            "POST", "/v1/search", body=payload, viewer=viewer,
        )
        self.assertEqual(response.status_code, 200, response.body)
        body = response.body
        errors = validate_document(body, get_schema("SEARCH_RESPONSE"))
        self.assertEqual(errors, [], errors)
        self.assertEqual(check_search_semantics(body), [], body)
        return body

    def test_exact_key_path_and_revision_update(self) -> None:
        api = MemoryAPI(self.service, None, engine=FakeEngine(fail=True))
        created = self.create(key="project.database.engine", text="Old database alpha.")
        exact = self.search(api, "project.database.engine")
        self.assertEqual(exact["status"], "ok")
        self.assertEqual(exact["items"][0]["score"], 1.0)
        revised = self.service.revise(
            created["memory_id"],
            {"expected_revision": 1, "text": "New database beta.", "reason": "update"},
            idempotency_key="idem-m3-int-revise",
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        self.assertEqual(self.search(api, "alpha")["status"], "empty")
        found = self.search(api, "database beta")
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["items"][0]["revision"], 2)

    def test_engine_candidates_verified_and_reranker_ranking(self) -> None:
        first = self.create(key="project.db.first", text="Database choice is SQLite.")
        second = self.create(key="project.db.second", text="Database choice is PostgreSQL.")
        engine = FakeEngine(hits=[
            EngineRecallHit(second["memory_id"], 1, "Database choice is PostgreSQL.", 1.5,
                            {"_engine_reranker": 0.95, "_engine_final": 1.5}),
            EngineRecallHit("mem-does-not-exist", 1, "Hallucinated", 0.99, {"_engine_reranker": 0.99}),
        ])
        api = MemoryAPI(self.service, None, engine=engine)
        body = self.search(api, "Database choice", mode="semantic")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["retrieval"], "semantic")
        self.assertEqual(body["items"][0]["memory_id"], second["memory_id"])
        self.assertEqual(body["items"][0]["source_id"], "src-m3-2")
        self.assertLessEqual(len(body["items"]), 2)
        # Engine failure degrades explicitly with lexical fallback, never empty.
        broken = MemoryAPI(self.service, None, engine=FakeEngine(fail=True))
        degraded = self.search(broken, "Database choice", mode="hybrid")
        self.assertEqual(degraded["status"], "degraded")
        self.assertEqual(degraded["retrieval"], "lexical")
        self.assertIn("semantic engine unavailable", degraded["reason"])
        self.assertGreaterEqual(len(degraded["items"]), 1)
        # Context never triggers synchronous semantic recall.
        engine.calls = 0
        response = api.handle(
            "POST", "/v1/context",
            body={"scopes": [dict(SCOPE)], "query": "Database choice", "limit": 2},
            viewer=self.viewer(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(engine.calls, 0)

    def test_private_visibility_and_observation_abstention(self) -> None:
        private = self.create(
            key="project.hooks.secret", category="observation", visibility="private",
            text="私有回调密钥是 alpha-secret. 回调签名密钥配置。",
            source={"source_id": "src-m3-private", "source_type": "human", "content_hash": HASH},
        )
        public = self.create(
            key="project.hooks.public", category="observation",
            text="公开的回调地址是 hooks.example.",
            source={"source_id": "src-m3-public", "source_type": "human", "content_hash": HASH},
        )
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        authorized = self.search(api, "回调签名密钥是什么？")
        self.assertEqual(authorized["status"], "ok")
        self.assertEqual(authorized["items"][0]["memory_id"], private["memory_id"])
        self.assertEqual(authorized["items"][0]["source_id"], "src-m3-private")
        self.assertEqual(self.search(api, "密钥是什么？", mode="semantic")["items"][0]["memory_id"], private["memory_id"])
        unauthorized = api.handle(
            "POST", "/v1/search",
            body={"query": "回调签名密钥是什么？", "scopes": [dict(SCOPE)]},
            viewer=self.viewer(can_read_private=False),
        )
        self.assertEqual(unauthorized.status_code, 200)
        self.assertEqual(unauthorized.body["status"], "empty")
        self.assertNotIn("alpha-secret", json.dumps(unauthorized.body))
        self.assertNotIn(public["memory_id"], json.dumps(authorized))

    def test_conflict_same_key_and_inferred_revision_conflict(self) -> None:
        first = self.create(key="project.port", text="Project port is 8001.")
        second = self.create(key="project.port.alt", text="Project port is 8002.")
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO conflicts (conflict_id, tenant_id, scope_id, key, detected_at, status)"
            " VALUES ('cfl-m3', 'tenant-m3', 'proj-m3', 'project.port', '2026-12-14T00:00:00+00:00', 'open')"
        )
        for index, body in enumerate((first, second), start=1):
            conn.execute(
                "INSERT INTO conflict_claims (conflict_id, memory_id, revision, claim_id, role)"
                " VALUES ('cfl-m3', ?, 1, ?, 'candidate')",
                (body["memory_id"], f"clm-m3-{index}"),
            )
        conn.execute("COMMIT")
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        conflict = self.search(api, "project.port")
        self.assertEqual(conflict["status"], "conflict")
        self.assertEqual(conflict["items"], [])
        self.assertEqual(len(conflict["conflicts"][0]["candidates"]), 2)
        self.service.revoke(
            first["memory_id"], {"expected_revision": 1, "reason": "wrong"},
            idempotency_key="idem-m3-conflict-revoke",
        )
        self.service.delete(
            second["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-m3-conflict-delete",
        )
        after = self.search(api, "project.port")
        self.assertNotEqual(after["status"], "conflict")
        self.assertEqual(after["conflicts"], [])

    def test_multihop_bridge_evidence_and_insufficient(self) -> None:
        left = self.create(
            key="project.atlas.db", category="decision", text="Atlas database uses PostgreSQL.",
            source={"source_id": "src-m3-left", "source_type": "human", "content_hash": HASH},
        )
        right = self.create(
            key="project.postgres.port", category="decision", text="PostgreSQL listens on port 5432.",
            source={"source_id": "src-m3-right", "source_type": "human", "content_hash": HASH},
        )
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        bridged = self.search(api, "Atlas database port")
        self.assertEqual(bridged["status"], "ok")
        self.assertEqual(len(bridged["items"]), 1)
        item = bridged["items"][0]
        self.assertEqual(item["memory_id"], right["memory_id"])
        self.assertEqual(item["source_id"], "src-m3-right")
        evidence_sources = {entry["source_id"] for entry in item["evidence"]}
        self.assertIn("src-m3-left", evidence_sources)
        self.assertIn("src-m3-right", evidence_sources)
        # Missing predicate in the anchored component -> insufficient, never guess.
        missing = self.search(api, "Atlas database latency PostgreSQL")
        self.assertEqual(missing["status"], "insufficient_evidence")
        self.assertEqual(missing["items"], [])
        self.assertNotEqual(left["memory_id"], right["memory_id"])

    def test_hard_identifier_mismatch_and_predicate_insufficient(self) -> None:
        self.create(key="project.u123", category="decision", text="服务 U123 运行正常。")
        api = MemoryAPI(self.service, None, engine=FakeEngine(fail=True))
        wrong = self.search(api, "服务 U999 状态")
        self.assertEqual(wrong["status"], "empty")
        missing_pred = self.search(api, "服务 U123 延迟")
        self.assertEqual(missing_pred["status"], "insufficient_evidence")

    def test_multihop_two_hop_bound_and_path_evidence(self) -> None:
        first = self.create(
            key="project.alpha.link", category="decision",
            text="Alpha connects to Beta.",
            source={"source_id": "src-hop-a", "source_type": "human", "content_hash": HASH},
        )
        middle = self.create(
            key="project.beta.link", category="decision",
            text="Beta connects to Gamma.",
            source={"source_id": "src-hop-b", "source_type": "human", "content_hash": HASH},
        )
        last = self.create(
            key="project.gamma.port", category="decision",
            text="Gamma exposes port 9000.",
            source={"source_id": "src-hop-c", "source_type": "human", "content_hash": HASH},
        )
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        two_hop = self.search(api, "Alpha connects port")
        self.assertEqual(two_hop["status"], "ok")
        self.assertEqual(len(two_hop["items"]), 1)
        item = two_hop["items"][0]
        self.assertEqual(item["memory_id"], last["memory_id"])
        sources = {entry["source_id"] for entry in item["evidence"]}
        self.assertEqual(sources, {"src-hop-a", "src-hop-b", "src-hop-c"})
        self.assertNotEqual(first["memory_id"], middle["memory_id"])

    def test_multihop_three_hops_abstains(self) -> None:
        self.create(
            key="project.alpha.link", category="decision",
            text="Alpha connects to Beta.",
        )
        self.create(
            key="project.beta.link", category="decision",
            text="Beta feeds Gamma.",
        )
        self.create(
            key="project.gamma.link", category="decision",
            text="Gamma reaches Delta.",
        )
        self.create(
            key="project.delta.port", category="decision",
            text="Delta exposes port 9000.",
        )
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        too_far = self.search(api, "Alpha connects port")
        self.assertEqual(too_far["status"], "insufficient_evidence")
        self.assertEqual(too_far["items"], [])
        missing = self.search(api, "Alpha exposes latency")
        self.assertEqual(missing["status"], "insufficient_evidence")
        self.assertEqual(missing["items"], [])

    def test_english_natural_question_ignores_unrelated_english_anchor_words(self) -> None:
        # Regression: real corpora contain memories with ordinary English words
        # such as release/memory/token. A pure English natural-language question
        # must still use semantic retrieval instead of being misread as a
        # failed entity multi-hop lookup on those unrelated words.
        self.create(
            key="project.release.notes", category="decision",
            text="Release notes discuss token storage, memory service logs and response conventions.",
        )
        target = self.create(
            key="project.auth.rule", category="decision",
            text="刷新令牌时使用会话级互斥锁保护读取、刷新和写回，避免并发竞态。",
        )
        engine = FakeEngine(hits=[
            EngineRecallHit(
                target["memory_id"], 1,
                "刷新令牌时使用会话级互斥锁保护读取、刷新和写回，避免并发竞态。",
                1.2, {"_engine_reranker": 0.95, "_engine_final": 1.2},
            ),
        ])
        api = MemoryAPI(self.service, None, engine=engine)
        body = self.search(api, "How should token refresh avoid races?", mode="hybrid")
        self.assertEqual(body["status"], "ok", body)
        self.assertEqual(body["items"][0]["memory_id"], target["memory_id"])
        # Hard identifiers/proper nouns still keep multi-hop resolution active.
        self.create(
            key="project.alpha.link", category="decision",
            text="Alpha connects to Beta.",
        )
        self.create(
            key="project.beta.link", category="decision",
            text="Beta exposes port 9000.",
        )
        bridged = self.search(api, "Alpha connects port")
        self.assertEqual(bridged["status"], "ok")
        self.assertEqual(bridged["items"][0]["key"], "project.beta.link")

    def test_mixed_script_generic_english_words_do_not_force_missing_ascii(self) -> None:
        # Mixed CJK/English questions often use ordinary lowercase English
        # context words ("token", "error", "log", "config").  When a matching
        # memory expresses the same idea in Chinese, those soft words must not
        # trigger the multi-hop missing-ASCII abstention path.
        self.create(
            key="project.release.notes", category="decision",
            text="Release notes discuss token storage, memory service logs and response conventions.",
        )
        target_text = "刷新令牌时使用会话级互斥锁保护读取、刷新和写回，避免并发竞态。"
        target = self.create(
            key="project.auth.rule", category="decision",
            text=target_text,
        )
        engine = FakeEngine(hits=[
            EngineRecallHit(
                target["memory_id"], 1, target_text,
                1.2, {"_engine_reranker": 0.95, "_engine_final": 1.2},
            ),
        ])
        api = MemoryAPI(self.service, None, engine=engine)
        body = self.search(api, "如何避免 token 刷新竞态 error", mode="hybrid")
        self.assertEqual(body["status"], "ok", body)
        self.assertEqual(body["items"][0]["memory_id"], target["memory_id"])
        # Concrete hard identifiers still need evidence in mixed queries.
        missing = self.search(api, "如何避免 token 刷新竞态 error U999", mode="hybrid")
        self.assertEqual(missing["status"], "empty", missing)
        self.assertEqual(missing["items"], [])

    def test_lexical_and_degraded_evidence_gates(self) -> None:
        self.create(
            key="project.atlas.api", category="decision", text="Atlas api port 8001.",
            source={"source_id": "src-gate-atlas", "source_type": "human", "content_hash": HASH},
        )
        self.create(
            key="project.orion.value", category="decision",
            text="Orion 令牌轮换由 key-rotator 负责。",
        )
        api = MemoryAPI(self.service, None, engine=FakeEngine(fail=True))
        ok = self.search(api, "atlas api port 8001")
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["items"][0]["key"], "project.atlas.api")
        wrong_number = self.search(api, "atlas api port 9999")
        self.assertEqual(wrong_number["status"], "empty")
        self.assertEqual(wrong_number["items"], [])
        degraded_wrong = self.search(api, "atlas api port 9999", mode="hybrid")
        self.assertEqual(degraded_wrong["status"], "degraded")
        self.assertEqual(degraded_wrong["items"], [])
        self.assertIn("semantic engine unavailable", degraded_wrong["reason"])
        unrelated = self.search(api, "zeta-service-99 port")
        self.assertEqual(unrelated["status"], "empty")
        self.assertEqual(unrelated["items"], [])
        missing_cn = self.search(api, "orion 的值是什么")
        self.assertEqual(missing_cn["status"], "insufficient_evidence")
        self.assertEqual(missing_cn["items"], [])

    def test_mixed_private_public_active_conflict_view(self) -> None:
        created = self.create(
            key="project.mix.value", category="decision",
            text="Public mix value alpha.",
        )
        revised = self.service.revise(
            created["memory_id"],
            {"expected_revision": 1, "text": "Private mix value beta.", "reason": "update"},
            idempotency_key="idem-m3-mix-revise",
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE revisions SET status = 'active' WHERE memory_id = ? AND revision = 1",
            (created["memory_id"],),
        )
        conn.execute(
            "UPDATE revisions SET visibility = 'private', status = 'active'"
            " WHERE memory_id = ? AND revision = 2",
            (created["memory_id"],),
        )
        conn.execute("COMMIT")
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        authorized = self.search(api, "project.mix.value")
        self.assertEqual(authorized["status"], "conflict")
        candidates = authorized["conflicts"][0]["candidates"]
        self.assertEqual({c["revision"] for c in candidates}, {1, 2})
        unauthorized = self.search(
            api, "project.mix.value", _viewer=self.viewer(can_read_private=False)
        )
        self.assertEqual(unauthorized["status"], "empty")
        self.assertEqual(unauthorized["items"], [])
        self.assertNotIn("Private mix value beta", json.dumps(unauthorized))

    def test_context_not_blocked_by_semantic_engine_recall(self) -> None:
        self.create(key="project.database", text="Database is SQLite.")
        engine = BlockingEngine()
        api = MemoryAPI(self.service, None, engine=engine)
        search_results = []
        context_results = []

        def do_search() -> None:
            search_results.append(api.handle(
                "POST", "/v1/search",
                body={"query": "database", "scopes": [dict(SCOPE)], "mode": "hybrid"},
                viewer=self.viewer(),
            ))

        def do_context() -> None:
            context_results.append(api.handle(
                "POST", "/v1/context",
                body={"scopes": [dict(SCOPE)], "limit": 2},
                viewer=self.viewer(),
            ))
            context_done.set()

        search_thread = threading.Thread(target=do_search)
        search_thread.start()
        self.assertTrue(engine.started.wait(2.0))
        context_done = threading.Event()
        context_thread = threading.Thread(target=do_context)
        context_thread.start()
        try:
            finished = context_done.wait(1.0)
        finally:
            engine.release.set()
            search_thread.join(2.0)
            context_thread.join(2.0)
        self.assertTrue(finished, "context was blocked behind semantic engine recall")
        self.assertEqual(search_results[0].status_code, 200)
        self.assertEqual(context_results[0].status_code, 200)
        self.assertEqual(context_results[0].body["items"][0]["key"], "project.database")

    def test_status_capabilities_defaults_off(self) -> None:
        api = MemoryAPI(self.service, None, engine=FakeEngine())
        response = api.handle("GET", "/v1/status", viewer=self.viewer())
        self.assertEqual(response.status_code, 200, response.body)
        caps = response.body["capabilities"]
        self.assertTrue(caps["semantic"])
        self.assertTrue(caps["multihop"])
        self.assertTrue(caps["abstain"])
        self.assertFalse(caps["reflect"])
        self.assertFalse(caps["llm_extraction"])
        self.assertFalse(caps["private_semantic"])
        self.assertIn("jobs_pending", response.body["backlog"])


if __name__ == "__main__":
    unittest.main()

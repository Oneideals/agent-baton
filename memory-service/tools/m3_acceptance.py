#!/usr/bin/env python3
"""M3 intelligent-memory acceptance run on synthetic data.

Exercises the pinned Hindsight HTTP adapter (against a local in-process stub),
projection leases/retries/dead-letter/generations, the worker protocol over
loopback HTTP, and governance-verified intelligent retrieval (hybrid ranking,
multi-hop bridge evidence, conflicts, privacy and abstention).  Writes
reproducible evidence to ``eval/acceptance/intelligent-memory.json``.

    python3 -I -B tools/m3_acceptance.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.hindsight.banks import bank_for_scope, document_id_for  # noqa: E402
from adapters.hindsight.http_engine import HindsightHttpEngine  # noqa: E402
from adapters.hindsight.protocol import (  # noqa: E402
    EngineCapabilities, EngineDocument, EngineRecallHit, EngineRecallResult, EngineStatus,
)
from contracts.schemas import get_schema  # noqa: E402
from contracts.semantics import check_search_semantics  # noqa: E402
from contracts.validate import validate_document  # noqa: E402
from service.api.app import MemoryAPI, TokenEntry, TokenRegistry  # noqa: E402
from service.api.server import MemoryHTTPServer  # noqa: E402
from service.domain.projection import ProjectionError, ProjectionSync  # noqa: E402
from service.domain.service import MemoryService  # noqa: E402
from service.domain.viewer import Viewer  # noqa: E402
from workers.projection_worker import ProjectionWorker  # noqa: E402

HASH = "sha256:" + "d" * 64
SCOPE = {"tenant_id": "tenant-eval", "scope_id": "proj-m3-eval", "scope_type": "project"}
OWNER_TOKEN = "eval-owner-token-0001"
WORKER_TOKEN = "eval-worker-token-0001"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class StubHindsight:
    """Minimal loopback implementation of Hindsight 1.3.2 public HTTP routes."""

    def __init__(self) -> None:
        self.banks: set[str] = set()
        self.docs: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.version = "1.3.2"
        self.redirect_version = False
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def reply(self, status: int, body: dict) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def parts(self) -> list[str]:
                return [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]

            def read_body(self) -> dict:
                size = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(size) or b"{}")

            def do_GET(self) -> None:
                parts = self.parts()
                stub.calls.append(("GET", self.path))
                if self.path == "/version":
                    if stub.redirect_version:
                        self.send_response(302)
                        self.send_header("Location", "http://example.com/version")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.reply(200, {"api_version": stub.version, "features": {"llm_configured": False}})
                elif len(parts) == 6 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "documents":
                    doc = stub.docs.get((parts[3], parts[5]))
                    if doc is None:
                        self.reply(404, {"detail": "not found"})
                    else:
                        self.reply(200, {"original_text": doc["content"], "document_metadata": doc["metadata"]})
                elif len(parts) == 6 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "operations":
                    self.reply(200, {"status": "completed"})
                else:
                    self.reply(404, {"detail": "not found"})

            def do_PUT(self) -> None:
                parts = self.parts()
                stub.calls.append(("PUT", self.path))
                if len(parts) == 4 and parts[:3] == ["v1", "default", "banks"]:
                    stub.banks.add(parts[3])
                    self.reply(200, {"success": True})
                else:
                    self.reply(404, {"detail": "not found"})

            def do_POST(self) -> None:
                parts = self.parts()
                body = self.read_body()
                stub.calls.append(("POST", self.path))
                if len(parts) == 5 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "memories":
                    item = body["items"][0]
                    stub.docs[(parts[3], item["document_id"])] = {
                        "content": item["content"], "metadata": dict(item.get("metadata") or {}),
                    }
                    self.reply(200, {"success": True, "operation_id": "op-stub-1"})
                elif len(parts) == 6 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "memories" and parts[5] == "recall":
                    results = [
                        {
                            "document_id": doc_id, "text": doc["content"], "metadata": doc["metadata"],
                            "scores": {"reranker": 0.93, "final": 1.3, "semantic": 0.8, "keyword": 0.2},
                        }
                        for (bank, doc_id), doc in stub.docs.items() if bank == parts[3]
                    ]
                    self.reply(200, {"results": results})
                elif len(parts) == 5 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "reflect":
                    self.reply(200, {"text": "stub reflect"})
                else:
                    self.reply(404, {"detail": "not found"})

            def do_DELETE(self) -> None:
                parts = self.parts()
                stub.calls.append(("DELETE", self.path))
                if len(parts) == 6 and parts[:3] == ["v1", "default", "banks"] and parts[4] == "documents":
                    if (parts[3], parts[5]) in stub.docs:
                        del stub.docs[(parts[3], parts[5])]
                        self.reply(200, {"success": True})
                    else:
                        self.reply(404, {"detail": "not found"})
                else:
                    self.reply(404, {"detail": "not found"})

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


class FakeEngine:
    def __init__(self, hits=None, *, fail=False):
        self.hits = list(hits or [])
        self.fail = fail

    def capabilities(self):
        return EngineCapabilities(version="1.3.2", capabilities={"health": True, "recall": True})

    def recall(self, query, *, scopes, top_k=10):
        if self.fail:
            from adapters.hindsight.protocol import EngineError
            return EngineRecallResult(
                status=EngineStatus.UNAVAILABLE,
                error=EngineError("engine_unavailable", "offline", True),
            )
        return EngineRecallResult(status=EngineStatus.OK, hits=self.hits[:top_k])


def payload(**overrides) -> dict:
    base = {
        "scope": dict(SCOPE),
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for governance.",
        "visibility": "public",
        "source": {"source_id": "src-eval-1", "source_type": "human", "content_hash": HASH},
    }
    base.update(overrides)
    return base


class Harness:
    def __init__(self, home: pathlib.Path) -> None:
        self.home = home
        self.service = MemoryService.open(home)
        self.viewer = Viewer(tenant_id="tenant-eval", can_read_private=True, scopes=None, actor="eval")
        self.count = 0

    def close(self) -> None:
        self.service.close()

    def create(self, **overrides) -> dict:
        self.count += 1
        source = overrides.pop("source", None) or {
            "source_id": f"src-eval-{self.count}", "source_type": "human", "content_hash": HASH,
        }
        result = self.service.create(
            payload(source=source, **overrides), idempotency_key=f"eval-idem-{self.count}",
        )
        if result.status_code not in (200, 201):
            raise AssertionError(result.body)
        return result.body

    def search(self, api: MemoryAPI, query: str, **overrides) -> dict:
        body = {"query": query, "scopes": [dict(SCOPE)]}
        body.update(overrides)
        response = api.handle("POST", "/v1/search", body=body, viewer=self.viewer)
        if response.status_code != 200:
            raise AssertionError(response.body)
        assert validate_document(response.body, get_schema("SEARCH_RESPONSE")) == []
        assert check_search_semantics(response.body) == []
        return response.body


def scenario(name: str, fn) -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix=f"m3-{name}-"))
    try:
        detail = fn(home)
        ok = bool(detail.pop("ok"))
        return {"name": name, "ok": ok, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - evidence records failures
        return {"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(home, ignore_errors=True)


def sc_adapter_protocol(home):
    stub = StubHindsight()
    try:
        engine = HindsightHttpEngine(stub.url)
        caps = engine.capabilities()
        bank = bank_for_scope("tenant-eval", "proj-m3-eval", 1)
        doc_id = document_id_for("mem-eval", 1)
        retained = engine.retain(EngineDocument(
            "mem-eval", 1, "Atlas uses PostgreSQL.",
            {"bank": bank, "document_id": doc_id, "generation": "1", "memory_id": "mem-eval",
             "revision": "1", "content_hash": HASH, "tenant_id": "tenant-eval", "scope_id": "proj-m3-eval"},
        ))
        recalled = engine.recall("PostgreSQL", scopes=[dict(SCOPE)])
        read = engine.read_document_in_bank(bank, doc_id)
        reflect_before = len(stub.calls)
        reflected = engine.reflect("question", scopes=[dict(SCOPE)])
        no_reflect_call = len(stub.calls) == reflect_before
        missing = engine.read_document_in_bank(bank, "missing-doc")
        removed = engine.remove_document_in_bank(bank, doc_id)
        absent = engine.remove_document_in_bank(bank, doc_id)
        enabled = HindsightHttpEngine(stub.url, enable_reflect=True).reflect("question", scopes=[dict(SCOPE)])
        ok = (
            caps.version == "1.3.2" and caps.capabilities["recall"] and not caps.capabilities["reflect"]
            and retained.status == EngineStatus.OK and stub.banks == {bank}
            and recalled.status == EngineStatus.OK and len(recalled.hits) == 1
            and recalled.hits[0].metadata.get("_engine_reranker") == 0.93
            and read.status == EngineStatus.OK and read.document.text == "Atlas uses PostgreSQL."
            and reflected.status == EngineStatus.FAILED and reflected.error.code == "reflect_disabled"
            and no_reflect_call and missing.status == EngineStatus.EMPTY
            and removed.status == EngineStatus.OK and absent.status == EngineStatus.OK
            and enabled.status == EngineStatus.OK
        )
        # Loopback transport hardening: ignore proxy env, reject redirects,
        # fail closed on version mismatch, normalize invalid retain metadata.
        with mock.patch.dict(
            os.environ,
            {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"},
            clear=True,
        ):
            proxy_caps = HindsightHttpEngine(stub.url).capabilities()
        stub.redirect_version = True
        redirect_caps = HindsightHttpEngine(stub.url).capabilities()
        stub.redirect_version = False
        stub.version = "2.0.0"
        version_caps = HindsightHttpEngine(stub.url).capabilities()
        stub.version = "1.3.2"
        bad_meta = HindsightHttpEngine(stub.url).retain(EngineDocument(
            "mem-bad", 1, "bad", {"generation": "not-int"},
        ))
        hardening_ok = (
            proxy_caps.capabilities["recall"]
            and not any(redirect_caps.capabilities.values())
            and "redirect" in redirect_caps.notes
            and not any(version_caps.capabilities.values())
            and bad_meta.status == EngineStatus.FAILED
            and bad_meta.error is not None
            and bad_meta.error.code == "invalid_metadata"
        )
        ok = ok and hardening_ok
        return {
            "ok": ok, "api_version": caps.version, "recall_hits": len(recalled.hits),
            "reflect_disabled": not caps.capabilities["reflect"],
            "delete_404_idempotent": absent.status == EngineStatus.OK,
            "reflect_enabled_explicit": enabled.status == EngineStatus.OK,
            "proxy_env_ignored": proxy_caps.capabilities["recall"],
            "redirect_fail_closed": not any(redirect_caps.capabilities.values()),
            "version_mismatch_fail_closed": not any(version_caps.capabilities.values()),
            "invalid_metadata_normalized": bad_meta.error.code if bad_meta.error else None,
        }
    finally:
        stub.close()


def sc_projection_recovery(home):
    h = Harness(home)
    try:
        clock = [1000.0]
        sync = ProjectionSync(h.service, clock=lambda: clock[0])
        public = h.create(key="project.public", text="Public database note.")
        h.create(key="project.private", text="Private database note.", visibility="private")
        materialized = sync.materialize()
        job = sync.claim(worker_id="w1", target_id="hindsight-primary", generation=1, lease_seconds=10)["jobs"][0]
        lease_rejected = False
        try:
            sync.complete(job["job_id"], worker_id="wrong", lease_id=job["lease_id"],
                          target_id="hindsight-primary", generation=1)
        except ProjectionError as exc:
            lease_rejected = exc.code == "lease_rejected"
        clock[0] += 11.0
        job = sync.claim(worker_id="w2", target_id="hindsight-primary", generation=1, lease_seconds=60)["jobs"][0]
        failed = sync.fail(job["job_id"], worker_id="w2", lease_id=job["lease_id"],
                           target_id="hindsight-primary", generation=1,
                           error_class="engine_timeout", retryable=True, message="stub failure")
        clock[0] += 2.0
        job = sync.claim(worker_id="w2", target_id="hindsight-primary", generation=1, lease_seconds=60)["jobs"][0]
        completed = sync.complete(job["job_id"], worker_id="w2", lease_id=job["lease_id"],
                                  target_id="hindsight-primary", generation=1)
        rebuild = sync.full_rebuild()
        stale = False
        try:
            sync.claim(worker_id="w2", target_id="hindsight-primary", generation=1)
        except ProjectionError as exc:
            stale = exc.code == "stale_epoch"
        new_jobs = sync.claim(worker_id="w2", target_id="hindsight-primary", generation=2)["jobs"]
        by_operation = {job["operation"]: job for job in new_jobs}
        index_job = by_operation.get("index_revision")
        cleanup_job = by_operation.get("delete_document")
        cleanup_completed = sync.complete(
            cleanup_job["job_id"], worker_id="w2", lease_id=cleanup_job["lease_id"],
            target_id="hindsight-primary", generation=2,
        ) if cleanup_job else {}
        pending_map = h.service.db.conn.execute(
            "SELECT status, bank FROM projection_map WHERE memory_id = ?", (public["memory_id"],),
        ).fetchone()
        completed_new = sync.complete(
            index_job["job_id"], worker_id="w2", lease_id=index_job["lease_id"],
            target_id="hindsight-primary", generation=2,
        ) if index_job else {}
        final_map = h.service.db.conn.execute(
            "SELECT status, bank FROM projection_map WHERE memory_id = ?", (public["memory_id"],),
        ).fetchone()
        new_bank = bank_for_scope("tenant-eval", "proj-m3-eval", 2)
        old_bank = bank_for_scope("tenant-eval", "proj-m3-eval", 1)
        ok = (
            materialized["events"] == 2 and materialized["jobs_created"] == 1
            and lease_rejected and job["attempt"] >= 2 and failed["status"] == "pending"
            and completed["status"] == "indexed" and rebuild["generation"] == 2
            and rebuild["cleanup_jobs_created"] == 1
            and stale and len(new_jobs) == 2 and index_job is not None and cleanup_job is not None
            and index_job["bank"] == new_bank and cleanup_job["bank"] == old_bank
            and cleanup_job["metadata"].get("preserve_map") == "1"
            and cleanup_completed.get("status") == "deleted"
            and pending_map is not None and pending_map["status"] == "pending"
            and pending_map["bank"] == new_bank
            and completed_new.get("status") == "indexed"
            and final_map is not None and final_map["status"] == "indexed"
            and final_map["bank"] == new_bank
        )
        return {
            "ok": ok, "jobs_created": materialized["jobs_created"], "private_skipped": materialized["events"] - materialized["jobs_created"] == 1,
            "lease_rejected": lease_rejected, "retry_attempt": job["attempt"],
            "generation": rebuild["generation"], "new_bank": new_bank, "old_bank": old_bank,
            "rebuild_cleanup_jobs": rebuild["cleanup_jobs_created"],
            "cleanup_completed": cleanup_completed.get("status"),
            "new_index_completed": completed_new.get("status"),
            "public_memory": bool(public),
        }
    finally:
        h.close()


def sc_worker_http_roundtrip(home):
    stub = StubHindsight()
    h = Harness(home)
    try:
        tokens = TokenRegistry([TokenEntry(
            token=OWNER_TOKEN, tenant_id="tenant-eval", can_read_private=True, scopes=None, actor="owner",
        )])
        engine = HindsightHttpEngine(stub.url)
        api = MemoryAPI(h.service, tokens, engine=engine, worker_token=WORKER_TOKEN)
        server = MemoryHTTPServer(("127.0.0.1", 0), api, h.service)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host, port = server.server_address[:2]
        try:
            worker = ProjectionWorker(
                api_url=f"http://{host}:{port}", worker_token=WORKER_TOKEN,
                worker_id="eval-worker", generation=1, engine=engine,
                poll_interval=0.01, operation_timeout=1.0,
            )
            created = h.create(key="project.worker", text="Worker database note.")
            indexed = worker.run_once()
            bank = bank_for_scope("tenant-eval", "proj-m3-eval", 1)
            doc_id = document_id_for(created["memory_id"], 1)
            stored = (bank, doc_id) in stub.docs
            h.service.delete(
                created["memory_id"], expected_revision=1, reason="erase",
                idempotency_key="eval-worker-delete",
            )
            deleted = worker.run_once()
            removed = (bank, doc_id) not in stub.docs
            status = api.handle("GET", "/v1/status", viewer=h.viewer).body
            ok = (
                indexed.claimed == 1 and indexed.indexed == 1 and stored
                and deleted.claimed == 1 and deleted.deleted == 1 and removed
                and status["backlog"]["jobs_pending"] == 0
                and status["backlog"]["jobs_deleted"] == 1
            )
            return {
                "ok": ok, "indexed": indexed.indexed, "deleted": deleted.deleted,
                "doc_stored": stored, "doc_removed": removed,
                "jobs_pending": status["backlog"]["jobs_pending"],
                "jobs_deleted": status["backlog"]["jobs_deleted"],
            }
        finally:
            server.shutdown()
            server.server_close()
    finally:
        stub.close()
        h.close()


def sc_hybrid_ranking_degraded(home):
    h = Harness(home)
    try:
        first = h.create(key="project.db.first", text="Database choice is SQLite.")
        second = h.create(key="project.db.second", text="Database choice is PostgreSQL.")
        engine = FakeEngine(hits=[
            EngineRecallHit(second["memory_id"], 1, "Database choice is PostgreSQL.", 1.4,
                            {"_engine_reranker": 0.95, "_engine_final": 1.4}),
            EngineRecallHit("hallucinated-memory", 1, "Not in governance", 0.99, {"_engine_reranker": 0.99}),
        ])
        api = MemoryAPI(h.service, None, engine=engine)
        hybrid = h.search(api, "Database choice", mode="hybrid")
        exact = h.search(api, "project.db.first")
        broken = MemoryAPI(h.service, None, engine=FakeEngine(fail=True))
        degraded = h.search(broken, "Database choice", mode="semantic")
        ok = (
            hybrid["status"] == "ok" and hybrid["retrieval"] == "hybrid"
            and hybrid["items"][0]["memory_id"] == second["memory_id"]
            and all(item["memory_id"] != "hallucinated-memory" for item in hybrid["items"])
            and exact["status"] == "ok" and exact["items"][0]["score"] == 1.0
            and degraded["status"] == "degraded" and degraded["retrieval"] == "lexical"
            and len(degraded["items"]) >= 1
        )
        return {
            "ok": ok, "hybrid_top": hybrid["items"][0]["memory_id"], "exact_score": exact["items"][0]["score"],
            "degraded_status": degraded["status"], "degraded_items": len(degraded["items"]),
            "first_memory": bool(first),
        }
    finally:
        h.close()


def sc_multihop_abstain_privacy_conflict(home):
    h = Harness(home)
    try:
        left = h.create(
            key="project.atlas.db", text="Atlas database uses PostgreSQL.",
            source={"source_id": "src-eval-left", "source_type": "human", "content_hash": HASH},
        )
        right = h.create(
            key="project.postgres.port", text="PostgreSQL listens on port 5432.",
            source={"source_id": "src-eval-right", "source_type": "human", "content_hash": HASH},
        )
        h.create(key="project.u123", text="服务 U123 运行正常。")
        private = h.create(
            key="project.hooks.secret", text="private callback signing key alpha", visibility="private",
        )
        api = MemoryAPI(h.service, None, engine=FakeEngine())
        bridged = h.search(api, "Atlas database port")
        bridge_sources = {entry["source_id"] for entry in bridged["items"][0]["evidence"]} if bridged["items"] else set()
        missing = h.search(api, "Atlas database latency PostgreSQL")
        wrong_id = h.search(api, "服务 U999 状态")
        missing_pred = h.search(api, "服务 U123 延迟")
        hidden = api.handle(
            "POST", "/v1/search", body={"query": "callback signing key", "scopes": [dict(SCOPE)]},
            viewer=Viewer(tenant_id="tenant-eval", can_read_private=False, scopes=None, actor="limited"),
        ).body
        authorized = h.search(api, "callback signing key")
        # Explicit open conflict fixture.
        alt = h.create(key="project.port", text="Port is 8001.")
        conn = h.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO conflicts (conflict_id, tenant_id, scope_id, key, detected_at, status)"
            " VALUES ('cfl-eval', 'tenant-eval', 'proj-m3-eval', 'project.port', '2026-12-14T00:00:00+00:00', 'open')"
        )
        conn.execute(
            "INSERT INTO conflict_claims (conflict_id, memory_id, revision, claim_id, role)"
            " VALUES ('cfl-eval', ?, 1, 'clm-eval', 'candidate')", (alt["memory_id"],)
        )
        conn.execute("COMMIT")
        conflict = h.search(api, "project.port")
        ok = (
            bridged["status"] == "ok" and len(bridged["items"]) == 1
            and bridged["items"][0]["memory_id"] == right["memory_id"]
            and {"src-eval-left", "src-eval-right"} <= bridge_sources
            and missing["status"] == "insufficient_evidence" and missing["items"] == []
            and wrong_id["status"] == "empty" and missing_pred["status"] == "insufficient_evidence"
            and hidden.get("status") == "empty" and authorized["status"] == "ok"
            and authorized["items"][0]["memory_id"] == private["memory_id"]
            and "callback signing key alpha" not in json.dumps(hidden)
            and conflict["status"] == "conflict" and conflict["items"] == []
            and len(conflict["conflicts"][0]["candidates"]) == 1
        )
        return {
            "ok": ok, "bridge_item": bridged["items"][0]["memory_id"] if bridged["items"] else None,
            "bridge_sources": sorted(bridge_sources), "missing_predicate": missing["status"],
            "wrong_identifier": wrong_id["status"], "private_hidden": hidden.get("status"),
            "private_authorized": authorized["status"], "conflict": conflict["status"],
            "left_memory": bool(left),
        }
    finally:
        h.close()


def sc_multihop_bounds_and_evidence(home):
    h = Harness(home)
    try:
        first = h.create(
            key="project.alpha.link", text="Alpha connects to Beta.",
            source={"source_id": "src-eval-a", "source_type": "human", "content_hash": HASH},
        )
        h.create(
            key="project.beta.link", text="Beta feeds Gamma.",
            source={"source_id": "src-eval-b", "source_type": "human", "content_hash": HASH},
        )
        last = h.create(
            key="project.gamma.port", text="Gamma exposes port 9000.",
            source={"source_id": "src-eval-c", "source_type": "human", "content_hash": HASH},
        )
        api = MemoryAPI(h.service, None, engine=FakeEngine())
        two_hop = h.search(api, "Alpha connects port")
        sources = {
            entry["source_id"] for entry in two_hop["items"][0]["evidence"]
        } if two_hop["items"] else set()
        # Four-node chain: the port record is three hops away and must abstain.
        h.create(key="project.omega.link", text="Omega links Sigma.")
        h.create(key="project.sigma.link", text="Sigma feeds Tau.")
        h.create(key="project.tau.link", text="Tau reaches Upsilon.")
        h.create(key="project.upsilon.port", text="Upsilon exposes port 7000.")
        too_far = h.search(api, "Omega links port")
        missing = h.search(api, "Omega links latency")
        ok = (
            two_hop["status"] == "ok" and len(two_hop["items"]) == 1
            and two_hop["items"][0]["memory_id"] == last["memory_id"]
            and sources == {"src-eval-a", "src-eval-b", "src-eval-c"}
            and too_far["status"] == "insufficient_evidence" and too_far["items"] == []
            and missing["status"] == "insufficient_evidence" and missing["items"] == []
        )
        return {
            "ok": ok, "two_hop_status": two_hop["status"],
            "two_hop_item": two_hop["items"][0]["memory_id"] if two_hop["items"] else None,
            "two_hop_sources": sorted(sources),
            "three_hop_status": too_far["status"],
            "missing_predicate_status": missing["status"],
            "first_memory": bool(first),
        }
    finally:
        h.close()


def sc_lexical_degraded_evidence_gates(home):
    h = Harness(home)
    try:
        h.create(
            key="project.atlas.api", text="Atlas api port 8001.",
            source={"source_id": "src-eval-atlas", "source_type": "human", "content_hash": HASH},
        )
        h.create(key="project.orion.value", text="Orion 令牌轮换由 key-rotator 负责。")
        lexical = MemoryAPI(h.service, None, engine=FakeEngine())
        degraded = MemoryAPI(h.service, None, engine=FakeEngine(fail=True))
        wrong_number = h.search(lexical, "atlas api port 9999")
        degraded_number = h.search(degraded, "atlas api port 9999", mode="hybrid")
        unrelated = h.search(lexical, "zeta-service-99 port")
        missing_cn = h.search(degraded, "orion 的值是什么")
        ok = (
            wrong_number["status"] == "empty" and wrong_number["items"] == []
            and degraded_number["status"] == "degraded" and degraded_number["items"] == []
            and "semantic engine unavailable" in degraded_number["reason"]
            and unrelated["status"] == "empty" and unrelated["items"] == []
            and missing_cn["status"] == "insufficient_evidence" and missing_cn["items"] == []
        )
        return {
            "ok": ok, "lexical_numeric_mismatch": wrong_number["status"],
            "degraded_numeric_mismatch": degraded_number["status"],
            "degraded_reason": degraded_number["reason"],
            "unrelated_hard_identifier": unrelated["status"],
            "missing_cjk_predicate": missing_cn["status"],
        }
    finally:
        h.close()


def sc_worker_rebuild_cleanup(home):
    stub = StubHindsight()
    h = Harness(home)
    try:
        tokens = TokenRegistry([TokenEntry(
            token=OWNER_TOKEN, tenant_id="tenant-eval", can_read_private=True, scopes=None, actor="owner",
        )])
        engine = HindsightHttpEngine(stub.url)
        api = MemoryAPI(h.service, tokens, engine=engine, worker_token=WORKER_TOKEN)
        server = MemoryHTTPServer(("127.0.0.1", 0), api, h.service)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        host, port = server.server_address[:2]
        try:
            created = h.create(key="project.rebuild.worker", text="Rebuild worker note.")
            old_bank = bank_for_scope("tenant-eval", "proj-m3-eval", 1)
            doc_id = document_id_for(created["memory_id"], 1)
            worker1 = ProjectionWorker(
                api_url=f"http://{host}:{port}", worker_token=WORKER_TOKEN,
                worker_id="eval-worker-rb1", generation=1, engine=engine,
                poll_interval=0.01, operation_timeout=1.0,
            )
            first = worker1.run_once()
            old_stored = (old_bank, doc_id) in stub.docs
            rebuild = ProjectionSync(h.service).full_rebuild()
            stale = False
            try:
                worker1.claim()
            except Exception as exc:  # noqa: BLE001
                stale = type(exc).__name__ == "StaleEpoch"
            worker2 = ProjectionWorker(
                api_url=f"http://{host}:{port}", worker_token=WORKER_TOKEN,
                worker_id="eval-worker-rb2", generation=2, engine=engine,
                poll_interval=0.01, operation_timeout=1.0,
            )
            second = worker2.run_once()
            new_bank = bank_for_scope("tenant-eval", "proj-m3-eval", 2)
            old_removed = (old_bank, doc_id) not in stub.docs
            new_stored = (new_bank, doc_id) in stub.docs
            pm = h.service.db.conn.execute(
                "SELECT status, bank FROM projection_map WHERE memory_id = ?",
                (created["memory_id"],),
            ).fetchone()
            h.service.delete(
                created["memory_id"], expected_revision=1, reason="erase",
                idempotency_key="eval-worker-rebuild-delete",
            )
            third = worker2.run_once()
            new_removed = (new_bank, doc_id) not in stub.docs
            ok = (
                first.indexed == 1 and old_stored
                and rebuild["generation"] == 2 and rebuild["cleanup_jobs_created"] == 1
                and stale and second.deleted == 1 and second.indexed == 1
                and old_removed and new_stored
                and pm is not None and pm["status"] == "indexed" and pm["bank"] == new_bank
                and third.deleted == 1 and new_removed
            )
            return {
                "ok": ok, "generation": rebuild["generation"],
                "cleanup_jobs": rebuild["cleanup_jobs_created"],
                "old_generation_stale": stale,
                "old_doc_removed": old_removed, "new_doc_indexed": new_stored,
                "revoke_delete_removed": new_removed,
            }
        finally:
            server.shutdown()
            server.server_close()
    finally:
        stub.close()
        h.close()


def sc_status_defaults(home):
    h = Harness(home)
    try:
        api = MemoryAPI(h.service, None, engine=FakeEngine())
        response = api.handle("GET", "/v1/status", viewer=h.viewer)
        caps = response.body["capabilities"]
        ok = (
            response.status_code == 200 and caps["semantic"] and caps["multihop"] and caps["abstain"]
            and not caps["reflect"] and not caps["llm_extraction"] and not caps["private_semantic"]
            and "jobs_pending" in response.body["backlog"]
        )
        return {
            "ok": ok, "capabilities": caps,
            "jobs_pending": response.body["backlog"].get("jobs_pending"),
        }
    finally:
        h.close()


SCENARIOS = (
    ("adapter_protocol", sc_adapter_protocol),
    ("projection_recovery", sc_projection_recovery),
    ("worker_http_roundtrip", sc_worker_http_roundtrip),
    ("worker_rebuild_cleanup", sc_worker_rebuild_cleanup),
    ("hybrid_ranking_degraded", sc_hybrid_ranking_degraded),
    ("multihop_abstain_privacy_conflict", sc_multihop_abstain_privacy_conflict),
    ("multihop_bounds_and_evidence", sc_multihop_bounds_and_evidence),
    ("lexical_degraded_evidence_gates", sc_lexical_degraded_evidence_gates),
    ("status_defaults", sc_status_defaults),
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "acceptance" / "intelligent-memory.json")
    args = parser.parse_args(argv)
    results = [scenario(name, fn) for name, fn in SCENARIOS]
    passed = sum(1 for result in results if result["ok"])
    from tools.m3_dependency_lock import source_lock

    source_files = source_lock()
    source_digest = hashlib.sha256(
        json.dumps(source_files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M3-intelligent-memory",
        "source_lock_sha256": source_digest,
        "source_file_count": len(source_files),
        "m3_acceptance_sha256": hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
        "synthetic_only": True,
        "scenario_count": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "ok": passed == len(results),
        "scenarios": results,
        "notes": [
            "All scenarios use synthetic memories in temporary MEMORY_HOME directories; no BATON data or real credentials are read.",
            "The Hindsight adapter is exercised over loopback HTTP against an in-process stub; the frozen 320-case v4 evaluation uses the isolated official Hindsight 1.3.2 service and is stored in eval/reports/m3-intelligent/v4-eval.json.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "passed": passed, "scenarios": len(results), "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

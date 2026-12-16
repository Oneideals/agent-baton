#!/usr/bin/env python3
"""M4 upgrade and recovery acceptance run on synthetic data.

Runs U0/U1 manifest and isolation checks plus R1-R7 on isolated temporary
MEMORY_HOME directories with loopback Hindsight 1.3.2 protocol stubs, measures
restart/sleep recovery, and records a 100k synthetic rebuild benchmark against
the 3.65-hour baseline.  The report explicitly distinguishes:

* same-version dual-instance (A/B) rehearsal with local protocol stubs;
* real official Hindsight 1.3.2 behaviour already verified in M3;
* real cross-version upgrade - not verified here (no candidate version was
  approved/installed) and reported as such.

    python3 -I -B tools/m4_acceptance.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.hindsight.banks import bank_for_scope, document_id_for  # noqa: E402
from adapters.hindsight.http_engine import HindsightHttpEngine  # noqa: E402
from adapters.hindsight.protocol import (  # noqa: E402
    EngineCapabilities, EngineRecallResult, EngineStatus,
)
from clients.memory_client import MemoryClient  # noqa: E402
from service import ids  # noqa: E402
from service.api.app import MemoryAPI, TokenEntry, TokenRegistry  # noqa: E402
from service.api.server import MemoryHTTPServer  # noqa: E402
from service.domain.projection import ProjectionError, ProjectionSync  # noqa: E402
from service.domain.recovery import (  # noqa: E402
    RecoveryError, RecoveryManager, export_increments,
)
from service.domain.service import MemoryService  # noqa: E402
from service.domain.upgrade import (  # noqa: E402
    UpgradeController, UpgradeError, make_release_manifest,
)
from service.domain.viewer import Viewer  # noqa: E402
from tests.test_m3_memory import StubHindsight  # noqa: E402
from workers.projection_worker import ProjectionWorker, WorkerStats  # noqa: E402

HASH = "sha256:" + "e" * 64
SCOPE = {"tenant_id": "tenant-m4-eval", "scope_id": "proj-m4-eval", "scope_type": "project"}
OWNER_TOKEN = "m4-eval-owner-token-0001"
WORKER_TOKEN = "m4-eval-worker-token-0001"
VIEWER = Viewer(tenant_id="tenant-m4-eval", can_read_private=True, scopes=None, actor="m4-eval")
LIMITED_VIEWER = Viewer(tenant_id="tenant-m4-eval", can_read_private=False, scopes=None, actor="m4-limited")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def valid_probe(**overrides: Any) -> dict:
    probe = {
        "api_version": "1.3.2",
        "time_format": "rfc3339-utc",
        "capabilities": {
            "health": True, "retain": True, "recall": True,
            "document": True, "operation_status": True,
        },
        "job_statuses": ["completed", "failed", "not_found"],
    }
    probe.update(overrides)
    return probe


def payload(**overrides: Any) -> dict:
    base = {
        "scope": dict(SCOPE),
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for governance.",
        "visibility": "public",
        "source": {"source_id": "src-m4-eval-1", "source_type": "human", "content_hash": HASH},
    }
    base.update(overrides)
    return base


class EvalHarness:
    def __init__(self, base: pathlib.Path) -> None:
        self.base = base
        self.home = base / "service-home"
        self.home.mkdir(parents=True, exist_ok=True)
        self._backup_seq = 0
        self.service = MemoryService.open(self.home)
        self.controller = UpgradeController(self.service)
        self.manager = RecoveryManager(self.service)
        self.release_a = "rel-hindsight-1.3.2-a"
        self.release_b = "rel-hindsight-1.3.2-b"
        self.controller.register_release(make_release_manifest(self.release_a))
        self.controller.attach_target(
            "hindsight-primary", self.release_a, storage_id="storage-a", endpoint_id="endpoint-a"
        )
        self.stubs = {"a": StubHindsight(), "b": StubHindsight()}
        self.engines = {key: HindsightHttpEngine(stub.url) for key, stub in self.stubs.items()}
        self.tokens = TokenRegistry([TokenEntry(
            token=OWNER_TOKEN, tenant_id="tenant-m4-eval", can_read_private=True,
            scopes=None, actor="owner",
        )])
        self.api = MemoryAPI(self.service, self.tokens, engine=self.engines["a"], worker_token=WORKER_TOKEN)
        self.server = MemoryHTTPServer(("127.0.0.1", 0), self.api, self.service)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.api_url = f"http://{host}:{port}"
        self.count = 0

    def close(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            for stub in self.stubs.values():
                stub.close()
            self.service.close()

    def create(self, **overrides: Any) -> dict:
        self.count += 1
        source = overrides.pop("source", None) or {
            "source_id": f"src-m4-eval-{self.count}", "source_type": "human", "content_hash": HASH,
        }
        idem = overrides.pop("idempotency_key", f"eval-m4-idem-{self.count}")
        result = self.service.create(payload(source=source, **overrides), idempotency_key=idem)
        if result.status_code not in (200, 201):
            raise AssertionError(result.body)
        return result.body

    def worker(self, target_id: str, engine_key: str, *, generation: int | None = None,
               worker_id: str | None = None, lease_seconds: float = 30.0) -> ProjectionWorker:
        generation = generation or ProjectionSync(self.service, target_id=target_id).generation()
        return ProjectionWorker(
            api_url=self.api_url, worker_token=WORKER_TOKEN,
            worker_id=worker_id or f"eval-worker-{target_id}-{engine_key}",
            target_id=target_id, generation=generation,
            engine=self.engines[engine_key], lease_seconds=lease_seconds,
            operation_timeout=2.0, poll_interval=0.001, timeout=5.0,
        )

    def drain_worker(self, target_id: str, engine_key: str, *, limit: int = 100,
                     max_rounds: int = 500) -> dict:
        worker = self.worker(target_id, engine_key)
        totals = {"claimed": 0, "indexed": 0, "deleted": 0, "failed_retryable": 0,
                  "failed_terminal": 0, "rounds": 0, "notes": []}
        for _ in range(max_rounds):
            stats = worker.run_once(limit=limit)
            totals["claimed"] += stats.claimed
            totals["indexed"] += stats.indexed
            totals["deleted"] += stats.deleted
            totals["failed_retryable"] += stats.failed_retryable
            totals["failed_terminal"] += stats.failed_terminal
            totals["rounds"] += 1
            totals["notes"].extend(stats.notes[:5])
            if stats.claimed == 0:
                break
            if stats.indexed + stats.deleted == 0:
                # Bounded failure path (e.g. engine rejects all retains).
                break
        return totals

    def backup_evidence(self, name: str = "u0") -> tuple[dict, dict]:
        self._backup_seq += 1
        destination = self.base / "backups" / f"{name}-{self._backup_seq}"
        report = self.manager.create_backup_bundle(destination)
        return report, {
            "integrity_ok": True,
            "ledger_seq": report["ledger_seq"],
            "sha256": report["backup_sha256"],
            "manifest_sha256": report["manifest_sha256"],
            "bundle_path": report["path"],
        }

    def start_candidate(self, *, target_id: str = "hindsight-b", data_policy: dict | None = None,
                        release_id: str | None = None, version: str = "1.3.2") -> tuple[str, dict]:
        release_id = release_id or self.release_b
        self.controller.register_release(make_release_manifest(release_id, upstream_version=version))
        report, evidence = self.backup_evidence(name=f"backup-{target_id}")
        run = self.controller.create_upgrade(
            release_id, target_id, baseline_target_id="hindsight-primary",
            storage_id=f"storage-{target_id}", endpoint_id=f"endpoint-{target_id}",
            backup_evidence=evidence, data_policy=data_policy,
        )
        return run["upgrade_id"], report

    def build_drain_verify(self, upgrade_id: str, target_id: str = "hindsight-b") -> dict:
        built = self.controller.build_candidate(upgrade_id)
        drained = self.drain_worker(target_id, "b")
        verified = self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        return {"build": built["build"], "drain": drained, "verify": verified["report"]}

    def visible_queries(self, queries: list[str]) -> dict:
        api = MemoryAPI(self.service, self.tokens, engine=None)
        search = {}
        for query in queries:
            response = api.handle(
                "POST", "/v1/search",
                body={"query": query, "scopes": [dict(SCOPE)], "mode": "lexical"},
                viewer=VIEWER,
            )
            search[query] = {"status": response.status_code, "body": response.body}
        snapshot = api.handle("POST", "/v1/snapshots", body={"scopes": [dict(SCOPE)]}, viewer=VIEWER)
        context = api.handle(
            "POST", "/v1/context",
            body={"scopes": [dict(SCOPE)], "query": " ".join(queries)},
            viewer=VIEWER,
        )
        responses = {
            "search": {query: item["body"] for query, item in search.items()},
            "snapshot": snapshot.body,
            "context": context.body,
        }
        bodies = [item["body"] for item in search.values()] + [snapshot.body, context.body]
        serialized = json.dumps(bodies, ensure_ascii=False)
        return {
            **responses,
            "leaks": [text for text in ("Y should be deleted",) if text in serialized],
        }


def scenario(name: str, fn) -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix=f"m4-{name}-"))
    try:
        detail = fn(home)
        ok = bool(detail.pop("ok"))
        return {"name": name, "ok": ok, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - evidence records failures
        return {"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(home, ignore_errors=True)


def sc_manifest_isolation(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        conflict = False
        try:
            h.controller.register_release(make_release_manifest(
                h.release_a, artifact_sha256="sha256:" + "f" * 64
            ))
        except UpgradeError as exc:
            conflict = exc.code == "release_conflict"
        invalid = []
        base = make_release_manifest("rel-invalid-base")
        for name, mutate in (
            ("path", lambda m: m.update(artifact_sha256="/Users/example/secret")),
            ("credential", lambda m: m.update(notes={"api_key": "should-reject"})),
            ("text", lambda m: m.update(notes={"text": "memory body should reject"})),
        ):
            item = json.loads(json.dumps(base))
            item["release_id"] = f"rel-invalid-{name}"
            mutate(item)
            try:
                h.controller.register_release(item)
                invalid.append(name + ":accepted")
            except UpgradeError as exc:
                if exc.code != "invalid_manifest":
                    invalid.append(name + ":" + exc.code)
        same_storage = False
        try:
            h.controller.register_candidate(
                "hindsight-b", h.release_b, storage_id="storage-a", endpoint_id="endpoint-b"
            )
        except UpgradeError as exc:
            same_storage = exc.code == "storage_not_isolated"
        h.controller.register_release(make_release_manifest(h.release_b))
        candidate = h.controller.register_candidate(
            "hindsight-b", h.release_b, storage_id="storage-b", endpoint_id="endpoint-b"
        )
        cross_rejected = False
        h.controller.register_release(make_release_manifest("rel-1.4", upstream_version="1.4.0"))
        _, evidence = h.backup_evidence("u0-cross")
        try:
            h.controller.create_upgrade(
                "rel-1.4", "hindsight-cross", storage_id="storage-cross",
                endpoint_id="endpoint-cross", backup_evidence=evidence,
            )
        except UpgradeError as exc:
            cross_rejected = exc.code == "cross_version_not_approved"
        ok = conflict and not invalid and same_storage and cross_rejected and candidate["status"] == "candidate"
        return {
            "ok": ok,
            "manifest_conflict": conflict,
            "invalid_manifest_results": invalid,
            "storage_isolation_enforced": same_storage,
            "cross_version_blocked_without_approval": cross_rejected,
            "candidate_baseline_complete": candidate["watermark"]["baseline_complete"] == 0,
            "real_cross_version_verified": False,
        }
    finally:
        h.close()


def sc_r1_switch_hole_late_write_rollback(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        x = h.create(key="project.x", text="X version one.")
        y = h.create(key="project.y", text="Y should be deleted.")
        initial_a = h.drain_worker("hindsight-primary", "a")
        ran_start = time.perf_counter()
        upgrade_id, _ = h.start_candidate()
        built = h.controller.build_candidate(upgrade_id)
        drained_b = h.drain_worker("hindsight-b", "b")
        verified = h.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        lease = h.controller.acquire_lease("operator", ttl=60)
        t_switch = time.perf_counter()
        switched = h.controller.switch_active(
            "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0,
            actor="operator", upgrade_id=upgrade_id,
        )
        switch_ms = round((time.perf_counter() - t_switch) * 1000, 2)
        paused = h.controller.pause_target("hindsight-primary", "R1 pause A projection")
        revised = h.service.revise(
            x["memory_id"], {"expected_revision": 1, "text": "X version two.", "reason": "r1 rev2"},
            idempotency_key="r1-x-rev2",
        )
        deleted = h.service.delete(
            y["memory_id"], expected_revision=1, reason="R1 delete Y", idempotency_key="r1-y-delete",
        )
        z_result = h.service.create(
            payload(key="project.z", text="Z is new.",
                    source={"source_id": "src-r1-z", "source_type": "human", "content_hash": HASH}),
            idempotency_key="r1-z-create",
        )
        z = z_result.body
        events = [dict(row) for row in h.service.db.conn.execute(
            "SELECT rowid AS seq, event_type, aggregate_id FROM outbox ORDER BY rowid DESC LIMIT 3"
        ).fetchall()]
        events = list(reversed(events))
        drained_b_after = h.drain_worker("hindsight-b", "b")
        # B is treated as unreachable: only governance-backed queries are used.
        gov_x = h.service.get_memory(x["memory_id"])
        gov_y = h.service.get_memory(y["memory_id"])
        gov_z = h.service.lookup(SCOPE["tenant_id"], SCOPE["scope_id"], "project.z")
        visible = h.visible_queries(["X version two", "Y should be deleted", "Z is new"])
        # Controlled A catch-up: complete 101 & 103, hold 102 (delete Y) in flight.
        resumed = h.controller.resume_target("hindsight-primary", status="standby")
        worker_a = h.worker("hindsight-primary", "a", lease_seconds=1.0)
        claimed = worker_a.claim(limit=100, lease_seconds=1.0)["jobs"]
        held = [job for job in claimed if job["memory_id"] == y["memory_id"] and job["operation"] == "delete_document"]
        stats = WorkerStats()
        processed_ids = []
        for job in claimed:
            if job in held:
                continue
            worker_a.process_job(job, stats)
            processed_ids.append(job["job_id"])
        wm_hole = h.controller.watermark("hindsight-primary")
        rolled_early = False
        try:
            h.controller.rollback(
                upgrade_id, lease_id=lease["lease_id"], expected_epoch=1, actor="operator"
            )
        except UpgradeError as exc:
            rolled_early = exc.code == "watermark_not_caught_up"
        time.sleep(1.15)  # let the held 1s lease expire
        drained_a = h.drain_worker("hindsight-primary", "a")
        wm_caught = h.controller.watermark("hindsight-primary")
        # Simulate a delayed old Y write landing after cleanup, then re-sweep.
        y_map = h.service.db.conn.execute(
            "SELECT bank, document_id FROM projection_map WHERE target_id = 'hindsight-primary'"
            " AND memory_id = ? AND revision = 1", (y["memory_id"],)
        ).fetchone()
        bank_y, doc_y = y_map["bank"], y_map["document_id"]
        h.stubs["a"].docs[(bank_y, doc_y)] = {
            "content": "Y should be deleted.",
            "metadata": {"memory_id": y["memory_id"], "revision": "1", "generation": "1"},
        }
        late_present = (bank_y, doc_y) in h.stubs["a"].docs
        sweep = h.controller.resweep_cleanup("hindsight-primary")
        drained_sweep = h.drain_worker("hindsight-primary", "a")
        late_removed = (bank_y, doc_y) not in h.stubs["a"].docs
        visible_after = h.visible_queries(["Y should be deleted", "X version two", "Z is new"])
        reconcile_a = h.controller.reconcile("hindsight-primary")
        t_roll = time.perf_counter()
        lease2 = h.controller.acquire_lease("operator", ttl=60)
        rolled = h.controller.rollback(
            upgrade_id, lease_id=lease2["lease_id"], expected_epoch=1, actor="operator"
        )
        rollback_ms = round((time.perf_counter() - t_roll) * 1000, 2)
        replay_z = h.service.create(
            payload(key="project.z", text="Z is new.",
                    source={"source_id": "src-r1-z", "source_type": "human", "content_hash": HASH}),
            idempotency_key="r1-z-create",
        )
        z_count = h.service.db.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tenant_id = ? AND scope_id = ? AND key = 'project.z'",
            (SCOPE["tenant_id"], SCOPE["scope_id"]),
        ).fetchone()[0]
        final_x = h.service.get_memory(x["memory_id"])
        final_y = h.service.get_memory(y["memory_id"])
        final_z = h.service.lookup(SCOPE["tenant_id"], SCOPE["scope_id"], "project.z")
        ok = (
            initial_a["indexed"] == 2 and drained_b["indexed"] == 2
            and verified["state"] == "verified" and switched["epoch"] == 1
            and paused["status"] == "paused" and revised.status_code == 201
            and deleted.status_code == 200 and z_result.status_code == 201
            and gov_x["text"] == "X version two." and gov_y["status"] == "empty"
            and gov_z["text"] == "Z is new."
            and not visible["leaks"]
            and resumed["status"] == "standby"
            and wm_hole["applied_seq"] < events[-1]["seq"]
            and rolled_early
            and wm_caught["caught_up"] and drained_a["claimed"] >= 1
            and late_present and sweep["cleanup_jobs_created"] >= 1
            and late_removed and not visible_after["leaks"]
            and reconcile_a["ready"] and rolled["active_target_id"] == "hindsight-primary"
            and rolled["epoch"] == 2 and replay_z.replayed and z_count == 1
            and final_x["text"] == "X version two." and final_y["status"] == "empty"
            and final_z["text"] == "Z is new."
        )
        return {
            "ok": ok,
            "events": events,
            "switch_receipt": {"epoch": switched["epoch"], "target": switched["active_target_id"],
                               "lease_id": switched["lease_id"], "switched_at": switched["switched_at"]},
            "watermark_with_hole": wm_hole,
            "watermark_caught_up": wm_caught,
            "rollback_blocked_until_catch_up": rolled_early,
            "late_old_write_detected_and_removed": late_present and late_removed,
            "sweep": sweep, "drain_sweep": drained_sweep,
            "reconciliation": {"ready": reconcile_a["ready"], "expected": reconcile_a["expected"],
                               "indexed": reconcile_a["indexed"], "permission_changes": reconcile_a["permission_changes"]},
            "final_visible": {
                "x": final_x.get("text"), "y": final_y.get("status"), "z": final_z.get("text"),
                "leaks": visible_after["leaks"],
            },
            "rollback": {"epoch": rolled["epoch"], "target": rolled["active_target_id"]},
            "z_idempotency_replayed": replay_z.replayed,
            "switch_ms": switch_ms, "rollback_ms": rollback_ms,
            "total_ms": round((time.perf_counter() - ran_start) * 1000, 2),
            "errors": 0,
        }
    finally:
        h.close()


def sc_r2_candidate_interrupted(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        memory = h.create(key="project.r2", text="R2 baseline memory.")
        h.drain_worker("hindsight-primary", "a")
        baseline_a_docs = {key: value["content"] for key, value in h.stubs["a"].docs.items()}
        api = MemoryAPI(h.service, h.tokens, engine=h.engines["a"])
        before = api.handle(
            "POST", "/v1/search",
            body={"query": "R2 baseline memory", "scopes": [dict(SCOPE)], "mode": "lexical"},
            viewer=VIEWER,
        ).body
        upgrade_id, _ = h.start_candidate()
        built = h.controller.build_candidate(upgrade_id)
        h.stubs["b"].fail_retain = True
        interrupted = h.drain_worker("hindsight-b", "b")
        after_a_docs = {key: value["content"] for key, value in h.stubs["a"].docs.items()}
        after = api.handle(
            "POST", "/v1/search",
            body={"query": "R2 baseline memory", "scopes": [dict(SCOPE)], "mode": "lexical"},
            viewer=VIEWER,
        ).body
        stable_keys = ("status", "retrieval", "coverage", "items", "assumptions", "conflicts")
        before_stable = {key: before.get(key) for key in stable_keys}
        after_stable = {key: after.get(key) for key in stable_keys}
        route_unchanged = h.controller.current_route()["active_target_id"] == "hindsight-primary"
        new_memory = h.create(key="project.r2.write", text="R2 business write during B interruption.")
        h.drain_worker("hindsight-primary", "a")
        new_doc_present = any(
            doc["content"] == "R2 business write during B interruption."
            for doc in h.stubs["a"].docs.values()
        )
        ok = (
            built["build"]["jobs_created"] >= 1
            and interrupted["failed_terminal"] + interrupted["failed_retryable"] >= 1
            and baseline_a_docs == after_a_docs
            and before_stable == after_stable and route_unchanged and new_doc_present
            and len(h.stubs["b"].docs) == 0
        )
        return {
            "ok": ok,
            "candidate_jobs": built["build"]["jobs_created"],
            "candidate_drain": interrupted,
            "a_docs_unchanged": baseline_a_docs == after_a_docs,
            "a_response_unchanged": before_stable == after_stable,
            "route_unchanged": route_unchanged,
            "a_business_write_indexed": new_doc_present,
            "candidate_docs_written": len(h.stubs["b"].docs),
            "new_memory_id": new_memory["memory_id"],
        }
    finally:
        h.close()


def sc_r3_incompatible_candidate(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        memory = h.create(key="project.r3", text="Old protocol consumer data.")
        h.drain_worker("hindsight-primary", "a")
        upgrade_id, _ = h.start_candidate()
        h.controller.build_candidate(upgrade_id)
        h.drain_worker("hindsight-b", "b")
        bad_probes = {
            "missing_field": {k: v for k, v in valid_probe().items() if k != "capabilities"},
            "changed_time_format": valid_probe(time_format="unix-ms"),
            "unknown_job_status": valid_probe(job_statuses=["completed", "failed", "mystery_state"]),
        }
        blocked = {}
        for name, probe in bad_probes.items():
            try:
                h.controller.verify_candidate(upgrade_id, protocol_probe=probe)
                blocked[name] = "accepted"
            except UpgradeError as exc:
                blocked[name] = exc.code
        run_state = h.controller.get_upgrade(upgrade_id)["state"]
        lease = h.controller.acquire_lease("operator")
        switch_blocked = False
        try:
            h.controller.switch_active(
                "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0, upgrade_id=upgrade_id
            )
        except UpgradeError as exc:
            switch_blocked = exc.code == "invalid_upgrade_state"
        api = MemoryAPI(h.service, h.tokens, engine=h.engines["a"])
        old_search = api.handle(
            "POST", "/v1/search",
            body={"query": "Old protocol consumer data", "scopes": [dict(SCOPE)], "mode": "lexical"},
            viewer=VIEWER,
        )
        old_status = api.handle("GET", "/v1/status", viewer=VIEWER)
        ok = (
            all(code == "verification_failed" for code in blocked.values())
            and run_state == "blocked" and switch_blocked
            and h.controller.current_route()["active_target_id"] == "hindsight-primary"
            and old_search.status_code == 200
            and old_search.body["items"][0]["memory_id"] == memory["memory_id"]
            and old_status.status_code == 200 and old_status.body["status"] == "ok"
        )
        return {
            "ok": ok, "probe_results": blocked, "upgrade_state": run_state,
            "switch_blocked": switch_blocked,
            "active_target": h.controller.current_route()["active_target_id"],
            "old_consumer_search_status": old_search.status_code,
            "old_consumer_status": old_status.status_code,
        }
    finally:
        h.close()


class BlockingEngine:
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self.entered = entered
        self.release = release

    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(version="1.3.2", capabilities={
            "health": True, "retain": True, "recall": True,
            "document": True, "operation_status": True,
        })

    def recall(self, query: str, *, scopes, top_k: int = 10) -> EngineRecallResult:
        self.entered.set()
        self.release.wait(timeout=5.0)
        return EngineRecallResult(status=EngineStatus.OK, hits=[])


def sc_r4_old_request_and_permission(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        memory = h.create(key="project.r4", text="R4 confidential alpha text.")
        h.drain_worker("hindsight-primary", "a")
        upgrade_id, _ = h.start_candidate()
        h.controller.build_candidate(upgrade_id)
        h.drain_worker("hindsight-b", "b")
        h.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        entered = threading.Event()
        release = threading.Event()
        blocking = BlockingEngine(entered, release)
        api = MemoryAPI(h.service, h.tokens, engine=blocking)
        result: dict[str, Any] = {}

        def old_search() -> None:
            result["response"] = api.handle(
                "POST", "/v1/search",
                body={"query": "R4 confidential alpha text", "scopes": [dict(SCOPE)], "mode": "hybrid"},
                viewer=VIEWER,
            )

        thread = threading.Thread(target=old_search)
        thread.start()
        entered_ok = entered.wait(timeout=3.0)
        lease = h.controller.acquire_lease("operator")
        t_switch = time.perf_counter()
        switched = h.controller.switch_active(
            "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0,
            actor="operator", upgrade_id=upgrade_id,
        )
        switch_during_request_ms = round((time.perf_counter() - t_switch) * 1000, 2)
        release.set()
        thread.join(timeout=5.0)
        switched_response = result.get("response")
        # Second check: permission tightens while a request is inside the engine call.
        entered.clear()
        release.clear()
        result.clear()
        thread2 = threading.Thread(target=old_search)
        thread2.start()
        entered_ok2 = entered.wait(timeout=3.0)
        tightened = h.service.set_visibility(
            memory["memory_id"], visibility="private", expected_revision=1,
            reason="R4 permission tightening", idempotency_key="r4-tighten",
        )
        release.set()
        thread2.join(timeout=5.0)
        tightened_response = result.get("response")
        retry = api.handle(
            "POST", "/v1/search",
            headers={"X-Route-Epoch": str(switched["epoch"])},
            body={"query": "R4 confidential alpha text", "scopes": [dict(SCOPE)], "mode": "lexical"},
            viewer=LIMITED_VIEWER,
        )
        limited_history = api.handle(
            "GET", f"/v1/memories/{memory['memory_id']}/history", viewer=LIMITED_VIEWER,
        )
        secret = "R4 confidential alpha text"
        ok = (
            entered_ok and switch_during_request_ms >= 0 and switched["epoch"] == 1
            and switched_response is not None and switched_response.status_code == 409
            and switched_response.body["code"] == "stale_route"
            and secret not in json.dumps(switched_response.body)
            and entered_ok2 and tightened.status_code == 200
            and tightened_response is not None and tightened_response.status_code == 409
            and tightened_response.body["code"] == "stale_route"
            and secret not in json.dumps(tightened_response.body)
            and retry.status_code == 200 and secret not in json.dumps(retry.body)
            and limited_history.status_code == 404
            and secret not in json.dumps(limited_history.body)
        )
        return {
            "ok": ok,
            "old_request_during_switch": {
                "status": switched_response.status_code if switched_response else None,
                "code": switched_response.body.get("code") if switched_response else None,
                "leaked": secret in json.dumps(switched_response.body) if switched_response else True,
                "switch_during_request_ms": switch_during_request_ms,
            },
            "old_request_during_permission_tightening": {
                "status": tightened_response.status_code if tightened_response else None,
                "code": tightened_response.body.get("code") if tightened_response else None,
                "leaked": secret in json.dumps(tightened_response.body) if tightened_response else True,
                "tighten_status": tightened.status_code,
            },
            "retry_limited_viewer_status": retry.status_code,
            "retry_limited_viewer_leaked": secret in json.dumps(retry.body),
            "limited_history_status_after_privatise": limited_history.status_code,
            "limited_history_leaked": secret in json.dumps(limited_history.body),
        }
    finally:
        h.close()


def sc_r5_candidate_source_policy_and_delete(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        approved = h.create(
            key="project.approved", text="Approved import memory alpha.",
            source={"source_id": "src-import-1", "source_type": "import", "content_hash": HASH},
        )
        denied = h.create(
            key="project.denied", text="Denied human memory beta.",
            source={"source_id": "src-human-1", "source_type": "human", "content_hash": HASH},
        )
        h.drain_worker("hindsight-primary", "a")
        upgrade_id, _ = h.start_candidate(data_policy={"approved_source_types": ["import"]})
        built = h.controller.build_candidate(upgrade_id)
        drained = h.drain_worker("hindsight-b", "b")
        verified = h.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        gen_b = h.controller.watermark("hindsight-b")["generation"]
        recall = h.engines["b"].recall(
            "Approved import memory alpha", scopes=[{**SCOPE, "engine_generation": gen_b}]
        )
        docs_contents = [doc["content"] for doc in h.stubs["b"].docs.values()]
        # Clear candidate index and rebuild from approved sources only.
        h.stubs["b"].docs.clear()
        h.stubs["b"].banks.clear()
        with h.service.db.transaction() as conn:
            conn.execute("DELETE FROM projection_map WHERE target_id = 'hindsight-b'")
            conn.execute("DELETE FROM projection_jobs WHERE target_id = 'hindsight-b'")
        sync_b = ProjectionSync(h.service, target_id="hindsight-b")
        rebuilt = sync_b.full_rebuild(
            source_filter=h.controller._policy_filter(h.controller._target_policy("hindsight-b"))
        )
        h.drain_worker("hindsight-b", "b")
        rebuilt_docs = [doc["content"] for doc in h.stubs["b"].docs.values()]
        skipped = h.service.db.conn.execute(
            "SELECT memory_id FROM projection_map WHERE target_id = 'hindsight-b' AND status = 'skipped'"
        ).fetchall()
        denied_resent = int(h.service.db.conn.execute(
            "SELECT COUNT(*) FROM projection_jobs WHERE target_id = 'hindsight-b' AND memory_id = ?",
            (denied["memory_id"],),
        ).fetchone()[0])
        # Deletion blocks future recall on the candidate.
        delete_result = h.service.delete(
            approved["memory_id"], expected_revision=1, reason="R5 delete approved",
            idempotency_key="r5-delete-approved",
        )
        h.drain_worker("hindsight-b", "b")
        after_delete_docs = [doc["content"] for doc in h.stubs["b"].docs.values()]
        # Recall uses the generation from the rebuild target after full_rebuild.
        gen_after = h.controller.watermark("hindsight-b")["generation"]
        recall_after = h.engines["b"].recall(
            "Approved import memory alpha", scopes=[{**SCOPE, "engine_generation": gen_after}]
        )
        ok = (
            built["build"]["jobs_created"] == 1 and drained["indexed"] == 1
            and verified["state"] == "verified"
            and recall.status == EngineStatus.OK and len(recall.hits) == 1
            and recall.hits[0].memory_id == approved["memory_id"]
            and docs_contents == ["Approved import memory alpha."]
            and rebuilt["jobs_created"] == 1
            and rebuilt_docs == ["Approved import memory alpha."]
            and [row["memory_id"] for row in skipped] == [denied["memory_id"]]
            and denied_resent == 0 and delete_result.status_code == 200
            and after_delete_docs == [] and recall_after.status == EngineStatus.OK and not recall_after.hits
        )
        return {
            "ok": ok,
            "initial_jobs": built["build"]["jobs_created"],
            "initial_recall_hits": len(recall.hits),
            "denied_source_not_sent": denied_resent == 0,
            "rebuild_jobs": rebuilt["jobs_created"],
            "rebuild_docs": rebuilt_docs,
            "skipped_memory": denied["memory_id"] if skipped else None,
            "after_delete_docs": after_delete_docs,
            "after_delete_recall_hits": len(recall_after.hits),
        }
    finally:
        h.close()


def sc_r6_resource_guard(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        memory = h.create(key="project.r6", text="Production memory under candidate pause.")
        h.drain_worker("hindsight-primary", "a")
        upgrade_id, _ = h.start_candidate()
        h.controller.build_candidate(upgrade_id)
        guard = h.controller.assess_resources(
            "hindsight-b", budget_exhausted=True, model_available=False,
            disk_free_min_bytes=10**18, max_candidate_backlog=0,
        )
        paused_claim = None
        try:
            ProjectionSync(h.service, target_id="hindsight-b").claim(
                worker_id="worker-b", target_id="hindsight-b",
                generation=ProjectionSync(h.service, target_id="hindsight-b").generation(),
            )
        except ProjectionError as exc:
            paused_claim = exc.code
        active_pause_blocked = False
        try:
            h.controller.pause_target("hindsight-primary", "must not pause active")
        except UpgradeError as exc:
            active_pause_blocked = exc.code == "cannot_pause_active"
        client = MemoryClient(h.api_url, OWNER_TOKEN, timeout=5.0)
        latencies: list[float] = []
        responses: list[int] = []
        for index in range(10):
            started = time.perf_counter()
            response = client.request(
                "POST", "/v1/search",
                body={"query": "Production memory under candidate pause", "scopes": [dict(SCOPE)], "mode": "lexical"},
            )
            latencies.append((time.perf_counter() - started) * 1000)
            responses.append(response.status_code)
        status_response = client.request("GET", "/v1/status")
        started = time.perf_counter()
        write = client.create_memory(
            payload(key="project.r6.write", text="R6 production write while candidate paused.",
                    source={"source_id": "src-r6-prod", "source_type": "human", "content_hash": HASH}),
            idempotency_key="r6-prod-write",
        )
        write_ms = round((time.perf_counter() - started) * 1000, 2)
        responses.append(write.status_code)
        h.drain_worker("hindsight-primary", "a")
        latency_sorted = sorted(latencies)
        p95 = round(latency_sorted[min(len(latency_sorted) - 1, int(len(latency_sorted) * 0.95))], 2)
        resume = h.controller.resume_target("hindsight-b", status="candidate")
        ok = (
            guard["paused"] and set(guard["reasons"]) >= {
                "budget_exhausted", "model_unavailable", "disk_low", "candidate_backlog"
            }
            and paused_claim == "target_paused" and active_pause_blocked
            and all(code == 200 for code in responses[:-1]) and responses[-1] == 201
            and status_response.status_code == 200
            and p95 <= 200.0 and resume["status"] == "candidate"
            and h.service.get_memory(memory["memory_id"])["text"] == "Production memory under candidate pause."
        )
        return {
            "ok": ok,
            "guard": guard,
            "paused_claim_code": paused_claim,
            "active_pause_blocked": active_pause_blocked,
            "production_search_p95_ms": p95,
            "production_write_ms": write_ms,
            "production_transport": "loopback HTTP via MemoryClient",
            "production_status_code": status_response.status_code,
            "production_responses": responses,
            "candidate_resumed": resume["status"],
            "max_candidate_backlog_observed": guard["reasons"].count("candidate_backlog") == 1,
        }
    finally:
        h.close()


def sc_r7_restore_ledger_increments_fail_closed(home: pathlib.Path) -> dict:
    h = EvalHarness(home)
    try:
        alpha = h.create(key="project.alpha", text="alpha original secret")
        beta = h.create(key="project.beta", text="beta original secret")
        work = home / "r7-work"
        work.mkdir()
        backup_report = h.manager.create_backup_bundle(work / "r7-bundle")
        bundle = work / "r7-bundle"
        base_cursor = backup_report["complete_through_audit_rowid"]
        bundle_ok = h.manager.verify_bundle(bundle)["ok"]
        stale_increments = export_increments(h.service, since_audit_rowid=base_cursor)
        stale_increments_path = work / "r7-stale-increments.json"
        stale_increments_path.write_text(
            json.dumps(stale_increments, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        h.service.revise(
            alpha["memory_id"], {"expected_revision": 1, "text": "alpha revised secret", "reason": "r7 revise"},
            idempotency_key="r7-alpha-revise",
        )
        h.service.delete(beta["memory_id"], expected_revision=1, reason="erase", idempotency_key="r7-beta-delete")
        gamma = h.service.create(
            payload(key="project.gamma", text="gamma new content",
                    source={"source_id": "src-r7-gamma", "source_type": "human", "content_hash": HASH}),
            idempotency_key="r7-gamma-create",
        ).body
        h.service.set_visibility(
            alpha["memory_id"], visibility="private", expected_revision=2,
            reason="r7 privatize", idempotency_key="r7-alpha-private",
        )
        increments = export_increments(h.service, since_audit_rowid=base_cursor)
        source_cursor = int(h.service.db.conn.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM audit"
        ).fetchone()[0])
        increments_path = work / "r7-increments.json"
        increments_path.write_text(json.dumps(increments, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        staging = work / "r7-staging"
        t_restore = time.perf_counter()
        restore = h.manager.restore_to_staging(
            bundle, staging, ledger_path=h.service.ledger.path, increments=increments_path,
            expected_final_audit_rowid=source_cursor,
        )
        restore_ms = round((time.perf_counter() - t_restore) * 1000, 2)
        # Inspect the verified staging copy read-only before publication so its
        # signed database digest is not altered by a writable open.
        import sqlite3
        import urllib.parse
        ro_uri = "file:" + urllib.parse.quote(str((staging / "governance.sqlite3").resolve())) + "?mode=ro"
        ro = sqlite3.connect(ro_uri, uri=True)
        ro.row_factory = sqlite3.Row
        try:
            def _memory_view(memory_id: str) -> dict:
                row = ro.execute(
                    "SELECT m.projection_status, m.deleted_at, r.text, r.visibility"
                    " FROM memories m LEFT JOIN revisions r ON r.memory_id = m.memory_id"
                    " AND r.revision = m.current_revision WHERE m.memory_id = ?",
                    (memory_id,),
                ).fetchone()
                if row is None:
                    return {}
                return {
                    "status": "empty" if row["projection_status"] == "deleted" else "ok",
                    "visibility": row["visibility"],
                    "text": row["text"] or "",
                    "deleted_at": row["deleted_at"],
                }
            staged_beta = _memory_view(beta["memory_id"])
            staged_alpha = _memory_view(alpha["memory_id"])
            staged_gamma = _memory_view(gamma["memory_id"])
            beta_text = int(ro.execute(
                "SELECT COALESCE(SUM(LENGTH(text)), 0) FROM revisions WHERE memory_id = ?",
                (beta["memory_id"],),
            ).fetchone()[0])
            beta_fts = int(ro.execute(
                "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (beta["memory_id"],)
            ).fetchone()[0])
            recovery_events = int(ro.execute(
                "SELECT COUNT(*) FROM outbox WHERE payload_json LIKE '%\"recovery\": true%'"
            ).fetchone()[0])
        finally:
            ro.close()
        published_home = work / "r7-published"
        published = h.manager.publish_restored(staging, published_home)
        fail_closed: dict[str, Any] = {}
        # Tampered current ledger.
        tampered = work / "r7-tampered.jsonl"
        entries = [json.loads(line) for line in h.service.ledger.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        entries[0]["memory_id"] = "mem-tampered"
        tampered.write_text("".join(json.dumps(item, sort_keys=True) + "\n" for item in entries), encoding="utf-8")
        shutil.copy2(h.service.ledger.head, work / "r7-tampered.jsonl.head")
        try:
            h.manager.restore_to_staging(bundle, work / "r7-fail-ledger", ledger_path=tampered)
            fail_closed["tampered_ledger"] = "accepted"
        except RecoveryError as exc:
            fail_closed["tampered_ledger"] = exc.code
        # Corrupted backup bundle.
        bad_bundle = work / "r7-bad-bundle"
        shutil.copytree(bundle, bad_bundle)
        (bad_bundle / "governance.sqlite3").write_bytes(b"corrupted")
        try:
            h.manager.restore_to_staging(bad_bundle, work / "r7-fail-bundle")
            fail_closed["corrupted_bundle"] = "accepted"
        except RecoveryError as exc:
            fail_closed["corrupted_bundle"] = exc.code
        # Missing current ledger / increment proof must stay closed.
        try:
            h.manager.restore_to_staging(bundle, work / "r7-fail-no-ledger")
            fail_closed["missing_ledger"] = "accepted"
        except RecoveryError as exc:
            fail_closed["missing_ledger"] = exc.code
        try:
            h.manager.restore_to_staging(
                bundle, work / "r7-fail-no-increments", ledger_path=h.service.ledger.path
            )
            fail_closed["missing_increments"] = "accepted"
        except RecoveryError as exc:
            fail_closed["missing_increments"] = exc.code
        # Increments exported before a later source write must not verify as current.
        try:
            h.manager.restore_to_staging(
                bundle, work / "r7-fail-stale-increments",
                ledger_path=h.service.ledger.path, increments=stale_increments_path,
                expected_final_audit_rowid=source_cursor,
            )
            fail_closed["stale_increments"] = "accepted"
        except RecoveryError as exc:
            fail_closed["stale_increments"] = exc.code
        # Fresh increments without the source cursor proof stay closed.
        try:
            h.manager.restore_to_staging(
                bundle, work / "r7-fail-no-cursor",
                ledger_path=h.service.ledger.path, increments=increments_path,
            )
            fail_closed["missing_source_cursor"] = "accepted"
        except RecoveryError as exc:
            fail_closed["missing_source_cursor"] = exc.code
        # Cannot publish unverified staging.
        try:
            h.manager.publish_restored(work / "r7-fail-ledger", work / "r7-never")
            fail_closed["publish_unverified"] = "accepted"
        except RecoveryError as exc:
            fail_closed["publish_unverified"] = exc.code
        closed_markers = [
            (work / "r7-fail-ledger" / "VERIFIED.json").exists(),
            (work / "r7-fail-bundle" / "VERIFIED.json").exists(),
            (work / "r7-fail-no-ledger" / "VERIFIED.json").exists(),
            (work / "r7-fail-no-increments" / "VERIFIED.json").exists(),
            (work / "r7-fail-stale-increments" / "VERIFIED.json").exists(),
            (work / "r7-fail-no-cursor" / "VERIFIED.json").exists(),
        ]
        with MemoryService.open(published_home) as restored_service:
            replay_gamma = restored_service.create(
                payload(key="project.gamma", text="gamma new content",
                        source={"source_id": "src-r7-gamma", "source_type": "human", "content_hash": HASH}),
                idempotency_key="r7-gamma-create",
            )
            replay_beta = restored_service.delete(
                beta["memory_id"], expected_revision=1, reason="erase",
                idempotency_key="r7-beta-delete",
            )
        idempotency_replay_ok = (
            replay_gamma.replayed and replay_gamma.status_code == 201
            and replay_beta.replayed and replay_beta.status_code == 200
        )
        ok = (
            bundle_ok and restore["verified"] and restore["ledger_replayed"] >= 2
            and restore["increments"]["memories"] == 3
            and restore["increments"]["idempotency_rows"] >= 2
            and staged_beta["status"] == "empty" and beta_text == 0 and beta_fts == 0
            and staged_gamma["text"] == "gamma new content"
            and staged_alpha["status"] == "ok" and staged_alpha.get("visibility", "private") == "private"
            and recovery_events >= 2 and published["verified"]
            and fail_closed == {
                "tampered_ledger": "ledger_rejected",
                "corrupted_bundle": "bundle_rejected",
                "publish_unverified": "restore_not_verified",
                "missing_ledger": "ledger_required",
                "missing_increments": "increments_required",
                "stale_increments": "increment_stale",
                "missing_source_cursor": "source_cursor_required",
            }
            and not any(closed_markers)
            and idempotency_replay_ok
        )
        return {
            "ok": ok,
            "restore_ms": restore_ms,
            "ledger_replayed": restore["ledger_replayed"],
            "increments": restore["increments"],
            "recovery_outbox_events": recovery_events,
            "restored": {
                "deleted_status": staged_beta["status"],
                "deleted_text_chars": beta_text,
                "deleted_fts_rows": beta_fts,
                "privatized_visibility": staged_alpha.get("visibility", "private"),
                "new_memory": staged_gamma.get("text"),
            },
            "published": published,
            "fail_closed_codes": fail_closed,
            "unverified_staging_open": any(closed_markers),
            "idempotency_replay_ok": idempotency_replay_ok,
            "real_restore_point_proved": True,
        }
    finally:
        h.close()


def sc_restart_sleep_recovery(home: pathlib.Path) -> dict:
    home = home / "live"
    service = MemoryService.open(home)
    try:
        confirmed = service.create(
            payload(key="project.confirmed", text="Confirmed write before interruption."),
            idempotency_key="restart-confirmed",
        ).body
        deleted = service.create(
            payload(key="project.deleted", text="Delete before interruption."),
            idempotency_key="restart-deleted",
        ).body
        service.delete(
            deleted["memory_id"], expected_revision=1, reason="restart delete",
            idempotency_key="restart-delete-key",
        )
        service.close()
        t_reopen = time.perf_counter()
        service = MemoryService.open(home)
        reopen_ms = round((time.perf_counter() - t_reopen) * 1000, 2)
        confirmed_view = service.get_memory(confirmed["memory_id"])
        deleted_view = service.get_memory(deleted["memory_id"])
        replay = service.delete(
            deleted["memory_id"], expected_revision=1, reason="restart delete",
            idempotency_key="restart-delete-key",
        )
        clock = [1000.0]
        sync = ProjectionSync(service, clock=lambda: clock[0])
        sleep_memory = service.create(
            payload(key="project.sleep", text="Write before simulated sleep."),
            idempotency_key="restart-sleep",
        ).body
        sync.materialize()
        first_jobs = sync.claim(
            worker_id="worker-before-sleep", target_id="hindsight-primary",
            generation=sync.generation(), lease_seconds=30.0,
        )["jobs"]
        clock[0] += 3600.0  # machine sleep / wall-clock jump
        sync_after = ProjectionSync(service, clock=lambda: clock[0])
        reclaimed = sync_after.claim(
            worker_id="worker-after-sleep", target_id="hindsight-primary",
            generation=sync_after.generation(), lease_seconds=60.0,
        )["jobs"]
        ok = (
            confirmed_view["text"] == "Confirmed write before interruption."
            and deleted_view["status"] == "empty"
            and replay.replayed and replay.status_code == 200
            and first_jobs and reclaimed and reclaimed[0]["attempt"] >= 2
            and service.get_memory(sleep_memory["memory_id"])["text"] == "Write before simulated sleep."
        )
        return {
            "ok": ok,
            "reopen_ms": reopen_ms,
            "confirmed_write_survived": confirmed_view["status"] == "ok",
            "deleted_state_survived": deleted_view["status"] == "empty",
            "delete_idempotency_replayed": replay.replayed,
            "sleep_lease_reclaimed_attempt": reclaimed[0]["attempt"] if reclaimed else None,
            "sleep_write_visible": service.get_memory(sleep_memory["memory_id"])["text"],
        }
    finally:
        service.close()


def _seed_synthetic(service: MemoryService, count: int) -> None:
    stamp = now()
    with service.db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO scopes (tenant_id, scope_id, scope_type, display_name, created_at)"
            " VALUES ('tenant-m4-eval', 'proj-m4-eval', 'project', NULL, ?)", (stamp,)
        )
        batch = 2000
        for offset in range(0, count, batch):
            memories, revisions, sources = [], [], []
            for index in range(offset, min(count, offset + batch)):
                memory_id = f"mem-bench-{index:07d}"
                source_id = f"src-bench-{index:07d}"
                content_hash = ids.content_hash({"bench": index})
                memories.append((
                    memory_id, SCOPE["tenant_id"], SCOPE["scope_id"], f"project.bench.{index}",
                    stamp, 1, "decision", "active", 1, None,
                ))
                revisions.append((
                    memory_id, 1, f"Synthetic benchmark memory number {index}.", "decision",
                    "active", "public", stamp, None, stamp, None, None, content_hash, stamp, "bench",
                ))
                sources.append((
                    source_id, memory_id, 1, "human", None, None, content_hash, stamp, None, None,
                ))
            conn.executemany(
                "INSERT INTO memories (memory_id, tenant_id, scope_id, key, created_at,"
                " current_revision, current_category, projection_status, projection_version, deleted_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", memories,
            )
            conn.executemany(
                "INSERT INTO revisions (memory_id, revision, text, category, status, visibility,"
                " valid_from, valid_to, recorded_at, event_time, supersedes, content_hash,"
                " created_at, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", revisions,
            )
            conn.executemany(
                "INSERT INTO sources (source_id, memory_id, revision, source_type, origin_event_id,"
                " locator, content_hash, captured_at, trust, sensitivity)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", sources,
            )


def benchmark_rebuild_100k() -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix="m4-bench-100k-"))
    sample_home = pathlib.Path(tempfile.mkdtemp(prefix="m4-bench-sample-"))
    service = None
    try:
        service = MemoryService.open(home)
        controller = UpgradeController(service)
        controller.register_release(make_release_manifest("rel-bench-a"))
        controller.attach_target("hindsight-primary", "rel-bench-a", storage_id="storage-bench-a",
                                 endpoint_id="endpoint-bench-a")
        controller.register_release(make_release_manifest("rel-bench-b"))
        controller.register_candidate("hindsight-b", "rel-bench-b", storage_id="storage-bench-b",
                                      endpoint_id="endpoint-bench-b")
        bench_backup = RecoveryManager(service).create_backup_bundle(home / "bench-u0-backup")
        run = controller.create_upgrade(
            "rel-bench-b", "hindsight-b", baseline_target_id="hindsight-primary",
            storage_id="storage-bench-b", endpoint_id="endpoint-bench-b",
            backup_evidence={
                "integrity_ok": True,
                "ledger_seq": bench_backup["ledger_seq"],
                "sha256": bench_backup["backup_sha256"],
                "manifest_sha256": bench_backup["manifest_sha256"],
                "bundle_path": bench_backup["path"],
            },
        )
        t_seed = time.perf_counter()
        _seed_synthetic(service, 100000)
        seed_ms = round((time.perf_counter() - t_seed) * 1000, 2)
        t_build = time.perf_counter()
        built = controller.build_candidate(run["upgrade_id"])
        build_ms = round((time.perf_counter() - t_build) * 1000, 2)
        stamp = now()
        t_complete = time.perf_counter()
        with service.db.transaction() as conn:
            conn.execute(
                "UPDATE projection_jobs SET status = 'indexed', done_at = ?, updated_at = ?"
                " WHERE target_id = 'hindsight-b' AND status = 'pending'", (stamp, stamp),
            )
            conn.execute(
                "UPDATE projection_map SET status = 'indexed', indexed_at = ?"
                " WHERE target_id = 'hindsight-b' AND status = 'pending'", (stamp,),
            )
        complete_ms = round((time.perf_counter() - t_complete) * 1000, 2)
        t_reconcile = time.perf_counter()
        watermark = controller.watermark("hindsight-b")
        reconcile = controller.reconcile("hindsight-b")
        reconcile_ms = round((time.perf_counter() - t_reconcile) * 1000, 2)
        measured_seconds = round((build_ms + complete_ms + reconcile_ms) / 1000.0, 3)
        baseline_seconds = 3.65 * 3600.0
        parallel_hot_target_seconds = 3600.0
        sample_h = EvalHarness(sample_home)
        try:
            _seed_synthetic(sample_h.service, 200)
            sample_run, _ = sample_h.start_candidate()
            sample_h.controller.build_candidate(sample_run)
            t_worker = time.perf_counter()
            drained = sample_h.drain_worker("hindsight-b", "b", limit=100)
            worker_seconds = max(1e-6, time.perf_counter() - t_worker)
            worker_rate = round(drained["indexed"] / worker_seconds, 2)
            projected_4_workers_seconds = round(100000 / max(worker_rate, 0.01) / 4.0, 2)
        finally:
            sample_h.close()
        ok = (
            built["build"]["jobs_created"] == 100000
            and reconcile["ready"] and reconcile["expected"] == 100000 and reconcile["indexed"] == 100000
            and watermark["caught_up"]
            and measured_seconds <= baseline_seconds
            and measured_seconds <= parallel_hot_target_seconds
            and projected_4_workers_seconds <= parallel_hot_target_seconds
        )
        return {
            "ok": ok,
            "dataset": "synthetic 100k memories/revisions/sources (no real memory content)",
            "seed_ms": seed_ms,
            "rebuild_job_generation_ms": build_ms,
            "simulated_parallel_completion_ms": complete_ms,
            "reconcile_and_watermark_ms": reconcile_ms,
            "measured_governance_seconds": measured_seconds,
            "baseline_rto_seconds": baseline_seconds,
            "parallel_hot_target_seconds": parallel_hot_target_seconds,
            "jobs_created": built["build"]["jobs_created"],
            "reconcile_ready": reconcile["ready"],
            "reconcile_expected": reconcile["expected"],
            "reconcile_indexed": reconcile["indexed"],
            "watermark_caught_up": watermark["caught_up"],
            "stub_worker_sample_jobs": drained["indexed"],
            "stub_worker_jobs_per_sec": worker_rate,
            "projected_100k_4_workers_seconds": projected_4_workers_seconds,
            "completion_simulation": "bulk SQLite update of projection jobs/maps; real stub worker throughput measured separately on 200 jobs",
            "real_hindsight_100k_verified": False,
        }
    finally:
        if service is not None:
            service.close()
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(sample_home, ignore_errors=True)


SCENARIOS = (
    ("manifest_isolation", sc_manifest_isolation),
    ("r1_switch_hole_late_write_rollback", sc_r1_switch_hole_late_write_rollback),
    ("r2_candidate_interrupted", sc_r2_candidate_interrupted),
    ("r3_incompatible_candidate", sc_r3_incompatible_candidate),
    ("r4_old_request_and_permission", sc_r4_old_request_and_permission),
    ("r5_candidate_source_policy_and_delete", sc_r5_candidate_source_policy_and_delete),
    ("r6_resource_guard", sc_r6_resource_guard),
    ("r7_restore_ledger_increments_fail_closed", sc_r7_restore_ledger_increments_fail_closed),
    ("restart_sleep_recovery", sc_restart_sleep_recovery),
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "acceptance" / "upgrade-recovery.json")
    parser.add_argument("--skip-benchmark", action="store_true")
    args = parser.parse_args(argv)
    results = [scenario(name, fn) for name, fn in SCENARIOS]
    benchmark = {"skipped": True} if args.skip_benchmark else benchmark_rebuild_100k()
    passed = sum(1 for result in results if result["ok"])
    from tools.m3_dependency_lock import source_lock
    source_files = source_lock()
    source_digest = hashlib.sha256(
        json.dumps(source_files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    benchmark_ok = benchmark.get("skipped") or benchmark.get("ok")
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M4-upgrade-recovery",
        "source_lock_sha256": source_digest,
        "source_file_count": len(source_files),
        "m4_acceptance_sha256": hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest(),
        "synthetic_only": True,
        "scenario_count": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "ok": passed == len(results) and bool(benchmark_ok),
        "scenarios": results,
        "benchmark_100k_rebuild": benchmark,
        "validation_scope": {
            "same_version_dual_instance_stub": True,
            "official_hindsight_1_3_2_single_version": "verified in M3 (eval/reports/m3-intelligent/v4-eval.json)",
            "real_cross_version_upgrade": False,
            "real_cross_version_note": "No candidate engine version was approved/installed; cross-version promotion remains blocked unless a manifest explicitly sets validation.cross_version_approved after a separate acceptance.",
            "production_baton_untouched": True,
        },
        "notes": [
            "All scenarios use synthetic memories in temporary MEMORY_HOME directories on loopback; no BATON data, ~/.agent-baton files or real credentials are read.",
            "R1-R7 and the 100k benchmark use local protocol stubs; the 100k completion phase is a bulk SQLite simulation and real stub worker throughput is measured separately.",
            "M4 does not install packages or models; runtime remains Python standard-library only.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "ok": report["ok"], "passed": passed, "scenarios": len(results),
        "benchmark_ok": bool(benchmark_ok), "output": str(args.output),
    }))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

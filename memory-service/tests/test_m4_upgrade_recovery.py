"""M4 upgrade, route switching and recovery tests (synthetic data only)."""
from __future__ import annotations

import json
import pathlib
import shutil
import sqlite3
import tempfile
import threading
import unittest

from adapters.hindsight.protocol import (
    EngineCapabilities, EngineDocument, EngineRecallHit, EngineRecallResult,
    EngineStatus,
)
from contracts.schemas import get_schema
from contracts.validate import validate_document
from service.api.app import MemoryAPI, TokenEntry, TokenRegistry
from service.domain.projection import ProjectionError, ProjectionSync
from service.domain.recovery import (
    RecoveryError, RecoveryManager, apply_increments, export_increments,
)
from service.domain.service import MemoryService
from service.domain.upgrade import (
    UpgradeController, UpgradeError, make_release_manifest,
)
from service.domain.viewer import Viewer
from service.errors import NotFound
from service.storage.database import Database
from unittest import mock

HASH = "sha256:" + "d" * 64
SCOPE = {"tenant_id": "tenant-m4", "scope_id": "proj-m4", "scope_type": "project"}
VIEWER = Viewer(tenant_id="tenant-m4", can_read_private=True, scopes=None, actor="tester")


def valid_probe(**overrides) -> dict:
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


def create_payload(**overrides) -> dict:
    payload = {
        "scope": dict(SCOPE),
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for governance.",
        "visibility": "public",
        "source": {"source_id": "src-m4-1", "source_type": "human", "content_hash": HASH},
    }
    payload.update(overrides)
    return payload


class M4Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-m4-")
        self.home = pathlib.Path(self._tmp.name) / "live"
        self.service = MemoryService.open(self.home)
        self.controller = UpgradeController(self.service)
        self._n = 0
        self.release_a = "rel-hindsight-1.3.2-a"
        self.manifest_a = make_release_manifest(self.release_a)
        self.controller.register_release(self.manifest_a)
        self.controller.attach_target(
            "hindsight-primary", self.release_a, storage_id="storage-a", endpoint_id="endpoint-a"
        )

    def tearDown(self) -> None:
        try:
            self.service.close()
        finally:
            self._tmp.cleanup()

    def create(self, **overrides) -> dict:
        self._n += 1
        idem = overrides.pop("idempotency_key", f"idem-m4-{self._n}")
        if "source" not in overrides:
            overrides["source"] = {
                "source_id": f"src-m4-{self._n}", "source_type": "human", "content_hash": HASH,
            }
        result = self.service.create(create_payload(**overrides), idempotency_key=idem)
        self.assertIn(result.status_code, (200, 201), result.body)
        return result.body

    def sync(self, target_id: str) -> ProjectionSync:
        return ProjectionSync(self.service, target_id=target_id)

    def audit_cursor(self) -> int:
        return int(self.service.db.conn.execute(
            "SELECT COALESCE(MAX(rowid), 0) FROM audit"
        ).fetchone()[0])

    def drain(self, target_id: str, *, skip=None) -> int:
        sync = self.sync(target_id)
        completed = 0
        while True:
            sync.materialize()
            generation = sync.generation()
            jobs = sync.claim(
                worker_id=f"worker-{target_id}", target_id=target_id,
                generation=generation, limit=100,
            )["jobs"]
            if not jobs:
                break
            skipped_any = False
            for job in jobs:
                if skip is not None and skip(job):
                    skipped_any = True
                    continue
                sync.complete(
                    job["job_id"], worker_id=f"worker-{target_id}", lease_id=job["lease_id"],
                    target_id=target_id, generation=generation,
                    engine_document_id=job.get("document_id"),
                    status="indexed" if job["operation"] == "index_revision" else "deleted",
                )
                completed += 1
            if skipped_any:
                break
        return completed

    def backup_evidence(self, name="u0") -> tuple[dict, dict]:
        report = RecoveryManager(self.service).create_backup_bundle(self.home.parent / name)
        evidence = {
            "integrity_ok": True,
            "ledger_seq": report["ledger_seq"],
            "sha256": report["backup_sha256"],
            "manifest_sha256": report["manifest_sha256"],
            "bundle_path": report["path"],
        }
        return report, evidence

    def start_candidate(self, release_id: str = "rel-hindsight-1.3.2-b", target_id: str = "hindsight-b",
                        storage_id: str = "storage-b", data_policy=None, version: str = "1.3.2") -> tuple[str, dict]:
        manifest = make_release_manifest(release_id, upstream_version=version)
        self.controller.register_release(manifest)
        report, evidence = self.backup_evidence(name=f"backup-{target_id}")
        run = self.controller.create_upgrade(
            release_id, target_id, baseline_target_id="hindsight-primary",
            storage_id=storage_id, endpoint_id=f"endpoint-{target_id}",
            backup_evidence=evidence, data_policy=data_policy,
        )
        return run["upgrade_id"], report


class ManifestAndTargetTest(M4Case):
    def test_manifest_validation_and_no_secrets_or_paths(self) -> None:
        manifest = make_release_manifest("rel-valid")
        self.assertIn("manifest_sha256", self.controller.register_release(manifest))
        self.assertEqual(
            self.controller.register_release(manifest)["manifest_sha256"],
            self.controller.get_release("rel-valid")["manifest_sha256"],
        )
        with self.assertRaises(UpgradeError) as conflict:
            self.controller.register_release(make_release_manifest("rel-valid", artifact_sha256="sha256:" + "b" * 64))
        self.assertEqual(conflict.exception.code, "release_conflict")
        base = make_release_manifest("rel-base")
        bad_cases = [{"release_id": "rel-bad", "engine": "hindsight"}]
        for release_id, mutate in (
            ("rel-path", lambda m: m.update(artifact_sha256="/Users/someone/secret")),
            ("rel-cred", lambda m: m.update(notes={"api_key": "not-allowed"})),
            ("rel-text", lambda m: m.update(notes={"text": "this is memory content"})),
            ("rel-abs", lambda m: m.update(notes="http://example.com/x /tmp/file")),
        ):
            item = json.loads(json.dumps(base))
            item["release_id"] = release_id
            mutate(item)
            bad_cases.append(item)
        for bad in bad_cases:
            with self.assertRaises(UpgradeError) as exc:
                self.controller.register_release(bad)
            self.assertEqual(exc.exception.code, "invalid_manifest")
        self.assertNotIn("/Users/", json.dumps(self.controller.get_release("rel-valid")))

    def test_candidate_storage_and_target_isolation(self) -> None:
        release_b = "rel-hindsight-1.3.2-b"
        self.controller.register_release(make_release_manifest(release_b))
        with self.assertRaises(UpgradeError) as same_storage:
            self.controller.register_candidate(
                "hindsight-b", release_b, storage_id="storage-a", endpoint_id="endpoint-b"
            )
        self.assertEqual(same_storage.exception.code, "storage_not_isolated")
        with self.assertRaises(UpgradeError) as same_target:
            self.controller.register_candidate(
                "hindsight-primary", release_b, storage_id="storage-b", endpoint_id="endpoint-b"
            )
        self.assertEqual(same_target.exception.code, "target_not_isolated")
        candidate = self.controller.register_candidate(
            "hindsight-b", release_b, storage_id="storage-b", endpoint_id="endpoint-b"
        )
        self.assertEqual(candidate["status"], "candidate")
        self.assertEqual(candidate["watermark"]["baseline_complete"], 0)
        # Cross-version without explicit approval must be rejected.
        self.controller.register_release(make_release_manifest("rel-1.4", upstream_version="1.4.0"))
        report, evidence = self.backup_evidence(name="backup-cross")
        with self.assertRaises(UpgradeError) as cross_exc:
            self.controller.create_upgrade(
                "rel-1.4", "hindsight-c", baseline_target_id="hindsight-primary",
                storage_id="storage-c", endpoint_id="endpoint-c", backup_evidence=evidence,
            )
        self.assertEqual(cross_exc.exception.code, "cross_version_not_approved")
        approved = make_release_manifest(
            "rel-1.4-approved", upstream_version="1.4.0",
            validation={"cross_version_approved": True},
        )
        self.controller.register_release(approved)
        run = self.controller.create_upgrade(
            "rel-1.4-approved", "hindsight-c", baseline_target_id="hindsight-primary",
            storage_id="storage-c", endpoint_id="endpoint-c", backup_evidence=evidence,
        )
        self.assertEqual(run["detail"]["upgrade_kind"], "cross_version")
        self.assertIsNotNone(report)


class UpgradeFlowTest(M4Case):
    def test_same_version_upgrade_wire_switch_and_rollback(self) -> None:
        memory = self.create(text="Atlas uses SQLite.")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        upgrade_id, backup = self.start_candidate()
        built = self.controller.build_candidate(upgrade_id)
        self.assertGreaterEqual(built["build"]["jobs_created"], 1)
        self.assertEqual(self.drain("hindsight-b"), 1)
        # Only target B has indexed map for its own target row; A stays independent.
        maps = self.service.db.conn.execute(
            "SELECT target_id, status FROM projection_map ORDER BY target_id, memory_id"
        ).fetchall()
        by_target = {row["target_id"]: row["status"] for row in maps}
        self.assertEqual(by_target, {"hindsight-b": "indexed", "hindsight-primary": "indexed"})
        verified = self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        self.assertEqual(verified["state"], "verified")
        self.assertTrue(verified["report"]["watermark"]["caught_up"])
        self.assertTrue(verified["report"]["reconciliation"]["ready"])
        self.assertFalse(verified["report"]["real_cross_version_verified"])
        lease = self.controller.acquire_lease("operator", ttl=60)
        with self.assertRaises(UpgradeError) as stale:
            self.controller.switch_active(
                "hindsight-b", lease_id=lease["lease_id"], expected_epoch=5, upgrade_id=upgrade_id
            )
        self.assertEqual(stale.exception.code, "stale_route_epoch")
        switched = self.controller.switch_active(
            "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0,
            actor="operator", upgrade_id=upgrade_id,
        )
        self.assertEqual(switched["active_target_id"], "hindsight-b")
        self.assertEqual(switched["epoch"], 1)
        route = self.controller.current_route()
        self.assertEqual(route["active_target_id"], "hindsight-b")
        self.assertEqual(self.controller.get_target("hindsight-primary")["status"], "standby")
        self.assertEqual(self.controller.get_upgrade(upgrade_id)["state"], "switched")
        # Audit contains prepare/build/verify/switch lifecycle entries.
        actions = [r["action"] for r in self.service.db.conn.execute(
            "SELECT action FROM audit WHERE resource_type IN ('upgrade', 'engine_route') ORDER BY rowid"
        ).fetchall()]
        self.assertIn("upgrade.prepare", actions)
        self.assertIn("upgrade.build", actions)
        self.assertIn("upgrade.verify", actions)
        self.assertIn("route.switch", actions)
        with self.assertRaises(UpgradeError) as wrong_epoch:
            self.controller.rollback(
                upgrade_id, lease_id=lease["lease_id"], expected_epoch=0, actor="operator"
            )
        self.assertEqual(wrong_epoch.exception.code, "stale_route_epoch")
        rolled = self.controller.rollback(
            upgrade_id, lease_id=lease["lease_id"], expected_epoch=1, actor="operator"
        )
        self.assertEqual(rolled["active_target_id"], "hindsight-primary")
        self.assertEqual(rolled["epoch"], 2)
        self.assertEqual(self.controller.get_upgrade(upgrade_id)["state"], "rolled_back")
        self.assertEqual(self.service.get_memory(memory["memory_id"])["text"], "Atlas uses SQLite.")

    def test_manifest_digest_tamper_blocks_switch(self) -> None:
        self.drain("hindsight-primary")
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        self.drain("hindsight-b")
        self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        lease = self.controller.acquire_lease("operator")
        self.service.db.conn.execute(
            "UPDATE release_manifests SET manifest_sha256 = ? WHERE release_id = ?",
            ("0" * 64, "rel-hindsight-1.3.2-b"),
        )
        self.service.db.conn.commit()
        with self.assertRaises(UpgradeError) as exc:
            self.controller.switch_active(
                "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0, upgrade_id=upgrade_id
            )
        self.assertEqual(exc.exception.code, "manifest_integrity_failed")

    def test_r3_incompatible_probe_blocks_promotion_and_consumers_stay_on_a(self) -> None:
        memory = self.create(text="Old protocol stays serving.")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        self.drain("hindsight-b")
        bad_probes = [
            {k: v for k, v in valid_probe().items() if k != "capabilities"},
            valid_probe(time_format="unix-milliseconds"),
            valid_probe(job_statuses=["completed", "failed", "unknown_new_state"]),
            valid_probe(capabilities={"health": True, "retain": True, "recall": False,
                                      "document": True, "operation_status": True}),
        ]
        lease = self.controller.acquire_lease("operator")
        for probe in bad_probes:
            with self.assertRaises(UpgradeError) as exc:
                self.controller.verify_candidate(upgrade_id, protocol_probe=probe)
            self.assertEqual(exc.exception.code, "verification_failed")
            self.assertEqual(self.controller.get_upgrade(upgrade_id)["state"], "blocked")
            with self.assertRaises(UpgradeError) as blocked:
                self.controller.switch_active(
                    "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0, upgrade_id=upgrade_id
                )
            self.assertEqual(blocked.exception.code, "invalid_upgrade_state")
        self.assertEqual(self.controller.current_route()["active_target_id"], "hindsight-primary")
        self.assertEqual(self.service.get_memory(memory["memory_id"])["text"], "Old protocol stays serving.")
        self.assertEqual(self.drain("hindsight-primary"), 0)

    def test_r5_source_policy_rebuild_skips_unapproved_sources(self) -> None:
        approved = self.create(key="project.approved", text="Approved import source.",
                               source={"source_id": "src-import-1", "source_type": "import", "content_hash": HASH})
        denied = self.create(key="project.denied", text="Unapproved human source.",
                             source={"source_id": "src-human-1", "source_type": "human", "content_hash": HASH})
        self.drain("hindsight-primary")
        upgrade_id, _ = self.start_candidate(
            data_policy={"approved_source_types": ["import"]},
        )
        built = self.controller.build_candidate(upgrade_id)
        self.assertEqual(built["build"]["jobs_created"], 1)
        rows = self.service.db.conn.execute(
            "SELECT memory_id, status, last_error FROM projection_map"
            " WHERE target_id = 'hindsight-b' ORDER BY memory_id"
        ).fetchall()
        statuses = {row["memory_id"]: (row["status"], row["last_error"]) for row in rows}
        self.assertEqual(statuses[approved["memory_id"]], ("pending", None))
        self.assertEqual(statuses[denied["memory_id"]], ("skipped", "source_policy_excluded"))
        self.assertEqual(self.drain("hindsight-b"), 1)
        self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        wm = self.controller.watermark("hindsight-b")
        self.assertTrue(wm["caught_up"])
        # Clearing candidate maps and rebuilding must not re-send denied record.
        self.service.db.conn.execute(
            "DELETE FROM projection_map WHERE target_id = 'hindsight-b'"
        )
        self.service.db.conn.execute(
            "DELETE FROM projection_jobs WHERE target_id = 'hindsight-b'"
        )
        self.service.db.conn.commit()
        sync = self.sync("hindsight-b")
        policy = self.controller._target_policy("hindsight-b")
        rebuilt = sync.full_rebuild(source_filter=self.controller._policy_filter(policy))
        self.assertEqual(rebuilt["jobs_created"], 1)
        skipped = self.service.db.conn.execute(
            "SELECT memory_id FROM projection_map WHERE target_id = 'hindsight-b' AND status = 'skipped'"
        ).fetchall()
        self.assertEqual([row["memory_id"] for row in skipped], [denied["memory_id"]])

    def test_r6_resource_guard_pauses_candidate_not_production(self) -> None:
        self.create(text="Production still works.")
        self.drain("hindsight-primary")
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        result = self.controller.assess_resources(
            "hindsight-b", budget_exhausted=True, model_available=False,
            disk_free_min_bytes=10**18, max_candidate_backlog=0,
        )
        self.assertTrue(result["paused"])
        self.assertIn("budget_exhausted", result["reasons"])
        self.assertIn("model_unavailable", result["reasons"])
        self.assertIn("disk_low", result["reasons"])
        with self.assertRaises(ProjectionError) as paused:
            self.sync("hindsight-b").claim(
                worker_id="worker-b", target_id="hindsight-b",
                generation=self.sync("hindsight-b").generation(),
            )
        self.assertEqual(paused.exception.code, "target_paused")
        with self.assertRaises(UpgradeError) as active_pause:
            self.controller.pause_target("hindsight-primary", "should fail")
        self.assertEqual(active_pause.exception.code, "cannot_pause_active")
        # Production API write/read continues while candidate is paused.
        tokens = TokenRegistry([TokenEntry(token="m4-token-0123456789abcdef", tenant_id="tenant-m4")])
        api = MemoryAPI(self.service, tokens)
        status = api.handle("GET", "/v1/status", headers={"Authorization": "Bearer m4-token-0123456789abcdef"})
        self.assertEqual(status.status_code, 200)
        created = api.handle(
            "POST", "/v1/memories",
            headers={"Authorization": "Bearer m4-token-0123456789abcdef",
                     "Idempotency-Key": "idem-r6-prod"},
            body=create_payload(key="project.prod", text="Production write after candidate pause.",
                                source={"source_id": "src-prod", "source_type": "human", "content_hash": HASH}),
        )
        self.assertEqual(created.status_code, 201)
        self.controller.resume_target("hindsight-b", status="candidate")
        self.assertFalse(self.controller.assess_resources("hindsight-b", budget_exhausted=False)["paused"])


class WatermarkAndReconcileTest(M4Case):
    def _prepare_and_switch(self) -> tuple[str, dict]:
        memory = self.create(key="project.x", text="X version one.")
        self.create(key="project.y", text="Y should be deleted.")
        self.drain("hindsight-primary")
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        self.drain("hindsight-b")
        self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        lease = self.controller.acquire_lease("operator")
        self.controller.switch_active(
            "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0,
            actor="operator", upgrade_id=upgrade_id,
        )
        return upgrade_id, memory

    def test_r1_watermark_never_crosses_hole_and_rollback_idempotency(self) -> None:
        upgrade_id, memory_x = self._prepare_and_switch()
        # X rev2 -> event 101, delete Y -> 102, create Z -> 103.
        revoked_y = self.service.lookup("tenant-m4", "proj-m4", "project.y")["memory_id"]
        revived = self.service.revise(
            memory_x["memory_id"], {
                "expected_revision": 1, "text": "X version two.",
                "reason": "update",
            }, idempotency_key="idem-x-rev2",
        )
        self.assertEqual(revived.status_code, 201)
        deleted = self.service.delete(
            revoked_y, expected_revision=1, reason="erase", idempotency_key="idem-y-del",
        )
        self.assertEqual(deleted.status_code, 200)
        z_created = self.service.create(
            create_payload(key="project.z", text="Z is new.",
                           source={"source_id": "src-z", "source_type": "human", "content_hash": HASH}),
            idempotency_key="idem-z-create",
        )
        self.assertEqual(z_created.status_code, 201)
        # Governance-only reads (simulating candidate B unreachable).
        self.assertEqual(self.service.get_memory(memory_x["memory_id"])["text"], "X version two.")
        self.assertEqual(self.service.get_memory(revoked_y)["status"], "empty")
        self.assertEqual(self.service.lookup("tenant-m4", "proj-m4", "project.z")["text"], "Z is new.")
        # A materialized; claim jobs and complete 101 and 103 while 102 stays in flight.
        sync_a = self.sync("hindsight-primary")
        sync_a.materialize()
        generation = sync_a.generation()
        jobs = sync_a.claim(
            worker_id="worker-a", target_id="hindsight-primary", generation=generation, limit=100
        )["jobs"]
        jobs_102 = [job for job in jobs if job["memory_id"] == revoked_y]
        self.assertTrue(jobs_102)
        completed_ids = set()
        for job in jobs:
            if job["memory_id"] == revoked_y:
                continue
            sync_a.complete(
                job["job_id"], worker_id="worker-a", lease_id=job["lease_id"],
                target_id="hindsight-primary", generation=generation,
                engine_document_id=job.get("document_id"),
                status="indexed" if job["operation"] == "index_revision" else "deleted",
            )
            completed_ids.add(job["event_id"])
        wm = self.controller.watermark("hindsight-primary")
        # Event 102's cleanup/index job is still in flight, so watermark cannot pass 101.
        self.assertLessEqual(wm["applied_seq"], wm["head_seq"] - 2)
        self.assertFalse(wm["caught_up"])
        with self.assertRaises(UpgradeError) as hole:
            self.controller.rollback(
                upgrade_id, lease_id=self.controller.acquire_lease("operator")["lease_id"],
                expected_epoch=1, actor="operator",
            )
        self.assertEqual(hole.exception.code, "watermark_not_caught_up")
        # Complete 102's cleanup and any remaining jobs; watermark reaches head.
        for job in jobs_102:
            sync_a.complete(
                job["job_id"], worker_id="worker-a", lease_id=job["lease_id"],
                target_id="hindsight-primary", generation=generation,
                engine_document_id=job.get("document_id"), status="deleted",
            )
        self.assertEqual(self.drain("hindsight-b"), 3)
        # B application of delete Y cleanup must also finish; drain again if needed.
        self.drain("hindsight-b")
        wm_a = self.controller.watermark("hindsight-primary")
        self.assertTrue(wm_a["caught_up"], wm_a)
        # Roll back to A with new route epoch; original Z idempotency request adds once.
        lease = self.controller.acquire_lease("operator")
        rolled = self.controller.rollback(
            upgrade_id, lease_id=lease["lease_id"], expected_epoch=1, actor="operator"
        )
        self.assertEqual(rolled["active_target_id"], "hindsight-primary")
        self.assertEqual(rolled["epoch"], 2)
        replay = self.service.create(
            create_payload(key="project.z", text="Z is new.",
                           source={"source_id": "src-z", "source_type": "human", "content_hash": HASH}),
            idempotency_key="idem-z-create",
        )
        self.assertTrue(replay.replayed)
        z_count = self.service.db.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE key = 'project.z'"
        ).fetchone()[0]
        self.assertEqual(z_count, 1)
        self.assertEqual(self.service.get_memory(revoked_y)["status"], "empty")

    def test_reconcile_detects_mismatch_stale_live_and_source_changes(self) -> None:
        memory = self.create(text="Reconcile me.")
        self.drain("hindsight-primary")
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        self.drain("hindsight-b")
        report = self.controller.reconcile("hindsight-b")
        self.assertTrue(report["ready"], report)
        # Corrupt recorded job metadata content hash: mismatch must be detected.
        self.service.db.conn.execute(
            "UPDATE projection_jobs SET metadata_json = ? WHERE target_id = 'hindsight-b'"
            " AND memory_id = ? AND operation = 'index_revision'",
            (json.dumps({"content_hash": "bad", "source_ids": "src-m4-1"}), memory["memory_id"]),
        )
        self.service.db.conn.commit()
        bad = self.controller.reconcile("hindsight-b")
        self.assertFalse(bad["ready"])
        self.assertTrue(any("content_hash_mismatch" in item["reasons"] for item in bad["mismatched"]))
        # Restore a clean job metadata by rebuilding; then insert stale live map for deleted memory.
        self.drain("hindsight-b")
        # Note rebuild via full_rebuild is needed for a fresh generation map; use one.
        self.sync("hindsight-b").full_rebuild()
        self.drain("hindsight-b")
        self.assertTrue(self.controller.reconcile("hindsight-b")["ready"])
        removed = self.create(key="project.remove", text="Will go stale.")
        self.drain("hindsight-b")
        self.service.delete(removed["memory_id"], expected_revision=1, reason="erase",
                            idempotency_key="idem-remove-stale")
        self.service.db.conn.execute(
            "UPDATE projection_map SET status = 'indexed' WHERE target_id = 'hindsight-b'"
            " AND memory_id = ? AND revision = 1",
            (removed["memory_id"],),
        )
        self.service.db.conn.commit()
        stale = self.controller.reconcile("hindsight-b")
        self.assertFalse(stale["ready"])
        self.assertTrue(stale["stale_live"])

    def test_recovery_restart_and_sleep_wake_keep_confirmed_state(self) -> None:
        memory = self.create(key="project.confirmed", text="Confirmed write.")
        deleted = self.create(key="project.deleted", text="Delete me.")
        self.drain("hindsight-primary")
        sync = self.sync("hindsight-primary")
        # Inject a lease that appears to have expired across a sleep/wake clock jump.
        now = [1000.0]
        synced = ProjectionSync(self.service, clock=lambda: now[0])
        created = self.create(key="project.sleep", text="Sleep wake write.")
        synced.materialize()
        jobs = synced.claim(
            worker_id="worker-sleep", target_id="hindsight-primary",
            generation=synced.generation(), lease_seconds=30.0,
        )["jobs"]
        self.assertTrue(jobs)
        self.service.delete(deleted["memory_id"], expected_revision=1, reason="erase",
                            idempotency_key="idem-delete-restart")
        self.service.close()
        self.service = MemoryService.open(self.home)
        self.controller = UpgradeController(self.service)
        # Wall clock jumped far ahead (machine slept); expired lease can be reclaimed.
        now[0] += 3600.0
        synced_after = ProjectionSync(self.service, clock=lambda: now[0])
        reclaimed = synced_after.claim(
            worker_id="worker-after-sleep", target_id="hindsight-primary",
            generation=synced_after.generation(), lease_seconds=60.0,
        )["jobs"]
        self.assertTrue(reclaimed)
        self.assertEqual(self.service.get_memory(memory["memory_id"])["text"], "Confirmed write.")
        self.assertEqual(self.service.get_memory(created["memory_id"])["text"], "Sleep wake write.")
        self.assertEqual(self.service.get_memory(deleted["memory_id"])["status"], "empty")
        replay = self.service.delete(
            deleted["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-delete-restart",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.status_code, 200)

    def test_api_stale_route_epoch_and_concurrent_permission_tightening(self) -> None:
        memory = self.create(key="project.private", text="Sensitive alpha content.")
        self.drain("hindsight-primary")
        tokens = TokenRegistry([TokenEntry(token="m4-token-0123456789abcdef", tenant_id="tenant-m4")])
        api = MemoryAPI(self.service, tokens)
        headers = {"Authorization": "Bearer m4-token-0123456789abcdef"}
        ok = api.handle("GET", "/v1/status", headers=headers)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.headers.get("X-Route-Epoch"), "0")
        # Move route to epoch 1 with a real candidate target; old header must be rejected.
        upgrade_id, _ = self.start_candidate()
        self.controller.build_candidate(upgrade_id)
        self.drain("hindsight-b")
        self.controller.verify_candidate(upgrade_id, protocol_probe=valid_probe())
        lease = self.controller.acquire_lease("operator")
        self.controller.switch_active(
            "hindsight-b", lease_id=lease["lease_id"], expected_epoch=0,
            upgrade_id=upgrade_id,
        )
        stale = api.handle(
            "POST", "/v1/search",
            headers={**headers, "X-Route-Epoch": "0"},
            body={"query": "Sensitive alpha content", "scopes": [dict(SCOPE)], "mode": "lexical"},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.body["code"], "stale_route")
        fresh = api.handle(
            "POST", "/v1/search",
            headers={**headers, "X-Route-Epoch": "1"},
            body={"query": "Sensitive alpha content", "scopes": [dict(SCOPE)], "mode": "hybrid"},
        )
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(fresh.headers.get("X-Route-Epoch"), "1")


class BlockingEngine:
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self.entered = entered
        self.release = release

    def capabilities(self) -> EngineCapabilities:
        return EngineCapabilities(version="1.3.2", capabilities={
            "health": True, "retain": True, "recall": True, "document": True, "operation_status": True,
        })

    def recall(self, query, *, scopes, top_k=10) -> EngineRecallResult:
        self.entered.set()
        self.release.wait(timeout=5.0)
        return EngineRecallResult(status=EngineStatus.OK, hits=[])

    def retain(self, document):
        return None

    def read_document_in_bank(self, bank, document_id):
        return None

    def remove_document_in_bank(self, bank, document_id):
        return None


class R4ConcurrencyTest(M4Case):
    def test_old_request_cannot_return_after_tightening_or_switch(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        engine = BlockingEngine(entered, release)
        tokens = TokenRegistry([TokenEntry(token="m4-token-0123456789abcdef", tenant_id="tenant-m4")])
        api = MemoryAPI(self.service, tokens, engine=engine)
        memory = self.create(key="project.secret", text="Sensitive alpha content.")
        self.drain("hindsight-primary")
        headers = {"Authorization": "Bearer m4-token-0123456789abcdef"}
        result: dict = {}

        def run_search() -> None:
            result["response"] = api.handle(
                "POST", "/v1/search", headers=headers,
                body={"query": "Sensitive alpha content", "scopes": [dict(SCOPE)], "mode": "hybrid"},
            )

        thread = threading.Thread(target=run_search)
        thread.start()
        self.assertTrue(entered.wait(timeout=3.0))
        # Permission tightens while the old request is inside the engine call.
        tightened = self.service.set_visibility(
            memory["memory_id"], visibility="private", expected_revision=1,
            reason="tighten", idempotency_key="idem-tighten",
        )
        self.assertEqual(tightened.status_code, 200)
        release.set()
        thread.join(timeout=5.0)
        response = result["response"]
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.body["code"], "stale_route")
        self.assertNotIn("Sensitive alpha content", json.dumps(response.body))
        # Retrying after tightening works with new permission view.
        release.set()
        retry = api.handle(
            "POST", "/v1/search", headers=headers,
            body={"query": "Sensitive alpha content", "scopes": [dict(SCOPE)], "mode": "lexical"},
        )
        self.assertEqual(retry.status_code, 200)


class RecoveryTest(M4Case):
    def test_backup_restore_replays_ledger_increments_and_delete_wins(self) -> None:
        alpha = self.create(key="project.alpha", text="alpha original secret")
        beta = self.create(key="project.beta", text="beta original secret")
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-stale")
        bundle = self.home.parent / "bundle-stale"
        base_cursor = bundle_report["complete_through_audit_rowid"]
        self.assertTrue(manager.verify_bundle(bundle)["ok"])
        # Changes after backup: revise alpha, delete beta, create gamma, privatize alpha.
        self.assertEqual(self.service.revise(
            alpha["memory_id"], {
                "expected_revision": 1, "text": "alpha revised secret",
                "reason": "revise",
            }, idempotency_key="idem-alpha-rev2",
        ).status_code, 201)
        self.assertEqual(self.service.delete(
            beta["memory_id"], expected_revision=1, reason="erase", idempotency_key="idem-beta-del",
        ).status_code, 200)
        gamma_body = self.service.create(
            create_payload(key="project.gamma", text="gamma new content",
                           source={"source_id": "src-gamma", "source_type": "human", "content_hash": HASH}),
            idempotency_key="idem-gamma-create",
        ).body
        self.assertEqual(self.service.set_visibility(
            alpha["memory_id"], visibility="private", expected_revision=2,
            reason="privatize", idempotency_key="idem-alpha-private",
        ).status_code, 200)
        increments = export_increments(self.service, since_audit_rowid=base_cursor)
        (self.home.parent / "increments.json").write_text(
            json.dumps(increments, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        staging = self.home.parent / "staging"
        report = manager.restore_to_staging(
            bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=self.home.parent / "increments.json",
            expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        self.assertGreaterEqual(report["ledger_replayed"], 2)
        self.assertEqual(report["increments"]["memories"], 3)
        self.assertTrue((staging / "VERIFIED.json").is_file())
        self.assertTrue(manager.verify_bundle(bundle)["ok"])
        published_home = self.home.parent / "restored-home"
        published = manager.publish_restored(staging, published_home)
        self.assertTrue(published["verified"])
        with MemoryService.open(published_home) as restored:
            self.assertEqual(restored.get_memory(beta["memory_id"])["status"], "empty")
            beta_text = restored.db.conn.execute(
                "SELECT COALESCE(SUM(LENGTH(text)), 0) FROM revisions WHERE memory_id = ?",
                (beta["memory_id"],),
            ).fetchone()[0]
            self.assertEqual(beta_text, 0)
            fts_beta = restored.db.conn.execute(
                "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (beta["memory_id"],)
            ).fetchone()[0]
            self.assertEqual(fts_beta, 0)
            self.assertEqual(restored.get_memory(gamma_body["memory_id"])["text"], "gamma new content")
            alpha_mem = restored.get_memory(alpha["memory_id"])
            self.assertEqual(alpha_mem["status"], "ok")
            self.assertEqual(alpha_mem.get("visibility", "private"), "private")
            revision_rows = restored.db.conn.execute(
                "SELECT DISTINCT visibility FROM revisions WHERE memory_id = ?", (alpha["memory_id"],)
            ).fetchall()
            self.assertEqual([row["visibility"] for row in revision_rows], ["private"])
            # Outbox carries recovery cleanup/projection events for all targets.
            event_types = {row["event_type"] for row in restored.db.conn.execute(
                "SELECT event_type FROM outbox WHERE payload_json LIKE '%\"recovery\": true%'"
            ).fetchall()}
            self.assertTrue(event_types, "recovery replay should enqueue projection events")
            hidden = restored.db.conn.execute(
                "SELECT text FROM revisions WHERE memory_id = ? AND text LIKE '%beta original%'",
                (beta["memory_id"],),
            ).fetchall()
            self.assertEqual(hidden, [])

    def test_r7_unprovable_restore_point_stays_closed(self) -> None:
        memory = self.create(key="project.r7", text="r7 secret content")
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-r7")
        bundle = self.home.parent / "bundle-r7"
        self.service.delete(memory["memory_id"], expected_revision=1, reason="erase",
                            idempotency_key="idem-r7-del")
        increments = export_increments(
            self.service, since_audit_rowid=bundle_report["complete_through_audit_rowid"]
        )
        # Tampered current ledger must reject restore and leave staging closed.
        tampered = self.home.parent / "tampered-ledger.jsonl"
        lines = (self.home / "deletion-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        parsed = [json.loads(line) for line in lines]
        parsed[0]["memory_id"] = "mem-tampered"
        tampered.write_text("".join(json.dumps(item, sort_keys=True) + "\n" for item in parsed),
                            encoding="utf-8")
        shutil.copy2(self.home / "deletion-ledger.jsonl.head",
                     self.home.parent / "tampered-ledger.jsonl.head")
        staging_fail = self.home.parent / "staging-fail"
        with self.assertRaises(RecoveryError) as exc:
            manager.restore_to_staging(bundle, staging_fail, ledger_path=tampered)
        self.assertEqual(exc.exception.code, "ledger_rejected")
        self.assertFalse((staging_fail / "VERIFIED.json").exists())
        with self.assertRaises(RecoveryError) as publish:
            manager.publish_restored(staging_fail, self.home.parent / "never-published")
        self.assertEqual(publish.exception.code, "restore_not_verified")
        # Missing bundle manifest / corrupted backup also fails closed.
        bad_bundle = self.home.parent / "bundle-bad"
        shutil.copytree(bundle, bad_bundle)
        (bad_bundle / "governance.sqlite3").write_bytes(b"corrupted")
        bad_staging = self.home.parent / "staging-bad"
        with self.assertRaises(RecoveryError) as bad:
            manager.restore_to_staging(bad_bundle, bad_staging)
        self.assertEqual(bad.exception.code, "bundle_rejected")
        self.assertFalse((bad_staging / "VERIFIED.json").exists())
        # Valid current ledger restore replays deletion before opening.
        staging_ok = self.home.parent / "staging-ok"
        report = manager.restore_to_staging(
            bundle, staging_ok, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=increments, expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        self.assertGreaterEqual(report["ledger_replayed"], 1)
        with MemoryService.open(staging_ok) as restored:
            self.assertEqual(restored.get_memory(memory["memory_id"])["status"], "empty")
            self.assertEqual(
                restored.db.conn.execute(
                    "SELECT text FROM revisions WHERE memory_id = ?", (memory["memory_id"],)
                ).fetchone()["text"],
                "",
            )

    def test_increment_chain_tamper_and_base_mismatch_fail_closed(self) -> None:
        memory = self.create(key="project.inc", text="increment original")
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-inc")
        bundle = self.home.parent / "bundle-inc"
        self.service.revise(
            memory["memory_id"], {
                "expected_revision": 1, "text": "increment revised",
                "reason": "revise",
            }, idempotency_key="idem-inc-rev",
        )
        increments = export_increments(self.service, since_audit_rowid=bundle_report["complete_through_audit_rowid"])
        tampered = json.loads(json.dumps(increments))
        tampered["records"][0]["snapshot"]["memory"]["current_revision"] = 99
        staging = self.home.parent / "staging-inc-tamper"
        with self.assertRaises(RecoveryError) as exc:
            manager.restore_to_staging(bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
                                       increments=tampered,
                                       expected_final_audit_rowid=self.audit_cursor())
        self.assertIn(exc.exception.code, ("increment_digest_mismatch", "increment_chain_mismatch"))
        self.assertFalse((staging / "VERIFIED.json").exists())
        # Base mismatch: export since a wrong cursor.
        wrong = export_increments(self.service, since_audit_rowid=0)
        staging_base = self.home.parent / "staging-inc-base"
        with self.assertRaises(RecoveryError) as base_exc:
            manager.restore_to_staging(
                bundle, staging_base, ledger_path=self.home / "deletion-ledger.jsonl",
                increments=wrong, expected_final_audit_rowid=self.audit_cursor(),
            )
        self.assertIn(base_exc.exception.code, ("increment_base_mismatch", "increment_audit_gap"))
        self.assertFalse((staging_base / "VERIFIED.json").exists())

    def test_restore_requires_current_ledger_and_increments(self) -> None:
        memory = self.create(key="project.proof", text="proof required content")
        manager = RecoveryManager(self.service)
        report = manager.create_backup_bundle(self.home.parent / "bundle-proof")
        bundle = self.home.parent / "bundle-proof"
        self.service.delete(memory["memory_id"], expected_revision=1, reason="erase",
                            idempotency_key="idem-proof-del")
        no_ledger = self.home.parent / "staging-no-ledger"
        with self.assertRaises(RecoveryError) as exc:
            manager.restore_to_staging(bundle, no_ledger)
        self.assertEqual(exc.exception.code, "ledger_required")
        self.assertFalse((no_ledger / "VERIFIED.json").exists())
        no_increments = self.home.parent / "staging-no-increments"
        with self.assertRaises(RecoveryError) as inc_exc:
            manager.restore_to_staging(
                bundle, no_increments, ledger_path=self.home / "deletion-ledger.jsonl"
            )
        self.assertEqual(inc_exc.exception.code, "increments_required")
        self.assertFalse((no_increments / "VERIFIED.json").exists())
        increments = export_increments(
            self.service, since_audit_rowid=report["complete_through_audit_rowid"]
        )
        no_cursor = self.home.parent / "staging-no-cursor"
        with self.assertRaises(RecoveryError) as cursor_exc:
            manager.restore_to_staging(
                bundle, no_cursor, ledger_path=self.home / "deletion-ledger.jsonl",
                increments=increments,
            )
        self.assertEqual(cursor_exc.exception.code, "source_cursor_required")
        self.assertFalse((no_cursor / "VERIFIED.json").exists())

    def test_restore_preserves_idempotency_receipts(self) -> None:
        base = self.create(key="project.base", text="base memory before backup")
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-idem")
        bundle = self.home.parent / "bundle-idem"
        new_payload = create_payload(
            key="project.new", text="new memory after backup",
            source={"source_id": "src-idem-new", "source_type": "human", "content_hash": HASH},
        )
        created = self.service.create(new_payload, idempotency_key="idem-create-new")
        self.assertEqual(created.status_code, 201)
        deleted = self.service.delete(
            base["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-delete-base",
        )
        self.assertEqual(deleted.status_code, 200)
        increments = export_increments(
            self.service, since_audit_rowid=bundle_report["complete_through_audit_rowid"]
        )
        self.assertGreaterEqual(len(increments["idempotency_rows"]), 2)
        report = manager.restore_to_staging(
            bundle, self.home.parent / "staging-idem",
            ledger_path=self.home / "deletion-ledger.jsonl", increments=increments,
            expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        self.assertGreaterEqual(report["increments"]["idempotency_rows"], 2)
        published = self.home.parent / "published-idem"
        manager.publish_restored(self.home.parent / "staging-idem", published)
        with MemoryService.open(published) as restored:
            replay_create = restored.create(new_payload, idempotency_key="idem-create-new")
            self.assertTrue(replay_create.replayed)
            self.assertEqual(replay_create.status_code, 201)
            self.assertEqual(replay_create.body["memory_id"], created.body["memory_id"])
            replay_delete = restored.delete(
                base["memory_id"], expected_revision=1, reason="erase",
                idempotency_key="idem-delete-base",
            )
            self.assertTrue(replay_delete.replayed)
            self.assertEqual(replay_delete.status_code, 200)
            self.assertTrue(replay_delete.body["deleted"])

    def test_restore_revoke_cleans_engine_projection(self) -> None:
        memory = self.create(key="project.revoked", text="revoked after backup")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-revoke")
        bundle = self.home.parent / "bundle-revoke"
        revoked = self.service.revoke(
            memory["memory_id"], {"expected_revision": 1, "reason": "no longer true"},
            idempotency_key="idem-revoke-after-backup",
        )
        self.assertEqual(revoked.status_code, 200)
        increments = export_increments(
            self.service, since_audit_rowid=bundle_report["complete_through_audit_rowid"]
        )
        staging = self.home.parent / "staging-revoke"
        report = manager.restore_to_staging(
            bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=increments, expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        published = self.home.parent / "published-revoke"
        manager.publish_restored(staging, published)
        with MemoryService.open(published) as restored:
            self.assertEqual(restored.get_memory(memory["memory_id"])["reason"], "memory_revoked")
            map_row = restored.db.conn.execute(
                "SELECT status FROM projection_map WHERE memory_id = ? AND target_id = 'hindsight-primary'",
                (memory["memory_id"],),
            ).fetchone()
            self.assertEqual(map_row["status"], "deleted")
            sync = ProjectionSync(restored, target_id="hindsight-primary")
            materialized = sync.materialize()
            self.assertGreaterEqual(materialized["jobs_created"], 1)
            cleanup_jobs = restored.db.conn.execute(
                "SELECT COUNT(*) FROM projection_jobs WHERE target_id = 'hindsight-primary'"
                " AND operation = 'delete_document' AND memory_id = ?",
                (memory["memory_id"],),
            ).fetchone()[0]
            self.assertGreaterEqual(cleanup_jobs, 1)
            # A stale delete/revoke cleanup state without any job must fail reconcile.
            restored.db.conn.execute(
                "DELETE FROM projection_jobs WHERE target_id = 'hindsight-primary'"
                " AND operation = 'delete_document' AND memory_id = ?",
                (memory["memory_id"],),
            )
            restored.db.conn.commit()
            reconcile = UpgradeController(restored).reconcile("hindsight-primary")
            self.assertFalse(reconcile["ready"])
            self.assertTrue(reconcile["cleanup_missing"])

    def test_live_privatise_hides_old_revision_from_limited_history(self) -> None:
        memory = self.create(key="project.private-history", text="alpha original secret")
        changed = self.service.set_visibility(
            memory["memory_id"], visibility="private", expected_revision=1,
            reason="tighten", idempotency_key="idem-private-history",
        )
        self.assertEqual(changed.status_code, 200)
        visibilities = {
            row["visibility"] for row in self.service.db.conn.execute(
                "SELECT visibility FROM revisions WHERE memory_id = ?", (memory["memory_id"],)
            ).fetchall()
        }
        self.assertEqual(visibilities, {"private"})
        with self.assertRaises(NotFound):
            self.service.history(memory["memory_id"], can_read_private=False)
        owner_history = self.service.history(memory["memory_id"], can_read_private=True)
        self.assertEqual(len(owner_history["revisions"]), 2)


    def test_restore_preserves_republish_after_privatise(self) -> None:
        memory = self.create(key="project.republish", text="public content before privacy")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-republish")
        bundle = self.home.parent / "bundle-republish"
        base_cursor = bundle_report["complete_through_audit_rowid"]
        private = self.service.set_visibility(
            memory["memory_id"], visibility="private", expected_revision=1,
            reason="privatize", idempotency_key="idem-republish-private",
        )
        self.assertEqual(private.status_code, 200)
        republished = self.service.set_visibility(
            memory["memory_id"], visibility="public", expected_revision=2,
            reason="republish", idempotency_key="idem-republish-public",
        )
        self.assertEqual(republished.status_code, 200)
        live = self.service.get_memory(memory["memory_id"])
        self.assertEqual(live["status"], "ok")
        self.assertEqual(live.get("visibility", "private"), "public")
        increments = export_increments(self.service, since_audit_rowid=base_cursor)
        staging = self.home.parent / "staging-republish"
        report = manager.restore_to_staging(
            bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=increments, expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        published = self.home.parent / "published-republish"
        manager.publish_restored(staging, published)
        with MemoryService.open(published) as restored:
            restored_mem = restored.get_memory(memory["memory_id"])
            self.assertEqual(restored_mem["status"], "ok")
            self.assertEqual(restored_mem.get("visibility", "private"), "public")
            revisions = restored.db.conn.execute(
                "SELECT revision, status, visibility FROM revisions"
                " WHERE memory_id = ? ORDER BY revision", (memory["memory_id"],)
            ).fetchall()
            self.assertEqual(
                [(row["revision"], row["status"], row["visibility"]) for row in revisions],
                [(1, "superseded", "private"), (2, "superseded", "private"),
                 (3, "active", "public")],
            )
            fts_rows = restored.db.conn.execute(
                "SELECT revision FROM revision_fts WHERE memory_id = ?", (memory["memory_id"],)
            ).fetchall()
            self.assertEqual([int(row["revision"]) for row in fts_rows], [3])
            sync = ProjectionSync(restored, target_id="hindsight-primary")
            materialized = sync.materialize()
            self.assertGreaterEqual(materialized["jobs_created"], 1)
            index_jobs = restored.db.conn.execute(
                "SELECT revision FROM projection_jobs WHERE target_id = 'hindsight-primary'"
                " AND operation = 'index_revision' AND memory_id = ? AND status = 'pending'",
                (memory["memory_id"],),
            ).fetchall()
            self.assertEqual([int(row["revision"]) for row in index_jobs], [3])

    def test_restore_preserves_republish_when_backup_after_privatise(self) -> None:
        memory = self.create(key="project.republish-late", text="public content before privacy")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        private = self.service.set_visibility(
            memory["memory_id"], visibility="private", expected_revision=1,
            reason="privatize before backup", idempotency_key="idem-republish-late-private",
        )
        self.assertEqual(private.status_code, 200)
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-republish-late")
        bundle = self.home.parent / "bundle-republish-late"
        base_cursor = bundle_report["complete_through_audit_rowid"]
        republished = self.service.set_visibility(
            memory["memory_id"], visibility="public", expected_revision=2,
            reason="republish after backup", idempotency_key="idem-republish-late-public",
        )
        self.assertEqual(republished.status_code, 200)
        increments = export_increments(self.service, since_audit_rowid=base_cursor)
        staging = self.home.parent / "staging-republish-late"
        report = manager.restore_to_staging(
            bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=increments, expected_final_audit_rowid=self.audit_cursor(),
        )
        self.assertTrue(report["verified"])
        published = self.home.parent / "published-republish-late"
        manager.publish_restored(staging, published)
        with MemoryService.open(published) as restored:
            restored_mem = restored.get_memory(memory["memory_id"])
            self.assertEqual(restored_mem["status"], "ok")
            self.assertEqual(restored_mem.get("visibility", "private"), "public")
            revisions = restored.db.conn.execute(
                "SELECT revision, status, visibility FROM revisions"
                " WHERE memory_id = ? ORDER BY revision", (memory["memory_id"],)
            ).fetchall()
            self.assertEqual(
                [(row["revision"], row["status"], row["visibility"]) for row in revisions],
                [(1, "superseded", "private"), (2, "superseded", "private"),
                 (3, "active", "public")],
            )
            sync = ProjectionSync(restored, target_id="hindsight-primary")
            sync.materialize()
            index_jobs = restored.db.conn.execute(
                "SELECT revision FROM projection_jobs WHERE target_id = 'hindsight-primary'"
                " AND operation = 'index_revision' AND memory_id = ? AND status = 'pending'",
                (memory["memory_id"],),
            ).fetchall()
            self.assertEqual([int(row["revision"]) for row in index_jobs], [3])

    def test_restore_rejects_stale_increments_missing_post_backup_write(self) -> None:
        memory = self.create(key="project.base-stale", text="base before backup")
        manager = RecoveryManager(self.service)
        bundle_report = manager.create_backup_bundle(self.home.parent / "bundle-stale-inc")
        bundle = self.home.parent / "bundle-stale-inc"
        base_cursor = bundle_report["complete_through_audit_rowid"]
        stale = export_increments(self.service, since_audit_rowid=base_cursor)
        self.assertEqual(stale["final_audit_rowid"], base_cursor)
        new_memory = self.create(key="project.post-backup", text="written after increment export")
        source_cursor = self.audit_cursor()
        self.assertGreater(source_cursor, stale["final_audit_rowid"])
        staging = self.home.parent / "staging-stale-inc"
        with self.assertRaises(RecoveryError) as exc:
            manager.restore_to_staging(
                bundle, staging, ledger_path=self.home / "deletion-ledger.jsonl",
                increments=stale, expected_final_audit_rowid=source_cursor,
            )
        self.assertEqual(exc.exception.code, "increment_stale")
        self.assertFalse((staging / "VERIFIED.json").exists())
        # Fresh increments exported to the source cursor restore the new write.
        fresh = export_increments(self.service, since_audit_rowid=base_cursor)
        self.assertEqual(fresh["final_audit_rowid"], source_cursor)
        fresh_staging = self.home.parent / "staging-fresh-inc"
        report = manager.restore_to_staging(
            bundle, fresh_staging, ledger_path=self.home / "deletion-ledger.jsonl",
            increments=fresh, expected_final_audit_rowid=source_cursor,
        )
        self.assertTrue(report["verified"])
        self.assertEqual(report["increments"]["memories"], 1)
        published = self.home.parent / "published-fresh-inc"
        manager.publish_restored(fresh_staging, published)
        with MemoryService.open(published) as restored:
            self.assertEqual(
                restored.get_memory(new_memory["memory_id"])["text"],
                "written after increment export",
            )
            self.assertEqual(restored.get_memory(memory["memory_id"])["status"], "ok")


class UpgradeGuardTest(M4Case):
    def test_resweep_requeues_dead_letter_cleanup_and_unblocks_switch(self) -> None:
        memory = self.create(key="project.cleanup", text="cleanup dead letter")
        self.assertEqual(self.drain("hindsight-primary"), 1)
        self.service.delete(
            memory["memory_id"], expected_revision=1, reason="erase",
            idempotency_key="idem-cleanup-delete",
        )
        sync = self.sync("hindsight-primary")
        sync.materialize()
        job = self.service.db.conn.execute(
            "SELECT job_id FROM projection_jobs WHERE target_id = 'hindsight-primary'"
            " AND operation = 'delete_document' AND memory_id = ? AND status = 'pending'",
            (memory["memory_id"],),
        ).fetchone()
        self.assertIsNotNone(job)
        self.service.db.conn.execute(
            "UPDATE projection_jobs SET status = 'dead_letter', attempt = 10 WHERE job_id = ?",
            (job["job_id"],),
        )
        self.service.db.conn.commit()
        sweep = self.controller.resweep_cleanup("hindsight-primary")
        self.assertGreaterEqual(sweep["cleanup_jobs_requeued"], 1)
        self.assertEqual(sweep["cleanup_jobs_created"], 0)
        self.assertGreaterEqual(self.drain("hindsight-primary"), 1)
        wm = self.controller.watermark("hindsight-primary")
        self.assertEqual(wm["dead_letter_jobs"], 0)
        self.assertEqual(wm["cleanup_pending"], 0)
        self.assertTrue(wm["caught_up"])
        self.assertTrue(self.controller.reconcile("hindsight-primary")["ready"])

    def test_direct_switch_without_upgrade_id_rejected(self) -> None:
        self.create(key="project.base-switch", text="production stays")
        self.drain("hindsight-primary")
        release_id = "rel-cross-9.9.9"
        self.controller.register_release(make_release_manifest(
            release_id, upstream_version="9.9.9",
            validation={"cross_version_approved": True},
        ))
        _, evidence = self.backup_evidence("backup-cross-switch")
        run = self.controller.create_upgrade(
            release_id, "hindsight-cross", baseline_target_id="hindsight-primary",
            storage_id="storage-cross", endpoint_id="endpoint-cross",
            backup_evidence=evidence,
        )
        self.controller.build_candidate(run["upgrade_id"])
        self.drain("hindsight-cross")
        lease = self.controller.acquire_lease("operator")
        with self.assertRaises(UpgradeError) as exc:
            self.controller.switch_active(
                "hindsight-cross", lease_id=lease["lease_id"], expected_epoch=0
            )
        self.assertEqual(exc.exception.code, "upgrade_required")
        self.assertEqual(self.controller.current_route()["active_target_id"], "hindsight-primary")

    def test_create_upgrade_rejects_fabricated_backup_evidence(self) -> None:
        self.create(key="project.evidence", text="evidence matters")
        release_b = "rel-hindsight-1.3.2-evidence"
        self.controller.register_release(make_release_manifest(release_b))
        fabricated = {
            "integrity_ok": True,
            "ledger_seq": 0,
            "sha256": "0" * 64,
            "bundle_path": str(self.home.parent / "does-not-exist"),
        }
        with self.assertRaises(UpgradeError) as exc:
            self.controller.create_upgrade(
                release_b, "hindsight-evidence", baseline_target_id="hindsight-primary",
                storage_id="storage-evidence", endpoint_id="endpoint-evidence",
                backup_evidence=fabricated,
            )
        self.assertEqual(exc.exception.code, "backup_required")
        report, evidence = self.backup_evidence("backup-evidence")
        bad_sha = dict(evidence)
        bad_sha["sha256"] = "0" * 64
        with self.assertRaises(UpgradeError) as sha_exc:
            self.controller.create_upgrade(
                release_b, "hindsight-evidence", baseline_target_id="hindsight-primary",
                storage_id="storage-evidence", endpoint_id="endpoint-evidence",
                backup_evidence=bad_sha,
            )
        self.assertEqual(sha_exc.exception.code, "backup_required")
        good = self.controller.create_upgrade(
            release_b, "hindsight-evidence", baseline_target_id="hindsight-primary",
            storage_id="storage-evidence", endpoint_id="endpoint-evidence",
            backup_evidence=evidence,
        )
        self.assertEqual(good["detail"]["backup"]["sha256"], report["backup_sha256"])


class MigrationTransactionTest(unittest.TestCase):
    def test_v4_migration_rolls_back_schema_on_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memory-service-m4-mig-") as tmp:
            path = pathlib.Path(tmp) / "governance.sqlite3"
            database = Database(path)
            with mock.patch.object(Database, "_post_migrate_v4", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    database.open()
            database.close()
            conn = sqlite3.connect(str(path))
            try:
                tables = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
                version = conn.execute("PRAGMA user_version").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(tables, [])
            self.assertEqual(version, 0)


if __name__ == "__main__":
    unittest.main()

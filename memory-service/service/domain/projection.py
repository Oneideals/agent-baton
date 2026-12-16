"""Durable projection jobs, leases and generations (M3).

The Memory Service is the only writer of the governance database.  This module
materializes transactional outbox events into idempotent projection jobs and
implements the M0.7 internal Worker protocol (claim / complete / fail /
heartbeat) with leases, attempts, dead letters and engine generations.  A full
rebuild bumps the generation and writes a fresh Hindsight bank from the
authoritative revisions; old-generation completions are always rejected.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any, Callable

from adapters.hindsight.banks import bank_for_scope, document_id_for
from service import ids

ENGINE = "hindsight"
DEFAULT_TARGET = "hindsight-primary"


class ProjectionError(Exception):
    def __init__(self, code: str, message: str, *, status_code: int = 409, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable

    def body(self, request_id: str) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "request_id": request_id,
        }


class ProjectionSync:
    def __init__(
        self,
        service,
        *,
        engine: str = ENGINE,
        target_id: str = DEFAULT_TARGET,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.service = service
        self.db = service.db
        self.engine = engine
        self.target_id = target_id
        self.clock = clock or time.time

    # -- target and generation --------------------------------------------
    def _ensure_target(self, conn, target_id: str | None = None) -> int:
        target = target_id or self.target_id
        row = conn.execute(
            "SELECT generation FROM engine_targets WHERE target_id = ?", (target,)
        ).fetchone()
        if row is not None:
            return int(row["generation"])
        now = ids.utcnow()
        conn.execute(
            "INSERT INTO engine_targets (target_id, engine, generation, updated_at, status, role, created_at)"
            " VALUES (?, ?, 1, ?, 'active', ?, ?)",
            (target, self.engine, now, "primary" if target == DEFAULT_TARGET else "secondary", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO target_watermarks"
            " (target_id, baseline_seq, baseline_complete, rebuild_generation, head_seq, applied_seq, updated_at)"
            " VALUES (?, 0, 1, NULL, 0, 0, ?)",
            (target, now),
        )
        return 1

    def _target_row(self, conn, target_id: str, *, for_claim: bool = False):
        row = conn.execute(
            "SELECT target_id, engine, generation, status FROM engine_targets WHERE target_id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            raise ProjectionError("target_not_found", f"unknown target {target_id}", status_code=404)
        status = str(row["status"] or "active")
        if for_claim and status == "paused":
            raise ProjectionError("target_paused", f"target {target_id} is paused", status_code=409, retryable=True)
        if for_claim and status == "retired":
            raise ProjectionError("target_retired", f"target {target_id} is retired", status_code=410)
        return row

    def _target_generation(self, conn, target_id: str, *, for_claim: bool = False) -> int:
        return int(self._target_row(conn, target_id, for_claim=for_claim)["generation"])

    def generation(self) -> int:
        with self.db.transaction() as conn:
            return self._ensure_target(conn)

    def bump_generation(self) -> int:
        now = ids.utcnow()
        with self.db.transaction() as conn:
            current = self._ensure_target(conn)
            new_generation = current + 1
            conn.execute(
                "UPDATE engine_targets SET generation = ?, updated_at = ? WHERE target_id = ?",
                (new_generation, now, self.target_id),
            )
            conn.execute(
                "UPDATE projection_jobs SET status = 'cancelled', updated_at = ?, done_at = ?,"
                " worker_id = NULL, lease_id = NULL, lease_until = NULL"
                " WHERE target_id = ? AND generation = ? AND status IN ('pending', 'in_flight')",
                (now, now, self.target_id, current),
            )
            return new_generation

    # -- outbox materialization -------------------------------------------
    @staticmethod
    def _job_id(event_id: str, target_id: str, generation: int, operation: str, memory_id: str, revision: int | None, suffix: str = "") -> str:
        material = f"{event_id}\x1f{target_id}\x1f{generation}\x1f{operation}\x1f{memory_id}\x1f{revision}\x1f{suffix}"
        return "job_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]

    def _source_ids(self, conn, memory_id: str, revision: int) -> list[str]:
        rows = conn.execute(
            "SELECT source_id FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id",
            (memory_id, revision),
        ).fetchall()
        return [row["source_id"] for row in rows]

    def _insert_job(
        self,
        conn,
        *,
        event_id: str,
        generation: int,
        operation: str,
        memory_id: str,
        revision: int | None,
        projection_version: int,
        bank: str,
        document_id: str | None,
        text: str,
        metadata: dict,
        now: str,
        now_epoch: float,
        available_at: float | None = None,
        max_attempts: int = 10,
        target_id: str | None = None,
        source_event_id: str | None = None,
    ) -> str:
        target = target_id or self.target_id
        job_id = self._job_id(event_id, target, generation, operation, memory_id, revision)
        conn.execute(
            "INSERT OR IGNORE INTO projection_jobs"
            " (job_id, event_id, source_event_id, target_id, generation, operation, memory_id, revision,"
            "  projection_version, bank, document_id, text, metadata_json, status, attempt,"
            "  max_attempts, available_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?)",
            (
                job_id, event_id, source_event_id, target, generation, operation, memory_id, revision,
                int(projection_version), bank, document_id, text,
                json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                int(max_attempts), now_epoch if available_at is None else float(available_at), now, now,
            ),
        )
        return job_id

    def _upsert_index_map(
        self,
        conn,
        *,
        target_id: str,
        memory_id: str,
        revision: int,
        bank: str,
        document_id: str,
        projection_version: int,
    ) -> None:
        conn.execute(
            "INSERT INTO projection_map"
            " (memory_id, revision, engine, target_id, bank, document_id, status, projection_version, indexed_at, last_error)"
            " VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL)"
            " ON CONFLICT(memory_id, revision, engine, target_id) DO UPDATE SET"
            " bank = excluded.bank, document_id = excluded.document_id,"
            " projection_version = MAX(projection_map.projection_version, excluded.projection_version),"
            " status = CASE WHEN projection_map.status = 'indexed' AND projection_map.bank = excluded.bank"
            "               THEN 'indexed' ELSE 'pending' END,"
            " indexed_at = CASE WHEN projection_map.status = 'indexed' AND projection_map.bank = excluded.bank"
            "               THEN projection_map.indexed_at ELSE NULL END,"
            " last_error = CASE WHEN projection_map.status = 'indexed' AND projection_map.bank = excluded.bank"
            "               THEN projection_map.last_error ELSE NULL END",
            (memory_id, revision, self.engine, target_id, bank, document_id,
             int(projection_version)),
        )

    def _mark_map_skipped(self, conn, *, target_id: str, memory_id: str, revision: int,
                          projection_version: int) -> None:
        conn.execute(
            "INSERT INTO projection_map"
            " (memory_id, revision, engine, target_id, bank, document_id, status, projection_version, indexed_at, last_error)"
            " VALUES (?, ?, ?, ?, NULL, NULL, 'skipped', ?, NULL, 'source_policy_excluded')"
            " ON CONFLICT(memory_id, revision, engine, target_id) DO UPDATE SET"
            " status = 'skipped', bank = NULL, document_id = NULL, indexed_at = NULL,"
            " last_error = 'source_policy_excluded',"
            " projection_version = MAX(projection_map.projection_version, excluded.projection_version)",
            (memory_id, revision, self.engine, target_id, int(projection_version)),
        )

    def _index_job_for_revision(self, conn, generation: int, event_id: str, memory_row, revision_row, projection_version: int, now: str, now_epoch: float, target_id: str | None = None) -> str | None:
        target = target_id or self.target_id
        if memory_row["deleted_at"] is not None:
            return None
        if memory_row["projection_status"] in ("revoked", "deleted", "empty"):
            return None
        if revision_row["visibility"] != "public" or revision_row["status"] not in ("active", "superseded"):
            return None
        if not revision_row["text"]:
            return None
        tenant_id, scope_id = memory_row["tenant_id"], memory_row["scope_id"]
        bank = bank_for_scope(tenant_id, scope_id, generation)
        document_id = document_id_for(memory_row["memory_id"], revision_row["revision"])
        source_ids = self._source_ids(conn, memory_row["memory_id"], revision_row["revision"])
        metadata = {
            "memory_id": memory_row["memory_id"],
            "revision": str(revision_row["revision"]),
            "tenant_id": tenant_id,
            "scope_id": scope_id,
            "bank": bank,
            "document_id": document_id,
            "generation": str(generation),
            "projection_version": str(projection_version),
            "category": revision_row["category"],
            "source_id": source_ids[0] if source_ids else "src_missing",
            "source_ids": ",".join(source_ids),
            "event_time": revision_row["event_time"] or "",
            "valid_from": revision_row["valid_from"] or "",
            "recorded_at": revision_row["recorded_at"] or "",
            "content_hash": revision_row["content_hash"],
        }
        job_id = self._insert_job(
            conn,
            event_id=event_id,
            generation=generation,
            operation="index_revision",
            memory_id=memory_row["memory_id"],
            revision=int(revision_row["revision"]),
            projection_version=projection_version,
            bank=bank,
            document_id=document_id,
            text=revision_row["text"],
            metadata=metadata,
            now=now,
            now_epoch=now_epoch,
            target_id=target,
        )
        self._upsert_index_map(
            conn,
            target_id=target,
            memory_id=memory_row["memory_id"],
            revision=int(revision_row["revision"]),
            bank=bank,
            document_id=document_id,
            projection_version=projection_version,
        )
        return job_id

    @staticmethod
    def _looks_like_bank(value: str | None) -> bool:
        if not isinstance(value, str) or not value.startswith("ms-"):
            return False
        tail = value[3:]
        return len(tail) == 32 and all(ch in "0123456789abcdef" for ch in tail)

    def _delete_coordinates(self, row, generation: int) -> tuple[str, str]:
        revision = int(row["revision"])
        raw_bank = row["bank"]
        if self._looks_like_bank(raw_bank):
            bank = str(raw_bank)
        else:
            bank = bank_for_scope(row["tenant_id"], row["scope_id"], generation)
        document_id = row["document_id"] or document_id_for(row["memory_id"], revision)
        return bank, document_id

    def _delete_jobs_for_memory(self, conn, generation: int, event_id: str, memory_id: str, now: str, now_epoch: float, target_id: str | None = None) -> list[str]:
        target = target_id or self.target_id
        rows = conn.execute(
            "SELECT pm.memory_id, pm.revision, pm.bank, pm.document_id, pm.projection_version,"
            "       m.tenant_id, m.scope_id"
            " FROM projection_map pm JOIN memories m ON m.memory_id = pm.memory_id"
            " WHERE pm.memory_id = ? AND pm.engine = ? AND pm.target_id = ?"
            "   AND pm.status IN ('deleted', 'failed')"
            " ORDER BY pm.revision",
            (memory_id, self.engine, target),
        ).fetchall()
        job_ids: list[str] = []
        for row in rows:
            revision = int(row["revision"])
            bank, document_id = self._delete_coordinates(row, generation)
            existing = conn.execute(
                "SELECT job_id FROM projection_jobs WHERE target_id = ? AND generation = ?"
                " AND operation = 'delete_document' AND memory_id = ? AND revision = ?"
                " AND bank = ? AND document_id = ?"
                " AND status IN ('pending', 'in_flight') ORDER BY job_id LIMIT 1",
                (target, generation, memory_id, revision, bank, document_id),
            ).fetchone()
            if existing is not None:
                job_ids.append(existing["job_id"])
                continue
            completed = conn.execute(
                "SELECT job_id FROM projection_jobs WHERE target_id = ? AND generation = ?"
                " AND operation = 'delete_document' AND memory_id = ? AND revision = ?"
                " AND bank = ? AND document_id = ? AND status = 'deleted' ORDER BY job_id LIMIT 1",
                (target, generation, memory_id, revision, bank, document_id),
            ).fetchone()
            if completed is not None:
                continue
            job_ids.append(
                self._insert_job(
                    conn,
                    event_id=event_id,
                    generation=generation,
                    operation="delete_document",
                    memory_id=memory_id,
                    revision=revision,
                    projection_version=int(row["projection_version"] or 1),
                    bank=bank,
                    document_id=document_id,
                    text="",
                    metadata={"memory_id": memory_id, "revision": str(revision), "bank": bank, "document_id": document_id, "generation": str(generation)},
                    now=now,
                    now_epoch=now_epoch,
                    target_id=target,
                )
            )
        return job_ids

    @staticmethod
    def _outbox_exists(conn, event_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM outbox WHERE event_id = ?", (event_id,)
        ).fetchone() is not None

    def _finalize_event(self, conn, event_id: str, generation: int, now: str, target_id: str | None = None) -> None:
        # Synthetic cleanup/rebuild jobs have no outbox row and therefore no
        # delivery record; writing one would violate delivery's outbox FK.
        if not self._outbox_exists(conn, event_id):
            return
        target = target_id or self.target_id
        rows = conn.execute(
            "SELECT status FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND (event_id = ? OR source_event_id = ?)",
            (target, generation, event_id, event_id),
        ).fetchall()
        if not rows:
            delivery_status = "done"
        else:
            statuses = {row["status"] for row in rows}
            if statuses & {"pending", "in_flight"}:
                delivery_status = "pending"
            elif statuses & {"failed", "dead_letter"}:
                delivery_status = "dead_letter" if "dead_letter" in statuses else "failed"
            else:
                delivery_status = "done"
        conn.execute(
            "INSERT INTO delivery (event_id, consumer, status, attempts, last_error, updated_at)"
            " VALUES (?, ?, ?, 1, NULL, ?)"
            " ON CONFLICT(event_id, consumer) DO UPDATE SET status = excluded.status, updated_at = excluded.updated_at",
            (event_id, target, delivery_status, now),
        )
        if delivery_status != "done":
            return
        # The global outbox event may only be marked done when every target
        # that was subscribed when the event was written has delivered it.
        # A candidate created later starts from a baseline watermark and is
        # intentionally not expected to replay earlier outbox events.
        event_row = conn.execute(
            "SELECT rowid AS seq FROM outbox WHERE event_id = ?", (event_id,)
        ).fetchone()
        if event_row is None:
            return
        seq = int(event_row["seq"])
        targets = conn.execute(
            "SELECT t.target_id, COALESCE(w.baseline_seq, 0) AS baseline_seq"
            " FROM engine_targets t LEFT JOIN target_watermarks w ON w.target_id = t.target_id"
            " WHERE t.status != 'retired'"
        ).fetchall()
        all_delivered = True
        for item in targets:
            if seq <= int(item["baseline_seq"] or 0):
                continue
            delivered = conn.execute(
                "SELECT status FROM delivery WHERE event_id = ? AND consumer = ?",
                (event_id, item["target_id"]),
            ).fetchone()
            if delivered is None or delivered["status"] != "done":
                all_delivered = False
                break
        if all_delivered:
            conn.execute(
                "UPDATE outbox SET done_at = COALESCE(done_at, ?) WHERE event_id = ?",
                (now, event_id),
            )

    def materialize(self, limit: int = 500, target_id: str | None = None) -> dict:
        target = target_id or self.target_id
        now_epoch = float(self.clock())
        now = ids.utcnow()
        created = 0
        events = 0
        with self.db.transaction() as conn:
            generation = self._ensure_target(conn, target)
            wm = conn.execute(
                "SELECT baseline_seq FROM target_watermarks WHERE target_id = ?", (target,)
            ).fetchone()
            baseline = int(wm["baseline_seq"]) if wm is not None else 0
            rows = conn.execute(
                "SELECT o.rowid AS seq, o.* FROM outbox o"
                " WHERE o.rowid > ?"
                "   AND NOT EXISTS (SELECT 1 FROM delivery d"
                "       WHERE d.event_id = o.event_id AND d.consumer = ?)"
                " ORDER BY o.rowid LIMIT ?",
                (baseline, target, int(limit)),
            ).fetchall()
            for event in rows:
                events += 1
                try:
                    payload = json.loads(event["payload_json"] or "{}")
                except (TypeError, ValueError):
                    payload = {}
                event_id = event["event_id"]
                event_type = event["event_type"]
                memory_id = str(payload.get("memory_id") or event["aggregate_id"])
                before = int(conn.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE event_id = ? AND target_id = ? AND generation = ?",
                    (event_id, target, generation),
                ).fetchone()[0])
                if event_type in ("memory.revision.created", "memory.visibility.changed"):
                    skip_shared = bool(payload.get("skip_shared"))
                    if not skip_shared and payload.get("visibility", "public") == "public":
                        memory_row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
                        revision = payload.get("revision")
                        revision_row = conn.execute(
                            "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?",
                            (memory_id, revision),
                        ).fetchone()
                        if memory_row is not None and revision_row is not None:
                            self._index_job_for_revision(
                                conn, generation, event_id, memory_row, revision_row,
                                int(payload.get("projection_version") or memory_row["projection_version"] or 1),
                                now, now_epoch, target_id=target,
                            )
                    elif event_type == "memory.visibility.changed" and skip_shared:
                        self._delete_jobs_for_memory(conn, generation, event_id, memory_id, now, now_epoch, target_id=target)
                elif event_type in ("memory.revoked", "memory.deleted"):
                    self._delete_jobs_for_memory(conn, generation, event_id, memory_id, now, now_epoch, target_id=target)
                after = int(conn.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE event_id = ? AND target_id = ? AND generation = ?",
                    (event_id, target, generation),
                ).fetchone()[0])
                created += max(0, after - before)
                self._finalize_event(conn, event_id, generation, now, target_id=target)
        return {"target_id": target, "events": events, "jobs_created": created}

    # -- worker protocol ---------------------------------------------------
    def _get_generation(self, conn, target_id: str | None = None) -> int:
        return self._ensure_target(conn, target_id)

    @staticmethod
    def _job_view(row) -> dict[str, Any]:
        metadata = {}
        try:
            parsed = json.loads(row["metadata_json"] or "{}")
            if isinstance(parsed, dict):
                metadata = parsed
        except (TypeError, ValueError):
            metadata = {}
        lease_until = None
        if row["lease_until"] is not None:
            from datetime import datetime, timezone
            lease_until = datetime.fromtimestamp(float(row["lease_until"]), timezone.utc).isoformat()
        source_ids = []
        raw_sources = metadata.get("source_ids", "")
        if isinstance(raw_sources, str) and raw_sources:
            source_ids = [item for item in raw_sources.split(",") if item]
        return {
            "job_id": row["job_id"],
            "event_id": row["event_id"],
            "target_id": row["target_id"],
            "generation": int(row["generation"]),
            "operation": row["operation"],
            "memory_id": row["memory_id"],
            "revision": int(row["revision"]) if row["revision"] is not None else None,
            "projection_version": int(row["projection_version"]),
            "bank": row["bank"],
            "document_id": row["document_id"],
            "text": row["text"],
            "source_ids": source_ids,
            "metadata": metadata,
            "status": row["status"],
            "attempt": int(row["attempt"]),
            "lease_id": row["lease_id"],
            "lease_until": lease_until,
            "last_error": row["last_error"],
        }

    def claim(
        self,
        *,
        worker_id: str,
        target_id: str,
        generation: int,
        limit: int = 8,
        lease_seconds: float = 120.0,
    ) -> dict:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ProjectionError("invalid_request", "worker_id is required", status_code=422)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise ProjectionError("invalid_request", "limit must be 1..100", status_code=422)
        if not isinstance(lease_seconds, (int, float)) or isinstance(lease_seconds, bool) or not 1 <= float(lease_seconds) <= 3600:
            raise ProjectionError("invalid_request", "lease_seconds must be 1..3600", status_code=422)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT target_id FROM engine_targets WHERE target_id = ?", (target_id,)
            ).fetchone()
        if row is None:
            if target_id != self.target_id:
                raise ProjectionError("target_not_found", f"unknown target {target_id}", status_code=404)
            self.materialize(target_id=target_id)
        with self.db.transaction() as conn:
            row = self._target_row(conn, target_id, for_claim=True)
            current = int(row["generation"])
        if int(generation) != current:
            raise ProjectionError("stale_epoch", f"generation {generation} is not current epoch {current}")
        self.materialize(target_id=target_id)
        now_epoch = float(self.clock())
        now = ids.utcnow()
        claimed: list[dict] = []
        with self.db.transaction() as conn:
            row = self._target_row(conn, target_id, for_claim=True)
            current = int(row["generation"])
            if int(generation) != current:
                raise ProjectionError("stale_epoch", f"generation {generation} is not current epoch {current}")
            conn.execute(
                "UPDATE projection_jobs SET status = 'pending', worker_id = NULL, lease_id = NULL,"
                " lease_until = NULL, updated_at = ?"
                " WHERE target_id = ? AND generation = ? AND status = 'in_flight' AND lease_until <= ?",
                (now, target_id, current, now_epoch),
            )
            rows = conn.execute(
                "SELECT * FROM projection_jobs WHERE target_id = ? AND generation = ? AND status = 'pending'"
                " AND available_at <= ? ORDER BY available_at, created_at, job_id LIMIT ?",
                (target_id, current, now_epoch, int(limit) * 3),
            ).fetchall()
            for row in rows:
                if len(claimed) >= int(limit):
                    break
                if int(row["attempt"]) >= int(row["max_attempts"]):
                    conn.execute(
                        "UPDATE projection_jobs SET status = 'dead_letter', done_at = ?, updated_at = ?"
                        " WHERE job_id = ?",
                        (now, now, row["job_id"]),
                    )
                    if row["operation"] == "index_revision":
                        conn.execute(
                            "UPDATE projection_map SET status = 'failed', last_error = ?"
                            " WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ?",
                            ("dead_letter: max attempts exhausted", row["memory_id"], row["revision"], self.engine, target_id),
                        )
                    self._finalize_event(conn, row["event_id"], current, now, target_id=target_id)
                    continue
                if row["operation"] == "index_revision":
                    stale_reason = self._index_staleness(conn, row)
                    if stale_reason is not None:
                        conn.execute(
                            "UPDATE projection_jobs SET status = 'cancelled', done_at = ?, updated_at = ?,"
                            " last_error = ? WHERE job_id = ?",
                            (now, now, stale_reason, row["job_id"]),
                        )
                        self._cleanup_job(conn, row, current, now, now_epoch)
                        self._finalize_event(conn, row["event_id"], current, now, target_id=target_id)
                        continue
                lease_id = secrets.token_hex(16)
                lease_until = now_epoch + float(lease_seconds)
                attempt = int(row["attempt"]) + 1
                conn.execute(
                    "UPDATE projection_jobs SET status = 'in_flight', attempt = ?, worker_id = ?,"
                    " lease_id = ?, lease_until = ?, updated_at = ? WHERE job_id = ?",
                    (attempt, worker_id, lease_id, lease_until, now, row["job_id"]),
                )
                updated = conn.execute("SELECT * FROM projection_jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
                claimed.append(self._job_view(updated))
        return {"jobs": claimed, "next_poll_after_ms": 500 if not claimed else 0}

    def _index_staleness(self, conn, job) -> str | None:
        mem = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (job["memory_id"],)).fetchone()
        if mem is None or mem["deleted_at"] is not None:
            return "memory_deleted"
        if mem["projection_status"] == "revoked":
            return "memory_revoked"
        if mem["projection_status"] in ("deleted", "empty"):
            return "memory_not_active"
        rev = conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?",
            (job["memory_id"], job["revision"]),
        ).fetchone()
        if rev is None or rev["status"] not in ("active", "superseded"):
            return "revision_not_indexable"
        if rev["visibility"] != "public":
            return "revision_private"
        if not rev["text"]:
            return "revision_empty"
        pm = conn.execute(
            "SELECT status FROM projection_map WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ?",
            (job["memory_id"], job["revision"], self.engine, job["target_id"]),
        ).fetchone()
        if pm is not None and pm["status"] in ("deleted", "skipped", "failed"):
            return f"projection_{pm['status']}"
        return None

    def _cleanup_job(self, conn, source_job, generation: int, now: str, now_epoch: float) -> str:
        target = source_job["target_id"]
        revision = int(source_job["revision"]) if source_job["revision"] is not None else None
        document_id = source_job["document_id"] or (document_id_for(source_job["memory_id"], revision) if revision else None)
        existing = conn.execute(
            "SELECT job_id FROM projection_jobs WHERE target_id = ? AND generation = ?"
            " AND operation = 'delete_document' AND memory_id = ? AND revision = ?"
            " AND bank = ? AND document_id = ?"
            " AND status IN ('pending', 'in_flight') ORDER BY job_id LIMIT 1",
            (target, generation, source_job["memory_id"], revision, source_job["bank"], document_id),
        ).fetchone()
        if existing is not None:
            return existing["job_id"]
        event_id = f"cleanup:{source_job['job_id']}"
        job_id = self._job_id(event_id, target, generation, "delete_document", source_job["memory_id"], revision)
        conn.execute(
            "INSERT OR IGNORE INTO projection_jobs"
            " (job_id, event_id, source_event_id, target_id, generation, operation, memory_id, revision,"
            "  projection_version, bank, document_id, text, metadata_json, status, attempt,"
            "  max_attempts, available_at, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'delete_document', ?, ?, ?, ?, ?, '', ?, 'pending', 0, 10, ?, ?, ?)",
            (
                job_id, event_id, source_job["event_id"], target, generation, source_job["memory_id"], revision,
                int(source_job["projection_version"]), source_job["bank"], document_id,
                json.dumps({"memory_id": source_job["memory_id"], "revision": str(revision),
                            "bank": source_job["bank"], "document_id": document_id,
                            "generation": str(generation), "source_event_id": source_job["event_id"]}),
                now_epoch, now, now,
            ),
        )
        return job_id

    def _require_lease(self, conn, job, worker_id: str, lease_id: str, target_id: str, generation: int, now_epoch: float) -> int:
        current = self._target_generation(conn, target_id)
        if int(generation) != current or int(job["generation"]) != current:
            raise ProjectionError("stale_epoch", "job belongs to an old generation")
        if job["target_id"] != target_id:
            raise ProjectionError("lease_rejected", "target mismatch")
        if job["worker_id"] != worker_id or job["lease_id"] != lease_id:
            raise ProjectionError("lease_rejected", "worker or lease token mismatch")
        if job["lease_until"] is None or float(job["lease_until"]) <= now_epoch:
            raise ProjectionError("lease_rejected", "lease expired")
        return current

    def _fetch_job(self, conn, job_id: str):
        job = conn.execute("SELECT * FROM projection_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if job is None:
            raise ProjectionError("job_not_found", f"job {job_id} not found", status_code=404)
        return job

    def complete(
        self,
        job_id: str,
        *,
        worker_id: str,
        lease_id: str,
        target_id: str,
        generation: int,
        engine_document_id: str | None = None,
        engine_operation_id: str | None = None,
        indexed_at: str | None = None,
        status: str | None = None,
    ) -> dict:
        now_epoch = float(self.clock())
        now = ids.utcnow()
        with self.db.transaction() as conn:
            job = self._fetch_job(conn, job_id)
            if job["target_id"] != target_id:
                raise ProjectionError("lease_rejected", "target mismatch")
            target = job["target_id"]
            current = self._target_generation(conn, target)
            if int(generation) != current or int(job["generation"]) != current:
                raise ProjectionError("stale_epoch", "job generation is stale")
            if job["status"] in ("indexed", "deleted"):
                if job["worker_id"] == worker_id and job["lease_id"] == lease_id:
                    return self._job_view(job)
                raise ProjectionError("lease_rejected", "job was completed by another lease")
            self._require_lease(conn, job, worker_id, lease_id, target_id, generation, now_epoch)
            if job["operation"] == "index_revision":
                stale_reason = self._index_staleness(conn, job)
                if stale_reason is not None:
                    conn.execute(
                        "UPDATE projection_jobs SET status = 'cancelled', done_at = ?, updated_at = ?,"
                        " last_error = ?, worker_id = NULL, lease_id = NULL, lease_until = NULL"
                        " WHERE job_id = ?",
                        (now, now, f"late_completion_rejected:{stale_reason}", job_id),
                    )
                    self._cleanup_job(conn, job, current, now, now_epoch)
                    self._finalize_event(conn, job["event_id"], current, now, target_id=target)
                    cancelled = conn.execute("SELECT * FROM projection_jobs WHERE job_id = ?", (job_id,)).fetchone()
                    return self._job_view(cancelled)
                document_id = engine_document_id or job["document_id"]
                conn.execute(
                    "UPDATE projection_jobs SET status = 'indexed', done_at = ?, updated_at = ?,"
                    " document_id = ?, lease_until = NULL, last_error = NULL WHERE job_id = ?",
                    (now, now, document_id, job_id),
                )
                conn.execute(
                    "UPDATE projection_map SET status = 'indexed', bank = ?, document_id = ?,"
                    " projection_version = MAX(projection_version, ?), indexed_at = ?, last_error = NULL"
                    " WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ?",
                    (job["bank"], document_id, int(job["projection_version"]),
                     indexed_at or now, job["memory_id"], job["revision"], self.engine, target),
                )
            else:
                try:
                    job_metadata = json.loads(job["metadata_json"] or "{}")
                except (TypeError, ValueError):
                    job_metadata = {}
                if not isinstance(job_metadata, dict):
                    job_metadata = {}
                preserve_map = bool(job_metadata.get("preserve_map")) or str(
                    job_metadata.get("rebuild_cleanup") or ""
                ).lower() in ("1", "true", "yes")
                conn.execute(
                    "UPDATE projection_jobs SET status = 'deleted', done_at = ?, updated_at = ?,"
                    " lease_until = NULL, last_error = NULL WHERE job_id = ?",
                    (now, now, job_id),
                )
                if not preserve_map:
                    conn.execute(
                        "UPDATE projection_map SET status = 'deleted', last_error = NULL"
                        " WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ?",
                        (job["memory_id"], job["revision"], self.engine, target),
                    )
                    conn.execute(
                        "UPDATE projection_jobs SET status = 'cancelled', done_at = ?, updated_at = ?"
                        " WHERE memory_id = ? AND revision = ? AND operation = 'index_revision'"
                        " AND target_id = ? AND status = 'pending' AND job_id != ?",
                        (now, now, job["memory_id"], job["revision"], target, job_id),
                    )
            self._finalize_event(conn, job["event_id"], current, now, target_id=target)
            updated = conn.execute("SELECT * FROM projection_jobs WHERE job_id = ?", (job_id,)).fetchone()
            result = self._job_view(updated)
            result["indexed_at"] = indexed_at or now
            return result

    def fail(
        self,
        job_id: str,
        *,
        worker_id: str,
        lease_id: str,
        target_id: str,
        generation: int,
        error_class: str = "engine_error",
        retryable: bool = True,
        message: str = "",
    ) -> dict:
        now_epoch = float(self.clock())
        now = ids.utcnow()
        with self.db.transaction() as conn:
            job = self._fetch_job(conn, job_id)
            if job["target_id"] != target_id:
                raise ProjectionError("lease_rejected", "target mismatch")
            target = job["target_id"]
            current = self._target_generation(conn, target)
            if int(generation) != current or int(job["generation"]) != current:
                raise ProjectionError("stale_epoch", "job generation is stale")
            if job["status"] in ("indexed", "deleted"):
                if job["worker_id"] == worker_id and job["lease_id"] == lease_id:
                    return self._job_view(job)
                raise ProjectionError("lease_rejected", "job is already terminal")
            if job["status"] == "cancelled":
                return self._job_view(job)
            self._require_lease(conn, job, worker_id, lease_id, target_id, generation, now_epoch)
            attempt = int(job["attempt"])
            error_text = f"{error_class}: {message}"[:500]
            if retryable and attempt < int(job["max_attempts"]):
                delay = min(300.0, float(2 ** max(0, attempt - 1)))
                new_status = "pending"
                conn.execute(
                    "UPDATE projection_jobs SET status = ?, available_at = ?, last_error = ?,"
                    " worker_id = NULL, lease_id = NULL, lease_until = NULL, updated_at = ?"
                    " WHERE job_id = ?",
                    (new_status, now_epoch + delay, error_text, now, job_id),
                )
                if job["operation"] == "index_revision":
                    conn.execute(
                        "UPDATE projection_map SET status = 'pending', last_error = ?"
                        " WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ? AND status = 'pending'",
                        (error_text, job["memory_id"], job["revision"], self.engine, target),
                    )
            else:
                terminal = "dead_letter" if retryable else "failed"
                conn.execute(
                    "UPDATE projection_jobs SET status = ?, done_at = ?, last_error = ?,"
                    " worker_id = NULL, lease_id = NULL, lease_until = NULL, updated_at = ?"
                    " WHERE job_id = ?",
                    (terminal, now, error_text, now, job_id),
                )
                if job["operation"] == "index_revision":
                    conn.execute(
                        "UPDATE projection_map SET status = 'failed', last_error = ?"
                        " WHERE memory_id = ? AND revision = ? AND engine = ? AND target_id = ?",
                        (error_text, job["memory_id"], job["revision"], self.engine, target),
                    )
                delivery = "dead_letter" if retryable else "failed"
                if self._outbox_exists(conn, job["event_id"]):
                    conn.execute(
                        "INSERT INTO delivery (event_id, consumer, status, attempts, last_error, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(event_id, consumer) DO UPDATE SET status = excluded.status,"
                        " attempts = excluded.attempts, last_error = excluded.last_error, updated_at = excluded.updated_at",
                        (job["event_id"], target, delivery, attempt, error_text, now),
                    )
            self._finalize_event(conn, job["event_id"], current, now, target_id=target)
            updated = conn.execute("SELECT * FROM projection_jobs WHERE job_id = ?", (job_id,)).fetchone()
            result = self._job_view(updated)
            result["message"] = message
            return result

    def heartbeat(self, *, worker_id: str, target_id: str, generation: int, in_flight: int = 0, oldest_job_age_ms: float = 0.0) -> dict:
        now_epoch = float(self.clock())
        now = ids.utcnow()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT generation FROM engine_targets WHERE target_id = ?", (target_id,)
            ).fetchone()
            if row is None:
                if target_id != self.target_id:
                    raise ProjectionError("target_not_found", f"unknown target {target_id}", status_code=404)
                current = self._ensure_target(conn, target_id)
            else:
                current = int(row["generation"])
            if int(generation) != current:
                raise ProjectionError("stale_epoch", "worker generation is stale")
            conn.execute(
                "INSERT INTO worker_heartbeats (worker_id, target_id, generation, in_flight, oldest_job_age_ms, last_seen)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(worker_id, target_id) DO UPDATE SET generation = excluded.generation,"
                " in_flight = excluded.in_flight, oldest_job_age_ms = excluded.oldest_job_age_ms,"
                " last_seen = excluded.last_seen",
                (worker_id, target_id, current, int(in_flight), float(oldest_job_age_ms), now_epoch),
            )
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM projection_jobs WHERE worker_id = ? AND target_id = ?"
                " AND status = 'in_flight'",
                (worker_id, target_id),
            ).fetchone()
            return {
                "worker_id": worker_id,
                "target_id": target_id,
                "generation": current,
                "in_flight": int(row["n"]),
                "oldest_job_age_ms": float(oldest_job_age_ms),
            }

    # -- full rebuild ------------------------------------------------------
    def full_rebuild(self, source_filter: Callable | None = None) -> dict:
        now_epoch = float(self.clock())
        now = ids.utcnow()
        with self.db.transaction() as conn:
            current = self._ensure_target(conn)
            # Capture every document that may exist in the old generation
            # before projection_map is repointed to the new generation.  This
            # includes pending/failed/deleted rows whose worker may have written
            # a document before a lost ack, generation bump or revocation.
            old_rows = conn.execute(
                "SELECT pm.memory_id, pm.revision, pm.bank, pm.document_id, pm.projection_version,"
                "       pm.status, m.tenant_id, m.scope_id"
                " FROM projection_map pm JOIN memories m ON m.memory_id = pm.memory_id"
                " WHERE pm.engine = ? AND pm.target_id = ?"
                "   AND pm.status IN ('indexed', 'pending', 'deleted', 'failed')"
                " ORDER BY pm.memory_id, pm.revision",
                (self.engine, self.target_id),
            ).fetchall()
            generation = current + 1
            conn.execute(
                "UPDATE engine_targets SET generation = ?, updated_at = ? WHERE target_id = ?",
                (generation, now, self.target_id),
            )
            conn.execute(
                "UPDATE projection_jobs SET status = 'cancelled', done_at = ?, updated_at = ?,"
                " worker_id = NULL, lease_id = NULL, lease_until = NULL"
                " WHERE target_id = ? AND generation = ? AND status IN ('pending', 'in_flight')",
                (now, now, self.target_id, current),
            )
            rows = conn.execute(
                "SELECT m.*, r.revision AS rev_revision FROM memories m"
                " JOIN revisions r ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
                " WHERE m.deleted_at IS NULL AND m.projection_status IN ('active', 'conflict')"
                " ORDER BY m.memory_id"
            ).fetchall()
            created = 0
            cleanup_created = 0
            for old in old_rows:
                revision = int(old["revision"])
                old_bank, old_document_id = self._delete_coordinates(old, current)
                event_id = f"rebuild_cleanup:{generation}:{old['memory_id']}:{revision}"
                metadata = {
                    "memory_id": old["memory_id"],
                    "revision": str(revision),
                    "bank": old_bank,
                    "document_id": old_document_id,
                    "generation": str(generation),
                    "old_generation": str(current),
                    "preserve_map": "1",
                    "rebuild_cleanup": "1",
                }
                before = int(conn.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE event_id = ? AND target_id = ? AND generation = ?",
                    (event_id, self.target_id, generation),
                ).fetchone()[0])
                self._insert_job(
                    conn,
                    event_id=event_id,
                    generation=generation,
                    operation="delete_document",
                    memory_id=old["memory_id"],
                    revision=revision,
                    projection_version=int(old["projection_version"] or 1),
                    bank=old_bank,
                    document_id=old_document_id,
                    text="",
                    metadata=metadata,
                    now=now,
                    now_epoch=now_epoch,
                    target_id=self.target_id,
                )
                after = int(conn.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE event_id = ? AND target_id = ? AND generation = ?",
                    (event_id, self.target_id, generation),
                ).fetchone()[0])
                cleanup_created += max(0, after - before)
            for mem in rows:
                revisions = conn.execute(
                    "SELECT * FROM revisions WHERE memory_id = ? AND status IN ('active', 'superseded')"
                    " AND visibility = 'public' AND text != '' ORDER BY revision",
                    (mem["memory_id"],),
                ).fetchall()
                for revision in revisions:
                    if source_filter is not None and not source_filter(
                        conn, mem["memory_id"], int(revision["revision"])
                    ):
                        self._mark_map_skipped(
                            conn,
                            target_id=self.target_id,
                            memory_id=mem["memory_id"],
                            revision=int(revision["revision"]),
                            projection_version=int(mem["projection_version"] or 1),
                        )
                        continue
                    event_id = f"rebuild:{generation}:{mem['memory_id']}:{revision['revision']}"
                    job_id = self._index_job_for_revision(
                        conn, generation, event_id, mem, revision,
                        int(mem["projection_version"] or 1), now, now_epoch,
                        target_id=self.target_id,
                    )
                    if job_id:
                        created += 1
            return {
                "target_id": self.target_id,
                "generation": generation,
                "jobs_created": created,
                "cleanup_jobs_created": cleanup_created,
            }

    # -- observability -----------------------------------------------------
    def status(self, target_id: str | None = None) -> dict[str, int]:
        target = target_id or self.target_id
        with self.db.transaction() as conn:
            generation = self._ensure_target(conn, target)
            counts = {name: 0 for name in ("pending", "in_flight", "indexed", "deleted", "failed", "dead_letter", "cancelled")}
            rows = conn.execute(
                "SELECT status, COUNT(*) AS n FROM projection_jobs WHERE target_id = ? AND generation = ? GROUP BY status",
                (target, generation),
            ).fetchall()
            for row in rows:
                counts[row["status"]] = int(row["n"])
            return {"generation": generation, **counts}

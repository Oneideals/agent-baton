"""Authoritative memory lifecycle over the governance store (M1).

Implements scope/source/revision/permission/idempotency/outbox/audit/deletion
for the four mutating endpoints plus privatisation, without any retrieval engine.
Every write runs in one ``BEGIN IMMEDIATE`` transaction that also writes the
idempotency receipt, outbox event and audit row, so a crash or retry can never
produce a duplicate revision or a missing receipt.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from contracts.idempotency import BeginOutcome, Receipt, resolve_idempotency_key
from contracts.schemas import get_schema
from contracts.validate import validate_document
from service import ids
from service.domain.idempotency_store import PersistentIdempotency
from service.errors import (
    DependencyUnavailable,
    GovernanceError,
    IdempotencyConflict,
    IdempotencyInProgress,
    InvalidRequest,
    NotFound,
    RevisionConflict,
)
from service.storage.database import Database
from service.storage.ledger import DeletionLedger

VERSION = "0.1.0.dev0"
ENGINE = "hindsight"
_VISIBILITIES = ("public", "private")
_LEGACY_METADATA_FIELDS = (
    "files", "verified", "confidence", "source_session", "superseded_by",
    "legacy_status", "legacy_private", "legacy_scope_label", "legacy_original_project",
)


def _serialize_legacy_metadata(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvalidRequest("legacy_metadata must be an object")
    cleaned = {
        key: value[key] for key in _LEGACY_METADATA_FIELDS
        if key in value and value[key] is not None
    }
    return json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class WriteResult:
    status_code: int
    body: dict
    replayed: bool = False


class Governance:
    def __init__(self, database: Database, ledger: DeletionLedger) -> None:
        self.db = database
        self.ledger = ledger
        self.idem = PersistentIdempotency()

    # -- startup verification ---------------------------------------------
    def startup(self) -> None:
        """Refuse to serve a database whose integrity or deletion intent is unproven."""
        if not self.db.integrity_check():
            raise DependencyUnavailable("governance database integrity_check failed")
        if self.db.is_fresh():
            self.ledger.initialize()
            return
        if not self.ledger.exists():
            raise DependencyUnavailable("deletion ledger missing for a non-empty governance database")
        errors = self.ledger.verify()
        if errors:
            raise DependencyUnavailable("deletion ledger rejected: " + "; ".join(errors))
        # The ledger is authoritative and is fsynced before database state is
        # mutated.  A crash between those two steps can leave valid delete,
        # revoke or privatize intents that the database does not yet reflect;
        # replay them (idempotently) before serving any read.
        try:
            self._replay_ledger_entries()
        except sqlite3.Error as exc:
            raise DependencyUnavailable(f"deletion ledger replay failed: {exc}") from exc

    # -- write funnel ------------------------------------------------------
    def _execute(
        self,
        *,
        tenant_id: str,
        idempotency_key: str | None,
        body_payload: dict | None,
        method: str,
        path: str,
        action,
        request_id: str,
    ) -> WriteResult:
        body_key = body_payload.get("idempotency_key") if isinstance(body_payload, dict) else None
        key, error = resolve_idempotency_key(idempotency_key, body_key)
        if error is not None:
            raise InvalidRequest(error, request_id=request_id)
        with self.db.transaction() as conn:
            outcome, receipt = self.idem.begin(
                conn, tenant_id=tenant_id, key=key, method=method, path=path, payload=body_payload
            )
            if outcome is BeginOutcome.CONFLICT:
                conflict = IdempotencyConflict(
                    "Idempotency-Key was reused with a different request", request_id=request_id
                )
                return WriteResult(conflict.status_code, conflict.body())
            if outcome is BeginOutcome.IN_PROGRESS:
                in_progress = IdempotencyInProgress(request_id=request_id)
                return WriteResult(in_progress.status_code, in_progress.body())
            if outcome is BeginOutcome.REPLAY:
                assert receipt is not None
                return WriteResult(receipt.status_code, receipt.body, replayed=True)
            try:
                status_code, body, resource_type, resource_id, revision = action(conn, key)
            except GovernanceError as exc:
                if exc.request_id is None:
                    exc.request_id = request_id
                if 400 <= exc.status_code < 500:
                    self.idem.commit(
                        conn,
                        tenant_id=tenant_id,
                        key=key,
                        receipt=Receipt(exc.status_code, exc.body()),
                        request_id=request_id,
                    )
                    return WriteResult(exc.status_code, exc.body())
                raise
            self.idem.commit(
                conn,
                tenant_id=tenant_id,
                key=key,
                receipt=Receipt(status_code, body, resource_type, resource_id, revision),
                request_id=request_id,
            )
            return WriteResult(status_code, body)

    # -- public writes -----------------------------------------------------
    def create(self, payload: dict, *, idempotency_key: str | None, actor: str = "service", request_id: str | None = None) -> WriteResult:
        request_id = request_id or ids.request_id()
        try:
            tenant_id = payload["scope"]["tenant_id"]
        except (KeyError, TypeError):
            raise InvalidRequest("scope.tenant_id is required", request_id=request_id)

        def action(conn, key):
            errors = validate_document(payload, get_schema("CREATE_MEMORY_REQUEST"))
            if errors:
                raise InvalidRequest("; ".join(errors), request_id=request_id)
            self._validate_time_fields(payload, ("event_time", "expires_at"), request_id)
            return self._create(conn, payload, actor, request_id, key)

        return self._execute(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            body_payload=payload,
            method="POST",
            path="/v1/memories",
            action=action,
            request_id=request_id,
        )

    def revise(
        self,
        memory_id: str,
        payload: dict,
        *,
        idempotency_key: str | None,
        source: dict | None = None,
        actor: str = "service",
        request_id: str | None = None,
    ) -> WriteResult:
        request_id = request_id or ids.request_id()
        tenant_id = self._tenant_for(memory_id)

        def action(conn, key):
            errors = validate_document(payload, get_schema("REVISION_REQUEST"))
            if errors:
                raise InvalidRequest("; ".join(errors), request_id=request_id)
            parsed_times = self._validate_time_fields(
                payload, ("valid_from", "valid_to", "occurred_start", "occurred_end"), request_id
            )
            if (
                "valid_from" in parsed_times
                and "valid_to" in parsed_times
                and parsed_times["valid_to"] < parsed_times["valid_from"]
            ):
                raise InvalidRequest(
                    "valid_to must not precede valid_from", request_id=request_id
                )
            return self._revise(conn, memory_id, payload, actor, request_id, key, source)

        return self._execute(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            body_payload=payload,
            method="POST",
            path=f"/v1/memories/{memory_id}/revisions",
            action=action,
            request_id=request_id,
        )

    def revoke(
        self,
        memory_id: str,
        payload: dict,
        *,
        idempotency_key: str | None,
        actor: str = "service",
        request_id: str | None = None,
    ) -> WriteResult:
        request_id = request_id or ids.request_id()
        tenant_id = self._tenant_for(memory_id)

        def action(conn, key):
            errors = validate_document(payload, get_schema("REVOKE_REQUEST"))
            if errors:
                raise InvalidRequest("; ".join(errors), request_id=request_id)
            return self._revoke(conn, memory_id, payload, actor, request_id, key)

        return self._execute(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            body_payload=payload,
            method="POST",
            path=f"/v1/memories/{memory_id}/revoke",
            action=action,
            request_id=request_id,
        )

    def delete(
        self,
        memory_id: str,
        *,
        expected_revision: int,
        reason: str,
        idempotency_key: str | None,
        actor: str = "service",
        request_id: str | None = None,
    ) -> WriteResult:
        request_id = request_id or ids.request_id()
        tenant_id = self._tenant_for(memory_id)
        payload = {"expected_revision": expected_revision, "reason": reason}

        def action(conn, key):
            return self._delete(conn, memory_id, expected_revision, reason, actor, request_id, key)

        return self._execute(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            body_payload=payload,
            method="DELETE",
            path=f"/v1/memories/{memory_id}",
            action=action,
            request_id=request_id,
        )

    def set_visibility(
        self,
        memory_id: str,
        *,
        visibility: str,
        expected_revision: int,
        reason: str,
        idempotency_key: str | None,
        source: dict | None = None,
        actor: str = "service",
        request_id: str | None = None,
    ) -> WriteResult:
        request_id = request_id or ids.request_id()
        tenant_id = self._tenant_for(memory_id)
        payload = {"visibility": visibility, "expected_revision": expected_revision, "reason": reason}

        def action(conn, key):
            if visibility not in _VISIBILITIES:
                raise InvalidRequest("visibility must be public or private", request_id=request_id)
            return self._set_visibility(
                conn, memory_id, visibility, expected_revision, reason, actor, request_id, key, source
            )

        return self._execute(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            body_payload=payload,
            method="POST",
            path=f"/v1/memories/{memory_id}/visibility",
            action=action,
            request_id=request_id,
        )

    # -- write internals ---------------------------------------------------
    @staticmethod
    def _validate_time_fields(payload: dict, fields: tuple[str, ...], request_id: str) -> dict[str, datetime]:
        parsed: dict[str, datetime] = {}
        for field in fields:
            value = payload.get(field)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise InvalidRequest(
                    f"{field} must be an ISO 8601 datetime with timezone",
                    request_id=request_id,
                )
            try:
                moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise InvalidRequest(
                    f"{field} is not a valid ISO 8601 datetime", request_id=request_id
                ) from exc
            if moment.tzinfo is None:
                raise InvalidRequest(
                    f"{field} must include a timezone offset", request_id=request_id
                )
            parsed[field] = moment
        return parsed

    def _create(self, conn, payload, actor, request_id, key):
        scope = payload["scope"]
        tenant_id, scope_id, scope_type = scope["tenant_id"], scope["scope_id"], scope["scope_type"]
        self._ensure_scope(conn, tenant_id, scope_id, scope_type)
        existing = conn.execute(
            "SELECT memory_id FROM memories WHERE tenant_id = ? AND scope_id = ? AND key = ?",
            (tenant_id, scope_id, payload["key"]),
        ).fetchone()
        if existing is not None:
            raise RevisionConflict(
                "memory key already exists; append a revision instead",
                request_id=request_id,
                details={"memory_id": existing["memory_id"]},
            )
        now = ids.utcnow()
        memory_id = ids.memory_id()
        category, visibility, text = payload["category"], payload["visibility"], payload["text"]
        event_time = payload.get("event_time")
        valid_from = now
        valid_to = payload.get("expires_at")
        chash = ids.content_hash(
            {"text": text, "category": category, "visibility": visibility, "valid_from": valid_from, "valid_to": valid_to, "event_time": event_time}
        )
        conn.execute(
            "INSERT INTO memories (memory_id, tenant_id, scope_id, key, created_at, current_revision,"
            " current_category, projection_status, projection_version, deleted_at)"
            " VALUES (?, ?, ?, ?, ?, 1, ?, 'active', 1, NULL)",
            (memory_id, tenant_id, scope_id, payload["key"], now, category),
        )
        self._insert_revision(conn, memory_id, 1, text, category, "active", visibility, valid_from, valid_to,
                              now, event_time, None, chash, actor, now,
                              legacy_metadata_json=_serialize_legacy_metadata(payload.get("legacy_metadata")))
        self.db.index_revision(conn, memory_id, 1, tenant_id, scope_id, category, text, visibility)
        self._insert_source(conn, memory_id, 1, payload["source"], now)
        self._insert_claim(conn, memory_id, 1, payload["key"], text, category)
        index_state = self._project(conn, memory_id, 1, tenant_id, scope_id, visibility, 1, now)
        self._enqueue(conn, "memory.revision.created", memory_id, 1,
                      {"memory_id": memory_id, "revision": 1, "projection_version": 1,
                       "visibility": visibility, "category": category,
                       "source_ids": [payload["source"]["source_id"]], "skip_shared": visibility != "public"}, now)
        self._audit(conn, actor, "create", memory_id, 1, request_id, key, None, chash, now)
        body = {"memory_id": memory_id, "revision": 1, "receipt": ids.receipt_id(), "index_state": index_state}
        return 201, body, "memory", memory_id, 1

    def _revise(self, conn, memory_id, payload, actor, request_id, key, source):
        mem = self._fetch_memory(conn, memory_id, request_id)
        self._ensure_not_revoked(mem, request_id)
        expected = payload["expected_revision"]
        if expected != mem["current_revision"]:
            raise RevisionConflict("expected_revision does not match current revision", request_id=request_id,
                                   details={"current_revision": mem["current_revision"]})
        last = self._fetch_revision(conn, memory_id, mem["current_revision"])
        now = ids.utcnow()
        new_rev = mem["current_revision"] + 1
        text, visibility = payload["text"], last["visibility"]
        category = payload.get("category") or last["category"]
        valid_from = payload.get("valid_from") or now
        valid_to = payload.get("valid_to")
        event_time = payload.get("occurred_start")
        chash = ids.content_hash({"text": text, "category": category, "visibility": visibility, "valid_from": valid_from, "valid_to": valid_to, "event_time": event_time})
        conn.execute("UPDATE revisions SET status = 'superseded' WHERE memory_id = ? AND revision = ?",
                     (memory_id, mem["current_revision"]))
        legacy_metadata_json = (
            _serialize_legacy_metadata(payload["legacy_metadata"])
            if "legacy_metadata" in payload else None
        )
        self._insert_revision(conn, memory_id, new_rev, text, category, "active", visibility, valid_from, valid_to,
                              now, event_time, mem["current_revision"], chash, actor, now,
                              legacy_metadata_json=legacy_metadata_json)
        self.db.index_revision(conn, memory_id, new_rev, mem["tenant_id"], mem["scope_id"], category, text, visibility)
        self._insert_source(conn, memory_id, new_rev, source or self._synthetic_source(new_rev, text, now), now)
        self._insert_claim(conn, memory_id, new_rev, mem["key"], text, category)
        pv = mem["projection_version"] + 1
        conn.execute("UPDATE memories SET current_revision = ?, current_category = ?, projection_status = 'active',"
                     " projection_version = ? WHERE memory_id = ?", (new_rev, category, pv, memory_id))
        index_state = self._project(conn, memory_id, new_rev, mem["tenant_id"], mem["scope_id"], visibility, pv, now)
        self._enqueue(conn, "memory.revision.created", memory_id, pv,
                      {"memory_id": memory_id, "revision": new_rev, "projection_version": pv,
                       "visibility": visibility, "category": category, "skip_shared": visibility != "public"}, now)
        self._audit(conn, actor, "revise", memory_id, new_rev, request_id, key, last["content_hash"], chash, now)
        body = {"memory_id": memory_id, "revision": new_rev, "receipt": ids.receipt_id(), "index_state": index_state}
        return 201, body, "memory", memory_id, new_rev

    def _revoke(self, conn, memory_id, payload, actor, request_id, key):
        mem = self._fetch_memory(conn, memory_id, request_id)
        self._ensure_not_revoked(mem, request_id)
        expected = payload["expected_revision"]
        if expected != mem["current_revision"]:
            raise RevisionConflict("expected_revision does not match current revision", request_id=request_id,
                                   details={"current_revision": mem["current_revision"]})
        now = ids.utcnow()
        current = mem["current_revision"]
        # Revocation is privacy intent like deletion/privatisation: fsync it to
        # the independent ledger before mutating governance state so a stale
        # backup cannot resurrect a revoked memory on restore.
        self.ledger.append({"action": "revoke", "tenant_id": mem["tenant_id"], "scope_id": mem["scope_id"],
                            "memory_id": memory_id, "key": mem["key"], "revision": current,
                            "recorded_at": now, "reason": payload.get("reason"), "request_id": request_id})
        pv = mem["projection_version"] + 1
        conn.execute("UPDATE revisions SET status = 'revoked' WHERE memory_id = ? AND revision = ?", (memory_id, current))
        conn.execute("UPDATE memories SET projection_status = 'revoked', projection_version = ? WHERE memory_id = ?", (pv, memory_id))
        self.db.remove_from_index(conn, memory_id)
        pending = self._mark_projections_deleted(conn, memory_id)
        self._enqueue(conn, "memory.revoked", memory_id, pv, {"memory_id": memory_id, "revision": current}, now)
        self._audit(conn, actor, "revoke", memory_id, current, request_id, key, None, None, now)
        body = {"memory_id": memory_id, "revision": current, "revoked": True,
                "cleanup": {"engine_pending": pending, "cache_pending": 0}, "receipt": ids.receipt_id()}
        return 200, body, "memory", memory_id, current

    def _delete(self, conn, memory_id, expected_revision, reason, actor, request_id, key):
        # A deleted memory is rejected by _fetch_memory (404); same-key retries
        # still replay the stored success receipt in _execute.
        mem = self._fetch_memory(conn, memory_id, request_id)
        if expected_revision != mem["current_revision"]:
            raise RevisionConflict("expected_revision does not match current revision", request_id=request_id,
                                   details={"current_revision": mem["current_revision"]})
        now = ids.utcnow()
        # Deletion intent is fsynced to the independent ledger BEFORE the DB update.
        self.ledger.append({"action": "delete", "tenant_id": mem["tenant_id"], "scope_id": mem["scope_id"],
                            "memory_id": memory_id, "key": mem["key"], "recorded_at": now,
                            "reason": reason, "request_id": request_id})
        pv = mem["projection_version"] + 1
        conn.execute("UPDATE memories SET deleted_at = ?, projection_status = 'deleted', projection_version = ? WHERE memory_id = ?",
                     (now, pv, memory_id))
        conn.execute("UPDATE revisions SET text = '' WHERE memory_id = ?", (memory_id,))
        conn.execute("UPDATE claims SET value_text = '' WHERE memory_id = ?", (memory_id,))
        self.db.remove_from_index(conn, memory_id)
        conn.execute("INSERT OR REPLACE INTO deletions (memory_id, tenant_id, scope_id, key, deleted_at, reason, request_id)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (memory_id, mem["tenant_id"], mem["scope_id"], mem["key"], now, reason, request_id))
        pending = self._mark_projections_deleted(conn, memory_id)
        self._enqueue(conn, "memory.deleted", memory_id, pv, {"memory_id": memory_id, "deleted_at": now}, now)
        self._audit(conn, actor, "delete", memory_id, mem["current_revision"], request_id, key, None, None, now)
        body = {"memory_id": memory_id, "deleted": True,
                "physical_cleanup": "pending" if pending > 0 else "done", "receipt": ids.receipt_id()}
        return 200, body, "memory", memory_id, mem["current_revision"]

    def _set_visibility(self, conn, memory_id, visibility, expected_revision, reason, actor, request_id, key, source):
        mem = self._fetch_memory(conn, memory_id, request_id)
        self._ensure_not_revoked(mem, request_id)
        if expected_revision != mem["current_revision"]:
            raise RevisionConflict("expected_revision does not match current revision", request_id=request_id,
                                   details={"current_revision": mem["current_revision"]})
        last = self._fetch_revision(conn, memory_id, mem["current_revision"])
        if last["visibility"] == visibility:
            body = {"memory_id": memory_id, "revision": mem["current_revision"], "visibility": visibility, "receipt": ids.receipt_id()}
            return 200, body, "memory", memory_id, mem["current_revision"]
        now = ids.utcnow()
        new_rev = mem["current_revision"] + 1
        if visibility == "private":
            self.ledger.append({"action": "privatize", "tenant_id": mem["tenant_id"], "scope_id": mem["scope_id"],
                                "memory_id": memory_id, "key": mem["key"], "revision": new_rev,
                                "recorded_at": now, "reason": reason, "request_id": request_id})
            # Privacy tightening applies to history as well: a limited viewer
            # must not read an older revision that was public before this
            # privatisation.  Ledger replay already applies this to all rows.
            conn.execute("UPDATE revisions SET visibility = 'private' WHERE memory_id = ?", (memory_id,))
        text, category = last["text"], last["category"]
        chash = ids.content_hash({
            "text": text, "category": category, "visibility": visibility,
            "valid_from": last["valid_from"], "valid_to": last["valid_to"], "event_time": last["event_time"],
        })
        conn.execute("UPDATE revisions SET status = 'superseded' WHERE memory_id = ? AND revision = ?",
                     (memory_id, mem["current_revision"]))
        self._insert_revision(conn, memory_id, new_rev, text, category, "active", visibility, last["valid_from"],
                              last["valid_to"], now, last["event_time"], mem["current_revision"], chash, actor, now,
                              legacy_metadata_json=last["legacy_metadata_json"])
        self.db.index_revision(conn, memory_id, new_rev, mem["tenant_id"], mem["scope_id"], category, text, visibility)
        self._insert_source(conn, memory_id, new_rev, source or self._synthetic_source(new_rev, text, now), now)
        self._insert_claim(conn, memory_id, new_rev, mem["key"], text, category)
        pv = mem["projection_version"] + 1
        conn.execute("UPDATE memories SET current_revision = ?, projection_status = 'active', projection_version = ? WHERE memory_id = ?",
                     (new_rev, pv, memory_id))
        if visibility == "private":
            self._mark_projections_deleted(conn, memory_id)
        index_state = self._project(conn, memory_id, new_rev, mem["tenant_id"], mem["scope_id"], visibility, pv, now)
        self._enqueue(conn, "memory.visibility.changed", memory_id, pv,
                      {"memory_id": memory_id, "revision": new_rev, "visibility": visibility,
                       "projection_version": pv, "skip_shared": visibility != "public"}, now)
        self._audit(conn, actor, "set_visibility", memory_id, new_rev, request_id, key, last["content_hash"], chash, now)
        body = {"memory_id": memory_id, "revision": new_rev, "visibility": visibility, "receipt": ids.receipt_id()}
        return 200, body, "memory", memory_id, new_rev

    # -- reads -------------------------------------------------------------
    def get_memory(self, memory_id: str) -> dict:
        row = self.db.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            return {"memory_id": memory_id, "status": "empty", "reason": "not_found"}
        return self._projection(row)

    def lookup(self, tenant_id: str, scope_id: str, key: str) -> dict:
        row = self.db.conn.execute(
            "SELECT * FROM memories WHERE tenant_id = ? AND scope_id = ? AND key = ?", (tenant_id, scope_id, key)
        ).fetchone()
        if row is None:
            return {"status": "empty", "reason": "not_found"}
        return self._projection(row)

    def history(self, memory_id: str, *, can_read_private: bool = True) -> dict:
        rows = self.db.conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? ORDER BY revision", (memory_id,)
        ).fetchall()
        if not rows:
            raise NotFound(f"memory {memory_id} not found")
        if not can_read_private:
            rows = [row for row in rows if row["visibility"] != "private"]
            if not rows:
                raise NotFound(f"memory {memory_id} not found")
        mem = self.db.conn.execute("SELECT deleted_at FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        deleted = mem is not None and mem["deleted_at"] is not None
        revisions = []
        for row in rows:
            status = row["status"]
            if deleted and status != "revoked":
                status = "deleted"
            item = {
                "revision": row["revision"],
                "status": status,
                "source_id": self._primary_source(self.db.conn, memory_id, row["revision"]),
                "recorded_at": row["recorded_at"],
            }
            if row["text"]:
                item["text"] = row["text"]
            if row["valid_from"]:
                item["valid_from"] = row["valid_from"]
            if row["valid_to"]:
                item["valid_to"] = row["valid_to"]
            if row["event_time"]:
                item["occurred_start"] = row["event_time"]
            if row["supersedes"] is not None:
                item["supersedes"] = row["supersedes"]
            item["category"] = row["category"]
            item["visibility"] = row["visibility"]
            stored_metadata = row["legacy_metadata_json"]
            if stored_metadata:
                try:
                    metadata = json.loads(stored_metadata)
                except json.JSONDecodeError as exc:
                    raise DependencyUnavailable("stored legacy metadata is corrupt") from exc
                if not isinstance(metadata, dict):
                    raise DependencyUnavailable("stored legacy metadata is not an object")
                for key in _LEGACY_METADATA_FIELDS:
                    if key in metadata:
                        item[key] = metadata[key]
            revisions.append(item)
        return {"memory_id": memory_id, "revisions": revisions}

    def status(self) -> dict:
        conn = self.db.conn

        def scalar(sql: str, *args) -> int:
            return int(conn.execute(sql, args).fetchone()[0])

        return {
            "status": "ok",
            "version": VERSION,
            "capabilities": {"governance": True, "engine": False, "lexical_search": True},
            "backlog": {
                "outbox_pending": scalar("SELECT COUNT(*) FROM outbox WHERE done_at IS NULL"),
                "projection_pending": scalar("SELECT COUNT(*) FROM projection_map WHERE status IN ('pending', 'deleted')"),
                "deletion_ledger_seq": self.ledger.max_seq(),
            },
            "counts": {
                "memories": scalar("SELECT COUNT(*) FROM memories"),
                "revisions": scalar("SELECT COUNT(*) FROM revisions"),
                "deletions": scalar("SELECT COUNT(*) FROM deletions"),
            },
        }

    # -- recovery ----------------------------------------------------------
    def _ledger_entry_reflected(self, conn, entry: dict) -> bool:
        """Return True only when the database provably reflects this intent.

        Conservative: any uncertainty returns False so the entry is applied
        again rather than allowing stale public state to survive.
        """
        if not isinstance(entry, dict):
            raise DependencyUnavailable("deletion ledger entry is not an object")
        action = entry.get("action", "delete")
        if action not in ("delete", "revoke", "privatize"):
            raise DependencyUnavailable(f"unsupported deletion ledger action: {action}")
        memory_id = entry.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id:
            raise DependencyUnavailable("deletion ledger entry has no memory_id")
        row = conn.execute(
            "SELECT deleted_at, projection_status, current_revision FROM memories"
            " WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        if row is None:
            # Nothing in the database can be exposed for this intent.  If a
            # later recovery increment creates the memory, the explicit
            # post-increment replay applies the ledger entry again.
            return True
        if action == "delete":
            if row["deleted_at"] is None or row["projection_status"] != "deleted":
                return False
            if conn.execute(
                "SELECT 1 FROM revisions WHERE memory_id = ? AND text != '' LIMIT 1",
                (memory_id,),
            ).fetchone() is not None:
                return False
            if conn.execute(
                "SELECT 1 FROM claims WHERE memory_id = ? AND value_text != '' LIMIT 1",
                (memory_id,),
            ).fetchone() is not None:
                return False
            if conn.execute(
                "SELECT 1 FROM projection_map WHERE memory_id = ?"
                " AND status IN ('pending', 'indexed') LIMIT 1",
                (memory_id,),
            ).fetchone() is not None:
                return False
            return conn.execute(
                "SELECT 1 FROM deletions WHERE memory_id = ? LIMIT 1",
                (memory_id,),
            ).fetchone() is not None
        if action == "revoke":
            if row["deleted_at"] is not None:
                return row["projection_status"] == "deleted"
            if row["projection_status"] != "revoked":
                return False
            if conn.execute(
                "SELECT 1 FROM revisions WHERE memory_id = ? AND status = 'active' LIMIT 1",
                (memory_id,),
            ).fetchone() is not None:
                return False
            return conn.execute(
                "SELECT 1 FROM projection_map WHERE memory_id = ?"
                " AND status IN ('pending', 'indexed') LIMIT 1",
                (memory_id,),
            ).fetchone() is None
        # privatize
        if row["deleted_at"] is not None:
            return True
        entry_revision = entry.get("revision")
        revision_bound = isinstance(entry_revision, int) and not isinstance(entry_revision, bool)
        if revision_bound:
            public_row = conn.execute(
                "SELECT 1 FROM revisions WHERE memory_id = ? AND revision <= ?"
                " AND visibility != 'private' LIMIT 1",
                (memory_id, int(entry_revision)),
            ).fetchone()
            projection_row = conn.execute(
                "SELECT 1 FROM projection_map WHERE memory_id = ? AND revision <= ?"
                " AND status IN ('pending', 'indexed') LIMIT 1",
                (memory_id, int(entry_revision)),
            ).fetchone()
        else:
            public_row = conn.execute(
                "SELECT 1 FROM revisions WHERE memory_id = ?"
                " AND visibility != 'private' LIMIT 1",
                (memory_id,),
            ).fetchone()
            projection_row = conn.execute(
                "SELECT 1 FROM projection_map WHERE memory_id = ?"
                " AND status IN ('pending', 'indexed') LIMIT 1",
                (memory_id,),
            ).fetchone()
        return public_row is None and projection_row is None

    def _replay_ledger_entries(self) -> int:
        entries = self.ledger.entries()
        with self.db.transaction() as conn:
            for entry in entries:
                if not self._ledger_entry_reflected(conn, entry):
                    self._apply_ledger_entry(conn, entry)
        return len(entries)

    def replay_deletion_ledger(self) -> int:
        """Verify then replay pending ledger entries (used after stale restore)."""
        return self._replay_ledger_entries()

    def _apply_ledger_entry(self, conn, entry: dict) -> None:
        memory_id = entry["memory_id"]
        action = entry.get("action", "delete")
        now = ids.utcnow()
        if action == "delete":
            conn.execute(
                "UPDATE memories SET deleted_at = ?, projection_status = 'deleted',"
                " projection_version = projection_version + 1 WHERE memory_id = ?",
                (entry["recorded_at"], memory_id),
            )
            conn.execute("UPDATE revisions SET text = '' WHERE memory_id = ?", (memory_id,))
            conn.execute("UPDATE claims SET value_text = '' WHERE memory_id = ?", (memory_id,))
            self.db.remove_from_index(conn, memory_id)
            conn.execute(
                "UPDATE projection_map SET status = 'deleted'"
                " WHERE memory_id = ? AND status IN ('pending', 'indexed')",
                (memory_id,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO deletions"
                " (memory_id, tenant_id, scope_id, key, deleted_at, reason, request_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (memory_id, entry["tenant_id"], entry["scope_id"], entry["key"],
                 entry["recorded_at"], entry.get("reason"), entry.get("request_id")),
            )
            row = conn.execute(
                "SELECT projection_version FROM memories WHERE memory_id = ?", (memory_id,)
            ).fetchone()
            pv = int(row["projection_version"]) if row is not None else 1
            # Replaying a stale backup must enqueue cleanup so every target
            # (including independent A/B generations) is reconciled.
            self._enqueue(
                conn, "memory.deleted", memory_id, pv,
                {"memory_id": memory_id, "deleted_at": entry["recorded_at"], "recovery": True}, now,
            )
        elif action == "revoke":
            conn.execute(
                "UPDATE memories SET projection_status = 'revoked',"
                " projection_version = projection_version + 1"
                " WHERE memory_id = ? AND deleted_at IS NULL",
                (memory_id,),
            )
            conn.execute(
                "UPDATE revisions SET status = 'revoked'"
                " WHERE memory_id = ? AND status = 'active'",
                (memory_id,),
            )
            self.db.remove_from_index(conn, memory_id)
            conn.execute(
                "UPDATE projection_map SET status = 'deleted'"
                " WHERE memory_id = ? AND status IN ('pending', 'indexed')",
                (memory_id,),
            )
            row = conn.execute(
                "SELECT projection_version FROM memories WHERE memory_id = ?", (memory_id,)
            ).fetchone()
            pv = int(row["projection_version"]) if row is not None else 1
            revision = entry.get("revision")
            self._enqueue(
                conn, "memory.revoked", memory_id, pv,
                {"memory_id": memory_id, "revision": revision, "recovery": True}, now,
            )
        elif action == "privatize":
            entry_revision = entry.get("revision")
            rev_bound = isinstance(entry_revision, int) and not isinstance(entry_revision, bool)
            if rev_bound:
                # A privatize entry only governs revisions up to the private
                # revision it created.  A later confirmed republish creates a
                # higher revision that must not be undone when this ledger
                # entry is replayed after applying current increments.
                conn.execute(
                    "UPDATE revisions SET visibility = 'private'"
                    " WHERE memory_id = ? AND revision <= ?",
                    (memory_id, int(entry_revision)),
                )
                conn.execute(
                    "UPDATE projection_map SET status = 'deleted'"
                    " WHERE memory_id = ? AND revision <= ?"
                    "   AND status IN ('pending', 'indexed')",
                    (memory_id, int(entry_revision)),
                )
            else:
                conn.execute("UPDATE revisions SET visibility = 'private' WHERE memory_id = ?", (memory_id,))
                conn.execute(
                    "UPDATE projection_map SET status = 'deleted'"
                    " WHERE memory_id = ? AND status IN ('pending', 'indexed')",
                    (memory_id,),
                )
            row = conn.execute(
                "SELECT current_revision, projection_version FROM memories WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()
            pv = int(row["projection_version"]) if row is not None else 1
            revision = int(row["current_revision"]) if row is not None and row["current_revision"] is not None else None
            superseded_by_later = (
                rev_bound and revision is not None and revision > int(entry_revision)
            )
            if not superseded_by_later:
                self.db.remove_from_index(conn, memory_id)
                self._enqueue(
                    conn, "memory.visibility.changed", memory_id, pv,
                    {"memory_id": memory_id, "revision": revision, "visibility": "private",
                     "projection_version": pv, "skip_shared": True, "recovery": True}, now,
                )

    # -- small helpers -----------------------------------------------------
    @staticmethod
    def _ensure_scope(conn, tenant_id, scope_id, scope_type) -> None:
        row = conn.execute("SELECT scope_type FROM scopes WHERE tenant_id = ? AND scope_id = ?",
                           (tenant_id, scope_id)).fetchone()
        if row is None:
            conn.execute("INSERT INTO scopes (tenant_id, scope_id, scope_type, display_name, created_at)"
                         " VALUES (?, ?, ?, NULL, ?)", (tenant_id, scope_id, scope_type, ids.utcnow()))
        elif row["scope_type"] != scope_type:
            raise InvalidRequest(f"scope {scope_id} already exists with type {row['scope_type']}")

    @staticmethod
    def _insert_revision(conn, memory_id, revision, text, category, status, visibility, valid_from, valid_to,
                         recorded_at, event_time, supersedes, content_hash, actor, now,
                         *, legacy_metadata_json: str | None = None) -> None:
        conn.execute(
            "INSERT INTO revisions (memory_id, revision, text, category, status, visibility, valid_from, valid_to,"
            " recorded_at, event_time, supersedes, content_hash, created_at, created_by, legacy_metadata_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (memory_id, revision, text, category, status, visibility, valid_from, valid_to, recorded_at,
             event_time, supersedes, content_hash, now, actor, legacy_metadata_json),
        )

    @staticmethod
    def _insert_source(conn, memory_id, revision, source, now) -> None:
        conn.execute(
            "INSERT INTO sources (source_id, memory_id, revision, source_type, origin_event_id, locator,"
            " content_hash, captured_at, trust, sensitivity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (source["source_id"], memory_id, revision, source["source_type"], source.get("origin_event_id"),
             source.get("locator"), source.get("content_hash"), source.get("captured_at", now),
             source.get("trust"), source.get("sensitivity")),
        )

    @staticmethod
    def _insert_claim(conn, memory_id, revision, key, text, category) -> None:
        conn.execute(
            "INSERT INTO claims (claim_id, memory_id, revision, subject, predicate, value_text, value_json,"
            " category, confidence, extractor) VALUES (?, ?, ?, ?, NULL, ?, NULL, ?, 1.0, 'manual')",
            (ids.claim_id(), memory_id, revision, key, text, category),
        )

    @staticmethod
    def _synthetic_source(revision, text, now) -> dict:
        return {"source_id": ids.source_id(), "source_type": "system", "content_hash": ids.text_hash(text), "captured_at": now}

    @staticmethod
    def _project(conn, memory_id, revision, tenant_id, scope_id, visibility, projection_version, now) -> str:
        status = "pending" if visibility == "public" else "skipped"
        conn.execute(
            "INSERT INTO projection_map (memory_id, revision, engine, bank, document_id, status, projection_version,"
            " indexed_at, last_error) VALUES (?, ?, ?, ?, NULL, ?, ?, NULL, NULL)",
            (memory_id, revision, ENGINE, f"{tenant_id}/{scope_id}", status, projection_version),
        )
        return status

    @staticmethod
    def _mark_projections_deleted(conn, memory_id) -> int:
        cursor = conn.execute(
            "UPDATE projection_map SET status = 'deleted' WHERE memory_id = ? AND status IN ('pending', 'indexed')",
            (memory_id,),
        )
        return cursor.rowcount

    @staticmethod
    def _enqueue(conn, event_type, aggregate_id, aggregate_version, payload, now) -> None:
        conn.execute(
            "INSERT INTO outbox (event_id, event_type, aggregate_type, aggregate_id, aggregate_version,"
            " payload_json, created_at, available_at, attempts, done_at) VALUES (?, ?, 'memory', ?, ?, ?, ?, ?, 0, NULL)",
            (ids.event_id(), event_type, aggregate_id, aggregate_version,
             json.dumps(payload, ensure_ascii=False, sort_keys=True), now, now),
        )

    @staticmethod
    def _audit(conn, actor, action, resource_id, revision, request_id, idempotency_key, before_hash, after_hash, now) -> None:
        conn.execute(
            "INSERT INTO audit (audit_id, actor, action, resource_type, resource_id, revision, request_id,"
            " idempotency_key, before_hash, after_hash, created_at)"
            " VALUES (?, ?, ?, 'memory', ?, ?, ?, ?, ?, ?, ?)",
            (ids.event_id(), actor, action, resource_id, revision, request_id, idempotency_key, before_hash, after_hash, now),
        )

    def _tenant_for(self, memory_id: str) -> str:
        row = self.db.conn.execute("SELECT tenant_id FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            raise NotFound(f"memory {memory_id} not found")
        return row["tenant_id"]

    @staticmethod
    def _fetch_memory(conn, memory_id, request_id) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            raise NotFound(f"memory {memory_id} not found", request_id=request_id)
        if row["deleted_at"] is not None:
            raise NotFound(f"memory {memory_id} is deleted", request_id=request_id)
        return row

    @staticmethod
    def _ensure_not_revoked(mem, request_id) -> None:
        if mem["projection_status"] == "revoked":
            raise RevisionConflict("memory is revoked and cannot be modified", request_id=request_id)

    @staticmethod
    def _fetch_revision(conn, memory_id, revision) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM revisions WHERE memory_id = ? AND revision = ?", (memory_id, revision)).fetchone()
        if row is None:
            raise NotFound(f"revision {memory_id}#{revision} not found")
        return row

    @staticmethod
    def _primary_source(conn, memory_id, revision) -> str:
        row = conn.execute(
            "SELECT source_id FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id LIMIT 1",
            (memory_id, revision),
        ).fetchone()
        return row["source_id"] if row else "src_missing"

    def _projection(self, mem) -> dict:
        base = {
            "memory_id": mem["memory_id"],
            "key": mem["key"],
            "tenant_id": mem["tenant_id"],
            "scope_id": mem["scope_id"],
            "category": mem["current_category"],
            "projection_version": mem["projection_version"],
        }
        if mem["deleted_at"] is not None:
            return {**base, "status": "empty", "reason": "memory_deleted", "revision": mem["current_revision"]}
        if mem["projection_status"] == "revoked":
            return {**base, "status": "empty", "reason": "memory_revoked", "revision": mem["current_revision"]}
        if mem["projection_status"] == "conflict":
            return {**base, "status": "conflict", "conflicts": self._conflict_views(mem)}
        revision = self.db.conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?", (mem["memory_id"], mem["current_revision"])
        ).fetchone()
        source = self._primary_source(self.db.conn, mem["memory_id"], mem["current_revision"])
        return {
            **base,
            "status": "ok",
            "revision": revision["revision"],
            "visibility": revision["visibility"],
            "text": revision["text"],
            "source_id": source,
            "valid_from": revision["valid_from"],
            "valid_to": revision["valid_to"],
        }

    def _conflict_views(self, mem) -> list[dict]:
        rows = self.db.conn.execute(
            "SELECT * FROM conflicts WHERE tenant_id = ? AND scope_id = ? AND key = ? AND status = 'open'",
            (mem["tenant_id"], mem["scope_id"], mem["key"]),
        ).fetchall()
        views = []
        for conflict in rows:
            claims = self.db.conn.execute(
                "SELECT cc.memory_id, cc.revision, r.text FROM conflict_claims cc"
                " JOIN revisions r ON r.memory_id = cc.memory_id AND r.revision = cc.revision"
                " WHERE cc.conflict_id = ?", (conflict["conflict_id"],)
            ).fetchall()
            views.append({
                "key": mem["key"],
                "candidates": [
                    {"memory_id": c["memory_id"], "revision": c["revision"],
                     "source_id": self._primary_source(self.db.conn, c["memory_id"], c["revision"]),
                     "text": c["text"]}
                    for c in claims
                ],
            })
        return views

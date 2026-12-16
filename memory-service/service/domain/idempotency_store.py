"""Persisted ``Idempotency-Key`` state machine (M0.7.3, M1).

Same rules as the storage-free reference in ``contracts.idempotency``, but the
record lives in the governance database and is written **inside the same
``BEGIN IMMEDIATE`` transaction** as the business change.  Consequences:

* a retryable failure rolls the whole transaction back, so the in-progress row
  disappears and the same key can be retried safely;
* a committed receipt and the business rows appear and disappear together, so an
  acknowledged response is never lost and an uncommitted one never replays as
  success.
"""
from __future__ import annotations

import json
import sqlite3

from contracts.idempotency import (
    BeginOutcome,
    Receipt,
    canonical_request_hash,
    strip_idempotency_key,
)
from service.ids import utcnow


class PersistentIdempotency:
    def begin(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        key: str,
        method: str,
        path: str,
        payload: dict | None,
    ) -> tuple[BeginOutcome, Receipt | None]:
        operation = f"{method.upper()} {path}"
        request_hash = canonical_request_hash(method, path, tenant_id, strip_idempotency_key(payload or {}))
        row = conn.execute(
            "SELECT operation, request_hash, state, response_status, response_json, resource_type,"
            " resource_id, revision FROM idempotency WHERE tenant_id = ? AND key = ?",
            (tenant_id, key),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO idempotency (tenant_id, key, operation, request_hash, state, attempts, created_at)"
                " VALUES (?, ?, ?, ?, 'in_progress', 1, ?)",
                (tenant_id, key, operation, request_hash, utcnow()),
            )
            return BeginOutcome.NEW, None
        if row["operation"] != operation or row["request_hash"] != request_hash:
            return BeginOutcome.CONFLICT, None
        if row["state"] == "in_progress":
            return BeginOutcome.IN_PROGRESS, None
        if row["state"] == "committed":
            receipt = Receipt(
                status_code=int(row["response_status"]),
                body=json.loads(row["response_json"]),
                resource_type=row["resource_type"],
                resource_id=row["resource_id"],
                revision=row["revision"],
            )
            return BeginOutcome.REPLAY, receipt
        # A failed attempt may be retried with the same key.
        conn.execute(
            "UPDATE idempotency SET state = 'in_progress', attempts = attempts + 1, completed_at = NULL"
            " WHERE tenant_id = ? AND key = ?",
            (tenant_id, key),
        )
        return BeginOutcome.NEW, None

    def commit(
        self,
        conn: sqlite3.Connection,
        *,
        tenant_id: str,
        key: str,
        receipt: Receipt,
        request_id: str | None = None,
    ) -> None:
        conn.execute(
            "UPDATE idempotency SET state = 'committed', response_status = ?, response_json = ?,"
            " resource_type = ?, resource_id = ?, revision = ?, request_id = ?, completed_at = ?"
            " WHERE tenant_id = ? AND key = ?",
            (
                receipt.status_code,
                json.dumps(receipt.body, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                receipt.resource_type,
                receipt.resource_id,
                receipt.revision,
                request_id,
                utcnow(),
                tenant_id,
                key,
            ),
        )

    def fail(self, conn: sqlite3.Connection, *, tenant_id: str, key: str) -> None:
        conn.execute(
            "UPDATE idempotency SET state = 'failed', completed_at = ? WHERE tenant_id = ? AND key = ?",
            (utcnow(), tenant_id, key),
        )

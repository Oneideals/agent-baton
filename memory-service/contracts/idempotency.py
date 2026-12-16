"""Reference semantics for the Memory API ``Idempotency-Key`` contract (M0.7.3).

This is deliberately storage-free.  M1 implements the same state machine in a
transaction next to the governance write; this module lets the contract be
tested before the service exists.

Rules:

* The header is authoritative for every mutating endpoint.  The legacy
  ``idempotency_key`` field of ``CREATE_MEMORY_REQUEST`` is accepted only when
  the header is absent, and must match it when both are present.
* A key is scoped to ``(tenant_id, key)``.  The request hash binds the
  operation, path, tenant and canonical payload, so reusing a key for another
  endpoint or another payload is a conflict, never a replay.
* A committed receipt is replayed byte-for-byte.  A concurrent duplicate sees
  ``in_progress``.  A retryable failure clears the in-progress record so the
  same key may be retried.  Deterministic 4xx outcomes (including
  ``revision_conflict``) are committed receipts; retrying the same key returns
  the same 4xx instead of causing an automatic retry.
"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BeginOutcome(str, Enum):
    NEW = "new"
    REPLAY = "replay"
    IN_PROGRESS = "in_progress"
    CONFLICT = "conflict"


class RecordState(str, Enum):
    IN_PROGRESS = "in_progress"
    COMMITTED = "committed"
    FAILED = "failed"


@dataclass(frozen=True)
class Receipt:
    status_code: int
    body: dict[str, Any]
    resource_type: str | None = None
    resource_id: str | None = None
    revision: int | None = None


@dataclass
class Record:
    tenant_id: str
    key: str
    operation: str
    request_hash: str
    state: RecordState = RecordState.IN_PROGRESS
    receipt: Receipt | None = None
    attempts: int = 1


def strip_idempotency_key(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy without the deprecated top-level body idempotency key."""
    return {key: value for key, value in payload.items() if key != "idempotency_key"}


def canonical_request_hash(method: str, path: str, tenant_id: str, payload: dict[str, Any] | None) -> str:
    body = json.dumps(
        payload if payload is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    material = "\n".join((method.upper(), path, tenant_id, body))
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def resolve_idempotency_key(header_value: str | None, body_value: str | None) -> tuple[str | None, str | None]:
    """Return ``(key, error)``; header wins but may not disagree with the body."""
    key = (header_value or "").strip() or None
    body_key = (body_value or "").strip() or None
    if key and body_key and key != body_key:
        return None, "Idempotency-Key header and body idempotency_key disagree"
    key = key or body_key
    if key is None:
        return None, "Idempotency-Key header is required for mutating requests"
    if len(key) > 300:
        return None, "Idempotency-Key is longer than 300 characters"
    return key, None


class MemoryIdempotency:
    """Thread-safe in-memory reference store; not a production implementation."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], Record] = {}
        self._lock = threading.Lock()

    def begin(
        self,
        *,
        tenant_id: str,
        key: str,
        method: str,
        path: str,
        payload: dict[str, Any] | None,
    ) -> tuple[BeginOutcome, Receipt | None]:
        operation = f"{method.upper()} {path}"
        request_hash = canonical_request_hash(method, path, tenant_id, strip_idempotency_key(payload or {}))
        with self._lock:
            record = self._records.get((tenant_id, key))
            if record is None:
                self._records[(tenant_id, key)] = Record(
                    tenant_id=tenant_id,
                    key=key,
                    operation=operation,
                    request_hash=request_hash,
                )
                return BeginOutcome.NEW, None
            if record.operation != operation or record.request_hash != request_hash:
                return BeginOutcome.CONFLICT, None
            if record.state is RecordState.IN_PROGRESS:
                return BeginOutcome.IN_PROGRESS, None
            if record.state is RecordState.COMMITTED:
                return BeginOutcome.REPLAY, record.receipt
            # A failed attempt may be retried with the same key.
            record.state = RecordState.IN_PROGRESS
            record.attempts += 1
            record.receipt = None
            return BeginOutcome.NEW, None

    def commit(
        self,
        *,
        tenant_id: str,
        key: str,
        receipt: Receipt,
    ) -> None:
        with self._lock:
            record = self._records[(tenant_id, key)]
            record.state = RecordState.COMMITTED
            record.receipt = receipt

    def fail(self, *, tenant_id: str, key: str) -> None:
        """Mark a retryable failure; the next request may start a new attempt."""
        with self._lock:
            record = self._records[(tenant_id, key)]
            record.state = RecordState.FAILED

    def get(self, tenant_id: str, key: str) -> Record | None:
        with self._lock:
            record = self._records.get((tenant_id, key))
            if record is None:
                return None
            return Record(
                tenant_id=record.tenant_id,
                key=record.key,
                operation=record.operation,
                request_hash=record.request_hash,
                state=record.state,
                receipt=record.receipt,
                attempts=record.attempts,
            )

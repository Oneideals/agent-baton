"""Deterministic engine bank names for governed scopes and generations.

Hindsight bank identifiers are not user-facing.  The Memory Service maps each
(tenant, scope, engine generation) tuple onto an opaque, path-safe identifier so
full rebuilds can write a fresh generation without exposing old projections.
"""
from __future__ import annotations

import hashlib


def bank_for_scope(tenant_id: str, scope_id: str, generation: int = 1) -> str:
    if not tenant_id or not scope_id:
        raise ValueError("tenant_id and scope_id are required")
    digest = hashlib.sha256(
        f"{tenant_id}\x1f{scope_id}\x1fg{int(generation)}".encode("utf-8")
    ).hexdigest()[:32]
    return f"ms-{digest}"


def document_id_for(memory_id: str, revision: int) -> str:
    return f"{memory_id}__r{int(revision)}"

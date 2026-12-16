"""Frozen field schemas for Memory API v1 (M0.2).

Schemas cover shape, required fields, enum values and basic constraints.  Rules
that depend on two fields (status vs. items, degraded must explain itself) live
in ``contracts.semantics``.
"""
from __future__ import annotations

from .api_v1 import (
    CLEANUP_STATES,
    COVERAGES,
    ERROR_HTTP_STATUS,
    INDEX_STATES,
    MEMORY_CATEGORIES,
    RESPONSE_STATUSES,
    RETRIEVAL_MODES,
    REVISION_STATUSES,
    SCOPE_TYPES,
    SOURCE_TYPES,
    VISIBILITIES,
)

SCOPE = {
    "type": "object",
    "required": ["tenant_id", "scope_id", "scope_type"],
    "additionalProperties": False,
    "properties": {
        "tenant_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "scope_id": {"type": "string", "minLength": 1, "maxLength": 200},
        "scope_type": {"type": "string", "enum": list(SCOPE_TYPES)},
    },
}

SOURCE = {
    "type": "object",
    "required": ["source_id", "source_type"],
    "additionalProperties": False,
    "properties": {
        "source_id": {"type": "string", "minLength": 1, "maxLength": 300},
        "source_type": {"type": "string", "enum": list(SOURCE_TYPES)},
        "origin_event_id": {"type": "string", "minLength": 1, "maxLength": 300},
        "content_hash": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        "captured_at": {"type": "string", "minLength": 1},
        "processing": {"type": "array", "items": {"type": "string", "minLength": 1}},
    },
}

EVIDENCE = {
    "type": "object",
    "required": ["source_id", "revision"],
    "additionalProperties": False,
    "properties": {
        "source_id": {"type": "string", "minLength": 1},
        "revision": {"type": "integer", "minimum": 1},
    },
}

SEARCH_ITEM = {
    "type": "object",
    "required": ["memory_id", "revision", "key", "text", "source_id", "evidence"],
    "additionalProperties": False,
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "revision": {"type": "integer", "minimum": 1},
        "key": {"type": "string", "minLength": 1},
        "text": {"type": "string", "minLength": 1},
        "source_id": {"type": "string", "minLength": 1},
        "score": {"type": "number"},
        "valid_from": {"type": "string"},
        "valid_to": {"type": "string"},
        "occurred_start": {"type": "string"},
        "occurred_end": {"type": "string"},
        "evidence": {"type": "array", "minItems": 1, "items": EVIDENCE},
    },
}

CONFLICT = {
    "type": "object",
    "required": ["key", "candidates"],
    "additionalProperties": False,
    "properties": {
        "key": {"type": "string", "minLength": 1},
        "candidates": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "required": ["memory_id", "revision", "source_id", "text"],
                "additionalProperties": False,
                "properties": {
                    "memory_id": {"type": "string", "minLength": 1},
                    "revision": {"type": "integer", "minimum": 1},
                    "source_id": {"type": "string", "minLength": 1},
                    "text": {"type": "string", "minLength": 1},
                },
            },
        },
    },
}

LEGACY_METADATA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "files": {"type": "array", "items": {"type": "string"}},
        "verified": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "source_session": {"type": "string", "maxLength": 1000},
        "superseded_by": {"type": "string", "maxLength": 300},
        "legacy_status": {"type": "string", "enum": ["active", "superseded"]},
        "legacy_private": {"type": "boolean"},
        "legacy_scope_label": {"type": "string", "maxLength": 500},
        "legacy_original_project": {"type": "string", "maxLength": 1000},
    },
}

LEGACY_METADATA_HISTORY_FIELDS = {
    "files": {"type": "array", "items": {"type": "string"}},
    "verified": {"type": "boolean"},
    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    "source_session": {"type": "string", "maxLength": 1000},
    "superseded_by": {"type": "string", "maxLength": 300},
    "legacy_status": {"type": "string", "enum": ["active", "superseded"]},
    "legacy_private": {"type": "boolean"},
    "legacy_scope_label": {"type": "string", "maxLength": 500},
    "legacy_original_project": {"type": "string", "maxLength": 1000},
}

HISTORY_REVISION = {
    "type": "object",
    "required": ["revision", "status", "source_id", "recorded_at"],
    "additionalProperties": False,
    "properties": {
        "revision": {"type": "integer", "minimum": 1},
        "status": {"type": "string", "enum": list(REVISION_STATUSES)},
        "source_id": {"type": "string", "minLength": 1},
        "recorded_at": {"type": "string", "minLength": 1},
        "text": {"type": "string", "minLength": 1},
        "valid_from": {"type": "string"},
        "valid_to": {"type": "string"},
        "occurred_start": {"type": "string"},
        "occurred_end": {"type": "string"},
        "supersedes": {"type": "integer", "minimum": 1},
        "category": {"type": "string", "enum": list(MEMORY_CATEGORIES)},
        "visibility": {"type": "string", "enum": list(VISIBILITIES)},
        **LEGACY_METADATA_HISTORY_FIELDS,
    },
}

CONTEXT_ITEM = {
    "type": "object",
    "required": ["memory_id", "revision", "key", "text", "source_id"],
    "additionalProperties": False,
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "revision": {"type": "integer", "minimum": 1},
        "key": {"type": "string", "minLength": 1},
        "text": {"type": "string", "minLength": 1},
        "source_id": {"type": "string", "minLength": 1},
    },
}

SCHEMAS = {
    "SCOPE": SCOPE,
    "SOURCE": SOURCE,
    "EVIDENCE": EVIDENCE,
    "SEARCH_ITEM": SEARCH_ITEM,
    "CONFLICT": CONFLICT,
    "CREATE_MEMORY_REQUEST": {
        "type": "object",
        "required": ["scope", "key", "category", "text", "source", "visibility"],
        "additionalProperties": False,
        "properties": {
            "scope": SCOPE,
            "key": {"type": "string", "minLength": 1, "maxLength": 200},
            "category": {"type": "string", "enum": list(MEMORY_CATEGORIES)},
            "text": {"type": "string", "minLength": 1, "maxLength": 16000},
            "source": SOURCE,
            "visibility": {"type": "string", "enum": list(VISIBILITIES)},
            "event_time": {"type": "string"},
            "expires_at": {"type": "string"},
            "legacy_metadata": LEGACY_METADATA,
            "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 300},
        },
    },
    "CREATE_MEMORY_RESPONSE": {
        "type": "object",
        "required": ["memory_id", "revision", "receipt", "index_state"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "revision": {"type": "integer", "minimum": 1},
            "receipt": {"type": "string", "minLength": 1},
            "index_state": {"type": "string", "enum": list(INDEX_STATES)},
        },
    },
    "REVISION_REQUEST": {
        "type": "object",
        "required": ["expected_revision", "text", "reason"],
        "additionalProperties": False,
        "properties": {
            "expected_revision": {"type": "integer", "minimum": 1},
            "text": {"type": "string", "minLength": 1, "maxLength": 16000},
            "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            "valid_from": {"type": "string"},
            "valid_to": {"type": "string"},
            "occurred_start": {"type": "string"},
            "occurred_end": {"type": "string"},
            # Optional per-revision category and migrated legacy metadata.
            "category": {"type": "string", "enum": list(MEMORY_CATEGORIES)},
            "legacy_metadata": LEGACY_METADATA,
            # Optional provenance for revisions (used by the one-time importer).
            "source": SOURCE,
        },
    },
    "REVOKE_REQUEST": {
        "type": "object",
        "required": ["expected_revision", "reason"],
        "additionalProperties": False,
        "properties": {
            "expected_revision": {"type": "integer", "minimum": 1},
            "reason": {"type": "string", "minLength": 1, "maxLength": 500},
        },
    },
    "REVOKE_RESPONSE": {
        "type": "object",
        "required": ["memory_id", "revision", "revoked", "cleanup", "receipt"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "revision": {"type": "integer", "minimum": 1},
            "revoked": {"type": "boolean"},
            "receipt": {"type": "string", "minLength": 1},
            "cleanup": {
                "type": "object",
                "required": ["engine_pending", "cache_pending"],
                "additionalProperties": False,
                "properties": {
                    "engine_pending": {"type": "integer", "minimum": 0},
                    "cache_pending": {"type": "integer", "minimum": 0},
                },
            },
        },
    },
    "DELETE_MEMORY_RESPONSE": {
        "type": "object",
        "required": ["memory_id", "deleted", "physical_cleanup", "receipt"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "deleted": {"type": "boolean"},
            "physical_cleanup": {"type": "string", "enum": list(CLEANUP_STATES)},
            "receipt": {"type": "string", "minLength": 1},
        },
    },
    "SEARCH_REQUEST": {
        "type": "object",
        "required": ["query", "scopes"],
        "additionalProperties": False,
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 2000},
            "scopes": {"type": "array", "minItems": 1, "items": SCOPE},
            "category": {"type": "string", "enum": list(MEMORY_CATEGORIES)},
            "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
            "as_of": {"type": "string"},
            "timezone": {"type": "string"},
            "time_intent": {"type": "string", "enum": ["instant", "date"], "default": "instant"},
            "mode": {"type": "string", "enum": ["lexical", "semantic", "hybrid"]},
            "min_receipt": {"type": "string"},
        },
    },
    "SEARCH_RESPONSE": {
        "type": "object",
        "required": ["status", "retrieval", "coverage", "items", "assumptions", "conflicts", "request_id"],
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": list(RESPONSE_STATUSES)},
            "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
            "retrieval": {"type": "string", "enum": list(RETRIEVAL_MODES)},
            "coverage": {"type": "string", "enum": list(COVERAGES)},
            "items": {"type": "array", "items": SEARCH_ITEM},
            "assumptions": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "conflicts": {"type": "array", "items": CONFLICT},
            "request_id": {"type": "string", "minLength": 1},
        },
    },
    "HISTORY_REVISION": HISTORY_REVISION,
    "HISTORY_RESPONSE": {
        "type": "object",
        "required": ["memory_id", "revisions"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "revisions": {"type": "array", "minItems": 1, "items": HISTORY_REVISION},
        },
    },
    "SNAPSHOT_RESPONSE": {
        "type": "object",
        "required": ["snapshot_id", "watermark", "items", "complete"],
        "additionalProperties": False,
        "properties": {
            "snapshot_id": {"type": "string", "minLength": 1},
            "watermark": {"type": "string", "minLength": 1},
            "items": {"type": "array", "items": SEARCH_ITEM},
            "complete": {"type": "boolean"},
            "next_page": {"type": "string", "minLength": 1},
        },
    },
    "CONTEXT_ITEM": CONTEXT_ITEM,
    "CONTEXT_RESPONSE": {
        "type": "object",
        "required": ["items", "truncated", "generated_by", "request_id"],
        "additionalProperties": False,
        "properties": {
            "items": {"type": "array", "items": CONTEXT_ITEM},
            "truncated": {"type": "boolean"},
            "generated_by": {"type": "string", "enum": ["none", "engine"]},
            "request_id": {"type": "string", "minLength": 1},
        },
    },
    "STATUS_RESPONSE": {
        "type": "object",
        "required": ["status", "version", "capabilities"],
        "additionalProperties": False,
        "properties": {
            "status": {"type": "string", "enum": ["ok", "degraded", "unavailable"]},
            "version": {"type": "string", "minLength": 1},
            "capabilities": {
                "type": "object",
                "additionalProperties": {"type": "boolean"},
            },
            "latency_ms": {"type": "number", "minimum": 0},
            "backlog": {
                "type": "object",
                "additionalProperties": {"type": "integer", "minimum": 0},
            },
        },
    },
    "ERROR_RESPONSE": {
        "type": "object",
        "required": ["code", "message", "retryable", "request_id"],
        "additionalProperties": False,
        "properties": {
            "code": {"type": "string", "enum": sorted(ERROR_HTTP_STATUS)},
            "message": {"type": "string", "minLength": 1, "maxLength": 1000},
            "retryable": {"type": "boolean"},
            "request_id": {"type": "string", "minLength": 1},
        },
    },
}


def get_schema(name: str) -> dict:
    return SCHEMAS[name]

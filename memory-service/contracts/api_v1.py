"""Memory API v1 vocabulary and frozen compatibility samples (M0.2).

This module has no storage, engine or web dependency.  It is the machine-
readable source for field names, enum values and error semantics.  The
human-readable summary lives in ``api_v1.md``.
"""
from __future__ import annotations

API_VERSION = "v1"

IDEMPOTENCY_KEY_HEADER = "Idempotency-Key"
IDEMPOTENT_REPLAY_HEADER = "Idempotent-Replayed"
MUTATING_ENDPOINTS = (
    ("POST", "/v1/memories"),
    ("POST", "/v1/memories/{id}/revisions"),
    ("POST", "/v1/memories/{id}/revoke"),
    ("DELETE", "/v1/memories/{id}"),
)

RESPONSE_STATUSES = ("ok", "empty", "insufficient_evidence", "conflict", "degraded", "unavailable")
MEMORY_CATEGORIES = ("preference", "decision", "plan", "project", "progress", "lesson", "episode", "observation")
VISIBILITIES = ("public", "private")
REVISION_STATUSES = ("active", "superseded", "revoked", "deleted")
INDEX_STATES = ("pending", "indexed", "failed", "skipped")
RETRIEVAL_MODES = ("lexical", "semantic", "hybrid", "none")
COVERAGES = ("full", "partial", "none")
SCOPE_TYPES = ("global", "project", "personal")
SOURCE_TYPES = ("agent", "human", "import", "system")
CLEANUP_STATES = ("pending", "done", "partial")

# HTTP mapping required by the plan: authorization 403/404 by resource policy,
# revision/idempotency conflicts 409, invalid input 422, rate limit 429,
# dependency failures 503.  A failure of the authoritative read must never be
# reported as an empty result.
ERROR_HTTP_STATUS = {
    "invalid_request": 422,
    "not_found": 404,
    "forbidden": 403,
    "revision_conflict": 409,
    "idempotency_conflict": 409,
    "idempotency_in_progress": 409,
    "stale_route": 409,
    "rate_limited": 429,
    "dependency_unavailable": 503,
    "engine_unavailable": 503,
}
ERROR_RETRYABLE = {
    "rate_limited": True,
    "dependency_unavailable": True,
    "engine_unavailable": False,
    "idempotency_in_progress": True,
}


def error_retryable(code: str) -> bool:
    """Unknown codes are treated conservatively as non-retryable."""
    return bool(ERROR_RETRYABLE.get(code, False))


# Compatibility samples are frozen JSON documents.  Tests validate every sample
# against its schema and use mutated copies to prove the validator can fail.
SAMPLE_SCHEMAS = {
    "create_memory_request.json": "CREATE_MEMORY_REQUEST",
    "create_memory_response.json": "CREATE_MEMORY_RESPONSE",
    "revision_request.json": "REVISION_REQUEST",
    "revoke_request.json": "REVOKE_REQUEST",
    "revoke_response.json": "REVOKE_RESPONSE",
    "delete_memory_response.json": "DELETE_MEMORY_RESPONSE",
    "search_request.json": "SEARCH_REQUEST",
    "search_degraded_response.json": "SEARCH_RESPONSE",
    "search_empty_response.json": "SEARCH_RESPONSE",
    "search_insufficient_evidence_response.json": "SEARCH_RESPONSE",
    "search_conflict_response.json": "SEARCH_RESPONSE",
    "history_response.json": "HISTORY_RESPONSE",
    "snapshot_response.json": "SNAPSHOT_RESPONSE",
    "context_response.json": "CONTEXT_RESPONSE",
    "status_response.json": "STATUS_RESPONSE",
    "error_revision_conflict.json": "ERROR_RESPONSE",
    "error_engine_unavailable.json": "ERROR_RESPONSE",
}

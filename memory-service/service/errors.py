"""Domain errors mapped onto the frozen Memory API v1 error vocabulary.

Every error carries a stable ``code`` from ``contracts.api_v1`` so the wire layer
(M2) can reuse it unchanged.  ``body`` produces a valid ``ERROR_RESPONSE``.
"""
from __future__ import annotations

from contracts.api_v1 import ERROR_HTTP_STATUS, error_retryable


class GovernanceError(Exception):
    code = "invalid_request"

    def __init__(self, message: str, *, request_id: str | None = None, details: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.request_id = request_id
        self.details = details or {}

    @property
    def status_code(self) -> int:
        return ERROR_HTTP_STATUS[self.code]

    @property
    def retryable(self) -> bool:
        return error_retryable(self.code)

    def body(self) -> dict:
        # Must validate against ERROR_RESPONSE (additionalProperties: false).
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "request_id": self.request_id or "req_unknown",
        }


class InvalidRequest(GovernanceError):
    code = "invalid_request"


class NotFound(GovernanceError):
    code = "not_found"


class Forbidden(GovernanceError):
    code = "forbidden"


class RevisionConflict(GovernanceError):
    code = "revision_conflict"


class IdempotencyConflict(GovernanceError):
    code = "idempotency_conflict"


class IdempotencyInProgress(GovernanceError):
    code = "idempotency_in_progress"

    def __init__(self, message: str = "an identical request is still in progress", **kwargs) -> None:
        super().__init__(message, **kwargs)


class DependencyUnavailable(GovernanceError):
    code = "dependency_unavailable"

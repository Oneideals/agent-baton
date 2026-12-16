"""Deterministic engine used when no retrieval provider is configured.

Every method returns UNAVAILABLE with a non-retryable error.  The Memory Service
must translate that into the API-level ``insufficient_evidence`` or
``unavailable`` status while still serving authoritative reads from its own
database.  It must never translate it into ``empty``.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from .capabilities import empty_capabilities
from .protocol import (
    EngineCapabilities,
    EngineDocument,
    EngineDocumentResult,
    EngineOperation,
    EngineRecallResult,
    EngineReflectResult,
    EngineStatus,
    unavailable_error,
)


class EmptyEngine:
    def capabilities(self) -> EngineCapabilities:
        return empty_capabilities()

    def _unavailable(self) -> EngineStatus:
        return EngineStatus.UNAVAILABLE

    def retain(self, document: EngineDocument) -> EngineOperation:
        return EngineOperation(operation_id="", status=self._unavailable(), error=unavailable_error())

    def operation_status(self, operation_id: str) -> EngineOperation:
        return EngineOperation(operation_id=operation_id, status=self._unavailable(), error=unavailable_error())

    def recall(self, query: str, *, scopes: Sequence[Mapping[str, Any]], top_k: int = 10) -> EngineRecallResult:
        return EngineRecallResult(status=self._unavailable(), error=unavailable_error())

    def read_document(self, memory_id: str, revision: int) -> EngineDocumentResult:
        return EngineDocumentResult(status=self._unavailable(), error=unavailable_error())

    def remove_document(self, memory_id: str, revision: int) -> EngineOperation:
        return EngineOperation(operation_id="", status=self._unavailable(), error=unavailable_error())

    def reflect(self, query: str, *, scopes: Sequence[Mapping[str, Any]]) -> EngineReflectResult:
        return EngineReflectResult(status=self._unavailable(), error=unavailable_error())

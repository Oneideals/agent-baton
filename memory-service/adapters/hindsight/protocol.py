"""Internal engine protocol shared by the Memory Service and the Hindsight adapter.

The Memory Service owns governance, authorization, revision history and the
authoritative database.  The engine is an untrusted accelerator: it stores the
derived representation and may answer recall, but its answer is never evidence
by itself and its failure must never look like "no memory exists".

This module must not import the upstream ``hindsight`` package, model runtime
packages, or BATON runtime modules; see ``tools/check_import_boundary.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable


class EngineStatus(str, Enum):
    OK = "ok"
    EMPTY = "empty"
    PENDING = "pending"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class EngineError:
    code: str
    message: str
    retryable: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineCapabilities:
    version: str
    capabilities: Mapping[str, bool]
    notes: str = ""


@dataclass(frozen=True)
class EngineDocument:
    memory_id: str
    revision: int
    text: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineOperation:
    operation_id: str
    status: EngineStatus
    error: EngineError | None = None


@dataclass(frozen=True)
class EngineRecallHit:
    memory_id: str
    revision: int
    text: str
    score: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineRecallResult:
    status: EngineStatus
    hits: Sequence[EngineRecallHit] = ()
    error: EngineError | None = None


@dataclass(frozen=True)
class EngineDocumentResult:
    status: EngineStatus
    document: EngineDocument | None = None
    error: EngineError | None = None


@dataclass(frozen=True)
class EngineReflectResult:
    status: EngineStatus
    text: str = ""
    citations: Sequence[str] = ()
    error: EngineError | None = None


@runtime_checkable
class InternalEngine(Protocol):
    """Minimal engine surface.  Adapters add a guard around every call."""

    def capabilities(self) -> EngineCapabilities:
        ...

    def retain(self, document: EngineDocument) -> EngineOperation:
        ...

    def operation_status(self, operation_id: str) -> EngineOperation:
        ...

    def recall(self, query: str, *, scopes: Sequence[Mapping[str, Any]], top_k: int = 10) -> EngineRecallResult:
        ...

    def read_document(self, memory_id: str, revision: int) -> EngineDocumentResult:
        ...

    def remove_document(self, memory_id: str, revision: int) -> EngineOperation:
        ...

    def reflect(self, query: str, *, scopes: Sequence[Mapping[str, Any]]) -> EngineReflectResult:
        ...


CAPABILITY_NAMES = ("health", "config", "retain", "operation_status", "recall", "document", "reflect")


def unavailable_error() -> EngineError:
    return EngineError(
        code="engine_unavailable",
        message="the retrieval engine is not configured in this profile",
        retryable=False,
    )

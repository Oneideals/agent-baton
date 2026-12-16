"""Official Hindsight 1.3.2 HTTP adapter (stdlib only, M3).

The adapter implements the internal ``InternalEngine`` protocol over Hindsight's
public HTTP API.  It never imports the upstream package or model runtime, never
reads another engine's storage, and only talks to the configured loopback base
URL.  Every failure is normalized into ``EngineStatus``/``EngineError`` so the
Memory Service can distinguish unavailable from empty.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .banks import bank_for_scope, document_id_for
from .capabilities import REFERENCE_VERSION
from .protocol import (
    CAPABILITY_NAMES,
    EngineCapabilities,
    EngineDocument,
    EngineDocumentResult,
    EngineError,
    EngineOperation,
    EngineRecallHit,
    EngineRecallResult,
    EngineReflectResult,
    EngineStatus,
)


class _HttpFailure(RuntimeError):
    def __init__(self, status: int | None, code: str, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable

    def error(self) -> EngineError:
        return EngineError(
            code=self.code,
            message=self.message[:500],
            retryable=self.retryable,
            details={"http_status": self.status} if self.status is not None else {},
        )


def _error_from_exception(exc: BaseException, action: str) -> _HttpFailure:
    if isinstance(exc, _HttpFailure):
        return exc
    if isinstance(exc, urllib.error.HTTPError):
        retryable = exc.code >= 500 or exc.code == 429
        return _HttpFailure(
            exc.code,
            "engine_unavailable" if retryable else "engine_rejected",
            f"hindsight {action} returned HTTP {exc.code}",
            retryable,
        )
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return _HttpFailure(None, "engine_timeout", f"hindsight {action} timed out", True)
    if isinstance(exc, urllib.error.URLError):
        return _HttpFailure(None, "engine_unavailable", f"hindsight {action} is unreachable", True)
    if isinstance(exc, OSError):
        return _HttpFailure(None, "engine_unavailable", f"hindsight {action} failed", True)
    if isinstance(exc, ValueError):
        return _HttpFailure(None, "engine_protocol_error", f"hindsight {action} returned invalid JSON", False)
    return _HttpFailure(None, "engine_error", f"hindsight {action} failed", False)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject every HTTP redirect instead of following it off the base URL."""

    def _reject(self, req, fp, code, msg, headers):
        raise _HttpFailure(
            int(code),
            "engine_redirect_rejected",
            f"hindsight redirect HTTP {code} rejected",
            False,
        )

    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


class HindsightHttpEngine:
    """HTTP adapter for the pinned official Hindsight API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 2.0,
        recall_timeout: float = 0.8,
        write_timeout: float = 10.0,
        async_retain: bool = False,
        enable_reflect: bool = False,
        generation: int = 1,
        api_key: str | None = None,
        default_budget: str = "mid",
        max_tokens: int = 4096,
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("HindsightHttpEngine only accepts a loopback base URL")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("HindsightHttpEngine base URL must not include a path, query or fragment")
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        self.timeout = float(timeout)
        self.recall_timeout = float(recall_timeout)
        self.write_timeout = float(write_timeout)
        self.async_retain = bool(async_retain)
        self.enable_reflect = bool(enable_reflect)
        self.generation = int(generation)
        self.api_key = api_key
        self.default_budget = default_budget
        self.max_tokens = int(max_tokens)
        self._operation_banks: dict[str, str] = {}
        self._document_banks: dict[str, str] = {}

    # -- HTTP plumbing -----------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _call(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        action: str = "request",
        allow_statuses: tuple[int, ...] = (),
    ) -> tuple[int, dict[str, Any]]:
        data = None
        if payload is not None:
            data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers=self._headers(),
        )
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                status = int(response.status)
        except urllib.error.HTTPError as exc:
            if exc.code in allow_statuses:
                try:
                    raw = exc.read()
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {}
                return exc.code, body if isinstance(body, dict) else {}
            raise _error_from_exception(exc, action) from exc
        except Exception as exc:
            raise _error_from_exception(exc, action) from exc
        if not raw:
            return status, {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise _HttpFailure(
                status, "engine_protocol_error", f"hindsight {action} returned invalid JSON", False
            ) from exc
        if not isinstance(parsed, dict):
            raise _HttpFailure(
                status, "engine_protocol_error", f"hindsight {action} returned a non-object", False
            )
        return status, parsed

    @staticmethod
    def _bank_path(bank: str) -> str:
        return urllib.parse.quote(bank, safe="")

    @staticmethod
    def _doc_path(document_id: str) -> str:
        return urllib.parse.quote(document_id, safe="")

    def ensure_bank(self, bank: str) -> None:
        path = f"/v1/default/banks/{self._bank_path(bank)}"
        self._call("PUT", path, {}, action="ensure_bank", allow_statuses=(409,))

    # -- InternalEngine ----------------------------------------------------
    def capabilities(self) -> EngineCapabilities:
        try:
            _status, body = self._call(
                "GET", "/version", timeout=min(self.timeout, 1.0), action="version"
            )
        except _HttpFailure as exc:
            return EngineCapabilities(
                version="unavailable",
                capabilities={name: False for name in CAPABILITY_NAMES},
                notes=exc.error().message,
            )
        api_version = str(body.get("api_version") or "unknown")
        features = body.get("features") if isinstance(body.get("features"), dict) else {}
        capabilities = {
            "health": True,
            "config": True,
            "retain": True,
            "operation_status": True,
            "recall": True,
            "document": True,
            "reflect": bool(self.enable_reflect and (not features or features.get("llm_configured", True))),
        }
        if api_version != REFERENCE_VERSION:
            return EngineCapabilities(
                version=api_version,
                capabilities={name: False for name in CAPABILITY_NAMES},
                notes=(
                    f"unexpected api_version {api_version}; reference is {REFERENCE_VERSION}; "
                    "capabilities disabled"
                ),
            )
        notes = f"hindsight api_version {api_version}"
        return EngineCapabilities(version=api_version, capabilities=capabilities, notes=notes)

    def retain(self, document: EngineDocument) -> EngineOperation:
        metadata = {str(k): str(v) for k, v in dict(document.metadata).items()}
        try:
            generation = int(metadata.get("generation", self.generation) or self.generation)
            bank = metadata.get("bank") or bank_for_scope(
                metadata.get("tenant_id", ""), metadata.get("scope_id", ""), generation
            )
        except (TypeError, ValueError) as exc:
            return EngineOperation(
                operation_id="",
                status=EngineStatus.FAILED,
                error=EngineError(
                    "invalid_metadata",
                    f"retain requires a valid bank or tenant_id/scope_id/generation: {exc}",
                    False,
                ),
            )
        if not bank:
            return EngineOperation(
                operation_id="",
                status=EngineStatus.FAILED,
                error=EngineError("invalid_metadata", "retain requires a bank or tenant/scope", False),
            )
        document_id = metadata.get("document_id") or document_id_for(document.memory_id, document.revision)
        timestamp = (
            metadata.get("event_time")
            or metadata.get("valid_from")
            or metadata.get("recorded_at")
            or datetime.now(timezone.utc).isoformat()
        )
        item_metadata = {
            **metadata,
            "memory_id": document.memory_id,
            "revision": str(document.revision),
            "document_id": document_id,
            "bank": bank,
        }
        try:
            self.ensure_bank(bank)
            path = f"/v1/default/banks/{self._bank_path(bank)}/memories"
            _status, body = self._call(
                "POST",
                path,
                {
                    "items": [
                        {
                            "content": document.text,
                            "document_id": document_id,
                            "timestamp": timestamp,
                            "metadata": item_metadata,
                        }
                    ],
                    "async": self.async_retain,
                },
                timeout=self.write_timeout,
                action="retain",
            )
        except _HttpFailure as exc:
            return EngineOperation("", EngineStatus.FAILED if not exc.retryable else EngineStatus.UNAVAILABLE, exc.error())
        if body.get("success") is False:
            return EngineOperation(
                str(body.get("operation_id") or ""),
                EngineStatus.FAILED,
                EngineError("engine_rejected", "hindsight retain reported success=false", False),
            )
        self._document_banks[document_id] = bank
        operation_id = str(body.get("operation_id") or "")
        if operation_id:
            self._operation_banks[operation_id] = bank
        status = EngineStatus.PENDING if (self.async_retain and operation_id) else EngineStatus.OK
        return EngineOperation(operation_id=operation_id, status=status)

    def operation_status(self, operation_id: str) -> EngineOperation:
        bank = self._operation_banks.get(operation_id)
        if not bank:
            return EngineOperation(
                operation_id,
                EngineStatus.FAILED,
                EngineError("operation_unknown", "operation bank is not known in this adapter", False),
            )
        path = (
            f"/v1/default/banks/{self._bank_path(bank)}/operations/"
            f"{urllib.parse.quote(operation_id, safe='')}"
        )
        try:
            _status, body = self._call("GET", path, action="operation_status")
        except _HttpFailure as exc:
            return EngineOperation(
                operation_id,
                EngineStatus.UNAVAILABLE if exc.retryable else EngineStatus.FAILED,
                exc.error(),
            )
        raw = str(body.get("status") or "").lower()
        mapping = {
            "pending": EngineStatus.PENDING,
            "processing": EngineStatus.PENDING,
            "completed": EngineStatus.OK,
            "failed": EngineStatus.FAILED,
            "cancelled": EngineStatus.FAILED,
            "not_found": EngineStatus.FAILED,
        }
        status = mapping.get(raw, EngineStatus.FAILED)
        error = None
        if status == EngineStatus.FAILED:
            message = str(body.get("error_message") or f"hindsight operation {raw or 'failed'}")
            error = EngineError("engine_operation_failed", message[:500], raw == "processing")
        return EngineOperation(operation_id, status, error)

    def recall(
        self,
        query: str,
        *,
        scopes: Sequence[Mapping[str, Any]],
        top_k: int = 10,
    ) -> EngineRecallResult:
        if not scopes:
            return EngineRecallResult(status=EngineStatus.OK, hits=())
        hits: dict[tuple[str, int], EngineRecallHit] = {}
        for scope in scopes:
            try:
                tenant_id = str(scope["tenant_id"])
                scope_id = str(scope["scope_id"])
            except (KeyError, TypeError):
                return EngineRecallResult(
                    status=EngineStatus.FAILED,
                    error=EngineError("engine_protocol_error", "scope requires tenant_id and scope_id", False),
                )
            generation = int(scope.get("engine_generation", self.generation) or self.generation)
            bank = bank_for_scope(tenant_id, scope_id, generation)
            path = f"/v1/default/banks/{self._bank_path(bank)}/memories/recall"
            try:
                _status, body = self._call(
                    "POST",
                    path,
                    {
                        "query": query,
                        "budget": self.default_budget,
                        "max_tokens": self.max_tokens,
                        "include": {"entities": None, "chunks": None},
                    },
                    timeout=self.recall_timeout,
                    action="recall",
                    allow_statuses=(404,),
                )
            except _HttpFailure as exc:
                return EngineRecallResult(
                    status=EngineStatus.UNAVAILABLE if exc.retryable else EngineStatus.FAILED,
                    error=exc.error(),
                )
            raw_results = body.get("results") if isinstance(body.get("results"), list) else []
            for item in raw_results:
                if not isinstance(item, dict):
                    continue
                metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                memory_id = metadata.get("memory_id")
                revision_raw = metadata.get("revision")
                if memory_id is None or revision_raw is None:
                    document_id = item.get("document_id") or metadata.get("document_id") or ""
                    if isinstance(document_id, str) and "__r" in document_id:
                        memory_id, revision_raw = document_id.rsplit("__r", 1)
                if memory_id is None or revision_raw is None:
                    continue
                try:
                    revision = int(revision_raw)
                except (TypeError, ValueError):
                    continue
                if revision < 1:
                    continue
                scores = item.get("scores") if isinstance(item.get("scores"), dict) else {}
                score_raw = item.get("score")
                if score_raw is None:
                    for key in ("final", "reranker", "semantic", "keyword"):
                        if isinstance(scores.get(key), (int, float)):
                            score_raw = scores.get(key)
                            break
                try:
                    score = float(score_raw or 0.0)
                except (TypeError, ValueError):
                    score = 0.0
                text = item.get("text") or item.get("content") or ""
                if not isinstance(text, str):
                    text = ""
                hit_metadata: dict[str, Any] = {str(k): str(v) for k, v in metadata.items()}
                for score_key in ("final", "reranker", "semantic", "keyword"):
                    value = scores.get(score_key)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        hit_metadata["_engine_" + score_key] = float(value)
                hit = EngineRecallHit(
                    memory_id=str(memory_id),
                    revision=revision,
                    text=text,
                    score=score,
                    metadata=hit_metadata,
                )
                key = (hit.memory_id, hit.revision)
                if key not in hits or score > hits[key].score:
                    hits[key] = hit
        ordered = sorted(hits.values(), key=lambda item: (-item.score, item.memory_id, item.revision))
        return EngineRecallResult(status=EngineStatus.OK, hits=tuple(ordered[: max(1, int(top_k))]))

    def read_document_in_bank(self, bank: str, document_id: str) -> EngineDocumentResult:
        path = (
            f"/v1/default/banks/{self._bank_path(bank)}/documents/"
            f"{self._doc_path(document_id)}"
        )
        try:
            _status, body = self._call(
                "GET", path, action="read_document", allow_statuses=(404,)
            )
        except _HttpFailure as exc:
            return EngineDocumentResult(
                status=EngineStatus.UNAVAILABLE if exc.retryable else EngineStatus.FAILED,
                error=exc.error(),
            )
        if _status == 404:
            return EngineDocumentResult(
                status=EngineStatus.EMPTY,
                error=EngineError("document_not_found", "hindsight document was not found", False),
            )
        metadata = body.get("document_metadata") if isinstance(body.get("document_metadata"), dict) else {}
        metadata = {str(k): str(v) for k, v in metadata.items()}
        memory_id = metadata.get("memory_id")
        revision_raw = metadata.get("revision")
        if memory_id is None or revision_raw is None:
            if "__r" in document_id:
                memory_id, revision_raw = document_id.rsplit("__r", 1)
        try:
            revision = int(revision_raw or 0)
        except (TypeError, ValueError):
            revision = 0
        text = body.get("original_text")
        if not isinstance(text, str) or memory_id is None or revision < 1:
            return EngineDocumentResult(
                status=EngineStatus.FAILED,
                error=EngineError("engine_protocol_error", "hindsight document response is malformed", False),
            )
        metadata["bank"] = bank
        metadata["document_id"] = document_id
        return EngineDocumentResult(
            status=EngineStatus.OK,
            document=EngineDocument(
                memory_id=str(memory_id), revision=revision, text=text, metadata=metadata
            ),
        )

    def read_document(self, memory_id: str, revision: int) -> EngineDocumentResult:
        document_id = document_id_for(memory_id, revision)
        bank = self._document_banks.get(document_id)
        if not bank:
            return EngineDocumentResult(
                status=EngineStatus.FAILED,
                error=EngineError(
                    "document_scope_unknown",
                    "read_document requires a bank; use read_document_in_bank",
                    False,
                ),
            )
        return self.read_document_in_bank(bank, document_id)

    def remove_document_in_bank(self, bank: str, document_id: str) -> EngineOperation:
        path = (
            f"/v1/default/banks/{self._bank_path(bank)}/documents/"
            f"{self._doc_path(document_id)}"
        )
        try:
            _status, body = self._call(
                "DELETE", path, action="remove_document", allow_statuses=(404,)
            )
        except _HttpFailure as exc:
            return EngineOperation(
                "",
                EngineStatus.UNAVAILABLE if exc.retryable else EngineStatus.FAILED,
                exc.error(),
            )
        if _status == 404:
            return EngineOperation(operation_id=document_id, status=EngineStatus.OK)
        if body.get("success") is False:
            return EngineOperation(
                document_id,
                EngineStatus.FAILED,
                EngineError("engine_rejected", "hindsight remove_document reported success=false", False),
            )
        return EngineOperation(operation_id=document_id, status=EngineStatus.OK)

    def remove_document(self, memory_id: str, revision: int) -> EngineOperation:
        document_id = document_id_for(memory_id, revision)
        bank = self._document_banks.get(document_id)
        if not bank:
            return EngineOperation(
                "",
                EngineStatus.FAILED,
                EngineError(
                    "document_scope_unknown",
                    "remove_document requires a bank; use remove_document_in_bank",
                    False,
                ),
            )
        return self.remove_document_in_bank(bank, document_id)

    def reflect(self, query: str, *, scopes: Sequence[Mapping[str, Any]]) -> EngineReflectResult:
        if not self.enable_reflect:
            return EngineReflectResult(
                status=EngineStatus.FAILED,
                error=EngineError(
                    "reflect_disabled",
                    "Reflect is disabled until separately accepted (V3.2 default-off)",
                    False,
                ),
            )
        if len(scopes) != 1:
            return EngineReflectResult(
                status=EngineStatus.FAILED,
                error=EngineError("engine_rejected", "reflect requires exactly one scope", False),
            )
        scope = scopes[0]
        generation = int(scope.get("engine_generation", self.generation) or self.generation)
        bank = bank_for_scope(str(scope["tenant_id"]), str(scope["scope_id"]), generation)
        path = f"/v1/default/banks/{self._bank_path(bank)}/reflect"
        try:
            _status, body = self._call(
                "POST",
                path,
                {"query": query, "include": {"facts": True}},
                timeout=self.write_timeout,
                action="reflect",
            )
        except _HttpFailure as exc:
            return EngineReflectResult(
                status=EngineStatus.UNAVAILABLE if exc.retryable else EngineStatus.FAILED,
                error=exc.error(),
            )
        text = body.get("text")
        if not isinstance(text, str):
            return EngineReflectResult(
                status=EngineStatus.FAILED,
                error=EngineError("engine_protocol_error", "reflect response has no text", False),
            )
        return EngineReflectResult(status=EngineStatus.OK, text=text, citations=())

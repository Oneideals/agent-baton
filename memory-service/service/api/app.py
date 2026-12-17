"""Framework-agnostic Memory API v1 dispatcher (M2).

The transport layer (``service.api.server`` or an in-process test) authenticates
a bearer token, parses the path and hands raw JSON to ``MemoryAPI.handle``.  The
dispatcher owns routing, viewer authorization, idempotency header plumbing and
mapping domain errors onto the frozen v1 error vocabulary.  It never logs
request bodies or memory text.
"""
from __future__ import annotations

import hmac
import json
import pathlib
import sqlite3
import stat
import threading
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field

from contracts.api_v1 import IDEMPOTENCY_KEY_HEADER, IDEMPOTENT_REPLAY_HEADER
from adapters.hindsight.empty_engine import EmptyEngine
from service import ids
from service.domain.projection import ProjectionError, ProjectionSync
from service.domain.service import MemoryService
from service.domain.viewer import Viewer
from service.errors import DependencyUnavailable, Forbidden, GovernanceError, InvalidRequest, NotFound
from service.retrieval.intelligent import IntelligentRetriever
from service.storage.database import AlreadyRunning

_TOKEN_SCHEME = "bearer "
_MIN_TOKEN_LENGTH = 16


class TokenConfigError(RuntimeError):
    """A token configuration file is missing, malformed or too permissive."""


@dataclass(frozen=True)
class TokenEntry:
    token: str = field(repr=False)
    tenant_id: str
    can_read_private: bool = False
    scopes: frozenset[str] | None = None
    actor: str = "local"
    can_import: bool = False
    retired_at: str | None = None

    def viewer(self) -> Viewer:
        return Viewer(
            tenant_id=self.tenant_id,
            can_read_private=self.can_read_private,
            scopes=self.scopes,
            actor=self.actor,
            can_import=self.can_import,
        )

    @property
    def retired(self) -> bool:
        return bool(self.retired_at)


class TokenRegistry:
    """Bearer-token registry loaded from a 0600 local file or explicit entries.

    A ``retired_at`` marker is enforced here rather than only documented: a
    retired entry stays in the file as an audit record but can never
    authenticate, so retirement does not depend on an operator deleting the
    line.  Malformed markers fail closed at load time.
    """

    def __init__(self, entries: list[TokenEntry]) -> None:
        if not entries:
            raise TokenConfigError("at least one token entry is required")
        for entry in entries:
            if len(entry.token) < _MIN_TOKEN_LENGTH:
                raise TokenConfigError("tokens must be at least 16 characters long")
            if not entry.tenant_id:
                raise TokenConfigError("each token entry requires tenant_id")
            if not isinstance(entry.can_read_private, bool):
                raise TokenConfigError("can_read_private must be a boolean")
            if not isinstance(entry.can_import, bool):
                raise TokenConfigError("can_import must be a boolean")
            if entry.retired_at is not None and not isinstance(entry.retired_at, str):
                raise TokenConfigError("retired_at must be a string when present")
        active = [entry for entry in entries if not entry.retired]
        if not active:
            raise TokenConfigError("at least one non-retired token entry is required")
        self._entries = active
        self._retired = [entry for entry in entries if entry.retired]

    @property
    def retired_actors(self) -> list[str]:
        return [entry.actor for entry in self._retired]

    @classmethod
    def from_file(cls, path: pathlib.Path | str) -> "TokenRegistry":
        path = pathlib.Path(path)
        try:
            info = path.stat()
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise TokenConfigError("token file permissions must be 0600")
            document = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise TokenConfigError(f"cannot read token file: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise TokenConfigError(f"cannot read token file: {exc}") from exc
        if not isinstance(document, dict) or not isinstance(document.get("tokens"), list):
            raise TokenConfigError("token file must contain a 'tokens' array")
        entries: list[TokenEntry] = []
        for item in document["tokens"]:
            if not isinstance(item, dict):
                raise TokenConfigError("token entry must be an object")
            token = item.get("token")
            tenant_id = item.get("tenant_id")
            scopes = item.get("scopes")
            if not isinstance(token, str) or not isinstance(tenant_id, str):
                raise TokenConfigError("token entry requires string token and tenant_id")
            if scopes is not None and (
                not isinstance(scopes, list) or not all(isinstance(s, str) for s in scopes)
            ):
                raise TokenConfigError("scopes must be a list of strings")
            can_read_private = item.get("can_read_private", False)
            if not isinstance(can_read_private, bool):
                raise TokenConfigError("can_read_private must be a boolean")
            can_import = item.get("can_import", False)
            if not isinstance(can_import, bool):
                raise TokenConfigError("can_import must be a boolean")
            retired_at = item.get("retired_at")
            if retired_at is not None and not isinstance(retired_at, str):
                raise TokenConfigError("retired_at must be a string when present")
            entries.append(
                TokenEntry(
                    token=token,
                    tenant_id=tenant_id,
                    can_read_private=can_read_private,
                    scopes=frozenset(scopes) if scopes is not None else None,
                    actor=str(item.get("actor") or "local"),
                    can_import=can_import,
                    retired_at=retired_at,
                )
            )
        return cls(entries)

    def authenticate(self, authorization: str | None, request_id: str) -> Viewer:
        if not authorization:
            raise Forbidden("Authorization bearer token is required", request_id=request_id)
        if not authorization.lower().startswith(_TOKEN_SCHEME):
            raise Forbidden("Authorization must use the Bearer scheme", request_id=request_id)
        presented = authorization[len(_TOKEN_SCHEME):].strip()
        if not presented:
            raise Forbidden("Authorization bearer token is empty", request_id=request_id)
        for entry in self._entries:
            if hmac.compare_digest(presented, entry.token):
                return entry.viewer()
        raise Forbidden("invalid bearer token", request_id=request_id)


@dataclass
class APIResponse:
    status_code: int
    body: dict
    headers: dict[str, str]
    request_id: str

    def json_bytes(self) -> bytes:
        return json.dumps(self.body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class MemoryAPI:
    def __init__(
        self,
        service: MemoryService,
        tokens: TokenRegistry | None = None,
        engine=None,
        *,
        worker_token: str | None = None,
        projection: ProjectionSync | None = None,
        write_gate_path: pathlib.Path | str | None = None,
    ) -> None:
        if worker_token is not None and len(worker_token) < _MIN_TOKEN_LENGTH:
            raise ValueError("worker_token must be at least 16 characters long")
        self.service = service
        self.tokens = tokens
        self.engine = engine if engine is not None else EmptyEngine()
        self.worker_token = worker_token
        self.write_gate_path = pathlib.Path(write_gate_path) if write_gate_path is not None else None
        self.projection = projection if projection is not None else ProjectionSync(service)
        self._lock = threading.RLock()
        self.retriever = IntelligentRetriever(service, self.engine)
        # A synchronous semantic engine call may take hundreds of milliseconds;
        # yield the API lock during that network call so the 200ms automatic
        # context path (which is lexical-only) is not head-of-line blocked.
        self.retriever.engine_call_guard = self._guard_engine_call

    @contextmanager
    def _guard_engine_call(self):
        self._lock.release()
        try:
            yield
        finally:
            self._lock.acquire()

    # -- public entry point ------------------------------------------------
    def handle(
        self,
        method: str,
        target: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | dict | None = None,
        query: dict[str, list[str]] | None = None,
        viewer: Viewer | None = None,
        request_id: str | None = None,
    ) -> APIResponse:
        normalized_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        request_id = request_id or normalized_headers.get("x-request-id") or ids.request_id()
        split = urllib.parse.urlsplit(target)
        path = split.path or "/"
        merged_query: dict[str, list[str]] = dict(urllib.parse.parse_qs(split.query, keep_blank_values=True))
        for key, value in (query or {}).items():
            merged_query[key] = value if isinstance(value, list) else [str(value)]
        extra_headers: dict[str, str] = {"X-Request-Id": request_id}
        with self._lock:
            route_target, route_epoch = self._route_state()
            ledger_seq_before = self._ledger_seq()
            try:
                if path == "/internal" or path.startswith("/internal/"):
                    status_code, payload, result_headers = self._dispatch_internal(
                        method.upper(), path, normalized_headers, body, request_id
                    )
                    extra_headers.update(result_headers)
                    return APIResponse(status_code, payload, extra_headers, request_id)
                if viewer is None:
                    if self.tokens is None:
                        raise Forbidden("no token registry configured", request_id=request_id)
                    viewer = self.tokens.authenticate(normalized_headers.get("authorization"), request_id)
                requested_epoch = normalized_headers.get("x-route-epoch")
                if requested_epoch is not None and requested_epoch != str(route_epoch):
                    raise ProjectionError(
                        "stale_route",
                        f"X-Route-Epoch {requested_epoch} does not match current epoch {route_epoch}",
                    )
                method_upper = method.upper()
                is_read = self._is_read_request(method_upper, path)
                is_status = method_upper == "GET" and path == "/v1/status"
                if (
                    self.write_gate_path is not None
                    and method_upper in ("POST", "DELETE")
                    and not is_read
                    and not is_status
                ):
                    idem_key = normalized_headers.get(IDEMPOTENCY_KEY_HEADER.lower()) or ""
                    importer_allowed = (
                        viewer.can_import is True
                        and isinstance(idem_key, str)
                        and idem_key.startswith("mig_")
                    )
                    if not importer_allowed and not self._maintenance_gate_open():
                        raise Forbidden(
                            "writes are closed during the maintenance window",
                            request_id=request_id,
                        )
                status_code, payload, result_headers = self._dispatch(
                    method.upper(), path, normalized_headers, body, merged_query, viewer, request_id
                )
                after_target, after_epoch = self._route_state()
                if after_epoch != route_epoch or after_target != route_target:
                    raise ProjectionError(
                        "stale_route",
                        "route changed while the request was in flight; retry once",
                    )
                if is_read and self._ledger_seq() != ledger_seq_before:
                    raise ProjectionError(
                        "stale_route",
                        "permissions changed while the request was in flight; retry once",
                    )
                extra_headers["X-Route-Epoch"] = str(after_epoch)
                extra_headers["X-Active-Target"] = after_target
                extra_headers.update(result_headers)
            except ProjectionError as exc:
                payload = exc.body(request_id)
                status_code = exc.status_code
                result_headers = {}
            except GovernanceError as exc:
                if exc.request_id is None:
                    exc.request_id = request_id
                status_code = exc.status_code
                payload = exc.body()
                result_headers = {}
            except sqlite3.Error:
                # The authoritative store failed: report unavailable, never empty.
                failure = DependencyUnavailable("governance store unavailable", request_id=request_id)
                status_code = failure.status_code
                payload = failure.body()
                result_headers = {}
            except (RuntimeError, OSError) as exc:
                failure = DependencyUnavailable(
                    f"governance store unavailable: {type(exc).__name__}", request_id=request_id
                )
                status_code = failure.status_code
                payload = failure.body()
                result_headers = {}
            if status_code == 503 or payload.get("code") == "idempotency_in_progress":
                extra_headers.setdefault("Retry-After", "1")
            extra_headers.update(result_headers)
            return APIResponse(status_code, payload, extra_headers, request_id)

    # -- internal worker protocol -----------------------------------------
    def _authenticate_worker(self, headers: dict[str, str], request_id: str) -> None:
        if not self.worker_token:
            raise Forbidden("internal worker endpoints are disabled", request_id=request_id)
        authorization = headers.get("authorization")
        if not authorization or not authorization.lower().startswith(_TOKEN_SCHEME):
            raise Forbidden("worker bearer token is required", request_id=request_id)
        presented = authorization[len(_TOKEN_SCHEME):].strip()
        if not hmac.compare_digest(presented, self.worker_token):
            raise Forbidden("invalid worker bearer token", request_id=request_id)

    @staticmethod
    def _require_int(payload: dict, field: str, request_id: str, *, minimum: int = 1) -> int:
        value = payload.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise InvalidRequest(f"{field} must be an integer >= {minimum}", request_id=request_id)
        return value

    @staticmethod
    def _require_str(payload: dict, field: str, request_id: str) -> str:
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise InvalidRequest(f"{field} is required", request_id=request_id)
        return value

    def _check_service_epoch(self, headers: dict[str, str], generation: int, request_id: str) -> None:
        epoch = headers.get("x-service-epoch")
        if epoch is not None and epoch != str(generation):
            raise ProjectionError("stale_epoch", "X-Service-Epoch does not match the current generation")

    def _dispatch_internal(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body,
        request_id: str,
    ) -> tuple[int, dict, dict[str, str]]:
        parts = [urllib.parse.unquote(part) for part in path.strip("/").split("/") if part]
        if parts[:2] != ["internal", "v1"]:
            raise NotFound("unknown route", request_id=request_id)
        self._authenticate_worker(headers, request_id)
        payload = self._json_object(body, request_id)
        if parts == ["internal", "v1", "jobs", "claim"] and method == "POST":
            worker_id = self._require_str(payload, "worker_id", request_id)
            target_id = self._require_str(payload, "target_id", request_id)
            generation = self._require_int(payload, "generation", request_id)
            limit = payload.get("limit", 8)
            lease_seconds = payload.get("lease_seconds", 120)
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise InvalidRequest("limit must be an integer", request_id=request_id)
            if not isinstance(lease_seconds, (int, float)) or isinstance(lease_seconds, bool):
                raise InvalidRequest("lease_seconds must be a number", request_id=request_id)
            self._check_service_epoch(headers, generation, request_id)
            result = self.projection.claim(
                worker_id=worker_id, target_id=target_id, generation=generation,
                limit=limit, lease_seconds=float(lease_seconds),
            )
            return 200, result, {}
        if len(parts) == 5 and parts[:3] == ["internal", "v1", "jobs"] and parts[4] in ("complete", "fail") and method == "POST":
            job_id, action = parts[3], parts[4]
            worker_id = self._require_str(payload, "worker_id", request_id)
            lease_id = self._require_str(payload, "lease_id", request_id)
            target_id = self._require_str(payload, "target_id", request_id)
            generation = self._require_int(payload, "generation", request_id)
            self._check_service_epoch(headers, generation, request_id)
            if action == "complete":
                status = payload.get("status")
                if status is not None and status not in ("indexed", "deleted"):
                    raise InvalidRequest("status must be indexed or deleted", request_id=request_id)
                result = self.projection.complete(
                    job_id,
                    worker_id=worker_id,
                    lease_id=lease_id,
                    target_id=target_id,
                    generation=generation,
                    engine_document_id=payload.get("engine_document_id"),
                    engine_operation_id=payload.get("engine_operation_id"),
                    indexed_at=payload.get("indexed_at"),
                    status=status,
                )
                return 200, result, {}
            retryable = payload.get("retryable", True)
            if not isinstance(retryable, bool):
                raise InvalidRequest("retryable must be a boolean", request_id=request_id)
            result = self.projection.fail(
                job_id,
                worker_id=worker_id,
                lease_id=lease_id,
                target_id=target_id,
                generation=generation,
                error_class=str(payload.get("error_class") or "engine_error"),
                retryable=retryable,
                message=str(payload.get("message") or ""),
            )
            return 200, result, {}
        if parts == ["internal", "v1", "workers", "heartbeat"] and method == "POST":
            worker_id = self._require_str(payload, "worker_id", request_id)
            target_id = self._require_str(payload, "target_id", request_id)
            generation = self._require_int(payload, "generation", request_id)
            self._check_service_epoch(headers, generation, request_id)
            in_flight = payload.get("in_flight", 0)
            oldest = payload.get("oldest_job_age_ms", 0)
            if not isinstance(in_flight, int) or isinstance(in_flight, bool) or in_flight < 0:
                raise InvalidRequest("in_flight must be a non-negative integer", request_id=request_id)
            if not isinstance(oldest, (int, float)) or isinstance(oldest, bool) or oldest < 0:
                raise InvalidRequest("oldest_job_age_ms must be a non-negative number", request_id=request_id)
            result = self.projection.heartbeat(
                worker_id=worker_id, target_id=target_id, generation=generation,
                in_flight=in_flight, oldest_job_age_ms=float(oldest),
            )
            return 200, result, {}
        raise NotFound("unknown route", request_id=request_id)

    # -- routing -----------------------------------------------------------
    def _dispatch(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body,
        query: dict[str, list[str]],
        viewer: Viewer,
        request_id: str,
    ) -> tuple[int, dict, dict[str, str]]:
        parts = [urllib.parse.unquote(part) for part in path.strip("/").split("/") if part]
        if not parts or parts[0] != "v1":
            raise NotFound("unknown route", request_id=request_id)

        if parts == ["v1", "status"] and method == "GET":
            return 200, self._status(), {}
        if parts == ["v1", "search"] and method == "POST":
            payload = self._json_object(body, request_id)
            return 200, self.retriever.search(payload, viewer, request_id), {}
        if parts == ["v1", "snapshots"] and method == "POST":
            payload = self._json_object(body, request_id)
            return 200, self.retriever.snapshot(payload, viewer, request_id), {}
        if parts == ["v1", "context"] and method == "POST":
            payload = self._json_object(body, request_id)
            return 200, self.retriever.context(payload, viewer, request_id), {}
        if parts == ["v1", "memories"] and method == "POST":
            return self._create(headers, body, viewer, request_id)
        if len(parts) >= 3 and parts[0] == "v1" and parts[1] == "memories":
            memory_id = parts[2]
            if len(parts) == 3 and method == "GET":
                return 200, self._get_memory(memory_id, viewer, request_id), {}
            if len(parts) == 3 and method == "DELETE":
                return self._delete(memory_id, headers, query, viewer, request_id)
            if len(parts) == 4 and method == "GET" and parts[3] == "history":
                return 200, self._history(memory_id, viewer, request_id), {}
            if len(parts) == 4 and method == "POST" and parts[3] == "revisions":
                return self._revise(memory_id, headers, body, viewer, request_id)
            if len(parts) == 4 and method == "POST" and parts[3] == "revoke":
                return self._revoke(memory_id, headers, body, viewer, request_id)
            if len(parts) == 4 and method == "POST" and parts[3] == "visibility":
                return self._visibility(memory_id, headers, body, viewer, request_id)
        raise NotFound("unknown route", request_id=request_id)

    # -- handlers ----------------------------------------------------------
    def _create(self, headers, body, viewer: Viewer, request_id: str):
        payload = self._json_object(body, request_id)
        scope = payload.get("scope")
        if not isinstance(scope, dict) or not scope.get("tenant_id") or not scope.get("scope_id"):
            raise InvalidRequest("scope.tenant_id and scope.scope_id are required", request_id=request_id)
        if scope["tenant_id"] != viewer.tenant_id:
            raise Forbidden("scope does not belong to the authenticated tenant", request_id=request_id)
        if not viewer.allows_scope(str(scope["scope_id"])):
            raise Forbidden("viewer is not allowed to write this scope", request_id=request_id)
        result = self.service.create(
            payload,
            idempotency_key=headers.get(IDEMPOTENCY_KEY_HEADER.lower()),
            actor=viewer.actor,
            request_id=request_id,
        )
        return self._write_response(result)

    def _revise(self, memory_id, headers, body, viewer: Viewer, request_id: str):
        self._authorize_memory(memory_id, viewer, request_id)
        payload = self._json_object(body, request_id)
        result = self.service.revise(
            memory_id,
            payload,
            idempotency_key=headers.get(IDEMPOTENCY_KEY_HEADER.lower()),
            source=payload.get("source") if isinstance(payload, dict) else None,
            actor=viewer.actor,
            request_id=request_id,
        )
        return self._write_response(result)

    def _revoke(self, memory_id, headers, body, viewer: Viewer, request_id: str):
        self._authorize_memory(memory_id, viewer, request_id)
        payload = self._json_object(body, request_id)
        result = self.service.revoke(
            memory_id,
            payload,
            idempotency_key=headers.get(IDEMPOTENCY_KEY_HEADER.lower()),
            actor=viewer.actor,
            request_id=request_id,
        )
        return self._write_response(result)

    def _visibility(self, memory_id, headers, body, viewer: Viewer, request_id: str):
        self._authorize_memory(memory_id, viewer, request_id)
        payload = self._json_object(body, request_id)
        unknown = sorted(set(payload) - {"visibility", "expected_revision", "reason"})
        if unknown:
            raise InvalidRequest(f"unexpected field(s): {', '.join(unknown)}", request_id=request_id)
        visibility = payload.get("visibility")
        expected = payload.get("expected_revision")
        reason = payload.get("reason")
        if visibility not in ("public", "private"):
            raise InvalidRequest("visibility must be public or private", request_id=request_id)
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
            raise InvalidRequest("expected_revision must be a positive integer", request_id=request_id)
        if not isinstance(reason, str) or not 1 <= len(reason) <= 500:
            raise InvalidRequest("reason must be a string of 1..500 characters", request_id=request_id)
        result = self.service.set_visibility(
            memory_id,
            visibility=visibility,
            expected_revision=expected,
            reason=reason,
            idempotency_key=headers.get(IDEMPOTENCY_KEY_HEADER.lower()),
            actor=viewer.actor,
            request_id=request_id,
        )
        return self._write_response(result)

    def _delete(self, memory_id, headers, query, viewer: Viewer, request_id: str):
        self._authorize_memory(memory_id, viewer, request_id)
        raw_expected = (query.get("expected_revision") or [None])[0]
        if raw_expected is None or not str(raw_expected).isdigit() or int(raw_expected) < 1:
            raise InvalidRequest("expected_revision query parameter is required and must be a positive integer",
                                 request_id=request_id)
        reason = (query.get("reason") or ["deleted via API"])[0] or "deleted via API"
        if len(reason) > 500:
            raise InvalidRequest("reason must be at most 500 characters", request_id=request_id)
        result = self.service.delete(
            memory_id,
            expected_revision=int(raw_expected),
            reason=reason,
            idempotency_key=headers.get(IDEMPOTENCY_KEY_HEADER.lower()),
            actor=viewer.actor,
            request_id=request_id,
        )
        return self._write_response(result)

    def _get_memory(self, memory_id: str, viewer: Viewer, request_id: str) -> dict:
        self._authorize_memory(memory_id, viewer, request_id)
        projection = self.service.get_memory(memory_id)
        if projection.get("status") == "empty" and projection.get("reason") == "not_found":
            raise NotFound(f"memory {memory_id} not found", request_id=request_id)
        return projection

    def _history(self, memory_id: str, viewer: Viewer, request_id: str) -> dict:
        self._authorize_memory(memory_id, viewer, request_id)
        return self.service.history(memory_id, can_read_private=viewer.can_read_private)

    def _authorize_memory(self, memory_id: str, viewer: Viewer, request_id: str):
        row = self.service.db.conn.execute(
            "SELECT m.tenant_id, m.scope_id, r.visibility"
            " FROM memories m LEFT JOIN revisions r"
            " ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
            " WHERE m.memory_id = ?", (memory_id,)
        ).fetchone()
        if row is None or row["tenant_id"] != viewer.tenant_id:
            raise NotFound(f"memory {memory_id} not found", request_id=request_id)
        if not viewer.allows_scope(row["scope_id"]):
            raise Forbidden("viewer is not allowed to access this scope", request_id=request_id)
        # A private current revision is invisible to limited tokens for reads
        # and mutations alike (revise/revoke/visibility/delete), so a limited
        # caller can neither destroy it nor republish its text as public.
        if row["visibility"] == "private" and not viewer.can_read_private:
            raise NotFound(f"memory {memory_id} not found", request_id=request_id)
        return row

    def _route_state(self) -> tuple[str, int]:
        try:
            row = self.service.db.conn.execute(
                "SELECT active_target_id, epoch FROM engine_routing WHERE route_key = 'global'"
            ).fetchone()
            if row is not None:
                return str(row["active_target_id"]), int(row["epoch"])
        except Exception:
            pass
        return "hindsight-primary", 0

    def _ledger_seq(self) -> int:
        try:
            return int(self.service.ledger.max_seq())
        except Exception:
            return -1

    def _maintenance_gate_open(self) -> bool:
        gate_path = self.write_gate_path
        if gate_path is None:
            return True
        if gate_path.exists() and gate_path.is_dir():
            gate_path = gate_path / "write-gate.json"
        try:
            data = json.loads(gate_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("writes_open") is not True:
            return False
        state_path = gate_path.with_name("window-state.json")
        if state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                return False
            if (
                not isinstance(state, dict)
                or state.get("state") != "open"
                or state.get("writes_open") is not True
            ):
                return False
            if (
                data.get("window_id") is not None
                and state.get("window_id") is not None
                and data.get("window_id") != state.get("window_id")
            ):
                return False
        return True

    @staticmethod
    def _is_read_request(method: str, path: str) -> bool:
        if method == "GET" and path.startswith("/v1/memories"):
            return True
        return method == "POST" and path in ("/v1/search", "/v1/snapshots", "/v1/context")

    def _status(self) -> dict:
        base = self.service.status()
        engine_available = self.retriever._engine_available()
        caps = {
            "governance": True,
            "lexical_search": True,
            "semantic": engine_available,
            "engine": engine_available,
            "snapshot": True,
            "context": True,
            "indexing": True,
            "multihop": True,
            "abstain": True,
            "reflect": False,
            "llm_extraction": False,
            "private_semantic": False,
        }
        backlog = {
            key: int(value)
            for key, value in (base.get("backlog") or {}).items()
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0
        }
        projection_counts = self.projection.status()
        for key, value in projection_counts.items():
            if key == "generation":
                continue
            backlog[f"jobs_{key}"] = int(value)
        return {
            "status": "ok",
            "version": base["version"],
            "capabilities": caps,
            "backlog": backlog,
        }

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _write_response(result) -> tuple[int, dict, dict[str, str]]:
        headers: dict[str, str] = {}
        if result.replayed:
            headers[IDEMPOTENT_REPLAY_HEADER] = "true"
        return result.status_code, result.body, headers

    @staticmethod
    def _json_object(body, request_id: str) -> dict:
        if body is None:
            return {}
        if isinstance(body, dict):
            return body
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise InvalidRequest("request body must be UTF-8 JSON", request_id=request_id) from exc
        if isinstance(body, str):
            if not body.strip():
                return {}
            try:
                parsed = json.loads(body)
            except json.JSONDecodeError as exc:
                raise InvalidRequest("request body must be valid JSON", request_id=request_id) from exc
            if not isinstance(parsed, dict):
                raise InvalidRequest("request body must be a JSON object", request_id=request_id)
            return parsed
        raise InvalidRequest("request body must be a JSON object", request_id=request_id)


__all__ = [
    "AlreadyRunning",
    "APIResponse",
    "MemoryAPI",
    "TokenConfigError",
    "TokenEntry",
    "TokenRegistry",
]

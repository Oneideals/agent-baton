"""MemoryPort: isolated M5a adapter from BATON's memory calls to the Memory Service.

Only this module knows the Memory API v1 payload shapes.  BATON keeps its public
Store signatures and old JSON types while service mode delegates memory reads and
writes here.  Business events, leases and project files never pass through this
port.  In service mode an unavailable service raises an explicit error and never
falls back to rewriting legacy JSONL.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import socket
import sys
import time
import urllib.parse
import uuid
from typing import Any, Dict, Iterable, List, Optional

from baton_memory_migration import bind_project_scope_id, project_scope_id, repository_root

# Explicit recall searches use semantic candidates plus lexical scoring.  The
# service degrades to lexical automatically when the engine is unavailable.
# Automatic context (200ms deadline) and exact-key lookups in why()/remember()
# stay on the deterministic lexical path.
RECALL_SEARCH_MODE = "hybrid"


class MemoryPortError(RuntimeError):
    """Explicit, non-empty failure from the memory adapter."""

    code = "memory_error"
    unavailable = False
    timed_out = False

    def __init__(self, message: str, *, code: Optional[str] = None, status_code: int = 500,
                 body: Optional[dict] = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.status_code = status_code
        self.body = body or {}


class MemoryPortUnavailable(MemoryPortError):
    code = "unavailable"
    unavailable = True


class MemoryPortTimeout(MemoryPortUnavailable):
    code = "timeout"
    timed_out = True


class MemoryPortConflict(MemoryPortError):
    code = "conflict"


class MemoryPortForbidden(MemoryPortError):
    code = "forbidden"


def backend() -> str:
    """M5a isolated runtime is service-only; legacy lives in the M0 copy."""
    raw = os.environ.get("BATON_MEMORY_BACKEND", "service").strip().lower()
    if raw in ("", "service"):
        return "service"
    raise ValueError("M5a runtime only supports BATON_MEMORY_BACKEND=service; use tests/fixtures/baton-dev-copy for legacy reference")


def service_mode() -> bool:
    return True


def _locate_memory_service() -> pathlib.Path:
    explicit = os.environ.get("BATON_MEMORY_SERVICE_ROOT")
    candidates: List[pathlib.Path] = []
    if explicit:
        candidates.append(pathlib.Path(explicit).expanduser().resolve())
    here = pathlib.Path(__file__).resolve()
    candidates.extend(here.parents)
    for candidate in candidates:
        # The merged monorepo keeps the service inside the baton checkout
        # (<baton>/memory-service); the standalone layout is either the
        # candidate itself or a sibling <infra>/memory-service seen from a
        # parent candidate (<infra>).
        for root in (candidate, candidate / "memory-service"):
            if (root / "clients" / "memory_client.py").is_file():
                return root
    raise MemoryPortUnavailable("memory service client is not configured (set BATON_MEMORY_SERVICE_ROOT)")


def _load_client():
    root = _locate_memory_service()
    root_s = str(root)
    if root_s not in sys.path:
        sys.path.insert(0, root_s)
    try:
        from clients import memory_client as module
    except Exception as exc:  # pragma: no cover - configuration failure
        raise MemoryPortUnavailable("memory service client cannot be imported") from exc
    return root, module


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def recall_ledger_path(store) -> pathlib.Path:
    """Local append-only usage ledger for `recall` calls."""
    root = getattr(store, "root", None)
    if root is None:
        root = pathlib.Path(os.environ.get("AGENT_BATON_HOME", "~/.agent-baton")).expanduser()
    return pathlib.Path(root) / "recall-ledger.jsonl"


def _ledger_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _append_recall_ledger(store, record: Dict[str, Any]) -> None:
    try:
        path = recall_ledger_path(store)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def recall_ledger_stats(store, days: int = 30) -> Dict[str, Any]:
    """Summarize the recall usage ledger: totals, hit rate, top queries, recent rows."""
    path = recall_ledger_path(store)
    if not path.exists():
        return {"exists": False, "path": str(path), "days": days, "total": 0, "ok": 0,
                "with_hits": 0, "top_queries": [], "recent": []}
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - max(0, days) * 86400))
    total = ok = with_hits = 0
    by_query: Dict[str, int] = {}
    recent: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if str(rec.get("ts") or "") < cutoff:
            continue
        total += 1
        if rec.get("ok"):
            ok += 1
        if (rec.get("returned") or 0) > 0:
            with_hits += 1
        q = str(rec.get("query") or "(empty)")
        by_query[q] = by_query.get(q, 0) + 1
        recent.append(rec)
    return {
        "exists": True, "path": str(path), "days": days, "total": total, "ok": ok,
        "with_hits": with_hits,
        "top_queries": sorted(by_query.items(), key=lambda kv: -kv[1])[:10],
        "recent": recent[-20:],
    }


class MemoryPort:
    """Minimal memory facade: remember, recall, list_active, why, context, snapshot, status."""

    def __init__(self, store, *, timeout: Optional[float] = None, retries: Optional[int] = None) -> None:
        self.store = store
        _root, module = _load_client()
        self._client_module = module
        self.base_url = os.environ.get("BATON_MEMORY_URL") or os.environ.get("MEMORY_URL") or ""
        self.token = os.environ.get("BATON_MEMORY_TOKEN") or os.environ.get("MEMORY_TOKEN") or ""
        if not self.base_url or not self.token:
            raise MemoryPortUnavailable("memory service is not configured (BATON_MEMORY_URL/TOKEN)")
        if timeout is None:
            timeout_ms = _env_int("BATON_MEMORY_TIMEOUT_MS", 10000)
            timeout = max(0.001, timeout_ms / 1000.0)
        self.timeout = float(timeout)
        if retries is None:
            retries = _env_int("BATON_MEMORY_RETRIES", 2)
        self.retries = int(retries)
        self.tenant_id = os.environ.get("BATON_MEMORY_TENANT") or "local"
        self.global_scope_id = os.environ.get("BATON_MEMORY_GLOBAL_SCOPE") or "global"
        raw_scopes = os.environ.get("BATON_MEMORY_SCOPES")
        if raw_scopes is None:
            self.allowed_scope_ids = None
        else:
            # An empty variable is an explicit deny-all grant (token with
            # scopes=[]), not an unrestricted identity.
            self.allowed_scope_ids = frozenset(
                part.strip() for part in raw_scopes.split(",") if part.strip()
            )
        page_raw = os.environ.get("BATON_MEMORY_PAGE_SIZE")
        self.page_size = self._parse_page_size(page_raw)
        try:
            self.client = module.MemoryClient(self.base_url, self.token, timeout=self.timeout)
        except ValueError as exc:
            raise MemoryPortUnavailable("invalid memory service configuration") from exc

    @staticmethod
    def _parse_page_size(raw: Optional[str]) -> int:
        if raw is None or raw == "":
            return 5000
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError("BATON_MEMORY_PAGE_SIZE must be an integer") from exc
        if not 1 <= value <= 5000:
            raise ValueError("BATON_MEMORY_PAGE_SIZE must be between 1 and 5000")
        return value

    # -- scope and authorization ------------------------------------------
    def global_scope(self) -> dict:
        return {"tenant_id": self.tenant_id, "scope_id": self.global_scope_id, "scope_type": "global"}

    def _resolve_project_root(self, project: pathlib.Path) -> pathlib.Path:
        path = pathlib.Path(project).expanduser().resolve()
        if self.store is not None:
            path = self.store.project_root(path)
        return repository_root(path)

    def project_scope(self, project: pathlib.Path, *, create: bool = False) -> dict:
        path = self._resolve_project_root(project)
        scope_id = project_scope_id(path)
        if create:
            bind_project_scope_id(path, scope_id)
        return {"tenant_id": self.tenant_id, "scope_id": scope_id, "scope_type": "project"}

    def _scope_allowed(self, scope: dict) -> bool:
        return self.allowed_scope_ids is None or scope["scope_id"] in self.allowed_scope_ids

    def _require_authorized(self, scopes: Iterable[dict]) -> List[dict]:
        result = []
        seen = set()
        for scope in scopes:
            if not self._scope_allowed(scope):
                raise MemoryPortForbidden("memory scope is not authorized for this identity",
                                          code="forbidden", status_code=403)
            key = (scope["tenant_id"], scope["scope_id"], scope["scope_type"])
            if key not in seen:
                seen.add(key)
                result.append(dict(scope))
        if not result:
            raise MemoryPortError("at least one authorized memory scope is required", code="invalid_request", status_code=422)
        return result

    def _project_scope_map(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        if self.store is None:
            return mapping
        for project in self._live_projects():
            try:
                resolved = self._resolve_project_root(pathlib.Path(project))
                mapping[str(resolved)] = project_scope_id(resolved)
            except Exception:
                continue
        return mapping

    def _live_projects(self) -> List[pathlib.Path]:
        """Registered projects that still exist on disk.

        A moved project leaves a stale registry entry until it is removed
        explicitly, and a single stale entry must never hide every other
        project's memories from an all-scope read.
        """
        if self.store is None:
            return []
        try:
            projects = self.store.registered_projects()
        except Exception:
            return []
        live = []
        for project in projects:
            try:
                if pathlib.Path(project).is_dir():
                    live.append(project)
            except OSError:
                continue
        return live

    def _project_path_for_scope(self, scope_id: str) -> Optional[str]:
        for path, sid in self._project_scope_map().items():
            if sid == scope_id:
                return path
        return None

    # -- transport ---------------------------------------------------------
    def _raise_for_response(self, response, *, operation: Optional[str] = None) -> dict:
        body = response.body if isinstance(response.body, dict) else {}
        if response.ok:
            if body.get("status") == "unavailable":
                raise MemoryPortUnavailable(
                    str(body.get("reason") or "memory service unavailable"),
                    code="unavailable", status_code=response.status_code, body=body,
                )
            return body
        code = str(body.get("code") or "memory_error")
        message = str(body.get("message") or f"memory request failed ({response.status_code})")
        if response.status_code in (401, 403) or code == "forbidden":
            raise MemoryPortForbidden(message, code=code, status_code=response.status_code, body=body)
        if response.status_code == 409 or code in ("revision_conflict", "idempotency_conflict"):
            raise MemoryPortConflict(message, code=code, status_code=response.status_code, body=body)
        if response.status_code >= 500 or code in ("dependency_unavailable", "engine_unavailable"):
            raise MemoryPortUnavailable(message, code=code, status_code=response.status_code, body=body)
        raise MemoryPortError(message, code=code, status_code=response.status_code, body=body)

    def _translate_unavailable(self, exc: Exception) -> MemoryPortError:
        text = str(exc)
        low = text.lower()
        if isinstance(exc, (socket.timeout, TimeoutError)) or "timed out" in low or "timeout" in low:
            return MemoryPortTimeout("memory service request timed out", code="timeout", status_code=504)
        return MemoryPortUnavailable("memory service unavailable", code=str(getattr(exc, "code", "unavailable")), status_code=503)

    def _retryable(self, response) -> bool:
        if response.status_code in (429, 503):
            return True
        code = response.body.get("code") if isinstance(response.body, dict) else None
        return code in ("idempotency_in_progress", "dependency_unavailable", "engine_unavailable")

    def _call(self, fn, *, operation: Optional[str] = None, retries: Optional[int] = None):
        attempts = self.retries if retries is None else retries
        last: Optional[MemoryPortError] = None
        for attempt in range(attempts + 1):
            try:
                response = fn()
            except self._client_module.MemoryUnavailable as exc:
                last = self._translate_unavailable(exc)
                if attempt < attempts:
                    time.sleep(min(0.05 * (2 ** attempt), 0.2))
                    continue
                raise last from exc
            if self._retryable(response) and attempt < attempts:
                time.sleep(min(0.05 * (2 ** attempt), 0.2))
                continue
            return response
        raise last or MemoryPortUnavailable("memory service unavailable")

    def _new_operation_id(self) -> str:
        return "memp_" + uuid.uuid4().hex

    def _write(self, fn, operation: str):
        response = self._call(fn, operation=operation)
        return self._raise_for_response(response, operation=operation)

    def _read(self, fn) -> dict:
        response = self._call(fn, retries=min(self.retries, 1))
        return self._raise_for_response(response)

    # -- conversion --------------------------------------------------------
    def _get_projection(self, memory_id: str, cache: Optional[Dict[str, dict]] = None) -> Optional[dict]:
        if cache is not None and memory_id in cache:
            return cache[memory_id]
        response = self._call(lambda: self.client.get_memory(memory_id), retries=min(self.retries, 1))
        if response.status_code == 404:
            projection = None
        else:
            projection = self._raise_for_response(response)
        if cache is not None:
            cache[memory_id] = projection
        return projection

    @staticmethod
    def _timestamp(item: dict, projection: Optional[dict]) -> str:
        for source in (item, projection or {}):
            for field in ("occurred_start", "valid_from", "recorded_at"):
                value = source.get(field)
                if isinstance(value, str) and value:
                    return value
        return ""

    def _to_event(self, item: dict, projection: Optional[dict], *, scope_id: Optional[str] = None,
                  scope_project: Optional[str] = None, include_private: bool = False,
                  project_hint: Optional[str] = None) -> Optional[dict]:
        visibility = (projection or {}).get("visibility")
        private = visibility == "private"
        if private and not include_private:
            return None
        if projection is not None and projection.get("status") not in (None, "ok"):
            return None
        category = (projection or {}).get("category") or item.get("category")
        key = item.get("key") or (projection or {}).get("key")
        text = item.get("text")
        if text is None and projection is not None:
            text = projection.get("text")
        if not isinstance(key, str) or not isinstance(text, str):
            return None
        source_id = item.get("source_id") or (projection or {}).get("source_id") or ""
        memory_id = item.get("memory_id") or (projection or {}).get("memory_id")
        revision = item.get("revision") or (projection or {}).get("revision")
        proj_value = None
        if scope_id is not None and scope_id != self.global_scope_id:
            proj_value = scope_project or project_hint or self._project_path_for_scope(scope_id)
        event = {
            "kind": "memory",
            "id": source_id,
            "ts": self._timestamp(item, projection),
            "tool": "memory-service",
            "summary": text,
            "memory_key": key,
            "category": category,
            "memory_status": "active",
            "verified": False,
            "private": private,
            "files": [],
            "project": proj_value,
            "memory_id": memory_id,
            "revision": revision,
            "source_id": source_id,
            "evidence": item.get("evidence", []),
        }
        if item.get("valid_to") or (projection or {}).get("valid_to"):
            event["expires_at"] = item.get("valid_to") or (projection or {}).get("valid_to")
        if item.get("score") is not None:
            event["score"] = item.get("score")
        return event

    def _enrich(self, items: List[dict], scopes: List[dict], *, include_private: bool,
                cache: Optional[Dict[str, dict]] = None,
                project_hint: Optional[str] = None) -> List[dict]:
        scope_by_id = {scope["scope_id"]: scope for scope in scopes}
        out: List[dict] = []
        seen = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            memory_id = item.get("memory_id")
            if not isinstance(memory_id, str):
                continue
            projection = self._get_projection(memory_id, cache)
            scope_id = (projection or {}).get("scope_id")
            if scope_id is None:
                scope_id = item.get("scope_id")
            if scope_id not in scope_by_id:
                # Projection carries authoritative scope; never expand requested scopes.
                continue
            scope = scope_by_id[scope_id]
            event = self._to_event(
                item, projection, scope_id=scope_id,
                scope_project=self._project_path_for_scope(scope_id),
                include_private=include_private, project_hint=project_hint,
            )
            if event is None:
                continue
            dedup = (event.get("memory_id"), event.get("revision"), event.get("source_id"))
            if dedup in seen:
                continue
            seen.add(dedup)
            out.append(event)
        return out

    # -- scopes helpers ----------------------------------------------------
    def _project_scopes(self, root: pathlib.Path) -> List[dict]:
        scopes = [self.global_scope(), {
            "tenant_id": self.tenant_id,
            "scope_id": project_scope_id(root),
            "scope_type": "project",
        }]
        # Explicit, host-bound migration aliases keep their identity: the
        # project's old scopes are read alongside its current one. Unsafe or
        # wrong-host metadata raises rather than silently widening the read.
        from baton_memory_migration import project_aliases
        for alias in project_aliases(root):
            scope = {"tenant_id": self.tenant_id,
                     "scope_id": project_scope_id(pathlib.Path(alias)),
                     "scope_type": "project"}
            # An alias the identity was never granted is skipped, not fatal.
            # The grant is what authorizes a read, and a token's scope list is
            # built from current project scope ids, so aliases are absent by
            # construction. Failing the whole read here would make every moved
            # project unreadable; the service still enforces its own scope
            # list, and `_require_authorized` below still fails closed for the
            # requested project scope itself.
            if self._scope_allowed(scope):
                scopes.append(scope)
        return scopes

    def _scopes_for_project(self, project: Optional[pathlib.Path]) -> List[dict]:
        if project is None:
            return [self.global_scope()]
        return self._project_scopes(self._resolve_project_root(project))

    def _all_candidate_scopes(self) -> List[dict]:
        scopes = [self.global_scope()]
        for project in self._live_projects():
            try:
                scopes.append(self.project_scope(project))
            except Exception:
                continue
        seen = set()
        unique = []
        for scope in scopes:
            key = (scope["tenant_id"], scope["scope_id"], scope["scope_type"])
            if key not in seen:
                seen.add(key)
                unique.append(scope)
        return unique

    # -- reads -------------------------------------------------------------
    @staticmethod
    def _sort_events(events: List[dict]) -> List[dict]:
        def ts_key(value: str) -> str:
            try:
                import datetime as dt
                return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(dt.timezone.utc).isoformat()
            except Exception:
                return str(value or "")
        return sorted(events, key=lambda e: (ts_key(e.get("ts", "")), e.get("memory_key", "")), reverse=True)

    @staticmethod
    def _prioritize_project_events(events: List[dict]) -> List[dict]:
        """Interleave project memories with global ones instead of pure recency.

        A no-query startup snapshot used to be sorted only by timestamp across
        global + project scopes, so recent unrelated global memories could fill
        every slot and hide the current project's facts. Keep newest-first
        within each bucket and pick up to two project items per global item,
        draining whichever bucket runs out.
        """
        project_items = [e for e in events if e.get("project")]
        global_items = [e for e in events if not e.get("project")]
        if not project_items or not global_items:
            return list(events)
        ordered: List[dict] = []
        p_idx = g_idx = 0
        while p_idx < len(project_items) or g_idx < len(global_items):
            for _ in range(2):
                if p_idx < len(project_items):
                    ordered.append(project_items[p_idx])
                    p_idx += 1
            if g_idx < len(global_items):
                ordered.append(global_items[g_idx])
                g_idx += 1
        return ordered

    def list_active(self, project: Optional[pathlib.Path] = None, category: Optional[str] = None,
                    all_scopes: bool = False, include_private: bool = False, *, strict: bool = False) -> List[dict]:
        if category is not None and category not in ("preference", "decision", "plan", "project", "progress", "lesson"):
            raise ValueError(f"invalid memory category: {category}")
        if project is not None:
            root = self._resolve_project_root(project)
            scopes = self._project_scopes(root)
            self._require_authorized(scopes)
            hint = str(root)
            events = self._snapshot_raw(scopes, category=category, include_private=include_private,
                                        project_hint=hint)
        elif all_scopes:
            scopes = self._all_candidate_scopes()
            events = []
            for scope in scopes:
                if not self._scope_allowed(scope):
                    continue
                try:
                    events.extend(self._snapshot_raw([scope], category=category, include_private=include_private))
                except MemoryPortForbidden:
                    # Enumeration never gains permission from a registration or flag.
                    continue
        else:
            scopes = [self.global_scope()]
            self._require_authorized(scopes)
            events = self._snapshot_raw(scopes, category=category, include_private=include_private)
        dedup = {}
        for event in events:
            if category is not None and event.get("category") != category:
                continue
            scope_key = event.get("project") or "global"
            # New service has one current active revision per key/scope.
            dedup.setdefault((scope_key, event.get("memory_key")), event)
        return self._sort_events(list(dedup.values()))

    def snapshot(self, project: Optional[pathlib.Path] = None, *, all_scopes: bool = False,
                 category: Optional[str] = None, include_private: bool = False) -> dict:
        root = self._resolve_project_root(project) if project is not None else None
        if root is not None:
            scopes = self._require_authorized(self._project_scopes(root))
        elif all_scopes:
            scopes = [s for s in self._all_candidate_scopes() if self._scope_allowed(s)]
            if not scopes:
                raise MemoryPortForbidden("no authorized memory scopes", code="forbidden", status_code=403)
        else:
            scopes = self._require_authorized([self.global_scope()])
        hint = str(root) if root is not None else None
        data = self._snapshot_payload(scopes, category=category, include_private=include_private,
                                      project_hint=hint)
        return data

    def _snapshot_raw(self, scopes: List[dict], *, category: Optional[str] = None,
                      include_private: bool = False,
                      project_hint: Optional[str] = None) -> List[dict]:
        data = self._snapshot_payload(scopes, category=category, include_private=include_private,
                                      project_hint=project_hint)
        return data["items"]

    def _snapshot_payload(self, scopes: List[dict], *, category: Optional[str] = None,
                          include_private: bool = False, page_size: Optional[int] = None,
                          project_hint: Optional[str] = None) -> dict:
        limit = page_size or self.page_size
        cursor: Optional[str] = None
        raw_items: List[dict] = []
        watermark = ""
        snapshot_id = ""
        pages = 0
        seen_cursors = set()
        while True:
            payload: Dict[str, Any] = {"scopes": scopes, "limit": limit}
            if category is not None:
                payload["category"] = category
            if cursor is not None:
                payload["cursor"] = cursor
            body = self._read(lambda p=payload: self.client.snapshot(p))
            pages += 1
            watermark = str(body.get("watermark") or watermark)
            snapshot_id = str(body.get("snapshot_id") or snapshot_id)
            items = body.get("items")
            if not isinstance(items, list):
                raise MemoryPortError("memory service returned an invalid snapshot", code="invalid_response", status_code=502)
            raw_items.extend(items)
            if body.get("complete") is True:
                break
            next_page = body.get("next_page")
            if not isinstance(next_page, str) or next_page in seen_cursors:
                raise MemoryPortError("memory snapshot pagination did not advance", code="invalid_response", status_code=502)
            seen_cursors.add(next_page)
            cursor = next_page
            if pages > 100000:
                raise MemoryPortError("memory snapshot pagination exceeded limit", code="invalid_response", status_code=502)
        events = self._enrich(raw_items, scopes, include_private=include_private, cache={},
                              project_hint=project_hint)
        return {
            "snapshot_id": snapshot_id,
            "watermark": watermark,
            "items": events,
            "complete": True,
            "pages": pages,
            "raw_count": len(raw_items),
        }

    def recall(self, query: str = "", project: Optional[pathlib.Path] = None, category: Optional[str] = None,
               limit: int = 20, top_k: Optional[int] = None, include_private: bool = False,
               *, strict: bool = False) -> List[dict]:
        """recall + append one local usage-ledger record (never breaks recall on IO error)."""
        t0 = time.monotonic()
        try:
            events = self._recall_impl(
                query, project=project, category=category, limit=limit,
                top_k=top_k, include_private=include_private, strict=strict,
            )
        except Exception as exc:
            _append_recall_ledger(self.store, {
                "ts": _ledger_ts(), "query": (query or "")[:200],
                "project": str(project) if project is not None else None,
                "category": category, "limit": top_k if top_k is not None else limit,
                "returned": 0, "ok": False, "error": type(exc).__name__,
                "ms": round((time.monotonic() - t0) * 1000, 1),
            })
            raise
        _append_recall_ledger(self.store, {
            "ts": _ledger_ts(), "query": (query or "")[:200],
            "project": str(project) if project is not None else None,
            "category": category, "limit": top_k if top_k is not None else limit,
            "returned": len(events), "ok": True,
            "keys": [e.get("memory_key") or e.get("key") or e.get("id") for e in events[:5]],
            "ms": round((time.monotonic() - t0) * 1000, 1),
        })
        return events

    def _recall_impl(self, query: str = "", project: Optional[pathlib.Path] = None, category: Optional[str] = None,
               limit: int = 20, top_k: Optional[int] = None, include_private: bool = False,
               *, strict: bool = False) -> List[dict]:
        effective_limit = top_k if top_k is not None else limit
        if not isinstance(effective_limit, int) or isinstance(effective_limit, bool) or effective_limit <= 0:
            raise ValueError("limit must be a positive integer")
        scopes = self._require_authorized(self._scopes_for_project(project))
        if not query.strip():
            events = self.list_active(project=project, category=category,
                                      include_private=include_private, strict=strict)
            if project is not None:
                events = self._prioritize_project_events(events)
            return events[:effective_limit]
        payload: Dict[str, Any] = {
            "query": query,
            "scopes": scopes,
            "top_k": min(effective_limit, 50),
            "mode": RECALL_SEARCH_MODE,
        }
        if category is not None:
            payload["category"] = category
        body = self._read(lambda p=payload: self.client.search(p))
        status = body.get("status")
        if status == "conflict":
            conflicts = body.get("conflicts", [])
            raise MemoryPortConflict("conflicting active revisions exist for the matched key",
                                     code="conflict", status_code=409, body={"conflicts": conflicts})
        if status in ("unavailable", "insufficient_evidence"):
            if status == "unavailable":
                raise MemoryPortUnavailable(str(body.get("reason") or "memory service unavailable"),
                                            code="unavailable", status_code=503, body=body)
            return []
        items = body.get("items") if isinstance(body.get("items"), list) else []
        hint = str(self._resolve_project_root(project)) if project is not None else None
        events = self._enrich(items, scopes, include_private=include_private, cache={},
                              project_hint=hint)
        if category is not None:
            events = [e for e in events if e.get("category") == category]
        return events[:effective_limit]

    def context(self, project: Optional[pathlib.Path] = None, *, query: Optional[str] = None,
                limit: int = 8, max_chars: int = 4000, category: Optional[str] = None,
                include_private: bool = False, all_scopes: bool = False) -> dict:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
            raise ValueError("limit must be an integer between 1 and 20")
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= 16000:
            raise ValueError("max_chars must be an integer between 1 and 16000")
        root = self._resolve_project_root(project) if project is not None else None
        if root is not None:
            scopes = self._require_authorized(self._project_scopes(root))
        elif all_scopes:
            scopes = [s for s in self._all_candidate_scopes() if self._scope_allowed(s)]
            if not scopes:
                raise MemoryPortForbidden("no authorized memory scopes", code="forbidden", status_code=403)
        else:
            scopes = self._require_authorized([self.global_scope()])
        if query:
            # Automatic startup context has a 200ms deadline; V3.2 keeps it off
            # synchronous semantic recall.  Explicit recall uses hybrid above.
            payload: Dict[str, Any] = {
                "query": query, "scopes": scopes, "top_k": min(50, max(limit * 2, 10)),
                "mode": "lexical",
            }
            if category is not None:
                payload["category"] = category
            body = self._read(lambda p=payload: self.client.search(p))
            status = body.get("status")
            if status == "conflict":
                raise MemoryPortConflict("conflicting active revisions exist for the matched key",
                                         code="conflict", status_code=409, body={"conflicts": body.get("conflicts", [])})
            if status == "unavailable":
                raise MemoryPortUnavailable(str(body.get("reason") or "memory service unavailable"),
                                            code="unavailable", status_code=503, body=body)
            raw_items = body.get("items") if status in ("ok", "degraded") and isinstance(body.get("items"), list) else []
        else:
            raw_items = None
            if root is not None:
                hint = str(root)
                enriched = self._snapshot_raw(scopes, category=category, include_private=include_private,
                                              project_hint=hint)
                enriched = self._prioritize_project_events(self._sort_events(enriched))
            elif scopes == [self.global_scope()]:
                enriched = self.list_active(category=category, include_private=include_private)
            else:
                active = []
                for scope in scopes:
                    try:
                        active.extend(self._snapshot_raw([scope], category=category, include_private=include_private))
                    except MemoryPortForbidden:
                        continue
                enriched = self._sort_events(active)
        if raw_items is not None:
            hint = str(root) if root is not None else None
            enriched = self._enrich(raw_items, scopes, include_private=include_private, cache={},
                                    project_hint=hint)
        if category is not None:
            enriched = [e for e in enriched if e.get("category") == category]
        selected = []
        used = 0
        truncated = False
        for event in enriched:
            if len(selected) >= limit:
                truncated = True
                break
            text = str(event.get("summary", ""))
            remaining = max_chars - used
            if len(text) > remaining:
                if remaining > 0:
                    item = {
                        "memory_id": event.get("memory_id"),
                        "revision": event.get("revision"),
                        "key": event.get("memory_key"),
                        "text": text[:remaining],
                        "source_id": event.get("source_id") or event.get("id"),
                        "category": event.get("category"),
                        "project": event.get("project"),
                        "ts": event.get("ts"),
                        "source_session": event.get("source_session"),
                        "verified": bool(event.get("verified")),
                        "evidence": event.get("evidence", []),
                    }
                    selected.append(item)
                    used += remaining
                truncated = True
                break
            item = {
                "memory_id": event.get("memory_id"),
                "revision": event.get("revision"),
                "key": event.get("memory_key"),
                "text": text,
                "source_id": event.get("source_id") or event.get("id"),
                "category": event.get("category"),
                "project": event.get("project"),
                "ts": event.get("ts"),
                "source_session": event.get("source_session"),
                "verified": bool(event.get("verified")),
                "evidence": event.get("evidence", []),
            }
            selected.append(item)
            used += len(text)
        return {"items": selected, "truncated": truncated, "generated_by": "none"}

    def why(self, key: str, include_private: bool = False, project: Optional[pathlib.Path] = None) -> dict:
        key = key.strip()
        if not key:
            raise ValueError("memory key must not be empty")
        project = self._resolve_project_root(project) if project is not None else None
        scopes = self._require_authorized(self._scopes_for_project(project))
        # Find the current memory id through the read path; historical revisions
        # are only returned by the explicitly authorized history endpoint.
        payload: Dict[str, Any] = {"query": key, "scopes": scopes, "top_k": 50, "mode": "lexical"}
        body = self._read(lambda p=payload: self.client.search(p))
        status = body.get("status")
        if status == "conflict":
            raise MemoryPortConflict("conflicting active revisions exist for the matched key",
                                     code="conflict", status_code=409, body={"conflicts": body.get("conflicts", [])})
        candidates = body.get("items") if isinstance(body.get("items"), list) else []
        target = None
        target_projection = None
        for item in candidates:
            if item.get("key") == key:
                projection = self._get_projection(str(item.get("memory_id")))
                if projection is not None and projection.get("visibility") == "private" and not include_private:
                    continue
                target = item
                target_projection = projection
                break
        if target is None:
            # Key may still exist with no active visible revision.  Do not leak
            # hidden/private history through a guessed memory id.
            return {"key": key, "chain": [], "count": 0}
        response = self._call(lambda: self.client.history(str(target["memory_id"])), retries=min(self.retries, 1))
        if response.status_code == 404:
            return {"key": key, "chain": [], "count": 0}
        history = self._raise_for_response(response)
        chain = []
        for revision in history.get("revisions", []):
            if not isinstance(revision, dict):
                continue
            revision_visibility = revision.get("visibility")
            if revision_visibility is None:
                revision_visibility = (target_projection or {}).get("visibility")
            revision_private = revision_visibility == "private"
            # Privacy tightening applies to history too: a default why() that
            # did not opt into private memories must not surface private
            # historical revisions merely because the current revision was
            # later republished as public.
            if revision_private and not include_private:
                continue
            item_status = revision.get("status", "")
            chain.append({
                "kind": "memory",
                "id": revision.get("source_id"),
                "memory_key": key,
                "memory_id": history.get("memory_id"),
                "revision": revision.get("revision"),
                "ts": revision.get("occurred_start") or revision.get("recorded_at"),
                "tool": "memory-service",
                "summary": revision.get("text", ""),
                "category": revision.get("category") or (target_projection or {}).get("category"),
                "memory_status": item_status,
                "verified": False,
                "private": revision_private,
                "files": [],
                "project": str(project) if project is not None else None,
                "source_id": revision.get("source_id"),
            })
        return {"key": key, "chain": chain, "count": len(chain)}

    def remember(self, tool: str, key: str, category: str, text: str,
                 project: Optional[pathlib.Path] = None, files: Optional[List[str]] = None,
                 status: str = "active", verified: bool = False, private: bool = False,
                 scope: Optional[str] = None, source_session: Optional[str] = None,
                 confidence: Optional[str] = None, expires_at: Optional[str] = None,
                 superseded_by: Optional[str] = None, *,
                 expected_revision: Optional[int] = None,
                 reason: Optional[str] = None) -> Dict[str, Any]:
        if status != "active":
            raise MemoryPortError("non-active memory status is not supported by Memory API v1",
                                  code="unsupported_status", status_code=422)
        if superseded_by:
            raise MemoryPortError("superseded_by is not supported by Memory API v1",
                                  code="unsupported_field", status_code=422)
        unsupported = []
        if files:
            unsupported.append("files")
        if verified:
            unsupported.append("verified")
        if scope not in (None, ""):
            unsupported.append("scope")
        if source_session not in (None, ""):
            unsupported.append("source_session")
        if confidence is not None:
            unsupported.append("confidence")
        if unsupported:
            raise MemoryPortError(
                "Memory API v1 cannot persist legacy remember field(s): "
                + ", ".join(unsupported)
                + "; remove these fields (they are recorded as an explicit compatibility error)",
                code="unsupported_field", status_code=422,
            )
        if project is not None:
            project = self._resolve_project_root(project)
        operation = self._new_operation_id()
        scope_dict = self.global_scope() if project is None else self.project_scope(project)
        self._require_authorized([scope_dict])
        scope_id = scope_dict["scope_id"]
        visibility = "private" if private else "public"
        # Locate an existing active key in this exact scope only.
        search_payload = {"query": key, "scopes": [scope_dict], "top_k": 10, "mode": "lexical"}
        search_body = self._read(lambda: self.client.search(search_payload))
        existing = None
        if search_body.get("status") in ("ok", "degraded"):
            for item in search_body.get("items", []):
                if item.get("key") == key:
                    existing = item
                    break
        if existing is not None:
            memory_id = str(existing["memory_id"])
            projection = self._get_projection(memory_id)
            if projection is None or projection.get("status") != "ok":
                raise MemoryPortConflict("memory key exists but is not active", code="conflict", status_code=409)
            if projection.get("category") != category:
                raise MemoryPortConflict("memory key category cannot be changed by remember",
                                         code="conflict", status_code=409)
            if projection.get("visibility") == "private" and not private:
                raise MemoryPortConflict("memory key is private; explicit visibility change is required",
                                         code="conflict", status_code=409)
            expected = expected_revision if expected_revision is not None else projection.get("revision")
            if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
                raise MemoryPortError("expected revision is required for update", code="invalid_request", status_code=422)
            if expected != projection.get("revision"):
                raise MemoryPortConflict("memory revision conflict", code="revision_conflict", status_code=409,
                                         body={"current_revision": projection.get("revision")})
            # Public -> private tightening must happen before the new text is
            # committed: revise copies the previous revision visibility, so
            # revising first would briefly commit/index the secret publicly and
            # leave it public if the follow-up visibility call failed.
            if private and projection.get("visibility") != "private":
                vis_response = self._call(
                    lambda: self.client.set_visibility(
                        memory_id,
                        {"visibility": "private", "expected_revision": expected,
                         "reason": (reason or "baton remember visibility")[:500]},
                        idempotency_key=operation + "_vis",
                    ),
                    operation=operation + "_vis",
                )
                vis_result = self._raise_for_response(vis_response, operation=operation + "_vis")
                expected = vis_result.get("revision", expected + 1)
            revise_payload: Dict[str, Any] = {
                "expected_revision": expected,
                "text": text.strip(),
                "reason": (reason or f"baton remember update: {tool}")[:500],
            }
            if expires_at is not None:
                revise_payload["valid_to"] = expires_at
            response = self._call(
                lambda: self.client.revise_memory(memory_id, revise_payload, idempotency_key=operation),
                operation=operation,
            )
            result = self._raise_for_response(response, operation=operation)
            new_revision = result.get("revision")
            event = self._event_from_result(result, memory_id, scope_dict, project, tool, key, category,
                                            text, private, expires_at, source_session, confidence, operation,
                                            files or [], verified)
            event["revision"] = new_revision
            event["operation_id"] = operation
            self._register_project_after_write(project)
            return event
        create_payload: Dict[str, Any] = {
            "scope": scope_dict,
            "key": key.strip(),
            "category": category,
            "text": text.strip(),
            "source": {"source_id": f"baton_{operation}", "source_type": "agent"},
            "visibility": visibility,
        }
        if expires_at is not None:
            create_payload["expires_at"] = expires_at
        response = self._call(
            lambda: self.client.create_memory(create_payload, idempotency_key=operation),
            operation=operation,
        )
        try:
            result = self._raise_for_response(response, operation=operation)
        except MemoryPortConflict as exc:
            if exc.code == "revision_conflict":
                raise MemoryPortConflict("memory key exists but is not visible/active; remove or update explicitly",
                                         code="revision_conflict", status_code=409, body=exc.body) from exc
            raise
        memory_id = str(result["memory_id"])
        if project is not None:
            self.project_scope(project, create=True)
        event = self._event_from_result(result, memory_id, scope_dict, project, tool, key, category,
                                        text, private, expires_at, source_session, confidence, operation,
                                        files or [], verified)
        event["operation_id"] = operation
        self._register_project_after_write(project)
        return event

    def _register_project_after_write(self, project: Optional[pathlib.Path]) -> None:
        if project is None or self.store is None:
            return
        try:
            self.store.register_project(project)
        except Exception:
            pass

    def _event_from_result(self, result: dict, memory_id: str, scope_dict: dict,
                           project: Optional[pathlib.Path], tool: str, key: str, category: str,
                           text: str, private: bool, expires_at: Optional[str],
                           source_session: Optional[str], confidence: Optional[str],
                           operation: str, files: List[str], verified: bool) -> dict:
        projection = self._get_projection(memory_id)
        source_id = (projection or {}).get("source_id") or f"baton_{operation}"
        event = {
            "kind": "memory",
            "id": source_id,
            "ts": (projection or {}).get("valid_from") or "",
            "tool": tool,
            "summary": text.strip(),
            "memory_key": key.strip(),
            "category": category,
            "memory_status": "active",
            "verified": bool(verified),
            "private": bool(private),
            "files": list(files),
            "memory_id": memory_id,
            "revision": result.get("revision"),
            "receipt": result.get("receipt"),
            "index_state": result.get("index_state"),
            "source_id": source_id,
            "scope": scope_dict["scope_id"],
        }
        if project is not None:
            event["project"] = str(pathlib.Path(project).expanduser().resolve())
        if source_session is not None:
            event["source_session"] = source_session
        if confidence is not None:
            event["confidence"] = confidence
        if expires_at is not None:
            event["expires_at"] = expires_at
        return event

    def status(self) -> dict:
        return self._read(lambda: self.client.status())

    def has_recent_memory(self, cutoff: dt.datetime) -> Optional[bool]:
        """Return whether any authorized active memory was written/revised at or after `cutoff`."""
        scopes = [s for s in self._all_candidate_scopes() if self._scope_allowed(s)]
        if not scopes:
            return None
        cutoff_utc = cutoff.astimezone(dt.timezone.utc) if cutoff.tzinfo else cutoff.replace(tzinfo=dt.timezone.utc)
        cursor: Optional[str] = None
        seen_cursors = set()
        pages = 0
        while True:
            payload: Dict[str, Any] = {"scopes": scopes, "limit": self.page_size}
            if cursor is not None:
                payload["cursor"] = cursor
            body = self._read(lambda p=payload: self.client.snapshot(p))
            pages += 1
            items = body.get("items")
            if not isinstance(items, list):
                raise MemoryPortError("memory service returned an invalid snapshot", code="invalid_response", status_code=502)
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw_ts = item.get("valid_from") or item.get("occurred_start") or item.get("recorded_at")
                if not isinstance(raw_ts, str) or not raw_ts:
                    continue
                try:
                    parsed = dt.datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt.timezone.utc)
                else:
                    parsed = parsed.astimezone(dt.timezone.utc)
                if parsed >= cutoff_utc:
                    return True
            if body.get("complete") is True:
                return False
            next_page = body.get("next_page")
            if not isinstance(next_page, str) or next_page in seen_cursors:
                raise MemoryPortError("memory snapshot pagination did not advance", code="invalid_response", status_code=502)
            seen_cursors.add(next_page)
            cursor = next_page
            if pages > 100000:
                raise MemoryPortError("memory snapshot pagination exceeded limit", code="invalid_response", status_code=502)


def make_port(store, *, context: bool = False, timeout: Optional[float] = None, retries: Optional[int] = None) -> MemoryPort:
    _ = backend()
    if context:
        timeout_ms = _env_int("BATON_MEMORY_CONTEXT_TIMEOUT_MS", 200)
        return MemoryPort(store, timeout=max(0.001, timeout_ms / 1000.0), retries=0)
    return MemoryPort(store, timeout=timeout, retries=retries)

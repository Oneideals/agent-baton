"""M2 retrieval: lexical/key-path search, context and full snapshots.

The governance database is authoritative.  Every candidate is re-read from it
and checked for tenant/scope, current revision, deletion/revocation, visibility
and validity time before it can become a search item.  The retrieval engine is
optional: when it is unavailable, ``semantic``/``hybrid`` requests degrade to
lexical results with an explicit reason, never to ``empty``.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from adapters.hindsight.protocol import EngineStatus, InternalEngine
from contracts.api_v1 import MEMORY_CATEGORIES
from contracts.schemas import get_schema
from contracts.validate import validate_document
from service import ids
from service.domain.viewer import Viewer
from service.errors import DependencyUnavailable, Forbidden, InvalidRequest

_ALLOWED_TIME_INTENTS = ("instant", "date")
_SNAPSHOT_KEYS = {"scopes", "as_of", "timezone", "time_intent", "category", "limit", "cursor"}
_CONTEXT_KEYS = {"scopes", "query", "category", "limit", "max_chars", "as_of", "timezone", "time_intent"}


def _parse_time(value: str, *, field: str, request_id: str | None = None) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f"{field} must be an ISO 8601 datetime", request_id=request_id)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidRequest(f"{field} is not a valid ISO 8601 datetime", request_id=request_id) from exc
    if parsed.tzinfo is None:
        raise InvalidRequest(f"{field} must include a timezone offset", request_id=request_id)
    return parsed


def _stored_time(
    value: str | None,
    *,
    field: str,
    request_id: str | None = None,
    required: bool = False,
) -> datetime | None:
    """Parse a stored timestamp; a corrupt value is unavailable, never invisible."""
    if value is None or value == "":
        if required:
            raise DependencyUnavailable(
                f"stored {field} is missing", request_id=request_id
            )
        return None
    if not isinstance(value, str):
        raise DependencyUnavailable(
            f"stored {field} is not a timestamp", request_id=request_id
        )
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise DependencyUnavailable(
            f"stored {field} is not a valid ISO 8601 datetime", request_id=request_id
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def resolve_as_of(
    raw: str | None,
    timezone_name: str | None,
    time_intent: str,
    request_id: str | None = None,
) -> datetime:
    """Resolve ``as_of``; ``date`` intent snaps to the start of that local day."""
    if raw is None:
        as_of = datetime.fromisoformat(ids.utcnow())
    else:
        as_of = _parse_time(raw, field="as_of", request_id=request_id)
    if timezone_name is not None:
        try:
            tz = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise InvalidRequest(f"unknown timezone {timezone_name!r}", request_id=request_id) from exc
    else:
        tz = as_of.tzinfo or timezone.utc
    if time_intent == "date":
        local = as_of.astimezone(tz)
        as_of = datetime(local.year, local.month, local.day, tzinfo=tz)
    return as_of


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class LexicalRetriever:
    def __init__(self, service, engine: InternalEngine | None = None) -> None:
        self.service = service
        self.db = service.db
        self.engine = engine

    # -- scope and engine helpers -----------------------------------------
    def _scopes(self, payload: dict, viewer: Viewer, request_id: str | None) -> list[dict]:
        scopes = payload.get("scopes")
        if not isinstance(scopes, list) or not scopes:
            raise InvalidRequest("scopes must be a non-empty array", request_id=request_id)
        normalized: list[dict] = []
        for scope in scopes:
            errors = validate_document(scope, get_schema("SCOPE"))
            if errors:
                raise InvalidRequest("; ".join(errors), request_id=request_id)
            if scope["tenant_id"] != viewer.tenant_id:
                raise Forbidden("scope does not belong to the authenticated tenant", request_id=request_id)
            if not viewer.allows_scope(scope["scope_id"]):
                raise Forbidden("viewer is not allowed to read this scope", request_id=request_id)
            normalized.append(scope)
        return normalized

    def _engine_available(self) -> bool:
        if self.engine is None:
            return False
        try:
            caps = self.engine.capabilities()
        except Exception:
            return False
        return any(bool(value) for value in dict(caps.capabilities).values())

    def _engine_candidates(
        self, query: str, scopes: list[dict], top_k: int
    ) -> tuple[bool, dict[str, tuple[float, int | None]], str | None]:
        """Return ``(available, candidates, error_reason)``."""
        if self.engine is None:
            return False, {}, "semantic engine is not configured"
        try:
            result = self.engine.recall(query, scopes=scopes, top_k=top_k)
        except Exception:
            return False, {}, "semantic engine call failed"
        if result.status in (EngineStatus.UNAVAILABLE, EngineStatus.FAILED):
            message = result.error.message if result.error is not None else "semantic engine unavailable"
            return False, {}, message
        candidates: dict[str, tuple[float, int | None]] = {}
        for hit in result.hits:
            score = 0.75 + max(0.0, min(0.24, float(hit.score)))
            candidates[hit.memory_id] = (score, hit.revision)
        return True, candidates, None

    # -- candidate gathering ----------------------------------------------
    def _fts_candidates(
        self,
        query: str,
        scopes: list[dict],
        category: str | None,
        limit: int,
    ) -> dict[str, float] | None:
        """Return FTS candidates, or ``None`` when the FTS table cannot be queried."""
        if not self.db.fts_available or len(query.strip()) < 3:
            return {}
        phrase = '"' + query.strip().replace('"', '""') + '"'
        tenant_id = scopes[0]["tenant_id"]
        scope_ids = [s["scope_id"] for s in scopes]
        placeholders = ",".join("?" for _ in scope_ids)
        sql = (
            "SELECT memory_id, revision, bm25(revision_fts) AS rank FROM revision_fts"
            " WHERE revision_fts MATCH ? AND tenant_id = ? AND scope_id IN (" + placeholders + ")"
        )
        args: list[Any] = [phrase, tenant_id, *scope_ids]
        if category is not None:
            sql += " AND category = ?"
            args.append(category)
        sql += " ORDER BY rank LIMIT ?"
        args.append(limit)
        try:
            rows = self.db.conn.execute(sql, args).fetchall()
        except Exception:
            return None
        return {row["memory_id"]: round(0.5 + (-float(row["rank"])), 9) for row in rows}

    def _like_candidates(
        self,
        query: str,
        scopes: list[dict],
        category: str | None,
        visibility: str | None,
        limit: int,
    ) -> dict[str, float]:
        tenant_id = scopes[0]["tenant_id"]
        scope_ids = [s["scope_id"] for s in scopes]
        placeholders = ",".join("?" for _ in scope_ids)
        sql = (
            "SELECT m.memory_id, m.current_revision FROM memories m"
            " JOIN revisions r ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
            " WHERE m.tenant_id = ? AND m.scope_id IN (" + placeholders + ")"
            "   AND m.deleted_at IS NULL AND m.projection_status = 'active'"
            "   AND r.status = 'active' AND r.text LIKE ? ESCAPE '\\'"
        )
        args: list[Any] = [tenant_id, *scope_ids, "%" + _escape_like(query.strip()) + "%"]
        if category is not None:
            sql += " AND r.category = ?"
            args.append(category)
        if visibility is not None:
            sql += " AND r.visibility = ?"
            args.append(visibility)
        sql += " ORDER BY m.memory_id LIMIT ?"
        args.append(limit)
        rows = self.db.conn.execute(sql, args).fetchall()
        return {row["memory_id"]: 0.5 for row in rows}

    def _key_candidates(self, query: str, scopes: list[dict]) -> dict[str, float]:
        key = query.strip()
        found: dict[str, float] = {}
        for scope in scopes:
            row = self.db.conn.execute(
                "SELECT memory_id FROM memories WHERE tenant_id = ? AND scope_id = ? AND key = ?",
                (scope["tenant_id"], scope["scope_id"], key),
            ).fetchone()
            if row is not None:
                found[row["memory_id"]] = 1.0
        return found

    def _receipt_memory(self, viewer: Viewer, receipt: str) -> str | None:
        rows = self.db.conn.execute(
            "SELECT response_json, resource_id FROM idempotency"
            " WHERE tenant_id = ? AND state = 'committed' AND resource_id IS NOT NULL"
            "   AND response_json LIKE ? ESCAPE '\\'",
            (viewer.tenant_id, '%"receipt":"' + _escape_like(receipt) + '"%'),
        ).fetchall()
        for row in rows:
            if not row["resource_id"]:
                continue
            try:
                body = json.loads(row["response_json"] or "")
            except (TypeError, ValueError):
                continue
            if isinstance(body, dict) and body.get("receipt") == receipt:
                return row["resource_id"]
        return None

    @staticmethod
    def _revision_time_visible(revision, as_of: datetime, time_intent: str) -> bool:
        """Apply the frozen validity/recording time rules to one revision."""
        recorded = _stored_time(
            revision["recorded_at"], field="recorded_at", required=True
        )
        if recorded is None or recorded > as_of:
            return False
        valid_from = _stored_time(
            revision["valid_from"], field="valid_from", required=True
        )
        if valid_from is None or valid_from > as_of:
            return False
        valid_to = _stored_time(revision["valid_to"], field="valid_to")
        if valid_to is not None:
            if time_intent == "date":
                if not as_of < valid_to:
                    return False
            elif not as_of <= valid_to:
                return False
        return True

    # -- governance verification ------------------------------------------
    def _primary_evidence(self, memory_id: str, revision: int) -> tuple[str, list[dict]]:
        rows = self.db.conn.execute(
            "SELECT source_id FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id",
            (memory_id, revision),
        ).fetchall()
        if not rows:
            return "src_missing", [{"source_id": "src_missing", "revision": revision}]
        evidence = [{"source_id": row["source_id"], "revision": revision} for row in rows]
        return rows[0]["source_id"], evidence

    def _visible_item(
        self,
        memory_id: str,
        viewer: Viewer,
        requested: set[tuple[str, str]],
        category: str | None,
        as_of: datetime,
        time_intent: str,
        score: float | None = None,
    ) -> dict | None:
        mem = self.db.conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if mem is None or mem["deleted_at"] is not None:
            return None
        if (mem["tenant_id"], mem["scope_id"]) not in requested:
            return None
        if mem["projection_status"] != "active":
            return None
        revision = self.db.conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?",
            (memory_id, mem["current_revision"]),
        ).fetchone()
        if revision is None or revision["status"] != "active" or not revision["text"]:
            return None
        if revision["visibility"] == "private" and not viewer.can_read_private:
            return None
        if category is not None and revision["category"] != category:
            return None
        if not self._revision_time_visible(revision, as_of, time_intent):
            return None
        source_id, evidence = self._primary_evidence(memory_id, mem["current_revision"])
        item: dict[str, Any] = {
            "memory_id": memory_id,
            "revision": mem["current_revision"],
            "key": mem["key"],
            "text": revision["text"],
            "source_id": source_id,
            "evidence": evidence,
        }
        if score is not None:
            item["score"] = float(score)
        if revision["valid_from"]:
            item["valid_from"] = revision["valid_from"]
        if revision["valid_to"]:
            item["valid_to"] = revision["valid_to"]
        if revision["event_time"]:
            item["occurred_start"] = revision["event_time"]
        return item

    def _conflicts(
        self,
        scopes: list[dict],
        query_key: str | None,
        matched_keys: set[str],
        viewer: Viewer,
        as_of: datetime,
        time_intent: str,
        category: str | None,
    ) -> list[dict]:
        views: list[dict] = []
        for scope in scopes:
            rows = self.db.conn.execute(
                "SELECT * FROM conflicts WHERE tenant_id = ? AND scope_id = ? AND status = 'open'",
                (scope["tenant_id"], scope["scope_id"]),
            ).fetchall()
            for conflict in rows:
                key = conflict["key"]
                if key != query_key and key not in matched_keys:
                    continue
                claims = self.db.conn.execute(
                    "SELECT cc.memory_id, cc.revision FROM conflict_claims cc"
                    " JOIN revisions r ON r.memory_id = cc.memory_id AND r.revision = cc.revision"
                    " WHERE cc.conflict_id = ? ORDER BY cc.memory_id, cc.revision",
                    (conflict["conflict_id"],),
                ).fetchall()
                candidates = []
                for claim in claims:
                    mem = self.db.conn.execute(
                        "SELECT * FROM memories WHERE memory_id = ?", (claim["memory_id"],)
                    ).fetchone()
                    if mem is None or mem["deleted_at"] is not None:
                        continue
                    if (
                        mem["tenant_id"] != conflict["tenant_id"]
                        or mem["scope_id"] != conflict["scope_id"]
                    ):
                        continue
                    if mem["projection_status"] != "active":
                        continue
                    if mem["current_revision"] != claim["revision"]:
                        continue
                    revision = self.db.conn.execute(
                        "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?",
                        (claim["memory_id"], claim["revision"]),
                    ).fetchone()
                    if revision is None or revision["status"] != "active" or not revision["text"]:
                        continue
                    if revision["visibility"] == "private" and not viewer.can_read_private:
                        continue
                    if category is not None and revision["category"] != category:
                        continue
                    if not self._revision_time_visible(revision, as_of, time_intent):
                        continue
                    source_id, _ = self._primary_evidence(claim["memory_id"], claim["revision"])
                    candidates.append({
                        "memory_id": claim["memory_id"],
                        "revision": claim["revision"],
                        "source_id": source_id,
                        "text": revision["text"],
                    })
                if candidates:
                    views.append({"key": key, "candidates": candidates})
        return views

    # -- search ------------------------------------------------------------
    def search(self, payload: dict, viewer: Viewer, request_id: str) -> dict:
        errors = validate_document(payload, get_schema("SEARCH_REQUEST"))
        if errors:
            raise InvalidRequest("; ".join(errors), request_id=request_id)
        scopes = self._scopes(payload, viewer, request_id)
        time_intent = payload.get("time_intent") or "instant"
        mode = payload.get("mode") or "lexical"
        top_k = int(payload.get("top_k") or 10)
        category = payload.get("category")
        query = payload["query"]
        as_of = resolve_as_of(payload.get("as_of"), payload.get("timezone"), time_intent, request_id)
        requested = {(scope["tenant_id"], scope["scope_id"]) for scope in scopes}

        assumptions: list[str] = []
        degraded_reason: str | None = None
        retrieval_used = "lexical"
        engine_candidates: dict[str, tuple[float, int | None]] = {}
        engine_ok = False
        if mode in ("semantic", "hybrid"):
            engine_ok, engine_candidates, engine_error = self._engine_candidates(query, scopes, top_k * 3)
            if engine_ok:
                retrieval_used = mode
            else:
                degraded_reason = f"semantic engine unavailable ({engine_error}); lexical results only"
                retrieval_used = "lexical"
                assumptions.append("semantic engine unavailable; lexical fallback used")

        fetch_limit = max(100, top_k * 8)
        scores: dict[str, float] = {}
        # Key path first: exact identifier/version/path/parameter queries win.
        for memory_id, score in self._key_candidates(query, scopes).items():
            scores[memory_id] = max(scores.get(memory_id, 0.0), score)
        min_receipt = payload.get("min_receipt")
        if min_receipt:
            receipt_memory = self._receipt_memory(viewer, min_receipt)
            if receipt_memory:
                scores[receipt_memory] = max(scores.get(receipt_memory, 0.0), 0.9)
            else:
                assumptions.append("min_receipt did not resolve to a readable memory")
        for memory_id, (score, _hit_revision) in engine_candidates.items():
            scores[memory_id] = max(scores.get(memory_id, 0.0), score)

        lexical_enabled = mode == "lexical" or mode == "hybrid" or not engine_ok
        if lexical_enabled:
            fts_hits: dict[str, float] | None = None
            if self.db.fts_available and len(query.strip()) >= 3:
                fts_hits = self._fts_candidates(query, scopes, category, fetch_limit)
            if fts_hits is None:
                # FTS could not answer: fall back to substring scan, never empty.
                for memory_id, score in self._like_candidates(
                    query, scopes, category, None, fetch_limit
                ).items():
                    scores[memory_id] = max(scores.get(memory_id, 0.0), score)
            else:
                for memory_id, score in fts_hits.items():
                    scores[memory_id] = max(scores.get(memory_id, 0.0), score)
                if viewer.can_read_private:
                    for memory_id, score in self._like_candidates(
                        query, scopes, category, "private", fetch_limit
                    ).items():
                        scores[memory_id] = max(scores.get(memory_id, 0.0), score)
                if len(query.strip()) < 3:
                    for memory_id, score in self._like_candidates(
                        query, scopes, category, None, fetch_limit
                    ).items():
                        scores[memory_id] = max(scores.get(memory_id, 0.0), score)

        items: list[dict] = []
        for memory_id, score in scores.items():
            item = self._visible_item(memory_id, viewer, requested, category, as_of, time_intent, score)
            if item is not None:
                items.append(item)
        items.sort(key=lambda item: (-item.get("score", 0.0), item["memory_id"], item["revision"]))

        conflicts = self._conflicts(
            scopes,
            query.strip(),
            {item["key"] for item in items},
            viewer,
            as_of,
            time_intent,
            category,
        )
        if conflicts:
            return {
                "status": "conflict",
                "reason": "conflicting active revisions exist for the matched key",
                "retrieval": retrieval_used,
                "coverage": "partial",
                "items": [],
                "assumptions": assumptions,
                "conflicts": conflicts,
                "request_id": request_id,
            }

        truncated = len(items) > top_k
        selected = items[:top_k]
        if degraded_reason is not None:
            response = {
                "status": "degraded",
                "reason": degraded_reason[:1000],
                "retrieval": retrieval_used,
                "coverage": "partial" if selected else "none",
                "items": selected,
                "assumptions": assumptions,
                "conflicts": [],
                "request_id": request_id,
            }
        elif selected:
            response = {
                "status": "ok",
                "retrieval": retrieval_used,
                "coverage": "partial" if truncated else "full",
                "items": selected,
                "assumptions": assumptions,
                "conflicts": [],
                "request_id": request_id,
            }
        else:
            response = {
                "status": "empty",
                "retrieval": retrieval_used,
                "coverage": "none",
                "items": [],
                "assumptions": assumptions,
                "conflicts": [],
                "request_id": request_id,
            }
        return response

    # -- snapshot ----------------------------------------------------------
    def _validate_snapshot_payload(self, payload: dict, viewer: Viewer, request_id: str) -> list[dict]:
        if not isinstance(payload, dict):
            raise InvalidRequest("request body must be a JSON object", request_id=request_id)
        unknown = sorted(set(payload) - _SNAPSHOT_KEYS)
        if unknown:
            raise InvalidRequest(f"unexpected field(s): {', '.join(unknown)}", request_id=request_id)
        scopes = self._scopes(payload, viewer, request_id)
        if "category" in payload and payload["category"] not in MEMORY_CATEGORIES:
            raise InvalidRequest("category is not a known category", request_id=request_id)
        if payload.get("time_intent") not in (None, *_ALLOWED_TIME_INTENTS):
            raise InvalidRequest("time_intent must be instant or date", request_id=request_id)
        if "limit" in payload and (
            not isinstance(payload["limit"], int) or isinstance(payload["limit"], bool)
            or not 1 <= payload["limit"] <= 5000
        ):
            raise InvalidRequest("limit must be an integer between 1 and 5000", request_id=request_id)
        if "cursor" in payload and not (isinstance(payload["cursor"], str) and payload["cursor"].isdigit()):
            raise InvalidRequest("cursor must be a non-negative integer string", request_id=request_id)
        return scopes

    def _all_visible_items(
        self,
        scopes: list[dict],
        viewer: Viewer,
        category: str | None,
        as_of: datetime,
        time_intent: str,
    ) -> list[dict]:
        requested = {(scope["tenant_id"], scope["scope_id"]) for scope in scopes}
        tenant_id = scopes[0]["tenant_id"]
        scope_ids = [scope["scope_id"] for scope in scopes]
        placeholders = ",".join("?" for _ in scope_ids)
        rows = self.db.conn.execute(
            "SELECT memory_id FROM memories WHERE tenant_id = ? AND scope_id IN (" + placeholders + ")"
            " AND deleted_at IS NULL AND projection_status = 'active' ORDER BY key, memory_id",
            (tenant_id, *scope_ids),
        ).fetchall()
        items: list[dict] = []
        for row in rows:
            item = self._visible_item(row["memory_id"], viewer, requested, category, as_of, time_intent)
            if item is not None:
                items.append(item)
        return items

    def snapshot(self, payload: dict, viewer: Viewer, request_id: str) -> dict:
        scopes = self._validate_snapshot_payload(payload, viewer, request_id)
        time_intent = payload.get("time_intent") or "instant"
        as_of = resolve_as_of(payload.get("as_of"), payload.get("timezone"), time_intent, request_id)
        category = payload.get("category")
        limit = int(payload.get("limit") or 1000)
        offset = int(payload["cursor"]) if "cursor" in payload else 0
        items = self._all_visible_items(scopes, viewer, category, as_of, time_intent)
        page = items[offset:offset + limit]
        complete = offset + limit >= len(items)
        max_pv = self.db.conn.execute(
            "SELECT COALESCE(MAX(projection_version), 0) FROM memories WHERE tenant_id = ?",
            (viewer.tenant_id,),
        ).fetchone()[0]
        ledger_seq = self.service.ledger.max_seq()
        response = {
            "snapshot_id": "snap_" + ids.event_id().removeprefix("evt_"),
            "watermark": f"pv{int(max_pv)}.ledger{int(ledger_seq)}",
            "items": page,
            "complete": complete,
        }
        if not complete:
            response["next_page"] = str(offset + limit)
        return response

    # -- context -----------------------------------------------------------
    def _validate_context_payload(self, payload: dict, viewer: Viewer, request_id: str) -> list[dict]:
        if not isinstance(payload, dict):
            raise InvalidRequest("request body must be a JSON object", request_id=request_id)
        unknown = sorted(set(payload) - _CONTEXT_KEYS)
        if unknown:
            raise InvalidRequest(f"unexpected field(s): {', '.join(unknown)}", request_id=request_id)
        scopes = self._scopes(payload, viewer, request_id)
        if "query" in payload and (
            not isinstance(payload["query"], str) or not 1 <= len(payload["query"]) <= 2000
        ):
            raise InvalidRequest("query must be a string of 1..2000 characters", request_id=request_id)
        if "category" in payload and payload["category"] not in MEMORY_CATEGORIES:
            raise InvalidRequest("category is not a known category", request_id=request_id)
        if payload.get("time_intent") not in (None, *_ALLOWED_TIME_INTENTS):
            raise InvalidRequest("time_intent must be instant or date", request_id=request_id)
        if "limit" in payload and (
            not isinstance(payload["limit"], int) or isinstance(payload["limit"], bool)
            or not 1 <= payload["limit"] <= 20
        ):
            raise InvalidRequest("limit must be an integer between 1 and 20", request_id=request_id)
        if "max_chars" in payload and (
            not isinstance(payload["max_chars"], int) or isinstance(payload["max_chars"], bool)
            or not 1 <= payload["max_chars"] <= 16000
        ):
            raise InvalidRequest("max_chars must be an integer between 1 and 16000", request_id=request_id)
        return scopes

    def context(self, payload: dict, viewer: Viewer, request_id: str) -> dict:
        scopes = self._validate_context_payload(payload, viewer, request_id)
        time_intent = payload.get("time_intent") or "instant"
        limit = int(payload.get("limit") or 8)
        max_chars = int(payload.get("max_chars") or 4000)
        category = payload.get("category")
        as_of = resolve_as_of(payload.get("as_of"), payload.get("timezone"), time_intent, request_id)
        query = payload.get("query")
        if query is not None:
            search_request: dict[str, Any] = {
                "query": query,
                "scopes": scopes,
                "top_k": min(50, max(limit * 2, 10)),
                "time_intent": time_intent,
                "mode": "lexical",
            }
            if "as_of" in payload:
                search_request["as_of"] = payload["as_of"]
            if "timezone" in payload:
                search_request["timezone"] = payload["timezone"]
            if category is not None:
                search_request["category"] = category
            search_result = self.search(search_request, viewer, request_id)
            source_items = search_result["items"] if search_result["status"] in ("ok", "degraded") else []
        else:
            source_items = self._all_visible_items(scopes, viewer, category, as_of, time_intent)

        items: list[dict] = []
        used = 0
        truncated = False
        for item in source_items:
            if len(items) >= limit:
                truncated = True
                break
            text = item["text"]
            remaining = max_chars - used
            if len(text) > remaining:
                if remaining > 0:
                    items.append({
                        "memory_id": item["memory_id"],
                        "revision": item["revision"],
                        "key": item["key"],
                        "text": text[:remaining],
                        "source_id": item["source_id"],
                    })
                    used += remaining
                truncated = True
                break
            items.append({
                "memory_id": item["memory_id"],
                "revision": item["revision"],
                "key": item["key"],
                "text": text,
                "source_id": item["source_id"],
            })
            used += len(text)
        return {
            "items": items,
            "truncated": truncated,
            "generated_by": "none",
            "request_id": request_id,
        }

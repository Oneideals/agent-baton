"""Read-only compatible fallback over the new governance DB (M5b).

Used only after the window has opened when the Memory Service process is down.
It reads the new SQLite governance database in immutable read-only mode and
never opens legacy BATON JSONL files.  Writes are impossible here; reads honour
the authenticated viewer's tenant/scope/private permissions, the authoritative
deletion/privatisation ledger, revocation, deletion, expiry and scope filters.
"""
from __future__ import annotations

import json
import pathlib
import re
import sqlite3
import urllib.parse
from datetime import datetime, timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from service.api.app import TokenConfigError, TokenRegistry
from service.domain.viewer import Viewer
from service.errors import GovernanceError
from service.storage.ledger import read_ledger, verify_ledger

from .common import MigrationError, parse_ts, utcnow

_MEMORY_CATEGORIES = {"preference", "decision", "plan", "project", "progress", "lesson"}


class FallbackUnavailable(RuntimeError):
    """The fallback cannot safely read the governance database."""


def _open(db_path: pathlib.Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise FallbackUnavailable("governance database is missing")
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        result = conn.execute("PRAGMA quick_check").fetchone()
        if result is None or result[0] != "ok":
            conn.close()
            raise FallbackUnavailable("governance database quick_check failed")
        return conn
    except sqlite3.Error as exc:
        raise FallbackUnavailable(f"governance database is unreadable: {exc}") from exc


def _resolve_viewer(
    *,
    viewer: Viewer | None,
    token_file: pathlib.Path | str | None,
    token: str | None,
) -> Viewer:
    if viewer is not None:
        if not isinstance(viewer, Viewer):
            raise MigrationError("invalid_request", "viewer must be a Viewer instance")
        return viewer
    if not token_file or not token:
        raise MigrationError("invalid_request", "fallback requires token_file and token (or an explicit viewer)")
    try:
        registry = TokenRegistry.from_file(token_file)
        return registry.authenticate("Bearer " + token, "fallback")
    except TokenConfigError as exc:
        raise MigrationError("fallback_auth_failed", str(exc)) from exc
    except GovernanceError as exc:
        raise MigrationError("fallback_auth_failed", exc.message) from exc


def _resolve_as_of(as_of: str | None, time_intent: str, timezone_name: str | None) -> tuple[str, datetime]:
    as_of_text = as_of or utcnow()
    parsed = parse_ts(as_of_text)
    if parsed is None:
        raise MigrationError("invalid_request", "as_of must be ISO 8601 with timezone")
    try:
        if timezone_name is not None:
            tz = ZoneInfo(timezone_name)
        else:
            tz = parsed.tzinfo or dt_timezone.utc
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MigrationError("invalid_request", f"unknown timezone: {timezone_name}") from exc
    if time_intent == "date":
        local = parsed.astimezone(tz)
        parsed = datetime(local.year, local.month, local.day, tzinfo=tz)
    return as_of_text, parsed


def _stored_time(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise FallbackUnavailable(f"stored {field} is not a timestamp")
    parsed = parse_ts(value)
    if parsed is None:
        raise FallbackUnavailable(f"stored {field} is not a valid ISO 8601 datetime")
    return parsed


def _ledger_path_for(db_path: pathlib.Path, ledger_path: pathlib.Path | str | None) -> pathlib.Path:
    if ledger_path is not None:
        return pathlib.Path(ledger_path)
    return db_path.with_name("deletion-ledger.jsonl")


def _ledger_errors(ledger_path: pathlib.Path) -> list[str]:
    return verify_ledger(ledger_path)


def _verify_ledger_reflected(conn: sqlite3.Connection, ledger_path: pathlib.Path) -> None:
    """Fail closed when the authoritative ledger is unverified or ahead of DB state."""
    errors = _ledger_errors(ledger_path)
    if errors:
        raise FallbackUnavailable("deletion ledger rejected: " + "; ".join(errors))
    try:
        entries = read_ledger(ledger_path)
    except Exception as exc:  # noqa: BLE001 - malformed ledger must fail closed
        raise FallbackUnavailable(f"deletion ledger unreadable: {exc}") from exc
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise FallbackUnavailable(f"deletion ledger entry {index} is not an object")
        action = entry.get("action", "delete")
        memory_id = entry.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id:
            raise FallbackUnavailable(f"deletion ledger entry {index} has no memory_id")
        row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if row is None:
            # Nothing exists in the database to expose for this id.
            continue
        if action == "delete":
            if row["deleted_at"] is None or row["projection_status"] != "deleted":
                raise FallbackUnavailable(
                    "deletion ledger has a delete intent not reflected in governance state"
                )
        elif action == "revoke":
            if row["deleted_at"] is not None:
                if row["projection_status"] != "deleted":
                    raise FallbackUnavailable(
                        "deletion ledger has a delete intent not reflected in governance state"
                    )
                continue
            if row["projection_status"] != "revoked":
                raise FallbackUnavailable(
                    "deletion ledger has a revoke intent not reflected in governance state"
                )
            active = conn.execute(
                "SELECT 1 FROM revisions WHERE memory_id = ? AND status = 'active' LIMIT 1",
                (memory_id,),
            ).fetchone()
            if active is not None:
                raise FallbackUnavailable(
                    "deletion ledger has a revoke intent not reflected in governance revisions"
                )
        elif action == "privatize":
            if row["deleted_at"] is not None:
                continue
            revision = entry.get("revision")
            revision_bound = isinstance(revision, int) and not isinstance(revision, bool)
            if revision_bound:
                public_rows = conn.execute(
                    "SELECT 1 FROM revisions WHERE memory_id = ? AND revision <= ?"
                    " AND visibility != 'private' LIMIT 1",
                    (memory_id, int(revision)),
                ).fetchone()
            else:
                public_rows = conn.execute(
                    "SELECT 1 FROM revisions WHERE memory_id = ? AND visibility != 'private' LIMIT 1",
                    (memory_id,),
                ).fetchone()
            if public_rows is not None:
                raise FallbackUnavailable(
                    "deletion ledger has a privatize intent not reflected in governance revisions"
                )
        else:
            raise FallbackUnavailable(f"deletion ledger entry {index} has unknown action")


def _split_query_segments(query: str) -> list[str]:
    segments: list[str] = []
    for raw in query.split():
        for part in re.split(r"[，。、；：！？…,.;:!?\[\]()（）\"'“”‘’]+", raw):
            part = part.strip()
            if part:
                segments.append(part.casefold())
    return segments


def _segment_match(segment: str, haystack: str) -> tuple[bool, float]:
    if segment in haystack:
        return True, 1.0
    if re.search(r"[一-鿿]", segment):
        grams = [segment[i:i + 2] for i in range(len(segment) - 1)]
        if grams:
            hits = sum(1 for gram in grams if gram in haystack)
            if hits / len(grams) >= 0.5 or hits >= 2:
                return True, hits / len(grams)
    return False, 0.0


def _legacy_metadata(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise FallbackUnavailable("stored legacy metadata is unreadable")
    if not isinstance(value, dict):
        raise FallbackUnavailable("stored legacy metadata is not an object")
    return value


def fallback_query(
    db_path: pathlib.Path | str,
    *,
    viewer: Viewer | None = None,
    token_file: pathlib.Path | str | None = None,
    token: str | None = None,
    tenant_id: str | None = None,
    scope_ids: list[str] | None = None,
    query: str = "",
    limit: int = 20,
    as_of: str | None = None,
    time_intent: str = "instant",
    timezone: str | None = None,
    category: str | None = None,
    mode: str = "search",
    ledger_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Return compatible search/list/context items from the new DB.

    Authentication is required via ``viewer`` or ``token_file`` + ``token``.
    ``mode`` is ``search``, ``list`` or ``context``; all modes use the same
    authorized effective-version filter and differ only in query requirement.
    """
    if mode not in ("search", "list", "context"):
        raise MigrationError("invalid_request", "fallback mode must be search, list or context")
    if time_intent not in ("instant", "date"):
        raise MigrationError("invalid_request", "time_intent must be instant or date")
    if limit < 1 or limit > 200:
        raise MigrationError("invalid_request", "limit must be between 1 and 200")
    if category is not None and category not in _MEMORY_CATEGORIES:
        raise MigrationError("invalid_request", "category is not a memory category")
    viewer = _resolve_viewer(viewer=viewer, token_file=token_file, token=token)
    if tenant_id is not None and tenant_id != viewer.tenant_id:
        raise MigrationError("forbidden", "tenant does not match the authenticated token")
    as_of_text, as_of_dt = _resolve_as_of(as_of, time_intent, timezone)
    if scope_ids is not None:
        if not all(isinstance(scope_id, str) and scope_id for scope_id in scope_ids):
            raise MigrationError("invalid_request", "scope_ids must be a list of scope ids")
        if any(not viewer.allows_scope(scope_id) for scope_id in scope_ids):
            raise MigrationError("forbidden", "viewer is not allowed to read this scope")
        allowed_scopes: list[str] | None = list(dict.fromkeys(scope_ids))
    elif viewer.scopes is not None:
        allowed_scopes = sorted(viewer.scopes)
    else:
        allowed_scopes = None

    db_path = pathlib.Path(db_path)
    conn = _open(db_path)
    try:
        _verify_ledger_reflected(conn, _ledger_path_for(db_path, ledger_path))
        tokens = _split_query_segments(query)
        segments = tokens
        params: list[Any] = [viewer.tenant_id]
        sql = (
            "SELECT m.memory_id, m.scope_id, m.key, m.current_revision, m.current_category,"
            " r.text, r.visibility, r.valid_from, r.valid_to, r.recorded_at, r.event_time,"
            " r.category, r.legacy_metadata_json"
            " FROM memories m JOIN revisions r"
            " ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
            " WHERE m.tenant_id = ? AND m.deleted_at IS NULL"
            " AND m.projection_status = 'active' AND r.status = 'active'"
        )
        if not viewer.can_read_private:
            sql += " AND r.visibility = 'public'"
        if category is not None:
            sql += " AND r.category = ?"
            params.append(category)
        if allowed_scopes is not None:
            if not allowed_scopes:
                rows: list[sqlite3.Row] = []
            else:
                sql += " AND m.scope_id IN (" + ",".join("?" for _ in allowed_scopes) + ")"
                params.extend(allowed_scopes)
                rows = conn.execute(sql, params).fetchall()
        else:
            rows = conn.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        conn.close()
        raise FallbackUnavailable(f"governance read failed: {exc}") from exc
    except BaseException:
        conn.close()
        raise
    try:
        results: list[dict[str, Any]] = []
        for row in rows:
            metadata = _legacy_metadata(row["legacy_metadata_json"])
            recorded_at = _stored_time(row["recorded_at"], "recorded_at")
            if recorded_at > as_of_dt:
                continue
            valid_from = _stored_time(row["valid_from"], "valid_from")
            if valid_from > as_of_dt:
                continue
            if row["valid_to"]:
                valid_to = _stored_time(row["valid_to"], "valid_to")
                if time_intent == "date":
                    if not as_of_dt < valid_to:
                        continue
                elif as_of_dt > valid_to:
                    continue
            key = str(row["key"]).casefold()
            text = str(row["text"]).casefold()
            category_value = str(row["category"] or row["current_category"] or "").casefold()
            files = metadata.get("files") if isinstance(metadata.get("files"), list) else []
            files_text = " ".join(str(item) for item in files).casefold()
            scope_label = str(metadata.get("legacy_scope_label") or row["scope_id"]).casefold()
            project = str(metadata.get("legacy_original_project") or row["scope_id"]).casefold()
            source_session = str(metadata.get("source_session") or "").casefold()
            fields = (
                (key, 10.0), (text, 5.0), (category_value, 3.0), (files_text, 2.0),
                (project, 1.0), (scope_label, 1.0), (source_session, 1.0),
            )
            score = 0.0
            matched = True
            for segment in segments:
                segment_hit = False
                segment_score = 0.0
                for field, weight in fields:
                    hit, fraction = _segment_match(segment, field)
                    if hit:
                        segment_hit = True
                        segment_score += weight * fraction
                if not segment_hit:
                    matched = False
                    break
                score += segment_score
            if mode in ("search", "context") and tokens and not matched:
                continue
            if metadata.get("verified") is True:
                score += 0.3
            confidence = metadata.get("confidence")
            if confidence == "high":
                score += 0.2
            elif confidence == "medium":
                score += 0.1
            timestamp = row["event_time"] or row["recorded_at"]
            timestamp_dt = parse_ts(timestamp) if timestamp else None
            results.append({
                "memory_id": row["memory_id"],
                "revision": row["current_revision"],
                "key": row["key"],
                "text": row["text"],
                "visibility": row["visibility"],
                "scope_id": row["scope_id"],
                "category": row["category"] or row["current_category"],
                "recorded_at": row["recorded_at"],
                "score": float(score),
                "_valid_from": row["valid_from"],
                "_valid_to": row["valid_to"],
                "_occurred_start": row["event_time"],
                "_timestamp": timestamp_dt.timestamp() if timestamp_dt is not None else 0.0,
            })
        results.sort(
            key=lambda item: (
                -item["score"], -item["_timestamp"], item["scope_id"], item["key"],
            )
        )
        selected = results[:limit]
        for item in selected:
            item.pop("_timestamp", None)
            sources = conn.execute(
                "SELECT source_id FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id",
                (item["memory_id"], item["revision"]),
            ).fetchall()
            item["source_id"] = sources[0]["source_id"] if sources else None
            item["evidence"] = [
                {"source_id": source["source_id"], "revision": item["revision"]} for source in sources
            ]
            if item.get("_valid_from"):
                item["valid_from"] = item.pop("_valid_from")
            else:
                item.pop("_valid_from", None)
            if item.get("_valid_to"):
                item["valid_to"] = item.pop("_valid_to")
            else:
                item.pop("_valid_to", None)
            if item.get("_occurred_start"):
                item["occurred_start"] = item.pop("_occurred_start")
            else:
                item.pop("_occurred_start", None)
        return {
            "ok": True,
            "mode": mode,
            "degraded": True,
            "fallback": "governance-sqlite-readonly",
            "as_of": as_of_text,
            "time_intent": time_intent,
            "tenant_id": viewer.tenant_id,
            "items": selected,
            "count": len(selected),
            "writes_supported": False,
            "legacy_source_used": False,
        }
    except FallbackUnavailable:
        raise
    except sqlite3.Error as exc:
        raise FallbackUnavailable(f"governance read failed: {exc}") from exc
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Read-only fallback over the new governance DB")
    parser.add_argument("--db", required=True)
    parser.add_argument("--token-file", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--ledger", default=None)
    parser.add_argument("--tenant", default=None)
    parser.add_argument("--scope", action="append", default=None)
    parser.add_argument("--query", default="")
    parser.add_argument("--category", default=None)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--mode", choices=["search", "list", "context"], default="search")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--time-intent", choices=["instant", "date"], default="instant")
    parser.add_argument("--timezone", default=None)
    args = parser.parse_args(argv)
    try:
        result = fallback_query(
            args.db, token_file=args.token_file, token=args.token,
            tenant_id=args.tenant, scope_ids=args.scope, query=args.query,
            category=args.category, limit=args.limit, as_of=args.as_of,
            time_intent=args.time_intent, timezone=args.timezone,
            ledger_path=args.ledger, mode=args.mode,
        )
    except (MigrationError, FallbackUnavailable) as exc:
        error = exc.as_dict() if isinstance(exc, MigrationError) else {
            "ok": False, "error": {"code": "fallback_unavailable", "message": str(exc)}
        }
        print(json.dumps(error, ensure_ascii=False, sort_keys=True))
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0

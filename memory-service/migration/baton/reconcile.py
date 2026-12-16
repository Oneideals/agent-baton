"""Reconcile a frozen legacy snapshot against the new governance store (M5b).

The report compares the old effective view and every historical revision with
the service at one fixed reconciliation instant, using both Memory API v1 and
an optional read-only inspection of the governance database for storage fields
(category, visibility, sources, projection map/jobs).  Any unexplained
difference makes ``ok`` false; private, expired and revoked entries must never
appear in the public effective set.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import urllib.parse
from datetime import datetime, timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from clients.memory_client import MemoryUnavailable

from .common import MigrationError, parse_ts, utcnow
from .plan import build_plan


def _diff(differences: list[dict[str, Any]], code: str, **details: Any) -> None:
    differences.append({"code": code, **details})


def _load_batch_state(batch_state: pathlib.Path | str | None, plan: dict[str, Any]) -> dict[str, Any] | None:
    if batch_state is None:
        return None
    path = pathlib.Path(batch_state)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MigrationError("batch_state_corrupt", f"batch state is unreadable: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise MigrationError("batch_state_corrupt", "unsupported batch state")
    if state.get("batch_id") != plan["batch_id"] or state.get("snapshot_digest") != plan["snapshot_digest"]:
        raise MigrationError("batch_state_mismatch", "batch state belongs to a different snapshot")
    return state


def _open_readonly(db_path: pathlib.Path) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _mapping_from_state(state: dict[str, Any] | None, stream: dict[str, Any]) -> str | None:
    if not state:
        return None
    for item in (state.get("streams") or {}).values():
        if isinstance(item, dict) and item.get("scope_id") == stream["scope_id"] and item.get("key") == stream["key"]:
            memory_id = item.get("memory_id")
            return memory_id if isinstance(memory_id, str) else None
    return None


def _snapshot_all(
    client,
    scopes: list[dict[str, Any]],
    as_of_iso: str,
    *,
    time_intent: str = "instant",
    timezone: str | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(100000):
        payload: dict[str, Any] = {
            "scopes": scopes, "limit": 1000, "as_of": as_of_iso,
            "time_intent": time_intent,
        }
        if timezone is not None:
            payload["timezone"] = timezone
        if cursor is not None:
            payload["cursor"] = cursor
        try:
            response = client.snapshot(payload)
        except MemoryUnavailable as exc:
            raise MigrationError("service_unavailable", str(exc)) from exc
        if response.status_code != 200 or not isinstance(response.body, dict):
            raise MigrationError(
                "reconcile_failed",
                "snapshot request failed",
                details={"status_code": response.status_code,
                         "code": (response.body or {}).get("code")},
            )
        body = response.body
        page = body.get("items")
        if not isinstance(page, list):
            raise MigrationError("reconcile_failed", "snapshot response has no items list")
        items.extend(item for item in page if isinstance(item, dict))
        if body.get("complete") is True:
            return items
        next_page = body.get("next_page")
        if not isinstance(next_page, str) or next_page in seen:
            raise MigrationError("reconcile_failed", "snapshot pagination did not advance")
        seen.add(next_page)
        cursor = next_page
    raise MigrationError("reconcile_failed", "snapshot pagination exceeded the safety bound")


def _api_get(client, path: str) -> tuple[int, dict[str, Any]]:
    try:
        response = client.request("GET", path)
    except MemoryUnavailable as exc:
        raise MigrationError("service_unavailable", str(exc)) from exc
    return response.status_code, response.body if isinstance(response.body, dict) else {}


def _reconcile_stream_api(
    owner,
    public,
    stream: dict[str, Any],
    memory_id: str,
    *,
    differences: list[dict[str, Any]],
) -> None:
    events = stream["events"]
    expected = stream["expected_service"]
    status_code, projection = _api_get(owner, f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}")
    if status_code != 200:
        _diff(differences, "memory_projection_unavailable", scope_id=stream["scope_id"],
              key=stream["key"], memory_id=memory_id, status_code=status_code,
              code=projection.get("code"))
    else:
        base_ok = (
            projection.get("memory_id") == memory_id
            and projection.get("key") == stream["key"]
            and projection.get("category") == expected["category"]
            and projection.get("revision") == expected["revision_count"]
        )
        if not base_ok:
            _diff(differences, "memory_projection_mismatch", scope_id=stream["scope_id"],
                  key=stream["key"], memory_id=memory_id)
        if stream["revoked"]:
            if projection.get("status") != "empty" or projection.get("reason") != "memory_revoked":
                _diff(differences, "revoked_projection_visible", scope_id=stream["scope_id"],
                      key=stream["key"], memory_id=memory_id, status=projection.get("status"))
        else:
            latest = events[-1]
            expected_fields = {
                "status": "ok",
                "text": latest["text"],
                "source_id": latest["event_id"],
                "visibility": stream["visibility"],
            }
            for field, wanted in expected_fields.items():
                if projection.get(field) != wanted:
                    _diff(differences, "memory_projection_mismatch", scope_id=stream["scope_id"],
                          key=stream["key"], memory_id=memory_id, field=field)
            wanted_valid_to = latest["expires_at"]
            if wanted_valid_to is None:
                if projection.get("valid_to"):
                    _diff(differences, "memory_projection_mismatch", scope_id=stream["scope_id"],
                          key=stream["key"], memory_id=memory_id, field="valid_to")
            elif projection.get("valid_to") != wanted_valid_to:
                _diff(differences, "memory_projection_mismatch", scope_id=stream["scope_id"],
                      key=stream["key"], memory_id=memory_id, field="valid_to")

    status_code, history = _api_get(owner, f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}/history")
    if status_code != 200:
        _diff(differences, "history_unavailable", scope_id=stream["scope_id"], key=stream["key"],
              memory_id=memory_id, status_code=status_code, code=history.get("code"))
    else:
        revisions = history.get("revisions")
        if not isinstance(revisions, list) or len(revisions) != len(events):
            _diff(differences, "revision_count_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                  memory_id=memory_id, expected=len(events),
                  actual=len(revisions) if isinstance(revisions, list) else None)
        else:
            for index, (item, event) in enumerate(zip(revisions, events), 1):
                checks = {
                    "revision": item.get("revision") == index,
                    "status": item.get("status") == expected["revision_statuses"][index - 1],
                    "source_id": item.get("source_id") == event["event_id"],
                    "text": item.get("text") == event["text"],
                    "occurred_start": item.get("occurred_start") == event["event_time"],
                    "valid_to": (
                        not item.get("valid_to") if event["expires_at"] is None
                        else item.get("valid_to") == event["expires_at"]
                    ),
                    "supersedes": (index == 1 and item.get("supersedes") is None)
                    or (index > 1 and item.get("supersedes") == index - 1),
                    "category": item.get("category") == event["category"],
                    "visibility": item.get("visibility") == stream["visibility"],
                }
                metadata = event.get("legacy_metadata", {})
                for field in (
                    "files", "verified", "confidence", "source_session", "superseded_by",
                    "legacy_status", "legacy_private", "legacy_scope_label",
                    "legacy_original_project",
                ):
                    checks[f"legacy_{field}"] = item.get(field) == metadata.get(field)
                for field, ok in checks.items():
                    if not ok:
                        _diff(differences, "history_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                              memory_id=memory_id, revision=index, field=field)
    if public is not None:
        status_code, body = _api_get(public, f"/v1/memories/{urllib.parse.quote(memory_id, safe='')}")
        if stream["visibility"] == "private":
            if status_code != 404:
                _diff(differences, "private_memory_publicly_addressable", scope_id=stream["scope_id"],
                      key=stream["key"], memory_id=memory_id, status_code=status_code)
        elif status_code != 200:
            _diff(differences, "public_memory_unreadable", scope_id=stream["scope_id"], key=stream["key"],
                  memory_id=memory_id, status_code=status_code)


def _audit_database(
    conn: sqlite3.Connection,
    plan: dict[str, Any],
    memory_ids: dict[tuple[str, str], str],
    differences: list[dict[str, Any]],
) -> dict[str, Any]:
    counts = {
        "checked": True,
        "expected_memories": len(plan["streams"]),
        "projection_rows": 0,
        "index_jobs": 0,
        "delete_jobs": 0,
        "private_projection_skipped": 0,
        "revoked_projection_deleted": 0,
    }
    tenant_id = plan["tenant_id"]
    integrity = conn.execute("PRAGMA integrity_check").fetchone()
    if integrity is None or integrity[0] != "ok":
        _diff(differences, "governance_integrity_failed")
    expected_ids = {memory_id for memory_id in memory_ids.values()}
    rows = conn.execute(
        "SELECT * FROM memories WHERE tenant_id = ?", (tenant_id,)
    ).fetchall()
    actual_ids = {row["memory_id"] for row in rows}
    for extra in sorted(actual_ids - expected_ids):
        row = next(item for item in rows if item["memory_id"] == extra)
        _diff(differences, "unexpected_memory", memory_id=extra, scope_id=row["scope_id"], key=row["key"])
    for missing in sorted(expected_ids - actual_ids):
        _diff(differences, "missing_memory", memory_id=missing)

    expected_scopes: dict[str, str] = {}
    for stream in plan["streams"]:
        expected_scopes[stream["scope_id"]] = stream["scope_type"]
    for scope_id, scope_type in expected_scopes.items():
        row = conn.execute(
            "SELECT scope_type FROM scopes WHERE tenant_id = ? AND scope_id = ?", (tenant_id, scope_id)
        ).fetchone()
        if row is None:
            _diff(differences, "missing_scope", scope_id=scope_id)
        elif row["scope_type"] != scope_type:
            _diff(differences, "scope_type_mismatch", scope_id=scope_id,
                  expected=scope_type, actual=row["scope_type"])

    expected_job_memory_ids = expected_ids
    total_projection_rows = 0
    for stream in plan["streams"]:
        memory_id = memory_ids[(stream["scope_id"], stream["key"])]
        if memory_id not in actual_ids:
            continue
        events = stream["events"]
        expected = stream["expected_service"]
        mem = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
        if mem is None:
            continue
        memory_checks = {
            "tenant_id": mem["tenant_id"] == tenant_id,
            "scope_id": mem["scope_id"] == stream["scope_id"],
            "key": mem["key"] == stream["key"],
            "current_revision": mem["current_revision"] == len(events),
            "current_category": mem["current_category"] == expected["category"],
            "projection_status": mem["projection_status"] == expected["projection_status"],
            "not_deleted": mem["deleted_at"] is None,
        }
        for field, ok in memory_checks.items():
            if not ok:
                _diff(differences, "memory_row_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                      memory_id=memory_id, field=field)
        revisions = conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? ORDER BY revision", (memory_id,)
        ).fetchall()
        if len(revisions) != len(events):
            _diff(differences, "revision_count_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                  memory_id=memory_id, expected=len(events), actual=len(revisions), source="database")
        for index, (row, event) in enumerate(zip(revisions, events), 1):
            checks = {
                "revision": row["revision"] == index,
                "text": row["text"] == event["text"],
                "category": row["category"] == event["category"],
                "status": row["status"] == expected["revision_statuses"][index - 1],
                "visibility": row["visibility"] == stream["visibility"],
                "event_time": row["event_time"] == event["event_time"],
                "valid_to": row["valid_to"] == event["expires_at"],
                "supersedes": (index == 1 and row["supersedes"] is None)
                or (index > 1 and row["supersedes"] == index - 1),
            }
            stored_metadata = row["legacy_metadata_json"]
            if stored_metadata:
                try:
                    actual_metadata = json.loads(stored_metadata)
                except ValueError:
                    actual_metadata = None
            else:
                actual_metadata = {}
            checks["legacy_metadata"] = actual_metadata == event.get("legacy_metadata", {})
            for field, ok in checks.items():
                if not ok:
                    _diff(differences, "revision_row_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                          memory_id=memory_id, revision=index, field=field)
            sources = conn.execute(
                "SELECT * FROM sources WHERE memory_id = ? AND revision = ? ORDER BY source_id",
                (memory_id, index),
            ).fetchall()
            if len(sources) != 1:
                _diff(differences, "source_mapping_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                      memory_id=memory_id, revision=index, actual=len(sources))
            else:
                source = sources[0]
                source_checks = {
                    "source_id": source["source_id"] == event["event_id"],
                    "source_type": source["source_type"] == "import",
                    "origin_event_id": source["origin_event_id"] == event["event_id"],
                    "content_hash": source["content_hash"] == event["content_hash"],
                    "captured_at": source["captured_at"] == event["event_time"],
                }
                for field, ok in source_checks.items():
                    if not ok:
                        _diff(differences, "source_row_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                              memory_id=memory_id, revision=index, field=field)
            projection_rows = conn.execute(
                "SELECT status FROM projection_map WHERE memory_id = ? AND revision = ?",
                (memory_id, index),
            ).fetchall()
            total_projection_rows += len(projection_rows)
            if len(projection_rows) != 1:
                _diff(differences, "projection_map_mismatch", scope_id=stream["scope_id"], key=stream["key"],
                      memory_id=memory_id, revision=index, actual=len(projection_rows))
            else:
                status = projection_rows[0]["status"]
                if stream["visibility"] == "private":
                    counts["private_projection_skipped"] += 1
                    if status not in ("skipped", "deleted"):
                        _diff(differences, "private_projection_indexable", scope_id=stream["scope_id"],
                              key=stream["key"], memory_id=memory_id, revision=index, status=status)
                elif stream["revoked"]:
                    counts["revoked_projection_deleted"] += 1
                    if status != "deleted":
                        _diff(differences, "revoked_projection_indexable", scope_id=stream["scope_id"],
                              key=stream["key"], memory_id=memory_id, revision=index, status=status)
                else:
                    if status not in ("pending", "indexed"):
                        _diff(differences, "public_projection_not_deliverable", scope_id=stream["scope_id"],
                              key=stream["key"], memory_id=memory_id, revision=index, status=status)

    counts["projection_rows"] = total_projection_rows
    jobs = conn.execute(
        "SELECT j.job_id, j.memory_id, j.operation, j.revision, j.status,"
        " m.projection_status, m.deleted_at, r.visibility, r.status AS revision_status"
        " FROM projection_jobs j"
        " LEFT JOIN memories m ON m.memory_id = j.memory_id"
        " LEFT JOIN revisions r ON r.memory_id = j.memory_id AND r.revision = j.revision"
        " WHERE m.tenant_id = ? OR m.tenant_id IS NULL",
        (tenant_id,),
    ).fetchall()
    for job in jobs:
        if job["memory_id"] not in expected_job_memory_ids:
            _diff(differences, "unexpected_projection_job", memory_id=job["memory_id"], operation=job["operation"])
            continue
        if job["operation"] == "index_revision":
            counts["index_jobs"] += 1
            if (
                job["visibility"] != "public"
                or job["projection_status"] == "revoked"
                or job["deleted_at"] is not None
                or job["revision_status"] not in ("active", "superseded")
            ):
                _diff(differences, "unauthorized_projection_job", memory_id=job["memory_id"],
                      revision=job["revision"], operation=job["operation"])
        elif job["operation"] == "delete_document":
            counts["delete_jobs"] += 1
        else:
            _diff(differences, "unknown_projection_job", memory_id=job["memory_id"], operation=job["operation"])
    return counts


def _resolve_as_of(as_of_text: str, time_intent: str, timezone_name: str | None) -> datetime:
    parsed = parse_ts(as_of_text)
    if parsed is None:
        raise MigrationError("invalid_request", "as_of must be an ISO 8601 datetime with timezone")
    try:
        tz = ZoneInfo(timezone_name) if timezone_name is not None else (parsed.tzinfo or dt_timezone.utc)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MigrationError("invalid_request", f"unknown timezone: {timezone_name}") from exc
    if time_intent == "date":
        local = parsed.astimezone(tz)
        parsed = datetime(local.year, local.month, local.day, tzinfo=tz)
    return parsed


def _expected_effective(
    plan: dict[str, Any],
    memory_ids: dict[tuple[str, str], str],
    as_of: datetime,
    time_intent: str = "instant",
) -> tuple[dict[str, dict], dict[str, dict]]:
    owner: dict[str, dict[str, Any]] = {}
    public: dict[str, dict[str, Any]] = {}
    for stream in plan["streams"]:
        if stream["final_status"] != "active":
            continue
        latest = stream["events"][-1]
        expires = latest["expires_at"]
        if expires is not None:
            parsed = parse_ts(expires)
            if parsed is not None:
                if time_intent == "date":
                    if not as_of < parsed:
                        continue
                elif as_of > parsed:
                    continue
        memory_id = memory_ids[(stream["scope_id"], stream["key"])]
        item = {
            "memory_id": memory_id,
            "key": stream["key"],
            "revision": len(stream["events"]),
            "text": latest["text"],
            "source_id": latest["event_id"],
            "valid_to": expires,
        }
        owner[memory_id] = item
        if stream["visibility"] == "public":
            public[memory_id] = item
    return owner, public


def _compare_visible(
    items: list[dict[str, Any]],
    expected: dict[str, dict[str, Any]],
    *,
    label: str,
    differences: list[dict[str, Any]],
) -> None:
    actual: dict[str, dict[str, Any]] = {}
    for item in items:
        memory_id = item.get("memory_id")
        if not isinstance(memory_id, str):
            _diff(differences, "visible_item_invalid", view=label)
            continue
        if memory_id in actual:
            _diff(differences, "duplicate_visible_item", view=label, memory_id=memory_id)
        actual[memory_id] = item
    for memory_id in sorted(set(actual) - set(expected)):
        _diff(differences, "unexpected_visible_item", view=label, memory_id=memory_id)
    for memory_id in sorted(set(expected) - set(actual)):
        _diff(differences, "missing_visible_item", view=label, memory_id=memory_id)
    for memory_id in sorted(set(actual) & set(expected)):
        item = actual[memory_id]
        wanted = expected[memory_id]
        checks = {
            "key": item.get("key") == wanted["key"],
            "revision": item.get("revision") == wanted["revision"],
            "text": item.get("text") == wanted["text"],
            "source_id": item.get("source_id") == wanted["source_id"],
            "valid_to": (
                not item.get("valid_to") if wanted["valid_to"] is None
                else item.get("valid_to") == wanted["valid_to"]
            ),
        }
        for field, ok in checks.items():
            if not ok:
                _diff(differences, "visible_item_mismatch", view=label, memory_id=memory_id, field=field)


def reconcile_snapshot(
    snapshot_dir: pathlib.Path | str,
    owner_client,
    *,
    public_client=None,
    service_db: pathlib.Path | str | None = None,
    batch_state: pathlib.Path | str | None = None,
    as_of: str | None = None,
    time_intent: str = "instant",
    timezone: str | None = None,
) -> dict[str, Any]:
    if public_client is None:
        raise MigrationError("invalid_request", "public_client is required for reconciliation")
    if service_db is None:
        raise MigrationError("invalid_request", "service_db is required for reconciliation")
    plan = build_plan(snapshot_dir)
    if time_intent not in ("instant", "date"):
        raise MigrationError("invalid_request", "time_intent must be instant or date")
    if as_of is None:
        as_of = utcnow()
    parsed_as_of = _resolve_as_of(as_of, time_intent, timezone)
    as_of_iso = as_of
    state = _load_batch_state(batch_state, plan)

    conn = None
    if service_db is not None:
        db_path = pathlib.Path(service_db)
        if not db_path.is_file():
            raise MigrationError("reconcile_failed", "governance database path is missing")
        try:
            conn = _open_readonly(db_path)
        except sqlite3.Error as exc:
            raise MigrationError("reconcile_failed", f"cannot open governance database: {exc}") from exc

    differences: list[dict[str, Any]] = []
    memory_ids: dict[tuple[str, str], str] = {}
    try:
        for stream in plan["streams"]:
            memory_id = _mapping_from_state(state, stream)
            if memory_id is None and conn is not None:
                row = conn.execute(
                    "SELECT memory_id FROM memories WHERE tenant_id = ? AND scope_id = ? AND key = ?",
                    (plan["tenant_id"], stream["scope_id"], stream["key"]),
                ).fetchone()
                memory_id = row["memory_id"] if row is not None else None
            if not isinstance(memory_id, str) or not memory_id:
                raise MigrationError(
                    "missing_mapping",
                    "cannot locate the imported memory id for reconciliation",
                    details={"scope_id": stream["scope_id"], "key": stream["key"]},
                )
            memory_ids[(stream["scope_id"], stream["key"])] = memory_id
            _reconcile_stream_api(owner_client, public_client, stream, memory_id, differences=differences)

        scopes: list[dict[str, Any]] = [
            {"tenant_id": plan["tenant_id"], "scope_id": plan["global_scope_id"], "scope_type": "global"}
        ]
        seen_scopes = {plan["global_scope_id"]}
        for project in plan["projects"]:
            if project["scope_id"] not in seen_scopes:
                scopes.append({
                    "tenant_id": plan["tenant_id"],
                    "scope_id": project["scope_id"],
                    "scope_type": "project",
                })
                seen_scopes.add(project["scope_id"])
        for stream in plan["streams"]:
            if stream["scope_id"] not in seen_scopes:
                scopes.append({
                    "tenant_id": plan["tenant_id"],
                    "scope_id": stream["scope_id"],
                    "scope_type": stream["scope_type"],
                })
                seen_scopes.add(stream["scope_id"])

        owner_items = _snapshot_all(
            owner_client, scopes, as_of_iso, time_intent=time_intent, timezone=timezone
        )
        public_items = _snapshot_all(
            public_client, scopes, as_of_iso, time_intent=time_intent, timezone=timezone
        )
        expected_owner, expected_public = _expected_effective(
            plan, memory_ids, parsed_as_of, time_intent
        )
        _compare_visible(owner_items, expected_owner, label="owner", differences=differences)
        _compare_visible(public_items, expected_public, label="public", differences=differences)

        db_audit: dict[str, Any] = {"checked": False}
        if conn is not None:
            db_audit = _audit_database(conn, plan, memory_ids, differences)
    finally:
        if conn is not None:
            conn.close()

    report = {
        "schema_version": 1,
        "generated_at": utcnow(),
        "as_of": as_of_iso,
        "time_intent": time_intent,
        "batch_id": plan["batch_id"],
        "snapshot_digest": plan["snapshot_digest"],
        "tenant_id": plan["tenant_id"],
        "ok": not differences,
        "unexplained_differences": differences,
        "difference_count": len(differences),
        "counts": {
            **plan["counts"],
            "expected_effective_owner": len(expected_owner),
            "expected_effective_public": len(expected_public),
            "observed_snapshot_owner": len(owner_items),
            "observed_snapshot_public": len(public_items),
            "projection_map_audited": db_audit.get("projection_rows", 0),
        },
        "streams": [
            {
                "scope_id": stream["scope_id"],
                "scope_type": stream["scope_type"],
                "key": stream["key"],
                "memory_id": memory_ids[(stream["scope_id"], stream["key"])],
                "revision_count": len(stream["events"]),
                "final_status": stream["final_status"],
                "visibility": stream["visibility"],
                "category": stream["category"],
                "event_ids": [event["event_id"] for event in stream["events"]],
            }
            for stream in plan["streams"]
        ],
        "duplicates": [
            {
                "event_id": item["event_id"],
                "location_count": len(item.get("locations", [])),
                "duplicate_count": len(item.get("duplicate_locations", [])),
            }
            for item in plan["duplicates"]
        ],
        "legacy_fields_preserved": {
            "manifest_records": plan["counts"].get("unique_memory_events", 0),
            "duplicate_records_listed": plan["counts"].get("duplicate_records", 0),
            "translated_to_service_fields": [
                "event_id -> source_id/origin_event_id",
                "summary -> text",
                "memory_key -> key",
                "category -> per-revision category (history exposes each revision's category)",
                "memory_status -> revision status (terminal superseded -> hidden/revoked); original value kept as legacy_status",
                "private -> visibility (privacy tightening: any private revision makes the stream private); original value kept as legacy_private",
                "ts -> event_time + source captured_at + recorded_at",
                "expires_at -> valid_to",
            ],
            "preserved_in_snapshot_and_manifest": [
                "original text", "original order/read_order", "seq", "ts", "category per event",
                "privacy per event", "memory_status per event", "files", "verified", "confidence",
                "source_session", "expires_at", "superseded_by", "scope label", "original project path",
            ],
            "preserved_in_revisions_and_history": [
                "category", "visibility", "files", "verified", "confidence", "source_session",
                "superseded_by", "legacy_status", "legacy_private", "legacy_scope_label",
                "legacy_original_project",
            ],
            "notes": [
                "every revision stores the preserved legacy metadata and the history API returns it; "
                "reconciliation verifies both API history and SQLite revision rows against the plan",
                "visibility remains tightened to private for the entire stream when any legacy event "
                "was private; legacy_private preserves each event's original privacy flag",
            ],
        },
        "db_audit": db_audit,
        "synthetic_only": True,
    }
    return report

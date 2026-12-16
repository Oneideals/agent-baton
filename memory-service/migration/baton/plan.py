"""Turn a verified legacy snapshot into a deterministic migration plan.

The plan preserves the old read order for equal timestamps (using the legacy
``ts_sort_key`` semantics: instant, raw string, then original read order), keeps
every historical revision, records duplicates separately, and fails closed on
identity/order conflicts or unsafe private -> public history transitions.
"""
from __future__ import annotations

import json
import pathlib
from collections import defaultdict
from typing import Any

from .common import MigrationError, canonical_bytes, sha256_text, sha256_value, utcnow
from .source import verify_snapshot


def _load_event_lines(snapshot_dir: pathlib.Path, manifest: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    needed: dict[str, set[int]] = defaultdict(set)
    for record in manifest["records"]:
        needed[record["source_id"]].add(int(record["line"]))
    files_by_id = {item["source_id"]: item for item in manifest["files"]}
    events: dict[tuple[str, int], dict[str, Any]] = {}
    for source_id, lines in needed.items():
        item = files_by_id.get(source_id)
        if item is None:
            raise MigrationError("snapshot_corrupt", f"manifest record references unknown source {source_id}")
        path = snapshot_dir / item["snapshot_path"]
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise MigrationError("snapshot_corrupt", f"snapshot source unreadable: {source_id}") from exc
        split = text.split("\n")
        for line_no in sorted(lines):
            if line_no < 1 or line_no > len(split):
                raise MigrationError("snapshot_corrupt", f"record line out of range: {source_id}:{line_no}")
            try:
                event = json.loads(split[line_no - 1])
            except json.JSONDecodeError as exc:
                raise MigrationError("snapshot_corrupt", f"record line is not JSON: {source_id}:{line_no}") from exc
            if not isinstance(event, dict):
                raise MigrationError("snapshot_corrupt", "record line is not a JSON object")
            events[(source_id, line_no)] = event
    return events


def build_plan(snapshot_dir: pathlib.Path | str) -> dict[str, Any]:
    snapshot_dir = pathlib.Path(snapshot_dir)
    verify_snapshot(snapshot_dir)
    manifest = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
    event_lines = _load_event_lines(snapshot_dir, manifest)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    scope_meta: dict[str, dict[str, Any]] = {}
    for record in manifest["records"]:
        event = event_lines[(record["source_id"], int(record["line"]))]
        summary = event.get("summary")
        if not isinstance(summary, str):
            raise MigrationError("snapshot_corrupt", "manifest record summary is not a string")
        if "sha256:" + sha256_text(summary) != record["summary_sha256"] or len(summary) != record["summary_length"]:
            raise MigrationError("snapshot_corrupt", "manifest summary digest mismatch", details={"event_id": record["event_id"]})
        if "sha256:" + sha256_value(event) != record["content_hash"]:
            raise MigrationError("snapshot_corrupt", "manifest content hash mismatch", details={"event_id": record["event_id"]})
        legacy_fields = {k: v for k, v in event.items() if k != "summary"}
        if canonical_bytes(legacy_fields) != canonical_bytes(record["legacy_fields"]):
            raise MigrationError("snapshot_corrupt", "manifest legacy fields mismatch", details={"event_id": record["event_id"]})
        entry = dict(record)
        entry["text"] = summary
        entry["original_private"] = bool(event.get("private", False))
        entry["original_status"] = event.get("memory_status")
        entry["original_category"] = event.get("category")
        entry["expires_at"] = event.get("expires_at")
        entry["original_verified"] = bool(event.get("verified", False))
        entry["original_files"] = list(event.get("files", []))
        entry["original_source_session"] = event.get("source_session")
        entry["original_confidence"] = event.get("confidence")
        entry["original_superseded_by"] = event.get("superseded_by")
        entry["legacy_scope_label"] = event.get("scope")
        grouped[(record["scope_id"], record["key"])].append(entry)
        scope_meta[record["scope_id"]] = {
            "scope_type": record["scope_type"],
            "scope_project": record["scope_project"],
        }

    streams: list[dict[str, Any]] = []
    for (scope_id, key) in sorted(grouped, key=lambda item: (scope_meta[item[0]]["scope_type"], item[0], item[1])):
        events = grouped[(scope_id, key)]
        events.sort(key=lambda item: (item["event_time_epoch"], item["event_time"], item["read_order"]))
        # Old idempotency: same key/scope ordered by instant, raw string, read order.
        previous_private: bool | None = None
        for event in events:
            private = bool(event["original_private"])
            if previous_private is True and private is False:
                raise MigrationError(
                    "private_public_transition",
                    "a private memory revision is followed by a public one; refusing to make old "
                    "private content visible while importing",
                    details={
                        "scope_id": scope_id,
                        "key": key,
                        "event_id": event["event_id"],
                        "previous": previous_private,
                    },
                )
            previous_private = private
        any_private = any(bool(event["original_private"]) for event in events)
        latest = events[-1]
        revoked = latest["original_status"] == "superseded"
        revision_statuses = ["superseded"] * (len(events) - 1)
        revision_statuses.append("revoked" if revoked else "active")
        stream = {
            "scope_id": scope_id,
            "scope_type": scope_meta[scope_id]["scope_type"],
            "scope_project": scope_meta[scope_id]["scope_project"],
            "key": key,
            "category": latest["original_category"],
            "visibility": "private" if any_private else "public",
            "original_privacy_mixed": any_private and any(not bool(e["original_private"]) for e in events),
            "category_changed": len({e["original_category"] for e in events}) > 1,
            "final_status": latest["original_status"],
            "revoked": revoked,
            "events": [
                {
                    "event_id": event["event_id"],
                    "content_hash": event["content_hash"],
                    "source_id": event["source_id"],
                    "file_sha256": event["file_sha256"],
                    "line": event["line"],
                    "seq": event["seq"],
                    "read_order": event["read_order"],
                    "event_time": event["event_time"],
                    "expires_at": event["expires_at"],
                    "text": event["text"],
                    "category": event["original_category"],
                    "status": event["original_status"],
                    "private": bool(event["original_private"]),
                    "verified": event["original_verified"],
                    "files": event["original_files"],
                    "source_session": event["original_source_session"],
                    "confidence": event["original_confidence"],
                    "superseded_by": event["original_superseded_by"],
                    "legacy_scope_label": event["legacy_scope_label"],
                    "original_project": event["original_project"],
                    "legacy_fields": event["legacy_fields"],
                    "legacy_metadata": {
                        "files": event["original_files"],
                        "verified": event["original_verified"],
                        "legacy_status": event["original_status"],
                        "legacy_private": event["original_private"],
                        **({"confidence": event["original_confidence"]} if event["original_confidence"] is not None else {}),
                        **({"source_session": event["original_source_session"]} if event["original_source_session"] is not None else {}),
                        **({"superseded_by": event["original_superseded_by"]} if event["original_superseded_by"] is not None else {}),
                        **({"legacy_scope_label": event["legacy_scope_label"]} if event["legacy_scope_label"] is not None else {}),
                        **({"legacy_original_project": event["original_project"]} if event["original_project"] is not None else {}),
                    },
                    "summary_sha256": event["summary_sha256"],
                }
                for event in events
            ],
            "expected_service": {
                "revision_count": len(events),
                "revision_statuses": revision_statuses,
                "projection_status": "revoked" if revoked else "active",
                "category": latest["original_category"],
                "visibility": "private" if any_private else "public",
                "final_text": latest["text"],
                "final_source_id": latest["event_id"],
                "event_times": [event["event_time"] for event in events],
                "expires_at": [event["expires_at"] for event in events],
            },
        }
        streams.append(stream)

    mapping = {}
    replacement = {}
    for stream in streams:
        for index, event in enumerate(stream["events"], 1):
            mapping[event["event_id"]] = {
                "scope_id": stream["scope_id"],
                "key": stream["key"],
                "revision": index,
            }
            replacement[event["event_id"]] = stream["key"]
    summary = {
        "schema_version": 1,
        "generated_at": utcnow(),
        "batch_id": manifest["batch_id"],
        "snapshot_digest": manifest["snapshot_digest"],
        "tenant_id": manifest["tenant_id"],
        "global_scope_id": manifest["global_scope_id"],
        "projects": manifest["projects"],
        "streams": streams,
        "duplicates": manifest["duplicates"],
        "event_revision_mapping": mapping,
        "counts": {
            **manifest.get("counts", {}),
            "streams": len(streams),
            "revisions": sum(len(stream["events"]) for stream in streams),
            "private_streams": sum(1 for stream in streams if stream["visibility"] == "private"),
            "revoked_streams": sum(1 for stream in streams if stream["revoked"]),
            "duplicate_records": sum(len(item.get("duplicate_locations", [])) for item in manifest["duplicates"]),
        },
    }
    return summary


def plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe summary without memory text (safe for logs)."""
    return {
        "schema_version": plan["schema_version"],
        "generated_at": plan["generated_at"],
        "batch_id": plan["batch_id"],
        "snapshot_digest": plan["snapshot_digest"],
        "tenant_id": plan["tenant_id"],
        "counts": plan["counts"],
        "projects": [
            {
                "host_project": item["host_project"],
                "scope_id": item["scope_id"],
                "old_projects": item["old_projects"],
                "events_present": item["events_present"],
            }
            for item in plan["projects"]
        ],
        "streams": [
            {
                "scope_id": stream["scope_id"],
                "scope_type": stream["scope_type"],
                "key": stream["key"],
                "category": stream["category"],
                "visibility": stream["visibility"],
                "final_status": stream["final_status"],
                "revoked": stream["revoked"],
                "revision_count": len(stream["events"]),
                "event_ids": [event["event_id"] for event in stream["events"]],
            }
            for stream in plan["streams"]
        ],
        "duplicates": [
            {
                "event_id": item["event_id"],
                "duplicate_count": len(item.get("duplicate_locations", [])),
                "locations": [
                    {"source_id": loc["source_id"], "line": loc["line"], "read_order": loc["read_order"]}
                    for loc in item.get("locations", [])
                ],
            }
            for item in plan["duplicates"]
        ],
    }

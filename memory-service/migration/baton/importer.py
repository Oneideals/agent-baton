"""One-time, idempotent legacy event importer over Memory API v1 (M5b).

The importer only talks to the Memory Service HTTP API as the single governance
writer.  Every mutating call uses a deterministic Idempotency-Key derived from
the snapshot batch id, operation, scope/key and event id, so an interrupted run
can be safely retried from the same frozen snapshot without adding revisions.
"""
from __future__ import annotations

import hashlib
import pathlib
import time
from typing import Any

from clients.memory_client import MemoryUnavailable

from .common import MigrationError, atomic_write_json, utcnow
from .plan import build_plan

PROCESSING = ["baton-jsonl-import-v1"]


class ImportInterrupted(MigrationError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__("import_interrupted", message, details=details)


def _idempotency_key(batch_id: str, op: str, scope_id: str, key: str, event_id: str, expected: int | None) -> str:
    material = "\x1f".join([
        batch_id, op, scope_id, key, event_id, "" if expected is None else str(expected),
    ])
    return "mig_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:40]


def _state_path(workdir: pathlib.Path) -> pathlib.Path:
    return workdir / "batch-state.json"


def _load_state(workdir: pathlib.Path, plan: dict[str, Any]) -> dict[str, Any]:
    path = _state_path(workdir)
    if not path.exists():
        return {
            "schema_version": 1,
            "batch_id": plan["batch_id"],
            "snapshot_digest": plan["snapshot_digest"],
            "tenant_id": plan["tenant_id"],
            "started_at": utcnow(),
            "updated_at": utcnow(),
            "status": "in_progress",
            "operations": {},
            "streams": {},
        }
    try:
        import json

        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MigrationError("batch_state_corrupt", f"batch state is unreadable: {exc}") from exc
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != 1
        or state.get("batch_id") != plan["batch_id"]
        or state.get("snapshot_digest") != plan["snapshot_digest"]
        or state.get("tenant_id") != plan["tenant_id"]
    ):
        raise MigrationError(
            "batch_state_mismatch",
            "workdir contains state for a different snapshot; use a separate workdir or the same frozen snapshot",
            details={"expected_batch_id": plan["batch_id"], "state_batch_id": state.get("batch_id") if isinstance(state, dict) else None},
        )
    state.setdefault("operations", {})
    state.setdefault("streams", {})
    state["updated_at"] = utcnow()
    state["status"] = "in_progress"
    return state


def _http_error(response, expected: int, op: str) -> None:
    if response.status_code == expected:
        return
    body = response.body if isinstance(response.body, dict) else {}
    code = body.get("code") or "http_error"
    message = body.get("message") or "request failed"
    if response.status_code in (401, 403):
        raise MigrationError("import_forbidden", f"{op} was forbidden: {message}",
                             details={"status_code": response.status_code, "code": code})
    if response.status_code == 409:
        raise MigrationError("import_conflict", f"{op} conflicted: {message}",
                             details={"status_code": response.status_code, "code": code})
    if response.status_code == 422:
        raise MigrationError("import_rejected", f"{op} was rejected: {message}",
                             details={"status_code": response.status_code, "code": code})
    raise MigrationError("import_http_error", f"{op} returned HTTP {response.status_code}: {message}",
                         details={"status_code": response.status_code, "code": code})


class BatchImporter:
    def __init__(self, client, plan: dict[str, Any], *, workdir: pathlib.Path | str,
                 max_operations: int | None = None) -> None:
        self.client = client
        self.plan = plan
        self.workdir = pathlib.Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.max_operations = max_operations
        self.state = _load_state(self.workdir, plan)
        self.operations_run = 0
        self.replayed = 0

    def _save(self) -> None:
        self.state["updated_at"] = utcnow()
        planned = sum(len(stream["events"]) + (1 if stream["revoked"] else 0) for stream in self.plan["streams"])
        self.state["counts"] = {
            "operations_planned": planned,
            "operations_recorded": len(self.state["operations"]),
            "streams_completed": len(self.state["streams"]),
            "streams_planned": len(self.plan["streams"]),
        }
        atomic_write_json(_state_path(self.workdir), self.state)

    def _guard_limit(self) -> None:
        if self.max_operations is not None and self.operations_run >= self.max_operations:
            self.state["status"] = "interrupted"
            self._save()
            raise ImportInterrupted(
                "import stopped at the requested operation limit",
                details={"operations_run": self.operations_run, "max_operations": self.max_operations},
            )

    def _record_operation(self, idem_key: str, record: dict[str, Any]) -> None:
        self.operations_run += 1
        if record.get("replayed"):
            self.replayed += 1
        self.state["operations"][idem_key] = record
        self._save()

    def _request(self, op: str, fn, *, expected: int):
        self._guard_limit()
        try:
            response = fn()
        except MemoryUnavailable as exc:
            self.state["status"] = "interrupted"
            self._save()
            raise MigrationError("service_unavailable", str(exc)) from exc
        _http_error(response, expected, op)
        return response

    def _create(self, stream: dict[str, Any], event: dict[str, Any]) -> tuple[str, int, bool, str]:
        key = stream["key"]
        idem_key = _idempotency_key(
            self.plan["batch_id"], "create", stream["scope_id"], key, event["event_id"], None,
        )
        payload: dict[str, Any] = {
            "scope": {
                "tenant_id": self.plan["tenant_id"],
                "scope_id": stream["scope_id"],
                "scope_type": stream["scope_type"],
            },
            "key": key,
            "category": event["category"],
            "text": event["text"],
            "legacy_metadata": event["legacy_metadata"],
            "visibility": stream["visibility"],
            "source": {
                "source_id": event["event_id"],
                "source_type": "import",
                "origin_event_id": event["event_id"],
                "content_hash": event["content_hash"],
                "captured_at": event["event_time"],
                "processing": list(PROCESSING),
            },
            "event_time": event["event_time"],
        }
        if event["expires_at"] is not None:
            payload["expires_at"] = event["expires_at"]
        response = self._request(
            "create memory", lambda: self.client.create_memory(payload, idempotency_key=idem_key),
            expected=201,
        )
        body = response.body
        memory_id = body.get("memory_id")
        revision = body.get("revision")
        if not isinstance(memory_id, str) or not memory_id or revision != 1:
            raise MigrationError("invalid_response", "create returned an unexpected receipt")
        replayed = bool(getattr(response, "replayed", False))
        self._record_operation(idem_key, {
            "op": "create",
            "scope_id": stream["scope_id"],
            "key": key,
            "event_id": event["event_id"],
            "memory_id": memory_id,
            "revision": 1,
            "status_code": response.status_code,
            "replayed": replayed,
            "receipt": body.get("receipt"),
        })
        return memory_id, 1, replayed, idem_key

    def _revise(self, stream: dict[str, Any], event: dict[str, Any], memory_id: str, index: int) -> tuple[int, bool]:
        key = stream["key"]
        idem_key = _idempotency_key(
            self.plan["batch_id"], "revise", stream["scope_id"], key, event["event_id"], index,
        )
        payload: dict[str, Any] = {
            "expected_revision": index - 1,
            "text": event["text"],
            "reason": f"legacy import event {event['event_id']}"[:500],
            "category": event["category"],
            "legacy_metadata": event["legacy_metadata"],
            "occurred_start": event["event_time"],
            "source": {
                "source_id": event["event_id"],
                "source_type": "import",
                "origin_event_id": event["event_id"],
                "content_hash": event["content_hash"],
                "captured_at": event["event_time"],
                "processing": list(PROCESSING),
            },
        }
        if event["expires_at"] is not None:
            payload["valid_to"] = event["expires_at"]
        response = self._request(
            "revise memory", lambda: self.client.revise_memory(memory_id, payload, idempotency_key=idem_key),
            expected=201,
        )
        body = response.body
        revision = body.get("revision")
        if body.get("memory_id") != memory_id or revision != index:
            raise MigrationError("invalid_response", "revise returned an unexpected receipt")
        replayed = bool(getattr(response, "replayed", False))
        self._record_operation(idem_key, {
            "op": "revise",
            "scope_id": stream["scope_id"],
            "key": key,
            "event_id": event["event_id"],
            "memory_id": memory_id,
            "expected_revision": index - 1,
            "revision": index,
            "status_code": response.status_code,
            "replayed": replayed,
            "receipt": body.get("receipt"),
        })
        return index, replayed

    def _revoke(self, stream: dict[str, Any], event: dict[str, Any], memory_id: str, revision: int) -> bool:
        key = stream["key"]
        idem_key = _idempotency_key(
            self.plan["batch_id"], "revoke", stream["scope_id"], key, event["event_id"], revision,
        )
        payload = {"expected_revision": revision, "reason": "legacy memory_status=superseded"}
        response = self._request(
            "revoke memory", lambda: self.client.revoke_memory(memory_id, payload, idempotency_key=idem_key),
            expected=200,
        )
        body = response.body
        if body.get("memory_id") != memory_id or body.get("revision") != revision or body.get("revoked") is not True:
            raise MigrationError("invalid_response", "revoke returned an unexpected receipt")
        replayed = bool(getattr(response, "replayed", False))
        self._record_operation(idem_key, {
            "op": "revoke",
            "scope_id": stream["scope_id"],
            "key": key,
            "event_id": event["event_id"],
            "memory_id": memory_id,
            "revision": revision,
            "status_code": response.status_code,
            "replayed": replayed,
            "receipt": body.get("receipt"),
        })
        return replayed

    def _verify_stream(self, stream: dict[str, Any], memory_id: str) -> None:
        try:
            response = self.client.history(memory_id)
        except MemoryUnavailable as exc:
            raise MigrationError("service_unavailable", str(exc)) from exc
        if response.status_code != 200:
            raise MigrationError(
                "import_verification_failed",
                "history read failed after import",
                details={"memory_id": memory_id, "status_code": response.status_code,
                         "code": (response.body or {}).get("code")},
            )
        revisions = (response.body or {}).get("revisions")
        expected = stream["expected_service"]
        events = stream["events"]
        if not isinstance(revisions, list) or len(revisions) != len(events):
            raise MigrationError(
                "import_verification_failed",
                "service revision count does not match the legacy event count",
                details={"memory_id": memory_id, "expected": len(events),
                         "actual": len(revisions) if isinstance(revisions, list) else None},
            )
        for offset, (item, event) in enumerate(zip(revisions, events), 1):
            checks = [
                item.get("revision") == offset,
                item.get("status") == expected["revision_statuses"][offset - 1],
                item.get("source_id") == event["event_id"],
                item.get("text") == event["text"],
                item.get("occurred_start") == event["event_time"],
            ]
            if offset > 1:
                checks.append(item.get("supersedes") == offset - 1)
            if event["expires_at"] is None:
                checks.append(not item.get("valid_to"))
            else:
                checks.append(item.get("valid_to") == event["expires_at"])
            checks.append(item.get("category") == event["category"])
            checks.append(item.get("visibility") == expected["visibility"])
            metadata = event.get("legacy_metadata", {})
            for field in (
                "files", "verified", "confidence", "source_session", "superseded_by",
                "legacy_status", "legacy_private", "legacy_scope_label",
                "legacy_original_project",
            ):
                checks.append(item.get(field) == metadata.get(field))
            if not all(checks):
                raise MigrationError(
                    "import_verification_failed",
                    "service history does not match the migration plan",
                    details={
                        "memory_id": memory_id,
                        "revision": offset,
                        "expected_status": expected["revision_statuses"][offset - 1],
                        "actual_status": item.get("status"),
                        "source_matches": item.get("source_id") == event["event_id"],
                        "text_matches": item.get("text") == event["text"],
                    },
                )

    def run(self) -> dict[str, Any]:
        run_replayed = 0
        for stream in self.plan["streams"]:
            events = stream["events"]
            first = events[0]
            memory_id, revision, replayed, _ = self._create(stream, first)
            if replayed:
                run_replayed += 1
            for index, event in enumerate(events[1:], 2):
                revision, replayed = self._revise(stream, event, memory_id, index)
                if replayed:
                    run_replayed += 1
            if stream["revoked"]:
                replayed = self._revoke(stream, events[-1], memory_id, revision)
                if replayed:
                    run_replayed += 1
            self._verify_stream(stream, memory_id)
            self.state["streams"][f"{stream['scope_type']}:{stream['scope_id']}:{stream['key']}"] = {
                "scope_id": stream["scope_id"],
                "key": stream["key"],
                "memory_id": memory_id,
                "revision_count": revision,
                "event_revision_map": [
                    {"event_id": event["event_id"], "revision": index}
                    for index, event in enumerate(events, 1)
                ],
                "final_service_status": "revoked" if stream["revoked"] else "active",
            }
            self._save()
        self.state["status"] = "complete"
        self.state["completed_at"] = utcnow()
        self._save()
        return {
            "ok": True,
            "batch_id": self.plan["batch_id"],
            "snapshot_digest": self.plan["snapshot_digest"],
            "tenant_id": self.plan["tenant_id"],
            "operations_run": self.operations_run,
            "replayed_in_run": run_replayed,
            "streams": len(self.plan["streams"]),
            "revisions": sum(len(stream["events"]) for stream in self.plan["streams"]),
            "duplicates_listed": self.plan["counts"].get("duplicate_records", 0),
            "state_path": str(_state_path(self.workdir)),
            "event_revision_map": self.plan["event_revision_mapping"],
            "counts": self.state.get("counts", {}),
        }


def import_snapshot(
    snapshot_dir: pathlib.Path | str,
    client,
    *,
    workdir: pathlib.Path | str,
    max_operations: int | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    plan = build_plan(snapshot_dir)
    importer = BatchImporter(client, plan, workdir=workdir, max_operations=max_operations)
    result = importer.run()
    result["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return result

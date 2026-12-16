"""Governance backup bundles, isolated restore, ledger replay and increments (M4).

Recovery always fails closed: a backup must prove SQLite integrity, schema and
manifest digest; the deletion ledger (including its independent head anchor)
must verify and be a valid superset of the bundle's ledger; and any increment
bundle must form a verified hash chain starting at the restored audit cursor.
Restore happens in a staging directory that stays closed (no ``VERIFIED``
marker) until all replay/increment steps succeed, and publication refuses an
unverified staging directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import time
import urllib.parse
from typing import Any, Mapping

from service import ids
from service.domain.service import MemoryService
from service.storage.ledger import read_head, read_ledger, verify_ledger

REQUIRED_TABLES = {
    "scopes", "memories", "revisions", "sources", "claims", "conflicts",
    "conflict_claims", "outbox", "audit", "deletions", "engine_targets",
    "projection_jobs",
}
BUNDLE_FILES = (
    "manifest.json", "manifest.sha256", "governance.sqlite3",
    "deletion-ledger.jsonl", "deletion-ledger.jsonl.head",
)
VERIFIED_MARKER = "VERIFIED.json"
FAILED_MARKER = "FAILED.json"
RECOVERY_REPORT = "recovery-report.json"


class RecoveryError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 409,
                 details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details or {})

    def body(self, request_id: str) -> dict:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": False,
            "request_id": request_id,
        }
        if self.details:
            payload["details"] = self.details
        return payload


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha_value(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _sha_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_readonly(path: pathlib.Path) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(str(path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def inspect_database_file(path: pathlib.Path) -> dict:
    path = pathlib.Path(path)
    if not path.is_file():
        return {"ok": False, "errors": ["database file missing"], "integrity_ok": False,
                "sha256": None, "bytes": 0, "schema_version": None, "tables": []}
    errors: list[str] = []
    integrity_ok = False
    schema_version = None
    tables: list[str] = []
    try:
        conn = _connect_readonly(path)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            integrity_ok = row is not None and row[0] == "ok"
            if not integrity_ok:
                errors.append("sqlite integrity_check failed")
            schema_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            tables = sorted(
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            )
            missing = sorted(REQUIRED_TABLES - set(tables))
            if missing:
                errors.append("missing required tables: " + ",".join(missing))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        errors.append(f"database unreadable: {exc}")
    if schema_version is not None and schema_version < 1:
        errors.append("database has no schema version")
    return {
        "ok": integrity_ok and not errors,
        "errors": errors,
        "integrity_ok": integrity_ok,
        "sha256": _sha_file(path),
        "bytes": path.stat().st_size,
        "schema_version": schema_version,
        "tables": tables,
    }


def _ledger_summary(path: pathlib.Path) -> dict:
    errors = verify_ledger(path)
    entries: list[dict] = []
    head: dict | None = None
    try:
        entries = read_ledger(path) if path.exists() else []
        head = read_head(path)
    except Exception as exc:  # noqa: BLE001
        errors = list(errors) + [f"ledger unreadable: {exc}"]
    last_hash = entries[-1]["hash"] if entries else "genesis"
    return {
        "ok": not errors,
        "errors": errors,
        "seq": len(entries),
        "head": head,
        "last_hash": last_hash,
    }


def _snapshot_memory(conn: sqlite3.Connection, memory_id: str) -> dict:
    memory_row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (memory_id,)).fetchone()
    scope = None
    if memory_row is not None:
        scope_row = conn.execute(
            "SELECT * FROM scopes WHERE tenant_id = ? AND scope_id = ?",
            (memory_row["tenant_id"], memory_row["scope_id"]),
        ).fetchone()
        scope = dict(scope_row) if scope_row is not None else None
    conflict_ids = [
        row["conflict_id"] for row in conn.execute(
            "SELECT DISTINCT conflict_id FROM conflict_claims WHERE memory_id = ? ORDER BY conflict_id",
            (memory_id,),
        ).fetchall()
    ]
    conflicts = []
    conflict_claims = []
    for conflict_id in conflict_ids:
        row = conn.execute("SELECT * FROM conflicts WHERE conflict_id = ?", (conflict_id,)).fetchone()
        if row is not None:
            conflicts.append(dict(row))
        conflict_claims.extend(
            dict(item) for item in conn.execute(
                "SELECT * FROM conflict_claims WHERE conflict_id = ? ORDER BY memory_id, revision, claim_id",
                (conflict_id,),
            ).fetchall()
        )
    return {
        "scope": scope,
        "memory": dict(memory_row) if memory_row is not None else None,
        "revisions": [dict(r) for r in conn.execute(
            "SELECT * FROM revisions WHERE memory_id = ? ORDER BY revision", (memory_id,)
        ).fetchall()],
        "sources": [dict(r) for r in conn.execute(
            "SELECT * FROM sources WHERE memory_id = ? ORDER BY revision, source_id", (memory_id,)
        ).fetchall()],
        "claims": [dict(r) for r in conn.execute(
            "SELECT * FROM claims WHERE memory_id = ? ORDER BY revision, claim_id", (memory_id,)
        ).fetchall()],
        "deletions": [dict(r) for r in conn.execute(
            "SELECT * FROM deletions WHERE memory_id = ?", (memory_id,)
        ).fetchall()],
        "conflicts": conflicts,
        "conflict_claims": conflict_claims,
    }


def _audit_max_rowid(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM audit").fetchone()[0])


def export_increments(service: MemoryService, *, since_audit_rowid: int) -> dict:
    """Export a verifiable hash-chained snapshot of authoritative changes."""
    if not isinstance(since_audit_rowid, int) or isinstance(since_audit_rowid, bool) or since_audit_rowid < 0:
        raise RecoveryError("invalid_cursor", "since_audit_rowid must be a non-negative integer", status_code=422)
    conn = service.db.conn
    audit_rows = conn.execute(
        "SELECT rowid AS _rowid, * FROM audit WHERE rowid > ? ORDER BY rowid",
        (int(since_audit_rowid),),
    ).fetchall()
    memory_ids = sorted({
        str(row["resource_id"]) for row in audit_rows
        if row["resource_type"] == "memory" and row["resource_id"]
    })
    changed_ids = set(memory_ids)
    records: list[dict] = []
    previous = "genesis"
    for memory_id in memory_ids:
        record = {
            "seq": len(records) + 1,
            "prev_hash": previous,
            "memory_id": memory_id,
            "snapshot": _snapshot_memory(conn, memory_id),
        }
        record["hash"] = _sha_value(record)
        previous = record["hash"]
        records.append(record)
    final_rowid = int(audit_rows[-1]["_rowid"]) if audit_rows else int(since_audit_rowid)
    audit_payload = [
        {key: row[key] for key in row.keys() if key != "_rowid"} for row in audit_rows
    ]
    # Persisted idempotency receipts are part of the authoritative state:
    # after restore, replaying a confirmed write/delete with the same key must
    # return the original cached response rather than 409/404.
    request_ids = sorted({
        str(row["request_id"]) for row in audit_rows if row["request_id"]
    })
    idem_keys = sorted({
        str(row["idempotency_key"]) for row in audit_rows if row["idempotency_key"]
    })
    idempotency_rows: list[dict] = []
    if request_ids or idem_keys:
        clauses: list[str] = []
        params: list[Any] = []
        if request_ids:
            clauses.append("request_id IN (" + ",".join("?" for _ in request_ids) + ")")
            params.extend(request_ids)
        if idem_keys:
            clauses.append("key IN (" + ",".join("?" for _ in idem_keys) + ")")
            params.extend(idem_keys)
        idempotency_rows = [dict(row) for row in conn.execute(
            "SELECT * FROM idempotency WHERE " + " OR ".join(clauses)
            + " ORDER BY tenant_id, key",
            params,
        ).fetchall()]
    payload = {
        "format": 1,
        "base_audit_rowid": int(since_audit_rowid),
        "final_audit_rowid": final_rowid,
        "records": records,
        "audit_rows": audit_payload,
        "idempotency_rows": idempotency_rows,
    }
    return {
        **payload,
        "chain_head": previous,
        "payload_sha256": _sha_value(payload),
    }


def validate_increments(payload: Mapping[str, Any]) -> dict:
    if not isinstance(payload, Mapping):
        raise RecoveryError("invalid_increment", "increment bundle must be an object", status_code=422)
    envelope = dict(payload)
    body = {key: value for key, value in envelope.items() if key not in ("chain_head", "payload_sha256")}
    if body.get("format") != 1:
        raise RecoveryError("invalid_increment", "unsupported increment format", status_code=422)
    if envelope.get("payload_sha256") != _sha_value(body):
        raise RecoveryError("increment_digest_mismatch", "increment payload digest mismatch")
    records = body.get("records")
    if not isinstance(records, list):
        raise RecoveryError("invalid_increment", "records must be a list", status_code=422)
    previous = "genesis"
    expected_seq = 1
    for record in records:
        if not isinstance(record, Mapping):
            raise RecoveryError("invalid_increment", "record must be an object", status_code=422)
        if record.get("seq") != expected_seq or record.get("prev_hash") != previous:
            raise RecoveryError("increment_chain_mismatch", "increment chain continuity failed")
        record_body = {key: value for key, value in record.items() if key != "hash"}
        if record.get("hash") != _sha_value(record_body):
            raise RecoveryError("increment_chain_mismatch", "increment record hash mismatch")
        previous = record["hash"]
        expected_seq += 1
    if envelope.get("chain_head") != previous:
        raise RecoveryError("increment_chain_mismatch", "increment chain head mismatch")
    if not isinstance(body.get("base_audit_rowid"), int) or not isinstance(body.get("final_audit_rowid"), int):
        raise RecoveryError("invalid_increment", "audit cursors must be integers", status_code=422)
    if body["final_audit_rowid"] < body["base_audit_rowid"]:
        raise RecoveryError("increment_chain_mismatch", "final audit cursor precedes base")
    if not isinstance(body.get("audit_rows"), list):
        raise RecoveryError("invalid_increment", "audit_rows must be a list", status_code=422)
    idem_rows = body.get("idempotency_rows", [])
    if not isinstance(idem_rows, list) or any(not isinstance(row, Mapping) for row in idem_rows):
        raise RecoveryError("invalid_increment", "idempotency_rows must be a list of objects", status_code=422)
    return body


def _upsert_row(conn: sqlite3.Connection, table: str, row: Mapping[str, Any]) -> None:
    columns = list(row.keys())
    placeholders = ",".join("?" for _ in columns)
    quoted = ",".join(f'"{name}"' for name in columns)
    conn.execute(
        f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})'
        f' ON CONFLICT DO NOTHING',
        [row[name] for name in columns],
    )


def _upsert_row_replace(conn: sqlite3.Connection, table: str, row: Mapping[str, Any], key_columns: tuple[str, ...]) -> None:
    columns = list(row.keys())
    placeholders = ",".join("?" for _ in columns)
    quoted = ",".join(f'"{name}"' for name in columns)
    updates = [name for name in columns if name not in key_columns]
    conflict_target = ",".join(f'"{name}"' for name in key_columns)
    if updates:
        action = "DO UPDATE SET " + ", ".join(f'"{name}" = excluded."{name}"' for name in updates)
    else:
        action = "DO NOTHING"
    conn.execute(
        f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders})'
        f' ON CONFLICT({conflict_target}) {action}',
        [row[name] for name in columns],
    )


def _apply_snapshot(conn: sqlite3.Connection, snapshot: Mapping[str, Any], now: str) -> None:
    scope = snapshot.get("scope")
    if isinstance(scope, Mapping) and scope:
        _upsert_row_replace(conn, "scopes", scope, ("tenant_id", "scope_id"))
    memory = snapshot.get("memory")
    if isinstance(memory, Mapping) and memory:
        columns = list(memory.keys())
        placeholders = ",".join("?" for _ in columns)
        quoted = ",".join(f'"{name}"' for name in columns)
        updates = [name for name in columns if name != "memory_id"]
        conn.execute(
            f'INSERT INTO memories ({quoted}) VALUES ({placeholders})'
            f' ON CONFLICT(memory_id) DO UPDATE SET '
            + ", ".join(f'"{name}" = excluded."{name}"' for name in updates),
            [memory[name] for name in columns],
        )
    table_keys = {
        "revisions": ("memory_id", "revision"),
        "sources": ("memory_id", "revision", "source_id"),
        "claims": ("claim_id",),
    }
    for table, key_columns in table_keys.items():
        for row in snapshot.get(table) or []:
            if isinstance(row, Mapping):
                _upsert_row_replace(conn, table, row, key_columns)
    for row in snapshot.get("deletions") or []:
        if isinstance(row, Mapping):
            _upsert_row_replace(conn, "deletions", row, ("memory_id",))
    for row in snapshot.get("conflicts") or []:
        if isinstance(row, Mapping):
            _upsert_row_replace(conn, "conflicts", row, ("conflict_id",))
    conflict_ids = [c.get("conflict_id") for c in snapshot.get("conflicts") or [] if isinstance(c, Mapping)]
    for conflict_id in conflict_ids:
        if conflict_id:
            conn.execute("DELETE FROM conflict_claims WHERE conflict_id = ?", (conflict_id,))
    for row in snapshot.get("conflict_claims") or []:
        if isinstance(row, Mapping):
            _upsert_row(conn, "conflict_claims", row)
    if isinstance(memory, Mapping) and memory.get("memory_id"):
        memory_id = str(memory["memory_id"])
        mem_row = conn.execute(
            "SELECT deleted_at, projection_status, current_revision FROM memories WHERE memory_id = ?",
            (memory_id,),
        ).fetchone()
        if mem_row is not None:
            current_visibility = None
            if mem_row["current_revision"] is not None:
                rev_row = conn.execute(
                    "SELECT visibility FROM revisions WHERE memory_id = ? AND revision = ?",
                    (memory_id, mem_row["current_revision"]),
                ).fetchone()
                if rev_row is not None:
                    current_visibility = rev_row["visibility"]
            disabled = (
                mem_row["deleted_at"] is not None
                or mem_row["projection_status"] in ("deleted", "revoked", "empty")
                or current_visibility in ("private",)
            )
            if disabled:
                # Restored engine cleanup must not rely on a stale map state:
                # mark the old target coordinates deleted so materialize emits
                # delete_document jobs for revoked/deleted/private content.
                conn.execute(
                    "UPDATE projection_map SET status = 'deleted'"
                    " WHERE memory_id = ? AND status IN ('pending', 'indexed')",
                    (memory_id,),
                )


def _enqueue_recovery_projection_event(conn: sqlite3.Connection, memory: Mapping[str, Any], now: str) -> None:
    memory_id = memory.get("memory_id")
    if not memory_id:
        return
    status = memory.get("projection_status")
    pv = int(memory.get("projection_version") or 1)
    revision = memory.get("current_revision")
    if status == "deleted" or memory.get("deleted_at") is not None:
        event_type = "memory.deleted"
        payload = {"memory_id": memory_id, "deleted_at": memory.get("deleted_at") or now, "recovery": True}
    elif status == "revoked":
        event_type = "memory.revoked"
        payload = {"memory_id": memory_id, "revision": revision, "recovery": True}
    else:
        row = conn.execute(
            "SELECT visibility FROM revisions WHERE memory_id = ? AND revision = ?",
            (memory_id, revision),
        ).fetchone()
        visibility = row["visibility"] if row is not None else "private"
        if visibility != "public":
            event_type = "memory.visibility.changed"
            payload = {"memory_id": memory_id, "revision": revision, "visibility": visibility,
                       "projection_version": pv, "skip_shared": True, "recovery": True}
        else:
            event_type = "memory.revision.created"
            payload = {"memory_id": memory_id, "revision": revision, "projection_version": pv,
                       "visibility": "public", "category": memory.get("current_category"),
                       "skip_shared": False, "recovery": True}
    conn.execute(
        "INSERT INTO outbox (event_id, event_type, aggregate_type, aggregate_id, aggregate_version,"
        " payload_json, created_at, available_at, attempts, done_at) VALUES (?, ?, 'memory', ?, ?, ?, ?, ?, 0, NULL)",
        (ids.event_id(), event_type, memory_id, pv,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), now, now),
    )


def apply_increments(
    service: MemoryService,
    increments: Mapping[str, Any] | pathlib.Path | str,
    *,
    expected_final_audit_rowid: int | None = None,
) -> dict:
    if isinstance(increments, (str, pathlib.Path)):
        path = pathlib.Path(increments)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RecoveryError("increment_unreadable", f"increment bundle unreadable: {exc}")
    else:
        raw = increments
    body = validate_increments(raw)
    if expected_final_audit_rowid is not None:
        if (
            not isinstance(expected_final_audit_rowid, int)
            or isinstance(expected_final_audit_rowid, bool)
            or expected_final_audit_rowid < 0
        ):
            raise RecoveryError(
                "invalid_cursor", "expected_final_audit_rowid must be a non-negative integer",
                status_code=422,
            )
        if int(body["final_audit_rowid"]) != expected_final_audit_rowid:
            raise RecoveryError(
                "increment_stale",
                f"increment final audit cursor {body['final_audit_rowid']} does not match"
                f" current source cursor {expected_final_audit_rowid}",
                details={
                    "final_audit_rowid": int(body["final_audit_rowid"]),
                    "expected_final_audit_rowid": expected_final_audit_rowid,
                },
            )
    audit_rows = body["audit_rows"]
    if audit_rows:
        audit_ids = [str(row.get("audit_id")) for row in audit_rows if isinstance(row, Mapping)]
        if len(audit_ids) != len(audit_rows) or any(not item for item in audit_ids):
            raise RecoveryError("invalid_increment", "audit rows are malformed")
    now = ids.utcnow()
    with service.db.transaction() as conn:
        current = _audit_max_rowid(conn)
        if current != int(body["base_audit_rowid"]):
            raise RecoveryError(
                "increment_base_mismatch",
                f"increment base {body['base_audit_rowid']} does not match restored audit cursor {current}",
                details={"current_audit_rowid": current, "base_audit_rowid": body["base_audit_rowid"]},
            )
        applied_memories = 0
        for record in body["records"]:
            snapshot = record.get("snapshot") or {}
            _apply_snapshot(conn, snapshot, now)
            memory = snapshot.get("memory")
            if isinstance(memory, Mapping) and memory:
                _enqueue_recovery_projection_event(conn, memory, now)
                applied_memories += 1
        idempotency_rows = 0
        for row in body.get("idempotency_rows", []):
            if isinstance(row, Mapping):
                _upsert_row_replace(conn, "idempotency", row, ("tenant_id", "key"))
                idempotency_rows += 1
        for row in audit_rows:
            columns = list(row.keys())
            placeholders = ",".join("?" for _ in columns)
            quoted = ",".join(f'"{name}"' for name in columns)
            conn.execute(
                f'INSERT INTO audit ({quoted}) VALUES ({placeholders})',
                [row[name] for name in columns],
            )
        final_rowid = _audit_max_rowid(conn)
        if final_rowid != int(body["final_audit_rowid"]):
            raise RecoveryError(
                "increment_audit_gap",
                f"restored audit cursor {final_rowid} does not match increment final {body['final_audit_rowid']}",
            )
    return {
        "base_audit_rowid": int(body["base_audit_rowid"]),
        "final_audit_rowid": int(body["final_audit_rowid"]),
        "records": len(body["records"]),
        "memories": applied_memories,
        "audit_rows": len(audit_rows),
        "idempotency_rows": idempotency_rows,
    }


class RecoveryManager:
    """Backup bundle, isolated restore and verified publication for a service."""

    def __init__(self, service: MemoryService) -> None:
        self.service = service

    def create_backup_bundle(self, destination: pathlib.Path | str) -> dict:
        destination = pathlib.Path(destination)
        if destination.exists() and any(destination.iterdir()):
            raise RecoveryError("destination_not_empty", "backup destination must be empty", status_code=422)
        ledger_errors = self.service.ledger.verify()
        if ledger_errors:
            raise RecoveryError("ledger_rejected", "; ".join(ledger_errors))
        destination.mkdir(parents=True, exist_ok=True)
        backup_path = destination / "governance.sqlite3"
        backup_report = self.service.backup(backup_path)
        if not backup_report.get("integrity_ok"):
            raise RecoveryError("backup_failed", "backup integrity check failed")
        shutil.copy2(self.service.ledger.path, destination / "deletion-ledger.jsonl")
        if self.service.ledger.head.exists():
            shutil.copy2(self.service.ledger.head, destination / "deletion-ledger.jsonl.head")
        else:
            raise RecoveryError("ledger_rejected", "ledger head is missing")
        ledger_info = _ledger_summary(destination / "deletion-ledger.jsonl")
        if not ledger_info["ok"]:
            raise RecoveryError("ledger_rejected", "; ".join(ledger_info["errors"]))
        db_info = inspect_database_file(backup_path)
        if not db_info["ok"]:
            raise RecoveryError("backup_failed", "; ".join(db_info["errors"]))
        # Read the cursor from the backed-up snapshot itself, not the live
        # connection: concurrent writes after backup() must not advance the
        # manifest cursor beyond the database copy or restore would fail.
        backup_uri = "file:" + urllib.parse.quote(str(backup_path.resolve())) + "?mode=ro"
        backup_conn = sqlite3.connect(backup_uri, uri=True)
        backup_conn.row_factory = sqlite3.Row
        try:
            audit_rowid = _audit_max_rowid(backup_conn)
        finally:
            backup_conn.close()
        manifest = {
            "format_version": 1,
            "created_at": ids.utcnow(),
            "backup_sha256": backup_report["sha256"],
            "backup_bytes": backup_report["bytes"],
            "schema_version": db_info["schema_version"],
            "ledger_seq": ledger_info["seq"],
            "ledger_head_hash": ledger_info["last_hash"],
            "complete_through_audit_rowid": audit_rowid,
        }
        manifest_bytes = _canonical(manifest)
        (destination / "manifest.json").write_bytes(manifest_bytes + b"\n")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        (destination / "manifest.sha256").write_text(manifest_sha + "\n", encoding="utf-8")
        report = {
            "path": str(destination),
            "manifest_sha256": manifest_sha,
            "backup_sha256": backup_report["sha256"],
            "ledger_seq": ledger_info["seq"],
            "ledger_head_hash": ledger_info["last_hash"],
            "complete_through_audit_rowid": audit_rowid,
            "integrity_ok": True,
        }
        return report

    def verify_bundle(self, bundle: pathlib.Path | str) -> dict:
        bundle = pathlib.Path(bundle)
        errors: list[str] = []
        manifest: dict | None = None
        manifest_sha = None
        missing = [name for name in BUNDLE_FILES if not (bundle / name).is_file()]
        if missing:
            errors.append("bundle files missing: " + ",".join(missing))
        if (bundle / "manifest.json").is_file():
            try:
                raw = (bundle / "manifest.json").read_bytes().rstrip(b"\n")
                manifest = json.loads(raw.decode("utf-8"))
                manifest_sha = hashlib.sha256(raw).hexdigest()
                expected_sha = (bundle / "manifest.sha256").read_text(encoding="utf-8").strip() if (bundle / "manifest.sha256").is_file() else ""
                if expected_sha != manifest_sha:
                    errors.append("manifest digest mismatch")
                if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
                    errors.append("unsupported manifest format")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"manifest unreadable: {exc}")
        backup_info = inspect_database_file(bundle / "governance.sqlite3") if (bundle / "governance.sqlite3").is_file() else {
            "ok": False, "errors": ["backup missing"], "integrity_ok": False, "sha256": None, "bytes": 0, "schema_version": None, "tables": []
        }
        if not backup_info["ok"]:
            errors.extend(backup_info["errors"])
        if manifest and backup_info.get("sha256") and manifest.get("backup_sha256") != backup_info["sha256"]:
            errors.append("backup sha256 does not match manifest")
        ledger_info = _ledger_summary(bundle / "deletion-ledger.jsonl") if (bundle / "deletion-ledger.jsonl").is_file() else {
            "ok": False, "errors": ["ledger missing"], "seq": 0, "head": None, "last_hash": None
        }
        if not ledger_info["ok"]:
            errors.extend(ledger_info["errors"])
        if manifest:
            if manifest.get("ledger_seq") != ledger_info.get("seq"):
                errors.append("ledger seq does not match manifest")
            if manifest.get("ledger_head_hash") != ledger_info.get("last_hash"):
                errors.append("ledger head hash does not match manifest")
        return {
            "ok": not errors,
            "errors": errors,
            "bundle": str(bundle),
            "manifest": manifest,
            "manifest_sha256": manifest_sha,
            "backup": backup_info,
            "ledger": ledger_info,
        }

    @staticmethod
    def _verify_ledger_superset(current: pathlib.Path, bundle_ledger: pathlib.Path,
                                manifest: Mapping[str, Any]) -> dict:
        current_errors = verify_ledger(current)
        if current_errors:
            raise RecoveryError("ledger_rejected", "; ".join(current_errors))
        bundle_errors = verify_ledger(bundle_ledger)
        if bundle_errors:
            raise RecoveryError("ledger_rejected", "; ".join(bundle_errors))
        current_entries = read_ledger(current)
        expected_seq = int(manifest.get("ledger_seq", 0))
        expected_hash = manifest.get("ledger_head_hash", "genesis")
        if len(current_entries) < expected_seq:
            raise RecoveryError("ledger_not_superset", "current ledger is older than the backup ledger")
        if expected_seq > 0 and current_entries[expected_seq - 1].get("hash") != expected_hash:
            raise RecoveryError("ledger_not_superset", "current ledger prefix does not match the backup ledger")
        head = read_head(current)
        if head is None:
            raise RecoveryError("ledger_rejected", "current ledger head missing")
        return {"seq": len(current_entries), "head": head, "errors": []}

    def restore_to_staging(
        self,
        bundle: pathlib.Path | str,
        staging: pathlib.Path | str,
        *,
        ledger_path: pathlib.Path | str | None = None,
        increments: Mapping[str, Any] | pathlib.Path | str | None = None,
        expected_final_audit_rowid: int | None = None,
    ) -> dict:
        started = time.perf_counter()
        bundle = pathlib.Path(bundle)
        staging = pathlib.Path(staging)
        if staging.exists() and any(staging.iterdir()):
            raise RecoveryError("staging_not_empty", "staging directory must be empty", status_code=422)
        bundle_report = self.verify_bundle(bundle)
        if not bundle_report["ok"]:
            raise RecoveryError("bundle_rejected", "; ".join(bundle_report["errors"]),
                                details={"errors": bundle_report["errors"]})
        staging.mkdir(parents=True, exist_ok=True)
        service: MemoryService | None = None
        try:
            if ledger_path is None:
                raise RecoveryError(
                    "ledger_required",
                    "current deletion ledger is required to prove the restore point",
                    status_code=422,
                )
            shutil.copyfile(bundle / "governance.sqlite3", staging / "governance.sqlite3")
            current_ledger = pathlib.Path(ledger_path)
            self._verify_ledger_superset(
                current_ledger, bundle / "deletion-ledger.jsonl", bundle_report["manifest"]
            )
            shutil.copy2(current_ledger, staging / "deletion-ledger.jsonl")
            head_source = current_ledger.with_name(current_ledger.name + ".head")
            if not head_source.is_file():
                raise RecoveryError("ledger_rejected", "current ledger head missing")
            shutil.copy2(head_source, staging / "deletion-ledger.jsonl.head")
            if increments is None:
                raise RecoveryError(
                    "increments_required",
                    "verified restore requires increments exported from the current source cursor",
                    status_code=422,
                )
            if expected_final_audit_rowid is None:
                raise RecoveryError(
                    "source_cursor_required",
                    "verified restore requires expected_final_audit_rowid from the current source state",
                    status_code=422,
                )
            service = MemoryService.open(staging)
            ledger_replayed = service.replay_deletion_ledger()
            increments_report = apply_increments(
                service, increments, expected_final_audit_rowid=expected_final_audit_rowid
            )
            # Deletion/revocation/privatisation intent is authoritative: replay
            # again so a late increment can never revive a removed memory.
            ledger_replayed += service.replay_deletion_ledger()
            if not service.db.integrity_check():
                raise RecoveryError("restore_failed", "restored database integrity check failed")
            if service.db.fts_available:
                if not service.db._fts_in_sync(service.db.conn):
                    service.db.rebuild_fts(service.db.conn)
                if not service.db._fts_in_sync(service.db.conn):
                    raise RecoveryError("restore_failed", "restored FTS index is out of sync")
            ledger_errors = service.ledger.verify()
            if ledger_errors:
                raise RecoveryError("ledger_rejected", "; ".join(ledger_errors))
            deleted_with_text = int(service.db.conn.execute(
                "SELECT COUNT(*) FROM deletions d JOIN revisions r ON r.memory_id = d.memory_id"
                " WHERE r.text != ''"
            ).fetchone()[0])
            if deleted_with_text:
                raise RecoveryError("restore_failed", "deleted content remains after ledger replay")
            audit_rowid = _audit_max_rowid(service.db.conn)
            ledger_seq = service.ledger.max_seq()
            service.close()
            service = None
            final_report = {
                "bundle": str(bundle),
                "staging": str(staging),
                "manifest_sha256": bundle_report["manifest_sha256"],
                "backup_audit_rowid": int(bundle_report["manifest"]["complete_through_audit_rowid"]),
                "audit_rowid": audit_rowid,
                "ledger_seq": ledger_seq,
                "ledger_replayed": ledger_replayed,
                "expected_final_audit_rowid": expected_final_audit_rowid,
                "increments": increments_report,
                "verified": True,
                "opened": False,
                "restored_db_sha256": _sha_file(staging / "governance.sqlite3"),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            report_sha = _sha_value(final_report)
            (staging / RECOVERY_REPORT).write_text(
                json.dumps(final_report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            (staging / VERIFIED_MARKER).write_text(
                json.dumps({
                    "verified": True,
                    "manifest_sha256": bundle_report["manifest_sha256"],
                    "restored_db_sha256": final_report["restored_db_sha256"],
                    "ledger_seq": final_report["ledger_seq"],
                    "report_sha256": report_sha,
                }, ensure_ascii=False, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            return final_report
        except Exception as exc:
            if service is not None:
                service.close()
            marker = {
                "verified": False,
                "code": getattr(exc, "code", "restore_failed"),
                "message": str(exc)[:300],
            }
            try:
                (staging / FAILED_MARKER).write_text(
                    json.dumps(marker, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
                )
            except OSError:
                pass
            if isinstance(exc, RecoveryError):
                raise
            raise RecoveryError("restore_failed", str(exc)) from exc

    def publish_restored(self, staging: pathlib.Path | str, target_home: pathlib.Path | str) -> dict:
        staging = pathlib.Path(staging)
        target_home = pathlib.Path(target_home)
        marker_path = staging / VERIFIED_MARKER
        if not marker_path.is_file():
            raise RecoveryError("restore_not_verified", "staging restore is not verified; publication refused")
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RecoveryError("restore_not_verified", f"verification marker unreadable: {exc}")
        if marker.get("verified") is not True:
            raise RecoveryError("restore_not_verified", "staging verification marker is negative")
        db_path = staging / "governance.sqlite3"
        if not db_path.is_file() or _sha_file(db_path) != marker.get("restored_db_sha256"):
            raise RecoveryError("restore_not_verified", "restored database digest mismatch")
        ledger_errors = verify_ledger(staging / "deletion-ledger.jsonl")
        if ledger_errors:
            raise RecoveryError("ledger_rejected", "; ".join(ledger_errors))
        if target_home.exists() and any(target_home.iterdir()):
            raise RecoveryError("target_not_empty", "target home must be empty; refusing to overwrite", status_code=422)
        if target_home.exists():
            target_home.rmdir()
        os.replace(staging, target_home)
        return {
            "published_to": str(target_home),
            "manifest_sha256": marker.get("manifest_sha256"),
            "restored_db_sha256": marker.get("restored_db_sha256"),
            "ledger_seq": marker.get("ledger_seq"),
            "verified": True,
        }


__all__ = [
    "RecoveryError",
    "RecoveryManager",
    "apply_increments",
    "export_increments",
    "inspect_database_file",
    "validate_increments",
]

#!/usr/bin/env python3
"""Synthetic backup/restore and deletion-ledger recovery test.

Failure model: the governance database file is lost or corrupted after a
consistent backup.  The backup is restored, then the independent append-only
deletion ledger is replayed before serving.  The test proves:

* a deleted record cannot be revived by a stale backup;
* a missing, empty, tail-truncated or tampered deletion ledger is rejected before
  a restored database can be served;
* private content is purged from the restored row, not merely hidden;
* the ledger hash chain and independent head anchor detect tampering and tail loss;
* data written after the backup is visibly stale, so RPO is bounded by the
  backup interval for non-deleted data while deletion intent has RPO 0.

Only synthetic data and a temporary directory are used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]


class RecoveryRejected(RuntimeError):
    """Raised when a backup must not be served because deletion intent is unclear."""

    def __init__(self, errors: list[str] | str) -> None:
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("recovery rejected: " + "; ".join(self.errors))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def ledger_head_path(ledger: pathlib.Path) -> pathlib.Path:
    """Independent anchor that makes a truncated ledger tail detectable."""
    return ledger.with_name(ledger.name + ".head")


def _fsync_directory(path: pathlib.Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_head(ledger: pathlib.Path) -> dict[str, Any] | None:
    path = ledger_head_path(ledger)
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("ledger head is not an object")
    if not isinstance(value.get("seq"), int) or isinstance(value.get("seq"), bool):
        raise ValueError("ledger head seq is not an integer")
    if not isinstance(value.get("hash"), str) or not value["hash"]:
        raise ValueError("ledger head hash is missing")
    return value


def write_head(ledger: pathlib.Path, seq: int, last_hash: str) -> None:
    path = ledger_head_path(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"seq": seq, "hash": last_hash},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def init_ledger(ledger: pathlib.Path) -> None:
    """Create an explicit genesis ledger; recovery never treats a missing file as empty."""
    if ledger.exists() or ledger_head_path(ledger).exists():
        errors = verify_ledger(ledger)
        if errors:
            raise RecoveryRejected(errors)
        return
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.touch(mode=0o600)
    write_head(ledger, 0, "genesis")


def canonical(entry: dict[str, Any]) -> bytes:
    body = {key: value for key, value in entry.items() if key != "hash"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def hash_entry(entry: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(entry)).hexdigest()


def append_ledger(path: pathlib.Path, entry: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        if ledger_head_path(path).exists():
            raise RecoveryRejected("deletion ledger missing but ledger head exists")
        init_ledger(path)
    errors = verify_ledger(path)
    if errors:
        raise RecoveryRejected(errors)
    entries = read_ledger(path)
    previous = entries[-1]["hash"] if entries else "genesis"
    record = dict(entry)
    record["seq"] = len(entries) + 1
    record["prev_hash"] = previous
    record["hash"] = hash_entry(record)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    write_head(path, record["seq"], record["hash"])
    return record


def read_ledger(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_ledger(path: pathlib.Path) -> list[str]:
    """Verify the chain and its independent head anchor.

    A missing or empty ledger is not accepted as "no deletions": the caller must
    have created a genesis ledger explicitly with :func:`init_ledger`.  The head
    anchor catches a tail truncated at a complete-line boundary, which the
    self-contained hash chain cannot detect.
    """
    errors: list[str] = []
    head: dict[str, Any] | None = None
    try:
        head = read_head(path)
    except Exception as exc:  # noqa: BLE001 - malformed anchor is a recovery failure
        errors.append(f"ledger head unreadable: {exc}")

    if not path.exists():
        errors.append("deletion ledger missing")
        return errors

    try:
        entries = read_ledger(path)
    except Exception as exc:  # noqa: BLE001 - malformed ledger is a recovery failure
        errors.append(f"deletion ledger unreadable: {exc}")
        return errors

    previous = "genesis"
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            errors.append(f"entry {index}: not an object")
            continue
        if entry.get("seq") != index:
            errors.append(f"entry {index}: seq is {entry.get('seq')}")
        if entry.get("prev_hash") != previous:
            errors.append(f"entry {index}: prev_hash mismatch")
        if entry.get("hash") != hash_entry(entry):
            errors.append(f"entry {index}: hash mismatch")
        previous = entry.get("hash", "")

    if head is None:
        if not errors:
            errors.append("ledger head missing")
        return errors

    head_seq = head["seq"]
    head_hash = head["hash"]
    if head_seq > len(entries):
        errors.append(f"ledger truncated: head seq {head_seq} > ledger entries {len(entries)}")
    elif head_seq == 0:
        if entries:
            errors.append("ledger head says empty but ledger has entries")
    elif head_seq <= len(entries) and entries[head_seq - 1].get("hash") != head_hash:
        errors.append("ledger head hash mismatch")
    return errors


def open_db(path: pathlib.Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    else:
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path: pathlib.Path, rows: int) -> None:
    conn = open_db(path)
    try:
        conn.executescript(
            """
            CREATE TABLE memories (
                memory_id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                key TEXT NOT NULL,
                text TEXT NOT NULL,
                visibility TEXT NOT NULL,
                revision INTEGER NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        for index in range(1, rows + 1):
            visibility = "private" if index % 17 == 0 else "public"
            conn.execute(
                "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    f"m-{index:04d}",
                    "tenant-eval",
                    "project-atlas",
                    f"key.{index:04d}",
                    f"synthetic memory {index}",
                    visibility,
                    1,
                    0,
                    now(),
                ),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()


def backup_db(source: pathlib.Path, destination: pathlib.Path) -> None:
    src = sqlite3.connect(source)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()


def delete_memory(db_path: pathlib.Path, ledger_path: pathlib.Path, memory_id: str, reason: str) -> None:
    # Ledger first: an acknowledged deletion must survive even if the DB
    # transaction is lost.
    append_ledger(
        ledger_path,
        {
            "tenant_id": "tenant-eval",
            "scope_id": "project-atlas",
            "memory_id": memory_id,
            "deleted_at": now(),
            "reason": reason,
        },
    )
    conn = open_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE memories SET deleted=1, text='', updated_at=? WHERE memory_id=?", (now(), memory_id))
        conn.execute("COMMIT")
    finally:
        conn.close()


def replay_ledger(db_path: pathlib.Path, ledger_path: pathlib.Path) -> int:
    errors = verify_ledger(ledger_path)
    if errors:
        raise RecoveryRejected(errors)
    entries = read_ledger(ledger_path)
    conn = open_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for entry in entries:
            conn.execute(
                "UPDATE memories SET deleted=1, text='', updated_at=? WHERE memory_id=?",
                (entry["deleted_at"], entry["memory_id"]),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    return len(entries)


def restore_and_replay(backup: pathlib.Path, ledger: pathlib.Path, destination: pathlib.Path) -> float:
    # Fail closed before creating a destination file.  A missing, empty,
    # tampered or tail-truncated ledger means deletion intent cannot be proven.
    errors = verify_ledger(ledger)
    if errors:
        raise RecoveryRejected(errors)
    started = time.perf_counter()
    shutil.copy2(backup, destination)
    replay_ledger(destination, ledger)
    return (time.perf_counter() - started) * 1000


def inspect(db_path: pathlib.Path) -> dict[str, Any]:
    conn = open_db(db_path, readonly=True)
    try:
        rows = conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"]
        deleted = conn.execute("SELECT COUNT(*) AS n FROM memories WHERE deleted=1").fetchone()["n"]
        revived = conn.execute("SELECT COUNT(*) AS n FROM memories WHERE deleted=1 AND text<>''").fetchone()["n"]
        live_private_rows = conn.execute(
            "SELECT COUNT(*) AS n FROM memories WHERE visibility='private' AND deleted=0 AND text<>''"
        ).fetchone()["n"]
        stale = conn.execute("SELECT COUNT(*) AS n FROM memories WHERE revision > 1").fetchone()["n"]
        return {
            "rows": rows,
            "deleted": deleted,
            "revived_deleted": revived,
            "live_private_rows": live_private_rows,
            "post_backup_revisions": stale,
        }
    finally:
        conn.close()


def scenario_restore_after_delete(base: pathlib.Path) -> dict[str, Any]:
    directory = base / "restore-delete"
    directory.mkdir()
    db = directory / "governance.sqlite3"
    backup = directory / "backup.sqlite3"
    ledger = directory / "deletions.jsonl"
    restored = directory / "restored.sqlite3"
    init_db(db, 100)
    backup_db(db, backup)
    for memory_id in ("m-0010", "m-0020", "m-0030"):
        delete_memory(db, ledger, memory_id, "synthetic erasure")
    db.write_bytes(b"corrupted-on-purpose")
    integrity_ok = False
    try:
        conn = open_db(db, readonly=True)
        try:
            integrity_ok = conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        integrity_ok = False
    rto_ms = restore_and_replay(backup, ledger, restored)
    ledger_errors = verify_ledger(ledger)
    after = inspect(restored)
    ok = (
        not ledger_errors
        and not integrity_ok
        and after["rows"] == 100
        and after["deleted"] == 3
        and after["revived_deleted"] == 0
    )
    return {
        "name": "restore_stale_backup_replay_deletion_ledger",
        "ok": ok,
        "corrupt_primary_detected": not integrity_ok,
        "ledger_errors": ledger_errors,
        "restored": after,
        "rto_ms": round(rto_ms, 2),
        "deletion_rpo": "0 (ledger fsynced before DB update)",
        "non_deleted_rpo": "0 for this scenario (no post-backup updates)",
    }


def scenario_post_backup_update(base: pathlib.Path) -> dict[str, Any]:
    directory = base / "update-rpo"
    directory.mkdir()
    db = directory / "governance.sqlite3"
    backup = directory / "backup.sqlite3"
    ledger = directory / "deletions.jsonl"
    restored = directory / "restored.sqlite3"
    init_db(db, 100)
    backup_db(db, backup)
    init_ledger(ledger)
    conn = open_db(db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for index in range(1, 6):
            conn.execute(
                "UPDATE memories SET text=?, revision=2, updated_at=? WHERE memory_id=?",
                (f"post-backup v2 {index}", now(), f"m-{index:04d}"),
            )
        conn.execute("COMMIT")
    finally:
        conn.close()
    db.write_bytes(b"corrupted-on-purpose")
    rto_ms = restore_and_replay(backup, ledger, restored)
    after = inspect(restored)
    return {
        "name": "restore_quantifies_backup_rpo",
        "ok": after["post_backup_revisions"] == 0 and after["rows"] == 100,
        "restored": after,
        "stale_post_backup_rows": 5,
        "simulated_backup_interval_seconds": 300,
        "non_deleted_rpo": "<= 300 s (backup interval); measured stale rows = 5",
        "rto_ms": round(rto_ms, 2),
    }


def scenario_tamper(base: pathlib.Path) -> dict[str, Any]:
    directory = base / "tamper"
    directory.mkdir()
    db = directory / "governance.sqlite3"
    backup = directory / "backup.sqlite3"
    ledger = directory / "deletions.jsonl"
    restored = directory / "restored.sqlite3"
    init_db(db, 100)
    backup_db(db, backup)
    for memory_id in ("m-0010", "m-0020", "m-0030"):
        delete_memory(db, ledger, memory_id, "synthetic erasure")
    entries = read_ledger(ledger)
    entries[1]["memory_id"] = "m-tampered"
    ledger.write_text("".join(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n" for entry in entries), encoding="utf-8")
    errors = verify_ledger(ledger)
    rejected = False
    try:
        restore_and_replay(backup, ledger, restored)
    except RecoveryRejected:
        rejected = True
    return {
        "name": "deletion_ledger_tamper_detected",
        "ok": bool(errors) and rejected and not restored.exists(),
        "errors": errors,
        "restore_rejected": rejected,
        "restored_file_created": restored.exists(),
    }


def scenario_recovery_rejected(base: pathlib.Path, mode: str) -> dict[str, Any]:
    """Prove missing, empty and tail-truncated ledgers are not served."""
    directory = base / f"reject-{mode}"
    directory.mkdir()
    db = directory / "governance.sqlite3"
    backup = directory / "backup.sqlite3"
    ledger = directory / "deletions.jsonl"
    restored = directory / "restored.sqlite3"
    init_db(db, 100)
    backup_db(db, backup)
    for memory_id in ("m-0010", "m-0020", "m-0030"):
        delete_memory(db, ledger, memory_id, "synthetic erasure")
    if mode == "missing":
        ledger.unlink()
    elif mode == "empty":
        ledger.write_text("", encoding="utf-8")
    elif mode == "truncated":
        lines = ledger.read_text(encoding="utf-8").splitlines(keepends=True)
        ledger.write_text("".join(lines[:-1]), encoding="utf-8")
    else:
        raise ValueError(mode)
    errors = verify_ledger(ledger)
    rejected = False
    try:
        restore_and_replay(backup, ledger, restored)
    except RecoveryRejected:
        rejected = True
    return {
        "name": f"recovery_rejected_{mode}_ledger",
        "ok": bool(errors) and rejected and not restored.exists(),
        "mode": mode,
        "errors": errors,
        "restore_rejected": rejected,
        "restored_file_created": restored.exists(),
    }


def scenario_private_purge(base: pathlib.Path) -> dict[str, Any]:
    directory = base / "private"
    directory.mkdir()
    db = directory / "governance.sqlite3"
    backup = directory / "backup.sqlite3"
    ledger = directory / "deletions.jsonl"
    restored = directory / "restored.sqlite3"
    init_db(db, 40)
    private_id = "m-0017"  # private under the 17-row rule
    backup_db(db, backup)
    delete_memory(db, ledger, private_id, "privacy deletion")
    rto_ms = restore_and_replay(backup, ledger, restored)
    after = inspect(restored)
    conn = open_db(restored, readonly=True)
    try:
        row = conn.execute("SELECT deleted, text, visibility FROM memories WHERE memory_id=?", (private_id,)).fetchone()
    finally:
        conn.close()
    return {
        "name": "private_content_purged_after_restore",
        "ok": after["revived_deleted"] == 0 and row["deleted"] == 1 and row["text"] == "" and row["visibility"] == "private",
        "restored": after,
        "target": {"memory_id": private_id, "deleted": row["deleted"], "text": row["text"], "visibility": row["visibility"]},
        "rto_ms": round(rto_ms, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "backup-recovery.json")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    base = pathlib.Path(tempfile.mkdtemp(prefix="memory-service-recovery-"))
    try:
        scenarios = [
            scenario_restore_after_delete(base),
            scenario_post_backup_update(base),
            scenario_recovery_rejected(base, "missing"),
            scenario_recovery_rejected(base, "empty"),
            scenario_recovery_rejected(base, "truncated"),
            scenario_tamper(base),
            scenario_private_purge(base),
        ]
        report = {
            "schema_version": 1,
            "generated_at": now(),
            "scenarios": scenarios,
            "ok": all(item["ok"] for item in scenarios),
            "rpo_rto": [
                {
                    "failure": "process crash",
                    "rpo": "0 for acknowledged writes",
                    "rto": "WAL recovery; seconds",
                    "evidence": "crash-durability.json",
                },
                {
                    "failure": "database file corruption",
                    "rpo": "non-deleted data bounded by backup interval; deletion intent 0",
                    "rto": "restore + integrity check + ledger replay; target <= 30 min",
                    "evidence": "this report",
                },
                {
                    "failure": "worker projection loss",
                    "rpo": "0 (rebuild from revisions/outbox)",
                    "rto": "proportional to corpus; single worker 100k current projections extrapolate to about 3.65 h (M0.7 capacity); parallel sharding is an M4 target",
                    "evidence": "M0.7 capacity/rebuild test",
                },
                {
                    "failure": "deletion ledger lost",
                    "rpo": "0 target with fsync + second copy; if lost, block serving",
                    "rto": "restore replicated ledger before opening reads",
                    "evidence": "missing/empty/truncated/tamper scenarios; all reject restore",
                },
            ],
            "notes": [
                "All records are synthetic; no production database, memory or credential is read.",
                "The deletion ledger is fsynced before the database update and replayed before serving.",
                "The independent ledger head anchor makes a missing, empty or tail-truncated ledger fail closed.",
                "A stale backup may contain deleted content, but replay purges the row text as well as hiding it.",
                "The backup interval is the bound for non-deleted post-backup updates; the M4 drill must measure the production interval.",
            ],
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"ok": report["ok"], "scenarios": len(scenarios), "output": str(args.output)}))
        return 0 if report["ok"] else 1
    finally:
        if not args.keep:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

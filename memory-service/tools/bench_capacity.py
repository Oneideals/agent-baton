#!/usr/bin/env python3
"""Synthetic capacity and footprint baseline for the governance store.

Measures:

* 100k memories + 100k revisions + 100k outbox events: insert, point/key
  lookups, FTS5 trigram query, backup, integrity check, disk bytes;
* single-row commit latency (WAL + synchronous=FULL);
* one-time Hindsight indexing throughput on a small synthetic bank, then
  extrapolates to 100k records (clearly marked as an estimate);
* current isolated venv/model/pgdata footprint and API RSS if the local engine
  is running.

Only a temporary directory and synthetic text are used.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.paths import engine_home

ENGINE_HOME = engine_home()

from tools.bench_hindsight import Client, percentile, to_memory_item  # noqa: E402

ROWS = 100_000
BATCH = 2_000


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def open_db(path: pathlib.Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA temp_store=MEMORY")
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE memories (
            memory_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            scope_id TEXT NOT NULL,
            key TEXT NOT NULL,
            current_revision INTEGER NOT NULL,
            status TEXT NOT NULL,
            UNIQUE (tenant_id, scope_id, key)
        );
        CREATE TABLE revisions (
            memory_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            text TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            PRIMARY KEY (memory_id, revision)
        );
        CREATE TABLE outbox (
            event_id TEXT PRIMARY KEY,
            memory_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            operation TEXT NOT NULL
        );
        CREATE INDEX outbox_memory ON outbox(memory_id, revision);
        CREATE VIRTUAL TABLE fts USING fts5(text, tokenize='trigram');
        """
    )


def insert_rows(conn: sqlite3.Connection, rows: int) -> float:
    started = time.perf_counter()
    for offset in range(0, rows, BATCH):
        conn.execute("BEGIN IMMEDIATE")
        memories = []
        revisions = []
        fts = []
        outbox = []
        for index in range(offset, min(offset + BATCH, rows)):
            memory_id = f"m-{index:06d}"
            text = f"合成容量记录 {index} Atlas API 默认端口是 {8000 + index % 1000}。"
            memories.append((memory_id, "tenant-cap", "project-cap", f"key.{index:06d}", 1, "active"))
            revisions.append((memory_id, 1, text, f"sha256:{index:064x}"))
            outbox.append((f"evt-{index:06d}", memory_id, 1, "created"))
            fts.append((text,))
        conn.executemany("INSERT INTO memories VALUES (?,?,?,?,?,?)", memories)
        conn.executemany("INSERT INTO revisions VALUES (?,?,?,?)", revisions)
        conn.executemany("INSERT INTO outbox VALUES (?,?,?,?)", outbox)
        conn.executemany("INSERT INTO fts(text) VALUES (?)", fts)
        conn.execute("COMMIT")
    return (time.perf_counter() - started) * 1000


def timed_lookup(conn: sqlite3.Connection, query: str, params: tuple[Any, ...], repeats: int) -> list[float]:
    values = []
    for _ in range(repeats):
        started = time.perf_counter()
        conn.execute(query, params).fetchone()
        values.append((time.perf_counter() - started) * 1000)
    return values


def measure_api() -> dict[str, Any]:
    """Measure the isolated Hindsight index throughput and process RSS."""
    client = Client("http://127.0.0.1:8899", timeout=180.0)
    bank = "m0-capacity-probe"
    rows = 400
    items = []
    for index in range(rows):
        items.append(
            {
                "content": f"容量探测记录 {index} Atlas 端口 {9000 + index}，用于测量索引吞吐。",
                "document_id": f"cap-{index:06d}__r1",
                "timestamp": "2026-12-01T00:00:00+08:00",
                "metadata": {"memory_id": f"cap-{index:06d}", "revision": "1", "source_id": f"src-cap-{index:06d}"},
            }
        )
    started = time.perf_counter()
    try:
        try:
            client.drop_bank(bank)
        except Exception:
            pass
        client.create_bank(bank)
        for offset in range(0, rows, 100):
            client.retain(bank, items[offset : offset + 100])
        elapsed_ms = (time.perf_counter() - started) * 1000
        per_row_ms = elapsed_ms / rows
        estimated_100k_seconds = per_row_ms * 100_000 / 1000
        rss_mb = None
        try:
            pid_text = subprocess.check_output(
                ["pgrep", "-f", "hindsight-api.*--port 8899"], text=True
            ).strip().splitlines()
            if pid_text:
                rss_kb = int(subprocess.check_output(["ps", "-o", "rss=", "-p", pid_text[0]], text=True).strip())
                rss_mb = rss_kb / 1024
        except Exception:
            pass
        return {
            "ok": True,
            "rows": rows,
            "elapsed_ms": round(elapsed_ms, 1),
            "per_row_ms": round(per_row_ms, 3),
            "estimated_100k_index_seconds": round(estimated_100k_seconds, 1),
            "api_rss_mb": round(rss_mb, 1) if rss_mb is not None else None,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    finally:
        try:
            client.drop_bank(bank)
        except Exception:
            pass


def directory_mb(path: pathlib.Path) -> float | None:
    if not path.exists():
        return None
    total = 0
    for root, _, files in os.walk(path):
        for name in files:
            try:
                total += (pathlib.Path(root) / name).stat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 1)


def footprint_mb() -> dict[str, float | None]:
    """Non-overlapping engine footprint under the external runtime home."""
    venv = directory_mb(ENGINE_HOME / "venv")
    models = directory_mb(ENGINE_HOME / "models")
    pgdata = directory_mb(ENGINE_HOME / "home" / ".pg0")
    home = directory_mb(ENGINE_HOME / "home")
    data = None if home is None or pgdata is None else round(home - pgdata, 1)
    return {
        "hindsight_venv": venv,
        "hindsight_models": models,
        "pgdata": pgdata,
        "hindsight_data": data,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=ROWS)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "capacity.json")
    parser.add_argument("--skip-api", action="store_true")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    base = pathlib.Path(tempfile.mkdtemp(prefix="memory-service-capacity-"))
    db_path = base / "governance.sqlite3"
    backup_path = base / "backup.sqlite3"
    try:
        conn = open_db(db_path)
        init_schema(conn)
        insert_ms = insert_rows(conn, args.rows)
        point = timed_lookup(
            conn,
            "SELECT memory_id FROM memories WHERE memory_id=?",
            ("m-050000",),
            50,
        )
        key = timed_lookup(
            conn,
            "SELECT memory_id FROM memories WHERE tenant_id=? AND scope_id=? AND key=?",
            ("tenant-cap", "project-cap", "key.050000"),
            50,
        )
        fts_started = time.perf_counter()
        fts_row = conn.execute("SELECT rowid FROM fts WHERE fts MATCH ? LIMIT 1", ('"Atlas API"',)).fetchone()
        fts_ms = (time.perf_counter() - fts_started) * 1000
        commit_values = []
        for index in range(30):
            started = time.perf_counter()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO revisions(memory_id, revision, text, content_hash) VALUES (?,?,?,?)",
                (f"m-{args.rows + index:06d}", 1, f"single commit {index}", f"sha256:{index:064x}"),
            )
            conn.execute("COMMIT")
            commit_values.append((time.perf_counter() - started) * 1000)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()

        backup_started = time.perf_counter()
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()
        backup_ms = (time.perf_counter() - backup_started) * 1000

        check_started = time.perf_counter()
        check = open_db(backup_path, readonly=True)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
            backup_rows = check.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        finally:
            check.close()
        check_ms = (time.perf_counter() - check_started) * 1000

        db_bytes = sum(
            pathlib.Path(db_path.with_name(db_path.name + suffix)).stat().st_size
            for suffix in ("", "-wal", "-shm")
            if db_path.with_name(db_path.name + suffix).exists()
        )
        report: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": now(),
            "rows": args.rows,
            "database": {
                "insert_ms": round(insert_ms, 1),
                "insert_per_row_ms": round(insert_ms / args.rows, 4),
                "point_lookup_ms": {
                    "p50": round(percentile(point, 0.50), 3),
                    "p95": round(percentile(point, 0.95), 3),
                },
                "key_lookup_ms": {
                    "p50": round(percentile(key, 0.50), 3),
                    "p95": round(percentile(key, 0.95), 3),
                },
                "fts5_trigram_ms": round(fts_ms, 3),
                "fts5_found": fts_row is not None,
                "single_commit_ms": {
                    "p50": round(percentile(commit_values, 0.50), 3),
                    "p95": round(percentile(commit_values, 0.95), 3),
                },
                "backup_ms": round(backup_ms, 1),
                "backup_integrity": integrity,
                "backup_rows": backup_rows,
                "backup_integrity_ms": round(check_ms, 1),
                "db_bytes": db_bytes,
                "db_mb": round(db_bytes / (1024 * 1024), 1),
            },
            "footprint_mb": footprint_mb(),
            "api": {"ok": False, "skipped": True},
            "budgets": {
                "governance_100k_db_mb_target": 200,
                "fixed_disk_mb_target": 3072,
                "hindsight_100k_index_seconds_target": 1800,
            },
            "notes": [
                "All rows are synthetic; the temporary database is deleted unless --keep is set.",
                "The Hindsight 100k index estimate is linear extrapolation from a 400-row probe, not a full 100k run.",
                "The API probe requires an isolated Hindsight on 127.0.0.1:8899; use --skip-api otherwise.",
                "The RSS measurement is the API process only; model memory can be shared by the OS.",
            ],
        }
        if not args.skip_api:
            report["api"] = measure_api()
        expected_backup_rows = args.rows + 30  # 30 single-commit probe revisions
        report["database"]["expected_backup_rows"] = expected_backup_rows
        report["ok"] = (
            report["database"]["backup_integrity"] == "ok"
            and report["database"]["backup_rows"] == expected_backup_rows
            and report["database"]["fts5_found"]
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"ok": report["ok"], "db_mb": report["database"]["db_mb"], "api": report["api"], "output": str(args.output)}))
        return 0 if report["ok"] else 1
    finally:
        if not args.keep:
            import shutil

            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

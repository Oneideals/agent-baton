#!/usr/bin/env python3
"""Reference SQLite single-writer guard and revision allocator.

The service is one process.  This module proves the two constraints M0.7.2
relies on:

* an exclusive instance lock rejects a second writer;
* revision allocation inside ``BEGIN IMMEDIATE`` stays contiguous under 100
  concurrent callers serialized by the service's writer lock.

It is a reference test helper, not the M1 service.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import pathlib
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]


class InstanceLocked(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def open_db(path: pathlib.Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


class SingleWriter:
    def __init__(self, db_path: pathlib.Path, lock_path: pathlib.Path | None = None) -> None:
        self.db_path = pathlib.Path(db_path)
        self.lock_path = pathlib.Path(lock_path) if lock_path else self.db_path.with_suffix(".lock")
        self._lock_file = None
        self._write_lock = threading.Lock()
        self.conn = open_db(self.db_path)
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS revisions (
                memory_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                text TEXT NOT NULL,
                PRIMARY KEY (memory_id, revision)
            );
            """
        )

    def acquire(self) -> None:
        self._lock_file = open(self.lock_path, "a+")
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock_file.close()
            self._lock_file = None
            raise InstanceLocked(f"another writer holds {self.lock_path}") from exc

    def release(self) -> None:
        if self._lock_file is not None:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
            self._lock_file.close()
            self._lock_file = None
        self.conn.close()

    def append(self, memory_id: str, text: str) -> int:
        with self._write_lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) + 1 AS next FROM revisions WHERE memory_id=?",
                    (memory_id,),
                ).fetchone()
                revision = int(row["next"])
                self.conn.execute(
                    "INSERT INTO revisions(memory_id, revision, text) VALUES (?,?,?)",
                    (memory_id, revision, text),
                )
                self.conn.execute("COMMIT")
                return revision
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def __enter__(self) -> "SingleWriter":
        self.acquire()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def verify_revisions(db_path: pathlib.Path, memory_id: str, expected: int) -> dict[str, Any]:
    conn = open_db(db_path)
    try:
        rows = conn.execute(
            "SELECT revision FROM revisions WHERE memory_id=? ORDER BY revision",
            (memory_id,),
        ).fetchall()
    finally:
        conn.close()
    revisions = [row["revision"] for row in rows]
    return {
        "expected": expected,
        "rows": len(revisions),
        "contiguous": revisions == list(range(1, expected + 1)),
        "revisions": revisions[:5] + (["..."] if len(revisions) > 5 else []),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=pathlib.Path)
    parser.add_argument("--lock", type=pathlib.Path)
    parser.add_argument("--hold", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--seconds", type=float, default=3.0)
    parser.add_argument("--writes", type=int, default=100)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "single-writer.json")
    args = parser.parse_args(argv)

    if args.hold:
        if not args.db:
            parser.error("--hold requires --db")
        with SingleWriter(args.db, args.lock):
            print(json.dumps({"holding": str(args.lock or args.db.with_suffix('.lock'))}), flush=True)
            time.sleep(args.seconds)
        return 0

    base = pathlib.Path(tempfile.mkdtemp(prefix="memory-service-writer-"))
    db_path = base / "governance.sqlite3"
    lock_path = base / "service.lock"
    # The child is the first writer and holds the lock while the parent tries
    # to start a second writer.
    import subprocess

    child = subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(pathlib.Path(__file__).resolve()),
            "--hold",
            "--db",
            str(db_path),
            "--lock",
            str(lock_path),
            "--seconds",
            "2",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    child.stdout.readline()
    second_rejected = False
    try:
        second = SingleWriter(db_path, lock_path)
        second.acquire()
    except InstanceLocked:
        second_rejected = True
    child.wait(timeout=10)

    with SingleWriter(db_path, lock_path) as writer:
        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [
                pool.submit(writer.append, "m-concurrent", f"concurrent write {index}")
                for index in range(args.writes)
            ]
            revisions = [future.result() for future in futures]
        check = verify_revisions(db_path, "m-concurrent", args.writes)
        report = {
            "schema_version": 1,
            "generated_at": now(),
            "second_writer_rejected": second_rejected,
            "concurrent_writes": args.writes,
            "allocated_revisions_unique": len(set(revisions)) == len(revisions),
            "revision_check": check,
            "ok": second_rejected and check["contiguous"] and len(set(revisions)) == len(revisions),
            "notes": [
                "The child process holds fcntl.flock(LOCK_EX|LOCK_NB) on the service lock file.",
                "A second process is rejected before it opens a write transaction.",
                "Revision allocation is serialized by the service writer lock and BEGIN IMMEDIATE.",
                "Only synthetic rows and a temporary directory are used.",
            ],
        }
    import shutil

    shutil.rmtree(base, ignore_errors=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "second_writer_rejected": second_rejected, "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

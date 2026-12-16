#!/usr/bin/env python3
"""Exact-ID crash durability test for the SQLite governance store.

A child process commits a revision and an outbox row in one transaction, then
appends the exact ``(memory_id, revision)`` to an fsynced acknowledgement file.
The parent SIGKILLs the child.  After reopening the database, every
acknowledged id must be present with the same content hash; rows committed
after the last acknowledgement may exist, but are not required.

Only synthetic data and a temporary directory are used.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import random
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def content_hash(memory_id: str, revision: int, text: str) -> str:
    return hashlib.sha256(f"{memory_id}\n{revision}\n{text}".encode("utf-8")).hexdigest()


def open_db(path: pathlib.Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    else:
        conn = sqlite3.connect(path, timeout=10, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


def init_db(path: pathlib.Path) -> None:
    conn = open_db(path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS revisions (
                memory_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                text TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                acked_at TEXT,
                PRIMARY KEY (memory_id, revision)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                event_id TEXT PRIMARY KEY,
                memory_id TEXT NOT NULL,
                revision INTEGER NOT NULL,
                operation TEXT NOT NULL
            );
            """
        )
    finally:
        conn.close()


def append_ack(path: pathlib.Path, record: dict[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def child(db_path: pathlib.Path, ack_path: pathlib.Path, worker: str) -> int:
    conn = open_db(db_path)
    try:
        sequence = 0
        while True:
            sequence += 1
            memory_id = f"m-{worker}-{sequence:06d}"
            revision = 1
            text = f"synthetic crash record {worker} {sequence}"
            digest = content_hash(memory_id, revision, text)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO revisions(memory_id, revision, text, content_hash, acked_at) VALUES (?,?,?,?,?)",
                (memory_id, revision, text, digest, now()),
            )
            conn.execute(
                "INSERT INTO outbox(event_id, memory_id, revision, operation) VALUES (?,?,?,?)",
                (f"evt-{worker}-{sequence:06d}", memory_id, revision, "created"),
            )
            conn.execute("COMMIT")
            # The acknowledgement is written only after COMMIT returns under
            # synchronous=FULL, so an acked id must survive SIGKILL.
            append_ack(
                ack_path,
                {
                    "memory_id": memory_id,
                    "revision": revision,
                    "content_hash": digest,
                    "event_id": f"evt-{worker}-{sequence:06d}",
                    "acked_at": now(),
                },
            )
    finally:
        conn.close()


def read_acks(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def verify(db_path: pathlib.Path, acks: list[dict[str, Any]]) -> dict[str, Any]:
    conn = open_db(db_path, readonly=True)
    try:
        missing: list[dict[str, Any]] = []
        mismatched: list[dict[str, Any]] = []
        for ack in acks:
            row = conn.execute(
                "SELECT content_hash FROM revisions WHERE memory_id=? AND revision=?",
                (ack["memory_id"], ack["revision"]),
            ).fetchone()
            if row is None:
                missing.append(ack)
            elif row["content_hash"] != ack["content_hash"]:
                mismatched.append({"ack": ack, "stored": row["content_hash"]})
            event = conn.execute(
                "SELECT event_id FROM outbox WHERE event_id=?",
                (ack["event_id"],),
            ).fetchone()
            if event is None:
                missing.append({**ack, "missing": "outbox"})
        total = conn.execute("SELECT COUNT(*) AS n FROM revisions").fetchone()["n"]
        duplicate_events = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT event_id FROM outbox GROUP BY event_id HAVING COUNT(*) > 1)"
        ).fetchone()["n"]
    finally:
        conn.close()
    return {
        "acked": len(acks),
        "rows": total,
        "missing": len(missing),
        "mismatched": len(mismatched),
        "duplicate_outbox_events": duplicate_events,
        "extra_unacked_rows": total - len(acks),
        "ok": not missing and not mismatched and duplicate_events == 0,
    }


def run_round(base: pathlib.Path, index: int, target_acks: int, kill_after_ms: int) -> dict[str, Any]:
    round_dir = base / f"round-{index:02d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    db_path = round_dir / "governance.sqlite3"
    ack_path = round_dir / "acks.jsonl"
    init_db(db_path)
    worker = f"w{index:02d}"
    child_cmd = [
        sys.executable,
        "-I",
        str(pathlib.Path(__file__).resolve()),
        "--child",
        "--db",
        str(db_path),
        "--acks",
        str(ack_path),
        "--worker",
        worker,
    ]
    process = subprocess.Popen(child_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    started = time.perf_counter()
    deadline = started + max(kill_after_ms, 100) / 1000
    while time.perf_counter() < deadline:
        if len(read_acks(ack_path)) >= target_acks:
            break
        if process.poll() is not None:
            break
        time.sleep(0.005)
    if process.poll() is None:
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=10)
    stderr = process.stderr.read().decode("utf-8", errors="replace") if process.stderr else ""
    kill_ms = (time.perf_counter() - started) * 1000
    acks = read_acks(ack_path)
    result = verify(db_path, acks)
    result.update(
        {
            "round": index,
            "target_acks": target_acks,
            "kill_after_ms": round(kill_ms, 1),
            "child_stderr": stderr[-500:],
            "db_bytes": db_path.stat().st_size if db_path.exists() else 0,
        }
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=pathlib.Path)
    parser.add_argument("--acks", type=pathlib.Path)
    parser.add_argument("--worker", default="w00")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--acks-per-round", type=int, default=80)
    parser.add_argument("--kill-after-ms", type=int, default=750)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "crash-durability.json")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)

    if args.child:
        if not args.db or not args.acks:
            parser.error("--child requires --db and --acks")
        return child(args.db, args.acks, args.worker)

    base = pathlib.Path(tempfile.mkdtemp(prefix="memory-service-crash-"))
    rounds = []
    try:
        for index in range(1, args.rounds + 1):
            # Vary the kill point so some rounds stop mid-transaction and some
            # just after a commit.
            delay = args.kill_after_ms + random.randint(-150, 250)
            rounds.append(run_round(base, index, args.acks_per_round, max(delay, 100)))
        report = {
            "schema_version": 1,
            "generated_at": now(),
            "mode": "sqlite WAL + synchronous=FULL, child SIGKILL",
            "rounds": rounds,
            "ok": all(round_["ok"] for round_ in rounds),
            "totals": {
                "acked": sum(round_["acked"] for round_ in rounds),
                "missing": sum(round_["missing"] for round_ in rounds),
                "mismatched": sum(round_["mismatched"] for round_ in rounds),
                "extra_unacked_rows": sum(round_["extra_unacked_rows"] for round_ in rounds),
            },
            "rpo": "acked writes 0; unacked writes may be present or absent",
            "notes": [
                "Each acknowledged revision and its outbox event were committed in one transaction.",
                "Acknowledgement is appended and fsynced only after COMMIT returns.",
                "SIGKILL leaves WAL recovery to the next reader; acked exact ids must remain.",
                "Only synthetic ids and temporary files are used.",
            ],
        }
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"ok": report["ok"], "rounds": len(rounds), "totals": report["totals"], "output": str(args.output)}))
        return 0 if report["ok"] else 1
    finally:
        if not args.keep:
            import shutil

            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Compare SQLite and PostgreSQL for the memory governance database (M0.5).

All data is synthetic.  PostgreSQL runs in a disposable Docker container with a
dedicated volume; SQLite uses a temporary file.  The benchmark records only
aggregate timings, counts and sizes, never memory bodies.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONTAINER = "memory-service-m0-pg"
VOLUME = "memory-service-m0-pgdata"
PORT = 55432
DB_NAME = "memory_bench"
PGUSER = "postgres"
PGPASSWORD = "m0bench"  # disposable container only
DSN = f"postgresql://{PGUSER}:{PGPASSWORD}@127.0.0.1:{PORT}/{DB_NAME}"

DDL = """
CREATE TABLE IF NOT EXISTS memories (
    memory_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, scope_id, memory_key, revision)
);
CREATE TABLE IF NOT EXISTS idempotency (
    idem_key TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    receipt TEXT NOT NULL
);
"""


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def summary(latencies: list[float], elapsed: float, count: int) -> dict:
    return {
        "operations": count,
        "elapsed_s": round(elapsed, 4),
        "throughput_per_s": round(count / elapsed, 2) if elapsed else 0.0,
        "p50_ms": round(percentile(latencies, 0.50), 2),
        "p95_ms": round(percentile(latencies, 0.95), 2),
        "p99_ms": round(percentile(latencies, 0.99), 2),
        "max_ms": round(max(latencies), 2) if latencies else 0.0,
    }


def run_threads(workers: int, function: Callable[[int], Any]) -> list[Any]:
    results: list[Any] = []
    lock = threading.Lock()
    barrier = threading.Barrier(workers)

    def target(index: int) -> None:
        barrier.wait()
        value = function(index)
        with lock:
            results.append(value)

    threads = [threading.Thread(target=target, args=(index,)) for index in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


class SQLiteBackend:
    name = "sqlite"

    def __init__(self, path: pathlib.Path):
        self.path = path

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def setup(self) -> None:
        if self.path.exists():
            self.path.unlink()
        conn = self.connect()
        conn.executescript(DDL)
        conn.execute("DELETE FROM memories")
        conn.execute("DELETE FROM idempotency")
        conn.commit()
        conn.close()

    def insert(self, conn: sqlite3.Connection, memory_id: str, tenant: str, scope: str, key: str, body: str) -> None:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO memories(memory_id, tenant_id, scope_id, memory_key, revision, body, status, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (memory_id, tenant, scope, key, 1, body, "active", "2026-12-14T00:00:00Z"),
        )
        conn.execute("COMMIT")

    def count(self, conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    def backup(self, destination: pathlib.Path, expected_rows: int | None = None) -> dict:
        source = self.connect()
        target = sqlite3.connect(str(destination))
        start = time.perf_counter()
        source.backup(target)
        elapsed = time.perf_counter() - start
        target.close()
        source.close()
        rows = self.quick_count(destination)
        return {
            "elapsed_s": round(elapsed, 4),
            "bytes": destination.stat().st_size,
            "rows": rows,
            "restore_ok": expected_rows is None or rows == expected_rows,
        }

    def quick_count(self, path: pathlib.Path) -> int:
        conn = sqlite3.connect(str(path))
        try:
            return int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        finally:
            conn.close()

    def close(self) -> None:
        pass


class PostgresBackend:
    name = "postgres"

    def __init__(self, dsn: str = DSN):
        import psycopg  # local import so SQLite-only runs need no driver

        self.psycopg = psycopg
        self.dsn = dsn

    def connect(self):
        return self.psycopg.connect(self.dsn)

    def setup(self) -> None:
        conn = self.connect()
        try:
            conn.execute("DROP TABLE IF EXISTS idempotency")
            conn.execute("DROP TABLE IF EXISTS memories")
            for statement in DDL.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.commit()
        finally:
            conn.close()

    def insert(self, conn, memory_id: str, tenant: str, scope: str, key: str, body: str) -> None:
        try:
            conn.execute(
                "INSERT INTO memories(memory_id, tenant_id, scope_id, memory_key, revision, body, status, updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                (memory_id, tenant, scope, key, 1, body, "active", "2026-12-14T00:00:00Z"),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def count(self, conn) -> int:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM memories")
            return int(cur.fetchone()[0])

    def backup(self, destination: pathlib.Path, expected_rows: int | None = None) -> dict:
        start = time.perf_counter()
        dump = destination.with_suffix(".dump")
        proc = subprocess.run(
            ["docker", "exec", CONTAINER, "pg_dump", "-U", PGUSER, "-d", DB_NAME, "-Fc", "-f", "/tmp/m0bench.dump"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:300])
        copy = subprocess.run(["docker", "cp", f"{CONTAINER}:/tmp/m0bench.dump", str(dump)], capture_output=True, text=True)
        if copy.returncode != 0:
            raise RuntimeError(copy.stderr.strip()[:300])
        elapsed = time.perf_counter() - start

        restore_start = time.perf_counter()
        subprocess.run(["docker", "exec", CONTAINER, "dropdb", "-U", PGUSER, "--if-exists", "memory_bench_restore"], capture_output=True)
        created = subprocess.run(["docker", "exec", CONTAINER, "createdb", "-U", PGUSER, "memory_bench_restore"], capture_output=True, text=True)
        if created.returncode != 0:
            raise RuntimeError(created.stderr.strip()[:300])
        restored = subprocess.run(
            ["docker", "exec", CONTAINER, "pg_restore", "-U", PGUSER, "-d", "memory_bench_restore", "/tmp/m0bench.dump"],
            capture_output=True, text=True,
        )
        if restored.returncode != 0:
            raise RuntimeError(restored.stderr.strip()[:300])
        restore_dsn = self.dsn.rsplit("/", 1)[0] + "/memory_bench_restore"
        conn = self.psycopg.connect(restore_dsn)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM memories")
            rows = int(cur.fetchone()[0])
        conn.close()
        subprocess.run(["docker", "exec", CONTAINER, "dropdb", "-U", PGUSER, "memory_bench_restore"], capture_output=True)
        restore_elapsed = time.perf_counter() - restore_start
        return {
            "elapsed_s": round(elapsed, 4),
            "bytes": dump.stat().st_size,
            "restore_elapsed_s": round(restore_elapsed, 4),
            "restore_rows": rows,
            "restore_ok": expected_rows is None or rows == expected_rows,
        }

    def close(self) -> None:
        pass


def write_workload(backend, workers: int, per_worker: int) -> dict:
    latencies: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        local: list[float] = []
        local_errors: list[str] = []
        conn = backend.connect()
        try:
            for number in range(per_worker):
                start = time.perf_counter()
                try:
                    backend.insert(
                        conn,
                        f"m-{index}-{number}",
                        "tenant-bench",
                        f"project-{index % 4}",
                        f"key-{index}-{number}",
                        "synthetic body " * 10,
                    )
                    local.append((time.perf_counter() - start) * 1000)
                except Exception as exc:  # noqa: BLE001 - benchmark records failures
                    local_errors.append(f"{type(exc).__name__}: {str(exc)[:160]}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
        finally:
            conn.close()
        with lock:
            latencies.extend(local)
            errors.extend(local_errors)

    start = time.perf_counter()
    run_threads(workers, worker)
    elapsed = time.perf_counter() - start
    count = workers * per_worker
    result = summary(latencies, elapsed, count)
    result["errors"] = len(errors)
    result["error_types"] = sorted(set(errors))[:5]
    result["completed"] = len(latencies)
    return result


def revision_race(backend, workers: int, attempts: int) -> dict:
    conn = backend.connect()
    if backend.name == "sqlite":
        conn.execute("DELETE FROM memories")
        conn.execute(
            "INSERT INTO memories VALUES(?,?,?,?,?,?,?,?)",
            ("race-1", "tenant-bench", "project-race", "race.key", 1, "race", "active", "2026-12-14T00:00:00Z"),
        )
    else:
        try:
            conn.execute("DELETE FROM memories")
            conn.execute(
                "INSERT INTO memories(memory_id, tenant_id, scope_id, memory_key, revision, body, status, updated_at) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)",
                ("race-1", "tenant-bench", "project-race", "race.key", 1, "race", "active", "2026-12-14T00:00:00Z"),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    conn.close()

    successes = 0
    conflicts = 0
    errors: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        nonlocal successes, conflicts
        local_success = 0
        local_conflict = 0
        local_errors: list[str] = []
        conn = backend.connect()
        placeholder = "?" if backend.name == "sqlite" else "%s"
        try:
            for _ in range(attempts):
                try:
                    cur = conn.execute(f"SELECT revision FROM memories WHERE memory_id={placeholder}", ("race-1",))
                    row = cur.fetchone()
                    expected = int(row[0])
                    cur = conn.execute(
                        f"UPDATE memories SET revision=revision+1, updated_at={placeholder} WHERE memory_id={placeholder} AND revision={placeholder}",
                        ("2026-12-14T00:00:01Z", "race-1", expected),
                    )
                    if cur.rowcount == 1:
                        local_success += 1
                    else:
                        local_conflict += 1
                    conn.commit()
                except Exception as exc:  # noqa: BLE001
                    local_conflict += 1
                    local_errors.append(f"{type(exc).__name__}: {str(exc)[:160]}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
        finally:
            conn.close()
        with lock:
            successes += local_success
            conflicts += local_conflict
            errors.extend(local_errors)

    run_threads(workers, worker)
    conn = backend.connect()
    placeholder = "?" if backend.name == "sqlite" else "%s"
    cur = conn.execute(f"SELECT revision FROM memories WHERE memory_id={placeholder}", ("race-1",))
    final_revision = int(cur.fetchone()[0])
    conn.close()
    return {
        "attempts": workers * attempts,
        "successes": successes,
        "conflicts": conflicts,
        "error_types": sorted(set(errors))[:5],
        "final_revision": final_revision,
        "lost_update": final_revision != 1 + successes,
    }


def idempotency_workload(backend, workers: int, attempts: int) -> dict:
    conn = backend.connect()
    conn.execute("DELETE FROM idempotency")
    conn.commit()
    conn.close()

    results: list[tuple[str, str]] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        local: list[tuple[str, str]] = []
        local_errors: list[str] = []
        conn = backend.connect()
        placeholder = "?" if backend.name == "sqlite" else "%s"
        try:
            for _ in range(attempts):
                try:
                    if backend.name == "sqlite":
                        conn.execute("INSERT OR IGNORE INTO idempotency(idem_key, memory_id, receipt) VALUES(?,?,?)", ("idem-1", "m-idem-1", "rcpt-1"))
                        conn.commit()
                    else:
                        conn.execute(
                            "INSERT INTO idempotency(idem_key, memory_id, receipt) VALUES(%s,%s,%s) ON CONFLICT (idem_key) DO NOTHING",
                            ("idem-1", "m-idem-1", "rcpt-1"),
                        )
                        conn.commit()
                    cur = conn.execute(f"SELECT memory_id, receipt FROM idempotency WHERE idem_key={placeholder}", ("idem-1",))
                    row = cur.fetchone()
                    local.append((row[0], row[1]))
                except Exception as exc:  # noqa: BLE001
                    local_errors.append(f"{type(exc).__name__}: {str(exc)[:160]}")
                    try:
                        conn.rollback()
                    except Exception:
                        pass
        finally:
            conn.close()
        with lock:
            results.extend(local)
            errors.extend(local_errors)

    start = time.perf_counter()
    run_threads(workers, worker)
    elapsed = time.perf_counter() - start
    conn = backend.connect()
    cur = conn.execute("SELECT COUNT(*) FROM idempotency")
    rows = int(cur.fetchone()[0])
    conn.close()
    return {
        "attempts": workers * attempts,
        "elapsed_s": round(elapsed, 4),
        "rows": rows,
        "distinct_receipts": len({item[1] for item in results}),
        "errors": len(errors),
        "error_types": sorted(set(errors))[:5],
        "single_row": rows == 1,
        "stable_receipt": len({item[1] for item in results}) == 1,
    }


def sqlite_crash_test(database: pathlib.Path, ack_file: pathlib.Path) -> dict:
    database.unlink(missing_ok=True)
    ack_file.unlink(missing_ok=True)
    conn = sqlite3.connect(str(database), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.executescript(DDL)
    conn.close()
    child = r'''
import os, sqlite3, sys, time
path, ack = sys.argv[1], sys.argv[2]
conn = sqlite3.connect(path, isolation_level=None)
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA synchronous=FULL")
number = 0
while True:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO memories(memory_id, tenant_id, scope_id, memory_key, revision, body, status, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                 (f"crash-{number}", "tenant-bench", "project-crash", f"crash-{number}", 1, "x", "active", "2026-12-14T00:00:00Z"))
    conn.execute("COMMIT")
    with open(ack, "a") as handle:
        handle.write(str(number) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    number += 1
'''
    process = subprocess.Popen([sys.executable, "-c", child, str(database), str(ack_file)])
    time.sleep(0.6)
    process.send_signal(signal.SIGKILL)
    process.wait(timeout=10)
    acked = len([line for line in ack_file.read_text(encoding="utf-8").splitlines() if line.strip()]) if ack_file.exists() else 0
    conn = sqlite3.connect(str(database))
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    rows = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
    conn.close()
    return {
        "acked_commits": acked,
        "rows_after_kill": rows,
        "integrity": integrity,
        "lost_acknowledged_write": rows < acked,
    }


def wait_postgres_ready() -> None:
    for _ in range(60):
        ready = subprocess.run(["docker", "exec", CONTAINER, "pg_isready", "-U", PGUSER, "-d", DB_NAME], capture_output=True, text=True)
        if ready.returncode == 0:
            break
        time.sleep(0.5)
    else:
        raise RuntimeError("PostgreSQL did not become ready")
    # The entrypoint may accept connections during initdb and then restart.
    # Probe a real connection before handing the server to the workload.
    import psycopg

    last_error = ""
    for _ in range(60):
        try:
            probe = psycopg.connect(DSN, connect_timeout=2)
            probe.close()
            return
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
            time.sleep(0.5)
    raise RuntimeError(f"PostgreSQL connection probe failed: {last_error[:300]}")


def start_postgres() -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    subprocess.run(["docker", "volume", "rm", "-f", VOLUME], capture_output=True)
    proc = subprocess.run(
        [
            "docker", "run", "-d", "--name", CONTAINER,
            "-e", f"POSTGRES_PASSWORD={PGPASSWORD}",
            "-e", f"POSTGRES_DB={DB_NAME}",
            "-p", f"127.0.0.1:{PORT}:5432",
            "-v", f"{VOLUME}:/var/lib/postgresql/data",
            "postgres:16-alpine",
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip()[:300])
    wait_postgres_ready()


def postgres_restart_test(backend: "PostgresBackend", expected_rows: int) -> dict:
    conn = backend.connect()
    before = backend.count(conn)
    conn.close()
    subprocess.run(["docker", "restart", CONTAINER], check=True, capture_output=True)
    wait_postgres_ready()
    conn = backend.connect()
    after = backend.count(conn)
    conn.close()
    return {
        "rows_before": before,
        "rows_after": after,
        "expected_rows": expected_rows,
        "preserved": before == after == expected_rows,
        "kind": "graceful container restart; not a kill -9 crash",
    }


def stop_postgres() -> None:
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    subprocess.run(["docker", "volume", "rm", "-f", VOLUME], capture_output=True)


def postgres_version() -> str:
    proc = subprocess.run(["docker", "exec", CONTAINER, "postgres", "--version"], capture_output=True, text=True)
    return (proc.stdout or proc.stderr).strip()


def sqlite_version() -> str:
    return sqlite3.sqlite_version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("both", "sqlite", "postgres"), default="both")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--writes-per-worker", type=int, default=200)
    parser.add_argument("--race-attempts", type=int, default=100)
    parser.add_argument("--idempotency-attempts", type=int, default=50)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "db-comparison.json")
    parser.add_argument("--keep-container", action="store_true")
    args = parser.parse_args(argv)

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "environment": {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "sqlite": sqlite_version(),
            "workers": args.workers,
            "writes_per_worker": args.writes_per_worker,
        },
        "workloads": {},
        "pending": [],
        "notes": [
            "All data is synthetic.",
            "PostgreSQL runs in a disposable Docker container with a dedicated volume.",
            "Latency includes the client driver and commit, not network beyond loopback.",
        ],
    }
    temp = pathlib.Path(tempfile.mkdtemp(prefix="memory-service-db-bench-"))
    try:
        if args.backend in ("both", "sqlite"):
            sqlite = SQLiteBackend(temp / "bench.sqlite3")
            sqlite.setup()
            write = write_workload(sqlite, args.workers, args.writes_per_worker)
            backup = sqlite.backup(temp / "bench-backup.sqlite3", args.workers * args.writes_per_worker)
            sqlite_result = {
                "version": sqlite_version(),
                "write": write,
                "backup": backup,
                "revision_race": revision_race(sqlite, args.workers, args.race_attempts),
                "idempotency": idempotency_workload(sqlite, args.workers, args.idempotency_attempts),
                "crash": sqlite_crash_test(temp / "crash.sqlite3", temp / "crash.ack"),
            }
            report["workloads"]["sqlite"] = sqlite_result

        if args.backend in ("both", "postgres"):
            start_postgres()
            try:
                postgres = PostgresBackend()
                postgres.setup()
                write = write_workload(postgres, args.workers, args.writes_per_worker)
                backup = postgres.backup(temp / "bench-postgres.dump", args.workers * args.writes_per_worker)
                restart = postgres_restart_test(postgres, args.workers * args.writes_per_worker)
                report["workloads"]["postgres"] = {
                    "version": postgres_version(),
                    "write": write,
                    "backup": backup,
                    "restart": restart,
                    "revision_race": revision_race(postgres, args.workers, args.race_attempts),
                    "idempotency": idempotency_workload(postgres, args.workers, args.idempotency_attempts),
                }
            finally:
                if not args.keep_container:
                    stop_postgres()
                else:
                    report["postgres_container"] = CONTAINER
    finally:
        shutil.rmtree(temp, ignore_errors=True)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary_out = {"ok": True, "backends": sorted(report["workloads"]), "report": str(args.output)}
    for backend_name, data in report["workloads"].items():
        if data.get("write", {}).get("errors"):
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: write errors")
        if data.get("revision_race", {}).get("lost_update"):
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: lost update")
        idem = data.get("idempotency", {})
        if idem.get("errors") or not idem.get("single_row", True) or not idem.get("stable_receipt", True):
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: idempotency")
        if data.get("crash", {}).get("lost_acknowledged_write"):
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: crash")
        if data.get("restart", {}).get("preserved") is False:
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: restart")
        if data.get("backup", {}).get("restore_ok") is False:
            summary_out["ok"] = False
            summary_out.setdefault("failures", []).append(f"{backend_name}: restore")
    print(json.dumps(summary_out, ensure_ascii=False))
    return 0 if summary_out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

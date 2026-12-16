"""SQLite connection, schema migration, single-writer lock and backup (M1).

SQLite is the authoritative governance store.  Exactly one service process may
hold the write lock; a second process is refused rather than allowed to corrupt
revisions.  Reads share the same connection here (M1 is single-process); M2 may
add a read-only connection pool without changing the write contract.
"""
from __future__ import annotations

import fcntl
import hashlib
import pathlib
import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA_VERSION = 5
_SCHEMA_FILE = pathlib.Path(__file__).with_name("schema.sql")


class AlreadyRunning(RuntimeError):
    """Another process already holds the single-writer lock."""


class Database:
    def __init__(self, path: pathlib.Path | str, *, lock_path: pathlib.Path | str | None = None) -> None:
        self.path = pathlib.Path(path)
        self.lock_path = pathlib.Path(lock_path) if lock_path else self.path.with_name("service.lock")
        self._conn: sqlite3.Connection | None = None
        self._lock_file = None
        self._fts_available = False

    # -- lifecycle ---------------------------------------------------------
    def open(self) -> "Database":
        if self._conn is not None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._acquire_lock()
        conn = sqlite3.connect(
            str(self.path), timeout=10.0, isolation_level=None, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        self._conn = conn
        self._migrate()
        return self

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._lock_file is not None:
            try:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
            finally:
                self._lock_file.close()
                self._lock_file = None

    def __enter__(self) -> "Database":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database is not open")
        return self._conn

    # -- locking / migration ----------------------------------------------
    def _acquire_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:  # another holder
            handle.close()
            raise AlreadyRunning(f"single-writer lock is held: {self.lock_path}") from exc
        handle.seek(0)
        handle.truncate()
        handle.write("locked\n")
        handle.flush()
        self._lock_file = handle

    def _table_columns(self, table: str) -> set[str]:
        try:
            rows = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.Error:
            return set()
        return {str(row[1]) for row in rows}

    def _ensure_column(self, table: str, column: str, declaration: str) -> None:
        if table and self._table_exists(table) and column not in self._table_columns(table):
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _table_exists(self, table: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone() is not None

    def _pre_migrate_v4(self) -> None:
        """Upgrade v3 tables that need new columns or a wider primary key.

        ``projection_map`` was keyed by (memory_id, revision, engine); M4 adds
        target_id so an active and a candidate target can hold independent
        projections of the same revision at the same time.  M5b adds an
        optional ``legacy_metadata_json`` revision column for preserved legacy
        metadata (files, verified, confidence, session and original labels).
        """
        cols = self._table_columns("projection_map")
        if cols and "target_id" not in cols:
            self.conn.execute("DROP INDEX IF EXISTS ix_projection_status")
            self.conn.execute("ALTER TABLE projection_map RENAME TO projection_map_v3")
            self.conn.execute(
                "CREATE TABLE projection_map ("
                " memory_id TEXT NOT NULL, revision INTEGER NOT NULL, engine TEXT NOT NULL,"
                " target_id TEXT NOT NULL DEFAULT 'hindsight-primary', bank TEXT, document_id TEXT,"
                " status TEXT NOT NULL CHECK (status IN ('pending', 'indexed', 'deleted', 'failed', 'skipped')),"
                " projection_version INTEGER NOT NULL, indexed_at TEXT, last_error TEXT,"
                " PRIMARY KEY (memory_id, revision, engine, target_id),"
                " FOREIGN KEY (memory_id, revision) REFERENCES revisions (memory_id, revision))"
            )
            self.conn.execute(
                "INSERT INTO projection_map (memory_id, revision, engine, target_id, bank, document_id,"
                " status, projection_version, indexed_at, last_error)"
                " SELECT memory_id, revision, engine, 'hindsight-primary', bank, document_id,"
                " status, projection_version, indexed_at, last_error FROM projection_map_v3"
            )
            self.conn.execute("DROP TABLE projection_map_v3")
        self._ensure_column("engine_targets", "status", "TEXT NOT NULL DEFAULT 'active'")
        self._ensure_column("engine_targets", "release_id", "TEXT")
        self._ensure_column("engine_targets", "role", "TEXT NOT NULL DEFAULT 'primary'")
        self._ensure_column("engine_targets", "storage_id", "TEXT")
        self._ensure_column("engine_targets", "endpoint_id", "TEXT")
        self._ensure_column("engine_targets", "data_policy_json", "TEXT NOT NULL DEFAULT '{}'")
        self._ensure_column("engine_targets", "created_at", "TEXT")
        self._ensure_column("projection_jobs", "source_event_id", "TEXT")
        self._ensure_column("revisions", "legacy_metadata_json", "TEXT")

    def _post_migrate_v4(self) -> None:
        if not self._table_exists("engine_targets"):
            return
        rows = self.conn.execute(
            "SELECT t.target_id FROM engine_targets t LEFT JOIN target_watermarks w"
            " ON w.target_id = t.target_id WHERE w.target_id IS NULL"
        ).fetchall()
        if not rows:
            return
        head = int(self.conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM outbox").fetchone()[0])
        now = __import__("service.ids", fromlist=["utcnow"]).utcnow()
        for row in rows:
            self.conn.execute(
                "INSERT OR IGNORE INTO target_watermarks"
                " (target_id, baseline_seq, baseline_complete, rebuild_generation, head_seq, applied_seq, updated_at)"
                " VALUES (?, ?, 1, NULL, ?, ?, ?)",
                (row["target_id"], head, head, head, now),
            )

    def _execute_schema_script(self) -> None:
        """Execute schema.sql statement-by-statement without implicit COMMIT.

        ``executescript`` commits any open transaction first, which would make
        a v3 -> v4 migration only partially atomic.  Driving sqlite3 directly
        inside BEGIN IMMEDIATE keeps all DDL and data backfills in one commit.
        """
        text = _SCHEMA_FILE.read_text(encoding="utf-8")
        buffer = ""
        for line in text.splitlines(True):
            buffer += line
            if sqlite3.complete_statement(buffer):
                statement = buffer.strip()
                if statement:
                    self.conn.execute(statement)
                buffer = ""
        leftover = buffer.strip()
        if leftover:
            meaningful = [
                line for line in leftover.splitlines()
                if line.strip() and not line.strip().startswith("--")
            ]
            if meaningful:
                self.conn.execute(leftover)

    def _migrate(self) -> None:
        previous = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        # foreign_keys must be toggled outside a transaction; the rebuild of
        # projection_map and the schema backfill below then commit atomically.
        self.conn.execute("PRAGMA foreign_keys=OFF")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self._pre_migrate_v4()
                self._execute_schema_script()
                self._post_migrate_v4()
                self._migrate_fts(previous)
                violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise sqlite3.IntegrityError(
                        "foreign key violations after migration: " + str([tuple(v) for v in violations[:5]])
                    )
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")
        finally:
            self.conn.execute("PRAGMA foreign_keys=ON")

    # -- lexical index -----------------------------------------------------
    @property
    def fts_available(self) -> bool:
        return self._fts_available

    def _migrate_fts(self, previous: int) -> None:
        """Create the trigram FTS5 index when SQLite supports it, then backfill."""
        existed = (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'revision_fts'"
            ).fetchone()
            is not None
        )
        try:
            self.conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS revision_fts USING fts5("
                "memory_id UNINDEXED, revision UNINDEXED, tenant_id UNINDEXED,"
                " scope_id UNINDEXED, category UNINDEXED, text, tokenize='trigram')"
            )
        except sqlite3.OperationalError:
            self._fts_available = False
            return
        self._fts_available = True
        try:
            if previous < 2 or not existed or not self._fts_in_sync(self.conn):
                self.rebuild_fts(self.conn)
        except sqlite3.Error:
            self._fts_available = False

    def _fts_in_sync(self, conn: sqlite3.Connection) -> bool:
        expected = conn.execute(
            "SELECT m.memory_id, m.current_revision FROM memories m"
            " JOIN revisions r ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
            " WHERE m.deleted_at IS NULL AND m.projection_status IN ('active', 'conflict')"
            "   AND r.status = 'active' AND r.visibility = 'public' AND r.text != ''"
        ).fetchall()
        actual = conn.execute("SELECT memory_id, revision FROM revision_fts").fetchall()
        expected_keys = sorted((row["memory_id"], int(row["current_revision"])) for row in expected)
        actual_keys = sorted((row["memory_id"], int(row["revision"])) for row in actual)
        return expected_keys == actual_keys

    def rebuild_fts(self, conn: sqlite3.Connection) -> None:
        """Re-index the single current public revision of each active memory."""
        if not self._fts_available:
            return
        conn.execute("DELETE FROM revision_fts")
        rows = conn.execute(
            "SELECT m.memory_id, r.revision, m.tenant_id, m.scope_id, r.category, r.text FROM memories m"
            " JOIN revisions r ON r.memory_id = m.memory_id AND r.revision = m.current_revision"
            " WHERE m.deleted_at IS NULL AND m.projection_status IN ('active', 'conflict')"
            "   AND r.status = 'active' AND r.visibility = 'public' AND r.text != ''"
        ).fetchall()
        for row in rows:
            conn.execute(
                "INSERT INTO revision_fts (memory_id, revision, tenant_id, scope_id, category, text)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (row["memory_id"], row["revision"], row["tenant_id"], row["scope_id"], row["category"], row["text"]),
            )

    def index_revision(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        revision: int,
        tenant_id: str,
        scope_id: str,
        category: str,
        text: str,
        visibility: str,
    ) -> None:
        """Replace the FTS row for ``memory_id``; private text is never indexed."""
        if not self._fts_available:
            return
        conn.execute("DELETE FROM revision_fts WHERE memory_id = ?", (memory_id,))
        if visibility == "public" and text:
            conn.execute(
                "INSERT INTO revision_fts (memory_id, revision, tenant_id, scope_id, category, text)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (memory_id, revision, tenant_id, scope_id, category, text),
            )

    def remove_from_index(self, conn: sqlite3.Connection, memory_id: str) -> None:
        if not self._fts_available:
            return
        conn.execute("DELETE FROM revision_fts WHERE memory_id = ?", (memory_id,))

    # -- transactions ------------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    # -- inspection / backup ----------------------------------------------
    def is_fresh(self) -> bool:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()
        return int(row["n"]) == 0

    def integrity_check(self) -> bool:
        return self.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

    def backup(self, destination: pathlib.Path | str) -> dict:
        """Consistent online backup plus an integrity check and digest."""
        destination = pathlib.Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(destination))
        try:
            self.conn.backup(target)
            integrity = target.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            target.close()
        data = destination.read_bytes()
        return {
            "path": str(destination),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "integrity_ok": integrity == "ok",
        }

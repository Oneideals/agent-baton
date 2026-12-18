#!/usr/bin/env python3
"""FTS5 conversation search over local AI session transcripts (read-only adapters).

Reuses the 9-tool read-only transcript adapters in ``baton_transcripts``:

  discover_sessions(all_projects=True)  -> SessionDescriptor list
  load_transcript(tool, session_id)     -> CanonicalTranscript

Storage: a derived SQLite index at ``$AGENT_BATON_HOME/convo-index.sqlite3``
(override with ``BATON_CONVO_DB``):

  sessions(session_key, tool, session_id, cwd, title, updated_at, turn_count, indexed_at)
  turns(id, session_key, turn_no, role, ts, text)
  turns_fts  -- FTS5 external-content index on turns.text, tokenize=trigram

The index is derived data and can be deleted and rebuilt at any time
(``build_index(force=True)``).  Queries shorter than the trigram window
(< 3 chars) fall back to LIKE because the trigram tokenizer cannot match them.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import socket
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

import baton_transcripts as bt

DEFAULT_DB_NAME = "convo-index.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_key TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    session_id TEXT NOT NULL,
    cwd TEXT,
    title TEXT,
    updated_at TEXT,
    turn_count INTEGER,
    attachments INTEGER DEFAULT 0,
    indexed_at TEXT
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    turn_no INTEGER,
    role TEXT,
    ts TEXT,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_turns_session ON turns(session_key);
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
    text,
    content = 'turns',
    content_rowid = 'id',
    tokenize = 'trigram'
);
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
    INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TABLE IF NOT EXISTS ingestion_events (
    batch_id TEXT NOT NULL,
    session_key TEXT NOT NULL,
    tool TEXT NOT NULL,
    source_path TEXT,
    ingest_method TEXT NOT NULL DEFAULT 'local',
    device TEXT,
    turns INTEGER,
    chars INTEGER,
    captured_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, session_key)
);
"""


def default_db_path() -> pathlib.Path:
    override = os.environ.get("BATON_CONVO_DB")
    if override:
        return pathlib.Path(override).expanduser()
    root = pathlib.Path(os.environ.get("AGENT_BATON_HOME", "~/.agent-baton")).expanduser()
    return root / DEFAULT_DB_NAME


def _connect(db: pathlib.Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "attachments" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN attachments INTEGER DEFAULT 0")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cutoff_iso(days: int) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(days))
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _match_expr(q: str) -> str:
    """Build a safe FTS5 MATCH expression: quoted phrase per word, words ANDed."""
    parts = [p for p in (q or "").strip().split() if p]
    if not parts:
        raise ValueError("empty query")
    return " AND ".join('"' + p.replace('"', '""') + '"' for p in parts)


def _or_expr(q: str) -> str:
    """OR variant of ``_match_expr``: any word may match (fallback when AND has no hits)."""
    parts = [p for p in (q or "").strip().split() if p]
    if not parts:
        raise ValueError("empty query")
    return " OR ".join('"' + p.replace('"', '""') + '"' for p in parts)


def build_index(
    db: Optional[pathlib.Path] = None,
    *,
    tools: Optional[List[str]] = None,
    force: bool = False,
    max_chars_per_turn: int = 20000,
    limit: Optional[int] = None,
    progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Scan local sessions and (incrementally) write the FTS index.

    Returns a summary dict.  Sessions whose ``updated_at`` is unchanged are
    skipped unless ``force=True``.
    """
    db = pathlib.Path(db).expanduser() if db else default_db_path()
    t0 = time.time()
    conn = _connect(db)
    try:
        sessions = bt.discover_sessions(
            pathlib.Path.home(), tools=tools, all_projects=True, limit=10 ** 6
        )
        if limit is not None:
            sessions = sessions[:limit]

        known = {
            row[0]: row[1]
            for row in conn.execute("SELECT session_key, updated_at FROM sessions")
        }
        todo = [
            s for s in sessions
            if force or known.get(f"{s.tool}:{s.session_id}") != (s.updated_at or "")
        ]

        batch_id = "cb_" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S") + "_" + uuid.uuid4().hex[:6]
        device = socket.gethostname()
        indexed = 0
        turns = 0
        chars = 0
        errors = 0
        for i, s in enumerate(todo, 1):
            key = f"{s.tool}:{s.session_id}"
            try:
                tr = bt.load_transcript(s.tool, s.session_id, None, allow_outside_root=True)
            except Exception:  # noqa: BLE001 - one bad session must not stop the build
                errors += 1
                continue
            if tr is None:
                continue

            conn.execute("DELETE FROM turns WHERE session_key = ?", (key,))
            conn.execute(
                "INSERT OR REPLACE INTO sessions(session_key, tool, session_id, cwd, title,"
                " updated_at, turn_count, attachments, indexed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    key, s.tool, s.session_id, tr.cwd or s.cwd, tr.title or s.title,
                    s.updated_at or "", len(tr.turns),
                    int(getattr(tr.loss, "omitted_attachments", 0) or 0), _now_iso(),
                ),
            )
            sess_turns = 0
            sess_chars = 0
            for turn in tr.turns:
                if turn.role not in ("user", "assistant"):
                    continue
                text = (turn.text or "").strip()
                if not text:
                    continue
                if max_chars_per_turn and len(text) > max_chars_per_turn:
                    text = text[:max_chars_per_turn]
                conn.execute(
                    "INSERT INTO turns(session_key, turn_no, role, ts, text) VALUES (?,?,?,?,?)",
                    (key, turn.turn, turn.role, turn.ts or "", text),
                )
                turns += 1
                sess_turns += 1
                chars += len(text)
                sess_chars += len(text)
            conn.execute(
                "INSERT OR REPLACE INTO ingestion_events(batch_id, session_key, tool, source_path,"
                " ingest_method, device, turns, chars, captured_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (batch_id, key, s.tool, s.source_path or "", "local", device,
                 sess_turns, sess_chars, _now_iso()),
            )
            indexed += 1
            if progress and i % 100 == 0:
                progress(i, len(todo), turns)
            if i % 100 == 0:
                conn.commit()
        conn.commit()
        try:
            conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('optimize')")
            conn.commit()
        except sqlite3.Error:
            pass
        try:
            if conn.execute("PRAGMA freelist_count").fetchone()[0] > 2000:
                conn.execute("VACUUM")
                conn.commit()
        except sqlite3.Error:
            pass
        return {
            "db": str(db), "discovered": len(sessions), "indexed": indexed,
            "skipped": len(sessions) - len(todo), "turns": turns, "chars": chars,
            "errors": errors, "elapsed_s": round(time.time() - t0, 1),
            "batch_id": batch_id, "ingestions": indexed,
        }
    finally:
        conn.close()


def _like_fallback(
    conn: sqlite3.Connection, query: str, *, limit: int, tool: str = "", days: int = 0
) -> List[Dict[str, Any]]:
    """LIKE fallback for queries shorter than the trigram window (3 chars)."""
    sql = (
        "SELECT s.tool, s.title, t.role, t.ts, t.text, s.session_key"
        " FROM turns t JOIN sessions s ON s.session_key = t.session_key"
        " WHERE t.text LIKE ? ESCAPE '\\'"
    )
    params: List[Any] = ["%" + query.replace("%", "\\%").replace("_", "\\_") + "%"]
    if tool:
        sql += " AND s.tool = ?"
        params.append(tool)
    if days:
        sql += " AND t.ts >= ?"
        params.append(_cutoff_iso(days))
    sql += " ORDER BY t.ts DESC LIMIT ?"
    params.append(limit)
    out: List[Dict[str, Any]] = []
    for tool_, title, role, ts, text, key in conn.execute(sql, params):
        i = text.lower().find(query.lower())
        i = max(0, i)
        a = max(0, i - 60)
        b = min(len(text), i + len(query) + 80)
        snippet = ("…" if a else "") + text[a:b].replace("\n", " ") + ("…" if b < len(text) else "")
        out.append({
            "tool": tool_, "title": title or "", "role": role, "ts": ts,
            "snippet": snippet, "session_key": key,
        })
    return out


def search(
    query: str,
    *,
    db: Optional[pathlib.Path] = None,
    limit: int = 12,
    tool: str = "",
    days: int = 0,
) -> Dict[str, Any]:
    """Full-text search over indexed conversation turns.

    Returns {"hits": [...], "ms": float, "mode": "fts"|"fts-or"|"like"}.
    """
    db = pathlib.Path(db).expanduser() if db else default_db_path()
    conn = sqlite3.connect(str(db))
    q = (query or "").strip()
    if not q:
        conn.close()
        raise ValueError("empty query")
    t0 = time.time()
    rows: List[Dict[str, Any]] = []

    def _fts(expr: str) -> List[Dict[str, Any]]:
        sql = (
            "SELECT s.tool, s.title, t.role, t.ts,"
            "       snippet(turns_fts, 0, '⟪', '⟫', '…', 24), s.session_key"
            " FROM turns_fts"
            " JOIN turns t   ON t.id = turns_fts.rowid"
            " JOIN sessions s ON s.session_key = t.session_key"
            " WHERE turns_fts MATCH ?"
        )
        params: List[Any] = [expr]
        if tool:
            sql += " AND s.tool = ?"
            params.append(tool)
        if days:
            sql += " AND t.ts >= ?"
            params.append(_cutoff_iso(days))
        sql += " ORDER BY bm25(turns_fts) LIMIT ?"
        params.append(limit)
        out: List[Dict[str, Any]] = []
        for tool_, title, role, ts, snip, key in conn.execute(sql, params):
            out.append({
                "tool": tool_, "title": title or "", "role": role, "ts": ts,
                "snippet": snip or "", "session_key": key,
            })
        return out

    mode = "fts"
    if len(q.replace(" ", "")) >= 3:
        rows = _fts(_match_expr(q))
        # multi-word AND can be too strict (one rare word kills the hit): retry with OR
        if not rows and len(q.split()) > 1:
            rows = _fts(_or_expr(q))
            if rows:
                mode = "fts-or"
    else:
        mode = "like"
        rows = _like_fallback(conn, q, limit=limit, tool=tool, days=days)
    conn.close()
    return {"hits": rows, "ms": round((time.time() - t0) * 1000, 1), "mode": mode}


def recent(*, db: Optional[pathlib.Path] = None, days: int = 0, limit: int = 20) -> List[Dict[str, Any]]:
    db = pathlib.Path(db).expanduser() if db else default_db_path()
    conn = sqlite3.connect(str(db))
    sql = "SELECT tool, title, turn_count, updated_at, session_id, session_key FROM sessions"
    params: List[Any] = []
    if days:
        sql += " WHERE updated_at >= ?"
        params.append(_cutoff_iso(days))
    sql += " ORDER BY updated_at DESC LIMIT ?"
    params.append(limit)
    rows = [
        {"tool": r[0], "title": r[1] or "", "turn_count": r[2], "updated_at": r[3],
         "session_id": r[4], "session_key": r[5]}
        for r in conn.execute(sql, params)
    ]
    conn.close()
    return rows


def stats(*, db: Optional[pathlib.Path] = None) -> Dict[str, Any]:
    db = pathlib.Path(db).expanduser() if db else default_db_path()
    if not db.exists():
        return {"exists": False, "db": str(db)}
    conn = sqlite3.connect(str(db))
    out: Dict[str, Any] = {
        "exists": True,
        "db": str(db),
        "db_bytes": db.stat().st_size,
        "sessions": conn.execute("SELECT count(*) FROM sessions").fetchone()[0],
        "turns": conn.execute("SELECT count(*) FROM turns").fetchone()[0],
        "chars": conn.execute("SELECT coalesce(sum(length(text)),0) FROM turns").fetchone()[0],
        "attachments": conn.execute("SELECT coalesce(sum(attachments),0) FROM sessions").fetchone()[0],
        "by_tool": [
            {"tool": r[0], "sessions": r[1]}
            for r in conn.execute(
                "SELECT tool, count(*) FROM sessions GROUP BY tool ORDER BY 2 DESC"
            )
        ],
        "ingestions": conn.execute("SELECT count(*) FROM ingestion_events").fetchone()[0],
        "ingest_batches": conn.execute("SELECT count(DISTINCT batch_id) FROM ingestion_events").fetchone()[0],
        "last_batch": (conn.execute("SELECT batch_id FROM ingestion_events ORDER BY captured_at DESC LIMIT 1").fetchone() or [None])[0],
        "last_captured_at": (conn.execute("SELECT max(captured_at) FROM ingestion_events").fetchone() or [None])[0],
    }
    conn.close()
    return out


def export(
    *,
    path,
    db: Optional[pathlib.Path] = None,
    fmt: str = "jsonl",
    tool: str = "",
    days: int = 0,
    session_keys: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Export indexed conversations to a portable file (jsonl or markdown).

    ``session_keys`` (optional) restricts the export to those sessions (e.g. a
    search-result set); ``tool`` / ``days`` filter by tool / recency.
    """
    if fmt not in ("jsonl", "md"):
        raise ValueError("format must be jsonl or md")
    db = pathlib.Path(db).expanduser() if db else default_db_path()
    out_path = pathlib.Path(path).expanduser()
    conn = sqlite3.connect(str(db))
    sql = "SELECT session_key, tool, session_id, cwd, title, updated_at FROM sessions"
    conds: List[str] = []
    params: List[Any] = []
    if tool:
        conds.append("tool = ?")
        params.append(tool)
    if days:
        conds.append("updated_at >= ?")
        params.append(_cutoff_iso(days))
    if session_keys is not None:
        keys = list(dict.fromkeys(session_keys))
        if not keys:
            conn.close()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text("", encoding="utf-8")
            return {"path": str(out_path), "format": fmt, "sessions": 0,
                    "turns": 0, "bytes": 0}
        conds.append("session_key IN (%s)" % ",".join("?" * len(keys)))
        params.extend(keys)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY updated_at DESC"
    rows = conn.execute(sql, params).fetchall()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    n_sessions = 0
    n_turns = 0
    with open(out_path, "w", encoding="utf-8") as fh:
        if fmt == "md":
            fh.write("# Baton conversation export\n\n")
        for key, tool_, sid, cwd, title, updated in rows:
            turns = conn.execute(
                "SELECT role, ts, text FROM turns WHERE session_key = ? ORDER BY id", (key,)
            ).fetchall()
            if fmt == "jsonl":
                rec = {"session_key": key, "tool": tool_, "session_id": sid, "cwd": cwd,
                       "title": title or "", "updated_at": updated,
                       "turns": [{"role": r, "ts": t, "text": x} for r, t, x in turns]}
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            else:
                fh.write(f"## [{tool_}] {title or sid}\n\n")
                fh.write(f"- session: `{sid}`\n- updated: {updated}\n- cwd: `{cwd or ''}`\n\n")
                for r, t, x in turns:
                    fh.write(f"### {r} · {t}\n\n{x}\n\n")
            n_sessions += 1
            n_turns += len(turns)
    conn.close()
    return {"path": str(out_path), "format": fmt, "sessions": n_sessions,
            "turns": n_turns, "bytes": out_path.stat().st_size}

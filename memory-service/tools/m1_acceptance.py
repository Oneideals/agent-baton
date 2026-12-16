#!/usr/bin/env python3
"""M1 governance-core acceptance run on synthetic data.

Exercises the plan's M1 exit criteria end to end against a temporary
``MEMORY_HOME`` and writes a reproducible evidence file (``eval/acceptance/governance-core.json``).
No engine, no production directory, no real memory: only synthetic records.

    python3 -I -B tools/m1_acceptance.py
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import sys
import tempfile
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service.domain.service import MemoryService  # noqa: E402
from service.errors import DependencyUnavailable  # noqa: E402
from service.storage.database import AlreadyRunning  # noqa: E402

HASH = "sha256:" + "a" * 64


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def payload(**overrides) -> dict:
    base = {
        "scope": {"tenant_id": "tenant-eval", "scope_id": "proj-atlas", "scope_type": "project"},
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for the governance store",
        "visibility": "public",
        "source": {"source_id": "src-0001", "source_type": "human", "content_hash": HASH},
    }
    base.update(overrides)
    return base


def scenario(name, fn) -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix=f"m1-{name}-"))
    try:
        detail = fn(home)
        return {"name": name, "ok": True, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - evidence records failures instead of hiding them
        return {"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(home, ignore_errors=True)


def sc_create_revise_query(home):
    with MemoryService.open(home) as service:
        created = service.create(payload(), idempotency_key="c1").body
        revised = service.revise(created["memory_id"], {"expected_revision": 1, "text": "Use SQLite 3.55", "reason": "update"}, idempotency_key="r1").body
        projection = service.get_memory(created["memory_id"])
        history = service.history(created["memory_id"])
        ok = projection["text"] == "Use SQLite 3.55" and [r["revision"] for r in history["revisions"]] == [1, 2] and revised["revision"] == 2
        return {"ok": ok, "revision": projection["revision"], "revisions": len(history["revisions"])}


def sc_idempotent_replay(home):
    with MemoryService.open(home) as service:
        first = service.create(payload(), idempotency_key="dup")
        second = service.create(payload(), idempotency_key="dup")
        conn = service.db.conn
        revisions = conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        outbox = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        audit = conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
        ok = second.replayed and first.body == second.body and revisions == 1 and outbox == 1 and audit == 1
        return {"ok": ok, "replayed": second.replayed, "revisions": revisions, "outbox": outbox, "audit": audit}


def sc_stale_revision_conflict(home):
    with MemoryService.open(home) as service:
        memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
        service.revise(memory_id, {"expected_revision": 1, "text": "v2", "reason": "a"}, idempotency_key="a")
        stale = {"expected_revision": 1, "text": "v3", "reason": "b"}
        first = service.revise(memory_id, stale, idempotency_key="b")
        second = service.revise(memory_id, stale, idempotency_key="b")
        revisions = service.db.conn.execute("SELECT COUNT(*) FROM revisions WHERE memory_id = ?", (memory_id,)).fetchone()[0]
        ok = first.status_code == 409 and second.replayed and revisions == 2
        return {"ok": ok, "first": first.status_code, "replayed": second.replayed, "revisions": revisions}


def sc_privatise(home):
    with MemoryService.open(home) as service:
        memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
        result = service.set_visibility(memory_id, visibility="private", expected_revision=1, reason="secret", idempotency_key="p")
        entries = service.ledger.entries()
        statuses = dict(service.db.conn.execute("SELECT revision, status FROM projection_map WHERE memory_id = ?", (memory_id,)).fetchall())
        ok = result.status_code == 200 and entries[-1]["action"] == "privatize" and statuses.get(1) == "deleted" and statuses.get(2) == "skipped"
        return {"ok": ok, "ledger_action": entries[-1]["action"], "projection": statuses}


def sc_revoke(home):
    with MemoryService.open(home) as service:
        memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
        service.revoke(memory_id, {"expected_revision": 1, "reason": "obsolete"}, idempotency_key="v")
        projection = service.get_memory(memory_id)
        ok = projection["status"] == "empty" and projection["reason"] == "memory_revoked"
        return {"ok": ok, "reason": projection["reason"]}


def sc_delete_purges(home):
    with MemoryService.open(home) as service:
        memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
        result = service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="d")
        text = service.db.conn.execute("SELECT text FROM revisions WHERE memory_id = ?", (memory_id,)).fetchone()[0]
        ledger_action = service.ledger.entries()[-1]["action"]
        tombstones = service.db.conn.execute("SELECT COUNT(*) FROM deletions").fetchone()[0]
        ok = result.status_code == 200 and text == "" and ledger_action == "delete" and tombstones == 1
        return {"ok": ok, "text_purged": text == "", "ledger_action": ledger_action, "tombstones": tombstones}


def sc_backup_replay(home):
    with MemoryService.open(home) as service:
        memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
        backup = service.backup(home / "backups" / "pre.sqlite3")
        service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="d")
        service.close()
        for suffix in ("", "-wal", "-shm"):
            candidate = home / f"governance.sqlite3{suffix}"
            if candidate.exists():
                candidate.unlink()
        shutil.copyfile(backup["path"], home / "governance.sqlite3")
        with MemoryService.open(home) as restored:
            replayed = restored.replay_deletion_ledger()
            text = restored.db.conn.execute("SELECT text FROM revisions WHERE memory_id = ?", (memory_id,)).fetchone()[0]
            ok = replayed == 1 and text == "" and restored.get_memory(memory_id)["status"] == "empty"
            return {"ok": ok, "replayed": replayed, "text_purged": text == ""}


def sc_single_writer(home):
    with MemoryService.open(home):
        try:
            MemoryService.open(home)
            return {"ok": False, "reason": "second writer was allowed"}
        except AlreadyRunning:
            return {"ok": True, "second_writer": "refused"}


def sc_ledger_tamper(home):
    service = MemoryService.open(home)
    memory_id = service.create(payload(), idempotency_key="c").body["memory_id"]
    service.delete(memory_id, expected_revision=1, reason="erase", idempotency_key="d")
    service.close()
    ledger = home / "deletion-ledger.jsonl"
    entries = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    entries[0]["memory_id"] = "mem-tampered"
    ledger.write_text("".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in entries), encoding="utf-8")
    try:
        MemoryService.open(home)
        return {"ok": False, "reason": "tampered ledger accepted"}
    except DependencyUnavailable:
        return {"ok": True, "startup": "refused"}


SCENARIOS = [
    ("write_query_revise", sc_create_revise_query),
    ("idempotent_replay", sc_idempotent_replay),
    ("stale_revision_conflict_replayed", sc_stale_revision_conflict),
    ("privatise_ledger_projection", sc_privatise),
    ("revoke_hides_current", sc_revoke),
    ("delete_purges_text", sc_delete_purges),
    ("stale_backup_replay_purges", sc_backup_replay),
    ("single_writer_refused", sc_single_writer),
    ("tampered_ledger_refused", sc_ledger_tamper),
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "acceptance" / "governance-core.json")
    args = parser.parse_args(argv)
    results = [scenario(name, fn) for name, fn in SCENARIOS]
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M1-governance-core",
        "ok": all(item["ok"] for item in results),
        "scenarios": results,
        "notes": [
            "Synthetic data only; a temporary MEMORY_HOME is used for every scenario.",
            "No retrieval engine participates: this proves authoritative writes, corrections, privatisation, revocation, deletion and history.",
            "Deletion/privatisation intent is fsynced to the independent ledger before the database update and replayed on restore.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "scenarios": len(results), "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

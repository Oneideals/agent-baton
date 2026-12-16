"""Independent append-only deletion/privatisation ledger (M0.7.4, M1).

The ledger is the authority for deletion and privatisation intent.  It is
``fsync``-ed *before* the governance database is updated, so an acknowledged
deletion survives even if the database transaction (or the whole database file)
is lost.  On recovery the ledger is verified and replayed before serving.

Each ``*.jsonl`` entry carries the previous entry's hash and its own hash.  A
separate ``<ledger>.head`` file is the **independent anchor**: without it, a
ledger whose last complete line was removed would still verify against its own
truncated tail.  A missing, empty (without a genesis head), tail-truncated or
tampered ledger is rejected - recovery fails closed.

Only synthetic data is used by the tests.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
from typing import Any


class LedgerRejected(RuntimeError):
    """The ledger cannot prove deletion intent; refuse to serve."""

    def __init__(self, errors: list[str] | str) -> None:
        if isinstance(errors, str):
            errors = [errors]
        self.errors = list(errors)
        super().__init__("deletion ledger rejected: " + "; ".join(self.errors))


def head_path(ledger: pathlib.Path) -> pathlib.Path:
    return ledger.with_name(ledger.name + ".head")


def _fsync_directory(path: pathlib.Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _canonical(entry: dict[str, Any]) -> bytes:
    body = {key: value for key, value in entry.items() if key != "hash"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hash_entry(entry: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(entry)).hexdigest()


def read_head(ledger: pathlib.Path) -> dict[str, Any] | None:
    path = head_path(ledger)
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


def _write_head(ledger: pathlib.Path, seq: int, last_hash: str) -> None:
    path = head_path(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"seq": seq, "hash": last_hash}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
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


def read_ledger(ledger: pathlib.Path) -> list[dict[str, Any]]:
    if not ledger.exists():
        return []
    return [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def verify_ledger(ledger: pathlib.Path) -> list[str]:
    """Return a list of problems; an empty list means the ledger is trustworthy."""
    errors: list[str] = []
    head: dict[str, Any] | None = None
    try:
        head = read_head(ledger)
    except Exception as exc:  # noqa: BLE001 - a malformed anchor is a failure
        errors.append(f"ledger head unreadable: {exc}")

    if not ledger.exists():
        errors.append("deletion ledger missing")
        return errors

    try:
        entries = read_ledger(ledger)
    except Exception as exc:  # noqa: BLE001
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
        if entry.get("hash") != _hash_entry(entry):
            errors.append(f"entry {index}: hash mismatch")
        previous = entry.get("hash", "")

    if head is None:
        if not errors:
            errors.append("ledger head missing")
        return errors

    head_seq = head["seq"]
    head_hash = head["hash"]
    if head_seq > len(entries):
        errors.append(f"ledger truncated: head seq {head_seq} > entries {len(entries)}")
    elif head_seq == 0:
        if entries:
            errors.append("ledger head says empty but ledger has entries")
    elif entries[head_seq - 1].get("hash") != head_hash:
        errors.append("ledger head hash mismatch")
    return errors


class DeletionLedger:
    """Thin filesystem-backed ledger with an independent head anchor."""

    def __init__(self, path: pathlib.Path | str) -> None:
        self.path = pathlib.Path(path)

    @property
    def head(self) -> pathlib.Path:
        return head_path(self.path)

    def exists(self) -> bool:
        return self.path.exists() or self.head.exists()

    def initialize(self) -> None:
        """Create an explicit genesis ledger when none exists; verify if present."""
        if self.exists():
            errors = verify_ledger(self.path)
            if errors:
                raise LedgerRejected(errors)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600)
        _write_head(self.path, 0, "genesis")

    def append(self, entry: dict[str, Any]) -> dict[str, Any]:
        if not self.path.exists():
            if self.head.exists():
                raise LedgerRejected("deletion ledger missing but ledger head exists")
            self.initialize()
        errors = verify_ledger(self.path)
        if errors:
            raise LedgerRejected(errors)
        entries = read_ledger(self.path)
        previous = entries[-1]["hash"] if entries else "genesis"
        record = dict(entry)
        record["seq"] = len(entries) + 1
        record["prev_hash"] = previous
        record["hash"] = _hash_entry(record)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        _write_head(self.path, record["seq"], record["hash"])
        return record

    def entries(self) -> list[dict[str, Any]]:
        errors = verify_ledger(self.path)
        if errors:
            raise LedgerRejected(errors)
        return read_ledger(self.path)

    def verify(self) -> list[str]:
        return verify_ledger(self.path)

    def max_seq(self) -> int:
        entries = read_ledger(self.path)
        return entries[-1]["seq"] if entries else 0

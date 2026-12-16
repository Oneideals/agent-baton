"""Service facade that wires the database, deletion ledger and governance rules.

``MemoryService.open(home)`` follows the data-directory contract in V3.2 section 4:
a single ``$MEMORY_HOME`` holding ``governance.sqlite3``, ``deletion-ledger.jsonl``
and ``service.lock``.  Tests always pass a temporary home; the production default
is never touched.
"""
from __future__ import annotations

import pathlib

from service.domain.governance import Governance, WriteResult
from service.storage.database import Database
from service.storage.ledger import DeletionLedger


class MemoryService:
    def __init__(self, home: pathlib.Path, database: Database, ledger: DeletionLedger, governance: Governance) -> None:
        self.home = home
        self.db = database
        self.ledger = ledger
        self.governance = governance

    @classmethod
    def open(cls, home: pathlib.Path | str, *, db_name: str = "governance.sqlite3", ledger_name: str = "deletion-ledger.jsonl") -> "MemoryService":
        home = pathlib.Path(home)
        home.mkdir(parents=True, exist_ok=True)
        database = Database(home / db_name, lock_path=home / "service.lock").open()
        ledger = DeletionLedger(home / ledger_name)
        governance = Governance(database, ledger)
        try:
            governance.startup()
        except BaseException:
            database.close()
            raise
        return cls(home, database, ledger, governance)

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "MemoryService":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- proxies -----------------------------------------------------------
    def create(self, payload: dict, **kwargs) -> WriteResult:
        return self.governance.create(payload, **kwargs)

    def revise(self, memory_id: str, payload: dict, **kwargs) -> WriteResult:
        return self.governance.revise(memory_id, payload, **kwargs)

    def revoke(self, memory_id: str, payload: dict, **kwargs) -> WriteResult:
        return self.governance.revoke(memory_id, payload, **kwargs)

    def delete(self, memory_id: str, **kwargs) -> WriteResult:
        return self.governance.delete(memory_id, **kwargs)

    def set_visibility(self, memory_id: str, **kwargs) -> WriteResult:
        return self.governance.set_visibility(memory_id, **kwargs)

    def get_memory(self, memory_id: str) -> dict:
        return self.governance.get_memory(memory_id)

    def lookup(self, tenant_id: str, scope_id: str, key: str) -> dict:
        return self.governance.lookup(tenant_id, scope_id, key)

    def history(self, memory_id: str, **kwargs) -> dict:
        return self.governance.history(memory_id, **kwargs)

    def status(self) -> dict:
        return self.governance.status()

    def backup(self, destination: pathlib.Path | str | None = None) -> dict:
        if destination is None:
            destination = self.home / "backups" / "governance.sqlite3"
        return self.db.backup(destination)

    def replay_deletion_ledger(self) -> int:
        return self.governance.replay_deletion_ledger()

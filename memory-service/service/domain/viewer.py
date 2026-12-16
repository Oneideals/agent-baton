"""Authenticated viewer passed from the transport layer into retrieval."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Viewer:
    tenant_id: str
    can_read_private: bool = False
    scopes: frozenset[str] | None = None
    actor: str = "local"
    can_import: bool = False

    def allows_scope(self, scope_id: str) -> bool:
        return self.scopes is None or scope_id in self.scopes

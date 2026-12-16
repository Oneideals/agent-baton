"""Shared expectations for tests that run against the Memory API v1.

M6 keeps the public ``Store`` signatures and the legacy JSON *types*, but the
service owns memory truth, so a few values differ from the old JSONL store:

* ``tool`` is ``"memory-service"`` on the read path: the service records the
  writing ``source``, not the caller's tool name.
* ``verified``/``files`` are always ``False``/``[]``; the API v1 has no field
  for them (``remember`` rejects them explicitly).
* ``id`` is the per-revision service ``source_id``; ``score``/``evidence``/
  ``memory_id``/``revision`` are service-only extras on recall results.

Tests that mean "the memory I wrote is the memory I read" should compare
``memory_identity``, not the whole dict.
"""
from __future__ import annotations

# Fields that identify a memory across a write/read round trip.  They are also
# the legacy JSON fields the M5a acceptance snapshot pins.
IDENTITY_FIELDS = (
    "kind", "id", "summary", "memory_key", "category",
    "memory_status", "private", "project",
)


def memory_identity(event: dict) -> dict:
    """The stable identity of a memory event, without transport-only extras."""
    return {field: event.get(field) for field in IDENTITY_FIELDS}


def identities(events) -> list[dict]:
    return [memory_identity(event) for event in events]


def keys(events) -> list[str]:
    return [event.get("memory_key") for event in events]

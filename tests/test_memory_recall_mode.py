"""BATON recall uses semantic/hybrid search; startup context and exact-key paths stay lexical."""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store
from baton_memory_port import RECALL_SEARCH_MODE, make_port


def _capture_search_modes(monkeypatch):
    from clients import memory_client

    calls: list[dict] = []
    original = memory_client.MemoryClient.search

    def spy(self, payload):
        calls.append(dict(payload))
        return original(self, payload)

    monkeypatch.setattr(memory_client.MemoryClient, "search", spy)
    return calls


def test_recall_requests_hybrid_and_keeps_empty_query_and_automatic_context_lexical(
        tmp_path, monkeypatch):
    calls = _capture_search_modes(monkeypatch)
    store = Store(tmp_path / "state")
    store.remember("codex", "global-fact", "preference", "hybrid recall sentinel")
    calls.clear()

    events = store.recall("hybrid recall")
    assert [e["memory_key"] for e in events] == ["global-fact"]
    # The in-process test service has no Hindsight engine: the service returns
    # degraded lexical fallback, which BATON still consumes without an error.
    assert calls[-1]["mode"] == RECALL_SEARCH_MODE == "hybrid"

    calls.clear()
    assert store.recall("definitely-no-match-xyz") == []
    assert calls[-1]["mode"] == "hybrid"

    calls.clear()
    assert [e["memory_key"] for e in store.recall("")] == ["global-fact"]
    assert calls == []  # empty query lists active memories, no search request

    calls.clear()
    result = make_port(store).context(query="hybrid recall", limit=8)
    assert [item["key"] for item in result["items"]] == ["global-fact"]
    # V3.2 keeps the 200ms automatic startup context off synchronous semantics.
    assert calls[-1]["mode"] == "lexical"


def test_why_and_remember_key_lookups_stay_lexical(tmp_path, monkeypatch):
    calls = _capture_search_modes(monkeypatch)
    store = Store(tmp_path / "state")
    store.remember("codex", "global-fact", "preference", "hybrid recall sentinel")
    calls.clear()

    chain = store.why("global-fact")
    assert chain["key"] == "global-fact"
    assert calls and calls[-1]["mode"] == "lexical"

    calls.clear()
    store.remember("codex", "global-fact", "preference", "hybrid recall sentinel v2")
    assert calls and calls[-1]["mode"] == "lexical"
    assert store.recall("hybrid recall sentinel")[0]["summary"].endswith("v2")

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


def test_no_query_project_recall_and_context_prioritize_project_over_global_recency(tmp_path):
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    store = Store(tmp_path / "state")
    # Seed old project facts first, then many newer global facts. Pure recency
    # would fill every startup slot with unrelated global memory.
    for i in range(10):
        store.remember("codex", f"project-{i:02d}", "project", f"project fact {i}", project=repo)
    for i in range(12):
        store.remember("codex", f"global-{i:02d}", "preference", f"global fact {i}")

    recalled = store.recall("", project=repo, limit=8)
    keys = [event["memory_key"] for event in recalled]
    assert len(keys) == 8
    assert sum(key.startswith("project-") for key in keys) == 6
    assert sum(key.startswith("global-") for key in keys) == 2
    assert keys[0].startswith("project-") and keys[1].startswith("project-")
    assert keys[2].startswith("global-")

    result = make_port(store).context(project=repo, limit=8, max_chars=16000)
    context_keys = [item["key"] for item in result["items"]]
    assert len(context_keys) == 8
    assert sum(key.startswith("project-") for key in context_keys) == 6
    assert sum(key.startswith("global-") for key in context_keys) == 2
    assert context_keys[0].startswith("project-")
    assert result["truncated"] is True

    # A smaller limit still keeps project facts ahead of global recency.
    small = [event["memory_key"] for event in store.recall("", project=repo, limit=5)]
    assert [k.split("-")[0] for k in small] == ["project", "project", "global", "project", "project"]

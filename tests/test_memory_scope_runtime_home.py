"""A project's runtime home must not be registered as its own memory alias.

``~/.agent-baton`` used to be a symlink to the project that owned it, so it
was legitimately recorded in ``old_projects``.  Once the runtime home became a
real directory (2026-12-16) that spelling is no longer the project root, so
``_source_conflicts`` correctly rejects it and doctor reports the metadata as
invalid — which in turn stops the remaining legacy scopes from being mapped.

These tests pin the rule: a scope whose spelling resolves to a different
existing directory is a conflict, and dropping such a stale alias leaves the
metadata valid and the project's current scope intact.
"""
from __future__ import annotations

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store  # noqa: E402
from baton_memory_migration import problems  # noqa: E402


def _project(tmp_path: pathlib.Path) -> pathlib.Path:
    project = tmp_path / "project"
    (project / ".agent-baton").mkdir(parents=True)
    (project / ".agent-baton" / "events.jsonl").write_bytes(b"")
    return project


def _metadata(project: pathlib.Path, *, project_field: str, aliases: list[str]) -> None:
    path = project / ".agent-baton" / "memory-scopes.json"
    path.write_text(json.dumps({
        "version": 1,
        "project": project_field,
        "old_projects": aliases,
        "updated_at": "2026-12-16T00:00:00Z",
        "scope_id": "proj_c36c5a448837874e75b521e1",
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    path.chmod(0o600)


def test_runtime_home_that_is_no_longer_the_project_is_a_conflict(tmp_path):
    project = _project(tmp_path)
    runtime_home = tmp_path / "runtime-home"
    runtime_home.mkdir()
    _metadata(project, project_field=str(project), aliases=[str(runtime_home)])

    store = Store(tmp_path / "state")
    reported = problems(store, project)

    assert any("invalid memory scope metadata" in item for item in reported)
    assert any("memory scope source exists or equals current project" in item
               for item in reported)


def test_removing_the_stale_alias_restores_valid_metadata(tmp_path):
    project = _project(tmp_path)
    runtime_home = tmp_path / "runtime-home"
    runtime_home.mkdir()
    _metadata(project, project_field=str(project), aliases=[str(runtime_home)])

    store = Store(tmp_path / "state")
    assert problems(store, project)

    _metadata(project, project_field=str(project), aliases=[])
    assert problems(store, project) == []


def test_absent_alias_spelling_does_not_conflict(tmp_path):
    """A spelling that no longer exists anywhere is harmless and stays valid."""
    project = _project(tmp_path)
    _metadata(project, project_field=str(project),
              aliases=[str(tmp_path / "long-gone-checkout")])

    store = Store(tmp_path / "state")
    assert problems(store, project) == []


def test_alias_resolving_to_the_project_itself_is_still_allowed(tmp_path):
    project = _project(tmp_path)
    link = tmp_path / "legacy-name"
    link.symlink_to(project)
    _metadata(project, project_field=str(project), aliases=[str(link)])

    store = Store(tmp_path / "state")
    assert problems(store, project) == []


def test_events_retargeted_to_the_project_stop_being_unmapped(tmp_path):
    project = _project(tmp_path)
    _metadata(project, project_field=str(project), aliases=[])
    legacy = str(tmp_path / "old-home")
    events = project / ".agent-baton" / "events.jsonl"
    events.write_text(json.dumps({"kind": "memory", "memory_key": "k",
                                  "project": legacy}) + "\n", encoding="utf-8")

    store = Store(tmp_path / "state")
    assert any("unmapped memory scope" in item for item in problems(store, project))

    events.write_text(json.dumps({"kind": "memory", "memory_key": "k",
                                  "project": str(project)}) + "\n", encoding="utf-8")
    assert problems(store, project) == []

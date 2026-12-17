"""A migration alias the identity was never granted is skipped, not fatal.

Production grants are built from the *current* project scope ids
(``deployment/client_exec.py`` + ``tools/m6_preflight_rehearsal.py``), so a
project that was moved keeps an alias in ``memory-scopes.json`` that no grant
carries.  The port used to put every alias in the read scope list and let
``_require_authorized`` reject the whole read, which made 13 of 33 registered
projects unreadable in production while this suite stayed green: the default
fixture leaves ``BATON_MEMORY_SCOPES`` unset, i.e. an unrestricted identity.

These tests pin the real grant.  They also pin the boundary: a *requested*
project scope that is not authorized must still fail closed, and skipping an
alias must never make its memory readable.
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store
from baton_memory_port import MemoryPortForbidden, make_port, project_scope_id


def _init(project):
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
    state = project / ".agent-baton"
    state.mkdir(exist_ok=True)
    (state / "events.jsonl").write_bytes(b"")


def _global(store):
    return make_port(store).global_scope()["scope_id"]


@pytest.fixture
def moved_project():
    """A project moved off a host whose scope still holds its memory.

    Seeding and migration run unrestricted, exactly as they did inside the
    change window; the grant is narrowed afterwards, which is the production
    steady state.
    """
    with tempfile.TemporaryDirectory(prefix="baton-alias-auth-") as tmp:
        base = pathlib.Path(tmp).resolve()
        store = Store(base / "state")
        project = base / "new" / "repo"
        old_path = base / "old" / "repo"
        for path in (project, old_path):
            _init(path)
        store.register_project(project)
        store.register_project(old_path)
        memory = store.remember("test", "legacy", "lesson", "database readonly snapshot",
                                project=old_path)
        # The old host is gone before the merge; only the alias migrate
        # publishes makes its memory addressable through the project again.
        shutil.rmtree(old_path)
        store.unregister_project(old_path)
        report = store.migrate_memory_scope(project, str(old_path), apply=True)
        assert report["applied"]
        yield store, project, memory, project_scope_id(old_path)


def test_alias_outside_the_grant_is_skipped_instead_of_failing_the_read(
        moved_project, client_scope_grant):
    store, project, memory, alias_scope = moved_project
    client_scope_grant([_global(store), project_scope_id(project)])
    # The read must not raise: the alias is absent from the grant and the
    # requested project scope is authorized.
    recalled = store.recall(project=project)
    # Skipping the alias is not widening the grant: its memory stays invisible.
    assert [event["id"] for event in recalled] == []
    assert memory["id"] not in {event["id"] for event in recalled}


def test_alias_inside_the_grant_still_restores_the_memory(
        moved_project, client_scope_grant):
    store, project, memory, alias_scope = moved_project
    client_scope_grant([_global(store), project_scope_id(project), alias_scope])
    recalled = store.recall(project=project)
    assert [event["id"] for event in recalled] == [memory["id"]]


def test_unauthorized_requested_project_scope_still_fails_closed(
        moved_project, client_scope_grant):
    store, project, memory, alias_scope = moved_project
    # Grant the alias but not the project the caller actually asked for.
    client_scope_grant([_global(store), alias_scope])
    with pytest.raises(MemoryPortForbidden):
        store.recall(project=project)


def test_doctor_warns_about_the_unauthorized_alias_without_failing(moved_project,
                                                                   client_scope_grant):
    store, project, memory, alias_scope = moved_project
    client_scope_grant([_global(store), project_scope_id(project)])
    notes = store.doctor_warnings()
    reported = [n for n in notes if "unauthorized memory scope alias" in n]
    assert reported, notes
    assert any(str(project) in n and alias_scope in n for n in reported)
    # A healthy moved project must not fail doctor: its non-zero exit is a
    # failure signal for the launchd job, not a request for attention.
    assert not [p for p in store.doctor() if "memory scope alias" in p]


def test_no_warning_when_the_alias_is_granted(moved_project, client_scope_grant):
    store, project, memory, alias_scope = moved_project
    client_scope_grant([_global(store), project_scope_id(project), alias_scope])
    assert not [n for n in store.doctor_warnings() if "memory scope alias" in n]


def test_empty_scope_grant_denies_all_scopes(moved_project, client_scope_grant):
    """A token with scopes=[] exports an empty grant and must deny everything."""
    store, project, memory, alias_scope = moved_project
    client_scope_grant([])
    port = make_port(store)
    assert port.allowed_scope_ids == frozenset()
    with pytest.raises(MemoryPortForbidden):
        store.recall(project=project)

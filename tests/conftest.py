"""Run the M6 test suite against a real in-process memory service.

M6 routes every memory call (remember/recall/why/active_memories/timeline/
context) through ``baton_memory_port`` to the Memory API v1.  The service is
service-only by design, so a test that expects an empty JSONL store to be the
source of truth would be asserting the legacy behaviour that M6 removed.

This fixture starts the real loopback service (stdlib HTTP, temp home, temp
0600 token file) for every test and points BATON_MEMORY_* at it.  Tests keep
their public ``Store`` signatures; only the storage underneath changes.

The service root comes from ``BATON_MEMORY_SERVICE_ROOT`` or, when that is
unset, from the ``memory-service/`` checkout inside this monorepo (or, for a
standalone layout, a ``memory-service`` checkout next to this repository).
There is no hard-coded home path.  When no checkout is found, the tests that
need the service are skipped with an explicit reason rather than failing with
an opaque port error.
"""
import contextlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import types
import urllib.parse

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _candidate_roots():
    """Every place a memory-service checkout may live, most specific first.

    An explicit ``BATON_MEMORY_SERVICE_ROOT`` is authoritative: if it is set
    but does not contain a checkout, that is a misconfiguration and must not be
    papered over by silently falling back to a sibling directory.  Only when the
    variable is unset do the sibling and nested locations apply.
    """
    explicit = os.environ.get("BATON_MEMORY_SERVICE_ROOT")
    if explicit:
        yield pathlib.Path(explicit).expanduser()
        return
    # Merged monorepo: <baton>/memory-service
    yield REPO_ROOT / "memory-service"
    # Standalone layout: <infra>/agent-baton + <infra>/memory-service
    yield REPO_ROOT.parent / "memory-service"


def _service_root():
    for candidate in _candidate_roots():
        if (candidate / "clients" / "memory_client.py").is_file():
            return candidate.resolve()
    return None


ROOT = _service_root()
if ROOT is not None:
    sys.path.insert(0, str(ROOT))


def memory_service_address():
    """The (host, port) the fixture started, or None outside a test."""
    url = os.environ.get("BATON_MEMORY_URL") or ""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url)
    try:
        return parsed.hostname, int(parsed.port)
    except (TypeError, ValueError):
        return None


def is_memory_service_target(target):
    """True only for the loopback memory service this fixture started.

    M6 routes every memory read/write through the local Memory API v1, so a
    test that means "no network" must still let the port reach its own
    loopback service.  Everything else -- Hindsight, any remote host -- stays
    forbidden.
    """
    address = memory_service_address()
    if address is None:
        return False
    host = port = None
    if isinstance(target, tuple) and len(target) >= 2:
        host, port = target[0], target[1]
    elif isinstance(target, str):
        parsed = urllib.parse.urlsplit(target)
        host, port = parsed.hostname, parsed.port
    else:
        full = getattr(target, "full_url", None)
        if isinstance(full, str):
            parsed = urllib.parse.urlsplit(full)
            host, port = parsed.hostname, parsed.port
    if host is None or port is None:
        return False
    try:
        return (str(host), int(port)) == address
    except (TypeError, ValueError):
        return False


@contextlib.contextmanager
def _start_service(monkeypatch):
    """Start one real service and point BATON_MEMORY_* at it."""
    if ROOT is None:
        yield None
        return
    from service.api.app import TokenRegistry
    from service.api.server import build_server

    tmp = tempfile.TemporaryDirectory(prefix="baton-memory-svc-")
    try:
        home = pathlib.Path(tmp.name) / "home"
        home.mkdir()
        token = "t" * 32
        token_path = pathlib.Path(tmp.name) / "tokens.json"
        token_path.write_text(
            json.dumps(
                {
                    "tokens": [
                        {
                            "token": token,
                            "tenant_id": "local",
                            "can_read_private": True,
                            "actor": "test",
                        }
                    ]
                }
            )
        )
        os.chmod(token_path, 0o600)
        server = build_server(home, TokenRegistry.from_file(token_path), host="127.0.0.1", port=0)
        # The service writes one redacted request line per call to its module's
        # sys.stderr.  Several tests assert exact captured stderr, so give the
        # server module its own sink instead of the process stream.
        from service.api import server as server_module

        original_sys = server_module.sys
        server_module.sys = types.SimpleNamespace(
            stderr=open(pathlib.Path(tmp.name) / "service.log", "w", encoding="utf-8")
        )
        thread = threading.Thread(
            target=lambda: server.serve_forever(poll_interval=0.01), daemon=True
        )
        thread.start()
        host, port = server.server_address[:2]
        monkeypatch.setenv("BATON_MEMORY_BACKEND", "service")
        monkeypatch.setenv("BATON_MEMORY_URL", f"http://{host}:{port}")
        monkeypatch.setenv("BATON_MEMORY_TOKEN", token)
        monkeypatch.setenv("BATON_MEMORY_TENANT", "local")
        monkeypatch.setenv("BATON_MEMORY_SERVICE_ROOT", str(ROOT))
        monkeypatch.delenv("BATON_MEMORY_SCOPES", raising=False)
        try:
            yield server
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            server_module.sys = original_sys
            if server.service is not None:
                server.service.close()
    finally:
        tmp.cleanup()


@pytest.fixture(autouse=True)
def memory_service(monkeypatch):
    """A fresh Memory API v1 instance per test, reachable at BATON_MEMORY_URL.

    M6 made the service the only storage backend.  The fixture stays autouse so
    every test that touches a memory path gets the environment; when no
    checkout is available it yields ``None`` and the port raises its explicit
    "not configured" error.  ``pytest_runtest_makereport`` below turns exactly
    that error into a skip, so a machine without the service checkout runs
    everything that does not need it instead of failing 100+ tests.
    """
    with _start_service(monkeypatch) as server:
        yield server


@pytest.fixture(autouse=True)
def clean_ambient_git_editor(monkeypatch):
    """Keep direct hook invocations independent of the runner's GIT_EDITOR.

    Git exports GIT_EDITOR to real hooks (``:`` without an editor, the editor
    value with one), and the commit-message hooks key their ``#``-comment
    cleanup semantics off it.  Tests that call ``hooks/commit-msg`` directly do
    not run under Git, so an inherited GIT_EDITOR (for example ``true`` in a
    harness shell) would flip them into editor cleanup mode.  Clear it here;
    tests that exercise a hook mode pass it explicitly to the subprocess.
    """
    monkeypatch.delenv("GIT_EDITOR", raising=False)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Report a missing memory-service checkout as a skip, not a failure.

    Only the port's own "not configured" error is converted: a genuine bug in a
    memory test still fails.  This keeps CI honest on a repository that does
    not (and cannot) contain the private service checkout.
    """
    outcome = yield
    report = outcome.get_result()
    if ROOT is not None or report.when != "call" or not report.failed:
        return
    longrepr = report.longreprtext if hasattr(report, "longreprtext") else str(report.longrepr)
    if "memory service client is not configured" in longrepr:
        report.outcome = "skipped"
        report.longrepr = (
            f"{item.nodeid}\n"
            "Skipped: memory-service checkout not found. Set BATON_MEMORY_SERVICE_ROOT "
            "or place a memory-service checkout under this repository."
        )


# Modules that only exercise the memory service: every test drives the CLI or
# the MCP server, both of which refuse to start without a configured service.
# Marking them here is the only reliable point: a subprocess failure surfaces
# as a bare "AssertionError: 2 != 0" with no stderr in the report.
_SERVICE_ONLY_MODULES = frozenset({
    "test_memory_alias_authorization",
    "test_memory_recall_mode",
    "test_memory_migration",
    "test_daily_review",
    "test_agent_context",
    "test_cli",
    "test_eval",
    "test_mcp",
    "test_lifecycle_hooks",
    "test_checkpoint_ref",
    "test_core",
    "test_optimizations",
    "test_observability",
    "test_fleet",
    "test_handoff_bundle",
    "test_audit_fixes",
})


def pytest_collection_modifyitems(config, items):
    """Skip service-only tests when no memory-service checkout is available."""
    if ROOT is not None:
        return
    skip = pytest.mark.skip(
        reason="memory-service checkout not found; set BATON_MEMORY_SERVICE_ROOT "
               "or place a memory-service checkout under this repository"
    )
    for item in items:
        if item.module.__name__.split(".")[-1] in _SERVICE_ONLY_MODULES:
            item.add_marker(skip)


@pytest.fixture
def client_scope_grant(monkeypatch):
    """Narrow the client to an explicit scope grant, as production does.

    The default fixture leaves ``BATON_MEMORY_SCOPES`` unset, which the port
    reads as an unrestricted identity.  Production builds that variable from
    the *current* project scope ids (``deployment/client_exec.py``), so a
    test that never narrows the client cannot see an authorization bug.
    Call with a scope-id iterable to narrow, or ``None`` to restore.
    """
    def grant(scopes):
        if scopes is None:
            monkeypatch.delenv("BATON_MEMORY_SCOPES", raising=False)
        else:
            monkeypatch.setenv("BATON_MEMORY_SCOPES", ",".join(scopes))
    return grant

"""Run the M6 test suite against a real in-process memory service.

M6 routes every memory call (remember/recall/why/active_memories/timeline/
context) through ``baton_memory_port`` to the Memory API v1.  The service is
service-only by design, so a test that expects an empty JSONL store to be the
source of truth would be asserting the legacy behaviour that M6 removed.

This fixture starts the real loopback service (stdlib HTTP, temp home, temp
0600 token file) for every test and points BATON_MEMORY_* at it.  Tests keep
their public ``Store`` signatures; only the storage underneath changes.

The service root is the sibling ``memory-service`` checkout (or
``BATON_MEMORY_SERVICE_ROOT``).  When it cannot be found the fixture yields
``None`` and the port raises its explicit "not configured" error, so the
failure stays visible instead of silently falling back to legacy JSONL.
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
import warnings

import pytest


def _service_root():
    for candidate in (
        os.environ.get("BATON_MEMORY_SERVICE_ROOT"),
        "/Users/jerrycheng/Documents/Infra/memory-service",
    ):
        if candidate and (pathlib.Path(candidate) / "clients" / "memory_client.py").is_file():
            return pathlib.Path(candidate).resolve()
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
    loopback service.  Everything else -- the semantic/text3 backends, any
    remote host -- stays forbidden.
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
        warnings.warn(
            "memory-service checkout not found; M6 tests need BATON_MEMORY_SERVICE_ROOT",
            RuntimeWarning,
            stacklevel=2,
        )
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
    """A fresh Memory API v1 instance per test, reachable at BATON_MEMORY_URL."""
    with _start_service(monkeypatch) as server:
        yield server


@pytest.fixture
def client_scope_grant(monkeypatch):
    """Narrow the client to an explicit scope grant, as production does.

    The default fixture leaves ``BATON_MEMORY_SCOPES`` unset, which the port
    reads as an unrestricted identity.  Production builds that variable from
    the *current* project scope ids (``deployment/m6_client_exec.py``), so a
    test that never narrows the client cannot see an authorization bug.
    Call with a scope-id iterable to narrow, or ``None`` to restore.
    """
    def grant(scopes):
        if scopes is None:
            monkeypatch.delenv("BATON_MEMORY_SCOPES", raising=False)
        else:
            monkeypatch.setenv("BATON_MEMORY_SCOPES", ",".join(scopes))
    return grant

"""Layout discovery for the memory service used by the test suite.

The monorepo ships ``memory-service/`` inside this repository, so the normal
CI checkout finds it without any environment variable.  The discovery helpers
also keep a standalone layout working (``<infra>/agent-baton`` beside
``<infra>/memory-service``) and degrade gracefully when no checkout is present.

These tests pin the contract:

* an explicit ``BATON_MEMORY_SERVICE_ROOT`` is authoritative;
* the in-repo ``memory-service/`` checkout wins over a stale standalone sibling;
* the standalone sibling is still discovered when the in-repo tree is absent;
* when no checkout exists, only the service-only modules are skipped;
* ``baton_memory_port`` itself finds the in-repo checkout without an env var.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import re
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests" / "conftest.py"


def _load_conftest(monkeypatch, service_root=None, *, set_env=True):
    """Import tests/conftest.py in isolation with a chosen environment."""
    if set_env:
        monkeypatch.setenv("BATON_MEMORY_SERVICE_ROOT", str(service_root))
    else:
        monkeypatch.delenv("BATON_MEMORY_SERVICE_ROOT", raising=False)
    spec = importlib.util.spec_from_file_location("_ci_conftest", CONFTEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_checkout(path: pathlib.Path) -> pathlib.Path:
    (path / "clients").mkdir(parents=True)
    (path / "clients" / "memory_client.py").write_text("", encoding="utf-8")
    return path


class _Item:
    """Minimal stand-in for a collected pytest item."""

    def __init__(self, module_name):
        self.module = type("M", (), {"__name__": module_name})()
        self.markers = []

    def add_marker(self, marker):
        self.markers.append(marker)


def test_no_hardcoded_home_path_in_conftest():
    text = CONFTEST.read_text(encoding="utf-8")
    assert not re.search(r"/Users/[^/\s\"']+/", text), (
        "conftest must not hard-code a home path; CI cannot have it"
    )


def test_nested_checkout_wins_over_sibling(tmp_path, monkeypatch):
    baton = tmp_path / "agent-baton"
    nested = _make_checkout(baton / "memory-service")
    _make_checkout(tmp_path / "memory-service")
    module = _load_conftest(monkeypatch, set_env=False)
    monkeypatch.setattr(module, "REPO_ROOT", baton)
    assert module._service_root() == nested.resolve()


def test_sibling_checkout_is_a_candidate(tmp_path, monkeypatch):
    baton = tmp_path / "agent-baton"
    baton.mkdir()
    sibling = _make_checkout(tmp_path / "memory-service")
    module = _load_conftest(monkeypatch, set_env=False)
    monkeypatch.setattr(module, "REPO_ROOT", baton)
    assert module._service_root() == sibling.resolve()


def test_explicit_env_wins(tmp_path, monkeypatch):
    explicit = _make_checkout(tmp_path / "explicit")
    _make_checkout(tmp_path / "agent-baton" / "memory-service")
    module = _load_conftest(monkeypatch, explicit)
    monkeypatch.setattr(module, "REPO_ROOT", tmp_path / "agent-baton")
    assert module._service_root() == explicit.resolve()


def test_missing_service_skips_service_only_modules(tmp_path, monkeypatch):
    absent = tmp_path / "no-such-checkout"
    module = _load_conftest(monkeypatch, absent)
    assert module._service_root() is None

    items = [
        _Item("test_cli"),
        _Item("test_memory_migration"),
        _Item("test_verify_production_tree"),  # does not need the service
    ]
    module.pytest_collection_modifyitems(None, items)

    skipped = {item.module.__name__ for item in items if item.markers}
    assert skipped == {"test_cli", "test_memory_migration"}
    assert not items[2].markers, "unrelated tests must keep running"


def test_present_service_skips_nothing(tmp_path, monkeypatch):
    present = _make_checkout(tmp_path / "memory-service")
    module = _load_conftest(monkeypatch, present)
    items = [_Item("test_cli"), _Item("test_memory_migration")]
    module.pytest_collection_modifyitems(None, items)

    assert not any(item.markers for item in items), "a present service must not skip"


def test_memory_port_locates_the_in_repo_checkout_without_env():
    """Production discovery (no conftest env) finds <repo>/memory-service."""
    env = dict(os.environ)
    env.pop("BATON_MEMORY_SERVICE_ROOT", None)
    env.pop("BATON_MEMORY_BACKEND", None)
    env["PYTHONPATH"] = str(ROOT / "lib")
    result = subprocess.run(
        [
            sys.executable, "-c",
            "import baton_memory_port as p; print(p._locate_memory_service())",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert pathlib.Path(result.stdout.strip()) == (ROOT / "memory-service").resolve()


def test_ci_style_run_without_service_exits_clean(tmp_path):
    """End-to-end: the real suite must not fail when the service is absent."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_verify_production_tree.py", "-q"],
        cwd=ROOT,
        env={**os.environ, "BATON_MEMORY_SERVICE_ROOT": str(tmp_path / "absent")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]

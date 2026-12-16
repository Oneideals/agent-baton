"""The suite must stay runnable on a checkout that has no memory-service.

CI checks out only this repository, so the private ``memory-service`` tree is
never present there.  M6 made that service the only storage backend, which
means the tests that exercise memory must be skipped with a clear reason
instead of failing 100+ assertions with an opaque port error.

These tests pin the two halves of that contract:

* the service root is discovered from the environment or a sibling checkout,
  never from a hard-coded home path;
* when it is missing, the service-only modules are marked skipped and the rest
  of the suite is untouched.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFTEST = ROOT / "tests" / "conftest.py"


def _load_conftest(monkeypatch, service_root):
    """Import tests/conftest.py in isolation with a chosen service root."""
    monkeypatch.setenv("BATON_MEMORY_SERVICE_ROOT", str(service_root))
    spec = importlib.util.spec_from_file_location("_ci_conftest", CONFTEST)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Item:
    """Minimal stand-in for a collected pytest item."""

    def __init__(self, module_name):
        self.module = type("M", (), {"__name__": module_name})()
        self.markers = []

    def add_marker(self, marker):
        self.markers.append(marker)


def test_no_hardcoded_home_path_in_conftest():
    text = CONFTEST.read_text(encoding="utf-8")
    assert "/Users/jerrycheng" not in text, (
        "conftest must not hard-code a home path; CI cannot have it"
    )


def test_sibling_checkout_is_a_candidate(tmp_path, monkeypatch):
    # A directory that looks like a memory-service checkout.
    fake = tmp_path / "memory-service"
    (fake / "clients").mkdir(parents=True)
    (fake / "clients" / "memory_client.py").write_text("", encoding="utf-8")
    monkeypatch.delenv("BATON_MEMORY_SERVICE_ROOT", raising=False)

    module = _load_conftest(monkeypatch, fake)
    assert module._service_root() == fake.resolve()


def test_explicit_env_wins(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit"
    (explicit / "clients").mkdir(parents=True)
    (explicit / "clients" / "memory_client.py").write_text("", encoding="utf-8")

    module = _load_conftest(monkeypatch, explicit)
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
    present = tmp_path / "memory-service"
    (present / "clients").mkdir(parents=True)
    (present / "clients" / "memory_client.py").write_text("", encoding="utf-8")

    module = _load_conftest(monkeypatch, present)
    items = [_Item("test_cli"), _Item("test_memory_migration")]
    module.pytest_collection_modifyitems(None, items)

    assert not any(item.markers for item in items), "a present service must not skip"


def test_ci_style_run_without_service_exits_clean(tmp_path):
    """End-to-end: the real suite must not fail when the service is absent."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_verify_production_tree.py", "-q"],
        cwd=ROOT,
        env={**__import__("os").environ, "BATON_MEMORY_SERVICE_ROOT": str(tmp_path / "absent")},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]

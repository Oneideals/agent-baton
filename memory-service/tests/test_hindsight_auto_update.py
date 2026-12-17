"""The Hindsight auto-update must fail closed and never touch the live engine."""
from __future__ import annotations

import json
import pathlib
import shutil
import tempfile
import unittest
import zipfile
from unittest import mock

from tools import hindsight_auto_update as auto


def wheel_bytes(*, version: str, routes: list[str]) -> bytes:
    """A minimal wheel shaped like the real one: version plus @app routes."""
    import io

    source = "\n".join(
        f'@app.get("{path}")\nasync def handler_{index}():\n    return None\n'
        for index, path in enumerate(routes)
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("hindsight_api/__init__.py", f'__version__ = "{version}"\n')
        archive.writestr("hindsight_api/api/http.py",
                         "from fastapi import FastAPI\napp = FastAPI()\n" + source)
    return buffer.getvalue()


class SpecifierTest(unittest.TestCase):
    def test_accepts_the_operators_this_project_uses(self) -> None:
        clauses = auto.parse_specifier(">=3.11")
        self.assertTrue(auto.satisfies((3, 13, 18), clauses))
        self.assertFalse(auto.satisfies((3, 10, 9), clauses))

    def test_bounded_range(self) -> None:
        clauses = auto.parse_specifier(">=3.11,<3.14")
        self.assertTrue(auto.satisfies((3, 13, 0), clauses))
        self.assertFalse(auto.satisfies((3, 14, 0), clauses))

    def test_unknown_operator_raises_instead_of_guessing(self) -> None:
        with self.assertRaises(ValueError):
            auto.parse_specifier("~=3.11")

    def test_non_semver_is_not_orderable(self) -> None:
        self.assertIsNone(auto.semver("1.3.2rc1"))
        self.assertIsNone(auto.semver("latest"))


class AdapterRouteTest(unittest.TestCase):
    def test_routes_are_read_from_the_adapter_source(self) -> None:
        routes = auto.adapter_routes()
        # The adapter's five operations plus the version probe.
        self.assertIn("/v1/default/banks/{*}/memories", routes)
        self.assertIn("/v1/default/banks/{*}/memories/recall", routes)
        self.assertIn("/v1/default/banks/{*}/operations/{*}", routes)
        self.assertIn("/v1/default/banks/{*}/documents/{*}", routes)
        self.assertIn("/version", routes)

    def test_a_candidate_missing_a_route_is_rejected(self) -> None:
        complete = sorted(auto.adapter_routes())
        good = wheel_bytes(version="1.4.0", routes=complete)
        bad = wheel_bytes(version="1.4.0",
                          routes=[r for r in complete if not r.endswith("/reflect")])
        with tempfile.TemporaryDirectory() as tmp:
            for name, data, expected_missing in (("good.whl", good, []), ("bad.whl", bad, True)):
                path = pathlib.Path(tmp) / name
                path.write_bytes(data)
                with zipfile.ZipFile(path) as archive:
                    available = auto.wheel_routes(archive)
                missing = sorted(auto.adapter_routes() - available)
                self.assertEqual(bool(missing), bool(expected_missing), name)


class AssessTest(unittest.TestCase):
    def _payload(self, *, latest: str, requires_python: str = ">=3.11") -> dict:
        return {
            "info": {"version": latest, "requires_python": requires_python},
            "releases": {latest: [
                {"packagetype": "bdist_wheel", "yanked": False,
                 "url": f"https://example.invalid/{latest}.whl", "filename": f"{latest}.whl"},
            ]},
        }

    def _assess(self, payload, *, wheel_version_value="1.4.0", routes=None,
                pinned="1.3.2", venv_python=(3, 13, 18), commit="a" * 40,
                drift=None):
        routes = sorted(auto.adapter_routes()) if routes is None else routes

        def fetch(url):
            return payload

        with tempfile.TemporaryDirectory() as tmp:
            wheel = pathlib.Path(tmp) / "candidate.whl"
            wheel.write_bytes(wheel_bytes(version=wheel_version_value, routes=routes))
            with mock.patch.object(auto, "_download", return_value=wheel), \
                    mock.patch.object(auto, "_resolve_commit", return_value=(commit, "ok")), \
                    mock.patch.object(auto, "local_drift", return_value=list(drift or [])):
                # _download returns a path the caller unlinks; give it a copy.
                def download(url, filename):
                    copy = pathlib.Path(tmp) / f"copy-{filename}"
                    copy.write_bytes(wheel.read_bytes())
                    return copy
                with mock.patch.object(auto, "_download", side_effect=download):
                    return auto.assess(fetch=fetch, pinned=pinned, venv_python=venv_python)

    def test_newer_same_major_with_contract_intact_is_upgradable(self) -> None:
        report = self._assess(self._payload(latest="1.4.0"))
        self.assertTrue(report["update_available"])
        self.assertTrue(report["upgradable"], report["blocking_gates"])

    def test_current_install_is_not_reported_as_blocked(self) -> None:
        report = self._assess(self._payload(latest="1.3.2"), wheel_version_value="1.3.2")
        self.assertFalse(report["update_available"])
        self.assertEqual(report["blocking_gates"], [])

    def test_major_bump_needs_a_human(self) -> None:
        report = self._assess(self._payload(latest="2.0.0"), wheel_version_value="2.0.0")
        self.assertTrue(report["update_available"])
        self.assertFalse(report["upgradable"])
        self.assertIn("same_major", report["blocking_gates"])

    def test_missing_route_blocks_the_upgrade(self) -> None:
        routes = [r for r in sorted(auto.adapter_routes()) if not r.endswith("/recall")]
        report = self._assess(self._payload(latest="1.4.0"), routes=routes)
        self.assertFalse(report["upgradable"])
        self.assertIn("adapter_routes_present", report["blocking_gates"])

    def test_python_incompatible_release_blocks(self) -> None:
        report = self._assess(self._payload(latest="1.4.0", requires_python=">=3.14"))
        self.assertFalse(report["upgradable"])
        self.assertIn("python_compatible", report["blocking_gates"])

    def test_unparseable_requires_python_blocks_rather_than_passing(self) -> None:
        report = self._assess(self._payload(latest="1.4.0", requires_python="~=3.11"))
        self.assertFalse(report["upgradable"])
        self.assertIn("python_compatible", report["blocking_gates"])

    def test_unresolvable_tag_blocks(self) -> None:
        report = self._assess(self._payload(latest="1.4.0"), commit=None)
        self.assertFalse(report["upgradable"])
        self.assertIn("upstream_tag_resolves", report["blocking_gates"])

    def test_working_tree_drift_blocks_so_the_lock_cannot_absorb_it(self) -> None:
        report = self._assess(self._payload(latest="1.4.0"), drift=["service/api/app.py"])
        self.assertFalse(report["upgradable"])
        self.assertIn("working_tree_matches_source_lock", report["blocking_gates"])

    def test_unreachable_pypi_is_reported_not_swallowed(self) -> None:
        def fetch(url):
            raise OSError("network down")

        report = auto.assess(fetch=fetch, pinned="1.3.2", venv_python=(3, 13, 18))
        self.assertFalse(report["upgradable"])
        self.assertIn("pypi_reachable", report["blocking_gates"])


class RepinTest(unittest.TestCase):
    """Re-pinning must rewrite exactly the artifacts that carry the version."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = pathlib.Path(self.temp.name)
        (base / "adapters" / "hindsight").mkdir(parents=True)
        (base / "tests").mkdir()
        (base / "locks").mkdir()
        (base / "service").mkdir()
        (base / "migration").mkdir()
        (base / "adapters" / "hindsight" / "capabilities.py").write_text(
            'REFERENCE_VERSION = "1.3.2"\nREFERENCE_COMMIT = "' + "a" * 40 + '"\n')
        (base / "tests" / "test_empty_engine.py").write_text(
            'self.assertEqual(REFERENCE_VERSION, "1.3.2")\n'
            'self.assertEqual(REFERENCE_COMMIT, "' + "a" * 40 + '")\n')
        (base / "locks" / "hindsight-lock.json").write_text(
            json.dumps({"package": {"name": "hindsight-api-slim", "version": "1.3.2"}}) + "\n")
        (base / "service" / "a.py").write_text("x = 1\n")
        (base / "migration" / "b.py").write_text("y = 2\n")
        # A lock that already matches the tree, so drift means a real edit.
        (base / "locks" / "source-lock.json").write_text(json.dumps({
            "notes": [],
            "runtime_source_files": [
                {"path": "adapters/hindsight/capabilities.py", "bytes": 0,
                 "sha256": auto.sha256_bytes(
                     (base / "adapters" / "hindsight" / "capabilities.py").read_bytes())},
                {"path": "service/a.py", "bytes": 6,
                 "sha256": auto.sha256_bytes(b"x = 1\n")},
            ],
            "migration_source_files": [{"path": "migration/b.py", "bytes": 6,
                                        "sha256": auto.sha256_bytes(b"y = 2\n")}],
        }) + "\n")
        (base / "pyproject.toml").write_text('[project]\nname = "memory-service"\n')
        self.base = base
        for name in ("ROOT", "CAPABILITIES", "PIN_TEST", "MODEL_LOCK", "SOURCE_LOCK"):
            original = getattr(auto, name)
            replacement = {
                "ROOT": base,
                "CAPABILITIES": base / "adapters" / "hindsight" / "capabilities.py",
                "PIN_TEST": base / "tests" / "test_empty_engine.py",
                "MODEL_LOCK": base / "locks" / "hindsight-lock.json",
                "SOURCE_LOCK": base / "locks" / "source-lock.json",
            }[name]
            patcher = mock.patch.object(auto, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(setattr, auto, name, original)

    def test_repin_moves_every_version_artifact(self) -> None:
        result = auto.repin("1.4.0", "b" * 40)
        self.assertEqual(sorted(result["changed"]), [
            "adapters/hindsight/capabilities.py",
            "locks/hindsight-lock.json",
            "locks/source-lock.json",
            "tests/test_empty_engine.py",
        ])
        self.assertEqual(result["drifted"], [])
        capabilities = (self.base / "adapters" / "hindsight" / "capabilities.py").read_text()
        self.assertIn('REFERENCE_VERSION = "1.4.0"', capabilities)
        self.assertIn(f'REFERENCE_COMMIT = "{"b" * 40}"', capabilities)
        pin_test = (self.base / "tests" / "test_empty_engine.py").read_text()
        self.assertIn('self.assertEqual(REFERENCE_VERSION, "1.4.0")', pin_test)
        lock = json.loads((self.base / "locks" / "hindsight-lock.json").read_text())
        self.assertEqual(lock["package"]["version"], "1.4.0")

    def test_repin_records_the_drift_it_absorbs(self) -> None:
        source = json.loads((self.base / "locks" / "source-lock.json").read_text())
        source["runtime_source_files"] = [
            {"path": "service/a.py", "bytes": 6, "sha256": "0" * 64}]
        (self.base / "locks" / "source-lock.json").write_text(json.dumps(source))
        result = auto.repin("1.4.0", "b" * 40)
        self.assertIn("service/a.py", result["drifted"])

    def test_repin_refuses_when_a_pattern_does_not_match(self) -> None:
        (self.base / "adapters" / "hindsight" / "capabilities.py").write_text("nothing here\n")
        with self.assertRaises(RuntimeError):
            auto.repin("1.4.0", "b" * 40)


class SwapRecoveryTest(unittest.TestCase):
    def _patch(self, m0):
        for name, value in (("ENGINE_HOME", m0), ("VENV", m0 / "hindsight-venv"),
                            ("SWAP_MARKER", m0 / "hindsight-venv.swap-in-progress")):
            patcher = mock.patch.object(auto, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_swap_marker_restores_the_previous_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            previous = m0 / "hindsight-venv-prev-1.3.2"
            previous.mkdir()
            (previous / "marker").write_text("old")
            (m0 / "hindsight-venv.swap-in-progress").write_text("swapping\n")
            self._patch(m0)
            self.assertIsNotNone(auto.recover_interrupted_swap())
            self.assertTrue((m0 / "hindsight-venv" / "marker").is_file())
            self.assertFalse((m0 / "hindsight-venv.swap-in-progress").exists())
            # Idempotent: no marker left, so a second call does nothing.
            self.assertIsNone(auto.recover_interrupted_swap())

    def test_a_partial_clone_is_discarded_not_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            previous = m0 / "hindsight-venv-prev-1.3.2"
            previous.mkdir()
            (previous / "good").write_text("real")
            partial = m0 / "hindsight-venv"
            partial.mkdir()
            (partial / "good").write_text("truncated")
            (m0 / "hindsight-venv.swap-in-progress").write_text("swapping\n")
            self._patch(m0)
            auto.recover_interrupted_swap()
            self.assertEqual((m0 / "hindsight-venv" / "good").read_text(), "real")

    def test_no_marker_means_no_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            (m0 / "hindsight-venv").mkdir()
            (m0 / "hindsight-venv-prev-1.3.2").mkdir()
            self._patch(m0)
            self.assertIsNone(auto.recover_interrupted_swap())
            self.assertTrue((m0 / "hindsight-venv").is_dir())

    def test_crash_before_rename_keeps_healthy_venv_with_stale_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            venv = m0 / "hindsight-venv"
            venv.mkdir()
            (venv / "good").write_text("healthy")
            # A completed earlier upgrade left a stale backup behind while the
            # new swap died right after writing its marker, before the rename.
            stale = m0 / "hindsight-venv-prev-1.3.2"
            stale.mkdir()
            (stale / "good").write_text("stale")
            intended = m0 / "hindsight-venv-prev-1.4.0"
            self._patch(m0)
            auto._write_swap_marker("1.5.0", intended)
            auto.recover_interrupted_swap()
            self.assertEqual((venv / "good").read_text(), "healthy")
            self.assertFalse((m0 / "hindsight-venv.swap-in-progress").exists())
            self.assertTrue(stale.is_dir())

    def test_crash_after_rename_restores_named_backup_among_several(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            stale = m0 / "hindsight-venv-prev-1.3.2"
            stale.mkdir()
            (stale / "good").write_text("stale")
            previous = m0 / "hindsight-venv-prev-1.4.0"
            previous.mkdir()
            (previous / "good").write_text("real")
            partial = m0 / "hindsight-venv"
            partial.mkdir()
            (partial / "good").write_text("truncated")
            self._patch(m0)
            auto._write_swap_marker("1.5.0", previous)
            self.assertIsNotNone(auto.recover_interrupted_swap())
            self.assertEqual((m0 / "hindsight-venv" / "good").read_text(), "real")
            self.assertTrue(stale.is_dir())
            self.assertFalse((m0 / "hindsight-venv.swap-in-progress").exists())
            self.assertIsNone(auto.recover_interrupted_swap())

    def test_previous_venvs_sort_by_semver_and_prune_keeps_newest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            m0 = pathlib.Path(tmp)
            for version in ("1.9.0", "1.10.0", "1.8.0"):
                (m0 / f"hindsight-venv-prev-{version}").mkdir()
            self._patch(m0)
            self.assertEqual([p.name for p in auto._previous_venvs()],
                             ["hindsight-venv-prev-1.8.0",
                              "hindsight-venv-prev-1.9.0",
                              "hindsight-venv-prev-1.10.0"])
            removed = auto.prune_previous(keep=1)
            self.assertEqual(removed, ["hindsight-venv-prev-1.8.0",
                                       "hindsight-venv-prev-1.9.0"])
            self.assertTrue((m0 / "hindsight-venv-prev-1.10.0").is_dir())


class RollbackVenvTest(unittest.TestCase):
    def test_rollback_venv_restores_the_previous_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            previous = home / "hindsight-venv-prev-1.3.2"
            previous.mkdir()
            (previous / "marker").write_text("old")
            venv = home / "hindsight-venv"
            venv.mkdir()
            (venv / "marker").write_text("new")
            for name, value in (("ENGINE_HOME", home), ("VENV", venv)):
                patcher = mock.patch.object(auto, name, value)
                patcher.start()
                self.addCleanup(patcher.stop)
            auto.rollback_venv(previous.name)
            self.assertEqual((venv / "marker").read_text(), "old")
            self.assertFalse(previous.exists())


class ApplyTest(unittest.TestCase):
    """A failed upgrade must leave the venv and every pin exactly as it was."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = pathlib.Path(self.temp.name)
        (base / "m0").mkdir()
        (base / "locks").mkdir()
        self.capabilities = base / "capabilities.py"
        self.capabilities.write_text(
            'REFERENCE_VERSION = "1.3.2"\nREFERENCE_COMMIT = "' + "a" * 40 + '"\n')
        self.pin_test = base / "pin_test.py"
        self.pin_test.write_text('self.assertEqual(REFERENCE_VERSION, "1.3.2")\n')
        self.model_lock = base / "locks" / "hindsight-lock.json"
        self.model_lock.write_text(json.dumps({"package": {"version": "1.3.2"}}))
        self.source_lock = base / "locks" / "source-lock.json"
        self.source_lock.write_text(json.dumps({"notes": []}))
        self.base = base
        patchers = {
            "ROOT": base,
            "ENGINE_HOME": base / "m0",
            "CAPABILITIES": self.capabilities,
            "PIN_TEST": self.pin_test,
            "MODEL_LOCK": self.model_lock,
            "SOURCE_LOCK": self.source_lock,
            "BACKUP_DIR": base / "backup",
        }
        for name, value in patchers.items():
            patcher = mock.patch.object(auto, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.report = {"latest": "1.4.0", "pinned": "1.3.2", "upstream_commit": "b" * 40}

    def test_a_failing_test_suite_rolls_back_the_pins(self) -> None:
        before = {p: p.read_bytes() for p in
                  (self.capabilities, self.pin_test, self.model_lock, self.source_lock)}
        with mock.patch.object(auto, "install_into_venv",
                               return_value={"previous": "prev", "installed": "1.4.0"}), \
                mock.patch.object(auto, "probe_venv", return_value={"imported": True}), \
                mock.patch.object(auto, "rollback_venv") as rollback, \
                mock.patch.object(auto, "repin", return_value={"changed": ["x"], "drifted": []}), \
                mock.patch.object(auto, "run_tests",
                                  return_value={"ok": False, "tail": ["1 failed"]}), \
                mock.patch.object(auto, "notify", return_value={"sent": True}):
            outcome = auto.apply_upgrade(self.report)
        self.assertFalse(outcome["applied"])
        self.assertIn("test suite failed", outcome["error"])
        rollback.assert_called_once_with("prev")
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data, path.name)

    def test_a_failed_install_rolls_back_the_venv(self) -> None:
        with mock.patch.object(auto, "install_into_venv",
                               side_effect=RuntimeError("pip exploded")), \
                mock.patch.object(auto, "notify", return_value={"sent": True}):
            outcome = auto.apply_upgrade(self.report)
        self.assertFalse(outcome["applied"])
        self.assertIn("pip exploded", outcome["error"])

    def test_a_clean_upgrade_reports_what_it_changed(self) -> None:
        with mock.patch.object(auto, "install_into_venv",
                               return_value={"previous": "prev", "installed": "1.4.0"}), \
                mock.patch.object(auto, "probe_venv", return_value={"imported": True}), \
                mock.patch.object(auto, "repin",
                                  return_value={"changed": ["a.py"], "drifted": []}), \
                mock.patch.object(auto, "run_tests",
                                  return_value={"ok": True, "tail": ["23 passed"]}), \
                mock.patch.object(auto, "prune_previous", return_value=[]), \
                mock.patch.object(auto, "audit_note", return_value=None), \
                mock.patch.object(auto, "notify", return_value={"sent": True}):
            outcome = auto.apply_upgrade(self.report)
        self.assertTrue(outcome["applied"])
        self.assertEqual(outcome["files"], ["a.py"])


class NotifyTest(unittest.TestCase):
    def test_a_missing_notifier_is_reported_not_raised(self) -> None:
        with mock.patch.object(auto, "NOTIFIER", pathlib.Path("/nonexistent/alma-notify")):
            result = auto.notify("t", "b")
        self.assertFalse(result["sent"])
        self.assertIn("missing", result["reason"])

    def test_a_failing_notifier_does_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = pathlib.Path(tmp) / "alma-notify"
            fake.write_text("#!/bin/sh\nexit 3\n")
            fake.chmod(0o755)
            with mock.patch.object(auto, "NOTIFIER", fake):
                result = auto.notify("t", "b")
        self.assertFalse(result["sent"])
        self.assertEqual(result["returncode"], 3)


class LiveEngineGuardTest(unittest.TestCase):
    def test_detects_a_listener_on_the_supplied_port(self) -> None:
        import socket

        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            self.assertTrue(auto.hindsight_running(port=port))
        self.assertFalse(auto.hindsight_running(port=port))

    def test_a_running_engine_blocks_the_in_place_swap_and_notifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report_path = pathlib.Path(tmp) / "report.json"
            report = {
                "checked_at": auto.now(), "package": auto.PACKAGE,
                "pinned": "1.3.2", "latest": "1.4.0", "upstream_commit": "b" * 40,
                "api_version": "1.4.0", "update_available": True, "upgradable": True,
                "blocking_gates": [], "gates": [auto._gate(True, "same_major", "ok")],
            }
            with mock.patch.object(auto, "assess", return_value=report), \
                    mock.patch.object(auto, "hindsight_running", return_value=True), \
                    mock.patch.object(auto, "apply_upgrade") as apply, \
                    mock.patch.object(auto, "notify", return_value={"sent": True}) as notify, \
                    mock.patch.object(auto, "recover_interrupted_swap", return_value=None), \
                    mock.patch.object(auto, "STATE_DIR", pathlib.Path(tmp) / "state"), \
                    mock.patch.object(auto, "STATE_FILE", pathlib.Path(tmp) / "state" / "s.json"):
                code = auto.main(["--apply", "--report", str(report_path)])
            self.assertEqual(code, 0)
            apply.assert_not_called()
            saved = json.loads(report_path.read_text())["report"]
            self.assertFalse(saved["upgradable"])
            self.assertIn("hindsight_stopped", saved["blocking_gates"])
            notify.assert_called_once()


class LocalDriftTest(unittest.TestCase):
    def test_missing_lock_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            lock = base / "locks" / "source-lock.json"
            with mock.patch.object(auto, "ROOT", base), \
                    mock.patch.object(auto, "SOURCE_LOCK", lock), \
                    mock.patch.object(auto, "_source_files", return_value=[]):
                drift = auto.local_drift()
            self.assertEqual(drift, ["locks/source-lock.json (missing or unreadable)"])

    def test_pyproject_change_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            (base / "locks").mkdir()
            lock = base / "locks" / "source-lock.json"
            lock.write_text(json.dumps({
                "runtime_source_files": [],
                "migration_source_files": [],
                "pyproject_sha256": "0" * 64,
            }) + "\n", encoding="utf-8")
            (base / "pyproject.toml").write_text('[project]\nname = "memory-service"\n', encoding="utf-8")
            with mock.patch.object(auto, "ROOT", base), \
                    mock.patch.object(auto, "SOURCE_LOCK", lock), \
                    mock.patch.object(auto, "_source_files", return_value=[]):
                drift = auto.local_drift()
            self.assertIn("pyproject.toml", drift)

    def test_missing_pyproject_hash_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            (base / "locks").mkdir()
            lock = base / "locks" / "source-lock.json"
            lock.write_text(json.dumps({
                "runtime_source_files": [],
                "migration_source_files": [],
            }) + "\n", encoding="utf-8")
            (base / "pyproject.toml").write_text('[project]\nname = "memory-service"\n', encoding="utf-8")
            with mock.patch.object(auto, "ROOT", base), \
                    mock.patch.object(auto, "SOURCE_LOCK", lock), \
                    mock.patch.object(auto, "_source_files", return_value=[]):
                drift = auto.local_drift()
            self.assertIn("pyproject.toml", drift)

    def test_empty_pyproject_hash_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            (base / "locks").mkdir()
            lock = base / "locks" / "source-lock.json"
            lock.write_text(json.dumps({
                "runtime_source_files": [],
                "migration_source_files": [],
                "pyproject_sha256": "",
            }) + "\n", encoding="utf-8")
            (base / "pyproject.toml").write_text('[project]\nname = "memory-service"\n', encoding="utf-8")
            with mock.patch.object(auto, "ROOT", base), \
                    mock.patch.object(auto, "SOURCE_LOCK", lock), \
                    mock.patch.object(auto, "_source_files", return_value=[]):
                drift = auto.local_drift()
            self.assertIn("pyproject.toml", drift)


class RunTestsSummaryTest(unittest.TestCase):
    def test_unittest_summary_is_read_from_stderr(self) -> None:
        fake = mock.Mock(stdout="test output\n", stderr="Ran 389 tests in 1.0s\n\nOK\n", returncode=0)
        with mock.patch.object(auto, "_run", return_value=fake):
            outcome = auto.run_tests()
        self.assertTrue(outcome["ok"])
        self.assertEqual(outcome["tail"], ["Ran 389 tests in 1.0s", "OK"])


class OfflineTest(unittest.TestCase):
    def test_offline_reports_the_pin_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report_path = pathlib.Path(tmp) / "report.json"
            with mock.patch.object(auto, "STATE_DIR", pathlib.Path(tmp) / "state"), \
                    mock.patch.object(auto, "STATE_FILE", pathlib.Path(tmp) / "state" / "s.json"), \
                    mock.patch.object(auto, "recover_interrupted_swap", return_value=None):
                code = auto.main(["--offline", "--dry-run", "--no-notify",
                                  "--report", str(report_path)])
            self.assertEqual(code, 0)
            self.assertFalse(report_path.exists())


if __name__ == "__main__":
    unittest.main()

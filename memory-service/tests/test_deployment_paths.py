"""Path constants and deployment scripts point at the external engine home."""
from __future__ import annotations

import json
import pathlib
import re
import sys
import unittest

from tools import hindsight_auto_update, m3_dependency_lock, preflight_hindsight

ROOT = pathlib.Path(__file__).resolve().parents[1]
from tools.paths import engine_home

ENGINE_HOME = engine_home()


class EngineHomePathTest(unittest.TestCase):
    def test_tool_constants_use_external_engine_home(self) -> None:
        self.assertEqual(hindsight_auto_update.ENGINE_HOME, ENGINE_HOME)
        self.assertEqual(hindsight_auto_update.VENV, ENGINE_HOME / "venv")
        self.assertEqual(hindsight_auto_update.MODELS, ENGINE_HOME / "models")
        self.assertEqual(preflight_hindsight.ENGINE_HOME, ENGINE_HOME)
        self.assertEqual(m3_dependency_lock.ENGINE_HOME, ENGINE_HOME)
        self.assertEqual(m3_dependency_lock.ENGINE_VENV, ENGINE_HOME / "venv")

    def test_launch_script_resolves_the_engine_home_itself(self) -> None:
        """The launcher runs straight from the checkout, so it resolves its own
        infra root for both the merged and the standalone layout."""
        script = (ROOT / "deployment" / "run-hindsight-api.sh").read_text(encoding="utf-8")
        self.assertIn('INFRA_ROOT="$(cd "$REPO_ROOT/../.." && pwd)"', script)
        self.assertIn('INFRA_ROOT="$(cd "$REPO_ROOT/.." && pwd)"', script)
        self.assertIn('STATE="$INFRA_ROOT/memory-service-hindsight-formal"', script)
        self.assertIn('VENV="$STATE/venv"', script)
        self.assertIn('MODELS="$STATE/models"', script)
        self.assertNotIn("m0/", script)
        self.assertNotIn("__REPO_ROOT__", script)

    def test_tracked_deployment_files_carry_no_home_path(self) -> None:
        """The public repository must not contain this machine's home path."""
        offenders = []
        for path in sorted((ROOT / "deployment").glob("*")):
            if not path.is_file() or path.suffix not in {".plist", ".py", ".sh"}:
                continue
            if path.name == "install.py":
                continue
            if "/Users/" in path.read_text(encoding="utf-8"):
                offenders.append(path.name)
        self.assertEqual(offenders, [], f"absolute home paths in: {offenders}")

    def test_installer_renders_the_installed_plists(self) -> None:
        """Rendering a tracked plist must reproduce the installed copy exactly."""
        sys.path.insert(0, str(ROOT))
        from deployment import install

        values = install.resolve()
        rendered = install.render(ROOT / "deployment" / "memory-service.plist", values)
        self.assertIn(str(ROOT), rendered)
        self.assertNotIn("__REPO_ROOT__", rendered)
        self.assertNotIn("__STATE_ROOT__", rendered)
        self.assertNotIn("__HOME__", rendered)

    def test_rollback_venv_uses_engine_home(self) -> None:
        source = (ROOT / "tools" / "hindsight_auto_update.py").read_text(encoding="utf-8")
        self.assertIn("previous = ENGINE_HOME / previous_name", source)

    def test_source_lock_git_metadata_is_bound(self) -> None:
        lock = json.loads((ROOT / "locks" / "source-lock.json").read_text(encoding="utf-8"))
        self.assertTrue(lock["git"]["available"])
        self.assertRegex(lock["git"]["commit"], r"^[0-9a-f]{40}$")

    def test_engine_ok_requires_present_venv_freeze_and_model_lock(self) -> None:
        ok = m3_dependency_lock.engine_ok
        self.assertFalse(ok({"present": False}))
        self.assertFalse(ok({"present": True, "freeze_exit_code": 0, "package_count": 3}))
        self.assertFalse(ok({"present": True, "freeze_exit_code": 1, "package_count": 3,
                             "model_lock_sha256": "abc"}))
        self.assertTrue(ok({"present": True, "freeze_exit_code": 0, "package_count": 3,
                            "model_lock_sha256": "abc"}))


if __name__ == "__main__":
    unittest.main()

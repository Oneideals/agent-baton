"""Path constants and deployment scripts point at the external engine home."""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import hindsight_auto_update, m3_dependency_lock, preflight_hindsight

ROOT = pathlib.Path(__file__).resolve().parents[1]
from tools.paths import baton_root, engine_home

ENGINE_HOME = engine_home()
BATON_ROOT = baton_root() or ROOT.parent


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


class DeploymentPlaceholderTest(unittest.TestCase):
    def setUp(self) -> None:
        sys.path.insert(0, str(ROOT))
        from deployment import install

        self.install = install

    def _clean_env(self, home: pathlib.Path, **extra: str) -> dict[str, str]:
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
        }
        env.update(extra)
        return env

    def test_tracked_templates_carry_no_machine_paths(self) -> None:
        for path in sorted((ROOT / "deployment").glob("*.plist")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/opt/homebrew", text, path.name)
            self.assertNotIn("/Volumes/", text, path.name)
            self.assertNotIn("/Users/", text, path.name)

    def test_every_plist_renders_without_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            env = self._clean_env(home, BATON_MEMORY_VAULT="/Volumes/TestVolume/Obsidian/Memory")
            with mock.patch.dict(os.environ, env, clear=True):
                values = self.install.resolve()
                self.assertEqual(values["__VAULT_MOUNT__"], "/Volumes/TestVolume")
                for source in sorted((ROOT / "deployment").glob("*.plist")):
                    rendered = self.install.render(source, values)
                    self.assertEqual(self.install.PLACEHOLDER_RE.findall(rendered), [], source.name)
                daily = self.install.render(
                    ROOT / "deployment" / "baton-daily-review.plist", values
                )
                self.assertIn("/Volumes/TestVolume/Obsidian/Memory", daily)
                self.assertIn("/Volumes/TestVolume", daily)
                config = json.loads(self.install.render_config(values))
                self.assertEqual(config["service_root"], str(ROOT))
                self.assertEqual(config["baton_bin"], str(BATON_ROOT / "bin" / "baton"))

    def test_log_directories_are_planned_checked_and_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            env = self._clean_env(home, BATON_MEMORY_VAULT="/Volumes/TestVolume/Obsidian/Memory")
            with mock.patch.dict(os.environ, env, clear=True):
                values = self.install.resolve()
                dirs = self.install.planned_log_dirs(values)
                expected = {
                    home / ".local" / "state" / "agent-baton",
                    home / ".local" / "state" / "memory-service",
                    home / ".local" / "state" / "memory-service" / "hindsight-auto-update",
                }
                self.assertTrue(expected.issubset(set(dirs)), dirs)
                self.assertFalse(any(d.exists() for d in expected))
                with mock.patch.object(self.install, "LAUNCH_AGENTS",
                                       home / "Library" / "LaunchAgents"), \
                        mock.patch.object(self.install, "CONFIG_ROOT",
                                          home / ".config" / "memory-service"), \
                        mock.patch.object(self.install, "WRAPPER_TARGET",
                                          home / ".config" / "memory-service" / "bin" / "client-exec"), \
                        mock.patch.object(self.install, "CONFIG_TARGET",
                                          home / ".config" / "memory-service" / "install.json"):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(self.install.check(), 0)
                    self.assertIn("would create", out.getvalue())
                    self.assertEqual(self.install.install(), 0)
                    for directory in expected:
                        self.assertTrue(directory.is_dir(), directory)
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(self.install.check(), 0)
                    self.assertNotIn("would create", out.getvalue())

    def test_unresolved_placeholder_is_an_error(self) -> None:
        with self.assertRaises(SystemExit):
            self.install.substitute("value __UNKNOWN_TOKEN__", {"__HOME__": "/h"})
        with self.assertRaises(SystemExit):
            self.install.substitute("value __VAULT__", {"__HOME__": "/h"})

    def test_vault_values_recover_from_installed_plist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            directory = home / "Library" / "LaunchAgents"
            directory.mkdir(parents=True)
            installed = directory / f"com.{home.name}.baton-daily-review.plist"
            installed.write_text(
                "<string>--vault</string>\n<string>/Volumes/Data/Obsidian/Memory</string>\n"
                "<string>--require-mount</string>\n<string>/Volumes/Data</string>\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, self._clean_env(home), clear=True):
                values = self.install._vault_values(home)
            self.assertEqual(
                values,
                {
                    "__VAULT__": "/Volumes/Data/Obsidian/Memory",
                    "__VAULT_MOUNT__": "/Volumes/Data",
                },
            )

    def _write_installed_plist(self, home: pathlib.Path) -> None:
        directory = home / "Library" / "LaunchAgents"
        directory.mkdir(parents=True, exist_ok=True)
        installed = directory / f"com.{home.name}.baton-daily-review.plist"
        installed.write_text(
            "<string>--vault</string>\n<string>/Volumes/Data/Obsidian/Memory</string>\n"
            "<string>--require-mount</string>\n<string>/Volumes/Data</string>\n",
            encoding="utf-8",
        )

    def test_vault_override_derives_mount_instead_of_reusing_stale_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            self._write_installed_plist(home)
            env = self._clean_env(home, BATON_MEMORY_VAULT="/Volumes/NewDisk/Vault")
            with mock.patch.dict(os.environ, env, clear=True):
                values = self.install._vault_values(home)
            self.assertEqual(
                values,
                {"__VAULT__": "/Volumes/NewDisk/Vault", "__VAULT_MOUNT__": "/Volumes/NewDisk"},
            )

    def test_vault_mount_override_keeps_installed_vault_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            self._write_installed_plist(home)
            env = self._clean_env(home, BATON_MEMORY_VAULT_MOUNT="/")
            with mock.patch.dict(os.environ, env, clear=True):
                values = self.install._vault_values(home)
            self.assertEqual(
                values,
                {"__VAULT__": "/Volumes/Data/Obsidian/Memory", "__VAULT_MOUNT__": "/"},
            )
            bad = self._clean_env(home, BATON_MEMORY_VAULT_MOUNT="/Volumes/Other")
            with mock.patch.dict(os.environ, bad, clear=True):
                with self.assertRaises(SystemExit):
                    self.install._vault_values(home)

    def test_inconsistent_explicit_vault_and_mount_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            env = self._clean_env(
                home,
                BATON_MEMORY_VAULT="/Volumes/NewDisk/Vault",
                BATON_MEMORY_VAULT_MOUNT="/Volumes/OldDisk",
            )
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(SystemExit):
                    self.install._vault_values(home)


class ClientExecLayoutTest(unittest.TestCase):
    """client_exec resolves its paths from content, not a machine convention."""

    def _probe(
        self,
        script: pathlib.Path,
        home: pathlib.Path,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        env.update(extra_env or {})
        code = (
            "import importlib.util, json, sys\n"
            "from importlib.machinery import SourceFileLoader\n"
            "loader = SourceFileLoader('client_exec', sys.argv[1])\n"
            "spec = importlib.util.spec_from_file_location('client_exec', sys.argv[1], loader=loader)\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "print(json.dumps({\n"
            "    'service_root': module.DEFAULT_SERVICE_ROOT,\n"
            "    'baton_bin': module.DEFAULT_BATON_BIN,\n"
            "    'token_file': str(module.DEFAULT_TOKEN_FILE),\n"
            "}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code, str(script)],
            env=env,
            cwd=str(home),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    def _make_baton(self, path: pathlib.Path) -> None:
        (path / "lib").mkdir(parents=True, exist_ok=True)
        (path / "bin").mkdir(parents=True, exist_ok=True)
        (path / "lib" / "baton_core.py").write_text("", encoding="utf-8")
        (path / "bin" / "baton").write_text("", encoding="utf-8")

    def _make_service(self, path: pathlib.Path) -> pathlib.Path:
        (path / "clients").mkdir(parents=True, exist_ok=True)
        (path / "clients" / "memory_client.py").write_text("", encoding="utf-8")
        (path / "deployment").mkdir(parents=True, exist_ok=True)
        script = path / "deployment" / "client_exec.py"
        shutil.copyfile(ROOT / "deployment" / "client_exec.py", script)
        return script

    def test_merged_checkout_finds_service_and_baton_without_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            found = self._probe(ROOT / "deployment" / "client_exec.py", home)
            self.assertEqual(found["service_root"], str(ROOT))
            self.assertEqual(found["baton_bin"], str(BATON_ROOT / "bin" / "baton"))
            self.assertEqual(
                found["token_file"], str(home / ".config" / "memory-service" / "tokens" / "client.json")
            )

    def test_standalone_checkout_finds_sibling_baton(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            self._make_baton(base / "infra" / "agent-baton")
            service = base / "infra" / "memory-service"
            script = self._make_service(service)
            found = self._probe(script, home)
            self.assertEqual(found["service_root"], str(service.resolve()))
            self.assertEqual(found["baton_bin"], str((base / "infra" / "agent-baton" / "bin" / "baton").resolve()))

    def test_renamed_merged_checkout_is_found_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            baton = base / "infra" / "renamed-baton"
            self._make_baton(baton)
            service = baton / "memory-service"
            script = self._make_service(service)
            found = self._probe(script, home)
            self.assertEqual(found["service_root"], str(service.resolve()))
            self.assertEqual(found["baton_bin"], str((baton / "bin" / "baton").resolve()))

    def test_renamed_standalone_baton_sibling_is_found_by_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            baton = base / "infra" / "renamed-baton"
            self._make_baton(baton)
            service = base / "infra" / "memory-service"
            script = self._make_service(service)
            found = self._probe(script, home)
            self.assertEqual(found["service_root"], str(service.resolve()))
            self.assertEqual(found["baton_bin"], str((baton / "bin" / "baton").resolve()))

    def test_installed_config_wins_over_stray_home_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            stray = home / "memory-service"
            (stray / "clients").mkdir(parents=True)
            (stray / "clients" / "memory_client.py").write_text("", encoding="utf-8")
            config_root = home / ".config" / "memory-service"
            wrapper = config_root / "bin" / "client-exec"
            wrapper.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "deployment" / "client_exec.py", wrapper)
            service = home / "custom" / "configured-service"
            (service / "clients").mkdir(parents=True)
            (service / "clients" / "memory_client.py").write_text("", encoding="utf-8")
            baton = home / "custom" / "configured-baton"
            (baton / "lib").mkdir(parents=True)
            (baton / "bin").mkdir(parents=True)
            (baton / "lib" / "baton_core.py").write_text("", encoding="utf-8")
            (baton / "bin" / "baton").write_text("", encoding="utf-8")
            (config_root / "install.json").write_text(
                json.dumps(
                    {
                        "service_root": str(service),
                        "baton_bin": str(baton / "bin" / "baton"),
                        "token_file": str(config_root / "tokens" / "client.json"),
                    }
                ),
                encoding="utf-8",
            )
            found = self._probe(wrapper, home)
            self.assertEqual(found["service_root"], str(service))
            self.assertEqual(found["baton_bin"], str(baton / "bin" / "baton"))

    def test_shell_exports_unsets_scopes_for_unrestricted_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config_root = home / ".config" / "memory-service"
            wrapper = config_root / "bin" / "client-exec"
            wrapper.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "deployment" / "client_exec.py", wrapper)
            service = home / "custom" / "memory-service"
            (service / "clients").mkdir(parents=True)
            (service / "clients" / "memory_client.py").write_text("", encoding="utf-8")
            token_file = config_root / "tokens" / "client.json"
            token_file.parent.mkdir(parents=True)
            token_file.write_text(
                json.dumps({"tokens": [{"token": "t" * 24, "tenant_id": "tenant-a", "scopes": None}]}),
                encoding="utf-8",
            )
            token_file.chmod(0o600)
            (config_root / "install.json").write_text(
                json.dumps(
                    {
                        "service_root": str(service),
                        "baton_bin": "",
                        "token_file": str(token_file),
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "BATON_MEMORY_SCOPES": "stale_scope",
            }
            result = subprocess.run(
                [sys.executable, str(wrapper), "--shell-exports"],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("unset BATON_MEMORY_SCOPES", result.stdout.splitlines())
            self.assertNotIn("BATON_MEMORY_SCOPES=", result.stdout)

    def test_baton_env_overrides_win(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir()
            other = base / "elsewhere" / "memory-service"
            self._make_service(other)
            found = self._probe(
                ROOT / "deployment" / "client_exec.py",
                home,
                {
                    "BATON_MEMORY_SERVICE_ROOT": str(other),
                    "BATON_BIN": "/opt/custom/baton",
                },
            )
            self.assertEqual(found["service_root"], str(other))
            self.assertEqual(found["baton_bin"], "/opt/custom/baton")

    def test_installed_wrapper_reads_install_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            config_root = home / ".config" / "memory-service"
            wrapper = config_root / "bin" / "client-exec"
            wrapper.parent.mkdir(parents=True)
            shutil.copyfile(ROOT / "deployment" / "client_exec.py", wrapper)
            wrapper.chmod(0o700)
            service = home / "custom" / "memory-service"
            (service / "clients").mkdir(parents=True)
            (service / "clients" / "memory_client.py").write_text("", encoding="utf-8")
            baton = home / "custom" / "baton"
            (baton / "bin").mkdir(parents=True)
            (baton / "bin" / "baton").write_text("", encoding="utf-8")
            token_file = config_root / "tokens" / "client.json"
            token_file.parent.mkdir(parents=True)
            token_file.write_text(
                json.dumps({"tokens": [{"token": "t" * 24, "tenant_id": "tenant-a", "scopes": ["global"]}]}),
                encoding="utf-8",
            )
            token_file.chmod(0o600)
            (config_root / "install.json").write_text(
                json.dumps(
                    {
                        "service_root": str(service),
                        "baton_bin": str(baton / "bin" / "baton"),
                        "token_file": str(token_file),
                    }
                ),
                encoding="utf-8",
            )
            env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            result = subprocess.run(
                [sys.executable, str(wrapper), "--shell-exports"],
                env=env,
                cwd=str(home),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn(f"export BATON_MEMORY_SERVICE_ROOT={service}", result.stdout)
            self.assertIn(f"export BATON_BIN={baton / 'bin' / 'baton'}", result.stdout)
            self.assertIn("export BATON_MEMORY_TENANT=tenant-a", result.stdout)
            self.assertIn("export BATON_MEMORY_SCOPES=global", result.stdout)
            self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()

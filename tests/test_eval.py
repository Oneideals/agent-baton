import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
BATON = ROOT / "bin" / "baton"
BATON_EVAL = ROOT / "bin" / "baton-eval"


class EvalSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-eval-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.env = self._clean_env()

    def _clean_env(self, **extra):
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("BATON_MEMORY_", "MEMORY_"))
            and key not in ("BATON_BIN", "BATON_SKIP_PREPARE_MSG", "BATON_FORCE_PREPARE_MSG")
        }
        env.update({"HOME": str(self.home), "BATON_TEST": "1"})
        env.update(extra)
        return env

    def tearDown(self):
        self.tmp.cleanup()

    def run_eval(self):
        return subprocess.run(
            [str(BATON_EVAL), "--json"], cwd=self.home, env=self.env,
            capture_output=True, text=True,
        )

    def test_eval_runs_six_scenarios_and_returns_json(self):
        r = self.run_eval()
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertGreaterEqual(len(report["scenarios"]), 6)
        self.assertTrue(all(scenario["passed"] for scenario in report["scenarios"]))

    def test_eval_reports_failure_with_nonzero_exit(self):
        r = subprocess.run(
            [str(BATON_EVAL), "--json", "--only", "missing-scenario"],
            cwd=self.home, env=self.env, capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0)
        report = json.loads(r.stdout)
        self.assertFalse(report["passed"])

    def test_baton_eval_subcommand_forwards_to_evaluator(self):
        r = subprocess.run(
            [str(BATON), "eval", "--json", "--only", "recall"],
            cwd=self.home, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads(r.stdout)
        self.assertTrue(report["passed"])

    def test_eval_recall_ignores_inherited_broken_memory_service_env(self):
        # Poisoned/leaked production memory config must neither break recall nor
        # reach the scenario process: baton-eval starts its own loopback service.
        env = self._clean_env(
            BATON_MEMORY_URL="http://127.0.0.1:9",
            BATON_MEMORY_TOKEN="leaked-dummy-token",
            BATON_MEMORY_SCOPES="proj_deadbeef",
            BATON_MEMORY_SERVICE_ROOT="/nonexistent/memory-service",
            BATON_MEMORY_VAULT="/nonexistent/vault",
            MEMORY_URL="http://127.0.0.1:9",
            MEMORY_TOKEN="leaked-dummy-token",
            BATON_BIN="/nonexistent/baton",
        )
        r = subprocess.run(
            [str(BATON_EVAL), "--json", "--only", "recall"],
            cwd=self.home, env=env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        report = json.loads(r.stdout)
        self.assertTrue(report["passed"], report)

    def test_git_helper_ignores_poisoned_git_dir_and_index(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("baton_eval_module", str(BATON_EVAL))
        spec = importlib.util.spec_from_loader("baton_eval_module", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            external = base / "external"
            external.mkdir()
            subprocess.run(["git", "init", "-q", str(external)], check=True)
            (external / "keep.txt").write_text("untouched\n")
            subprocess.run(["git", "-C", str(external), "add", "keep.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(external), "-c", "user.email=e@x", "-c", "user.name=E",
                 "commit", "-qm", "seed"], check=True,
            )
            target = base / "target"
            target.mkdir()
            poison = {
                "GIT_DIR": str(external / ".git"),
                "GIT_WORK_TREE": str(external),
                "GIT_INDEX_FILE": str(external / ".git" / "index"),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
            }
            (base / "iso").mkdir()
            with mock.patch.dict(os.environ, poison):
                mod.make_repo(base / "iso")
                result = mod.git(target, "init", "-q")
                self.assertEqual(result.returncode, 0, result.stderr)
                (target / "a.txt").write_text("x\n")
                self.assertEqual(mod.git(target, "add", "a.txt").returncode, 0)
                self.assertEqual(mod.git(target, "status", "--short").stdout.strip(), "A  a.txt")
            log = subprocess.run(
                ["git", "-C", str(external), "log", "--oneline"], capture_output=True, text=True, check=True
            )
            self.assertEqual(len(log.stdout.strip().splitlines()), 1)

    def test_isolated_env_scrubs_memory_service_variables(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("baton_eval_module", str(BATON_EVAL))
        spec = importlib.util.spec_from_loader("baton_eval_module", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            env = mod.isolated_env(pathlib.Path(td), {
                "PATH": "/usr/bin:/bin",
                "KEEP_ME": "1",
                "BATON_MEMORY_URL": "http://prod",
                "BATON_MEMORY_TOKEN": "secret",
                "BATON_MEMORY_SCOPES": "global",
                "BATON_MEMORY_SERVICE_ROOT": "/prod",
                "BATON_MEMORY_BACKEND": "service",
                "MEMORY_URL": "http://prod",
                "MEMORY_TOKEN": "secret",
                "MEMORY_GLOBAL_SCOPE": "global",
                "BATON_BIN": "/prod/baton",
            })
        self.assertEqual(env["KEEP_ME"], "1")
        self.assertIn("PATH", env)
        for name in (
            "BATON_MEMORY_URL", "BATON_MEMORY_TOKEN", "BATON_MEMORY_SCOPES",
            "BATON_MEMORY_SERVICE_ROOT", "BATON_MEMORY_BACKEND",
            "MEMORY_URL", "MEMORY_TOKEN", "MEMORY_GLOBAL_SCOPE", "BATON_BIN",
        ):
            self.assertNotIn(name, env)

    def test_sanitized_env_scrubs_baton_checkpoint_and_git_overrides(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("baton_eval_module", str(BATON_EVAL))
        spec = importlib.util.spec_from_loader("baton_eval_module", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        env = mod._sanitized_base_env({
            "PATH": "/usr/bin:/bin",
            "KEEP_ME": "1",
            "BATON_CHECKPOINT_MODE": "ref",
            "BATON_TEST": "1",
            "BATON_AMEND": "1",
            "GIT_DIR": "/tmp/elsewhere",
            "GIT_WORK_TREE": "/tmp/elsewhere",
            "GIT_INDEX_FILE": "/tmp/elsewhere/index",
        })
        self.assertEqual(env, {"PATH": "/usr/bin:/bin", "KEEP_ME": "1"})

    def test_eval_ignores_poisoned_git_env_and_checkpoint_mode(self):
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as ext_td:
            external = pathlib.Path(ext_td)
            subprocess.run(["git", "init", "-q", str(external)], check=True)
            (external / "keep.txt").write_text("untouched\n")
            subprocess.run(["git", "-C", str(external), "add", "keep.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(external), "-c", "user.email=e@x", "-c", "user.name=E",
                 "commit", "-qm", "seed"], check=True,
            )
            before = subprocess.run(
                ["git", "-C", str(external), "status", "--porcelain"], capture_output=True, text=True, check=True
            ).stdout
            env = self._clean_env(
                BATON_CHECKPOINT_MODE="commit",
                GIT_DIR=str(external / ".git"),
                GIT_WORK_TREE=str(external),
                GIT_INDEX_FILE=str(external / ".git" / "index"),
            )
            r = subprocess.run(
                [str(BATON_EVAL), "--json", "--only", "ref-checkpoint-and-commit"],
                cwd=self.home, env=env, capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(json.loads(r.stdout)["passed"])
            after = subprocess.run(
                ["git", "-C", str(external), "status", "--porcelain"], capture_output=True, text=True, check=True
            ).stdout
            self.assertEqual(before, after)
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(external), "log", "--oneline"], capture_output=True, text=True, check=True
                ).stdout.count("\n"), 1,
            )


if __name__ == "__main__":
    unittest.main()

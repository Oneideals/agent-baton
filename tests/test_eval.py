import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BATON = ROOT / "bin" / "baton"
BATON_EVAL = ROOT / "bin" / "baton-eval"


class EvalSuiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-eval-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.env = dict(os.environ, HOME=str(self.home), BATON_TEST="1")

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


if __name__ == "__main__":
    unittest.main()

"""Aggregate repeated database benchmark reports without trusting stdout."""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from tools.summarize_db_bench import aggregate, evaluate, main

CLEAN = {
    "write": {"errors": 0, "throughput_per_s": 100.0},
    "backup": {"restore_ok": True, "restore_rows": 10},
    "revision_race": {"lost_update": False, "successes": 5},
    "idempotency": {"errors": 0, "single_row": True, "stable_receipt": True},
    "restart": {"preserved": True},
}


def report(**overrides: dict) -> dict:
    workloads = {"sqlite": json.loads(json.dumps(CLEAN))}
    workloads["sqlite"].update(overrides)
    return {"schema_version": 1, "workloads": workloads}


class AggregateTest(unittest.TestCase):
    def test_numeric_and_boolean_summary(self) -> None:
        values = [1, 2, 2, 5, True, False, "graceful"]
        result = aggregate(values)
        self.assertEqual(result["samples"], 7)
        self.assertEqual(result["min"], 1)
        self.assertEqual(result["median"], 2)
        self.assertEqual(result["max"], 5)
        self.assertEqual(result["true_count"], 1)
        self.assertFalse(result["all_true"])
        self.assertEqual(result["values"], ["graceful"])

    def test_boolean_only_suppresses_numeric_range(self) -> None:
        result = aggregate([True, True])
        self.assertNotIn("median", result)
        self.assertTrue(result["all_true"])


class EvaluateTest(unittest.TestCase):
    def test_clean_report_passes(self) -> None:
        self.assertEqual(evaluate(report()), [])

    def test_write_errors_fail(self) -> None:
        failures = evaluate(report(write={"errors": 2}))
        self.assertEqual(failures, ["sqlite: write errors"])

    def test_lost_update_fails(self) -> None:
        failures = evaluate(report(revision_race={"lost_update": True}))
        self.assertEqual(failures, ["sqlite: lost update"])

    def test_idempotency_regression_fails(self) -> None:
        failures = evaluate(report(idempotency={"errors": 0, "single_row": False, "stable_receipt": True}))
        self.assertEqual(failures, ["sqlite: idempotency"])

    def test_crash_and_restart_and_restore_fail(self) -> None:
        failures = evaluate(
            report(
                crash={"lost_acknowledged_write": True},
                restart={"preserved": False},
                backup={"restore_ok": False},
            )
        )
        self.assertEqual(
            failures,
            ["sqlite: crash", "sqlite: restart", "sqlite: restore"],
        )

    def test_missing_metrics_are_not_failures(self) -> None:
        self.assertEqual(evaluate({"workloads": {"sqlite": {}}}), [])


class MainTest(unittest.TestCase):
    def test_summary_of_three_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp_path = pathlib.Path(temp)
            paths = []
            for index, throughput in enumerate((90.0, 100.0, 110.0)):
                item = report(write={"errors": 0, "throughput_per_s": throughput})
                path = temp_path / f"run-{index}.json"
                path.write_text(json.dumps(item), encoding="utf-8")
                paths.append(path)
            output = temp_path / "summary.json"
            code = main([str(path) for path in paths] + ["--output", str(output)])
            self.assertEqual(code, 0)
            summary = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(summary["all_ok"])
            self.assertEqual(summary["failures"], [])
            self.assertEqual(list(summary["backends"]), ["sqlite"])
            self.assertEqual(summary["backends"]["sqlite"]["write.throughput_per_s"]["median"], 100.0)

    def test_failed_run_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            temp_path = pathlib.Path(temp)
            path = temp_path / "bad.json"
            path.write_text(json.dumps(report(write={"errors": 1})), encoding="utf-8")
            output = temp_path / "summary.json"
            code = main([str(path), "--output", str(output)])
            self.assertEqual(code, 1)
            summary = json.loads(output.read_text(encoding="utf-8"))
            self.assertFalse(summary["all_ok"])
            self.assertEqual(summary["failures"], ["bad.json: sqlite: write errors"])


if __name__ == "__main__":
    unittest.main()

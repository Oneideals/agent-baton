"""Scalar evaluator tests; fake backend is protocol-only, never semantic evidence."""
import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import hindsight_evidence_poc as poc


class FixtureBackend:
    def __init__(self):
        self.banks = {}

    def request(self, method, path):
        assert (method, path) == ("GET", "/v1/version")
        return {"api_version": "test-protocol-only"}

    def seed(self, bank, events):
        self.banks[bank] = events

    def recall(self, bank, query):
        return [{"metadata": {"baton_source_id": event["id"]}, "text": "seed=99。",
                 "scores": {"final": 1 - index / 100, "reranker": .99, "semantic": .99}}
                for index, event in enumerate(self.banks[bank])]


class EvidencePocTests(unittest.TestCase):
    def test_full_source_check_handles_values_conflicts_and_scope(self):
        result = poc.canonical_checks(poc.load_dataset())
        self.assertEqual(result["mode"], "all_current_fixture_sources_not_retrieval")
        self.assertEqual(result["metrics"]["positive_cases"], 9)
        self.assertEqual(result["metrics"]["exact_value_cases"], 9)
        self.assertEqual(result["metrics"]["no_answer_cases"], 10)
        self.assertEqual(result["metrics"]["unsupported_answer_cases"], 0)
        rows = {row["id"]: row for row in result["cases"]}
        self.assertEqual(rows["seed-conflict"]["evidence_check"]["status"], "conflicting")
        self.assertEqual(rows["seed-private-expired"]["fused"], [])
        self.assertEqual(rows["timeout-missing"]["fused"], [])
        self.assertEqual(rows["unknown-numeric-slot"]["evidence_check"]["status"], "unsupported_value")

    def test_offline_cannot_claim_live_success(self):
        with mock.patch.object(poc.LocalHindsight, "request", side_effect=AssertionError("network")):
            report = poc.run(poc.load_dataset())
        self.assertEqual(report["mode"], "offline_grammar_only")
        self.assertIsNone(report["live_value_metrics"])
        self.assertIsNone(report["ungated_fusion_metrics"])
        self.assertIsNone(report["accepted_on_synthetic_fixture"])
        self.assertFalse(report["production_ready"])

    def test_complete_protocol_run_uses_same_candidates_before_after(self):
        backend = FixtureBackend()
        report = poc.run(poc.load_dataset(), backend)
        self.assertTrue(report["accepted_on_synthetic_fixture"])
        self.assertEqual(report["live_value_metrics"]["exact_value_cases"], 9)
        self.assertEqual(report["live_value_metrics"]["unsupported_answer_cases"], 0)
        self.assertEqual(report["ungated_fusion_metrics"]["no_answer_false_positive_rate"], 1)
        all_keys = {event["memory_key"] for events in backend.banks.values() for event in events}
        self.assertFalse({"private-seed", "expired-seed", "private-replacement"} & all_keys)
        self.assertEqual(len(backend.banks), 5)
        for row in report["experiment"]["cases"]:
            self.assertIsNotNone(row["ungated"])
            self.assertFalse(row["fallback"])
            for proof in row["evidence_check"]["proofs"]:
                self.assertIn(proof["memory_key"], row["fused"])

    def test_backend_failure_never_counts_as_accepted(self):
        backend = FixtureBackend()
        with mock.patch.object(backend, "recall", side_effect=poc.BackendError("outage")):
            report = poc.run(poc.load_dataset(), backend)
        self.assertFalse(report["semantic_evaluation_complete"])
        self.assertIsNone(report["accepted_on_synthetic_fixture"])
        self.assertIsNone(report["live_value_metrics"])
        self.assertTrue(all(row["fallback"] for row in report["experiment"]["cases"]))

    def test_value_metric_rejects_wrong_value_unit_or_source(self):
        row = {"relevant": ["seed"], "expected_values": {"random_seed": "0"}, "fused": ["seed"],
               "evidence_check": {"status": "supported", "proofs": [{"memory_key": "seed",
                   "attribute": "random_seed", "value": "0", "unit": "integer"}]}}
        self.assertEqual(poc.value_metrics([row])["exact_value_cases"], 1)
        for replacement in [{"value": "99"}, {"unit": "seconds"}, {"memory_key": "other"}]:
            bad = {**row, "evidence_check": {"status": "supported", "proofs": [
                {**row["evidence_check"]["proofs"][0], **replacement}]}}
            with self.subTest(replacement=replacement):
                self.assertEqual(poc.value_metrics([bad])["exact_value_cases"], 0)
        self.assertEqual(poc.value_metrics([{**row, "fused": []}])["exact_value_cases"], 0)

    def test_cli_refuses_to_overwrite_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "report.json"
            path.write_text("keep", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(poc.main(["--output", str(path)]), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), "keep")


class PathEvaluatorTests(unittest.TestCase):
    def test_full_path_source_check_and_lifecycle(self):
        dataset = poc.load_dataset("paths")
        result = poc.canonical_checks(dataset)
        self.assertEqual(result["metrics"]["positive_cases"], 14)
        self.assertEqual(result["metrics"]["exact_value_cases"], 14)
        self.assertEqual(result["metrics"]["no_answer_cases"], 18)
        self.assertEqual(result["metrics"]["unsupported_answer_cases"], 0)
        rows = {row["id"]: row for row in result["cases"]}
        self.assertEqual(rows["hash-original-failure"]["evidence_check"]["status"], "missing")
        self.assertEqual(rows["hash-path-conflict"]["evidence_check"]["status"], "conflicting")
        self.assertEqual(rows["hash-private-expired-retired"]["fused"], [])
        self.assertEqual(rows["hash-latest-private-replacement"]["fused"], [])
        self.assertEqual(rows["unbound-file-question"]["evidence_check"]["status"], "unsupported_path")

    def test_path_protocol_run_and_combined_scalar_regression(self):
        backend = FixtureBackend()
        report = poc.run(poc.load_dataset("all"), backend)
        self.assertEqual(report["dataset_kind"], "all")
        self.assertTrue(report["accepted_on_synthetic_fixture"])
        self.assertEqual(report["live_value_metrics"]["exact_value_cases"], 23)
        self.assertEqual(report["live_value_metrics"]["no_answer_cases"], 28)
        self.assertEqual(report["live_value_metrics"]["unsupported_answer_cases"], 0)
        all_keys = {event["memory_key"] for events in backend.banks.values() for event in events}
        self.assertFalse({"private-hash-file", "expired-hash-file", "retired-hash-file", "replaced-hash-file"} & all_keys)

    def test_path_unit_is_not_an_integer_and_dataset_selection_is_explicit(self):
        row = {"relevant": ["log"], "expected_values": {"file_path": "logs/a.log"}, "fused": ["log"],
               "evidence_check": {"status": "supported", "proofs": [{"memory_key": "log",
                   "attribute": "file_path", "value": "logs/a.log", "unit": "path"}]}}
        self.assertEqual(poc.value_metrics([row])["exact_value_cases"], 1)
        row["evidence_check"]["proofs"][0]["unit"] = "integer"
        self.assertEqual(poc.value_metrics([row])["exact_value_cases"], 0)
        with self.assertRaises(ValueError):
            poc.load_dataset("invalid")


if __name__ == "__main__":
    unittest.main()

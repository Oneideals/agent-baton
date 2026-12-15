"""No-service tests for evaluator qualification and run-owned cleanup."""
import copy
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import hindsight_topic_poc as poc


def report():
    metrics = {"recall@5": .75, "no_answer_false_positive_rate": 0}
    return {"semantic_evaluation_complete": True, "recall_improved": True,
            "metrics": {"baseline": metrics.copy(), "fused": metrics.copy(), "hindsight": metrics.copy()},
            "groups": {"literal": {"baseline": metrics.copy(), "fused": {"recall@5": 1}, "hindsight": metrics.copy()}}}


class TopicEvaluatorTests(unittest.TestCase):
    def test_live_qualification_requires_cleanup_and_quality(self):
        client = mock.Mock()
        client.cleanup.return_value = True
        with mock.patch.object(poc.recall, "evaluate", side_effect=[report(), report()]) as evaluate:
            result = poc.run(client)
        self.assertTrue(result["accepted"])
        self.assertFalse(result["production_ready"])
        self.assertEqual(evaluate.call_count, 2)
        self.assertTrue(all(call.kwargs == {"require_evidence": True, "require_topic": True}
                            for call in evaluate.call_args_list))
        client.cleanup.assert_called_once()

    def test_failed_cleanup_invalidates_all_semantic_claims(self):
        client = mock.Mock()
        client.cleanup.return_value = False
        with mock.patch.object(poc.recall, "evaluate", side_effect=[report(), report()]):
            result = poc.run(client)
        self.assertFalse(result["accepted"])
        for value in result["reports"].values():
            self.assertFalse(value["semantic_evaluation_complete"])
            self.assertIsNone(value["metrics"]["fused"])
            self.assertIsNone(value["groups"]["literal"]["fused"])
            self.assertIsNone(value["recall_improved"])

    def test_exception_still_cleans_run_owned_banks(self):
        client = mock.Mock()
        with mock.patch.object(poc.recall, "evaluate", side_effect=poc.recall.BackendError("failed")):
            with self.assertRaises(poc.recall.BackendError):
                poc.run(client)
        client.cleanup.assert_called_once()

    def test_offline_never_claims_acceptance(self):
        with mock.patch.object(poc.recall, "evaluate", side_effect=[report(), report()]):
            result = poc.run()
        self.assertFalse(result["accepted"])
        self.assertIsNone(result["cleanup"])
        self.assertIsNone(result["reports"]["regression"]["metrics"]["fused"])

    def test_register_before_partial_seed_failure_and_delete_only_owned(self):
        client = poc.OwnedClient("http://127.0.0.1:18888")
        bank = "baton-poc-" + "a" * 32 + "-alpha"
        with mock.patch.object(client, "request", side_effect=poc.recall.BackendError("failed")):
            with self.assertRaises(poc.recall.BackendError):
                client.seed(bank, [])
        self.assertEqual(client.owned, [bank])
        with mock.patch.object(client, "request", return_value={"success": True}) as request:
            self.assertTrue(client.cleanup())
        request.assert_called_once_with("DELETE", client.bank_path(bank))
        for foreign in ["existing-user-bank", "baton-poc-existing", bank]:
            with self.subTest(bank=foreign), mock.patch.object(client, "request") as request:
                with self.assertRaises(poc.recall.BackendError):
                    client.seed(foreign, [])
                request.assert_not_called()


if __name__ == "__main__":
    unittest.main()

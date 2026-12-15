"""Offline tests for cutoff calibration, fail-closed gating and honest reporting."""
import copy
import math
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import hindsight_recall_poc as recall
import hindsight_abstention_poc as abstention


def row(identifier, relevant, score, baseline=None):
    return {"id": identifier, "relevant": relevant, "baseline": baseline or [],
            "hindsight": ["good"], "fused": ["good"], "fallback": False,
            "scores": {"good": {"final": score, "reranker": score, "semantic": score}}}


class AbstentionPocTests(unittest.TestCase):
    def test_gate_filters_semantic_and_lexical_fusion_together(self):
        scores = {"weak": {"final": .8, "reranker": .1},
                  "strong": {"final": .7, "reranker": .9}}
        semantic, fused = recall.rank_candidates(["weak", "not-retrieved"], scores, min_score=.5)
        self.assertEqual(semantic, ["strong"])
        self.assertEqual(fused, ["strong"])
        self.assertEqual(recall.rank_candidates(["weak"], scores)[1][0], "weak")

    def test_complete_rejection_is_empty_not_baseline_fallback(self):
        scores = {"weak": {"final": .8, "reranker": .1}}
        self.assertEqual(recall.rank_candidates(["weak"], scores, min_score=.5), ([], []))
        event = {"id": "weak", "memory_key": "weak"}
        store, client = mock.Mock(), mock.Mock()
        store.recall.return_value = [event]
        store.active_memories.return_value = [event]
        client.recall.return_value = [{"metadata": {"baton_source_id": "weak"},
                                       "scores": {"final": .8, "reranker": .1}}]
        result = recall.enhanced_recall(store, None, "unrelated", client, {"global": "g"}, {}, min_score=.5)
        self.assertTrue(result["abstained"])
        self.assertFalse(result["fallback"])
        self.assertEqual(result["fused"], [])
        self.assertEqual(result["threshold_filtered"], 1)

    def test_margin_rejects_ambiguous_high_scoring_candidates(self):
        scores = {"a": {"final": .99, "reranker": .99, "semantic": .85},
                  "b": {"final": .98, "reranker": .98, "semantic": .849}}
        self.assertEqual(recall.rank_candidates(["a"], scores, min_score=.9, min_margin=.01), ([], []))

    def test_margin_requires_semantic_and_reranker_agreement(self):
        scores = {"a": {"final": .01, "reranker": .01, "semantic": .9},
                  "b": {"final": .99, "reranker": .99, "semantic": .8}}
        self.assertEqual(recall.rank_candidates([], scores, min_score=.5, min_margin=.01), ([], []))
        scores["a"]["reranker"] = .9
        self.assertEqual(recall.rank_candidates([], scores, min_score=.5, min_margin=.01), (["a"], ["a"]))

    def test_literal_rescue_is_not_a_natural_language_bypass(self):
        event = {"id": "a", "memory_key": "racy-git", "summary": "Git stat-cache avoids this problem"}
        self.assertEqual(recall.literal_lookup_ids("stat-cache", [event]), ["a"])
        self.assertEqual(recall.literal_lookup_ids("racy-git", [event]), ["a"])
        self.assertEqual(recall.literal_lookup_ids("What is the stat-cache algorithm?", [event]), [])
        self.assertEqual(recall.literal_lookup_ids("这个算法有哪些细节", [event]), [])
        self.assertEqual(recall.literal_lookup_ids("hi", [event]), [])
        scores = {"a": {"final": .1, "reranker": .01, "semantic": .1}}
        self.assertEqual(recall.rank_candidates(["a"], scores, min_score=.9, min_margin=.01,
                                               literal_ids=["a"]), ([], ["a"]))
        self.assertEqual(recall.rank_candidates(["a"], scores, min_score=.9, min_margin=.01), ([], []))

    def test_invalid_margin_and_missing_semantic_scores_fail_closed(self):
        for margin in [-1, 1.1, float("nan"), True]:
            with self.subTest(margin=margin), self.assertRaises(ValueError):
                recall.rank_candidates([], {}, min_score=.5, min_margin=margin)
        with self.assertRaises(ValueError):
            recall.rank_candidates([], {}, min_margin=.1)
        with self.assertRaises(recall.BackendError):
            recall.rank_candidates([], {"a": {"final": .9, "reranker": .9}}, min_score=.5, min_margin=.01)

    def test_margin_calibration_does_not_need_holdout_labels(self):
        positive = row("p", ["good"], .9)
        positive["scores"]["wrong"] = {"final": .99, "reranker": .99, "semantic": .8}
        negative = row("n", [], .85)
        negative["scores"]["wrong"] = {"final": .84, "reranker": .84, "semantic": .849}
        choice = abstention.choose_threshold([positive, negative], with_margin=True)
        self.assertTrue(choice["qualified"])
        self.assertGreater(choice["min_margin"], 0)
        self.assertEqual(choice["metrics"]["recall@5"], 1)
        self.assertEqual(choice["metrics"]["no_answer_false_positive_rate"], 0)

    def test_cutoff_boundary_is_inclusive(self):
        scores = {"equal": {"final": .1, "semantic": .8}}
        self.assertEqual(recall.rank_candidates([], scores, min_score=.8, score_field="semantic")[0], ["equal"])
        self.assertEqual(recall.rank_candidates([], scores, min_score=math.nextafter(.8, 1),
                                               score_field="semantic"), ([], []))

    def test_missing_or_invalid_relevance_is_not_treated_as_confident(self):
        for value in [None, "0.9", True, float("nan"), float("inf"), -1, 1.1]:
            with self.subTest(value=value), self.assertRaises(recall.BackendError):
                recall.rank_candidates([], {"id": {"final": .8, "reranker": value}}, min_score=.5)

    def test_invalid_thresholds_and_fields_are_rejected_even_for_empty_candidates(self):
        for cutoff in [-1, 1.1, True, float("nan"), float("inf")]:
            with self.subTest(cutoff=cutoff), self.assertRaises(ValueError):
                recall.rank_candidates([], {}, min_score=cutoff)
        with self.assertRaises(ValueError):
            recall.rank_candidates([], {}, score_field="unknown")

    def test_threshold_selection_uses_only_calibration_and_preserves_positives(self):
        rows = [row("positive", ["good"], .8), row("negative", [], .2)]
        original = copy.deepcopy(rows)
        choice = abstention.choose_threshold(rows)
        self.assertTrue(choice["qualified"])
        self.assertEqual(choice["selection_uses"], "calibration_only")
        self.assertGreater(choice["min_score"], .2)
        self.assertLessEqual(choice["min_score"], .8)
        self.assertEqual(choice["metrics"]["recall@5"], 1)
        self.assertEqual(choice["metrics"]["no_answer_false_positive_rate"], 0)
        self.assertEqual(rows, original)

    def test_reject_everything_is_not_a_successful_threshold(self):
        rows = [row("positive", ["good"], .2), row("negative", [], .9)]
        choice = abstention.choose_threshold(rows)
        self.assertFalse(choice["qualified"])
        self.assertEqual(choice["metrics"]["recall@5"], 0)
        self.assertEqual(choice["metrics"]["no_answer_false_positive_rate"], 0)

    def test_calibration_requires_both_labels_and_live_scores(self):
        for rows in [[row("positive", ["good"], .8)], [row("negative", [], .8)]]:
            with self.assertRaises(ValueError):
                abstention.choose_threshold(rows)
        with self.assertRaises(recall.BackendError):
            abstention.choose_threshold([row("p", ["good"], .8), {**row("n", [], .1), "fallback": True}])

    def test_gate_can_recover_filtered_candidates_beyond_original_top_k(self):
        scores = {"wrong": {"final": .9, "reranker": .1},
                  "right": {"final": .8, "reranker": .9}}
        semantic, fused = recall.rank_candidates([], scores, limit=1, min_score=.5)
        self.assertEqual(semantic, ["right"])
        self.assertEqual(fused, ["right"])

    def test_holdout_failures_do_not_retune_the_frozen_cutoff(self):
        calibration_rows = [row("p", ["good"], .8), row("n", [], .2)]
        calibration = {"semantic_evaluation_complete": True, "cases": calibration_rows}
        holdout_rows = [row("p2", ["good"], .1), row("n2", [], .9)]
        holdout = {"semantic_evaluation_complete": True, "cases": holdout_rows}
        regression = {"semantic_evaluation_complete": True,
                      "metrics": {"fused": {"recall@5": 1, "no_answer_false_positive_rate": 0}}}
        expected = abstention.choose_threshold(calibration_rows)
        with mock.patch.object(recall, "evaluate", side_effect=[calibration, holdout, regression]) as evaluate:
            report = abstention.run(client=mock.Mock())
        self.assertFalse(report["accepted"])
        self.assertEqual(report["threshold"], expected)
        self.assertEqual(evaluate.call_args.args[-2:], (expected["min_score"], expected["score_field"]))
        self.assertEqual(report["holdout_gated_metrics"]["fused"]["no_answer_false_positive_rate"], 1)
        self.assertEqual(report["holdout_gated_metrics"]["fused"]["recall@5"], 0)

    def test_incomplete_holdout_is_a_failure_not_a_low_quality_success(self):
        calibration = {"semantic_evaluation_complete": True,
                       "cases": [row("p", ["good"], .8), row("n", [], .2)]}
        with mock.patch.object(recall, "evaluate", side_effect=[calibration,
                              {"semantic_evaluation_complete": False}]):
            with self.assertRaises(recall.BackendError):
                abstention.run(client=mock.Mock())

    def test_offline_mode_never_selects_a_threshold(self):
        with mock.patch.object(recall, "evaluate", return_value={"mode": "baseline_only"}):
            report = abstention.run()
        self.assertIsNone(report["threshold"])
        self.assertFalse(report["accepted"])


if __name__ == "__main__":
    unittest.main()

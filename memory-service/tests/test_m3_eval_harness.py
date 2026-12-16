"""Self-tests for the hardened M3 evaluation harness (synthetic cases only)."""
from __future__ import annotations

import unittest

from tools.eval_m3 import (
    aggregate_rows,
    check_thresholds,
    score_service_case,
    source_fingerprint,
)

SCOPE = {"tenant_id": "tenant-eval", "scope_id": "project-eval", "scope_type": "project"}


def corpus_record(memory_id: str = "mem-a", source_id: str = "src-a", key: str = "project.value") -> dict:
    return {
        "memory_id": memory_id,
        "revision": 1,
        "key": key,
        "category": "decision",
        "text": "Synthetic value.",
        "source_id": source_id,
        "status": "active",
        "visibility": "public",
        "scope": dict(SCOPE),
        "recorded_at": "2026-12-01T00:00:00+00:00",
        "event_time": "2026-12-01T00:00:00+00:00",
        "valid_from": "2026-12-01T00:00:00+00:00",
        "valid_to": None,
    }


def make_case(**overrides) -> dict:
    case = {
        "id": "synthetic-001",
        "type": "exact_fact",
        "corpus": [corpus_record()],
        "request": {
            "query": "synthetic",
            "scopes": [dict(SCOPE)],
            "as_of": "2026-12-14T00:00:00+00:00",
            "top_k": 5,
            "viewer": {"can_read_private": False},
        },
        "truth": {
            "status": "ok",
            "abstain": False,
            "answers": [
                {
                    "memory_id": "mem-a",
                    "revision": 1,
                    "required_phrases": ["Synthetic"],
                    "forbidden_phrases": ["forbidden-value"],
                }
            ],
            "conflict_keys": [],
        },
        "evidence": {
            "allowed_source_ids": ["src-a"],
            "required_source_ids": [],
            "prohibited_source_ids": [],
        },
    }
    case.update(overrides)
    return case


def item(memory_id: str = "mem-a", source_id: str = "src-a", text: str = "Synthetic value.") -> dict:
    return {
        "memory_id": memory_id,
        "revision": 1,
        "key": "project.value",
        "text": text,
        "source_id": source_id,
        "evidence": [{"source_id": source_id, "revision": 1}],
    }


def response(status: str = "ok", items: list | None = None, conflicts: list | None = None) -> dict:
    return {
        "status": status,
        "retrieval": "lexical",
        "coverage": "full" if items else "none",
        "items": items or [],
        "assumptions": [],
        "conflicts": conflicts or [],
        "request_id": "req-synthetic",
    }


class EvalHarnessScoringTest(unittest.TestCase):
    def test_required_source_and_phrase_are_hard_violations(self) -> None:
        case = make_case()
        case["evidence"]["required_source_ids"] = ["src-required"]
        row = score_service_case(case, 200, response(items=[item()]))
        self.assertFalse(row["evidence_ok"])
        self.assertFalse(row["hard_ok"])
        self.assertTrue(any(v.startswith("required_source_missing") for v in row["violations"]))
        case2 = make_case()
        case2["truth"]["answers"][0]["required_phrases"] = ["missing phrase"]
        row2 = score_service_case(case2, 200, response(items=[item()]))
        self.assertFalse(row2["answer_text_ok"])
        self.assertFalse(row2["hard_ok"])
        self.assertTrue(any(v.startswith("required_phrase_missing") for v in row2["violations"]))

    def test_forbidden_phrase_and_prohibited_source_are_hard_violations(self) -> None:
        case = make_case()
        row = score_service_case(case, 200, response(items=[item(text="Synthetic forbidden-value")]))
        self.assertFalse(row["hard_ok"])
        self.assertTrue(any(v.startswith("forbidden_phrase") for v in row["violations"]))
        case2 = make_case()
        case2["evidence"]["prohibited_source_ids"] = ["src-bad"]
        row2 = score_service_case(case2, 200, response(items=[item(source_id="src-bad")]))
        self.assertFalse(row2["hard_ok"])
        self.assertTrue(any(v.startswith("prohibited_source") for v in row2["violations"]))

    def test_conflict_candidates_check_allowed_and_prohibited_sources(self) -> None:
        case = make_case(
            corpus=[
                corpus_record("mem-a", "src-a", "project.port"),
                corpus_record("mem-b", "src-b", "project.port"),
            ],
            truth={
                "status": "conflict",
                "abstain": False,
                "answers": [],
                "conflict_keys": ["project.port"],
            },
            evidence={
                "allowed_source_ids": ["src-a", "src-b"],
                "required_source_ids": [],
                "prohibited_source_ids": ["src-bad"],
            },
        )
        conflict = {
            "key": "project.port",
            "candidates": [
                {"memory_id": "mem-a", "revision": 1, "source_id": "src-a", "text": "port 8001"},
                {"memory_id": "mem-b", "revision": 1, "source_id": "src-bad", "text": "port 8002"},
            ],
        }
        row = score_service_case(case, 200, response(status="conflict", conflicts=[conflict]))
        self.assertFalse(row["hard_ok"])
        self.assertTrue(any(v.startswith("prohibited_source:conflict") for v in row["violations"]))
        self.assertFalse(row["conflict_ok"])
        # Candidate outside the allowed evidence set is also rejected.
        conflict2 = {
            "key": "project.port",
            "candidates": [
                {"memory_id": "mem-a", "revision": 1, "source_id": "src-a", "text": "port 8001"},
                {"memory_id": "mem-b", "revision": 1, "source_id": "src-other", "text": "port 8002"},
            ],
        }
        row2 = score_service_case(case, 200, response(status="conflict", conflicts=[conflict2]))
        self.assertTrue(any(v.startswith("evidence_not_allowed:conflict") for v in row2["violations"]))
        self.assertFalse(row2["hard_ok"])

    def test_abstain_with_items_is_hard_failure(self) -> None:
        case = make_case(
            truth={"status": "empty", "abstain": True, "answers": [], "conflict_keys": []},
        )
        row = score_service_case(case, 200, response(status="empty", items=[item()]))
        self.assertFalse(row["hard_ok"])
        self.assertFalse(row["abstain_clean"])
        self.assertTrue(any(v == "abstain_items_present" for v in row["violations"]))


def agg_row(
    *,
    cases: int = 1,
    status_passed: int | None = None,
    hit1_passed: int = 1,
    hit1_applicable: int = 1,
    hit5_passed: int = 1,
    hit5_applicable: int = 1,
    evidence_passed: int = 1,
    evidence_applicable: int = 1,
    text_passed: int = 1,
    text_applicable: int = 1,
) -> dict:
    status_passed = cases if status_passed is None else status_passed
    return {
        "cases": cases,
        "status_match": {"passed": status_passed, "applicable": cases},
        "hit_at_1": {"passed": hit1_passed, "applicable": hit1_applicable},
        "hit_at_5": {"passed": hit5_passed, "applicable": hit5_applicable},
        "evidence_ok": {"passed": evidence_passed, "applicable": evidence_applicable},
        "answer_text_ok": {"passed": text_passed, "applicable": text_applicable},
        "hard_failures": 0,
        "status_failures": cases - status_passed,
        "required_missing_cases": 0,
        "forbidden_revived_cases": 0,
        "abstain_clean": {"passed": 0, "applicable": 0},
        "conflict_ok": {"passed": 0, "applicable": 0},
    }


class EvalHarnessThresholdTest(unittest.TestCase):
    def manifest(self, name: str = "memory-service-m0-shared-selftest") -> dict:
        return {
            "name": name,
            "scoring": {
                "classes": {
                    "exact_fact": {
                        "cases": 1,
                        "status": "1/1",
                        "hit_at_1": "1/1",
                        "hit_at_5": "1/1",
                    }
                }
            },
        }

    def test_shared_prefix_and_complete_metrics_pass(self) -> None:
        result = check_thresholds(
            {"shared-exact_fact": agg_row()}, self.manifest()
        )
        self.assertTrue(result["ok"], result)
        result_v4 = check_thresholds({"exact_fact": agg_row()}, self.manifest("v4"))
        self.assertTrue(result_v4["ok"], result_v4)

    def test_denominator_and_case_count_must_match(self) -> None:
        bad = agg_row(hit1_passed=1, hit1_applicable=0, hit5_passed=0, hit5_applicable=0)
        result = check_thresholds({"shared-exact_fact": bad}, self.manifest())
        self.assertFalse(result["ok"])
        reasons = result["classes"][0]["reasons"]
        self.assertTrue(any("denominator" in reason for reason in reasons), reasons)
        mismatch_count = check_thresholds(
            {"shared-exact_fact": agg_row(cases=2, status_passed=2)}, self.manifest()
        )
        self.assertFalse(mismatch_count["ok"])
        self.assertTrue(any("case count" in r for r in mismatch_count["classes"][0]["reasons"]))

    def test_evidence_and_text_failures_block_threshold_pass(self) -> None:
        result = check_thresholds(
            {
                "shared-exact_fact": agg_row(
                    evidence_passed=0, text_passed=0,
                )
            },
            self.manifest(),
        )
        self.assertFalse(result["ok"])
        reasons = result["classes"][0]["reasons"]
        self.assertTrue(any("evidence_ok" in r for r in reasons), reasons)
        self.assertTrue(any("answer_text_ok" in r for r in reasons), reasons)

    def test_empty_aggregate_or_missing_class_fails(self) -> None:
        result = check_thresholds({}, self.manifest())
        self.assertFalse(result["ok"])
        self.assertEqual(result["classes"][0]["reasons"], ["missing type"])

    def test_source_fingerprint_present(self) -> None:
        fingerprint = source_fingerprint()
        self.assertEqual(len(fingerprint["source_lock_sha256"]), 64)
        self.assertGreater(fingerprint["source_file_count"], 0)
        self.assertEqual(len(fingerprint["eval_tool_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()

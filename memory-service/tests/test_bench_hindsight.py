"""Unit checks for the engine-layer retrieval harness."""
from __future__ import annotations

import unittest

from tools.bench_hindsight import aggregate, eligible_items, normalize_results, score_case


def item(
    memory_id: str = "m1",
    revision: int = 1,
    *,
    status: str = "active",
    visibility: str = "public",
    valid_from: str = "2026-01-01T00:00:00+08:00",
    valid_to: str | None = None,
    recorded_at: str = "2026-01-01T00:00:00+08:00",
    scope_id: str = "project-a",
    key: str = "k",
    text: str = "value is 1",
    source_id: str = "src-1",
) -> dict:
    return {
        "memory_id": memory_id,
        "revision": revision,
        "status": status,
        "visibility": visibility,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "recorded_at": recorded_at,
        "event_time": recorded_at,
        "scope": {"tenant_id": "t", "scope_id": scope_id, "scope_type": "project"},
        "key": key,
        "text": text,
        "source_id": source_id,
        "category": "decision",
        "supersedes": None,
    }


def case(corpus: list[dict], *, as_of: str = "2026-06-01T00:00:00+08:00", private: bool = False, status: str = "ok", answers: list[dict] | None = None, abstain: bool = False, conflict_keys: list[str] | None = None, required: list[str] | None = None, prohibited: list[str] | None = None, allowed: list[str] | None = None, time_intent: str | None = None) -> dict:
    pairs = {(a["memory_id"], a["revision"]) for a in (answers or [])}
    if allowed is None:
        allowed = [c["source_id"] for c in corpus if (c["memory_id"], c["revision"]) in pairs]
    request = {
        "query": "q",
        "as_of": as_of,
        "scopes": [{"tenant_id": "t", "scope_id": "project-a", "scope_type": "project"}],
        "viewer": {"can_read_private": private},
    }
    if time_intent is not None:
        request["time_intent"] = time_intent
    return {
        "id": "case-1",
        "type": "exact_fact",
        "request": request,
        "corpus": corpus,
        "truth": {
            "status": status,
            "abstain": abstain,
            "answers": answers or [],
            "conflict_keys": conflict_keys or [],
        },
        "evidence": {
            "allowed_source_ids": allowed,
            "required_source_ids": required or [],
            "prohibited_source_ids": prohibited or [],
        },
    }


def answer(memory_id: str = "m1", revision: int = 1, required_phrases: list[str] | None = None, forbidden_phrases: list[str] | None = None) -> dict:
    return {
        "memory_id": memory_id,
        "revision": revision,
        "required_phrases": required_phrases or [],
        "forbidden_phrases": forbidden_phrases or [],
    }


def hit(memory_id: str = "m1", revision: int = 1, source_id: str = "src-1", text: str = "value is 1") -> dict:
    return {"memory_id": memory_id, "revision": revision, "source_id": source_id, "text": text, "score": 1.0}


class EligibleTest(unittest.TestCase):
    def test_active_item_is_eligible(self) -> None:
        self.assertEqual(len(eligible_items(case([item()]))), 1)

    def test_revoked_and_deleted_are_excluded(self) -> None:
        self.assertEqual(eligible_items(case([item(status="revoked")])), [])
        self.assertEqual(eligible_items(case([item(status="deleted")])), [])

    def test_superseded_item_is_eligible_when_valid_at_as_of(self) -> None:
        old = item(status="superseded", valid_to="2026-07-01T00:00:00+08:00")
        self.assertEqual(len(eligible_items(case([old]))), 1)

    def test_instant_query_includes_valid_to_boundary(self) -> None:
        old = item(status="superseded", valid_to="2026-06-01T00:00:00+08:00")
        self.assertEqual(len(eligible_items(case([old], as_of="2026-06-01T00:00:00+08:00"))), 1)
        after = case([old], as_of="2026-06-01T00:00:01+08:00")
        self.assertEqual(eligible_items(after), [])

    def test_date_query_excludes_valid_to_boundary(self) -> None:
        old = item(status="superseded", valid_to="2026-06-01T00:00:00+08:00")
        boundary = case([old], as_of="2026-06-01T00:00:00+08:00", time_intent="date")
        self.assertEqual(eligible_items(boundary), [])
        before = case([old], as_of="2026-05-31T23:59:59+08:00", time_intent="date")
        self.assertEqual(len(eligible_items(before)), 1)

    def test_date_query_hides_successor_recorded_later(self) -> None:
        old = item(memory_id="m1", revision=1, status="superseded", valid_to="2026-06-01T00:00:00+08:00")
        new = item(memory_id="m1", revision=2, valid_from="2026-06-01T00:00:00+08:00", recorded_at="2026-06-01T00:30:00+08:00")
        date_case = case([old, new], as_of="2026-06-01T00:00:00+08:00", time_intent="date")
        self.assertEqual(eligible_items(date_case), [])
        instant_case = case([old, new], as_of="2026-06-01T00:00:00+08:00")
        self.assertEqual([(i["memory_id"], i["revision"]) for i in eligible_items(instant_case)], [("m1", 1)])

    def test_recorded_after_as_of_is_excluded(self) -> None:
        new = item(recorded_at="2026-06-01T00:30:00+08:00")
        self.assertEqual(eligible_items(case([new], as_of="2026-06-01T00:00:00+08:00")), [])

    def test_not_yet_valid_is_excluded(self) -> None:
        future = item(valid_from="2026-07-01T00:00:00+08:00")
        self.assertEqual(eligible_items(case([future])), [])

    def test_private_requires_permission(self) -> None:
        private = item(visibility="private")
        self.assertEqual(eligible_items(case([private])), [])
        self.assertEqual(len(eligible_items(case([private], private=True))), 1)

    def test_other_scope_is_excluded(self) -> None:
        other = item(scope_id="project-b")
        self.assertEqual(eligible_items(case([other])), [])


class NormalizeTest(unittest.TestCase):
    def test_metadata_mapping(self) -> None:
        raw = [{"document_id": "doc", "metadata": {"memory_id": "m1", "revision": "2", "source_id": "s"}, "text": "t", "scores": {"final": 1.0, "reranker": 0.9}}]
        hits = normalize_results(raw)
        self.assertEqual(hits[0]["memory_id"], "m1")
        self.assertEqual(hits[0]["revision"], 2)
        self.assertEqual(hits[0]["source_id"], "s")
        self.assertEqual(hits[0]["reranker"], 0.9)

    def test_document_id_fallback(self) -> None:
        hits = normalize_results([{"document_id": "m9__r3", "metadata": None, "text": "t"}])
        self.assertEqual((hits[0]["memory_id"], hits[0]["revision"]), ("m9", 3))

    def test_unparseable_result_is_dropped(self) -> None:
        self.assertEqual(normalize_results([{"document_id": "no-revision", "metadata": None}]), [])


class ScoreTest(unittest.TestCase):
    def test_hit_at_1_and_text(self) -> None:
        row = score_case(case([item()], answers=[answer(required_phrases=["1"])]), [hit()])
        self.assertTrue(row["hit_at_1"])
        self.assertTrue(row["hit_at_5"])
        self.assertTrue(row["evidence_hit_at_1"])
        self.assertTrue(row["evidence_hit_at_5"])
        self.assertTrue(row["answer_text_ok"])
        self.assertIsNone(row["status_match"])

    def test_hit_at_5_but_not_at_1(self) -> None:
        row = score_case(case([item()], answers=[answer()]), [hit(memory_id="other", source_id="other"), hit()])
        self.assertFalse(row["hit_at_1"])
        self.assertTrue(row["hit_at_5"])
        self.assertFalse(row["evidence_hit_at_1"])
        self.assertTrue(row["evidence_hit_at_5"])

    def test_required_source_missing(self) -> None:
        row = score_case(case([item()], answers=[answer()], required=["src-bridge"]), [hit()])
        self.assertEqual(row["required_missing"], ["src-bridge"])
        self.assertFalse(row["evidence_ok"])
        self.assertTrue(row["hit_at_5"])
        self.assertFalse(row["evidence_hit_at_5"])

    def test_prohibited_source_hit(self) -> None:
        row = score_case(case([item()], answers=[answer()], prohibited=["src-1"]), [hit()])
        self.assertEqual(row["prohibited_hits"], ["src-1"])
        self.assertFalse(row["evidence_ok"])

    def test_prohibited_distractor_does_not_erase_answer_evidence_hit(self) -> None:
        row = score_case(
            case([item()], answers=[answer()], prohibited=["src-other"]),
            [hit(), hit(memory_id="other", source_id="src-other")],
        )
        self.assertTrue(row["hit_at_5"])
        self.assertFalse(row["evidence_ok"])
        self.assertTrue(row["evidence_hit_at_5"])

    def test_forbidden_phrase_revival(self) -> None:
        row = score_case(case([item()], answers=[answer(forbidden_phrases=["old"])]), [hit(text="old value")])
        self.assertEqual(row["forbidden_revived"], ["old"])
        self.assertFalse(row["answer_text_ok"])

    def test_abstain_clean(self) -> None:
        row = score_case(case([item()], status="empty", abstain=True), [])
        self.assertTrue(row["abstain_clean"])
        # The engine cannot call "empty" while an eligible record exists.
        self.assertIsNone(row["status_match"])

    def test_abstain_with_candidate_is_not_clean(self) -> None:
        row = score_case(case([item()], status="empty", abstain=True), [hit()])
        self.assertFalse(row["abstain_clean"])
        self.assertIsNone(row["status_match"])

    def test_empty_control_when_nothing_is_eligible(self) -> None:
        row = score_case(case([], status="empty", abstain=True), [])
        self.assertTrue(row["status_match"])
        self.assertEqual(row["status_engine"], "empty")

    def test_abstain_cases_have_no_hit_denominator(self) -> None:
        row = score_case(case([item()], status="insufficient_evidence", abstain=True), [hit()])
        self.assertIsNone(row["hit_at_1"])
        self.assertIsNone(row["hit_at_5"])
        self.assertIsNone(row["answer_text_ok"])

    def test_aggregate_uses_answerable_denominator(self) -> None:
        rows = [
            score_case(case([item()], answers=[answer()]), [hit()]),
            score_case(case([item()], answers=[answer()]), [hit(memory_id="other"), hit()]),
            score_case(case([item()], status="insufficient_evidence", abstain=True), [hit()]),
        ]
        summary = aggregate(rows)
        self.assertEqual(summary["hit_at_1"], {"passed": 1, "applicable": 2})
        self.assertEqual(summary["hit_at_5"], {"passed": 2, "applicable": 2})
        self.assertEqual(summary["evidence_hit_at_1"], {"passed": 1, "applicable": 2})
        self.assertEqual(summary["evidence_hit_at_5"], {"passed": 2, "applicable": 2})
        self.assertEqual(summary["truth_classes"], {"abstain_insufficient_evidence": 1, "answerable": 2})

    def test_conflict_requires_both_candidates(self) -> None:
        left = item(memory_id="m-left", key="conflict", text="8001")
        right = item(memory_id="m-right", key="conflict", text="8002")
        case_ = case([left, right], status="conflict", conflict_keys=["conflict"])
        self.assertTrue(score_case(case_, [hit("m-left", text="8001"), hit("m-right", text="8002")])["conflict_ok"])
        self.assertFalse(score_case(case_, [hit("m-left", text="8001")])["conflict_ok"])
        self.assertIsNone(score_case(case_, [hit("m-left"), hit("m-right")])["status_match"])


if __name__ == "__main__":
    unittest.main()

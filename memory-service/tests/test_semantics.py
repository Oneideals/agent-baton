"""Status semantics and error taxonomy tests."""
from __future__ import annotations

import copy
import json
import pathlib
import unittest

from contracts.api_v1 import ERROR_HTTP_STATUS, error_retryable
from contracts.semantics import check_search_semantics

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "contracts" / "samples"


def load(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


class SearchStatusTest(unittest.TestCase):
    def test_frozen_search_samples_are_semantically_valid(self) -> None:
        for name in (
            "search_degraded_response.json",
            "search_empty_response.json",
            "search_insufficient_evidence_response.json",
            "search_conflict_response.json",
        ):
            with self.subTest(sample=name):
                self.assertEqual(check_search_semantics(load(name)), [])

    def test_degraded_requires_reason(self) -> None:
        payload = load("search_degraded_response.json")
        del payload["reason"]
        self.assertIn("degraded response must include a reason", check_search_semantics(payload))

    def test_unavailable_requires_reason(self) -> None:
        payload = {"status": "unavailable", "items": [], "conflicts": []}
        self.assertIn("unavailable response must include a reason", check_search_semantics(payload))

    def test_ok_requires_an_item(self) -> None:
        payload = {"status": "ok", "items": [], "conflicts": []}
        self.assertIn("ok response must contain at least one item", check_search_semantics(payload))

    def test_empty_must_not_hide_items(self) -> None:
        payload = load("search_empty_response.json")
        payload["items"] = copy.deepcopy(load("search_degraded_response.json")["items"])
        self.assertIn("empty response must not contain items", check_search_semantics(payload))

    def test_insufficient_evidence_must_not_expose_answers(self) -> None:
        payload = load("search_insufficient_evidence_response.json")
        payload["items"] = copy.deepcopy(load("search_degraded_response.json")["items"])
        self.assertIn(
            "insufficient_evidence response must not expose candidate items as answers",
            check_search_semantics(payload),
        )

    def test_conflict_must_list_candidates(self) -> None:
        payload = {"status": "conflict", "items": [], "conflicts": []}
        self.assertIn("conflict response must list the conflicting candidates", check_search_semantics(payload))

    def test_engine_failure_maps_to_unavailable_not_empty(self) -> None:
        # The service must map an engine outage to `unavailable` before shape
        # validation.  A response carrying status `empty` cannot be trusted to
        # encode outage vs. absence, so the mapping table is the contract.
        self.assertEqual(ERROR_HTTP_STATUS["engine_unavailable"], 503)
        self.assertFalse(error_retryable("engine_unavailable"))


class ErrorTaxonomyTest(unittest.TestCase):
    def test_http_mapping(self) -> None:
        self.assertEqual(
            ERROR_HTTP_STATUS,
            {
                "invalid_request": 422,
                "not_found": 404,
                "forbidden": 403,
                "revision_conflict": 409,
                "idempotency_conflict": 409,
                "idempotency_in_progress": 409,
                "stale_route": 409,
                "rate_limited": 429,
                "dependency_unavailable": 503,
                "engine_unavailable": 503,
            },
        )

    def test_retryability_defaults(self) -> None:
        self.assertTrue(error_retryable("rate_limited"))
        self.assertTrue(error_retryable("dependency_unavailable"))
        self.assertTrue(error_retryable("idempotency_in_progress"))
        self.assertFalse(error_retryable("engine_unavailable"))
        self.assertFalse(error_retryable("revision_conflict"))
        self.assertFalse(error_retryable("unknown_code"))

    def test_every_error_sample_is_retryable_only_when_declared(self) -> None:
        for name in sorted(SAMPLES.glob("error_*.json")):
            with self.subTest(sample=name.name):
                payload = json.loads(name.read_text(encoding="utf-8"))
                self.assertEqual(payload["retryable"], error_retryable(payload["code"]))


if __name__ == "__main__":
    unittest.main()

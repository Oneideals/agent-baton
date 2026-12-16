"""Validate the frozen v1 samples and prove the validator rejects bad payloads."""
from __future__ import annotations

import copy
import json
import pathlib
import unittest

from contracts.api_v1 import ERROR_HTTP_STATUS, SAMPLE_SCHEMAS, error_retryable
from contracts.schemas import get_schema
from contracts.semantics import check_search_semantics
from contracts.validate import validate_document

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLES = ROOT / "contracts" / "samples"


def load(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


class FrozenSamplesTest(unittest.TestCase):
    def test_registry_matches_samples_directory(self) -> None:
        on_disk = {path.name for path in SAMPLES.glob("*.json")}
        self.assertEqual(on_disk, set(SAMPLE_SCHEMAS))
        self.assertEqual(len(SAMPLE_SCHEMAS), 17)

    def test_every_sample_validates(self) -> None:
        for name, schema_name in SAMPLE_SCHEMAS.items():
            with self.subTest(sample=name):
                payload = load(name)
                errors = validate_document(payload, get_schema(schema_name))
                self.assertEqual(errors, [], f"{name}: {errors}")
                if schema_name == "SEARCH_RESPONSE":
                    self.assertEqual(check_search_semantics(payload), [])

    def test_error_samples_use_known_codes_and_retryability(self) -> None:
        for name in ("error_revision_conflict.json", "error_engine_unavailable.json"):
            with self.subTest(sample=name):
                payload = load(name)
                self.assertIn(payload["code"], ERROR_HTTP_STATUS)
                self.assertEqual(payload["retryable"], error_retryable(payload["code"]))


class RejectionTest(unittest.TestCase):
    def assert_rejected(self, payload: dict, schema_name: str, needle: str) -> None:
        errors = validate_document(payload, get_schema(schema_name))
        self.assertTrue(errors, "payload was accepted but should have been rejected")
        self.assertTrue(any(needle in error for error in errors), errors)

    def test_missing_required_field(self) -> None:
        payload = load("create_memory_request.json")
        del payload["key"]
        self.assert_rejected(payload, "CREATE_MEMORY_REQUEST", "missing required field 'key'")

    def test_header_only_create_request_is_valid(self) -> None:
        payload = load("create_memory_request.json")
        payload.pop("idempotency_key", None)
        self.assertEqual(validate_document(payload, get_schema("CREATE_MEMORY_REQUEST")), [])

    def test_body_only_create_request_is_valid_legacy(self) -> None:
        payload = load("create_memory_request.json")
        self.assertEqual(validate_document(payload, get_schema("CREATE_MEMORY_REQUEST")), [])

    def test_unexpected_field(self) -> None:
        payload = load("create_memory_request.json")
        payload["debug"] = True
        self.assert_rejected(payload, "CREATE_MEMORY_REQUEST", "unexpected field 'debug'")

    def test_invalid_enum(self) -> None:
        payload = load("create_memory_request.json")
        payload["category"] = "guess"
        self.assert_rejected(payload, "CREATE_MEMORY_REQUEST", "is not one of")

    def test_invalid_content_hash(self) -> None:
        payload = load("create_memory_request.json")
        payload["source"]["content_hash"] = "sha256:not-a-real-hash"
        self.assert_rejected(payload, "CREATE_MEMORY_REQUEST", "does not match")

    def test_revision_must_be_positive(self) -> None:
        payload = load("create_memory_response.json")
        payload["revision"] = 0
        self.assert_rejected(payload, "CREATE_MEMORY_RESPONSE", "below minimum 1")

    def test_boolean_is_not_an_integer(self) -> None:
        payload = load("create_memory_response.json")
        payload["revision"] = True
        self.assert_rejected(payload, "CREATE_MEMORY_RESPONSE", "expected integer")

    def test_search_item_requires_evidence(self) -> None:
        payload = load("search_degraded_response.json")
        del payload["items"][0]["evidence"]
        self.assert_rejected(payload, "SEARCH_RESPONSE", "missing required field 'evidence'")

    def test_search_response_requires_request_id(self) -> None:
        payload = load("search_empty_response.json")
        del payload["request_id"]
        self.assert_rejected(payload, "SEARCH_RESPONSE", "missing required field 'request_id'")

    def test_validator_rejects_unknown_schema_keyword(self) -> None:
        errors = validate_document({}, {"type": "object", "typo": True})
        self.assertTrue(any("unsupported keyword" in error for error in errors), errors)

    def test_samples_are_not_mutated_by_validation(self) -> None:
        payload = load("search_conflict_response.json")
        before = copy.deepcopy(payload)
        validate_document(payload, get_schema("SEARCH_RESPONSE"))
        self.assertEqual(payload, before)


if __name__ == "__main__":
    unittest.main()

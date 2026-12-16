"""Contract checks for Idempotency-Key on every mutating endpoint."""
from __future__ import annotations

import threading
import unittest

from contracts.idempotency import (
    BeginOutcome,
    MemoryIdempotency,
    Receipt,
    canonical_request_hash,
    resolve_idempotency_key,
    strip_idempotency_key,
)


def begin(store: MemoryIdempotency, key: str = "key-1", payload: dict | None = None, path: str = "/v1/memories"):
    return store.begin(
        tenant_id="tenant-a",
        key=key,
        method="POST",
        path=path,
        payload=payload if payload is not None else {"text": "v1", "idempotency_key": key},
    )


class HeaderTest(unittest.TestCase):
    def test_header_wins_and_body_must_agree(self) -> None:
        self.assertEqual(resolve_idempotency_key("key-1", "key-1"), ("key-1", None))
        self.assertEqual(resolve_idempotency_key("key-1", None), ("key-1", None))
        self.assertEqual(resolve_idempotency_key(None, "key-1"), ("key-1", None))

    def test_header_body_disagreement_is_rejected(self) -> None:
        key, error = resolve_idempotency_key("key-1", "key-2")
        self.assertIsNone(key)
        self.assertIn("disagree", error)

    def test_missing_key_is_rejected(self) -> None:
        key, error = resolve_idempotency_key(None, None)
        self.assertIsNone(key)
        self.assertIn("required", error)

    def test_hash_ignores_deprecated_body_key(self) -> None:
        first = canonical_request_hash("POST", "/v1/memories", "t", strip_idempotency_key({"text": "x", "idempotency_key": "a"}))
        second = canonical_request_hash("POST", "/v1/memories", "t", strip_idempotency_key({"text": "x", "idempotency_key": "b"}))
        self.assertEqual(first, second)


class StateMachineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryIdempotency()

    def test_first_request_is_new_and_commit_replays(self) -> None:
        outcome, receipt = begin(self.store)
        self.assertEqual(outcome, BeginOutcome.NEW)
        self.assertIsNone(receipt)
        saved = Receipt(200, {"memory_id": "m1", "revision": 1, "receipt": "r1"}, "memory", "m1", 1)
        self.store.commit(tenant_id="tenant-a", key="key-1", receipt=saved)
        outcome, replay = begin(self.store)
        self.assertEqual(outcome, BeginOutcome.REPLAY)
        self.assertEqual(replay, saved)

    def test_same_key_different_payload_conflicts(self) -> None:
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        outcome, _ = begin(self.store, payload={"text": "different", "idempotency_key": "key-1"})
        self.assertEqual(outcome, BeginOutcome.CONFLICT)

    def test_same_key_different_endpoint_conflicts(self) -> None:
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        self.assertEqual(begin(self.store, path="/v1/memories/m1/revisions")[0], BeginOutcome.CONFLICT)

    def test_concurrent_duplicate_is_in_progress(self) -> None:
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        self.assertEqual(begin(self.store)[0], BeginOutcome.IN_PROGRESS)

    def test_retryable_failure_allows_retry(self) -> None:
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        self.store.fail(tenant_id="tenant-a", key="key-1")
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        self.assertEqual(self.store.get("tenant-a", "key-1").attempts, 2)

    def test_revision_conflict_is_a_replayed_terminal_receipt(self) -> None:
        self.assertEqual(begin(self.store)[0], BeginOutcome.NEW)
        conflict = Receipt(409, {"code": "revision_conflict", "retryable": False}, "memory", "m1", 2)
        self.store.commit(tenant_id="tenant-a", key="key-1", receipt=conflict)
        outcome, replay = begin(self.store)
        self.assertEqual(outcome, BeginOutcome.REPLAY)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(replay.body["code"], "revision_conflict")

    def test_only_one_concurrent_thread_starts(self) -> None:
        barrier = threading.Barrier(8)
        outcomes: list[BeginOutcome] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            outcome, _ = begin(self.store)
            with lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count(BeginOutcome.NEW), 1)
        self.assertEqual(outcomes.count(BeginOutcome.IN_PROGRESS), 7)


if __name__ == "__main__":
    unittest.main()

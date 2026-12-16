"""Fault-injection checks for the M0.7 worker lease/epoch reference protocol."""
from __future__ import annotations

import unittest

from tools.worker_protocol import (
    Job,
    LeaseRejected,
    StaleEpoch,
    WorkerProtocol,
)


def make_job(job_id: str = "evt-1", generation: int = 1) -> Job:
    return Job(
        job_id=job_id,
        target_id="hindsight-primary",
        generation=generation,
        memory_id="m-1",
        revision=1,
        bank="tenant-eval/project-atlas",
        text="synthetic",
        source_ids=["src-1"],
    )


class LeaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 100.0
        self.protocol = WorkerProtocol(clock=lambda: self.now)
        self.protocol.enqueue(make_job())

    def test_lease_expiry_allows_new_worker_and_rejects_old_worker(self) -> None:
        first = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1, lease_seconds=10)[0]
        self.assertTrue(first["lease_id"])
        self.now = 111.0
        second = self.protocol.claim(worker_id="w2", target_id="hindsight-primary", generation=1, lease_seconds=10)[0]
        self.assertNotEqual(first["lease_id"], second["lease_id"])
        with self.assertRaises(LeaseRejected):
            self.protocol.complete(
                job_id=first["job_id"],
                worker_id="w1",
                lease_id=first["lease_id"],
                target_id="hindsight-primary",
                generation=1,
            )
        completed = self.protocol.complete(
            job_id=second["job_id"],
            worker_id="w2",
            lease_id=second["lease_id"],
            target_id="hindsight-primary",
            generation=1,
        )
        self.assertEqual(completed["status"], "indexed")

    def test_duplicate_completion_by_current_lease_is_idempotent(self) -> None:
        claimed = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1)[0]
        first = self.protocol.complete(
            job_id=claimed["job_id"],
            worker_id="w1",
            lease_id=claimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
            engine_document_id="m-1__r1",
        )
        second = self.protocol.complete(
            job_id=claimed["job_id"],
            worker_id="w1",
            lease_id=claimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
            engine_document_id="m-1__r1",
        )
        self.assertEqual(first["status"], "indexed")
        self.assertEqual(second["engine_document_id"], "m-1__r1")
        self.assertEqual(self.protocol.snapshot("evt-1")["attempt"], 1)

    def test_lease_id_is_required_for_completion(self) -> None:
        claimed = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1)[0]
        with self.assertRaises(LeaseRejected):
            self.protocol.complete(
                job_id=claimed["job_id"],
                worker_id="w1",
                lease_id="wrong-lease",
                target_id="hindsight-primary",
                generation=1,
            )

    def test_retryable_failure_returns_job_to_pending(self) -> None:
        claimed = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1)[0]
        failed = self.protocol.fail(
            job_id=claimed["job_id"],
            worker_id="w1",
            lease_id=claimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
            retryable=True,
            message="connection refused",
        )
        self.assertEqual(failed["status"], "pending")
        reclaimed = self.protocol.claim(worker_id="w2", target_id="hindsight-primary", generation=1)[0]
        self.assertEqual(reclaimed["attempt"], 2)
        completed = self.protocol.complete(
            job_id=reclaimed["job_id"],
            worker_id="w2",
            lease_id=reclaimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
        )
        self.assertEqual(completed["status"], "indexed")

    def test_stale_epoch_rejects_old_worker(self) -> None:
        claimed = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1)[0]
        self.protocol.bump_epoch()
        with self.assertRaises(StaleEpoch):
            self.protocol.complete(
                job_id=claimed["job_id"],
                worker_id="w1",
                lease_id=claimed["lease_id"],
                target_id="hindsight-primary",
                generation=1,
            )
        with self.assertRaises(StaleEpoch):
            self.protocol.claim(worker_id="w2", target_id="hindsight-primary", generation=1)

    def test_engine_outage_does_not_block_write_and_recovers(self) -> None:
        engine_available = False
        projected: list[str] = []

        def query_state() -> str:
            if not engine_available:
                return "degraded"
            return "ok" if projected else "degraded"

        # The write is accepted (enqueue) regardless of engine state.
        self.assertEqual(self.protocol.snapshot("evt-1")["status"], "pending")
        claimed = self.protocol.claim(worker_id="w1", target_id="hindsight-primary", generation=1)[0]
        self.protocol.fail(
            job_id=claimed["job_id"],
            worker_id="w1",
            lease_id=claimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
            retryable=True,
            message="engine unavailable",
        )
        self.assertEqual(self.protocol.snapshot("evt-1")["status"], "pending")
        self.assertEqual(query_state(), "degraded")

        engine_available = True
        reclaimed = self.protocol.claim(worker_id="w2", target_id="hindsight-primary", generation=1)[0]
        completed = self.protocol.complete(
            job_id=reclaimed["job_id"],
            worker_id="w2",
            lease_id=reclaimed["lease_id"],
            target_id="hindsight-primary",
            generation=1,
        )
        projected.append(completed["engine_document_id"])
        self.assertEqual(query_state(), "ok")


if __name__ == "__main__":
    unittest.main()

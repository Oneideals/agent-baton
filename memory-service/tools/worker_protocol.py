#!/usr/bin/env python3
"""Reference lease/epoch state machine for the internal projection job protocol.

This is deliberately in-memory and storage-free.  It exists so the M0.7 worker
protocol can be tested before the M1 service and M2 Worker exist.  The service
process remains the only governance-database writer; this module only models the
job ownership rules:

* a claim returns an unguessable ``lease_id`` with ``lease_until``;
* complete/fail must present the same ``lease_id``, ``worker_id`` and epoch;
* an expired lease can be reclaimed by another Worker, and the old Worker's
  completion is rejected even if it has the old job id;
* duplicate completion by the current lease holder is idempotent;
* a stale epoch returns ``409 stale_epoch``.

Only synthetic data is used by the tests.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


class ProtocolError(RuntimeError):
    status_code = 409
    code = "worker_protocol_error"


class StaleEpoch(ProtocolError):
    status_code = 409
    code = "stale_epoch"


class LeaseRejected(ProtocolError):
    status_code = 409
    code = "lease_rejected"


class JobNotFound(ProtocolError):
    status_code = 404
    code = "job_not_found"


@dataclass
class Job:
    job_id: str
    target_id: str
    generation: int
    operation: str = "index_revision"
    memory_id: str = ""
    revision: int = 1
    projection_version: int = 1
    bank: str = ""
    text: str = ""
    source_ids: list[str] = field(default_factory=list)
    attempt: int = 0
    status: str = "pending"  # pending | in_flight | indexed | failed | dead_letter
    worker_id: str | None = None
    lease_id: str | None = None
    lease_until: float | None = None
    engine_document_id: str | None = None


class WorkerProtocol:
    """Thread-safe reference state machine; production code replaces the store."""

    def __init__(self, clock: Callable[[], float] | None = None, max_attempts: int = 10) -> None:
        self._clock = clock or time.monotonic
        self._max_attempts = max_attempts
        self._jobs: dict[str, Job] = {}
        self._epoch = 1
        self._lock = threading.Lock()

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    def bump_epoch(self) -> int:
        with self._lock:
            self._epoch += 1
            return self._epoch

    def enqueue(self, job: Job) -> Job:
        with self._lock:
            if job.job_id in self._jobs:
                return self._jobs[job.job_id]
            if not job.bank:
                job.bank = f"{job.target_id}/default"
            self._jobs[job.job_id] = job
            return job

    def claim(
        self,
        *,
        worker_id: str,
        target_id: str,
        generation: int,
        limit: int = 8,
        lease_seconds: float = 120.0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if generation != self._epoch:
                raise StaleEpoch(f"generation {generation} is not current epoch {self._epoch}")
            now = self._clock()
            self._expire_locked(now)
            claimed: list[Job] = []
            for job in self._jobs.values():
                if len(claimed) >= limit:
                    break
                if job.target_id != target_id or job.generation != generation:
                    continue
                if job.status not in {"pending"}:
                    continue
                job.attempt += 1
                if job.attempt > self._max_attempts:
                    job.status = "dead_letter"
                    continue
                job.status = "in_flight"
                job.worker_id = worker_id
                job.lease_id = secrets.token_hex(16)
                job.lease_until = now + lease_seconds
                claimed.append(job)
            return [self._view(job) for job in claimed]

    def complete(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_id: str,
        target_id: str,
        generation: int,
        engine_document_id: str | None = None,
        indexed_at: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            job = self._require_job(job_id)
            if generation != self._epoch or job.generation != self._epoch:
                raise StaleEpoch(f"job {job_id} belongs to generation {job.generation}, current {self._epoch}")
            if job.target_id != target_id:
                raise LeaseRejected("target mismatch")
            if job.status == "indexed":
                if job.worker_id == worker_id and job.lease_id == lease_id:
                    return self._view(job)
                raise LeaseRejected("job was completed by another lease")
            self._require_lease(job, worker_id, lease_id)
            job.status = "indexed"
            job.engine_document_id = engine_document_id or f"{job.memory_id}__r{job.revision}"
            job.lease_until = None
            return {**self._view(job), "indexed_at": indexed_at}

    def fail(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_id: str,
        target_id: str,
        generation: int,
        retryable: bool,
        message: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            job = self._require_job(job_id)
            if generation != self._epoch or job.generation != self._epoch:
                raise StaleEpoch(f"job {job_id} belongs to generation {job.generation}, current {self._epoch}")
            if job.target_id != target_id:
                raise LeaseRejected("target mismatch")
            self._require_lease(job, worker_id, lease_id)
            if retryable and job.attempt < self._max_attempts:
                job.status = "pending"
            elif retryable:
                job.status = "dead_letter"
            else:
                job.status = "failed"
            job.worker_id = None
            job.lease_id = None
            job.lease_until = None
            return {**self._view(job), "message": message}

    def heartbeat(self, *, worker_id: str, target_id: str, generation: int) -> dict[str, Any]:
        with self._lock:
            if generation != self._epoch:
                raise StaleEpoch(f"generation {generation} is not current epoch {self._epoch}")
            now = self._clock()
            in_flight = [
                job for job in self._jobs.values()
                if job.worker_id == worker_id
                and job.target_id == target_id
                and job.status == "in_flight"
            ]
            oldest = min((now - (job.lease_until or now) for job in in_flight), default=0.0)
            return {
                "worker_id": worker_id,
                "target_id": target_id,
                "generation": generation,
                "in_flight": len(in_flight),
                "oldest_job_age_ms": round(oldest * 1000, 3),
            }

    def snapshot(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            return self._view(self._require_job(job_id))

    def _require_job(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFound(job_id)
        return job

    def _require_lease(self, job: Job, worker_id: str, lease_id: str) -> None:
        if job.worker_id != worker_id or job.lease_id != lease_id:
            raise LeaseRejected("worker or lease token mismatch")
        if job.lease_until is None or self._clock() > job.lease_until:
            raise LeaseRejected("lease expired")

    def _expire_locked(self, now: float) -> None:
        for job in self._jobs.values():
            if job.status == "in_flight" and job.lease_until is not None and job.lease_until <= now:
                job.status = "pending"
                job.worker_id = None
                job.lease_id = None
                job.lease_until = None

    @staticmethod
    def _view(job: Job) -> dict[str, Any]:
        return {
            "job_id": job.job_id,
            "target_id": job.target_id,
            "generation": job.generation,
            "operation": job.operation,
            "memory_id": job.memory_id,
            "revision": job.revision,
            "projection_version": job.projection_version,
            "bank": job.bank,
            "text": job.text,
            "source_ids": list(job.source_ids),
            "attempt": job.attempt,
            "status": job.status,
            "worker_id": job.worker_id,
            "lease_id": job.lease_id,
            "lease_until": job.lease_until,
            "engine_document_id": job.engine_document_id,
        }

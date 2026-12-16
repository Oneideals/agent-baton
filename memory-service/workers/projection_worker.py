"""Projection Worker: internal job protocol client + Hindsight adapter (M3).

The Worker never opens the governance database.  It claims jobs from the
Memory Service over the loopback internal HTTP protocol, writes/deletes
documents through the trusted engine adapter, and reports complete/fail with
the lease token and generation.  Retries are idempotent: an index job first
reads the engine document and skips retain when the content already matches
(lost-ack recovery).
"""
from __future__ import annotations

import argparse
import json
import pathlib
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Mapping

from adapters.hindsight.protocol import EngineDocument, EngineStatus

TERMINAL_OPERATION = {"indexed", "deleted", "cancelled"}


class WorkerError(RuntimeError):
    pass


class StaleEpoch(WorkerError):
    pass


class LeaseRejected(WorkerError):
    pass


class JobNotFound(WorkerError):
    pass


class WorkerHttpError(WorkerError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise WorkerError(f"internal API redirect HTTP {code} rejected")


@dataclass
class WorkerStats:
    claimed: int = 0
    indexed: int = 0
    deleted: int = 0
    cancelled: int = 0
    failed_retryable: int = 0
    failed_terminal: int = 0
    cleaned: int = 0
    polled: int = 0
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "claimed": self.claimed,
            "indexed": self.indexed,
            "deleted": self.deleted,
            "cancelled": self.cancelled,
            "failed_retryable": self.failed_retryable,
            "failed_terminal": self.failed_terminal,
            "cleaned": self.cleaned,
            "polled": self.polled,
            "notes": list(self.notes),
        }


class ProjectionWorker:
    def __init__(
        self,
        *,
        api_url: str,
        worker_token: str,
        worker_id: str,
        target_id: str = "hindsight-primary",
        generation: int = 1,
        engine=None,
        lease_seconds: float = 120.0,
        operation_timeout: float = 30.0,
        poll_interval: float = 0.2,
        timeout: float = 10.0,
    ) -> None:
        if not worker_token or len(worker_token) < 16:
            raise ValueError("worker_token must be at least 16 characters long")
        parsed = urllib.parse.urlsplit(api_url)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("ProjectionWorker only accepts a loopback internal API URL")
        self.api_url = api_url.rstrip("/")
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        self.worker_token = worker_token
        self.worker_id = worker_id
        self.target_id = target_id
        self.generation = int(generation)
        self.engine = engine
        self.lease_seconds = float(lease_seconds)
        self.operation_timeout = float(operation_timeout)
        self.poll_interval = float(poll_interval)
        self.timeout = float(timeout)

    # -- internal API ------------------------------------------------------
    def _post(self, path: str, payload: Mapping[str, Any]) -> dict:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.api_url + path,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.worker_token}",
                "X-Service-Epoch": str(self.generation),
            },
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {}
            code = str(parsed.get("code") or f"http_{exc.code}")
            message = str(parsed.get("message") or raw[:300])
            if exc.code == 409 and code == "stale_epoch":
                raise StaleEpoch(message) from exc
            if exc.code == 409 and code == "lease_rejected":
                raise LeaseRejected(message) from exc
            if exc.code == 404:
                raise JobNotFound(message) from exc
            raise WorkerHttpError(exc.code, code, message) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WorkerError(f"internal API unavailable: {type(exc).__name__}") from exc

    def claim(self, limit: int = 8, lease_seconds: float | None = None) -> dict:
        return self._post(
            "/internal/v1/jobs/claim",
            {
                "worker_id": self.worker_id,
                "target_id": self.target_id,
                "generation": self.generation,
                "limit": int(limit),
                "lease_seconds": self.lease_seconds if lease_seconds is None else float(lease_seconds),
            },
        )

    def complete(self, job: Mapping[str, Any], *, engine_document_id: str | None = None,
                 engine_operation_id: str | None = None, status: str | None = None) -> dict:
        payload: dict[str, Any] = {
            "worker_id": self.worker_id,
            "lease_id": job["lease_id"],
            "target_id": self.target_id,
            "generation": self.generation,
            "status": status or ("indexed" if job["operation"] == "index_revision" else "deleted"),
        }
        if engine_document_id is not None:
            payload["engine_document_id"] = engine_document_id
        if engine_operation_id is not None:
            payload["engine_operation_id"] = engine_operation_id
        return self._post(f"/internal/v1/jobs/{urllib.parse.quote(job['job_id'], safe='')}/complete", payload)

    def fail(self, job: Mapping[str, Any], *, error_class: str, retryable: bool, message: str) -> dict:
        return self._post(
            f"/internal/v1/jobs/{urllib.parse.quote(job['job_id'], safe='')}/fail",
            {
                "worker_id": self.worker_id,
                "lease_id": job["lease_id"],
                "target_id": self.target_id,
                "generation": self.generation,
                "error_class": error_class,
                "retryable": bool(retryable),
                "message": message[:500],
            },
        )

    def heartbeat(self, *, in_flight: int = 0, oldest_job_age_ms: float = 0.0) -> dict:
        return self._post(
            "/internal/v1/workers/heartbeat",
            {
                "worker_id": self.worker_id,
                "target_id": self.target_id,
                "generation": self.generation,
                "in_flight": int(in_flight),
                "oldest_job_age_ms": float(oldest_job_age_ms),
            },
        )

    # -- job execution -----------------------------------------------------
    @staticmethod
    def _document_for(job: Mapping[str, Any]) -> EngineDocument:
        metadata = dict(job.get("metadata") or {})
        for key in ("bank", "document_id", "memory_id", "revision", "generation", "projection_version"):
            if job.get(key) is not None:
                metadata[key] = job[key]
        if job.get("source_ids") and not metadata.get("source_ids"):
            metadata["source_ids"] = ",".join(str(item) for item in job["source_ids"])
        return EngineDocument(
            memory_id=str(job["memory_id"]),
            revision=int(job["revision"]),
            text=str(job.get("text") or ""),
            metadata={str(k): str(v) for k, v in metadata.items()},
        )

    @staticmethod
    def _document_matches(job: Mapping[str, Any], document: EngineDocument) -> bool:
        expected_hash = str((job.get("metadata") or {}).get("content_hash") or "")
        actual_hash = str(document.metadata.get("content_hash") or "")
        identity_ok = (
            document.memory_id == str(job["memory_id"])
            and document.revision == int(job["revision"])
        )
        if expected_hash and actual_hash:
            return expected_hash == actual_hash and identity_ok
        return identity_ok and document.text.strip() == str(job.get("text") or "").strip()

    def _report_failure(self, job: Mapping[str, Any], *, error_class: str, retryable: bool, message: str, stats: WorkerStats) -> str:
        try:
            self.fail(job, error_class=error_class, retryable=retryable, message=message)
        except LeaseRejected:
            stats.notes.append(f"{job['job_id']}: lease rejected while reporting failure")
            return "lease_rejected"
        if retryable:
            stats.failed_retryable += 1
            return "failed_retryable"
        stats.failed_terminal += 1
        return "failed"

    def _wait_operation(self, operation_id: str, stats: WorkerStats):
        deadline = time.monotonic() + self.operation_timeout
        while True:
            status = self.engine.operation_status(operation_id)
            stats.polled += 1
            if status.status != EngineStatus.PENDING:
                return status
            if time.monotonic() >= deadline:
                return status
            time.sleep(self.poll_interval)

    def _execute_index(self, job: Mapping[str, Any], stats: WorkerStats) -> str:
        document = self._document_for(job)
        bank = str(job["bank"])
        document_id = str(job.get("document_id") or f"{job['memory_id']}__r{job['revision']}")
        existing = self.engine.read_document_in_bank(bank, document_id)
        if existing.status == EngineStatus.OK and existing.document is not None:
            if self._document_matches(job, existing.document):
                result = self.complete(job, engine_document_id=document_id, status="indexed")
                if result.get("status") == "cancelled":
                    stats.cancelled += 1
                    return "cancelled"
                stats.indexed += 1
                return "indexed"
            # Stale/mismatched document: delete before re-retaining so the engine
            # never serves an older text for this revision.
            removed = self.engine.remove_document_in_bank(bank, document_id)
            if removed.status != EngineStatus.OK:
                error = removed.error
                return self._report_failure(
                    job,
                    error_class=(error.code if error else "engine_remove_failed"),
                    retryable=(error.retryable if error else True),
                    message=(error.message if error else "failed to replace existing document"),
                    stats=stats,
                )
            stats.cleaned += 1
        elif existing.status == EngineStatus.UNAVAILABLE:
            error = existing.error
            return self._report_failure(
                job,
                error_class=(error.code if error else "engine_unavailable"),
                retryable=True,
                message=(error.message if error else "engine document lookup unavailable"),
                stats=stats,
            )
        elif existing.status == EngineStatus.FAILED:
            error = existing.error
            return self._report_failure(
                job,
                error_class=(error.code if error else "engine_read_failed"),
                retryable=bool(error.retryable) if error else False,
                message=(error.message if error else "engine document lookup failed"),
                stats=stats,
            )

        retained = self.engine.retain(document)
        operation_id = retained.operation_id or None
        if retained.status == EngineStatus.PENDING:
            retained = self._wait_operation(retained.operation_id, stats)
            if retained.status == EngineStatus.PENDING:
                return self._report_failure(
                    job,
                    error_class="operation_pending_timeout",
                    retryable=True,
                    message=(
                        f"engine operation {operation_id or ''} still pending after "
                        f"{self.operation_timeout:.1f}s"
                    ),
                    stats=stats,
                )
        if retained.status == EngineStatus.OK:
            result = self.complete(job, engine_document_id=document_id,
                                   engine_operation_id=operation_id, status="indexed")
            if result.get("status") == "cancelled":
                stats.cancelled += 1
                return "cancelled"
            stats.indexed += 1
            return "indexed"
        error = retained.error
        retryable = retained.status == EngineStatus.UNAVAILABLE or bool(error.retryable if error else False)
        return self._report_failure(
            job,
            error_class=(error.code if error else "engine_retain_failed"),
            retryable=retryable,
            message=(error.message if error else f"retain returned {retained.status.value}"),
            stats=stats,
        )

    def _execute_delete(self, job: Mapping[str, Any], stats: WorkerStats) -> str:
        bank = str(job["bank"])
        document_id = str(job.get("document_id") or f"{job['memory_id']}__r{job['revision']}")
        removed = self.engine.remove_document_in_bank(bank, document_id)
        if removed.status == EngineStatus.OK:
            result = self.complete(job, engine_document_id=document_id, status="deleted")
            if result.get("status") == "cancelled":
                stats.cancelled += 1
                return "cancelled"
            stats.deleted += 1
            return "deleted"
        error = removed.error
        return self._report_failure(
            job,
            error_class=(error.code if error else "engine_remove_failed"),
            retryable=(removed.status == EngineStatus.UNAVAILABLE or bool(error.retryable if error else False)),
            message=(error.message if error else f"remove returned {removed.status.value}"),
            stats=stats,
        )

    def process_job(self, job: Mapping[str, Any], stats: WorkerStats) -> str:
        if self.engine is None:
            return self._report_failure(
                job, error_class="engine_unavailable", retryable=True,
                message="worker has no engine configured", stats=stats,
            )
        try:
            if job["operation"] == "index_revision":
                return self._execute_index(job, stats)
            if job["operation"] == "delete_document":
                return self._execute_delete(job, stats)
            return self._report_failure(
                job, error_class="unknown_operation", retryable=False,
                message=f"unknown operation {job.get('operation')}", stats=stats,
            )
        except LeaseRejected:
            stats.notes.append(f"{job['job_id']}: lease rejected")
            return "lease_rejected"
        except JobNotFound:
            stats.notes.append(f"{job['job_id']}: job not found")
            return "not_found"

    def run_once(self, limit: int = 8) -> WorkerStats:
        stats = WorkerStats()
        claimed = self.claim(limit=limit)
        jobs = claimed.get("jobs") or []
        stats.claimed = len(jobs)
        for job in jobs:
            self.process_job(job, stats)
        try:
            self.heartbeat(in_flight=0, oldest_job_age_ms=0.0)
        except WorkerError:
            pass
        return stats

    def run_forever(self, *, limit: int = 8, idle_sleep: float = 0.5, max_rounds: int | None = None) -> WorkerStats:
        total = WorkerStats()
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            stats = self.run_once(limit=limit)
            total.claimed += stats.claimed
            total.indexed += stats.indexed
            total.deleted += stats.deleted
            total.cancelled += stats.cancelled
            total.failed_retryable += stats.failed_retryable
            total.failed_terminal += stats.failed_terminal
            total.cleaned += stats.cleaned
            total.polled += stats.polled
            total.notes.extend(stats.notes)
            rounds += 1
            if not stats.claimed:
                time.sleep(idle_sleep)
        return total


def _read_token_file(path: pathlib.Path) -> str:
    info = path.stat()
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("worker token file permissions must be 0600")
    token = path.read_text(encoding="utf-8").strip()
    if len(token) < 16:
        raise ValueError("worker token must be at least 16 characters long")
    return token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the projection worker (internal protocol only)")
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--worker-token-file", required=True, type=pathlib.Path)
    parser.add_argument("--worker-id", default="projector-1")
    parser.add_argument("--target-id", default="hindsight-primary")
    parser.add_argument("--generation", required=True, type=int)
    parser.add_argument("--hindsight-url", required=True)
    parser.add_argument("--limit", default=8, type=int)
    parser.add_argument("--lease-seconds", default=120.0, type=float)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    try:
        token = _read_token_file(args.worker_token_file)
        from adapters.hindsight.http_engine import HindsightHttpEngine
        engine = HindsightHttpEngine(args.hindsight_url, generation=args.generation)
        worker = ProjectionWorker(
            api_url=args.api_url,
            worker_token=token,
            worker_id=args.worker_id,
            target_id=args.target_id,
            generation=args.generation,
            engine=engine,
            lease_seconds=args.lease_seconds,
        )
        stats = worker.run_once(limit=args.limit) if args.once else worker.run_forever(limit=args.limit)
        print(json.dumps(stats.as_dict(), ensure_ascii=False), flush=True)
        return 0
    except StaleEpoch as exc:
        print(json.dumps({"error": "stale_epoch", "message": str(exc)}), file=sys.stderr)
        return 2
    except (ValueError, OSError, WorkerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

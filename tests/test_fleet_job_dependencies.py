"""Regression tests for fleet job dependency normalization and metadata."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_cast as bc  # noqa: E402
import baton_jobs as bj  # noqa: E402


class JobDependencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-jobs-deps-")
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name).resolve()
        self.jobs = root / "jobs"
        self.home = root / "home"
        self.project = root / "project"
        self.project.mkdir()
        self.home.mkdir()
        self.env_patch = mock.patch.dict(os.environ, {
            "BATON_JOBS_DIR": str(self.jobs),
            "AGENT_BATON_HOME": str(self.home),
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _create_upstream(self, job_id: str, answer: str | None = None, *, failed: bool = False):
        meta = bj.create_job(self.project, {"project": str(self.project), "task": "upstream"}, job_id=job_id)
        if failed:
            bj.finish_job_failure(job_id, {"error_class": "rate_limit", "message": "quota"})
        else:
            bj.finish_job(job_id, {"answer": answer if answer is not None else "UPSTREAM"})
        return meta

    def _create_worker_job(self, job_id: str, depends_on):
        request = {"project": str(self.project), "task": "downstream", "depends_on": list(depends_on)}
        meta = bj.create_job(self.project, request, job_id=job_id, depends_on=depends_on)
        meta["pid"] = os.getpid()
        meta["pid_start"] = None
        bj._write_json(bj._job_dir(job_id) / "meta.json", meta)
        return meta

    def test_create_job_deduplicates_depends_on_preserving_order(self):
        meta = bj.create_job(
            self.project,
            {"project": str(self.project), "task": "x"},
            depends_on=["job-a", "job-b", "job-a", " ", "job-b", "job-c"],
        )
        self.assertEqual(meta["depends_on"], ["job-a", "job-b", "job-c"])

    def test_depends_on_strips_surrounding_whitespace(self):
        meta = bj.create_job(
            self.project,
            {"project": str(self.project), "task": "x"},
            depends_on=[" dep-a ", "dep-a", "\tdep-b\n", "   "],
        )
        self.assertEqual(meta["depends_on"], ["dep-a", "dep-b"])

    def test_start_background_deduplicates_request_and_meta(self):
        self._create_upstream("dep-a")
        self._create_upstream("dep-b")
        spawned = types.SimpleNamespace(pid=os.getpid())
        with mock.patch.object(bj.subprocess, "Popen", return_value=spawned) as popen, \
                mock.patch.object(bj, "_pid_start", return_value=None):
            meta = bj.start_background(
                self.project,
                {"project": str(self.project), "task": "down", "depends_on": ["dep-a", "dep-a", "dep-b", "dep-a"]},
                depends_on=["dep-a", "dep-a", "dep-b"],
            )
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(meta["depends_on"], ["dep-a", "dep-b"])
        stored_request = json.loads((bj._job_dir(meta["id"]) / "request.json").read_text())
        self.assertEqual(stored_request["depends_on"], ["dep-a", "dep-b"])
        stored_meta = json.loads((bj._job_dir(meta["id"]) / "meta.json").read_text())
        self.assertEqual(stored_meta["depends_on"], ["dep-a", "dep-b"])

    def test_run_worker_dedupes_and_reports_truncated_injection(self):
        long_answer = "A" * (bj.MAX_DEPENDENCY_ANSWER_CHARS + 250)
        self._create_upstream("up-a", long_answer)
        self._create_worker_job("down-a", ["up-a", "up-a", "up-a"])
        captured = {}

        def fake_run_ask(folder, task, **kwargs):
            captured["task"] = task
            return {"answer": "done"}

        with mock.patch.object(bc, "run_ask", side_effect=fake_run_ask):
            rc = bj.run_worker("down-a")
        self.assertEqual(rc, 0)
        self.assertEqual(captured["task"].count("## 任务 up-a"), 1)
        self.assertNotIn(long_answer, captured["task"])
        result = json.loads((bj._job_dir("down-a") / "result.json").read_text())
        self.assertEqual(result["depends_on"], ["up-a"])
        self.assertEqual(len(result["upstream_results"]), 1)
        summary = result["upstream_results"][0]
        self.assertEqual(summary["job_id"], "up-a")
        self.assertEqual(summary["answer_chars"], len(long_answer))
        self.assertEqual(summary["injected_answer_chars"], bj.MAX_DEPENDENCY_ANSWER_CHARS)
        self.assertTrue(summary["answer_truncated"])

    def test_dependency_failure_result_keeps_dependency_metadata_and_partial_upstreams(self):
        self._create_upstream("good-up", "B" * (bj.MAX_DEPENDENCY_ANSWER_CHARS + 5))
        self._create_upstream("bad-up", failed=True)
        self._create_worker_job("down-fail", ["good-up", "bad-up", "good-up"])
        rc = bj.run_worker("down-fail")
        self.assertEqual(rc, 1)
        result = json.loads((bj._job_dir("down-fail") / "result.json").read_text())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["error_class"], "dependency_failed")
        self.assertEqual(result["depends_on"], ["good-up", "bad-up"])
        self.assertEqual(len(result["upstream_results"]), 1)
        summary = result["upstream_results"][0]
        self.assertEqual(summary["job_id"], "good-up")
        self.assertEqual(summary["answer_chars"], bj.MAX_DEPENDENCY_ANSWER_CHARS + 5)
        self.assertEqual(summary["injected_answer_chars"], bj.MAX_DEPENDENCY_ANSWER_CHARS)
        self.assertTrue(summary["answer_truncated"])

    def test_dependency_failure_without_completed_upstream_has_empty_summary(self):
        self._create_upstream("bad-only", failed=True)
        self._create_worker_job("down-fail-empty", ["bad-only"])
        rc = bj.run_worker("down-fail-empty")
        self.assertEqual(rc, 1)
        result = json.loads((bj._job_dir("down-fail-empty") / "result.json").read_text())
        self.assertEqual(result["depends_on"], ["bad-only"])
        self.assertEqual(result["upstream_results"], [])

    def test_dependency_wait_fails_fast_across_all_pending_dependencies(self):
        slow = bj.create_job(self.project, {"project": str(self.project), "task": "slow"}, job_id="slow-up")
        slow.update({"status": "running", "phase": "running", "pid": os.getpid(), "pid_start": None})
        bj._write_json(bj._job_dir("slow-up") / "meta.json", slow)
        self._create_upstream("bad-up", failed=True)
        with mock.patch.object(bj.time, "sleep", side_effect=AssertionError("dependency wait slept instead of failing fast")):
            with self.assertRaisesRegex(RuntimeError, r"dependency_failed:bad-up:failed"):
                bj._wait_for_dependencies("down-wait", ["slow-up", "bad-up"], timeout=5)

    def test_missing_dependency_is_classified_as_dependency_failed(self):
        self._create_worker_job("down-missing", ["ghost-dep"])
        rc = bj.run_worker("down-missing")
        self.assertEqual(rc, 1)
        result = json.loads((bj._job_dir("down-missing") / "result.json").read_text())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["error_class"], "dependency_failed")
        self.assertIn("dependency_failed:ghost-dep:missing", result["failure"]["message"])
        self.assertEqual(result["depends_on"], ["ghost-dep"])
        self.assertEqual(result["upstream_results"], [])

    def test_cancel_and_stale_reconcile_results_keep_dependency_fields(self):
        bj.create_job(
            self.project, {"project": str(self.project), "task": "dependent"},
            job_id="cancel-job", depends_on=["dep-a", "dep-b"],
        )
        cancelled = bj.cancel_job("cancel-job", reason="stop")
        self.assertFalse(cancelled["already_terminal"])
        result = json.loads((bj._job_dir("cancel-job") / "result.json").read_text())
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["depends_on"], ["dep-a", "dep-b"])
        self.assertEqual(result["upstream_results"], [])

        bj.create_job(
            self.project, {"project": str(self.project), "task": "stale-cancel"},
            job_id="stale-cancel", depends_on=["dep-a"],
        )
        meta = json.loads((bj._job_dir("stale-cancel") / "meta.json").read_text())
        meta.update({
            "status": "running", "phase": "cancelling",
            "cancel_requested": True, "cancel_requested_at": "2000-01-01T00:00:00+00:00",
            "pid": None,
        })
        bj._write_json(bj._job_dir("stale-cancel") / "meta.json", meta)
        bj.get_job("stale-cancel")
        stale_cancel = json.loads((bj._job_dir("stale-cancel") / "result.json").read_text())
        self.assertEqual(stale_cancel["status"], "cancelled")
        self.assertEqual(stale_cancel["depends_on"], ["dep-a"])
        self.assertEqual(stale_cancel["upstream_results"], [])

        bj.create_job(
            self.project, {"project": str(self.project), "task": "stale-fail"},
            job_id="stale-fail", depends_on=["dep-a"],
        )
        meta = json.loads((bj._job_dir("stale-fail") / "meta.json").read_text())
        meta.update({"status": "running", "phase": "running", "pid": None})
        bj._write_json(bj._job_dir("stale-fail") / "meta.json", meta)
        bj.get_job("stale-fail")
        stale_fail = json.loads((bj._job_dir("stale-fail") / "result.json").read_text())
        self.assertEqual(stale_fail["status"], "failed")
        self.assertEqual(stale_fail["depends_on"], ["dep-a"])
        self.assertEqual(stale_fail["upstream_results"], [])

    def test_foreground_job_records_owner_and_reconciles_dead_owner(self):
        alive = bj.create_job(
            self.project, {"project": str(self.project), "task": "fg-alive"},
            job_id="fg-alive", foreground=True,
        )
        self.assertEqual(alive["pid"], os.getpid())
        with self.assertRaises(RuntimeError):
            bj.cancel_job("fg-alive")

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=10)
        for job_id in ("fg-get", "fg-list", "fg-cancel"):
            meta = bj.create_job(
                self.project, {"project": str(self.project), "task": job_id},
                job_id=job_id, foreground=True,
            )
            meta.update({"status": "running", "phase": "running", "pid": proc.pid, "pid_start": None})
            bj._write_json(bj._job_dir(job_id) / "meta.json", meta)

        self.assertEqual(bj.get_job("fg-get")["status"], "failed")
        result = json.loads((bj._job_dir("fg-get") / "result.json").read_text())
        self.assertEqual(result["status"], "failed")

        rows = {row["id"]: row for row in bj.list_jobs(self.project)}
        self.assertEqual(rows["fg-list"]["status"], "failed")

        cancelled = bj.cancel_job("fg-cancel")
        self.assertTrue(cancelled["already_terminal"])
        self.assertEqual(cancelled["job"]["status"], "failed")
        self.assertFalse(cancelled["process_alive"])

    def test_finish_job_always_writes_dependency_fields(self):
        bj.create_job(self.project, {"project": str(self.project), "task": "fg"}, job_id="fg-job", foreground=True)
        bj.finish_job("fg-job", {"answer": "done"})
        result = json.loads((bj._job_dir("fg-job") / "result.json").read_text())
        self.assertEqual(result["depends_on"], [])
        self.assertEqual(result["upstream_results"], [])


if __name__ == "__main__":
    unittest.main()

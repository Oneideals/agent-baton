"""Chaos and fault-injection tests for warm-round-v1 supervision (P2-F).

Covers the failure modes the optional host daemon must survive without
violating the single-leader / epoch / tombstone invariants:

  * flock-based leader exclusion and stale lock files after SIGKILL
  * orphan steward reaping and parent-death exit
  * SIGKILL of the sentinel followed by daemon restart on the same epoch
  * crash-loop degradation, queue pause, Tier-2 episode and audit
  * stale-heartbeat kill/restart without misclassifying host sleep
  * epoch fencing and tombstone exit for old leaders
"""
from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet_daemon as bfd  # noqa: E402
import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
from fleet_test_support import harness, wait_until  # noqa: E402


def round_of(h, rp, worker="w1", n=1):
    return next((r for r in h.rounds(rp) if r.get("worker") == worker
                 and int(r.get("round") or 0) == n), None)


def start_run(h, specs=("w1:claude:ro:chaos task",), **kwargs):
    mf = h.dispatch(worker_specs=specs, **kwargs)
    rp = h.paths_for(mf["run_id"])
    w0 = mf["workers"][0]
    rnd = wait_until(lambda: round_of(h, rp, w0["name"], 1), timeout=8)
    return mf, rp, w0["name"], w0["terminal"], rnd


def audit_events(rp):
    try:
        return [json.loads(line) for line in rp.audit.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    except FileNotFoundError:
        return []


def mark_steward_stopped(rp, epoch=None):
    """In-process Sentinel tests record this test process as sentinel_pid.

    Clear the pid before harness cleanup so stop_supervisor never signals the
    test runner itself.
    """
    doc = {
        "schema": 1, "run_id": rp.run_id, "state": "stopped",
        "sentinel_pid": 0, "child_pid": 0,
        "stopped_at": fs.now_utc(),
    }
    if epoch is not None:
        doc["epoch"] = int(epoch)
    try:
        fs.atomic_write_json(rp.steward, doc, create_parent=True)
    except OSError:
        pass


class FakeProc:
    def poll(self):
        return None


class SentinelChaosTests(unittest.TestCase):
    def test_leader_flock_blocks_second_sentinel_subprocess(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            self.assertTrue(bst.sentinel_alive(rp))
            doc0 = bst.read_steward_doc(rp)
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            env = dict(os.environ)
            env["AGENT_BATON_HOME"] = str(h.store_dir)
            res = subprocess.run(
                [sys.executable, "-B", str(CLI), "fleet", "__sentinel",
                 "--run-id", mf["run_id"],
                 "--fleets-dir", str(rp.fleets_dir),
                 "--project", str(h.project),
                 "--epoch", str(epoch),
                 "--dispatch-pid", str(os.getpid())],
                cwd=str(h.project), env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            doc1 = bst.read_steward_doc(rp)
            self.assertEqual(doc1.get("sentinel_pid"), doc0.get("sentinel_pid"))
            self.assertEqual(doc1.get("child_pid"), doc0.get("child_pid"))
            self.assertTrue(bst.sentinel_alive(rp))

    def test_stale_lock_file_after_sigkill_holder_is_reusable(self):
        with tempfile.TemporaryDirectory() as td:
            lock = pathlib.Path(td) / "leader.lock"
            holder_code = (
                "import fcntl, sys, time\n"
                "f = open(sys.argv[1], 'a+')\n"
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "time.sleep(60)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(lock)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "locked")
                with fs.file_lock(lock, blocking=False) as fh:
                    self.assertIsNone(fh)
                proc.kill()  # SIGKILL: holder cannot unlink or unlock
                proc.wait(timeout=5)
                self.assertTrue(lock.exists())
                with fs.file_lock(lock, blocking=False) as fh:
                    self.assertIsNotNone(fh)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for pipe in (proc.stdout, proc.stderr):
                    try:
                        if pipe is not None:
                            pipe.close()
                    except OSError:
                        pass

    def test_new_leader_reaps_orphan_steward_child(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            # Detached orphan (re-parented to launchd) so it is reaped by the
            # OS immediately once terminated, matching production behavior.
            shell = subprocess.run(
                ["/bin/sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"],
                capture_output=True, text=True, timeout=5,
            )
            orphan_pid = int(shell.stdout.strip())
            orphan_lstart = fs.pid_start(orphan_pid)
            self.assertTrue(fs.pid_matches(orphan_pid, orphan_lstart))
            doc = {
                "schema": 1, "run_id": mf["run_id"], "epoch": epoch,
                "sentinel_pid": 99999999, "sentinel_lstart": None,
                "host_boot_id": fs.host_boot_id(),
                "child_pid": orphan_pid, "child_lstart": orphan_lstart,
                "state": "running",
            }
            fs.atomic_write_json(rp.steward, doc, create_parent=True)
            self.assertFalse(bst.sentinel_alive(rp))
            try:
                scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
                ensured = [e for e in scan["ensured"] if e["run_id"] == mf["run_id"]]
                self.assertEqual(len(ensured), 1, scan)
                self.assertTrue(ensured[0]["started"])
                self.assertTrue(wait_until(
                    lambda: not fs.pid_matches(orphan_pid, orphan_lstart), timeout=5))
                self.assertTrue(bst.sentinel_alive(rp))
                new_doc = bst.read_steward_doc(rp)
                self.assertNotEqual(int(new_doc.get("sentinel_pid") or 0), 99999999)
                self.assertEqual(int(new_doc.get("epoch") or 0), epoch)
            finally:
                if fs.pid_alive(orphan_pid):
                    try:
                        os.kill(orphan_pid, signal.SIGKILL)
                    except OSError:
                        pass

    def test_sigkilled_sentinel_is_restarted_by_daemon_on_same_epoch(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            doc0 = bst.read_steward_doc(rp)
            old_sentinel = int(doc0.get("sentinel_pid") or 0)
            old_child = int(doc0.get("child_pid") or 0)
            old_child_lstart = doc0.get("child_lstart")
            old_sentinel_lstart = doc0.get("sentinel_lstart")
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            self.assertGreater(old_sentinel, 0)
            os.kill(old_sentinel, signal.SIGKILL)

            def _reap_old_sentinel():
                try:
                    os.waitpid(old_sentinel, os.WNOHANG)
                except ChildProcessError:
                    return not fs.pid_matches(old_sentinel, old_sentinel_lstart)
                return not fs.pid_matches(old_sentinel, old_sentinel_lstart)

            self.assertTrue(wait_until(_reap_old_sentinel, timeout=6),
                            "SIGKILLed in-process sentinel was not reaped")
            self.assertTrue(wait_until(lambda: not bst.sentinel_alive(rp), timeout=5))
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            ensured = [e for e in scan["ensured"] if e["run_id"] == rid]
            self.assertEqual(len(ensured), 1, scan)
            self.assertTrue(ensured[0]["started"])
            self.assertEqual(int(ensured[0]["epoch"]), epoch)
            self.assertTrue(bst.sentinel_alive(rp))
            new_doc = bst.read_steward_doc(rp)
            self.assertNotEqual(int(new_doc.get("sentinel_pid") or 0), old_sentinel)
            self.assertEqual(int(new_doc.get("epoch") or 0), epoch)
            self.assertTrue(wait_until(
                lambda: not fs.pid_matches(old_child, old_child_lstart), timeout=8),
                "old steward child survived the new leader")

    def test_crash_loop_degrades_pauses_queue_and_is_not_resurrected(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            enq = h.manager.send_to_worker(h.project, worker, "queued follow-up")
            self.assertTrue(enq.get("queued"), enq)
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            fake = h.root / "crash_loop_cli.py"
            fake.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n",
                            encoding="utf-8")
            fake.chmod(0o755)
            sentinel = bst.Sentinel(rp, h.project, epoch)

            def _stopper():
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    latest = fs.read_json(rp.manifest, None)
                    sup = (latest or {}).get("supervision") if isinstance(latest, dict) else {}
                    if isinstance(sup, dict) and sup.get("degraded_reason") == "crash_loop":
                        sentinel.stop_requested = True
                        return
                    if sentinel.stop_requested:
                        return
                    time.sleep(0.03)
                sentinel.stop_requested = True

            stopper = threading.Thread(target=_stopper, daemon=True)
            old_handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
            try:
                stopper.start()
                with mock.patch.object(bst, "CLI_PATH", fake):
                    rc = sentinel.run()
            finally:
                for s, handler in old_handlers.items():
                    signal.signal(s, handler)
                stopper.join(timeout=2.0)
                mark_steward_stopped(rp)
            self.assertEqual(rc, 0)
            manifest = h.manifest(rid)
            sup = manifest.get("supervision") or {}
            self.assertEqual(sup.get("mode"), "degraded")
            self.assertEqual(sup.get("degraded_reason"), "crash_loop")
            qrec = ((h.queue(rp).get("workers") or {}).get(worker) or {})
            self.assertEqual(qrec.get("paused_reason"), "paused_no_supervisor")
            episodes = h.inbox(rp).get("episodes") or []
            crash_eps = [e for e in episodes if e.get("kind") == "crash_loop"]
            self.assertTrue(crash_eps, episodes)
            self.assertEqual(crash_eps[0].get("tier"), 2)
            audits = audit_events(rp)
            self.assertTrue(any(a.get("event") == "fleet_supervision_degraded"
                                and a.get("reason") == "crash_loop" for a in audits), audits)
            # The daemon must never resurrect a degraded run.
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            self.assertEqual(scan["ensured"], [], scan)
            self.assertNotIn(rid, [c["run_id"] for c in scan["candidates"]])
            self.assertFalse(bst.sentinel_alive(rp))

    def test_stale_heartbeat_kills_and_restarts_child_without_epoch_bump(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            h.set_env(BATON_FLEET_HEARTBEAT_STALE_SECONDS="0.2")
            fake = h.root / "stale_heartbeat_child.py"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys, time\n"
                "argv = sys.argv[1:]\n"
                "def opt(name):\n"
                "    return argv[argv.index(name) + 1] if name in argv else ''\n"
                "run_id = opt('--run-id')\n"
                "rd = pathlib.Path(opt('--fleets-dir')) / run_id\n"
                "with open(rd / 'child_pids.log', 'a') as fh:\n"
                "    fh.write(str(os.getpid()) + '\\n')\n"
                "hb = {'epoch': int(opt('--epoch') or 0), 'child_pid': os.getpid(),\n"
                "      'ts_epoch': time.time() - 100.0, 'loop': 1}\n"
                "(rd / 'heartbeat.json').write_text(json.dumps(hb), encoding='utf-8')\n"
                "while True:\n"
                "    time.sleep(0.5)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            sentinel = bst.Sentinel(rp, h.project, epoch)
            pid_log = rp.run_dir / "child_pids.log"

            def _stopper():
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    try:
                        lines = [ln for ln in pid_log.read_text(encoding="utf-8").splitlines()
                                 if ln.strip()]
                    except OSError:
                        lines = []
                    if len(set(lines)) >= 2:
                        sentinel.stop_requested = True
                        return
                    if sentinel.stop_requested:
                        return
                    time.sleep(0.02)
                sentinel.stop_requested = True

            stopper = threading.Thread(target=_stopper, daemon=True)
            old_handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
            try:
                stopper.start()
                with mock.patch.object(bst, "CLI_PATH", fake):
                    rc = sentinel.run()
            finally:
                for s, handler in old_handlers.items():
                    signal.signal(s, handler)
                stopper.join(timeout=2.0)
                mark_steward_stopped(rp, epoch=epoch)
            self.assertEqual(rc, 0)
            lines = [ln for ln in pid_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(set(lines)), 2, lines)
            manifest = h.manifest(rid)
            sup = manifest.get("supervision") or {}
            self.assertEqual(sup.get("mode"), "stewarded")
            self.assertNotEqual(sup.get("degraded_reason"), "crash_loop")
            self.assertEqual(int((fs.read_control(rp) or {}).get("epoch") or 0), epoch)
            doc = bst.read_steward_doc(rp)
            self.assertEqual(int(doc.get("epoch") or 0), epoch)
            self.assertEqual(doc.get("state"), "stopped")
            self.assertFalse(any(a.get("event") == "fleet_supervision_degraded"
                                 for a in audit_events(rp)))

    def test_host_sleep_clock_jump_is_not_treated_as_hung_child(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-sleep")
            paths.run_dir.mkdir(parents=True)
            fs.write_heartbeat(paths, {"ts_epoch": time.time() - 100.0})
            s = bst.Sentinel(paths, pathlib.Path(td), epoch=1)
            s.proc = FakeProc()
            # Wall clock jumped 30s while monotonic advanced ~0s: host resumed.
            s.last_wall = time.time() - 30.0
            s.last_mono = time.monotonic()
            self.assertFalse(s._check_child_stale())
            self.assertGreater(s.last_stale_kill_mono, 0.0)
            # Without a clock jump the same stale heartbeat is a real hang.
            s2 = bst.Sentinel(paths, pathlib.Path(td), epoch=1)
            s2.proc = FakeProc()
            s2.last_wall = time.time()
            s2.last_mono = time.monotonic()
            self.assertTrue(s2._check_child_stale())
            # Second probe immediately after a decision respects the grace window.
            self.assertFalse(s2._check_child_stale())
            # A fresh heartbeat is never stale.
            fs.write_heartbeat(paths, {"ts_epoch": time.time()})
            s3 = bst.Sentinel(paths, pathlib.Path(td), epoch=1)
            s3.proc = FakeProc()
            s3.last_wall = time.time()
            s3.last_mono = time.monotonic()
            self.assertFalse(s3._check_child_stale())

    def test_epoch_fence_and_tombstone_exit_old_leader(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-fence")
            paths.run_dir.mkdir(parents=True)
            fs.write_control(paths, {
                "schema": 1, "run_id": "fl-fence", "state": "open", "epoch": 7,
                "generation": 1, "created_at": fs.now_utc(),
            })
            old = bst.Sentinel(paths, pathlib.Path(td), epoch=6)
            self.assertTrue(old._control_exit())
            cur = bst.Sentinel(paths, pathlib.Path(td), epoch=7)
            self.assertFalse(cur._control_exit())
            fs.transition_control(paths, expected_epoch=7, state="closing")
            self.assertTrue(cur._control_exit())
            fs.write_tombstone(paths, reason="cleaned", epoch=7)
            self.assertTrue(cur._control_exit())

    def test_steward_child_detects_parent_loss(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            bst.stop_supervisor(rp, timeout=2.0)
            epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
            st = bst.Steward(rp, h.project, epoch)
            self.assertTrue(st._parent_alive())
            st.sentinel_parent_pid = 99999999
            self.assertFalse(st._parent_alive())


if __name__ == "__main__":
    unittest.main()

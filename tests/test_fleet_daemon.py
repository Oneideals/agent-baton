"""Tests for the optional host-level fleet watchdog daemon (P2-F)."""
from __future__ import annotations

import json
import os
import pathlib
import plistlib
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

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


def start_run(h, specs=("w1:claude:ro:daemon task",), **kwargs):
    mf = h.dispatch(worker_specs=specs, **kwargs)
    rp = h.paths_for(mf["run_id"])
    w0 = mf["workers"][0]
    rnd = wait_until(lambda: round_of(h, rp, w0["name"], 1), timeout=8)
    return mf, rp, w0["name"], w0["terminal"], rnd


def run_env(h, extra=None):
    env = dict(os.environ)
    env["AGENT_BATON_HOME"] = str(h.store_dir)
    if extra:
        env.update(extra)
    return env


def run_cli(h, *args, timeout=30):
    return subprocess.run([str(CLI), *args], cwd=str(h.project), env=run_env(h),
                          capture_output=True, text=True, timeout=timeout)


def stop_sentinel(rp):
    bst.stop_supervisor(rp, timeout=2.0)
    wait_until(lambda: not bst.sentinel_alive(rp), timeout=5)


class ServiceUnitTests(unittest.TestCase):
    def test_launchd_service_unit_is_valid_plist(self):
        with tempfile.TemporaryDirectory(prefix="baton daemon ") as td:
            root = pathlib.Path(td).resolve()
            text = bfd.service_unit(
                "launchd", store_root=root, interval=7.5,
                python_executable="/usr/bin/python3", cli_path="/opt/baton/bin/baton",
            )
            doc = plistlib.loads(text.encode("utf-8"))
            self.assertEqual(doc["Label"], bfd.SERVICE_LABEL)
            self.assertEqual(
                doc["ProgramArguments"],
                ["/usr/bin/python3", "-B", "/opt/baton/bin/baton",
                 "fleet", "daemon", "--interval", "7.5"],
            )
            self.assertTrue(doc["RunAtLoad"])
            self.assertEqual(doc["KeepAlive"], {"SuccessfulExit": False})
            self.assertEqual(doc["WorkingDirectory"], str(root))
            self.assertEqual(doc["StandardOutPath"], str(root / "fleet-daemon.log"))
            self.assertEqual(doc["StandardErrorPath"], str(root / "fleet-daemon.log"))
            self.assertEqual(doc["EnvironmentVariables"]["AGENT_BATON_HOME"], str(root))

    def test_systemd_service_unit_quoting_and_fields(self):
        with tempfile.TemporaryDirectory(prefix="baton daemon ") as td:
            root = pathlib.Path(td).resolve()
            # A space in the store root must be quoted for systemd.
            spaced = root / "store root"
            text = bfd.service_unit(
                "systemd", store_root=spaced, interval=3,
                python_executable="/usr/bin/python3", cli_path="/opt/agent baton/bin/baton",
            )
            lines = text.splitlines()
            self.assertIn("[Unit]", lines)
            self.assertIn("[Service]", lines)
            self.assertIn("[Install]", lines)
            exec_line = next(ln for ln in lines if ln.startswith("ExecStart="))
            self.assertIn("'/opt/agent baton/bin/baton'", exec_line)
            self.assertIn("fleet daemon --interval 3.0", exec_line)
            self.assertIn("Restart=on-failure", lines)
            self.assertIn(f'WorkingDirectory="{spaced}"', lines)
            self.assertIn(f'Environment="AGENT_BATON_HOME={spaced}"', lines)
            self.assertIn(f"StandardOutput=append:{spaced / 'fleet-daemon.log'}", lines)
            self.assertIn("WantedBy=default.target", lines)

    def test_unsupported_service_kind_raises(self):
        with self.assertRaises(ValueError):
            bfd.service_unit("upstart", store_root=tempfile.gettempdir())

    def test_write_service_unit_refuses_overwrite_and_sets_private_mode(self):
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "dev.agent-baton.fleet-daemon.plist"
            bfd.write_service_unit("launchd", out, store_root=td, interval=5)
            self.assertTrue(out.is_file())
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            first = out.read_text(encoding="utf-8")
            self.assertIn("<key>Label</key>", first)
            with self.assertRaises(FileExistsError):
                bfd.write_service_unit("launchd", out, store_root=td, interval=9)
            self.assertEqual(out.read_text(encoding="utf-8"), first)
            bfd.write_service_unit("systemd", out, store_root=td, interval=9, force=True)
            second = out.read_text(encoding="utf-8")
            self.assertIn("--interval 9.0", second)
            self.assertNotEqual(first, second)


class DaemonCliTests(unittest.TestCase):
    def test_cli_status_and_print_service(self):
        with harness() as h:
            st = run_cli(h, "fleet", "daemon", "--status", "--json")
            self.assertEqual(st.returncode, 0, st.stderr)
            doc = json.loads(st.stdout)
            self.assertFalse(doc["running"])
            self.assertIsNone(doc["pid"])
            self.assertTrue(doc["state_path"].startswith(str(h.store_dir.resolve())))
            # Read-only status must not create daemon state.
            self.assertFalse(pathlib.Path(doc["state_path"]).exists())

            pr = run_cli(h, "fleet", "daemon", "--print-service", "launchd", "--interval", "4")
            self.assertEqual(pr.returncode, 0, pr.stderr)
            parsed = plistlib.loads(pr.stdout.encode("utf-8"))
            self.assertEqual(parsed["Label"], bfd.SERVICE_LABEL)
            self.assertIn("--interval", parsed["ProgramArguments"])
            self.assertIn("4.0", parsed["ProgramArguments"])

            bad = run_cli(h, "fleet", "daemon", "--service-output", str(h.root / "x.plist"))
            self.assertEqual(bad.returncode, 2)
            self.assertIn("--service-output requires --print-service", bad.stderr)

            out = h.root / "baton-fleet-daemon.service"
            wr = run_cli(h, "fleet", "daemon", "--print-service", "systemd",
                         "--service-output", str(out), "--json")
            self.assertEqual(wr.returncode, 0, wr.stderr)
            self.assertTrue(json.loads(wr.stdout)["ok"])
            self.assertTrue(out.is_file())
            self.assertIn("WantedBy=default.target", out.read_text(encoding="utf-8"))
            again = run_cli(h, "fleet", "daemon", "--print-service", "systemd",
                            "--service-output", str(out))
            self.assertEqual(again.returncode, 2)
            self.assertIn("already exists", again.stderr)
            forced = run_cli(h, "fleet", "daemon", "--print-service", "systemd",
                             "--service-output", str(out), "--force")
            self.assertEqual(forced.returncode, 0, forced.stderr)


class DaemonScanTests(unittest.TestCase):
    def test_discovery_registry_extra_and_non_git_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "store"
            root.mkdir()
            project = pathlib.Path(td) / "proj"
            fleets = project / ".agent-baton" / "fleets"
            fleets.mkdir(parents=True)
            (root / "projects.json").write_text(json.dumps({str(project): {}}), encoding="utf-8")
            ng = root / "non-git-fleets" / "slug-abc"
            ng.mkdir(parents=True)
            extra = pathlib.Path(td) / "extra-fleets"
            extra.mkdir()
            missing = pathlib.Path(td) / "does-not-exist"
            found = bfd.discover_fleet_dirs(root, [extra, extra, missing])
            self.assertEqual(found, sorted([fleets.resolve(), ng.resolve(), extra.resolve()],
                                           key=lambda p: str(p)))

    def test_once_starts_missing_sentinel_preserving_epoch_and_controller(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            stop_sentinel(rp)
            self.assertFalse(bst.sentinel_alive(rp))
            control_before = fs.read_control(rp)
            ctl_bytes = rp.control.read_bytes()
            ctrl_bytes = rp.controller.read_bytes()
            res = bfd.run_daemon(h.store_dir, extra_dirs=[rp.fleets_dir], once=True)
            self.assertTrue(res["ok"])
            self.assertEqual(res["scans"], 1)
            scan = res["last_scan"]
            ensured = [e for e in scan["ensured"] if e["run_id"] == rid]
            self.assertEqual(len(ensured), 1, scan)
            entry = ensured[0]
            self.assertTrue(entry["started"])
            self.assertEqual(int(entry["epoch"]), int(control_before["epoch"]))
            self.assertTrue(bst.sentinel_alive(rp))
            self.assertEqual(rp.control.read_bytes(), ctl_bytes)
            self.assertEqual(rp.controller.read_bytes(), ctrl_bytes)
            doc = bst.read_steward_doc(rp)
            self.assertNotEqual(int(doc.get("sentinel_pid") or 0), 0)
            self.assertEqual(int(doc.get("epoch") or 0), int(control_before["epoch"]))
            state = bfd.read_daemon_state(h.store_dir)
            self.assertFalse(state["running"])
            self.assertEqual(state["scans"], 1)
            self.assertTrue(state.get("stopped_at"))

    def test_second_scan_skips_when_sentinel_alive(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            pid = bst.read_steward_doc(rp).get("sentinel_pid")
            self.assertTrue(bst.sentinel_alive(rp))
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            self.assertEqual(scan["ensured"], [])
            skipped = [e for e in scan["skipped"] if e["run_id"] == rid]
            self.assertEqual(len(skipped), 1, scan)
            self.assertEqual(skipped[0]["reason"], "sentinel_alive")
            self.assertTrue(skipped[0]["ok"])
            self.assertTrue(skipped[0]["already_running"])
            self.assertEqual(bst.read_steward_doc(rp).get("sentinel_pid"), pid)

    def test_once_leaves_process_signal_handlers_unchanged(self):
        with harness() as h:
            before_term = signal.getsignal(signal.SIGTERM)
            before_int = signal.getsignal(signal.SIGINT)
            res = bfd.run_daemon(h.store_dir, once=True)
            self.assertTrue(res["ok"])
            self.assertIs(signal.getsignal(signal.SIGTERM), before_term)
            self.assertIs(signal.getsignal(signal.SIGINT), before_int)

    def _fresh_stopped_run(self, h):
        mf, rp, worker, term, rnd = start_run(h)
        stop_sentinel(rp)
        self.assertFalse(bst.sentinel_alive(rp))
        return mf, rp, worker, term, rnd

    def test_skip_when_coordinator_unowned_or_unverified(self):
        scenarios = [
            ("missing_controller", "missing_controller_lease", None),
            ("controller_state:detached", "controller_state:detached", "detached"),
            ("controller_lease_expired", "controller_lease_expired", "expired"),
            ("coordinator_session_mismatch", "coordinator_session_mismatch", "session"),
            ("wrapper_shell_not_agent", "wrapper_shell_not_agent", "wrapper"),
        ]
        for expect_reason, expected_skip, mode in scenarios:
            with self.subTest(expect_reason=expect_reason):
                with harness() as h:
                    mf, rp, worker, term, rnd = self._fresh_stopped_run(h)
                    if mode is None:
                        rp.controller.unlink()
                    elif mode == "detached":
                        ctl = fs.read_controller(rp)
                        ctl["state"] = "detached"
                        fs.atomic_write_json(rp.controller, ctl, create_parent=True)
                    elif mode == "expired":
                        ctl = fs.read_controller(rp)
                        ctl["lease"]["expires_epoch"] = time.time() - 30.0
                        ctl["lease"]["expires_at"] = fs.iso_from_epoch(ctl["lease"]["expires_epoch"])
                        fs.atomic_write_json(rp.controller, ctl, create_parent=True)
                    elif mode == "session":
                        ctl = fs.read_controller(rp)
                        ctl["session_id"] = "sess-0000000000000000"
                        fs.atomic_write_json(rp.controller, ctl, create_parent=True)
                    elif mode == "wrapper":
                        h.set_terminal(h.coord, foreground={
                            "argv": ["/bin/zsh"], "pid": 333,
                            "cwd": str(h.project), "name": "zsh",
                        })
                    scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
                    self.assertEqual(scan["ensured"], [], scan)
                    skipped = [e for e in scan["skipped"] if e["run_id"] == mf["run_id"]]
                    self.assertEqual(len(skipped), 1, scan)
                    self.assertEqual(skipped[0]["reason"], expected_skip)
                    self.assertFalse(skipped[0]["started"])
                    self.assertFalse(bst.sentinel_alive(rp))

    def test_skip_when_coordinator_terminal_missing(self):
        with harness() as h:
            mf, rp, worker, term, rnd = self._fresh_stopped_run(h)
            h.drop_terminal(h.coord)
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            self.assertEqual(scan["ensured"], [])
            skipped = [e for e in scan["skipped"] if e["run_id"] == mf["run_id"]]
            self.assertEqual(len(skipped), 1, scan)
            self.assertEqual(skipped[0]["reason"], "terminal_missing")
            self.assertFalse(bst.sentinel_alive(rp))

    def test_skip_when_no_live_warm_worker(self):
        with harness() as h:
            mf, rp, worker, term, rnd = self._fresh_stopped_run(h)
            h.finish_terminal(term, reason="killed", exit_code=0)
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            self.assertEqual(scan["ensured"], [])
            skipped = [e for e in scan["skipped"] if e["run_id"] == mf["run_id"]]
            self.assertEqual(len(skipped), 1, scan)
            self.assertEqual(skipped[0]["reason"], "no_live_worker")
            self.assertFalse(bst.sentinel_alive(rp))

    def test_ineligible_runs_are_omitted_from_candidates(self):
        cases = ["tombstone", "control_missing", "closing", "provisional", "degraded", "legacy"]
        for case in cases:
            with self.subTest(case=case):
                with harness() as h:
                    mf, rp, worker, term, rnd = self._fresh_stopped_run(h)
                    rid = mf["run_id"]
                    if case == "tombstone":
                        fs.write_tombstone(rp, reason="cleaned")
                    elif case == "control_missing":
                        rp.control.unlink()
                    elif case == "closing":
                        ctl = fs.read_control(rp)
                        fs.transition_control(rp, expected_epoch=int(ctl["epoch"]), state="closing")
                    elif case == "provisional":
                        ctl = fs.read_control(rp)
                        ctl["state"] = "provisional"
                        fs.atomic_write_json(rp.control, ctl, create_parent=True)
                    elif case == "degraded":
                        manifest = h.manifest(rid)
                        sup = dict(manifest.get("supervision") or {})
                        sup["mode"] = "degraded"
                        sup["degraded_reason"] = "test"
                        manifest["supervision"] = sup
                        fs.atomic_write_json(rp.manifest, manifest, create_parent=True)
                    elif case == "legacy":
                        manifest = h.manifest(rid)
                        manifest.pop("round_protocol", None)
                        manifest["fleet_schema"] = 1
                        fs.atomic_write_json(rp.manifest, manifest, create_parent=True)
                    scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
                    self.assertEqual(scan["ensured"], [], scan)
                    self.assertNotIn(rid, [c["run_id"] for c in scan["candidates"]])
                    self.assertFalse(bst.sentinel_alive(rp))

    def test_scan_ignores_invalid_run_ids_and_corrupt_manifests(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fleets = root / "fleets"
            (fleets / "bad-run").mkdir(parents=True)
            (fleets / "bad-run" / "manifest.json").write_text("{not json", encoding="utf-8")
            scan = bfd.scan_once(root, [fleets])
            self.assertEqual(scan["ensured"], [])
            self.assertEqual(scan["candidates"], [])

    def test_host_owned_accepts_poll_manifest(self):
        manifest = {
            "backend": "tmux",
            "observation_mode": "poll",
            "round_protocol": fs.ROUND_PROTOCOL,
            "supervision": {
                "mode": "stewarded",
                "observation_mode": "poll",
                "capabilities": {"observation_mode": "poll"},
            },
        }
        self.assertTrue(fs.is_poll_manifest(manifest))
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-poll")
            res = bfd.host_owned(paths, manifest)
            self.assertTrue(res["ok"])
            self.assertEqual(res["reason"], "poll_backend")

    def test_has_live_warm_worker_poll_uses_observer_probe(self):
        from unittest import mock
        import baton_fleet_observe as observe

        manifest = {
            "backend": "pty", "observation_mode": "poll",
            "workers": [{"name": "w1", "terminal": "w1", "status": "running"}],
        }
        calls = []

        def _live(rt, worker, baseline=None, lines=1):
            calls.append(worker.get("name"))
            return {"state": "live", "probe_error": False}

        with mock.patch.object(observe, "probe_worker", _live):
            self.assertTrue(bfd.has_live_warm_worker(manifest))
        self.assertEqual(calls, ["w1"])

        def _error(rt, worker, baseline=None, lines=1):
            return {"state": "unknown", "probe_error": True}

        with mock.patch.object(observe, "probe_worker", _error):
            self.assertFalse(bfd.has_live_warm_worker(manifest))
        stopped = {
            "backend": "pty", "observation_mode": "poll",
            "workers": [{"name": "w1", "terminal": "w1", "status": "stopped"}],
        }
        with mock.patch.object(observe, "probe_worker", _live):
            self.assertFalse(bfd.has_live_warm_worker(stopped))

    def test_daemon_lock_busy_returns_already_running(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            stop_sentinel(rp)
            paths = bfd.daemon_paths(h.store_dir)
            with fs.file_lock(paths["lock"], blocking=False) as lf:
                self.assertIsNotNone(lf)
                res = bfd.run_daemon(h.store_dir, extra_dirs=[rp.fleets_dir], once=True)
                self.assertTrue(res["already_running"])
                self.assertFalse(bst.sentinel_alive(rp))
                cli = run_cli(h, "fleet", "daemon", "--once", "--json",
                              "--fleets-dir", str(rp.fleets_dir))
                self.assertEqual(cli.returncode, 0, cli.stderr)
                self.assertTrue(json.loads(cli.stdout)["already_running"])
                self.assertFalse(bst.sentinel_alive(rp))

    def test_concurrent_once_daemons_start_at_most_one_sentinel(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            stop_sentinel(rp)
            env = run_env(h)
            cmd = [str(CLI), "fleet", "daemon", "--once", "--json",
                   "--fleets-dir", str(rp.fleets_dir)]
            procs = [subprocess.Popen(cmd, cwd=str(h.project), env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(3)]
            results = []
            for proc in procs:
                out, err = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, err)
                results.append(json.loads(out))
            started = 0
            for res in results:
                scan = res.get("last_scan") or {}
                started += sum(1 for e in scan.get("ensured") or []
                               if e.get("run_id") == rid and e.get("started"))
            self.assertEqual(started, 1, results)
            self.assertTrue(bst.sentinel_alive(rp))

    def test_long_running_daemon_scans_then_stops_cleanly_on_sigterm(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            stop_sentinel(rp)
            env = run_env(h)
            proc = subprocess.Popen(
                [str(CLI), "fleet", "daemon", "--interval", "0.1", "--json",
                 "--fleets-dir", str(rp.fleets_dir)],
                cwd=str(h.project), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                status = wait_until(lambda: (
                    lambda st: st if st.get("running") else None
                )(bfd.daemon_status(h.store_dir)), timeout=8)
                self.assertTrue(status, "daemon never reported running")
                self.assertEqual(status.get("pid"), proc.pid)
                self.assertTrue(wait_until(lambda: bst.sentinel_alive(rp), timeout=8))
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, err)
                res = json.loads(out)
                self.assertTrue(res["ok"])
                self.assertGreaterEqual(res["scans"], 1)
                scan = res["last_scan"] or {}
                ensured = [e for e in scan.get("ensured") or [] if e.get("run_id") == rid]
                self.assertEqual(len(ensured), 1, scan)
                after = bfd.daemon_status(h.store_dir)
                self.assertFalse(after["running"])
                self.assertIsNone(after["pid"])
                state = bfd.read_daemon_state(h.store_dir)
                self.assertFalse(state["running"])
                self.assertGreaterEqual(state["scans"], 1)
                self.assertTrue(state.get("stopped_at"))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


class HostEventTests(unittest.TestCase):
    def test_detect_clock_jump_threshold(self):
        self.assertTrue(bfd.detect_clock_jump(1000.0, 100.0, 1015.0, 105.0))
        self.assertFalse(bfd.detect_clock_jump(1000.0, 100.0, 1005.0, 105.0))
        self.assertTrue(bfd.detect_clock_jump(1000.0, 100.0, 1003.0, 100.0, threshold=2.0))
        self.assertFalse(bfd.detect_clock_jump(1000.0, 100.0, 1003.0, 100.0, threshold=5.0))

    def test_observe_host_counts_resume_and_restart(self):
        d = bfd.FleetDaemon(tempfile.gettempdir(), interval=1.0)
        d._observe_host()
        self.assertEqual(d.host_resume_count, 0)
        d.last_wall = time.time() - 30.0
        d.last_mono = time.monotonic()
        d.boot_id = "boot-old"
        d._observe_host()
        self.assertEqual(d.host_resume_count, 1)
        self.assertTrue(d.last_host_resume_at)
        self.assertGreaterEqual(d.host_restart_count, 1)

    def test_status_rejects_stale_boot_id_and_dead_pid(self):
        with tempfile.TemporaryDirectory() as td:
            paths = bfd.daemon_paths(td)
            base = {
                "schema": bfd.DAEMON_SCHEMA,
                "pid": os.getpid(),
                "lstart": fs.pid_start(os.getpid()),
                "host_boot_id": "boot-old-host",
                "running": True,
            }
            fs.atomic_write_json(paths["state"], base, create_parent=True)
            self.assertFalse(bfd.daemon_status(td)["running"])
            base["host_boot_id"] = fs.host_boot_id()
            base["pid"] = 99999999
            base["lstart"] = None
            fs.atomic_write_json(paths["state"], base, create_parent=True)
            self.assertFalse(bfd.daemon_status(td)["running"])
            base["pid"] = os.getpid()
            base["lstart"] = fs.pid_start(os.getpid())
            base["running"] = False
            fs.atomic_write_json(paths["state"], base, create_parent=True)
            self.assertFalse(bfd.daemon_status(td)["running"])
            base["running"] = True
            fs.atomic_write_json(paths["state"], base, create_parent=True)
            st = bfd.daemon_status(td)
            self.assertTrue(st["running"])
            self.assertEqual(st["pid"], os.getpid())

    def test_stale_host_boot_id_steward_doc_is_not_alive_and_scan_restarts(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            stop_sentinel(rp)
            # A live pid with a host_boot_id from a previous boot must never
            # be treated as the current leader.
            doc = {
                "schema": 1, "run_id": mf["run_id"], "epoch": 1,
                "sentinel_pid": os.getpid(),
                "sentinel_lstart": fs.pid_start(os.getpid()),
                "host_boot_id": "boot-old-host",
                "child_pid": 0,
            }
            fs.atomic_write_json(rp.steward, doc, create_parent=True)
            self.assertFalse(bst.sentinel_alive(rp))
            scan = bfd.scan_once(h.store_dir, [rp.fleets_dir])
            ensured = [e for e in scan["ensured"] if e["run_id"] == mf["run_id"]]
            self.assertEqual(len(ensured), 1, scan)
            self.assertTrue(ensured[0]["started"])
            self.assertTrue(bst.sentinel_alive(rp))


if __name__ == "__main__":
    unittest.main()

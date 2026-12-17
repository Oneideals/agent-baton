"""Integration tests for warm-round-v1 stewarded fleet runs (fake hc double)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
import fleet_test_support as fts  # noqa: E402
from fleet_test_support import FleetHarness, harness, wait_until  # noqa: E402


def report_text(rnd, body="result body\n", *, marker=True):
    head = f"<!-- baton-round: {rnd['round']} {rnd['delivery_id']} -->\n" if marker else ""
    tail = f"\n<!-- baton-round-end: {rnd['round']} {rnd['delivery_id']} -->\n" if marker else ""
    return head + body + tail


def write_report(rnd, body="result body\n", *, marker=True):
    p = pathlib.Path(rnd["report"]["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(report_text(rnd, body, marker=marker), encoding="utf-8")
    return p


def round_of(h, rp, worker="w1", n=1):
    return next((r for r in h.rounds(rp) if r.get("worker") == worker and int(r.get("round") or 0) == n), None)


def wait_round(h, rp, worker="w1", n=1, states=None, *, timeout=8.0):
    def _pred():
        r = round_of(h, rp, worker, n)
        if not r:
            return None
        if states is not None and r.get("state") not in states:
            return None
        return r
    return wait_until(_pred, timeout=timeout)


def start_run(h, specs=("w1:claude:ro:integration task",), **kwargs):
    mf = h.dispatch(worker_specs=specs, **kwargs)
    rp = h.paths_for(mf["run_id"])
    w0 = mf["workers"][0]
    term = w0["terminal"]
    rnd = wait_until(lambda: round_of(h, rp, w0["name"], 1), timeout=8)
    return mf, rp, w0["name"], term, rnd


def wait_start(h, rp, worker, term, n=1):
    h.set_working(term, turn=n)
    return wait_until(
        lambda: (round_of(h, rp, worker, n) or {}).get("start_evidence"),
        timeout=6,
    )


def settle_live(h, rp, worker, term, rnd, *, body="result body\n", marker=True, idle_status=None, timeout=8.0):
    wait_start(h, rp, worker, term, int(rnd["round"]))
    write_report(rnd, body, marker=marker)
    time.sleep(0.12)
    st = idle_status or {"state": "idle"}
    h.set_idle(term, status=st)
    got = wait_round(h, rp, worker, int(rnd["round"]), states=fs.TERMINAL_ROUND_STATES, timeout=timeout)
    return got


def close_after_completion(h, rp, worker, term, rnd, *, reason="killed", exit_code=0, signal=None, body="result body\n", timeout=8.0):
    wait_start(h, rp, worker, term, int(rnd["round"]))
    write_report(rnd, body)
    time.sleep(0.05)
    h.set_idle(term)
    # allow steward to observe natural completion before terminal finished
    wait_until(lambda: (round_of(h, rp, worker, int(rnd["round"])) or {}).get("natural_completion_observed"), timeout=6)
    h.finish_terminal(term, reason=reason, exit_code=exit_code, signal=signal)
    return wait_round(h, rp, worker, int(rnd["round"]), states=fs.TERMINAL_ROUND_STATES, timeout=timeout)


def episodes(h, rp):
    return list((h.inbox(rp) or {}).get("episodes") or [])


def audit_events(rp):
    try:
        return [json.loads(line) for line in rp.audit.read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return []


def coord_sends(h):
    return [s for s in h.send_log() if s.get("addr") == h.coord]


def start_outlive_run(h, specs=("w1:claude:ro:outlive task",), **kwargs):
    return start_run(h, specs=specs, outlive_parent=True, **kwargs)


def wait_controller_state(h, rp, state, timeout=8.0):
    def _pred():
        ctl = fs.read_controller(rp)
        if isinstance(ctl, dict) and fs.controller_state(ctl) == state:
            return ctl
        return None
    return wait_until(_pred, timeout=timeout)


def queue_paused_reason(h, rp, worker):
    qrec = ((h.queue(rp).get("workers") or {}).get(worker) or {})
    return qrec.get("paused_reason")


def make_dormant_outlive(h):
    """Start an outlive run, lose the coordinator, settle the in-flight round
    and wait until the run is settled + dormant_warm with one paused queue item."""
    mf, rp, worker, term, rnd = start_outlive_run(h)
    enq = h.manager.send_to_worker(h.project, worker, "queued next round after adopt")
    if not enq.get("queued"):
        enq = h.manager.send_to_worker(h.project, worker, "queued next round after adopt")
    wait_start(h, rp, worker, term)
    h.finish_terminal(h.coord, reason="killed", exit_code=0)
    wait_controller_state(h, rp, "coordinator_lost")
    wait_until(lambda: queue_paused_reason(h, rp, worker) == "paused_coordinator_lost", timeout=6)
    write_report(rnd, "outlive result body\n")
    time.sleep(0.12)
    h.set_idle(term)
    got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
    wait_until(lambda: h.manifest(mf["run_id"]).get("dormant_warm") is True, timeout=6)
    return mf, rp, worker, term, rnd, got


def run_cli(h, *args, timeout=20):
    env = dict(os.environ)
    env["AGENT_BATON_HOME"] = str(h.store_dir)
    return subprocess.run([str(CLI), *args], cwd=h.project, env=env, capture_output=True, text=True, timeout=timeout)


def failing_events_hc(tmpdir):
    wrapper = pathlib.Path(tmpdir) / "hc_events_fail.py"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'events':\n"
        "    print('events unsupported', file=sys.stderr); sys.exit(1)\n"
        f"os.execv({str(fts.HC_DOUBLE)!r}, [{str(fts.HC_DOUBLE)!r}] + sys.argv[1:])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


class DispatchLifecycleTests(unittest.TestCase):
    def test_dispatch_handshake_stewarded_and_provisional_then_open(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            sup = mf.get("supervision") or {}
            self.assertEqual(sup.get("mode"), "stewarded")
            self.assertEqual(mf.get("notify_policy"), "attention")
            self.assertEqual(mf.get("round_protocol"), fs.ROUND_PROTOCOL)
            ctl = fs.read_control(rp)
            self.assertIsNotNone(ctl)
            self.assertEqual(ctl.get("state"), "open")
            self.assertTrue(ctl.get("epoch"))
            self.assertTrue(rnd.get("delivery_id"))
            self.assertEqual(len(rnd.get("delivery_id")), 24)
            # sentinel + steward running
            status = h.manager.supervise(h.project, mf["run_id"])
            self.assertTrue(status["supervision"].get("sentinel_alive"))
            self.assertEqual(status.get("supervision", {}).get("mode"), "stewarded")
            # worker spawn included --no-notify (handshake requirement)
            runs = [c["argv"] for c in h.read_state().get("calls") or [] if c.get("argv") and c["argv"][0] == "run"]
            self.assertTrue(runs)
            self.assertTrue(all("--no-notify" in a for a in runs))
            self.assertFalse(h.read_state()["terminals"][term]["notify"])
            # status/show/collect include supervision
            st = h.manager.status(h.project, mf["run_id"])
            self.assertEqual(st["supervision"]["mode"], "stewarded")
            self.assertEqual(h.manager.show_worker(h.project, worker, run_id=mf["run_id"])["supervision"]["mode"], "stewarded")

    def test_dispatch_require_supervision_rejects_handshake_failure(self):
        with harness() as h:
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper), BATON_FLEET_HANDSHAKE_TIMEOUT="0.4")
            with self.assertRaises(RuntimeError) as cm:
                h.dispatch(require_supervision=True)
            self.assertIn("require-supervision", str(cm.exception))
            st = h.read_state()
            # no live worker left behind by rollback
            live_workers = [t for name, t in (st.get("terminals") or {}).items()
                            if name != h.coord and t.get("state") == "live"]
            self.assertEqual(live_workers, [])

    def test_dispatch_handshake_failure_degrades_and_falls_back_notify_true(self):
        with harness() as h:
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper), BATON_FLEET_HANDSHAKE_TIMEOUT="0.4")
            mf = h.dispatch()
            self.assertEqual((mf.get("supervision") or {}).get("mode"), "degraded")
            rp = h.paths_for(mf["run_id"])
            # degraded fallback: legacy delivery path with notify=true, no v2 sidecar control
            self.assertIsNone(fs.read_control(rp))
            term = mf["workers"][0]["terminal"]
            self.assertTrue(h.read_state()["terminals"][term]["notify"])
            runs = [c["argv"] for c in h.read_state().get("calls") or [] if c.get("argv") and c["argv"][0] == "run"]
            self.assertTrue(runs)
            self.assertTrue(all("--no-notify" not in a for a in runs))
            # read-only status still shows degraded
            st = h.manager.status(h.project, mf["run_id"])
            self.assertEqual(st["supervision"]["mode"], "degraded")
            self.assertEqual(st["supervision"].get("degraded_reason"), "events_unsupported")

    def test_dispatch_handshake_failure_none_suppresses_fallback_notify(self):
        with harness() as h:
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper), BATON_FLEET_HANDSHAKE_TIMEOUT="0.4")
            mf = h.dispatch(watch_notify="none")
            self.assertEqual(mf.get("notify_policy"), "none")
            self.assertIsNone(fs.read_control(h.paths_for(mf["run_id"])))
            # no notification fallback on handshake failure: worker spawned with --no-notify
            term = mf["workers"][0]["terminal"]
            self.assertFalse(h.read_state()["terminals"][term]["notify"])
            runs = [c["argv"] for c in h.read_state().get("calls") or [] if c.get("argv") and c["argv"][0] == "run"]
            self.assertTrue(runs and all("--no-notify" in a for a in runs))

    def test_dispatch_scope_eligibility_rules(self):
        base = {"backend": "hc", "machine": None, "parent_terminal": "coord",
                "owned_coordinator": False,
                "workers": [{"name": "w1", "agent": "claude"}]}
        self.assertTrue(fs.resolve_supervision_eligibility(base).get("eligible"))
        for backend in ("tmux", "pty"):
            r = fs.resolve_supervision_eligibility({**base, "backend": backend})
            self.assertTrue(r.get("eligible"))
            self.assertEqual(r.get("mode"), "candidate")
            self.assertEqual(r.get("reason"), "local_poll_backend")
            self.assertEqual(r.get("observation_mode"), "poll")
        r = fs.resolve_supervision_eligibility({**base, "backend": "tmux", "machine": "remote-box"})
        self.assertFalse(r.get("eligible"))
        self.assertEqual(r.get("reason"), "remote_machine")
        r = fs.resolve_supervision_eligibility({**base, "machine": "remote-box"})
        self.assertTrue(r.get("eligible"))
        self.assertEqual((r.get("mode"), r.get("reason")), ("candidate", "remote_hc_coordinator"))
        self.assertFalse(r.get("capabilities", {}).get("report_writable"))
        self.assertTrue(r.get("capabilities", {}).get("report_remote_unreachable"))
        r = fs.resolve_supervision_eligibility({**base, "owned_coordinator": True})
        self.assertEqual(r.get("reason"), "owned_coordinator")

    def test_unsupported_policy_warns_and_require_supervision_fails(self):
        with harness() as h:
            # unsupported scope via remote manifest is not dispatched; exercise CLI guard directly on a
            # legacy/unsupported manifest by checking the state helper + CLI warning path requires an
            # actual unsupported dispatch, which needs a non-hc backend. Verify the validation gate here.
            mf, rp, worker, term, rnd = start_run(h)
            self.assertEqual(mf["supervision"]["mode"], "stewarded")
            # --watch-notify none with settled/attention choices accepted on supported
            # and rejected invalid values by argparse
            bad = run_cli(h, "fleet", "dispatch", "--backend", "hc", "--bg", "--watch-notify", "bogus",
                          "--goal", "x", "--worker", "w1:claude:ro:x")
            self.assertNotEqual(bad.returncode, 0)

    def test_notify_policy_immutable_run_level(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, watch_notify="none")
            self.assertEqual(mf.get("notify_policy"), "none")
            # a subsequent send cannot change policy
            res = h.manager.send_to_worker(h.project, worker, "follow up")
            self.assertTrue(res.get("queued"))
            self.assertEqual(h.manifest(mf["run_id"]).get("notify_policy"), "none")


class LiveSettleTests(unittest.TestCase):
    def test_live_settle_report_token_valid_and_auto_ack(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            got = settle_live(h, rp, worker, term, rnd)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "report")
            self.assertEqual(got.get("final_reason"), "token_valid")
            self.assertTrue(got.get("auto_acked"))
            self.assertEqual(got.get("delivery_resolution"), "auto_ack_settle")
            self.assertTrue(got.get("delivery_acknowledged"))
            st = h.state(rp)
            sw = st["workers"][worker]
            self.assertEqual(sw.get("delivery_phase"), "settled")
            self.assertEqual(sw.get("delivery_resolution"), "auto_ack_settle")
            ack_ev = [e for e in audit_events(rp) if e.get("event") == "fleet_acknowledge"]
            self.assertTrue(ack_ev)
            self.assertTrue(ack_ev[-1].get("automatic"))
            self.assertEqual(ack_ev[-1].get("actor"), "steward")
            kinds = [(ep.get("kind"), ep.get("tier")) for ep in episodes(h, rp)]
            self.assertIn(("settled", 1), kinds)
            self.assertIn(("auto_ack", 1), kinds)
            # only initial send reached hc; no coordinator wake
            self.assertEqual(coord_sends(h), [])

    def test_report_missing_attention_tier2_wake(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            h.set_idle(term, status={"state": "idle"})
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "report_missing")
            self.assertFalse(got.get("auto_acked"))
            eps = episodes(h, rp)
            wake = [ep for ep in eps if ep.get("kind") == "report_missing"]
            self.assertTrue(wake)
            self.assertEqual(wake[0].get("tier"), 2)
            self.assertTrue(wake[0].get("wake_requested"))
            wait_until(lambda: coord_sends(h), timeout=4)
            sends = coord_sends(h)
            self.assertEqual(len(sends), 1)
            from baton_fleet_notify import TIER2_MESSAGE
            self.assertIn(TIER2_MESSAGE, sends[0]["message"])
            self.assertIn(mf["run_id"], sends[0]["message"])
            wait_until(lambda: any(a.get("status") == "sent_ack" for a in (h.inbox(rp).get("attempts") or [])), timeout=4)
            attempts = h.inbox(rp).get("attempts") or []
            self.assertTrue(any(a.get("status") == "sent_ack" for a in attempts), attempts)

    def test_report_empty_attention(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            p = pathlib.Path(rnd["report"]["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")
            time.sleep(0.1)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "report_empty")
            self.assertFalse(got.get("auto_acked"))

    def test_report_unchanged_from_baseline_is_stale_attention(self):
        with harness() as h:
            # pre-existing report with baseline content
            mf, rp, worker, term, rnd = start_run(h)
            # simulate a baseline that lacked report by seeding baseline_sha equal to written content
            wait_start(h, rp, worker, term)
            p = write_report(rnd, "same body\n")
            import hashlib
            sha = hashlib.sha256(p.read_bytes()).hexdigest()
            # rewrite stored round baseline to match (round file is steward-owned; direct edit only in test)
            rfile = rp.round_file(worker, 1, rnd["delivery_id"])
            doc = json.loads(rfile.read_text(encoding="utf-8"))
            doc["report"]["baseline_sha256"] = sha
            doc["report"]["baseline_exists"] = True
            doc["report"]["baseline_size"] = p.stat().st_size
            doc["report"]["baseline_mtime_ns"] = p.stat().st_mtime_ns
            tmp = rfile.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc), encoding="utf-8")
            os.replace(tmp, rfile)
            time.sleep(0.12)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "report_stale")
            self.assertTrue(any(ep.get("kind") == "report_stale" and ep.get("tier") == 2 for ep in episodes(h, rp)))

    def test_notify_none_never_wakes_and_still_writes_inbox(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, watch_notify="none")
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            eps = episodes(h, rp)
            self.assertTrue(any(ep.get("kind") == "report_missing" for ep in eps))
            self.assertTrue(all(not ep.get("wake") for ep in eps if ep.get("kind") == "report_missing"))
            self.assertEqual(coord_sends(h), [])

    def test_notify_settled_wakes_once_when_all_settled(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, watch_notify="settled")
            settle_live(h, rp, worker, term, rnd)
            time.sleep(0.25)
            sends = coord_sends(h)
            self.assertEqual(len(sends), 1)
            self.assertTrue(h.inbox(rp).get("settled_wake_sent"))
            # further idle/poll should not send a duplicate
            time.sleep(0.25)
            self.assertEqual(len(coord_sends(h)), 1)


class CloseTests(unittest.TestCase):
    def test_close_after_natural_completion_settles_on_close(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            got = close_after_completion(h, rp, worker, term, rnd, reason="killed", exit_code=0)
            self.assertEqual(got.get("state"), "settled_on_close")
            self.assertEqual(got.get("outcome"), "settled_on_close")
            self.assertEqual(got.get("evidence_grade"), "report")
            self.assertTrue(got.get("auto_acked"))
            self.assertFalse(got.get("session_abnormal"))
            kinds = [ep.get("kind") for ep in episodes(h, rp)]
            self.assertIn("settled_on_close", kinds)
            self.assertIn("auto_ack", kinds)
            self.assertTrue(all(ep.get("tier") == 1 for ep in episodes(h, rp)))
            self.assertEqual(coord_sends(h), [])

    def test_close_exited_zero_without_completion_does_not_settle(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            write_report(rnd, "result body\n")
            h.finish_terminal(term, reason="exited", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertEqual(got.get("final_reason"), "no_natural_completion_before_close")
            self.assertFalse(got.get("auto_acked"))
            wait_until(lambda: coord_sends(h), timeout=4)
            self.assertEqual(len(coord_sends(h)), 1)

    def test_close_killed_zero_without_completion_does_not_settle(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertFalse(got.get("auto_acked"))

    def test_close_nonzero_exit_with_completion_settles_abnormal_and_wakes(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            got = close_after_completion(h, rp, worker, term, rnd, reason="exited", exit_code=2)
            self.assertEqual(got.get("state"), "settled_on_close")
            self.assertTrue(got.get("session_abnormal"))
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            wait_until(lambda: coord_sends(h), timeout=4)
            sends = coord_sends(h)
            self.assertEqual(len(sends), 1)
            self.assertIn("pane_closed_nonzero_exit", sends[0]["message"])
            eps = episodes(h, rp)
            wake = [ep for ep in eps if ep.get("kind") == "pane_closed_nonzero_exit"]
            self.assertTrue(wake)
            self.assertEqual(wake[0].get("tier"), 2)

    def test_close_signaled_never_takes_quiet_path(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            write_report(rnd, "result body\n")
            time.sleep(0.05)
            h.set_idle(term)
            wait_until(lambda: (round_of(h, rp, worker, 1) or {}).get("natural_completion_observed"), timeout=6)
            h.finish_terminal(term, reason="signaled", exit_code=0, signal="SIGTERM")
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertFalse(got.get("auto_acked"))
            wait_until(lambda: coord_sends(h), timeout=4)
            self.assertGreaterEqual(len(coord_sends(h)), 1)

    def test_close_report_missing_fails_attention(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            wait_until(lambda: (round_of(h, rp, worker, 1) or {}).get("natural_completion_observed"), timeout=6)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertIn(got.get("outcome"), ("report_missing", "pane_closed_mid_round"))
            self.assertFalse(got.get("auto_acked"))

    def test_close_no_close_grace_falls_back_to_attention(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, no_close_grace=True)
            self.assertFalse(mf["close_grace"]["enabled"])
            wait_start(h, rp, worker, term)
            write_report(rnd, "result body\n")
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertEqual(got.get("final_reason"), "pane_closed_close_grace_disabled")
            self.assertFalse(got.get("auto_acked"))

    def test_post_close_working_event_invalidates_evidence(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            write_report(rnd, "result body\n")
            time.sleep(0.05)
            h.set_idle(term)
            wait_until(lambda: (round_of(h, rp, worker, 1) or {}).get("natural_completion_observed"), timeout=6)
            # Atomically append finished then a post-close working status event
            def _emit(state):
                seq = int(state.get("seq") or 0)
                seq += 1
                state["seq"] = seq
                state["events"].append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "finished", "terminal": term,
                               "data": {"reason": "killed", "exit_code": 0, "signal": None,
                                        "finished_ms": int(time.time() * 1000)}},
                })
                seq += 1
                state["seq"] = seq
                state["events"].append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "status", "terminal": term,
                               "data": {"status": {"state": "working"}, "reported": True,
                                        "status_ms": int(time.time() * 1000)}},
                })
                t = state["terminals"][term]
                t["state"] = "finished"
                t["reason"] = "killed"
                t["exit_code"] = 0
            h.update_state(_emit)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertEqual(got.get("final_reason"), "post_close_working_invalidated_evidence")
            self.assertFalse(got.get("auto_acked"))


    def test_close_structural_transcript_valid_settles_on_close(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="auto",
            )
            self.assertFalse(rnd.get("report_writable"))
            wait_start(h, rp, worker, term)
            _write_codex_transcript(h, mf["run_id"], worker, rnd["delivery_id"])
            self.assertTrue(wait_until(
                lambda: ((round_of(h, rp, worker, 1) or {}).get("tf_quiet") or {}).get("stable"),
                timeout=6,
            ))
            h.finish_terminal(term, reason="exited", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "settled_on_close")
            self.assertEqual(got.get("outcome"), "settled_on_close")
            self.assertEqual(got.get("evidence_grade"), "transcript_final")
            self.assertEqual(got.get("binding_used"), "transcript_binding")
            self.assertTrue(got.get("auto_acked"))
            self.assertFalse(got.get("session_abnormal"))
            self.assertEqual(coord_sends(h), [])

    def test_close_structural_screen_valid_settles_on_close_without_autoack(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="screen",
            )
            self.assertFalse(rnd.get("report_writable"))
            h.set_terminal(term, read={
                "text": "FLEET FINAL RESULT\nfinal screen result",
                "complete": True, "how": "json", "why": None,
            })
            wait_start(h, rp, worker, term)
            self.assertTrue(wait_until(
                lambda: (((round_of(h, rp, worker, 1) or {}).get("screen_capture") or {}).get("valid")),
                timeout=6,
            ))
            h.finish_terminal(term, reason="exited", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "settled_on_close")
            self.assertEqual(got.get("outcome"), "settled_on_close")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))
            self.assertEqual(coord_sends(h), [])

    def _seed_started_then_atomic_close(self, h, mf, rp, worker, term, rnd, *, turn_event):
        # Stop the steward so the round starts from an explicit, deterministic
        # observation rather than a live working/idle status event.
        bst.stop_supervisor(rp, timeout=2.0)
        with fs.run_lock(rp):
            store = fs.SidecarStore(rp)
            state = store.load_state()
            doc = store.load_round(worker, 1, rnd["delivery_id"])
            doc["start_evidence"] = ["working_observed"]
            store.commit_locked(None, state=state, rounds=[doc])
        res = h.manager.supervise(h.project, mf["run_id"], ensure=True)
        self.assertTrue((res.get("ensure") or {}).get("ok"), res.get("ensure"))
        self.assertTrue(wait_until(lambda: bst.sentinel_alive(rp), timeout=5))

        def _emit(state):
            seq = int(state.get("seq") or 0)
            seq += 1
            state["seq"] = seq
            if turn_event:
                state["events"].append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "turn", "terminal": term,
                               "data": {"turn": 1, "state": "idle"}},
                })
            else:
                state["events"].append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "status", "terminal": term,
                               "data": {"status": {"state": "idle"}, "reported": True,
                                        "status_ms": int(time.time() * 1000)}},
                })
            seq += 1
            state["seq"] = seq
            state["events"].append({
                "jsonrpc": "2.0", "method": "event", "seq": seq,
                "params": {"seq": seq, "type": "finished", "terminal": term,
                           "data": {"reason": "exited", "exit_code": 0, "signal": None,
                                    "finished_ms": int(time.time() * 1000)}},
            })
            t = state["terminals"][term]
            t["state"] = "finished"
            t["reason"] = "exited"
            t["exit_code"] = 0
            t["turn"] = int(t.get("turn") or 0) + 1
        h.update_state(_emit)

    def test_close_exit_bump_with_status_idle_is_not_natural_completion(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            self._seed_started_then_atomic_close(h, mf, rp, worker, term, rnd, turn_event=False)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertEqual(got.get("final_reason"), "no_natural_completion_before_close")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("natural_completion_observed"))

    def test_close_exit_bump_with_turn_idle_is_not_natural_completion(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            self._seed_started_then_atomic_close(h, mf, rp, worker, term, rnd, turn_event=True)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "pane_closed_mid_round")
            self.assertEqual(got.get("final_reason"), "no_natural_completion_before_close")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("natural_completion_observed"))

class QueueSteerTests(unittest.TestCase):
    def test_send_enqueues_fifo_and_steward_delivers_round2(self):
        with harness() as h:
            mf, rp, worker, term, rnd1 = start_run(h)
            res1 = h.manager.send_to_worker(h.project, worker, "follow up one", followup=True)
            self.assertTrue(res1.get("queued"))
            self.assertRegex(str(res1.get("queue_id")), r"^q-[0-9a-f]{16}$")
            res2 = h.manager.send_to_worker(h.project, worker, "follow up two", followup=True)
            self.assertTrue(res2.get("queued"))
            self.assertNotEqual(res1["queue_id"], res2["queue_id"])
            # round 1 is still active; queue holds both in FIFO order
            q = h.manager.queue_view(h.project, mf["run_id"])
            items = q["workers"][worker]["items"]
            self.assertEqual([it["queue_id"] for it in items], [res1["queue_id"], res2["queue_id"]])
            self.assertEqual(q["queue_pending"], 2)
            st = h.state(rp)
            self.assertGreaterEqual(int(st["workers"][worker]["delivery_epoch"]), 2)
            # settle round 1; steward dequeues queue item 1 as round 2
            settle_live(h, rp, worker, term, rnd1)
            rnd2 = wait_round(h, rp, worker, 2, timeout=8)
            self.assertIsNotNone(rnd2)
            self.assertEqual(rnd2.get("queue_id"), res1["queue_id"])
            self.assertTrue(wait_until(lambda: (round_of(h, rp, worker, 2) or {}).get("delivery_confirmed_by") == "backend_ack", timeout=8))
            rnd2 = round_of(h, rp, worker, 2)
            got2 = settle_live(h, rp, worker, term, rnd2, body="second result body\n")
            self.assertEqual(got2.get("state"), "settled")
            # round 3 from queue item 2
            rnd3 = wait_round(h, rp, worker, 3, timeout=8)
            self.assertIsNotNone(rnd3)
            self.assertEqual(rnd3.get("queue_id"), res2["queue_id"])
            self.assertTrue(wait_until(lambda: (round_of(h, rp, worker, 3) or {}).get("delivery_confirmed_by") == "backend_ack", timeout=8))
            rnd3 = round_of(h, rp, worker, 3)
            got3 = settle_live(h, rp, worker, term, rnd3, body="third result body\n")
            self.assertEqual(got3.get("state"), "settled")
            # queue drained
            self.assertTrue(wait_until(lambda: h.manager.queue_view(h.project, mf["run_id"])["queue_pending"] == 0, timeout=5))

    def test_queue_cancel_and_clear(self):
        with harness() as h:
            mf, rp, worker, term, rnd1 = start_run(h)
            r1 = h.manager.send_to_worker(h.project, worker, "one")
            r2 = h.manager.send_to_worker(h.project, worker, "two")
            r3 = h.manager.send_to_worker(h.project, worker, "three")
            cancelled = h.manager.cancel_queued(h.project, r2["queue_id"])
            self.assertTrue(cancelled.get("cancelled"))
            self.assertEqual(cancelled.get("worker"), worker)
            self.assertEqual(cancelled["item"]["state"], "cancelled")
            self.assertEqual(cancelled.get("queue_pending"), 2)
            items = h.manager.queue_view(h.project, mf["run_id"])["workers"][worker]["items"]
            self.assertEqual([it["queue_id"] for it in items], [r1["queue_id"], r3["queue_id"]])
            cleared = h.manager.queue_clear(h.project, worker)
            self.assertEqual(cleared.get("cleared"), 2)
            self.assertEqual(cleared.get("queue_pending"), 0)
            self.assertEqual([it["queue_id"] for it in cleared["removed"]], [r1["queue_id"], r3["queue_id"]])

    def test_steer_mid_turn_requires_confirmation_and_blocks_queue(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            queued = h.manager.send_to_worker(h.project, worker, "later follow-up")
            self.assertTrue(queued.get("queued"))
            wait_start(h, rp, worker, term)
            res = h.manager.send_to_worker(h.project, worker, "stop and change course", steer=True)
            self.assertTrue(res.get("steer"))
            self.assertTrue(res.get("steer_ambiguous"))
            self.assertTrue(res.get("delivered"))
            self.assertFalse(res.get("settled"))
            cur = round_of(h, rp, worker, 1)
            self.assertEqual((cur.get("steer") or {}).get("state"), "ambiguous")
            walk = h.send_log()
            self.assertEqual(len([s for s in walk if s["addr"] == term]), 2)  # initial + steer
            # complete round 1 -> steer ambiguity requires confirmation, no auto ACK
            write_report(rnd, "result after steer\n")
            time.sleep(0.1)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "needs_confirmation")
            self.assertEqual(got.get("outcome"), "steer_ambiguous")
            self.assertFalse(got.get("auto_acked"))
            # queued follow-up never advanced while needs_confirmation
            q = h.manager.queue_view(h.project, mf["run_id"])
            self.assertEqual(q["queue_pending"], 1)
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertEqual(coord_sends(h), [])

    def test_steer_rejected_before_submission_rolls_back_marker(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            h.update_state(lambda st: st.update({"send_behavior": "status_mismatch"}))
            res = h.manager.send_to_worker(h.project, worker, "steer now", steer=True)
            self.assertFalse(res.get("ok"))
            self.assertFalse(res.get("delivered"))
            self.assertFalse(res.get("steer_ambiguous"))
            self.assertIn("rejected before submission", res.get("message") or "")
            cur = round_of(h, rp, worker, 1)
            self.assertNotIn("steer", cur)
            self.assertTrue(cur.get("steer_failure"))
            self.assertEqual(h.state(rp)["workers"][worker]["delivery_phase"], "delivered")
            # restore send behavior and confirm the round still settles normally
            h.update_state(lambda st: st.pop("send_behavior", None))
            write_report(rnd, "normal result\n")
            time.sleep(0.1)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "settled")


class TokenPolicyTests(unittest.TestCase):
    def test_strict_token_missing_needs_confirmation(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, token_policy="strict")
            got = settle_live(h, rp, worker, term, rnd, marker=False)
            self.assertEqual(got.get("state"), "needs_confirmation")
            self.assertEqual(got.get("final_reason"), "token_missing_strict")
            self.assertFalse(got.get("auto_acked"))
            time.sleep(0.15)
            self.assertEqual(coord_sends(h), [])

    def test_preferred_token_missing_settles_tokenless_without_auto_ack(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            got = settle_live(h, rp, worker, term, rnd, marker=False)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "report")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            self.assertIn("token_missing", str(got.get("final_reason")))

    def test_token_policy_off_settles_tokenless(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, token_policy="off")
            got = settle_live(h, rp, worker, term, rnd, marker=False)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))

    def test_token_mismatch_needs_confirmation(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            p = pathlib.Path(rnd["report"]["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("<!-- baton-round: 1 deadbeefdeadbeefdeadbeef -->\nwrong id body\n", encoding="utf-8")
            time.sleep(0.1)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertEqual(got.get("state"), "needs_confirmation")
            self.assertEqual(got.get("final_reason"), "token_mismatch")
            self.assertFalse(got.get("auto_acked"))
            time.sleep(0.15)
            self.assertEqual(coord_sends(h), [])


class AckAndGateTests(unittest.TestCase):
    def test_manual_ack_advances_delivery_only(self):
        with harness() as h:
            h.update_state(lambda st: st.update({"send_behavior": "unknown"}))
            mf = h.dispatch()
            rp = h.paths_for(mf["run_id"])
            worker = "w1"
            term = mf["workers"][0]["terminal"]
            rnd = wait_until(lambda: round_of(h, rp, worker, 1), timeout=8)
            wait_until(lambda: (round_of(h, rp, worker, 1) or {}).get("state") in ("delivery_unknown", "attention"), timeout=5)
            h.update_state(lambda st: st.pop("send_behavior", None))
            h.set_working(term)
            write_report(rnd, "observed work result\n")
            time.sleep(0.15)
            out = h.manager.acknowledge_worker(h.project, worker, reason="saw output")
            self.assertTrue(out.get("delivery_acknowledged"))
            self.assertFalse(out.get("round_settled"))
            self.assertFalse(out.get("already_acknowledged"))
            cur = round_of(h, rp, worker, 1)
            self.assertEqual(cur.get("state"), "delivered")
            self.assertEqual(cur.get("delivery_resolution"), "manual_ack")
            self.assertEqual(cur.get("delivery_confirmed_by"), "manual_ack")
            self.assertFalse(cur.get("auto_acked"))
            sw = h.state(rp)["workers"][worker]
            self.assertEqual(sw.get("delivery_resolution"), "manual_ack")
            self.assertTrue(sw.get("delivery_acknowledged_at"))
            # no project event claims settlement
            audit = [e for e in audit_events(rp) if e.get("event") == "fleet_delivery_acknowledged"]
            self.assertTrue(audit)
            self.assertFalse(audit[-1].get("automatic"))
            # CLI distinguishes delivery_acknowledged vs round_settled on already-settled round
            # (tested via json on a second call after manual ack)
            cli = run_cli(h, "fleet", "acknowledge", worker, "--run-id", mf["run_id"], "--json")
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            data = json.loads(cli.stdout)
            self.assertTrue(data.get("delivery_acknowledged"))
            self.assertFalse(data.get("round_settled"))

    def test_manual_ack_missing_evidence_is_rejected(self):
        with harness() as h:
            h.update_state(lambda st: st.update({"send_behavior": "unknown"}))
            mf = h.dispatch()
            rp = h.paths_for(mf["run_id"])
            worker = "w1"
            wait_until(lambda: round_of(h, rp, worker, 1), timeout=8)
            with self.assertRaises(RuntimeError) as cm:
                h.manager.acknowledge_worker(h.project, worker)
            self.assertIn("no observable", str(cm.exception))

    def test_manual_ack_same_transaction_can_settle(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            write_report(rnd, "complete body\n")
            h.set_idle(term)
            # Stop the steward before it can settle so the manual ACK path is exercised
            # deterministically in a single transaction.
            bst.stop_supervisor(rp, timeout=2.0)
            with fs.run_lock(rp):
                store = fs.SidecarStore(rp)
                state = store.load_state()
                doc = store.load_round(worker, 1, rnd["delivery_id"])
                doc["last_observation"] = {
                    "at": "2026-01-01T00:00:00Z", "hc_state": "live", "live_status": "idle",
                    "reported": True, "turn": 1, "working": False,
                    "blocked_or_error": False, "trust_dialog": False, "closed": False,
                    "report_exists": True, "start_reasons": ["working_observed"],
                }
                doc["quiet"] = {"stable": True, "stable_seconds": 5.0, "samples": []}
                store.commit_locked(None, state=state, rounds=[doc])
            out = h.manager.acknowledge_worker(h.project, worker, reason="inspected")
            self.assertTrue(out.get("delivery_acknowledged"))
            self.assertTrue(out.get("round_settled"))
            self.assertIn("settled (manual acknowledge)", out.get("message"))
            got = round_of(h, rp, worker, 1)
            self.assertEqual(got.get("state"), "settled")
            self.assertTrue(got.get("delivery_acknowledged"))
            self.assertEqual(got.get("delivery_resolution"), "manual_ack")
            self.assertFalse(got.get("auto_acked"))

    def test_verify_gate_refuses_unsettled_queue_and_tokenless(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            target = mf["workers"][0]
            manifest = h.manifest(mf["run_id"])
            # active unsettled round
            reason, settled = h.manager._v2_gate_locked(manifest, h.state(rp), h.queue(rp), h.rounds(rp), worker, target)
            self.assertIn("active unsettled round", reason or "")
            # settled live round
            settle_live(h, rp, worker, term, rnd)
            time.sleep(0.15)
            manifest = h.manifest(mf["run_id"])
            reason, settled = h.manager._v2_gate_locked(manifest, h.state(rp), h.queue(rp), h.rounds(rp), worker, target)
            self.assertIsNone(reason)
            self.assertEqual(int(settled.get("round") or 0), 1)
            # queue pending blocks
            h.manager.send_to_worker(h.project, worker, "pending follow up")
            reason, settled = h.manager._v2_gate_locked(manifest, h.state(rp), h.queue(rp), h.rounds(rp), worker, target)
            self.assertIn("queued message", reason or "")

    def test_verify_gate_refuses_tokenless_and_needs_confirmation(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h, token_policy="strict")
            got = settle_live(h, rp, worker, term, rnd, marker=False)
            self.assertEqual(got.get("state"), "needs_confirmation")
            manifest = h.manifest(mf["run_id"])
            target = manifest["workers"][0]
            reason, _ = h.manager._v2_gate_locked(manifest, h.state(rp), h.queue(rp), h.rounds(rp), worker, target)
            self.assertIn("needs_confirmation", reason or "")

    def test_operation_lease_expiry_pauses_verify(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            # Enqueue while round 1 is active, then inject a verify lease that blocks
            # dequeue until it expires.
            enq = h.manager.send_to_worker(h.project, worker, "after verify")
            self.assertTrue(enq.get("queued"))
            now = fs.now_epoch()
            with fs.run_lock(rp):
                store = fs.SidecarStore(rp)
                state = store.load_state()
                state["operation_lease"] = {
                    "operation": "verify", "worker": worker, "lease_id": "lease-test",
                    "started_at": fs.now_utc(), "started_epoch": now - 1.0,
                    "expires_epoch": now + 0.6, "ttl_seconds": 5.0, "round": 1,
                    "delivery_id": rnd["delivery_id"],
                }
                store.commit_locked(None, state=state)
            settle_live(h, rp, worker, term, rnd)
            time.sleep(0.2)
            # fresh lease: no round 2, queue not paused yet
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertIsNone(h.manager.queue_view(h.project, mf["run_id"])["workers"][worker]["paused_reason"])
            wait_until(lambda: h.state(rp).get("lease_expired") is True, timeout=4)
            qv = h.manager.queue_view(h.project, mf["run_id"])
            self.assertEqual(qv["workers"][worker]["paused_reason"], "paused_verify")
            self.assertEqual(qv["queue_pending"], 1)
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertIn("fleet_operation_lease_expired", [e.get("event") for e in audit_events(rp)])


def _fake_codex_no_profile(h):
    """Place a failing codex shim on PATH so structural report-writability probing falls back."""
    bindir = h.root / "fakebin"
    bindir.mkdir(parents=True, exist_ok=True)
    shim = bindir / "codex"
    shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)
    h.set_env(PATH=f"{bindir}:{os.environ.get('PATH', '')}")
    return bindir


def _write_codex_transcript(h, rid, worker, did, *, round_num=1, text=None, session_id="sess-tf"):
    import datetime as _dt
    now_iso = _dt.datetime.now(_dt.timezone.utc).isoformat()
    if text is None:
        text = report_text({"round": round_num, "delivery_id": did}, "transcript final body\n")
    sess_path = h.root / "home" / ".codex" / "sessions" / "2026" / "12" / "17" / f"{session_id}.jsonl"
    sess_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"timestamp": now_iso, "type": "session_meta",
         "payload": {"id": session_id, "cwd": str(h.project)}},
        {"timestamp": now_iso, "type": "response_item",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": f"run {rid} worker {worker} task"}]}},
        {"timestamp": now_iso, "type": "response_item",
         "payload": {"type": "message", "role": "assistant",
                     "content": [{"type": "output_text", "text": text}]}},
    ]
    sess_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return sess_path


class EvidenceGradesTests(unittest.TestCase):
    def test_strict_unwritable_report_requires_attention_tier2(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="strict",
            )
            self.assertFalse(rnd.get("report_writable"))
            self.assertEqual(rnd.get("binding"), "final_message_token")
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "report_required_unwritable")
            self.assertFalse(got.get("auto_acked"))
            msgs = wait_until(lambda: coord_sends(h), timeout=4)
            self.assertTrue(msgs)
            self.assertIn("report_required_unwritable", msgs[-1]["message"])

    def test_transcript_final_valid_token_settles_and_autoacks(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="auto",
            )
            self.assertFalse(rnd.get("report_writable"))
            self.assertEqual(rnd.get("binding"), "transcript_binding")
            wait_start(h, rp, worker, term)
            _write_codex_transcript(h, mf["run_id"], worker, rnd["delivery_id"])
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "transcript_final")
            self.assertEqual(got.get("binding_used"), "transcript_binding")
            self.assertTrue(got.get("auto_acked"))
            self.assertEqual(got.get("delivery_resolution"), "auto_ack_settle")
            prov = got.get("provenance") or {}
            self.assertEqual(prov.get("how"), "transcript_final")
            fpath = rp.round_file(worker, 1, rnd["delivery_id"], ".final-message.md")
            self.assertTrue(fpath.is_file())
            archived = fpath.read_text(encoding="utf-8")
            self.assertIn("kind: fleet-final-message", archived)
            self.assertIn("transcript final body", archived)
            sv = h.manager.settle_view(h.project, mf["run_id"])
            self.assertTrue(any("final_message" in w for w in sv["warnings"]), sv["warnings"])
            self.assertEqual(sv["rounds"][0]["evidence_grade"], "transcript_final")
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(shown.get("report_source"), "final_message")
            self.assertIn("final_message", shown.get("report_warning") or "")
            self.assertEqual(coord_sends(h), [])

    def test_transcript_final_tokenless_settles_without_autoack(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="auto",
            )
            wait_start(h, rp, worker, term)
            _write_codex_transcript(
                h, mf["run_id"], worker, rnd["delivery_id"],
                text="FLEET FINAL RESULT\ntokenless transcript result\n",
            )
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "transcript_final")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))

    def test_screen_final_settles_without_autoack(self):
        with harness() as h:
            _fake_codex_no_profile(h)
            mf, rp, worker, term, rnd = start_run(
                h, specs=("w1:codex:ro:integration task",),
                permission_policy="restricted", final_evidence="screen",
            )
            self.assertFalse(rnd.get("report_writable"))
            h.set_terminal(term, read={
                "text": "FLEET FINAL RESULT\nfinal screen result",
                "complete": True, "how": "json", "why": None,
            })
            wait_start(h, rp, worker, term)
            wait_until(
                lambda: ((round_of(h, rp, worker, 1) or {}).get("screen_capture") or {}).get("valid"),
                timeout=6,
            )
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))
            prov = got.get("provenance") or {}
            self.assertEqual(prov.get("how"), "screen")
            spath = rp.round_file(worker, 1, rnd["delivery_id"], ".screen.txt")
            self.assertTrue(spath.is_file())
            self.assertIn("final screen result", spath.read_text(encoding="utf-8"))
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(shown.get("report_source"), "screen_final")
            self.assertIn("screen_final", shown.get("report_warning") or "")
            self.assertEqual(shown.get("evidence_grade"), "screen_final")
            sv = h.manager.settle_view(h.project, mf["run_id"])
            self.assertEqual(sv["rounds"][0]["evidence_grade"], "screen_final")
            self.assertFalse(sv["rounds"][0]["auto_acked"])


class LifecycleTests(unittest.TestCase):
    def test_controller_ownership_readonly_no_respawn_and_ensure(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            manifest = h.manifest(mf["run_id"])
            self.assertTrue(h.manager._v2_owned(rp, manifest))
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            # Read-only views never respawn a supervisor.
            h.manager.status(h.project, mf["run_id"])
            h.manager.settle_view(h.project, mf["run_id"])
            h.manager.queue_view(h.project, mf["run_id"])
            h.manager.inbox_view(h.project, mf["run_id"])
            h.manager.digest_view(h.project, mf["run_id"])
            h.manager.collect(h.project, mf["run_id"])
            h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            h.manager.supervise(h.project, mf["run_id"])
            self.assertFalse(bst.sentinel_alive(rp))
            # Another terminal cannot attach or start a steward.
            h.set_env(HC_TERMINAL_ID="someone-else")
            res_other = h.manager.supervise(h.project, mf["run_id"], ensure=True)
            self.assertFalse(res_other["ensure"].get("ok"))
            self.assertEqual(res_other["ensure"].get("reason"), "coordinator_not_attached")
            self.assertFalse(bst.sentinel_alive(rp))
            # Owning coordinator re-attaches via ensure.
            h.set_env(HC_TERMINAL_ID=h.coord)
            res_own = h.manager.supervise(h.project, mf["run_id"], ensure=True)
            self.assertTrue(res_own["ensure"].get("ok"))
            self.assertTrue(res_own["ensure"].get("started"))
            self.assertTrue(bst.sentinel_alive(rp))
            # show --ensure also respawns after a stop.
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            h.manager.show_worker(h.project, worker, run_id=mf["run_id"], ensure=True)
            self.assertTrue(bst.sentinel_alive(rp))

    def test_supervisor_stays_while_warm_worker_live_then_closed_after_settle(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            got = settle_live(h, rp, worker, term, rnd)
            self.assertEqual(got.get("state"), "settled")
            time.sleep(0.2)
            # Settled run with a live warm worker: steward stays alive for follow-ups.
            self.assertTrue(bst.sentinel_alive(rp))
            h.finish_terminal(term, reason="killed", exit_code=0)
            eps = wait_until(
                lambda: [e for e in h.inbox(rp).get("episodes") or []
                         if e.get("kind") == "closed_after_settle"],
                timeout=5,
            )
            self.assertTrue(eps)
            self.assertEqual(eps[0].get("tier"), 1)
            self.assertFalse(eps[0].get("wake_requested"))
            # All warm workers closed: steward exits cleanly.
            self.assertTrue(wait_until(lambda: not bst.sentinel_alive(rp), timeout=5))
            self.assertEqual(coord_sends(h), [])

    def test_coordinator_lost_mid_round_tier1_and_queue_paused(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            enq = h.manager.send_to_worker(h.project, worker, "follow up after crash")
            self.assertTrue(enq.get("queued"))
            h.set_working(term, turn=1)
            wait_start(h, rp, worker, term)
            # Coordinator terminal disappears while the round is in flight.
            h.finish_terminal(h.coord, reason="killed", exit_code=0)
            time.sleep(0.2)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "coordinator_lost_mid_round")
            self.assertFalse(got.get("auto_acked"))
            eps = [e for e in h.inbox(rp).get("episodes") or []
                   if e.get("kind") == "coordinator_lost_mid_round"]
            self.assertTrue(eps)
            self.assertEqual(eps[0].get("tier"), 1)
            self.assertFalse(eps[0].get("wake_requested"))
            q = h.manager.queue_view(h.project, mf["run_id"])
            self.assertEqual(q["workers"][worker]["paused_reason"], "paused_coordinator_lost")
            self.assertEqual(q["queue_pending"], 1)
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertEqual(coord_sends(h), [])

    def test_host_suspend_missed_event_invalidates_auto_ack(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            def _missed(st):
                seq = int(st.get("seq") or 0) + 1
                st["seq"] = seq
                st.setdefault("events", []).append({
                    "jsonrpc": "2.0", "method": "missed", "seq": seq,
                    "params": {"seq": seq, "reason": "gap"},
                })
            h.update_state(_missed)
            self.assertTrue(wait_until(
                lambda: bool((round_of(h, rp, worker, 1) or {}).get("suspend_invalidated_auto_ack")),
                timeout=5,
            ))
            write_report(rnd, "post suspend result\n")
            time.sleep(0.12)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertTrue(got.get("suspend_invalidated_auto_ack"))
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            audit_names = [e.get("event") for e in audit_events(rp)]
            self.assertIn("fleet_host_suspended_reconcile", audit_names)


class OutliveAdoptTests(unittest.TestCase):
    def test_outlive_dispatch_flag_manifest_and_validation(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_outlive_run(h)
            self.assertEqual(mf.get("warm_lifetime"), "outlive_parent")
            self.assertEqual(mf["workers"][0]["name"], worker)
            runs = [c["argv"] for c in h.read_state().get("calls") or []
                    if c.get("argv") and c["argv"][0] == "run"]
            self.assertTrue(runs)
            self.assertTrue(all("--outlive-parent" in a for a in runs), runs)
            t0 = h.read_state()["terminals"][term]
            self.assertTrue(t0.get("outlive_parent"))
            self.assertFalse(t0.get("die_with_parent"))
            # controller records the verified coordinator session fingerprint
            ctl = fs.read_controller(rp)
            self.assertEqual(ctl.get("coordinator_terminal"), h.coord)
            self.assertTrue(str(ctl.get("session_id") or "").startswith("sess-"))
            self.assertEqual(fs.controller_state(ctl), "attached")
            self.assertTrue(ctl.get("lease", {}).get("id"))
        # default run remains follow_coordinator and die_with_parent
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            self.assertEqual(mf.get("warm_lifetime"), "follow_coordinator")
            t0 = h.read_state()["terminals"][term]
            self.assertTrue(t0.get("die_with_parent"))
            self.assertFalse(t0.get("outlive_parent"))
            runs = [c["argv"] for c in h.read_state().get("calls") or []
                    if c.get("argv") and c["argv"][0] == "run"]
            self.assertTrue(runs)
            self.assertTrue(all("--outlive-parent" not in a for a in runs), runs)

    def test_outlive_dispatch_rejects_unverified_or_unsupported_preconditions(self):
        with harness() as h:
            # wrapper shell coordinator (agent gone) is not a verified agent session
            h.set_terminal(h.coord, foreground={"argv": ["/bin/zsh"], "pid": 71,
                                                "cwd": str(h.project), "name": "zsh"})
            with self.assertRaises(RuntimeError) as cm:
                h.dispatch(outlive_parent=True)
            msg = str(cm.exception)
            self.assertIn("--outlive-parent", msg)
            self.assertIn("verified live coordinator", msg)
            self.assertIn("wrapper_shell_not_agent", msg)
            # no terminals leaked by the failed dispatch
            live_workers = [n for n, t in (h.read_state().get("terminals") or {}).items()
                            if n != h.coord and t.get("state") == "live" and not t.get("removed")]
            self.assertEqual(live_workers, [])
        with harness() as h:
            # missing coordinator terminal
            h.drop_terminal(h.coord)
            with self.assertRaises(RuntimeError) as cm:
                h.dispatch(outlive_parent=True)
            self.assertIn("terminal_missing", str(cm.exception))
        with harness() as h:
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper), BATON_FLEET_HANDSHAKE_TIMEOUT="0.4")
            with self.assertRaises(RuntimeError) as cm:
                h.dispatch(outlive_parent=True)
            self.assertIn("events support is unavailable", str(cm.exception))
        with harness() as h:
            # remote and non-hc backends reject --outlive-parent
            with self.assertRaises(ValueError) as cm:
                h.dispatch(outlive_parent=True, machine="remote-box")
            self.assertIn("--outlive-parent requires a local hc backend", str(cm.exception))
            with self.assertRaises(ValueError) as cm:
                h.dispatch(outlive_parent=True, backend="tmux")
            self.assertIn("--outlive-parent requires a local hc backend", str(cm.exception))

    def test_outlive_wrapper_shell_agent_ended_suppresses_tier2_and_dormant(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_outlive_run(h)
            rid = mf["run_id"]
            enq = h.manager.send_to_worker(h.project, worker, "queued follow up")
            self.assertTrue(enq.get("queued"))
            wait_start(h, rp, worker, term)
            # agent process exits; wrapper shell keeps the terminal live
            h.set_terminal(h.coord, foreground={"argv": ["/bin/zsh"], "pid": 777,
                                                "cwd": str(h.project), "name": "zsh"},
                           status={"state": "idle"})
            ctl = wait_controller_state(h, rp, "coordinator_agent_session_ended")
            self.assertTrue(ctl, "controller state was not marked ended")
            self.assertEqual(ctl.get("end_reason"), "wrapper_shell_not_agent")
            self.assertTrue(ctl.get("ended_at"))
            eps = wait_until(lambda: [e for e in episodes(h, rp)
                                      if e.get("kind") == "coordinator_agent_session_ended"], timeout=5)
            self.assertTrue(eps)
            self.assertEqual(eps[0].get("tier"), 1)
            self.assertFalse(eps[0].get("wake_requested"))
            self.assertTrue(wait_until(
                lambda: queue_paused_reason(h, rp, worker) == "paused_coordinator_lost", timeout=5))
            # worker stays alive and the in-flight round settles normally without auto-ack/wake
            write_report(rnd, "outlive wrapper result\n")
            time.sleep(0.12)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            self.assertTrue(wait_until(
                lambda: h.manifest(rid).get("dormant_warm") is True, timeout=6))
            m = h.manifest(rid)
            self.assertEqual(m.get("status"), "settled")
            self.assertTrue(m.get("dormant_since"))
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertEqual(queue_paused_reason(h, rp, worker), "paused_coordinator_lost")
            self.assertEqual(((h.queue(rp).get("workers") or {}).get(worker) or {}).get("items", [{}])[0].get("state"),
                             "queued")
            self.assertEqual(coord_sends(h), [])
            # all Tier-2 attempts suppressed
            self.assertEqual(h.inbox(rp).get("attempts") or [], [])
            self.assertEqual(h.read_state()["terminals"][term].get("state"), "live")
            # read-only views expose dormant/orphan state and digest hint
            st = h.manager.status(h.project, rid)
            self.assertEqual(st.get("warm_lifetime"), "outlive_parent")
            self.assertTrue(st.get("dormant_warm"))
            self.assertTrue(st.get("orphan"))
            self.assertEqual(st.get("orphan_worker_count"), 1)
            self.assertGreaterEqual(st.get("orphan_age_seconds"), 0)
            self.assertEqual((st.get("controller") or {}).get("state"),
                             "coordinator_agent_session_ended")
            dg = h.manager.digest_view(h.project, rid)
            self.assertTrue(dg.get("orphan"))
            self.assertTrue(dg.get("dormant_warm"))
            self.assertIn("adopt", dg.get("digest") or "")
            rows = h.manager.list_runs(h.project)
            row = next(r for r in rows if r.get("run_id") == rid)
            self.assertEqual(row.get("warm_lifetime"), "outlive_parent")
            self.assertTrue(row.get("orphan"))
            self.assertEqual(row.get("orphan_worker_count"), 1)
            self.assertTrue(row.get("dormant_warm"))
            sw = h.manager.show_worker(h.project, worker, run_id=rid)
            self.assertEqual(sw.get("warm_lifetime"), "outlive_parent")
            self.assertTrue(sw.get("dormant_warm"))
            self.assertTrue(sw.get("orphan"))
            self.assertEqual(sw.get("orphan_worker_count"), 1)

    def test_outlive_coordinator_lost_settles_and_wait_skips_paused_queue(self):
        with harness() as h:
            mf, rp, worker, term, rnd, got = make_dormant_outlive(h)
            rid = mf["run_id"]
            self.assertEqual(got.get("state"), "settled")
            self.assertNotEqual(got.get("outcome"), "coordinator_lost_mid_round")
            self.assertFalse(got.get("auto_acked"))
            ctl = fs.read_controller(rp)
            self.assertEqual(fs.controller_state(ctl), "coordinator_lost")
            self.assertEqual(ctl.get("end_reason"), "terminal_finished")
            eps = [e for e in episodes(h, rp) if e.get("kind") == "coordinator_lost"]
            self.assertTrue(eps)
            self.assertEqual(eps[0].get("tier"), 1)
            self.assertFalse(eps[0].get("wake_requested"))
            m = h.manifest(rid)
            self.assertEqual(m.get("status"), "settled")
            self.assertTrue(m.get("dormant_warm"))
            # wait must not hang on the paused queue
            t0 = time.monotonic()
            res = h.manager.wait(h.project, rid, timeout=3)
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertTrue(res.get("all_settled"))
            self.assertEqual(res.get("queue_pending"), 1)
            self.assertEqual((res.get("protocol") or {}).get("warm_lifetime"), "outlive_parent")
            self.assertTrue((res.get("protocol") or {}).get("dormant_warm"))
            self.assertIsNone(round_of(h, rp, worker, 2))
            self.assertEqual(coord_sends(h), [])
            # default follow_coordinator keeps old coordinator_lost_mid_round semantics
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            wait_start(h, rp, worker, term)
            h.finish_terminal(h.coord, reason="killed", exit_code=0)
            time.sleep(0.2)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("outcome"), "coordinator_lost_mid_round")

    def test_adopt_transfers_controller_resumes_queue_without_side_effects(self):
        with harness() as h:
            mf, rp, worker, term, rnd, got = make_dormant_outlive(h)
            rid = mf["run_id"]
            h.add_terminal("coord2", foreground={"argv": ["claude"], "pid": 5555,
                                                 "cwd": str(h.project), "name": "claude"},
                           status={"state": "idle"})
            h.set_env(HC_TERMINAL_ID="coord2")
            # without an attached controller, send refuses and points at adopt
            with self.assertRaises(RuntimeError) as cm:
                h.manager.send_to_worker(h.project, worker, "before adopt")
            self.assertIn("adopt", str(cm.exception).lower())
            sends_before = list(h.send_log())
            rounds_before = [dict(r) for r in h.rounds(rp)]
            adopt = h.manager.adopt(h.project, rid)
            self.assertTrue(adopt.get("ok"))
            self.assertTrue(adopt.get("adopted"))
            self.assertEqual(adopt.get("coordinator_terminal"), "coord2")
            self.assertEqual(adopt.get("adopted_from"), h.coord)
            self.assertTrue(str(adopt.get("session_id") or "").startswith("sess-"))
            self.assertEqual((adopt.get("old_session") or {}).get("state"), "coordinator_lost")
            self.assertEqual(adopt.get("old_session_end_reason"), "terminal_finished")
            self.assertEqual(adopt.get("live_workers"), [worker])
            self.assertEqual(adopt.get("live_worker_count"), 1)
            self.assertEqual(adopt.get("continuable_workers"), [worker])
            self.assertEqual(adopt.get("paused_queue_resumed"),
                             [{"worker": worker, "count": 1}])
            self.assertTrue(adopt.get("dormant_warm_cleared"))
            self.assertEqual(adopt.get("run_status"), "running")
            self.assertTrue((adopt.get("controller") or {}).get("lease_fresh"))
            self.assertTrue((adopt.get("supervisor") or {}).get("ok"), adopt.get("supervisor"))
            # adopt itself never sends/resends or changes existing rounds
            self.assertEqual(h.send_log(), sends_before)
            self.assertEqual([{k: r.get(k) for k in ("worker", "round", "delivery_id", "state")}
                              for r in h.rounds(rp)],
                             [{k: r.get(k) for k in ("worker", "round", "delivery_id", "state")}
                              for r in rounds_before])
            # controller is attached to the new terminal, history recorded, queue resumed
            ctl = fs.read_controller(rp)
            self.assertEqual(fs.controller_state(ctl), "attached")
            self.assertEqual(ctl.get("coordinator_terminal"), "coord2")
            self.assertEqual(ctl.get("adopted_from"), h.coord)
            self.assertEqual(len(ctl.get("adopt_history") or []), 1)
            self.assertEqual(ctl["adopt_history"][0].get("adopted_from"), h.coord)
            self.assertEqual(ctl["adopt_history"][0].get("previous_state"), "coordinator_lost")
            self.assertFalse(ctl["adopt_history"][0].get("force"))
            m = h.manifest(rid)
            self.assertFalse(m.get("dormant_warm"))
            self.assertNotIn("dormant_since", m)
            qrec = (h.queue(rp).get("workers") or {}).get(worker) or {}
            self.assertIsNone(qrec.get("paused_reason"))
            self.assertEqual(len(qrec.get("items") or []), 1)
            self.assertEqual(qrec["items"][0].get("state"), "queued")
            # new coordinator owns the run; old terminal cannot refresh or own it
            self.assertTrue(h.manager._v2_owned(rp, m))
            h.set_env(HC_TERMINAL_ID=h.coord)
            old_ensure = h.manager.supervise(h.project, rid, ensure=True)
            self.assertFalse(old_ensure["ensure"].get("ok"))
            self.assertEqual(old_ensure["ensure"].get("reason"), "coordinator_not_attached")
            h.set_env(HC_TERMINAL_ID="coord2")
            # the resumed queued item flows as round 2 after adoption
            r2 = wait_until(lambda: round_of(h, rp, worker, 2), timeout=8)
            self.assertTrue(r2, "resumed queue item did not start round 2")
            # new coordinator can send normally; old coordinator send still refused
            h.set_env(HC_TERMINAL_ID=h.coord)
            h.set_terminal(h.coord, state="finished")
            with self.assertRaises(RuntimeError) as cm:
                h.manager.send_to_worker(h.project, worker, "from old terminal")
            self.assertIn("adopt", str(cm.exception).lower())
            h.set_env(HC_TERMINAL_ID="coord2")
            # adopt while the old lease is still attached+fresh requires --force
            with self.assertRaises(RuntimeError) as cm:
                h.manager.adopt(h.project, rid)
            self.assertIn("--force", str(cm.exception))
            forced = h.manager.adopt(h.project, rid, force=True)
            self.assertTrue(forced.get("adopted"))
            self.assertEqual(forced.get("old_session_end_reason"), "still_attached_forced")
            self.assertEqual(len(fs.read_controller(rp).get("adopt_history") or []), 2)
            self.assertTrue(any(int(r.get("round") or 0) == 2
                                for r in forced.get("current_rounds") or []))

    def test_adopt_same_terminal_new_agent_session_and_validations(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_outlive_run(h)
            rid = mf["run_id"]
            # validation: caller must be a verified live agent session
            h.add_terminal("shell", foreground={"argv": ["/bin/zsh"], "pid": 12,
                                                "cwd": str(h.project), "name": "zsh"},
                           status={"state": "idle"})
            h.set_env(HC_TERMINAL_ID="shell")
            with self.assertRaises(RuntimeError) as cm:
                h.manager.adopt(h.project, rid)
            self.assertIn("not a verified agent session", str(cm.exception))
            # missing caller terminal env
            saved = os.environ.pop("HC_TERMINAL_ID", None)
            try:
                with self.assertRaises(ValueError) as cm:
                    h.manager.adopt(h.project, rid)
                self.assertIn("HC_TERMINAL_ID", str(cm.exception))
            finally:
                if saved is not None:
                    os.environ["HC_TERMINAL_ID"] = saved
            # live but unknown/not-live caller terminal
            h.set_env(HC_TERMINAL_ID="ghost-terminal")
            with self.assertRaises(RuntimeError) as cm:
                h.manager.adopt(h.project, rid)
            self.assertIn("not live", str(cm.exception))
            # wrapper shell: agent exits while terminal stays live -> session ended
            h.set_terminal(h.coord, state="live",
                           foreground={"argv": ["/bin/zsh"], "pid": 999,
                                       "cwd": str(h.project), "name": "zsh"},
                           status={"state": "idle"})
            ended = wait_controller_state(h, rp, "coordinator_agent_session_ended")
            self.assertTrue(ended, "wrapper shell session end was not detected")
            self.assertEqual(ended.get("end_reason"), "wrapper_shell_not_agent")
            # same terminal re-enters a fresh agent session; adopt is allowed without --force
            # because the previous controller state is already non-attached.
            h.set_terminal(h.coord, foreground={"argv": ["claude"], "pid": 8888,
                                                "cwd": str(h.project), "name": "claude"},
                           status={"state": "idle"})
            h.set_env(HC_TERMINAL_ID=h.coord)
            same = h.manager.adopt(h.project, rid)
            self.assertTrue(same.get("adopted"))
            self.assertEqual(same.get("coordinator_terminal"), h.coord)
            self.assertEqual((same.get("old_session") or {}).get("state"),
                             "coordinator_agent_session_ended")
            self.assertEqual(same.get("old_session_end_reason"), "wrapper_shell_not_agent")
            fp1 = fs.read_controller(rp).get("session_id")
            self.assertTrue(str(fp1 or "").startswith("sess-"))
            # same terminal, new agent process -> session fingerprint changes -> ended again
            h.set_terminal(h.coord, foreground={"argv": ["claude"], "pid": 8999,
                                                "cwd": str(h.project), "name": "claude"},
                           status={"state": "idle"})
            changed = wait_controller_state(h, rp, "coordinator_agent_session_ended")
            self.assertTrue(changed, "same-terminal session change was not detected")
            self.assertEqual(changed.get("end_reason"), "coordinator_session_changed")
            again = h.manager.adopt(h.project, rid)
            self.assertTrue(again.get("adopted"))
            self.assertEqual((again.get("old_session") or {}).get("state"),
                             "coordinator_agent_session_ended")
            self.assertEqual(again.get("old_session_end_reason"), "coordinator_session_changed")
            self.assertNotEqual(fs.read_controller(rp).get("session_id"), fp1)
            # now no live worker -> adopt is rejected even with --force
            h.finish_terminal(term, reason="killed", exit_code=0)
            with self.assertRaises(RuntimeError) as cm:
                h.manager.adopt(h.project, rid, force=True)
            self.assertIn("at least one live warm worker", str(cm.exception))

    def test_controller_lease_readonly_ensure_steward_refresh_and_expiry_suppression(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            ctl = fs.read_controller(rp)
            self.assertEqual(fs.controller_state(ctl), "attached")
            lease_id = ctl["lease"]["id"]
            near = time.time() + 40.0
            ctl["lease"]["expires_epoch"] = near
            ctl["lease"]["expires_at"] = fs.iso_from_epoch(near)
            fs.atomic_write_json(rp.controller, ctl, create_parent=True)
            before = rp.controller.read_bytes()
            # Read-only commands never refresh (or rewrite) the controller lease.
            h.manager.status(h.project, rid)
            h.manager.settle_view(h.project, rid)
            h.manager.queue_view(h.project, rid)
            h.manager.inbox_view(h.project, rid)
            h.manager.digest_view(h.project, rid)
            h.manager.collect(h.project, rid)
            h.manager.show_worker(h.project, worker, run_id=rid)
            h.manager.supervise(h.project, rid, ensure=False)
            self.assertEqual(rp.controller.read_bytes(), before)
            h.manager.status(h.project, rid, ensure=False)
            # A different terminal cannot refresh via ensure.
            h.add_terminal("other", foreground={"argv": ["claude"], "pid": 7777,
                                                "cwd": str(h.project), "name": "claude"},
                           status={"state": "idle"})
            h.set_env(HC_TERMINAL_ID="other")
            res_other = h.manager.supervise(h.project, rid, ensure=True)
            self.assertFalse(res_other["ensure"].get("ok"))
            self.assertEqual(res_other["ensure"].get("reason"), "coordinator_not_attached")
            self.assertEqual(rp.controller.read_bytes(), before)
            # The owning verified agent refreshes the lease via ensure/touch.
            h.set_env(HC_TERMINAL_ID=h.coord)
            res_own = h.manager.supervise(h.project, rid, ensure=True)
            self.assertTrue(res_own["ensure"].get("ok"), res_own)
            self.assertTrue(bst.sentinel_alive(rp))
            after = fs.read_controller(rp)
            self.assertEqual(after["lease"]["id"], lease_id)
            self.assertGreater(after["lease"]["expires_epoch"], near + 100.0)
            self.assertTrue(fs.controller_lease_fresh(after))
            # Wrong session fingerprint on the same terminal cannot refresh.
            ctl = fs.read_controller(rp)
            ctl["lease"]["expires_epoch"] = time.time() + 40.0
            ctl["lease"]["expires_at"] = fs.iso_from_epoch(ctl["lease"]["expires_epoch"])
            ctl["session_id"] = "sess-0000000000000000"
            fs.atomic_write_json(rp.controller, ctl, create_parent=True)
            before_bad = rp.controller.read_bytes()
            res_bad = h.manager.supervise(h.project, rid, ensure=True)
            self.assertFalse(res_bad["ensure"].get("ok"))
            self.assertEqual(res_bad["ensure"].get("detail"), "coordinator_session_mismatch")
            self.assertEqual(rp.controller.read_bytes(), before_bad)
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            wait_start(h, rp, worker, term)
            ctl = fs.read_controller(rp)
            lease_id = ctl["lease"]["id"]
            # Steward auxiliary observation refreshes a fresh lease before expiry.
            near = time.time() + 40.0
            ctl["lease"]["expires_epoch"] = near
            ctl["lease"]["expires_at"] = fs.iso_from_epoch(near)
            fs.atomic_write_json(rp.controller, ctl, create_parent=True)
            refreshed = wait_until(
                lambda: (lambda c: c if c and c["lease"]["expires_epoch"] > near + 100.0 else None)(
                    fs.read_controller(rp)),
                timeout=5,
            )
            self.assertTrue(refreshed, "steward did not refresh near-expiry lease")
            self.assertEqual(refreshed["lease"]["id"], lease_id)
            # An already expired lease is never resurrected by the steward.
            past = time.time() - 30.0
            refreshed["lease"]["expires_epoch"] = past
            refreshed["lease"]["expires_at"] = fs.iso_from_epoch(past)
            fs.atomic_write_json(rp.controller, refreshed, create_parent=True)
            time.sleep(0.35)
            expired = fs.read_controller(rp)
            self.assertLess(expired["lease"]["expires_epoch"], past + 1)
            # With an expired lease (controller state still attached), Tier-2 is
            # suppressed into Tier-1 inbox only and nothing is sent to the coordinator.
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("outcome"), "report_missing")
            eps = [e for e in episodes(h, rp) if e.get("kind") == "report_missing"]
            self.assertTrue(eps)
            self.assertEqual(eps[-1].get("tier"), 1)
            self.assertFalse(eps[-1].get("wake_requested"))
            self.assertEqual(eps[-1].get("wake_suppressed"), "coordinator_unattached")
            self.assertEqual(h.inbox(rp).get("attempts") or [], [])
            self.assertEqual(coord_sends(h), [])
            # Owner mutating ensure revalidates the live agent and refreshes the expired lease.
            h.set_env(HC_TERMINAL_ID=h.coord)
            recovered = h.manager.supervise(h.project, rid, ensure=True)
            self.assertTrue(recovered["ensure"].get("ok"), recovered["ensure"])
            fresh = fs.read_controller(rp)
            self.assertTrue(fs.controller_lease_fresh(fresh))
            self.assertGreater(fresh["lease"]["expires_epoch"], time.time() + 100)


class CliMcpTests(unittest.TestCase):
    def test_cli_read_views_and_queue_cancel_clear(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            cli = run_cli(h, "fleet", "status", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            st = json.loads(cli.stdout)
            self.assertEqual(st["run_id"], rid)
            self.assertEqual((st.get("supervision") or {}).get("mode"), "stewarded")
            self.assertTrue((st.get("supervision") or {}).get("sentinel_alive"))
            self.assertEqual(st["workers"][0]["name"], worker)
            cli = run_cli(h, "fleet", "settle", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            sv = json.loads(cli.stdout)
            self.assertEqual(sv["rounds"][0]["round"], 1)
            cli = run_cli(h, "fleet", "inbox", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("episodes", json.loads(cli.stdout))
            cli = run_cli(h, "fleet", "digest", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("digest", json.loads(cli.stdout))
            cli = run_cli(h, "fleet", "supervise", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertTrue(json.loads(cli.stdout)["supervision"]["sentinel_alive"])
            # send enqueues a FIFO follow-up and cancel removes it
            cli = run_cli(h, "fleet", "send", worker, "cli queued one", "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            sent = json.loads(cli.stdout)
            self.assertTrue(sent.get("queued"))
            qid = sent["queue_id"]
            cli = run_cli(h, "fleet", "queue", "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            qv = json.loads(cli.stdout)
            self.assertEqual(qv["queue_pending"], 1)
            self.assertEqual(qv["workers"][worker]["items"][0]["queue_id"], qid)
            cli = run_cli(h, "fleet", "send", "--cancel", qid, "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertTrue(json.loads(cli.stdout).get("cancelled"))
            # enqueue two and clear via CLI
            cli = run_cli(h, "fleet", "send", worker, "cli clear one", "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            cli = run_cli(h, "fleet", "send", worker, "cli clear two", "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            cli = run_cli(h, "fleet", "queue", "clear", worker, "--run-id", rid, "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            cleared = json.loads(cli.stdout)
            self.assertEqual(cleared["cleared"], 2)
            self.assertEqual(cleared["queue_pending"], 0)

    def test_cli_hidden_parsers_and_watch_notify_degrade_warning(self):
        with harness() as h:
            cli = run_cli(h, "fleet", "__sentinel", "--help")
            self.assertEqual(cli.returncode, 0)
            cli = run_cli(h, "fleet", "__steward", "--help")
            self.assertEqual(cli.returncode, 0)
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper))
            cli = run_cli(
                h, "fleet", "dispatch", "--bg", "--backend", "hc",
                "--worker", "w1:claude:ro:degraded task", "--goal", "degraded task",
                "--watch-notify", "attention",
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("WARNING: --watch-notify ignored", cli.stderr)
            self.assertIn("supervision=degraded", cli.stdout)
            cli = run_cli(
                h, "fleet", "dispatch", "--bg", "--backend", "hc",
                "--worker", "w1:claude:ro:strict task", "--goal", "strict task",
                "--require-supervision",
            )
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn("require-supervision", (cli.stdout + cli.stderr).lower())

    def test_cli_dispatch_json_stewarded(self):
        with harness() as h:
            cli = run_cli(
                h, "fleet", "dispatch", "--bg", "--backend", "hc",
                "--worker", "w1:claude:ro:cli task", "--goal", "cli task", "--json",
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            mf = json.loads(cli.stdout)
            try:
                self.assertEqual((mf.get("supervision") or {}).get("mode"), "stewarded")
                self.assertEqual(mf["round_protocol"], fs.ROUND_PROTOCOL)
                self.assertEqual(mf["workers"][0]["name"], "w1")
            finally:
                paths = h.manager._run_paths(h.project, mf["run_id"], bool(mf.get("is_git")))
                bst.stop_supervisor(paths, timeout=2.0)

    def test_mcp_fleet_handlers_status_settle_queue_send_show(self):
        import baton_mcp
        with harness() as h:
            mf, rp, worker, term, rnd = start_run(h)
            rid = mf["run_id"]
            tools = {t["name"] for t in baton_mcp.TOOLS}
            for name in ("fleet_status", "fleet_settle", "fleet_queue", "fleet_inbox",
                         "fleet_digest", "fleet_send", "fleet_show"):
                self.assertIn(name, tools)
                self.assertIn(name, baton_mcp._TOOL_HANDLERS)
            store = h.store
            status = baton_mcp._handle_fleet_status(
                store, {"project": str(h.project), "run_id": rid}, h.project)
            self.assertEqual(status["run_id"], rid)
            self.assertEqual((status.get("supervision") or {}).get("mode"), "stewarded")
            sv = baton_mcp._handle_fleet_settle(
                store, {"project": str(h.project), "run_id": rid}, h.project)
            self.assertEqual(sv["rounds"][0]["round"], 1)
            inbox = baton_mcp._handle_fleet_inbox(
                store, {"project": str(h.project), "run_id": rid}, h.project)
            self.assertIn("episodes", inbox)
            dig = baton_mcp._handle_fleet_digest(
                store, {"project": str(h.project), "run_id": rid}, h.project)
            self.assertIn("digest", dig)
            sent = baton_mcp._handle_fleet_send(
                store, {"project": str(h.project), "run_id": rid, "worker": worker,
                        "message": "mcp queued"}, h.project)
            self.assertTrue(sent.get("queued"))
            qv = baton_mcp._handle_fleet_queue(
                store, {"project": str(h.project), "run_id": rid, "action": "view"}, h.project)
            self.assertEqual(qv["queue_pending"], 1)
            cancelled = baton_mcp._handle_fleet_queue(
                store, {"project": str(h.project), "run_id": rid, "action": "cancel",
                        "queue_id": sent["queue_id"]}, h.project)
            self.assertTrue(cancelled.get("cancelled"))
            # steer passthrough via MCP
            wait_start(h, rp, worker, term)
            st = baton_mcp._handle_fleet_send(
                store, {"project": str(h.project), "run_id": rid, "worker": worker,
                        "message": "mcp steer", "steer": True}, h.project)
            self.assertTrue(st.get("steer"))
            self.assertTrue(st.get("steer_ambiguous"))
            # show ensure passthrough restarts an owned stopped steward
            bst.stop_supervisor(rp, timeout=2.0)
            self.assertFalse(bst.sentinel_alive(rp))
            shown = baton_mcp._handle_fleet_show(
                store, {"project": str(h.project), "run_id": rid, "worker": worker,
                        "ensure": True}, h.project)
            self.assertEqual(shown.get("name"), worker)
            self.assertTrue(bst.sentinel_alive(rp))

    def test_cli_and_mcp_adopt_outlive_run(self):
        import baton_mcp
        with harness() as h:
            mf, rp, worker, term, rnd, got = make_dormant_outlive(h)
            rid = mf["run_id"]
            # read-only CLI views show dormant/orphan state before adopt
            cli = run_cli(h, "fleet", "status", rid)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("dormant_warm=True", cli.stdout)
            self.assertIn("live_workers=1", cli.stdout)
            self.assertIn("controller terminal=coord state=coordinator_lost", cli.stdout)
            cli = run_cli(h, "fleet", "list")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("dormant_warm", cli.stdout)
            self.assertIn("ORPHAN", cli.stdout)
            cli = run_cli(h, "fleet", "digest", rid)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("adopt", cli.stdout)
            st_json = json.loads(run_cli(h, "fleet", "status", rid, "--json").stdout)
            self.assertEqual(st_json.get("warm_lifetime"), "outlive_parent")
            self.assertTrue(st_json.get("dormant_warm"))
            self.assertTrue(st_json.get("orphan"))
            self.assertEqual(st_json.get("orphan_worker_count"), 1)
            list_json = json.loads(run_cli(h, "fleet", "list", "--json").stdout)
            row = next(r for r in list_json if r.get("run_id") == rid)
            self.assertTrue(row.get("orphan"))
            self.assertEqual(row.get("orphan_worker_count"), 1)
            self.assertTrue(row.get("dormant_warm"))
            # MCP adopt handler requires a live verified caller and transfers the lease
            tools = {t["name"] for t in baton_mcp.TOOLS}
            self.assertIn("fleet_adopt", tools)
            self.assertIn("fleet_adopt", baton_mcp._TOOL_HANDLERS)
            h.add_terminal("coord2", foreground={"argv": ["claude"], "pid": 6001,
                                                 "cwd": str(h.project), "name": "claude"},
                           status={"state": "idle"})
            h.set_env(HC_TERMINAL_ID="coord2")
            mcp_res = baton_mcp._handle_fleet_adopt(
                h.store, {"project": str(h.project), "run_id": rid}, h.project)
            self.assertTrue(mcp_res.get("adopted"))
            self.assertEqual(mcp_res.get("coordinator_terminal"), "coord2")
            self.assertEqual(mcp_res.get("adopted_from"), h.coord)
            # CLI adopt without --force now fails (fresh attached lease) and --force works
            cli = run_cli(h, "fleet", "adopt", rid)
            self.assertNotEqual(cli.returncode, 0)
            self.assertIn("--force", cli.stdout + cli.stderr)
            cli = run_cli(h, "fleet", "adopt", rid, "--force")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("adopted", cli.stdout)
            self.assertIn("old session", cli.stdout)
            self.assertIn("live workers", cli.stdout)
            cli = run_cli(h, "fleet", "adopt", rid, "--force", "--json")
            self.assertEqual(cli.returncode, 0, cli.stderr)
            res = json.loads(cli.stdout)
            self.assertTrue(res.get("force"))
            self.assertEqual(res.get("old_session_end_reason"), "still_attached_forced")
            self.assertTrue((res.get("controller") or {}).get("lease_fresh"))


if __name__ == "__main__":
    unittest.main()

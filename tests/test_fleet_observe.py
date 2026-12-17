"""Unit tests for the local poll observation adapter (Phase 2 P2-A)."""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet_observe as observe  # noqa: E402

READY_SCREEN = "\n  result output\n❯ "
WORKING_SCREEN = "Reading files...\nApplying patch to app.py"
TRUST_SCREEN = "Do you trust the files in this folder?\n❯ 1. No, exit\n  2. Yes, proceed"
BLOCKED_SCREEN = "Do you want to proceed?\n1. Allow once\n2. Deny"


class FakePollBackend:
    def __init__(
        self,
        *,
        name="pty",
        state="live",
        code=None,
        screen="",
        send_result=None,
        send_exc=None,
        read_exc=None,
        status_exc=None,
        inspect_info=None,
    ):
        self.name = name
        self.state = state
        self.code = code
        self.screen = screen
        self.send_result = send_result
        self.send_exc = send_exc
        self.read_exc = read_exc
        self.status_exc = status_exc
        self.inspect_info = inspect_info
        self.send_calls = []
        self.read_calls = []
        self.status_calls = []

    def _state(self):
        self.status_calls.append(True)
        if self.status_exc:
            raise self.status_exc
        return self.state, self.code

    def _pane_status(self, worker):
        return self._state()

    def _proc_status(self, worker):
        st, code = self._state()
        return st, code, {}

    def inspect_worker(self, worker):
        self.status_calls.append(True)
        if self.status_exc:
            raise self.status_exc
        if self.inspect_info is not None:
            return dict(self.inspect_info)
        return {"state": self.state, "exit_code": self.code}

    def read_screen(self, worker, lines=30):
        self.read_calls.append(lines)
        if self.read_exc:
            raise self.read_exc
        return self.screen

    def send_message(self, worker, message, *, wait_turn=False, timeout=180):
        self.send_calls.append({"message": message, "wait_turn": wait_turn, "timeout": timeout, "worker": dict(worker)})
        if self.send_exc:
            raise self.send_exc
        return self.send_result


def osc_bytes(*states: str) -> bytes:
    out = bytearray()
    for st in states:
        out.extend(f"\x1b]7501;state={st}:app=pi\x1b\\".encode("utf-8"))
    return bytes(out)


class ObserveTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-poll-unit-")
        self.dir = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)
        self.done = self.dir / "w1.done.json"
        self.log = self.dir / "w1.log"

    def worker(self, **extra):
        w = {
            "name": "w1",
            "terminal": "w1-term",
            "backend": "pty",
            "log_path": str(self.log),
            "done_path": str(self.done),
        }
        w.update(extra)
        return w

    def write_done(self, payload, *, mtime_ns=None):
        self.done.write_text(json.dumps(payload), encoding="utf-8")
        if mtime_ns is not None:
            os.utime(self.done, ns=(mtime_ns, mtime_ns))
        return self.done.stat().st_mtime_ns

    def write_log(self, data):
        self.log.write_bytes(data)
        return self.log


class BaselineAndDoneSentinelTests(ObserveTestBase):
    def test_poll_baseline_snapshots_existing_files_and_absent_files(self):
        base = observe.poll_baseline(self.worker())
        self.assertEqual(base, {"done_mtime_ns": None, "log_size": 0})
        self.assertIn("done_mtime_ns", base)
        # Write both files; baseline must record exact mtime and size.
        mtime_ns = self.write_done({"status": "done"})
        self.log.write_text("hello\n", encoding="utf-8")
        base = observe.poll_baseline(self.worker())
        self.assertEqual(base["done_mtime_ns"], mtime_ns)
        self.assertEqual(base["log_size"], 6)
        # Directories are not accepted as sentinel/log files.
        self.assertEqual(observe.poll_baseline(self.worker(done_path=str(self.dir), log_path=str(self.dir))),
                         {"done_mtime_ns": None, "log_size": 0})

    def test_fresh_done_sentinel_takes_precedence_over_osc_and_screen(self):
        self.write_done({"status": "done", "summary": "ok"}, mtime_ns=time.time_ns() + 2_000_000_000)
        self.write_log(osc_bytes("working"))
        backend = FakePollBackend(screen=READY_SCREEN)
        probe = observe.probe_worker(backend, self.worker(), baseline={"done_mtime_ns": None, "log_size": 0})
        self.assertEqual(probe["observation_source"], "done_sentinel")
        self.assertTrue(probe["reported"])
        self.assertEqual(probe["live_status"], "done")
        self.assertEqual(probe["done_status"], "done")
        self.assertFalse(probe["working"])
        self.assertFalse(probe["blocked_or_error"])
        self.assertTrue(probe["prompt_ready"])
        self.assertTrue(observe._is_idle_ready(probe))

    def test_done_sentinel_blocked_or_error_is_blocking(self):
        for status in ("blocked", "error"):
            with self.subTest(status=status):
                self.write_done({"status": status}, mtime_ns=time.time_ns() + 2_000_000_000)
                probe = observe.probe_worker(
                    FakePollBackend(screen=READY_SCREEN),
                    self.worker(),
                    baseline={"done_mtime_ns": None},
                )
                self.assertEqual(probe["done_status"], status)
                self.assertTrue(probe["blocked_or_error"])
                self.assertEqual(probe["live_status"], status)
                self.assertFalse(observe._is_idle_ready(probe))

    def test_stale_done_sentinel_is_suppressed_by_baseline(self):
        mtime_ns = self.write_done({"status": "done"}, mtime_ns=time.time_ns() + 2_000_000_000)
        backend = FakePollBackend(screen=READY_SCREEN)
        probe = observe.probe_worker(
            backend,
            self.worker(),
            baseline={"done_mtime_ns": mtime_ns, "log_size": 0},
        )
        self.assertIsNone(probe["done_info"])
        self.assertEqual(probe["observation_source"], "screen")
        self.assertEqual(probe["live_status"], "idle")
        self.assertFalse(probe["reported"])

    def test_done_sentinel_freshness_key_presence_and_boot_fallback(self):
        mtime_ns = self.write_done({"status": "done"}, mtime_ns=time.time_ns() - 1_000_000_000)
        w = self.worker(boot_done_mtime_ns=mtime_ns + 1_000_000_000)
        # Explicit baseline key None means "no sentinel at reservation" -> fresh.
        p1 = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), w,
                                  baseline={"done_mtime_ns": None})
        self.assertEqual(p1["observation_source"], "done_sentinel")
        # Baseline without the key falls back to boot_done_mtime_ns (stale).
        p2 = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), w, baseline={})
        self.assertEqual(p2["observation_source"], "screen")
        # No baseline also falls back to boot_done_mtime_ns.
        p3 = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), w)
        self.assertEqual(p3["observation_source"], "screen")

    def test_last_delivery_unknown_suppresses_done_sentinel(self):
        self.write_done({"status": "done"}, mtime_ns=time.time_ns() + 2_000_000_000)
        w = self.worker(last_delivery_unknown=True)
        probe = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), w,
                                     baseline={"done_mtime_ns": None})
        self.assertIsNone(probe["done_info"])
        self.assertEqual(probe["observation_source"], "screen")

    def test_invalid_done_sentinel_payload_is_ignored(self):
        for payload in ({"status": "running"}, {"status": ""}, ["done"], {"no": "status"}):
            self.write_done(payload, mtime_ns=time.time_ns() + 2_000_000_000)
            probe = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), self.worker(),
                                         baseline={"done_mtime_ns": None})
            self.assertIsNone(probe["done_info"], payload)
            self.assertEqual(probe["observation_source"], "screen")
        self.done.write_text("not json", encoding="utf-8")
        os.utime(self.done, ns=(time.time_ns() + 2_000_000_000,) * 2)
        probe = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), self.worker(),
                                     baseline={"done_mtime_ns": None})
        self.assertIsNone(probe["done_info"])

    def test_done_sentinel_prompt_gate_without_osc(self):
        self.write_done({"status": "done"}, mtime_ns=time.time_ns() + 2_000_000_000)
        w = self.worker()
        base = {"done_mtime_ns": None}
        ready = observe.probe_worker(FakePollBackend(screen=READY_SCREEN), w, baseline=base)
        self.assertTrue(observe._is_idle_ready(ready))
        no_prompt = observe.probe_worker(FakePollBackend(screen="still finishing output"), w, baseline=base)
        self.assertFalse(no_prompt["prompt_ready"])
        self.assertFalse(observe._is_idle_ready(no_prompt))

    def test_done_sentinel_prompt_gate_fails_closed_on_empty_or_unreadable_screen(self):
        self.write_done({"status": "done"}, mtime_ns=time.time_ns() + 2_000_000_000)
        w = self.worker()
        base = {"done_mtime_ns": None}
        empty = observe.probe_worker(FakePollBackend(screen=""), w, baseline=base)
        self.assertEqual(empty["done_status"], "done")
        self.assertFalse(empty["prompt_ready"])
        self.assertFalse(observe._is_idle_ready(empty))
        unreadable = observe.probe_worker(
            FakePollBackend(read_exc=RuntimeError("capture failed")), w, baseline=base
        )
        self.assertEqual(unreadable["done_status"], "done")
        self.assertFalse(unreadable["prompt_ready"])
        self.assertFalse(observe._is_idle_ready(unreadable))


class OscAndScreenTests(ObserveTestBase):
    def test_osc_precedence_and_states(self):
        base = {"done_mtime_ns": None}
        w = self.worker()
        cases = [
            (("idle",), "idle", False, False, True, True),
            (("working",), "working", True, False, False, False),
            (("blocked",), "blocked", False, True, False, False),
            (("error",), "error", False, True, False, False),
            (("done",), "done", False, False, True, True),
        ]
        for states, live_status, working, blocked, prompt_ready, idle_ready in cases:
            with self.subTest(states=states):
                self.write_log(osc_bytes(*states) + b"\n" + b"x" * len(states))
                probe = observe.probe_worker(FakePollBackend(screen=WORKING_SCREEN), w, baseline=base)
                self.assertEqual(probe["observation_source"], "osc7501")
                self.assertTrue(probe["reported"])
                self.assertTrue(probe["osc_reported"])
                self.assertEqual(probe["live_status"], live_status)
                self.assertEqual(probe["working"], working)
                self.assertEqual(probe["blocked_or_error"], blocked)
                self.assertEqual(probe["prompt_ready"], prompt_ready)
                self.assertEqual(observe._is_idle_ready(probe), idle_ready)

    def test_osc_turn_is_reported_and_grows(self):
        w = self.worker()
        self.write_log(osc_bytes("working"))
        p1 = observe.probe_worker(FakePollBackend(screen=""), w)
        self.assertEqual(p1["turn"], 0)
        self.write_log(osc_bytes("working", "idle"))
        p2 = observe.probe_worker(FakePollBackend(screen=""), w)
        self.assertEqual(p2["turn"], 1)
        self.assertEqual(p2["osc"]["turn"], 1)
        self.assertEqual(p2["osc_state"], "idle")

    def test_osc_working_is_suppressed_by_trust_dialog(self):
        self.write_log(osc_bytes("working"))
        probe = observe.probe_worker(FakePollBackend(screen=TRUST_SCREEN), self.worker())
        self.assertTrue(probe["trust_dialog"])
        self.assertTrue(probe["blocked_or_error"])
        self.assertFalse(probe["working"])
        self.assertFalse(probe["prompt_ready"])
        self.assertFalse(observe._is_idle_ready(probe))

    def test_non_osc_screen_states(self):
        w = self.worker()
        cases = [
            (READY_SCREEN, "idle", False, False, True, True, False),
            (WORKING_SCREEN, "working", True, False, False, False, False),
            ("", "unknown", False, False, False, False, False),
            ("   \n", "unknown", False, False, False, False, False),
            (TRUST_SCREEN, "blocked", False, True, False, False, True),
            (BLOCKED_SCREEN, "blocked", False, True, False, False, True),
        ]
        for screen, live_status, working, blocked, prompt_ready, idle_ready, trust in cases:
            with self.subTest(screen=screen[:20]):
                probe = observe.probe_worker(FakePollBackend(screen=screen), w)
                self.assertEqual(probe["observation_source"], "screen")
                self.assertFalse(probe["reported"])
                self.assertEqual(probe["live_status"], live_status)
                self.assertEqual(probe["working"], working)
                self.assertEqual(probe["blocked_or_error"], blocked)
                self.assertEqual(probe["prompt_ready"], prompt_ready)
                self.assertEqual(observe._is_idle_ready(probe), idle_ready)
                self.assertEqual(probe["trust_dialog"], trust)


class ProbeErrorAndExitTests(ObserveTestBase):
    def test_probe_error_on_status_exception_and_unknown_state(self):
        w = self.worker()
        p1 = observe.probe_worker(FakePollBackend(status_exc=RuntimeError("tmux gone")), w)
        self.assertTrue(p1["probe_error"])
        self.assertEqual(p1["observation_source"], "probe_error")
        self.assertEqual(p1["state"], "unknown")
        self.assertEqual(p1["live_status"], "unknown")
        self.assertIsNone(p1["reported"])
        self.assertFalse(p1["prompt_ready"])
        self.assertFalse(observe._is_idle_ready(p1))
        self.assertIn("tmux gone", p1["probe_error_detail"])

        p2 = observe.probe_worker(FakePollBackend(state="unknown"), w)
        self.assertTrue(p2["probe_error"])
        self.assertEqual(p2["observation_source"], "probe_error")
        self.assertIsNone(p2["reported"])

    def test_screen_read_error_keeps_probe_live_and_records_error(self):
        w = self.worker()
        self.write_log(osc_bytes("idle"))
        probe = observe.probe_worker(FakePollBackend(read_exc=RuntimeError("capture failed")), w)
        self.assertEqual(probe["state"], "live")
        self.assertFalse(probe["probe_error"])
        self.assertEqual(probe["screen"], "")
        self.assertEqual(probe["screen_error"], "capture failed")
        self.assertEqual(probe["observation_source"], "osc7501")
        self.assertEqual(probe["live_status"], "idle")

    def test_pty_and_tmux_proc_state_dispatch(self):
        w = self.worker()
        tmux = FakePollBackend(name="tmux", state="exited", code=3)
        probe = observe.probe_worker(tmux, w | {"backend": "tmux"})
        self.assertEqual(tmux.status_calls, [True])
        self.assertEqual(probe["state"], "exited")
        self.assertEqual(probe["exit_code"], 3)
        self.assertIsNone(probe["exit_signal"])
        self.assertEqual(probe["exit_reason"], "exited")
        pty = FakePollBackend(name="pty", state="exited", code=-9)
        p2 = observe.probe_worker(pty, w)
        self.assertEqual(len(pty.status_calls), 1)
        self.assertEqual(p2["state"], "exited")
        self.assertIsNone(p2["exit_code"])
        self.assertEqual(p2["exit_signal"], 9)
        self.assertEqual(p2["exit_reason"], "exited")

    def test_missing_worker_maps_exit_reason_and_source(self):
        w = self.worker()
        probe = observe.probe_worker(FakePollBackend(state="missing"), w)
        self.assertEqual(probe["live_status"], "missing")
        self.assertEqual(probe["exit_reason"], "missing")
        self.assertIsNone(probe["exit_code"])
        self.assertIsNone(probe["exit_signal"])
        self.assertFalse(probe["reported"])
        self.assertEqual(probe["observation_source"], "closed")

    def test_closed_with_fresh_done_sentinel_reports_source_and_blocked(self):
        mtime_ns = time.time_ns() + 2_000_000_000
        base = {"done_mtime_ns": None}
        self.write_done({"status": "done"}, mtime_ns=mtime_ns)
        p1 = observe.probe_worker(FakePollBackend(state="exited", code=0), self.worker(), baseline=base)
        self.assertEqual(p1["observation_source"], "done_sentinel")
        self.assertTrue(p1["reported"])
        self.assertEqual(p1["live_status"], "exited")
        self.assertFalse(p1["blocked_or_error"])
        self.assertFalse(observe._is_idle_ready(p1))

        self.write_done({"status": "blocked"}, mtime_ns=mtime_ns + 1_000_000_000)
        p2 = observe.probe_worker(FakePollBackend(state="exited", code=0), self.worker(), baseline=base)
        self.assertEqual(p2["observation_source"], "done_sentinel")
        self.assertTrue(p2["blocked_or_error"])
        self.assertEqual(p2["done_status"], "blocked")

    def test_closed_with_osc_reports_osc_source(self):
        self.write_log(osc_bytes("idle"))
        probe = observe.probe_worker(FakePollBackend(state="exited", code=0), self.worker())
        self.assertEqual(probe["observation_source"], "osc7501")
        self.assertTrue(probe["reported"])

    def test_generic_backend_uses_inspect_worker(self):
        w = self.worker()
        b = FakePollBackend(name="custom", inspect_info={"state": "unknown", "live_status": "missing"})
        probe = observe.probe_worker(b, w)
        self.assertEqual(probe["state"], "missing")
        self.assertEqual(probe["exit_reason"], "missing")
        b2 = FakePollBackend(name="custom", inspect_info={"state": "exited", "exit_code": 7})
        p2 = observe.probe_worker(b2, w)
        self.assertEqual(p2["state"], "exited")
        self.assertEqual(p2["exit_code"], 7)
        b3 = FakePollBackend(name="custom", status_exc=RuntimeError("no inspect"))
        # FakePollBackend still exposes inspect_worker; emulate a backend without one.
        b3.inspect_worker = None
        p3 = observe.probe_worker(b3, w)
        self.assertTrue(p3["probe_error"])


class ReadJsonTests(ObserveTestBase):
    def test_read_json_shapes(self):
        w = self.worker()
        ready = observe.read_json(w, FakePollBackend(screen=READY_SCREEN), lines=123)
        self.assertTrue(ready["complete"])
        self.assertEqual(ready["how"], "poll_screen")
        self.assertEqual(ready["why"], "ok")
        self.assertFalse(ready["blocked"])
        self.assertFalse(ready["error"])
        self.assertIn("❯", ready["text"])

        blocked = observe.read_json(w, FakePollBackend(screen=TRUST_SCREEN))
        self.assertTrue(blocked["complete"])
        self.assertEqual(blocked["why"], "blocked")
        self.assertTrue(blocked["blocked"])

        empty = observe.read_json(w, FakePollBackend(screen="   "))
        self.assertFalse(empty["complete"])
        self.assertEqual(empty["why"], "empty")
        self.assertFalse(empty["blocked"])
        self.assertFalse(empty["error"])

        err = observe.read_json(w, FakePollBackend(read_exc=RuntimeError("boom")))
        self.assertFalse(err["complete"])
        self.assertEqual(err["why"], "error")
        self.assertTrue(err["error"])
        self.assertIn("boom", err["error_detail"])


class SendAttemptTests(ObserveTestBase):
    def test_precheck_probe_error_types_nothing(self):
        b = FakePollBackend(status_exc=RuntimeError("probe broke"))
        res = observe.send_attempt(self.worker(), "hello", backend=b)
        self.assertEqual(res["outcome"], "nothing_typed")
        self.assertTrue(res["error"].startswith("probe_error:"))
        self.assertEqual(b.send_calls, [])

    def test_precheck_closed_and_blocked_type_nothing(self):
        b = FakePollBackend(state="exited", code=0)
        res = observe.send_attempt(self.worker(), "hello", backend=b)
        self.assertEqual(res["outcome"], "session_closed")
        self.assertEqual(b.send_calls, [])

        b2 = FakePollBackend(screen=TRUST_SCREEN)
        res2 = observe.send_attempt(self.worker(), "hello", backend=b2)
        self.assertEqual(res2["outcome"], "failed_blocked")
        self.assertEqual(b2.send_calls, [])

        b3 = FakePollBackend(screen=BLOCKED_SCREEN)
        res3 = observe.send_attempt(self.worker(), "hello", backend=b3)
        self.assertEqual(res3["outcome"], "failed_blocked")
        self.assertEqual(b3.send_calls, [])

    def test_if_idle_rejects_working_or_done_without_prompt(self):
        b = FakePollBackend(screen=WORKING_SCREEN)
        res = observe.send_attempt(self.worker(), "hello", backend=b, if_idle=True)
        self.assertEqual(res["outcome"], "nothing_typed")
        self.assertEqual(res["error"], "status_mismatch:working")
        self.assertEqual(b.send_calls, [])

        self.write_done({"status": "done"}, mtime_ns=time.time_ns() + 2_000_000_000)
        b2 = FakePollBackend(screen="finishing...")
        res2 = observe.send_attempt(self.worker(), "hello", backend=b2, if_idle=True,
                                    baseline={"done_mtime_ns": None})
        self.assertEqual(res2["outcome"], "nothing_typed")
        self.assertEqual(res2["error"], "status_mismatch:done")
        self.assertEqual(b2.send_calls, [])

    def test_if_idle_false_allows_working_but_rejects_blocked(self):
        b = FakePollBackend(screen=WORKING_SCREEN, send_result={"ok": True, "delivered": True, "result": {"ok": True}})
        res = observe.send_attempt(self.worker(), "steer", backend=b, if_idle=False)
        self.assertEqual(res["outcome"], "delivered")
        self.assertEqual(len(b.send_calls), 1)
        self.assertFalse(b.send_calls[0]["wait_turn"])

        blocked = FakePollBackend(screen=TRUST_SCREEN)
        res2 = observe.send_attempt(self.worker(), "steer", backend=blocked, if_idle=False)
        self.assertEqual(res2["outcome"], "failed_blocked")
        self.assertEqual(blocked.send_calls, [])

    def test_ready_send_delivered_once_with_wait_turn_false(self):
        b = FakePollBackend(
            screen=READY_SCREEN,
            send_result={"ok": True, "delivered": True, "result": {"terminal": "w1", "turn": 0}},
        )
        res = observe.send_attempt(self.worker(), "hello there", backend=b, timeout=15)
        self.assertEqual(res["outcome"], "delivered")
        self.assertIsNone(res.get("error"))
        self.assertEqual(res["parsed"], {"terminal": "w1", "turn": 0})
        self.assertEqual(len(b.send_calls), 1)
        self.assertFalse(b.send_calls[0]["wait_turn"])
        self.assertEqual(b.send_calls[0]["message"], "hello there")
        self.assertEqual(b.send_calls[0]["timeout"], 15)

    def test_delivered_with_timed_out_ok_false_still_delivered(self):
        b = FakePollBackend(
            screen=READY_SCREEN,
            send_result={"ok": False, "delivered": True, "timed_out": True, "result": {}},
        )
        res = observe.send_attempt(self.worker(), "hello", backend=b)
        self.assertEqual(res["outcome"], "delivered")

    def test_timeout_or_unknown_send_is_never_resent(self):
        b = FakePollBackend(
            screen=READY_SCREEN,
            send_result={"ok": False, "delivered": None, "result": {"error": "timeout", "delivery_unknown": True}},
        )
        res = observe.send_attempt(self.worker(), "hello", backend=b)
        self.assertEqual(res["outcome"], "unknown")
        self.assertEqual(res["error"], "timeout")
        self.assertEqual(len(b.send_calls), 1)

        b2 = FakePollBackend(screen=READY_SCREEN, send_exc=TimeoutError("timed out"))
        res2 = observe.send_attempt(self.worker(), "hello", backend=b2)
        self.assertEqual(res2["outcome"], "unknown")
        self.assertIn("timed out", res2["error"])
        self.assertEqual(len(b2.send_calls), 1)

    def test_rejected_send_reprobes_and_never_resends(self):
        # Still live and idle after rejection -> requeue-able nothing_typed.
        b = FakePollBackend(
            screen=READY_SCREEN,
            send_result={"ok": False, "delivered": False, "result": {"error": "write rejected"}},
        )
        res = observe.send_attempt(self.worker(), "hello", backend=b)
        self.assertEqual(res["outcome"], "nothing_typed")
        self.assertEqual(res["error"], "write rejected")
        self.assertEqual(len(b.send_calls), 1)
        # one precheck + one post-rejection re-probe
        self.assertEqual(len(b.status_calls), 2)

        # Rejection coincided with close -> session_closed.
        class CloseAfterSend(FakePollBackend):
            def _state(self):
                self.status_calls.append(True)
                if len(self.status_calls) == 1:
                    return "live", None
                return "exited", 0

        b2 = CloseAfterSend(
            screen=READY_SCREEN,
            send_result={"ok": False, "delivered": False, "result": {"error": "closed"}},
        )
        res2 = observe.send_attempt(self.worker(), "hello", backend=b2)
        self.assertEqual(res2["outcome"], "session_closed")
        self.assertEqual(len(b2.send_calls), 1)

        # Rejection coincided with a blocking dialog -> failed_blocked.
        class BlockAfterSend(FakePollBackend):
            def read_screen(self, worker, lines=30):
                self.read_calls.append(lines)
                if len(self.status_calls) >= 1 and len(self.read_calls) > 1:
                    return BLOCKED_SCREEN
                return READY_SCREEN

        b3 = BlockAfterSend(
            screen=READY_SCREEN,
            send_result={"ok": False, "delivered": False, "result": {"error": "blocked?"}},
        )
        res3 = observe.send_attempt(self.worker(), "hello", backend=b3)
        self.assertEqual(res3["outcome"], "failed_blocked")
        self.assertEqual(len(b3.send_calls), 1)


if __name__ == "__main__":
    unittest.main()

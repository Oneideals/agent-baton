"""Non-OSC fallback integration and unit tests (P2-B).

Covers pi / unknown-agent transport without OSC status reporting:
  * hc boot ready_cue from the visible prompt
  * prompt-ready hardening (stable screen across quiet_seconds)
  * steward send preflight without `hc send --if idle`
  * live settlement + queue follow-up for non-OSC workers
  * screen/transcript bindings for report-unwritable non-OSC workers
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet as bf  # noqa: E402
import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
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


def set_spawn_defaults(h, **defaults):
    h.update_state(lambda st: st.update({"spawn_defaults": dict(defaults)}))


def start_run(h, specs, **kwargs):
    mf = h.dispatch(worker_specs=specs, **kwargs)
    rp = h.paths_for(mf["run_id"])
    w0 = mf["workers"][0]
    rnd = wait_until(lambda: round_of(h, rp, w0["name"], 1), timeout=8)
    return mf, rp, w0["name"], w0["terminal"], rnd


def fake_codex_no_profile(h):
    bindir = h.root / "fakebin"
    bindir.mkdir(parents=True, exist_ok=True)
    shim = bindir / "codex"
    shim.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    shim.chmod(0o755)
    h.set_env(PATH=f"{bindir}:{os.environ.get('PATH', '')}")
    return bindir


def write_codex_transcript(h, rid, worker, did, *, round_num=1, text=None, session_id="sess-non-osc"):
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


def term_sends(h, terminal):
    return [s for s in (h.read_state().get("send_log") or []) if s.get("addr") == terminal]


class HcBootReadyCueTests(unittest.TestCase):
    def test_unreported_terminal_uses_prompt_ready_cue(self):
        with harness() as h:
            h.add_terminal("pi1", reported=False, status=None, screen="pi> ready")
            h.add_terminal("busy1", reported=False, status=None, screen="thinking about the task")
            h.add_terminal("rep1")
            rt = bf.HcBackend()
            b_pi = rt.inspect_boot({"terminal": "pi1", "agent": "pi"})
            self.assertTrue(b_pi["known"])
            self.assertFalse(b_pi["ready"])
            self.assertTrue(b_pi["ready_cue"])
            self.assertFalse(b_pi["reported"])
            b_busy = rt.inspect_boot({"terminal": "busy1", "agent": "pi"})
            self.assertFalse(b_busy["ready"])
            self.assertFalse(b_busy["ready_cue"])
            b_rep = rt.inspect_boot({"terminal": "rep1", "agent": "claude"})
            self.assertTrue(b_rep["ready"])
            self.assertFalse(b_rep["ready_cue"])
            self.assertTrue(b_rep["reported"])

    def test_unreported_terminal_with_trust_dialog_is_not_ready_cue(self):
        with harness() as h:
            h.add_terminal(
                "pi2", reported=False, status=None,
                screen="Do you trust this folder?\n❯ 1. Yes, proceed\n2. No",
            )
            rt = bf.HcBackend()
            b = rt.inspect_boot({"terminal": "pi2", "agent": "pi"})
            self.assertFalse(b["ready"])
            self.assertFalse(b["ready_cue"])
            self.assertTrue(b["check_trust"])


class NonOscSendPreflightTests(unittest.TestCase):
    def _steward(self, h):
        return bst.Steward(fs.RunPaths(h.root / "fleets", "fl-send-unit"), h.project, 0)

    def test_non_osc_send_waits_for_prompt_and_skips_if_idle(self):
        with harness() as h:
            st = self._steward(h)
            worker = {"name": "w1", "agent": "pi", "terminal": "pi1"}
            h.add_terminal("pi1", reported=False, status=None, screen="working on task...")
            res = st._send_round_attempt("pi1", "hello", if_idle=True, worker=worker)
            self.assertEqual(res["outcome"], "nothing_typed")
            self.assertEqual(res["error"], "non_osc_prompt_not_ready")
            self.assertEqual(term_sends(h, "pi1"), [])
            # Blocking dialog fails closed as blocked.
            h.set_terminal("pi1", screen="Do you want to proceed?\n1. Allow once\n2. Deny")
            res = st._send_round_attempt("pi1", "hello", if_idle=True, worker=worker)
            self.assertEqual(res["outcome"], "failed_blocked")
            self.assertEqual(res["error"], "blocked_dialog")
            self.assertEqual(term_sends(h, "pi1"), [])
            # Explicit blocked status fails closed.
            h.set_terminal("pi1", status={"state": "blocked"}, screen="pi> ready")
            res = st._send_round_attempt("pi1", "hello", if_idle=True, worker=worker)
            self.assertEqual(res["outcome"], "failed_blocked")
            self.assertEqual(res["error"], "status:blocked")
            # Stable prompt screen: send without --if idle (real hc rejects --if
            # idle for unreported terminals).
            h.set_terminal("pi1", status=None, screen="pi> ready")
            res = st._send_round_attempt("pi1", "hello", if_idle=True, worker=worker)
            self.assertEqual(res["outcome"], "delivered", res)
            sends = term_sends(h, "pi1")
            self.assertEqual(len(sends), 1)
            self.assertFalse(sends[0]["if_idle"])
            # Missing terminal maps to session_closed.
            res = st._send_round_attempt("gone", "hello", if_idle=True, worker=worker)
            self.assertEqual(res["outcome"], "session_closed")

    def test_reported_worker_keeps_if_idle_guard(self):
        with harness() as h:
            st = self._steward(h)
            h.add_terminal("cl1")
            res = st._send_round_attempt("cl1", "hello", if_idle=True,
                                         worker={"name": "w1", "agent": "claude", "terminal": "cl1"})
            self.assertEqual(res["outcome"], "delivered", res)
            sends = term_sends(h, "cl1")
            self.assertEqual(len(sends), 1)
            self.assertTrue(sends[0]["if_idle"])
            # A working reported worker is rejected by the real hc --if idle guard.
            h.set_terminal("cl1", status={"state": "working"})
            res = st._send_round_attempt("cl1", "hello", if_idle=True,
                                         worker={"name": "w1", "agent": "claude", "terminal": "cl1"})
            self.assertEqual(res["outcome"], "nothing_typed")
            self.assertEqual(res["error"], "status_mismatch")


class NonOscIntegrationTests(unittest.TestCase):
    def test_pi_prompt_ready_requires_quiet_stability(self):
        with harness() as h:
            h.set_env(BATON_FLEET_QUIET_SECONDS="0.5")
            # Both screens match READY_PROMPT_RE; the post-send change resets the
            # stability window so prompt_ready_raw alone cannot qualify.
            set_spawn_defaults(h, reported=False, status=None,
                               screen="pi> boot", screen_after_send="pi> ready")
            mf, rp, worker, term, rnd = start_run(h, ("w1:pi:ro:prompt stability task",))
            self.assertEqual(rnd.get("binding"), "report_token")
            self.assertTrue(rnd.get("report_writable"))
            time.sleep(0.15)
            r = round_of(h, rp, worker, 1)
            self.assertNotIn("non_osc_prompt_ready_quiet", r.get("start_evidence") or [])
            got = wait_until(
                lambda: next(
                    (r for r in [round_of(h, rp, worker, 1)]
                     if r and "non_osc_prompt_ready_quiet" in (r.get("start_evidence") or [])),
                    None,
                ),
                timeout=5.0,
            )
            self.assertIsNotNone(got, "non-OSC prompt-ready start evidence never appeared")
            obs = got.get("last_observation") or {}
            self.assertTrue(obs.get("prompt_ready"))
            self.assertTrue(obs.get("prompt_ready_raw"))
            self.assertGreaterEqual(int(obs.get("screen_stable_count") or 0), 2)
            self.assertGreaterEqual(float(obs.get("screen_stable_seconds") or 0.0), 0.5)

    def test_pi_non_osc_live_settle_and_queue_followup_without_if_idle(self):
        with harness() as h:
            set_spawn_defaults(h, reported=False, status=None,
                               screen="pi> ready", screen_after_send="working on task...\n")
            mf, rp, worker, term, rnd = start_run(h, ("w1:pi:ro:non osc task",))
            rid = mf["run_id"]
            self.assertEqual(rnd.get("binding"), "report_token")
            initial_sends = term_sends(h, term)
            self.assertEqual(len(initial_sends), 1)
            self.assertFalse(initial_sends[0]["if_idle"])
            time.sleep(0.2)
            r = round_of(h, rp, worker, 1)
            self.assertNotIn(r.get("state"), fs.TERMINAL_ROUND_STATES)
            self.assertFalse(r.get("start_evidence"))
            # Reporter writes the report while the screen still shows work.
            write_report(rnd, "pi non osc result\n")
            h.set_terminal(term, screen="pi> ready")
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=10.0)
            self.assertIsNotNone(got, "non-OSC pi round did not settle")
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "report")
            self.assertEqual(got.get("binding_used"), "report_token")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            starts = got.get("start_evidence") or []
            self.assertIn("non_osc_prompt_ready_quiet", starts)
            self.assertIn("report_digest_changed", starts)
            self.assertTrue(got.get("natural_completion_observed"))
            obs = got.get("last_observation") or {}
            self.assertFalse(obs.get("reported"))
            self.assertTrue(obs.get("prompt_ready"))

            # Queue a follow-up round: steward preflight must deliver without
            # `--if idle` and without pausing the queue.
            sent = h.manager.send_to_worker(h.project, "w1", "round two pi follow-up", run_id=rid)
            self.assertTrue(sent.get("accepted"), sent)
            rnd2 = wait_until(
                lambda: next(
                    (r for r in [round_of(h, rp, worker, 2)]
                     if r and r.get("state") == "delivered"),
                    None,
                ),
                timeout=8.0,
            )
            self.assertIsNotNone(rnd2, "non-OSC pi follow-up round was not delivered")
            sends = term_sends(h, term)
            self.assertGreaterEqual(len(sends), 2)
            self.assertFalse(sends[-1]["if_idle"])
            self.assertIn("round two pi follow-up", sends[-1]["message"])
            qrec = ((h.queue(rp).get("workers") or {}).get(worker) or {})
            self.assertIsNone(qrec.get("paused_reason"))

            # Complete round 2 the same way.
            write_report(rnd2, "pi round two result\n")
            h.set_terminal(term, screen="pi> ready")
            got2 = wait_round(h, rp, worker, 2, states=fs.TERMINAL_ROUND_STATES, timeout=10.0)
            self.assertIsNotNone(got2, "non-OSC pi round 2 did not settle")
            self.assertEqual(got2.get("state"), "settled")
            self.assertFalse(got2.get("auto_acked"))
            self.assertIn("pi round two result",
                          pathlib.Path(got2["report"]["path"]).read_text(encoding="utf-8"))

    def test_codex_non_osc_transcript_binding_live_settle(self):
        with harness() as h:
            fake_codex_no_profile(h)
            set_spawn_defaults(h, reported=False, status=None,
                               screen="codex> ready", screen_after_send="working on task...\n")
            mf, rp, worker, term, rnd = start_run(
                h, ("w1:codex:ro:non osc transcript task",),
                permission_policy="restricted", final_evidence="auto",
            )
            self.assertFalse(rnd.get("report_writable"))
            self.assertEqual(rnd.get("binding"), "transcript_binding")
            write_codex_transcript(h, mf["run_id"], worker, rnd["delivery_id"])
            got_tf = wait_until(
                lambda: next(
                    (r for r in [round_of(h, rp, worker, 1)]
                     if r and "transcript_final" in (r.get("start_evidence") or [])),
                    None,
                ),
                timeout=8.0,
            )
            self.assertIsNotNone(got_tf, "transcript_final start evidence never appeared")
            # Transcript stable, but the prompt has not returned yet: no settle.
            time.sleep(0.2)
            r_mid = round_of(h, rp, worker, 1)
            self.assertNotIn(r_mid.get("state"), fs.TERMINAL_ROUND_STATES)
            h.set_terminal(term, screen="codex> ready")
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=10.0)
            self.assertIsNotNone(got, "non-OSC transcript round did not settle")
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "transcript_final")
            self.assertEqual(got.get("binding_used"), "transcript_binding")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            self.assertIn("non_osc_prompt_ready_quiet", got.get("start_evidence") or [])
            self.assertIn("transcript_final", got.get("start_evidence") or [])

    def test_codex_non_osc_screen_policy_start_evidence_and_live_settle(self):
        with harness() as h:
            fake_codex_no_profile(h)
            set_spawn_defaults(h, reported=False, status=None,
                               screen="codex> ready", screen_after_send="working on task...\n")
            mf, rp, worker, term, rnd = start_run(
                h, ("w1:codex:ro:non osc screen task",),
                permission_policy="restricted", final_evidence="screen",
            )
            self.assertFalse(rnd.get("report_writable"))
            self.assertEqual(rnd.get("binding"), "final_message_token")
            # Final screen: result text with the prompt visible at the bottom.
            final_screen = "FLEET FINAL RESULT\nfinal screen result\ncodex> ready"
            h.set_terminal(term, screen=final_screen, read={
                "text": final_screen, "complete": True, "how": "json", "why": None,
            })
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=10.0)
            self.assertIsNotNone(got, "non-OSC screen policy round did not settle")
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertEqual(got.get("binding_used"), "tokenless")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            # Screen-only workers have no report/transcript quiet tracker: the
            # hardened prompt-ready+quiet path must supply start evidence.
            self.assertIn("non_osc_prompt_ready_quiet", got.get("start_evidence") or [])
            prov = got.get("provenance") or {}
            self.assertEqual(prov.get("how"), "screen")
            spath = rp.round_file(worker, 1, rnd["delivery_id"], ".screen.txt")
            self.assertTrue(spath.is_file())
            self.assertIn("final screen result", spath.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

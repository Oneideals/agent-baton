"""Pure unit tests for the canonical round settlement evaluator."""
from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from baton_fleet_settle import (  # noqa: E402
    canonical_body_sha256,
    evaluate_round_settlement,
    parse_round_tokens,
)
from baton_fleet_state import new_round_doc  # noqa: E402

RID = "fl-20261217000000-aaaa"
DID = "a" * 24
RUN = "fl-20261217000000-aaaa"


def make_round(round_num=1, did=DID, *, report_writable=True, binding=None,
               token_policy="preferred", final_evidence="auto", baseline_sha=None,
               baseline_exists=False, state="delivered", worker="w1",
               delivery_attempt_epoch=1000.0):
    if binding is None:
        if report_writable:
            binding = "report_token"
        elif final_evidence == "auto":
            binding = "transcript_binding"
        else:
            binding = "final_message_token"
    rnd = new_round_doc(
        run_id=RUN, worker=worker, round_num=round_num, delivery_id=did,
        prompt_sha256="0" * 64,
        baseline={"report_exists": baseline_exists, "report_sha256": baseline_sha},
        report_path="/tmp/report.md", report_writable=report_writable,
        binding=binding, token_policy=token_policy,
        final_evidence=final_evidence, round_state=state,
    )
    rnd["delivery_attempt_epoch"] = delivery_attempt_epoch
    rnd["delivery_attempt_at"] = "2026-12-17T00:00:00Z"
    if state in ("delivered", "running", "close_candidate"):
        rnd["delivery_confirmed_by"] = "backend_ack"
        rnd["delivered_at"] = "2026-12-17T00:00:01Z"
        rnd["delivered_epoch"] = delivery_attempt_epoch + 1
    return rnd


def report_obs(text, *, sha=None, exists=True, non_empty=None, stable=True,
               stable_seconds=2.0, digest_changed=True, absent_stable_seconds=0.0,
               quiet_samples=None):
    if text is None:
        return {"exists": exists, "non_empty": non_empty if non_empty is not None else False,
                "text": None, "sha256": None, "digest_changed": False,
                "stable": False, "stable_seconds": 0.0, "absent_stable_seconds": absent_stable_seconds}
    data = str(text).encode("utf-8")
    digest = sha or hashlib.sha256(data).hexdigest()
    if quiet_samples is None:
        quiet_samples = [
            {"exists": True, "size": len(data), "mtime_ns": 1, "sha256": digest, "ts": 10.0, "complete": True},
            {"exists": True, "size": len(data), "mtime_ns": 1, "sha256": digest, "ts": 12.0, "complete": True},
        ]
    return {
        "exists": exists, "non_empty": True if non_empty is None else non_empty,
        "text": text, "sha256": digest, "digest": digest,
        "digest_changed": digest_changed, "stable": stable,
        "stable_seconds": stable_seconds, "absent_stable_seconds": absent_stable_seconds,
        "quiet": {"samples": quiet_samples, "stable": stable, "stable_seconds": stable_seconds},
    }


def live_obs(report, *, live_status="idle", reported=True, working=False,
             blocked_or_error=False, prompt_ready=True, started=True,
             start_evidence=None, **extra):
    obs = {
        "delivery_started": started,
        "start_evidence": start_evidence if start_evidence is not None else (["turn_advanced"] if started else []),
        "live_status": live_status, "reported": reported,
        "working": working, "blocked_or_error": blocked_or_error,
        "prompt_ready": prompt_ready,
        "report": report,
        "quiet": (report or {}).get("quiet") or {"samples": [], "stable": False, "stable_seconds": 0.0},
        "close": {"closed": False},
    }
    obs.update(extra)
    return obs


def base_policy(**kw):
    pol = {
        "report_writable": True, "binding": "report_token",
        "final_evidence": "auto", "token_policy": "preferred",
        "quiet_seconds": 2.0, "reported_status": True,
        "auto_ack_capable": True,
        "close_grace": {"enabled": True, "seconds": 8},
        "run_id": RUN, "worker": "w1", "delivery_id": DID, "round": 1,
        "allow_screen_settle": False,
        "delivery_unknown_grace_seconds": 30.0,
    }
    pol.update(kw)
    return pol


def valid_report(round_num=1, did=DID, body="ok result", head=True, tail=True):
    parts = []
    if head:
        parts.append(f"<!-- baton-round: {round_num} {did} -->")
    parts.append(body)
    if tail:
        parts.append(f"<!-- baton-round-end: {round_num} {did} -->")
    return "\n".join(parts) + "\n"


def close_obs(*, closed=True, elapsed=9.0, natural=True, post_working=False,
              samples=None, stable=True, stable_seconds=2.0,
              exit_ok=True, reason="killed", exit_code=0, signal=None):
    if samples is None:
        digest = "d" * 64
        samples = [
            {"exists": True, "size": 10, "mtime_ns": 1, "sha256": digest, "ts": 100.0},
            {"exists": True, "size": 10, "mtime_ns": 1, "sha256": digest, "ts": 102.1},
        ]
    return {
        "closed": closed, "elapsed": elapsed,
        "observed_natural_completion": natural,
        "post_close_working": post_working,
        "samples": samples if stable else samples[:1],
        "stable": stable, "stable_seconds": stable_seconds,
        "exit_ok": exit_ok, "reason": reason, "exit_code": exit_code, "signal": signal,
    }


class TokenParsingTests(unittest.TestCase):
    def test_valid_head_and_tail(self):
        text = valid_report(body="结论")
        res = parse_round_tokens(text, 1, DID)
        self.assertEqual(res["status"], "valid")
        self.assertTrue(res["head_valid"])
        self.assertTrue(res["tail_valid"])

    def test_head_must_be_in_first_three_non_empty_lines(self):
        text = "line1\nline2\nline3\n" + valid_report(body="body")
        res = parse_round_tokens(text, 1, DID)
        self.assertEqual(res["status"], "malformed")
        self.assertIn("head_marker_not_in_first_3_lines", res["issues"])

    def test_stale_mismatch_and_conflict(self):
        old = "<!-- baton-round: 0 bbbbbbbbbbbbbbbbbbbbbbbb -->\nold\n"
        self.assertEqual(parse_round_tokens(old, 1, DID)["status"], "stale")
        other = "<!-- baton-round: 1 cccccccccccccccccccccccc -->\nbody\n"
        self.assertEqual(parse_round_tokens(other, 1, DID)["status"], "mismatch")
        both = valid_report() + "<!-- baton-round: 2 " + DID + " -->\nnewer\n"
        self.assertEqual(parse_round_tokens(both, 1, DID)["status"], "conflict")

    def test_tail_without_head_is_half_written(self):
        text = "body\n<!-- baton-round-end: 1 " + DID + " -->\n"
        self.assertEqual(parse_round_tokens(text, 1, DID)["status"], "half_written")

    def test_tail_before_head_or_extra_tail_conflicts(self):
        text = "<!-- baton-round-end: 1 " + DID + " -->\n<!-- baton-round: 1 " + DID + " -->\nbody\n"
        self.assertEqual(parse_round_tokens(text, 1, DID)["status"], "conflict")
        text2 = valid_report() + "<!-- baton-round-end: 1 " + DID + " -->\n"
        self.assertEqual(parse_round_tokens(text2, 1, DID)["status"], "conflict")

    def test_missing_markers(self):
        res = parse_round_tokens("plain result\n", 1, DID)
        self.assertEqual(res["status"], "missing")


class LiveSettleTests(unittest.TestCase):
    def test_valid_token_settles_and_auto_acks(self):
        text = valid_report()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        decision = evaluate_round_settlement(rnd, live_obs(report_obs(text)), base_policy())
        self.assertEqual(decision["action"], "settle")
        self.assertEqual(decision["outcome"], "settled")
        self.assertEqual(decision["evidence_grade"], "report")
        self.assertEqual(decision["binding_used"], "report_token")
        self.assertTrue(decision["auto_ack"])

    def test_requires_quiet_two_samples_and_digest_change(self):
        text = valid_report()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        unstable = report_obs(text, stable=False, stable_seconds=0.5)
        d = evaluate_round_settlement(rnd, live_obs(unstable), base_policy())
        self.assertEqual(d["action"], "wait")
        # Same digest as the pre-delivery baseline: never settles; a stable
        # unchanged report is a stale report (Tier 2 attention).
        rnd_same = make_round(baseline_sha=digest, baseline_exists=True)
        same_digest = report_obs(text)
        d = evaluate_round_settlement(rnd_same, live_obs(same_digest), base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_stale")

    def test_stale_digest_stable_raises_attention_report_stale(self):
        text = valid_report()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rnd = make_round(baseline_sha=digest, baseline_exists=True)
        obs = report_obs(text)
        d = evaluate_round_settlement(rnd, live_obs(obs), base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_stale")
        self.assertEqual(d["wake_kind"], "report_stale")

    def test_missing_and_empty_report_attention_after_absence_stable(self):
        rnd = make_round()
        obs = report_obs(None, exists=False, non_empty=False, absent_stable_seconds=2.5)
        d = evaluate_round_settlement(rnd, live_obs(obs), base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_missing")
        self.assertEqual(d["wake_kind"], "report_missing")
        obs_empty = report_obs(None, exists=True, non_empty=False, absent_stable_seconds=2.5)
        d = evaluate_round_settlement(rnd, live_obs(obs_empty), base_policy())
        self.assertEqual(d["outcome"], "report_empty")

    def test_unwritable_content_unchanged_needs_confirmation(self):
        text = valid_report()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        pol = base_policy(previous_canonical_sha256=canonical_body_sha256(text),
                          has_previous_archive=True)
        d = evaluate_round_settlement(rnd, live_obs(report_obs(text)), pol)
        self.assertEqual(d["action"], "needs_confirmation")
        self.assertEqual(d["reason"], "content_unchanged")

    def test_preferred_missing_token_degrades_tokenless_without_auto_ack(self):
        text = "no marker here\nresult body\n"
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        d = evaluate_round_settlement(rnd, live_obs(report_obs(text)), base_policy())
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "settled")
        self.assertEqual(d["binding_used"], "tokenless")
        self.assertFalse(d["auto_ack"])

    def test_strict_missing_token_needs_confirmation(self):
        text = "no marker here\nresult body\n"
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True, token_policy="strict")
        d = evaluate_round_settlement(rnd, live_obs(report_obs(text)), base_policy(token_policy="strict"))
        self.assertEqual(d["action"], "needs_confirmation")
        self.assertEqual(d["reason"], "token_missing_strict")

    def test_token_policy_off_settles_tokenless_never_auto_acks(self):
        text = valid_report()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True, token_policy="off")
        d = evaluate_round_settlement(
            rnd, live_obs(report_obs(text)),
            base_policy(token_policy="off"),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["binding_used"], "tokenless")
        self.assertFalse(d["auto_ack"])

    def test_token_stale_mismatch_conflict_needs_confirmation(self):
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        for text in (
            "<!-- baton-round: 0 " + DID + " -->\nbody\n",
            "<!-- baton-round: 1 " + "b" * 24 + " -->\nbody\n",
        ):
            d = evaluate_round_settlement(rnd, live_obs(report_obs(text)), base_policy())
            self.assertEqual(d["action"], "needs_confirmation")
            self.assertTrue(d["reason"].startswith("token_"))

    def test_blocked_working_and_boot_idle_wait(self):
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        obs = live_obs(report_obs(valid_report()), working=True)
        self.assertEqual(evaluate_round_settlement(rnd, obs, base_policy())["action"], "wait")
        obs = live_obs(report_obs(valid_report()), blocked_or_error=True)
        self.assertEqual(evaluate_round_settlement(rnd, obs, base_policy())["action"], "wait")
        obs = live_obs(report_obs(valid_report()), started=False, start_evidence=[], live_status="idle")
        self.assertEqual(evaluate_round_settlement(rnd, obs, base_policy())["action"], "wait")

    def test_non_osc_requires_prompt_ready_and_never_auto_acks(self):
        text = valid_report()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        obs = live_obs(report_obs(text), reported=False, live_status="unknown", prompt_ready=True)
        pol = base_policy(reported_status=False, auto_ack_capable=False)
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "settle")
        self.assertFalse(d["auto_ack"])
        obs2 = live_obs(report_obs(text), reported=False, live_status="unknown", prompt_ready=False)
        self.assertEqual(evaluate_round_settlement(rnd, obs2, pol)["action"], "wait")

    def test_host_restarted_and_suspended(self):
        rnd = make_round()
        d = evaluate_round_settlement(rnd, live_obs(report_obs(None), host_restarted=True), base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "host_restarted")
        self.assertEqual(d["wake_kind"], "host_restarted")
        d = evaluate_round_settlement(rnd, live_obs(report_obs(None), host_suspended=True), base_policy())
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["reason"], "host_suspended_requiring_reconcile")

    def test_delivery_unknown_grace(self):
        rnd = make_round(state="delivery_unknown")
        obs = live_obs(report_obs(None), started=False, start_evidence=[], delivery_unknown=True,
                       delivery_unknown_elapsed=5.0)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "wait")
        obs["delivery_unknown_elapsed"] = 31.0
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "delivery_unknown")
        self.assertEqual(d["wake_kind"], "delivery_unknown")


class CloseGraceTests(unittest.TestCase):
    def _ok_obs(self, **kw):
        text = valid_report()
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        rep = report_obs(text)
        obs = live_obs(rep, live_status="exited")
        obs["close"] = close_obs(**kw)
        return rnd, obs

    def test_killed_zero_with_natural_completion_settles_on_close(self):
        rnd, obs = self._ok_obs(reason="killed", exit_code=0)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["terminal_state"], "settled_on_close")
        self.assertEqual(d["outcome"], "settled_on_close")
        self.assertEqual(d["evidence_grade"], "report")
        self.assertTrue(d["auto_ack"])
        self.assertFalse(d["session_abnormal"])

    def test_close_alone_is_not_completion_evidence(self):
        rnd, obs = self._ok_obs(natural=False, elapsed=9.0)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "pane_closed_mid_round")
        self.assertTrue(d["wake"])

    def test_exit_zero_without_natural_completion_does_not_settle(self):
        rnd, obs = self._ok_obs(reason="exited", exit_code=0, natural=False, elapsed=9.0)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertNotEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "pane_closed_mid_round")

    def test_nonzero_exit_settles_but_marks_abnormal_and_wakes(self):
        rnd, obs = self._ok_obs(reason="exited", exit_code=7)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "settled_on_close")
        self.assertTrue(d["session_abnormal"])
        self.assertFalse(d["auto_ack"])
        self.assertEqual(d["wake_kind"], "pane_closed_nonzero_exit")

    def test_non_quiet_exit_reasons_never_take_quiet_path(self):
        for reason in ("signaled", "holder_lost", "server_stop", "host_shutdown"):
            rnd, obs = self._ok_obs(reason=reason, exit_code=0, signal="TERM" if reason == "signaled" else None)
            d = evaluate_round_settlement(rnd, obs, base_policy())
            self.assertNotEqual(d["action"], "settle", reason)
            self.assertEqual(d["outcome"], "pane_closed_mid_round", reason)

    def test_post_close_working_invalidates(self):
        rnd, obs = self._ok_obs(post_working=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "pane_closed_mid_round")

    def test_unconfirmed_without_start_evidence_is_tier1(self):
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        obs = live_obs(report_obs(valid_report()), started=False, start_evidence=[], live_status="exited")
        obs["close"] = close_obs(natural=False, elapsed=9.0)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "unconfirmed")
        self.assertEqual(d["terminal_state"], "unconfirmed")
        self.assertFalse(d["wake"])

    def test_no_close_grace_falls_back_to_strict_attention(self):
        rnd, obs = self._ok_obs()
        pol = base_policy(close_grace={"enabled": False, "seconds": 0})
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "pane_closed_mid_round")
        self.assertTrue(d["wake"])

    def test_close_waits_for_grace_samples_then_fails(self):
        rnd, obs = self._ok_obs(stable=False, elapsed=1.0, samples=[
            {"exists": True, "size": 10, "mtime_ns": 1, "sha256": "d" * 64, "ts": 100.0},
        ])
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "close_candidate")
        obs["close"]["elapsed"] = 9.0
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["reason"], "close_samples_unstable_or_incomplete")

    def test_close_report_missing_fails_fast(self):
        rnd = make_round(baseline_sha="0" * 64, baseline_exists=True)
        obs = live_obs(report_obs(None, exists=False, non_empty=False, absent_stable_seconds=1.0),
                       live_status="exited")
        obs["close"] = close_obs(elapsed=0.1)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "close_candidate")
        obs["close"]["elapsed"] = 0.6
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "attention")

    def test_strict_unwritable_close_wakes(self):
        rnd = make_round(report_writable=False, final_evidence="strict", baseline_sha="0" * 64)
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        pol = base_policy(report_writable=False, binding="final_message_token", final_evidence="strict")
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_required_unwritable")
        self.assertTrue(d["wake"])


class UnwritableEvidenceTests(unittest.TestCase):
    def _tf(self, text=None, *, round_num=1, did=DID, digest_changed=True, stable=True,
            token_status="valid", token_ok=True):
        text = text if text is not None else valid_report(round_num, did)
        raw = text.encode("utf-8")
        return {
            "valid": True, "text": text, "source_path": "/tmp/session.jsonl",
            "session_id": "sess-1", "message_ts": "2026-12-17T00:00:05Z",
            "message_epoch": 1005.0, "delivery_baseline_epoch": 1001.0,
            "how": "transcript_final", "marker_match": True,
            "run_id": RUN, "worker": "w1", "bytes": len(raw),
            "redacted": True, "truncated": False, "complete": True,
            "raw_text_sha256": hashlib.sha256(raw).hexdigest(),
            "stable": stable, "token_status": token_status, "token_ok_for_ack": token_ok,
        }

    def test_transcript_final_settles_and_auto_acks_with_valid_token(self):
        rnd = make_round(report_writable=False, final_evidence="auto", state="delivered")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["transcript_final"] = self._tf()
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="transcript_binding"),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["evidence_grade"], "transcript_final")
        self.assertEqual(d["binding_used"], "transcript_binding")
        self.assertTrue(d["auto_ack"])

    def test_transcript_tokenless_preferred_settles_without_auto_ack(self):
        text = "plain final result\ncontains fl-20261217000000-aaaa marker\n"
        rnd = make_round(report_writable=False, final_evidence="auto")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        tf = self._tf(text, token_status="missing", token_ok=False)
        obs["transcript_final"] = tf
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="transcript_binding"),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["binding_used"], "tokenless")
        self.assertFalse(d["auto_ack"])

    def test_transcript_too_old_waits_tier1(self):
        rnd = make_round(report_writable=False, final_evidence="auto")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        tf = self._tf()
        tf["message_epoch"] = 500.0
        obs["transcript_final"] = tf
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="transcript_binding"),
        )
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["details"].get("tier1_signal"), "transcript_unavailable")

    def test_transcript_strict_requires_valid_token(self):
        rnd = make_round(report_writable=False, final_evidence="auto", token_policy="strict")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["transcript_final"] = self._tf("plain final result\nfl-20261217000000-aaaa\n",
                                           token_status="missing", token_ok=False)
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="transcript_binding", token_policy="strict"),
        )
        self.assertEqual(d["action"], "needs_confirmation")

    def test_screen_final_requires_explicit_allow_and_never_auto_acks(self):
        rnd = make_round(report_writable=False, final_evidence="screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["screen_final"] = {
            "valid": True, "text": "final screen text", "complete": True, "stable": True,
            "blocked": False, "error": False, "lines": 300, "captured_at": "2026-12-17T00:00:05Z",
            "sha256": "e" * 64, "truncated": False, "degraded": True, "how": "json",
        }
        pol = base_policy(report_writable=False, binding="final_message_token", final_evidence="screen")
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "wait")
        pol["allow_screen_settle"] = True
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["evidence_grade"], "screen_final")
        self.assertFalse(d["auto_ack"])

    def test_strict_unwritable_live_attention_wake(self):
        rnd = make_round(report_writable=False, final_evidence="strict")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="final_message_token", final_evidence="strict"),
        )
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_required_unwritable")
        self.assertTrue(d["wake"])

    def test_transcript_final_close_path_settles_on_close(self):
        rnd = make_round(report_writable=False, final_evidence="auto", state="close_candidate")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        obs["transcript_final"] = self._tf()
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="transcript_binding"),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "settled_on_close")
        self.assertEqual(d["evidence_grade"], "transcript_final")
        self.assertTrue(d["auto_ack"])

    def test_screen_final_close_path_settles_on_close_without_auto_ack(self):
        rnd = make_round(report_writable=False, final_evidence="screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        obs["screen_final"] = {
            "valid": True, "text": "final screen text", "complete": True, "stable": True,
            "blocked": False, "error": False, "lines": 300, "captured_at": "2026-12-17T00:00:05Z",
            "sha256": "e" * 64, "truncated": False, "degraded": True, "how": "json",
        }
        d = evaluate_round_settlement(
            rnd, obs, base_policy(report_writable=False, binding="final_message_token", final_evidence="screen"),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "settled_on_close")
        self.assertEqual(d["evidence_grade"], "screen_final")
        self.assertFalse(d["auto_ack"])


class RemoteSettlementTests(unittest.TestCase):
    def _remote_round(self, final_evidence="auto", *, state="delivered"):
        rnd = make_round(report_writable=False, final_evidence=final_evidence, state=state)
        rnd["report_remote_unreachable"] = True
        rnd["completion_evidence_policy"] = "report_or_final"
        return rnd

    def _remote_policy(self, final_evidence="auto", **kw):
        pol = base_policy(
            report_writable=False, binding="final_message_token",
            final_evidence=final_evidence, report_remote_unreachable=True,
            completion_evidence_policy="report_or_final",
        )
        pol.update(kw)
        return pol

    def _screen(self):
        return {
            "valid": True, "text": "FLEET FINAL RESULT\nremote final screen", "complete": True,
            "stable": True, "blocked": False, "error": False, "lines": 300,
            "captured_at": "2026-12-17T00:00:05Z", "sha256": "e" * 64, "truncated": False,
            "degraded": True, "how": "screen",
        }

    def test_remote_auto_is_advisory_tier1_attention(self):
        rnd = self._remote_round("auto")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        d = evaluate_round_settlement(rnd, obs, self._remote_policy("auto"))
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "remote_final_evidence_unavailable")
        self.assertFalse(d["wake"])
        self.assertEqual((d.get("details") or {}).get("completion_evidence_policy"), "report_or_final")

    def test_remote_auto_ignores_local_transcript_candidate(self):
        rnd = self._remote_round("auto")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["transcript_final"] = {
            "valid": True, "text": "should not bind remotely", "complete": True,
            "token_ok_for_ack": True, "message_epoch": 2000.0,
            "reason": "transcript_final",
            "provenance": {"source_path": "/tmp/fake", "session_id": "s", "message_ts": "2026-12-17T00:00:02Z",
                           "how": "transcript_final", "complete": True, "lines": 1,
                           "sha256": "f" * 64, "bytes": 10, "redacted": False, "truncated": False},
        }
        d = evaluate_round_settlement(rnd, obs, self._remote_policy("auto"))
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "remote_final_evidence_unavailable")
        self.assertFalse(d["wake"])

    def test_remote_strict_requires_report_with_wake(self):
        rnd = self._remote_round("strict")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        d = evaluate_round_settlement(rnd, obs, self._remote_policy("strict"))
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "report_required_unwritable")
        self.assertTrue(d["wake"])
        self.assertEqual(d["wake_kind"], "report_required_unwritable")

    def test_remote_screen_requires_explicit_allow_and_never_autoacks(self):
        rnd = self._remote_round("screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["screen_final"] = self._screen()
        pol = self._remote_policy("screen", auto_ack_capable=True)
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["reason"], "screen_evidence_requires_explicit_settle")
        pol["allow_screen_settle"] = True
        d = evaluate_round_settlement(rnd, obs, pol)
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["evidence_grade"], "screen_final")
        self.assertFalse(d["auto_ack"])

    def test_remote_screen_invalid_stable_becomes_no_result_capture(self):
        rnd = self._remote_round("screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="idle")
        obs["screen_final_invalid"] = {
            "reason": "incomplete", "complete": False, "blocked": False,
            "error": False, "elapsed": 2.0, "stable": True,
        }
        d = evaluate_round_settlement(
            rnd, obs, self._remote_policy("screen", allow_screen_settle=True),
        )
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "no_result_capture")
        self.assertTrue(d["wake"])
        self.assertEqual(d["wake_kind"], "no_result_capture")

    def test_remote_close_auto_is_advisory_attention(self):
        rnd = self._remote_round("auto")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        d = evaluate_round_settlement(rnd, obs, self._remote_policy("auto"))
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "remote_final_evidence_unavailable")
        self.assertFalse(d["wake"])

    def test_remote_close_screen_without_capture_attention_wake(self):
        rnd = self._remote_round("screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        d = evaluate_round_settlement(
            rnd, obs, self._remote_policy("screen", allow_screen_settle=True),
        )
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["outcome"], "no_result_capture")
        self.assertTrue(d["wake"])

    def test_remote_close_screen_unchanged_content_is_tier1_needs_confirmation(self):
        rnd = self._remote_round("screen")
        sf = self._screen()
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        obs["screen_final"] = sf
        d = evaluate_round_settlement(
            rnd, obs,
            self._remote_policy(
                "screen", allow_screen_settle=True,
                previous_canonical_sha256=canonical_body_sha256(sf["text"]),
                has_previous_archive=True,
            ),
        )
        self.assertEqual(d["action"], "attention")
        self.assertEqual(d["terminal_state"], "needs_confirmation")
        self.assertEqual(d["outcome"], "pane_closed_mid_round")
        self.assertEqual(d["reason"], "content_unchanged")
        self.assertFalse(d["wake"])
        self.assertIsNone(d["wake_kind"])

    def test_remote_close_screen_preclose_capture_settles_on_close(self):
        rnd = self._remote_round("screen")
        obs = live_obs(report_obs(None, exists=False, non_empty=False), live_status="exited")
        obs["close"] = close_obs(elapsed=9.0)
        obs["screen_final"] = self._screen()
        d = evaluate_round_settlement(
            rnd, obs, self._remote_policy("screen", allow_screen_settle=True),
        )
        self.assertEqual(d["action"], "settle")
        self.assertEqual(d["outcome"], "settled_on_close")
        self.assertEqual(d["evidence_grade"], "screen_final")
        self.assertFalse(d["auto_ack"])


class TerminalAndSteerTests(unittest.TestCase):
    def test_already_terminal_is_terminal_noop(self):
        rnd = make_round(state="settled")
        d = evaluate_round_settlement(rnd, {}, base_policy())
        self.assertEqual(d["action"], "terminal")
        self.assertEqual(d["outcome"], "settled")
        self.assertFalse(d["auto_ack"])

    def test_steer_ambiguous_needs_confirmation(self):
        rnd = make_round()
        obs = live_obs(report_obs(valid_report()), steer=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "needs_confirmation")
        self.assertEqual(d["outcome"], "steer_ambiguous")
        self.assertFalse(d["wake"])

    def test_steer_requested_waits_until_outcome_recorded(self):
        rnd = make_round()
        obs = live_obs(report_obs(valid_report()), steer_requested=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["reason"], "steer_request_in_progress")
        self.assertFalse(d["settled"])

    def test_steer_requested_stale_needs_confirmation(self):
        rnd = make_round()
        obs = live_obs(report_obs(valid_report()), steer_requested=True, steer_requested_stale=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "needs_confirmation")
        self.assertEqual(d["outcome"], "steer_ambiguous")

    def test_identity_changed_needs_confirmation(self):
        rnd = make_round()
        obs = live_obs(report_obs(valid_report()), identity_changed=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "needs_confirmation")
        self.assertEqual(d["reason"], "session_identity_changed")

    def test_stopped_or_session_closed_never_wakes(self):
        rnd = make_round()
        obs = live_obs(report_obs(valid_report()), stopped=True)
        d = evaluate_round_settlement(rnd, obs, base_policy())
        self.assertEqual(d["action"], "session_closed")
        self.assertFalse(d["wake"])


if __name__ == "__main__":
    unittest.main()

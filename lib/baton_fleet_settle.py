"""Canonical pure round settlement evaluator (`canonical-v1`).

All settlement paths (live settle, close grace, queue advance, auto-ACK,
evidence grade) share this evaluator.  It performs no I/O and has no clock
dependency beyond fields supplied in the observation/policy documents.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from baton_fleet_state import (
    DEFAULT_QUIET_SECONDS,
    TERMINAL_ROUND_STATES,
)

HEAD_RE = re.compile(r"^\s*<!--\s*baton-round\s*:\s*(\d+)\s+([A-Za-z0-9_-]+)\s*-->\s*$")
TAIL_RE = re.compile(r"^\s*<!--\s*baton-round-end\s*:\s*(\d+)\s+([A-Za-z0-9_-]+)\s*-->\s*$")
ANY_MARKER_RE = re.compile(r"^\s*<!--\s*baton-round(?:-end)?\b")
TOKEN_RE_ANY = re.compile(r"baton-round(?:-end)?\s*:\s*(\d+)\s+([A-Za-z0-9_-]+)")

MIN_QUIET_STABLE_SECONDS = 2.0
MIN_CLOSE_SAMPLES = 2
MAX_HEAD_MARKER_LINE_INDEX = 2  # first 3 non-empty lines (0-based index <= 2)
CLOSE_FAIL_FAST_SECONDS = 0.5
QUIET_CLOSE_REASONS = ("killed", "exited")


def canonical_body_sha256(text: str) -> str:
    """Digest of report body with round token markers removed (stable across token rewrites)."""
    body = strip_round_markers(text or "")
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def strip_round_markers(text: str) -> str:
    lines = (text or "").splitlines()
    kept: List[str] = []
    for line in lines:
        if HEAD_RE.match(line) or TAIL_RE.match(line):
            continue
        kept.append(line)
    out = "\n".join(kept)
    if (text or "").endswith("\n") and kept:
        out += "\n"
    return out.lstrip("\n") if kept else ""


def parse_round_tokens(text: str, round_num: int, delivery_id: str) -> Dict[str, Any]:
    """Inspect round markers in a report or final message.

    Returns a structured token status:
      valid         matching head marker in the first 3 non-empty lines (and
                    any trailing end marker matches)
      missing       no marker lines at all
      stale         markers exist only for an older round
      mismatch      same round, different delivery id
      conflict      mix of current/other or future markers, or differing tail
      malformed     marker-like line is not a well-formed standalone marker,
                    or matching head marker is not within first 3 non-empty lines
      half_written  matching end marker exists but matching head marker missing
    """
    raw_lines = (text or "").splitlines()
    non_empty_idx = 0
    markers: List[Dict[str, Any]] = []
    malformed = False
    head: Optional[Dict[str, Any]] = None
    tail: Optional[Dict[str, Any]] = None
    matching_head_lines: List[int] = []
    matching_tail_lines: List[int] = []
    for idx, line in enumerate(raw_lines):
        is_non_empty = bool(line.strip())
        ordinal = non_empty_idx if is_non_empty else -1
        if is_non_empty:
            non_empty_idx += 1
        hm = HEAD_RE.match(line)
        tm = TAIL_RE.match(line)
        if hm:
            item = {"kind": "head", "round": int(hm.group(1)), "delivery_id": hm.group(2), "line": idx, "non_empty_ordinal": ordinal}
            markers.append(item)
            if item["round"] == int(round_num) and item["delivery_id"] == str(delivery_id):
                matching_head_lines.append(idx)
                if ordinal <= MAX_HEAD_MARKER_LINE_INDEX and head is None:
                    head = item
            continue
        if tm:
            item = {"kind": "tail", "round": int(tm.group(1)), "delivery_id": tm.group(2), "line": idx, "non_empty_ordinal": ordinal}
            markers.append(item)
            if item["round"] == int(round_num) and item["delivery_id"] == str(delivery_id):
                matching_tail_lines.append(idx)
                if tail is None:
                    tail = item
            continue
        if ANY_MARKER_RE.match(line):
            malformed = True
            continue
        # marker-like text embedded in a prose line is malformed only when it
        # looks like a complete marker comment, otherwise it can be legitimate.
        if "<!-- baton-round" in line and "-->" in line:
            malformed = True

    if not markers and not malformed:
        return {
            "status": "missing", "head": None, "tail": None, "markers": [],
            "head_valid": False, "tail_valid": False, "issues": ["no_round_marker"],
        }

    issues: List[str] = []
    other_rounds = [m for m in markers if m["round"] != int(round_num)]
    same_round_other_id = [m for m in markers if m["round"] == int(round_num) and m["delivery_id"] != str(delivery_id)]
    mismatched_tails = [m for m in markers if m["kind"] == "tail" and m["round"] == int(round_num) and m["delivery_id"] == str(delivery_id) and m is not tail]
    has_current = bool(matching_head_lines or matching_tail_lines)

    if malformed and not has_current:
        status = "malformed"; issues.append("malformed_round_marker")
    elif other_rounds:
        older = [m for m in other_rounds if m["round"] < int(round_num)]
        newer = [m for m in other_rounds if m["round"] > int(round_num)]
        if newer or (has_current and older) or (older and same_round_other_id):
            status = "conflict"; issues.append("conflicting_round_markers")
        elif older and not has_current:
            status = "stale"; issues.append("stale_round_marker")
        elif same_round_other_id:
            status = "conflict"; issues.append("conflicting_delivery_markers")
        else:
            status = "conflict"; issues.append("conflicting_round_markers")
    elif same_round_other_id:
        status = "mismatch"; issues.append("delivery_id_mismatch")
    elif malformed:
        status = "malformed"; issues.append("malformed_round_marker")
    elif matching_head_lines and not head:
        status = "malformed"; issues.append("head_marker_not_in_first_3_lines")
    elif head and tail and (tail["line"] <= head["line"] or mismatched_tails):
        status = "conflict"; issues.append("tail_marker_conflict")
    elif head:
        status = "valid"
    elif matching_tail_lines:
        status = "half_written"; issues.append("tail_marker_without_head")
    elif markers:
        # markers only for other rounds handled above; defensive fallback
        status = "conflict"; issues.append("unclassified_round_marker")
    else:
        status = "missing"

    return {
        "status": status,
        "head": head,
        "tail": tail,
        "markers": markers,
        "head_valid": bool(head) and status == "valid",
        "tail_valid": bool(tail) and status == "valid",
        "issues": issues,
    }


def _report_evidence(round_doc: Dict[str, Any], obs: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluate report_token binding. Returns evidence dict for the main state machine."""
    report = obs.get("report") or {}
    token_policy = str(policy.get("token_policy") or "preferred")
    round_num = int(round_doc.get("round") or policy.get("round") or 0)
    delivery_id = str(round_doc.get("delivery_id") or policy.get("delivery_id") or "")
    text = report.get("text")
    exists = bool(report.get("exists"))
    non_empty = bool(report.get("non_empty"))
    digest = report.get("sha256") or report.get("digest")
    baseline_sha = (round_doc.get("report") or {}).get("baseline_sha256")
    baseline_exists = bool((round_doc.get("report") or {}).get("baseline_exists"))
    digest_changed = bool(digest) and (digest != baseline_sha or (not baseline_exists and baseline_sha is None))
    if baseline_exists and baseline_sha is None:
        digest_changed = True

    quiet = obs.get("quiet") or {}
    samples = quiet.get("samples") or []
    stable_seconds = float(quiet.get("stable_seconds") or 0.0)
    quiet_seconds = float(policy.get("quiet_seconds") or DEFAULT_QUIET_SECONDS)
    hashes = [str(s.get("sha256") or s.get("digest") or "") for s in samples if isinstance(s, dict)]
    stable = bool(quiet.get("stable"))
    if len(hashes) >= 2 and hashes[-1] and hashes[-1] == hashes[-2] and stable_seconds >= quiet_seconds:
        stable = True
    complete_samples = all(
        isinstance(s, dict) and s.get("sha256") and s.get("size") is not None and s.get("mtime_ns") is not None
        for s in samples[-2:]
    ) if len(samples) >= 2 else False

    out: Dict[str, Any] = {
        "exists": exists, "non_empty": non_empty, "digest": digest,
        "digest_changed": digest_changed, "stable": stable,
        "stable_seconds": stable_seconds, "quiet_seconds": quiet_seconds,
        "complete_samples": complete_samples, "baseline_sha256": baseline_sha,
        "samples_count": len(samples),
    }
    if not exists or not non_empty:
        absent_stable = float(report.get("absent_stable_seconds") or obs.get("absent_stable_seconds") or 0.0)
        out.update({
            "kind": "absent", "token_status": "missing",
            "absent_stable": absent_stable >= quiet_seconds,
        })
        return out
    if text is None:
        # Caller observed no text (too large/unreadable); cannot validate token.
        out.update({"kind": "unreadable", "token_status": "unknown"})
        return out

    tokens = parse_round_tokens(text, round_num, delivery_id)
    out["tokens"] = tokens
    out["token_status"] = tokens["status"]
    canonical_sha = canonical_body_sha256(text)
    out["canonical_sha256"] = canonical_sha
    previous_canon = policy.get("previous_canonical_sha256")
    content_unchanged = bool(previous_canon) and canonical_sha == str(previous_canon) and bool(policy.get("has_previous_archive"))
    out["content_unchanged"] = content_unchanged
    out["body_non_empty"] = bool(strip_round_markers(text).strip())

    def tokenless_ok() -> bool:
        return bool(out["digest_changed"] and out["stable"] and out["body_non_empty"]
                    and (not previous_canon or not content_unchanged))

    if content_unchanged:
        out.update({"kind": "needs_confirmation", "reason": "content_unchanged"})
        return out
    if token_policy == "off":
        out.update({"kind": "tokenless_ok" if tokenless_ok() else "waiting", "reason": "token_policy_off"})
        return out
    if tokens["status"] == "valid":
        out.update({"kind": "token_valid", "reason": "token_valid"})
        return out
    if tokens["status"] in ("stale", "mismatch", "conflict", "malformed"):
        out.update({"kind": "needs_confirmation", "reason": f"token_{tokens['status']}"})
        return out
    if tokens["status"] == "missing":
        if token_policy == "strict":
            out.update({"kind": "needs_confirmation", "reason": "token_missing_strict"})
            return out
        out.update({"kind": "tokenless_ok" if tokenless_ok() else "waiting", "reason": "token_missing"})
        return out
    if tokens["status"] == "half_written":
        if token_policy == "strict":
            out.update({"kind": "needs_confirmation", "reason": "token_half_written_strict"})
            return out
        out.update({"kind": "tokenless_ok" if tokenless_ok() else "waiting", "reason": "token_half_written"})
        return out
    out.update({"kind": "waiting", "reason": f"token_{tokens['status']}"})
    return out


def _transcript_evidence(round_doc: Dict[str, Any], obs: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    tf = obs.get("transcript_final") or {}
    if not isinstance(tf, dict) or not tf:
        return {"kind": "absent", "reason": "no_transcript_final"}
    valid = bool(tf.get("valid", bool(tf.get("text") and tf.get("source_path") and tf.get("session_id") and tf.get("message_ts"))))
    if not valid or not str(tf.get("text") or "").strip():
        return {"kind": "absent", "reason": "invalid_transcript_final", "details": tf}
    text = str(tf.get("text") or "")
    canonical_sha = canonical_body_sha256(text)
    previous_canon = policy.get("previous_canonical_sha256")
    if previous_canon and policy.get("has_previous_archive") and canonical_sha == str(previous_canon):
        return {"kind": "needs_confirmation", "reason": "content_unchanged", "canonical_sha256": canonical_sha, "provenance": tf}
    round_num = int(round_doc.get("round") or policy.get("round") or 0)
    delivery_id = str(round_doc.get("delivery_id") or policy.get("delivery_id") or "")
    tokens = parse_round_tokens(text, round_num, delivery_id)
    token_status = tokens["status"]
    token_policy = str(policy.get("token_policy") or "preferred")
    if token_policy != "off":
        if token_status in ("stale", "mismatch", "conflict", "malformed"):
            return {"kind": "needs_confirmation", "reason": f"token_{token_status}", "provenance": tf}
        if token_policy == "strict" and token_status != "valid":
            return {"kind": "needs_confirmation", "reason": f"token_{token_status}_strict", "provenance": tf}
    # Transcript provenance must be current-round: timestamp >= delivery baseline,
    # unique non-empty assistant message containing either token or run_id/worker marker.
    delivered_at = tf.get("delivery_baseline_epoch")
    msg_epoch = tf.get("message_epoch")
    if delivered_at is not None and msg_epoch is not None and float(msg_epoch) + 0.5 < float(delivered_at):
        return {"kind": "absent", "reason": "transcript_too_old", "provenance": tf}
    binding_marker = str(policy.get("run_id") or "") or str(tf.get("run_id") or "")
    worker_name = str(policy.get("worker") or round_doc.get("worker") or "")
    marker_ok = bool(tf.get("marker_match")) or bool(binding_marker and binding_marker in text) or (bool(worker_name) and worker_name in text)
    if token_status != "valid" and not marker_ok and token_policy != "off":
        return {"kind": "absent", "reason": "transcript_marker_missing", "provenance": tf}
    stable = tf.get("stable")
    if stable is None:
        samples = tf.get("samples") or []
        shas = [s.get("sha256") for s in samples if isinstance(s, dict)]
        stable = len(shas) >= 2 and shas[-1] == shas[-2] and bool(shas[-1])
    if not stable:
        return {"kind": "waiting", "reason": "transcript_unstable", "provenance": tf, "canonical_sha256": canonical_sha}
    return {
        "kind": "valid", "reason": "transcript_final", "canonical_sha256": canonical_sha,
        "provenance": tf, "token_status": token_status,
        "token_ok_for_ack": token_policy != "off" and token_status == "valid",
    }


def _screen_evidence(round_doc: Dict[str, Any], obs: Dict[str, Any], policy: Dict[str, Any]) -> Dict[str, Any]:
    sf = obs.get("screen_final") or {}
    if not isinstance(sf, dict) or not sf:
        return {"kind": "absent", "reason": "no_screen_final"}
    if not sf.get("complete") or sf.get("blocked") or sf.get("error"):
        return {"kind": "waiting", "reason": "screen_incomplete_or_blocked"}
    text = str(sf.get("text") or "")
    if not text.strip():
        return {"kind": "absent", "reason": "screen_empty"}
    canonical_sha = canonical_body_sha256(text)
    previous_canon = policy.get("previous_canonical_sha256")
    if previous_canon and policy.get("has_previous_archive") and canonical_sha == str(previous_canon):
        return {"kind": "needs_confirmation", "reason": "content_unchanged"}
    stable = bool(sf.get("stable"))
    if not stable:
        return {"kind": "waiting", "reason": "screen_unstable"}
    return {
        "kind": "valid", "reason": "screen_final", "canonical_sha256": canonical_sha,
        "provenance": {
            "source_path": None, "session_id": None, "message_ts": sf.get("captured_at"),
            "how": "screen", "complete": True, "lines": sf.get("lines"),
            "sha256": sf.get("sha256"), "bytes": len(text.encode("utf-8")), "redacted": False,
            "truncated": bool(sf.get("truncated")), "degraded": True,
        },
        "token_ok_for_ack": False,
    }


def _auto_ack_allowed(policy: Dict[str, Any], obs: Dict[str, Any], *, token_ok_for_ack: bool,
                      evidence_grade: str, digest_ok: bool) -> bool:
    if policy.get("report_remote_unreachable") or obs.get("report_remote_unreachable"):
        return False
    if not policy.get("auto_ack_capable"):
        return False
    if not policy.get("reported_status", True):
        return False
    if policy.get("steer") or obs.get("steer") or obs.get("steer_ambiguous"):
        return False
    if obs.get("host_restarted") or obs.get("host_suspended"):
        return False
    if obs.get("stopped") or obs.get("session_closed") or obs.get("delivery_unknown"):
        return False
    if obs.get("delivery_failed") or obs.get("superseded"):
        return False
    if obs.get("session_abnormal"):
        return False
    if obs.get("working") or obs.get("blocked_or_error"):
        return False
    if not digest_ok:
        return False
    if evidence_grade == "screen_final":
        return False
    if evidence_grade == "report":
        return bool(token_ok_for_ack)
    if evidence_grade == "transcript_final":
        return bool(token_ok_for_ack)
    return False


def _base_result(round_doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schema": 1,
        "round": int(round_doc.get("round") or 0),
        "delivery_id": round_doc.get("delivery_id"),
        "worker": round_doc.get("worker"),
        "action": "wait",
        "settled": False,
        "terminal_state": None,
        "outcome": None,
        "evidence_grade": "none",
        "reason": "",
        "auto_ack": False,
        "binding_used": None,
        "report_digest": None,
        "started": False,
        "wake": False,
        "wake_kind": None,
        "session_abnormal": False,
        "details": {},
    }


def evaluate_round_settlement(
    round_doc: Dict[str, Any],
    observation: Optional[Dict[str, Any]] = None,
    policy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Pure canonical evaluation of one active round.

    Returns a decision document describing whether to wait, keep a close
    candidate alive, settle (and optionally auto-ACK in the same commit), or
    raise a needs_confirmation/attention terminal state.
    """
    obs = dict(observation or {})
    pol = dict(policy or {})
    res = _base_result(round_doc)
    current_state = str(round_doc.get("state") or "delivered")
    if current_state in TERMINAL_ROUND_STATES:
        res.update({
            "action": "terminal", "settled": current_state in ("settled", "settled_on_close"),
            "terminal_state": current_state, "outcome": round_doc.get("outcome") or current_state,
            "evidence_grade": round_doc.get("evidence_grade") or "none",
            "reason": "already_terminal", "auto_ack": False,
        })
        return res

    # Explicit lifecycle stops are never completion evidence and never wake the coordinator.
    if obs.get("stopped") or obs.get("session_closed"):
        res.update({
            "action": "session_closed", "terminal_state": "session_closed",
            "outcome": "session_closed", "reason": "session_closed",
            "wake": False, "settled": False,
        })
        return res

    if obs.get("host_restarted"):
        res.update({
            "action": "attention", "terminal_state": "unconfirmed",
            "outcome": "host_restarted", "reason": "host_restarted",
            "wake": True, "wake_kind": "host_restarted",
        })
        return res

    if obs.get("host_suspended"):
        res.update({
            "action": "wait", "reason": "host_suspended_requiring_reconcile",
            "details": {"samples_discarded": True},
        })
        return res

    started = bool(obs.get("delivery_started")) or bool(obs.get("start_evidence"))
    res["started"] = started
    if not started and obs.get("delivery_unknown"):
        elapsed = float(obs.get("delivery_unknown_elapsed") or 0.0)
        grace = float(pol.get("delivery_unknown_grace_seconds") or 30.0)
        if elapsed >= grace:
            res.update({
                "action": "attention", "terminal_state": "attention",
                "outcome": "delivery_unknown", "reason": "delivery_unknown_after_grace",
                "wake": True, "wake_kind": "delivery_unknown",
                "details": {"elapsed": elapsed, "grace": grace},
            })
        else:
            res.update({"action": "wait", "reason": "delivery_unknown_within_grace"})
        return res

    if obs.get("steer_requested") and not obs.get("steer_requested_stale"):
        # A mid-turn steer send is in flight. Hold evaluation until its outcome
        # is recorded (delivered -> ambiguous, failed -> marker removed) rather
        # than prematurely classifying the round as steer_ambiguous.
        res.update({"action": "wait", "reason": "steer_request_in_progress"})
        return res
    if obs.get("steer") or obs.get("steer_ambiguous") or obs.get("steer_requested"):
        res.update({
            "action": "needs_confirmation", "terminal_state": "needs_confirmation",
            "outcome": "steer_ambiguous", "reason": "steer_ambiguous",
            "wake": False,
        })
        return res
    if obs.get("identity_changed") or obs.get("session_changed"):
        res.update({
            "action": "needs_confirmation", "terminal_state": "needs_confirmation",
            "outcome": "needs_confirmation", "reason": "session_identity_changed",
            "wake": False,
        })
        return res

    remote_round = bool(
        pol.get("report_remote_unreachable")
        or round_doc.get("report_remote_unreachable")
        or obs.get("report_remote_unreachable")
    )
    report_writable = bool(pol.get("report_writable", round_doc.get("report_writable", True))) and not remote_round
    binding = str(pol.get("binding") or round_doc.get("binding") or ("report_token" if report_writable else "final_message_token"))
    final_policy = str(pol.get("final_evidence") or round_doc.get("final_evidence") or "auto")
    token_policy = str(pol.get("token_policy") or round_doc.get("token_policy") or "preferred")
    quiet_seconds = float(pol.get("quiet_seconds") or DEFAULT_QUIET_SECONDS)
    live_status = str(obs.get("live_status") or "unknown")
    reported_status = bool(pol.get("reported_status", obs.get("reported", True)))
    working = bool(obs.get("working"))
    blocked_or_error = bool(obs.get("blocked_or_error")) or live_status in ("blocked", "error")
    prompt_ready = bool(obs.get("prompt_ready", True))
    close = obs.get("close") or {}
    closed = bool(close.get("closed")) or live_status in ("exited", "missing", "dead")
    close_grace = pol.get("close_grace") or {"enabled": True, "seconds": 8}
    close_enabled = bool(close_grace.get("enabled", True))
    close_grace_seconds = float(close_grace.get("seconds") or 8)
    close_elapsed = float(close.get("elapsed") or obs.get("closed_elapsed") or 0.0)
    natural_completion = bool(close.get("observed_natural_completion"))
    post_close_working = bool(close.get("post_close_working"))
    close_samples = close.get("samples") or []
    close_stable = bool(close.get("stable"))
    close_stable_seconds = float(close.get("stable_seconds") or 0.0)
    close_complete = (len(close_samples) >= MIN_CLOSE_SAMPLES and all(
        isinstance(s, dict) and s.get("sha256") and s.get("size") is not None and s.get("mtime_ns") is not None
        for s in close_samples[-MIN_CLOSE_SAMPLES:]
    ))
    close_q_ok = bool(close_stable and close_complete and close_stable_seconds >= min(quiet_seconds, MIN_QUIET_STABLE_SECONDS))
    close_reason = str(close.get("reason") or "").strip().lower()
    close_exit_code = close.get("exit_code")
    close_signal = close.get("signal")
    number_exit = isinstance(close_exit_code, (int, float)) and not isinstance(close_exit_code, bool)
    zero_exit = bool(number_exit and int(close_exit_code) == 0 and close_signal is None)
    nonzero_exit = bool(
        number_exit and int(close_exit_code) != 0 and close_signal is None
        and close_reason in ("", "exited", "killed")
    )
    quiet_exit = bool(zero_exit and close_reason in ("",) + QUIET_CLOSE_REASONS)
    close_fail_fast_seconds = min(CLOSE_FAIL_FAST_SECONDS, max(0.0, close_grace_seconds / 4.0))

    # ---- compute evidence for either live settle or close settle ----------
    evidence: Dict[str, Any]
    if binding == "report_token" or report_writable:
        evidence = _report_evidence(round_doc, obs, {**pol, "token_policy": token_policy})
    elif remote_round:
        # Remote workers cannot expose a local transcript or report file.
        if final_policy == "strict":
            evidence = {"kind": "attention", "reason": "report_required_unwritable"}
        elif final_policy == "screen":
            evidence = _screen_evidence(round_doc, obs, {**pol, "token_policy": token_policy})
            if evidence.get("kind") == "absent":
                evidence = {"kind": "waiting", "reason": "screen_final_pending"}
        else:
            evidence = {"kind": "remote_unavailable", "reason": "remote_final_evidence_unavailable"}
    else:
        if final_policy == "strict":
            evidence = {"kind": "attention", "reason": "report_required_unwritable"}
        elif final_policy == "screen":
            evidence = _screen_evidence(round_doc, obs, {**pol, "token_policy": token_policy})
            if evidence.get("kind") == "absent":
                # explicit screen mode may use transcript_final only if clearly present? No: screen only.
                evidence = {"kind": "waiting", "reason": "screen_final_pending"}
        else:
            evidence = _transcript_evidence(round_doc, obs, {**pol, "token_policy": token_policy})

    report_digest = evidence.get("digest") or (obs.get("report") or {}).get("sha256") or (obs.get("report") or {}).get("digest")
    if report_digest:
        res["report_digest"] = report_digest

    # ---- close path --------------------------------------------------------
    if closed:
        if not close_enabled:
            if not started:
                res.update({
                    "action": "attention", "terminal_state": "unconfirmed",
                    "outcome": "unconfirmed", "reason": "closed_without_start_evidence_no_grace",
                    "wake": False, "wake_kind": None,
                })
            else:
                res.update({
                    "action": "attention", "terminal_state": "attention",
                    "outcome": "pane_closed_mid_round", "reason": "pane_closed_close_grace_disabled",
                    "wake": True, "wake_kind": "pane_closed_mid_round",
                })
            return res

        def close_attention(reason: str, *, outcome: str = "pane_closed_mid_round",
                            terminal_state: str = "attention", wake: bool = True,
                            details: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            info: Dict[str, Any] = {
                "failure_reason": reason, "close_elapsed": close_elapsed,
                "grace": close_grace_seconds, "reason": close.get("reason"),
                "exit_code": close.get("exit_code"), "signal": close.get("signal"),
            }
            if remote_round:
                info.update({
                    "report_remote_unreachable": True,
                    "completion_evidence_policy": str(
                        pol.get("completion_evidence_policy")
                        or round_doc.get("completion_evidence_policy")
                        or "report_or_final"
                    ),
                    "final_evidence": final_policy,
                })
            if isinstance(obs.get("screen_final_invalid"), dict) and obs.get("screen_final_invalid"):
                info["screen_final_invalid"] = obs.get("screen_final_invalid")
            if details:
                info.update(details)
            res.update({
                "action": "attention", "terminal_state": terminal_state,
                "outcome": outcome, "reason": reason,
                "wake": wake, "wake_kind": outcome if wake else None,
                "details": info,
            })
            return res

        if not started:
            # No start evidence anywhere: never success on close. Tier 1 (no wake).
            if close_elapsed >= close_grace_seconds:
                return close_attention("pane_closed_without_start_evidence", outcome="unconfirmed",
                                       terminal_state="unconfirmed", wake=False)
            res.update({
                "action": "close_candidate", "reason": "awaiting_start_evidence_before_close",
                "details": {"close_elapsed": close_elapsed, "grace": close_grace_seconds},
            })
            return res

        if post_close_working:
            return close_attention("post_close_working_invalidated_evidence")

        # Observe natural completion before `finished` for report-bound workers.
        # Structural unwritable workers may use transcript_final / screen_final as
        # close evidence (already captured by the caller).
        structural_unwritable = not report_writable
        if structural_unwritable and final_policy == "strict":
            # Explicit strict (unwritable) demands a report: Tier 2 wake.
            return close_attention("report_required_unwritable", outcome="report_required_unwritable")
        if remote_round and final_policy == "auto":
            # No bindable local transcript or remote report exists: advisory
            # Tier-1 attention (never a Tier-2 wake, never settle/auto-ACK).
            if close_elapsed < close_fail_fast_seconds:
                res.update({
                    "action": "close_candidate", "reason": "remote_final_evidence_unavailable",
                    "details": {"close_elapsed": close_elapsed,
                                "report_remote_unreachable": True},
                })
                return res
            return close_attention(
                "remote_final_evidence_unavailable",
                outcome="remote_final_evidence_unavailable",
                wake=False,
            )
        if remote_round and final_policy == "screen" and evidence.get("kind") == "needs_confirmation":
            # Unchanged content requires human confirmation (Tier 1), not a
            # Tier-2 capture failure: the capture itself succeeded.
            return close_attention(
                str(evidence.get("reason") or "needs_confirmation"),
                terminal_state="needs_confirmation",
                wake=False,
            )
        if remote_round and final_policy == "screen" and evidence.get("kind") not in ("valid", "needs_confirmation"):
            # Explicit remote screen mode with no complete stable pre-close
            # capture: attention, never settle.  This is a special escalation.
            if close_elapsed < close_fail_fast_seconds:
                res.update({
                    "action": "close_candidate", "reason": "no_result_capture",
                    "details": {"close_elapsed": close_elapsed,
                                "report_remote_unreachable": True},
                })
                return res
            return close_attention("no_result_capture", outcome="no_result_capture", wake=True)
        close_evidence_ok = natural_completion or (
            structural_unwritable and binding != "report_token" and evidence.get("kind") == "valid"
        )

        # Exit mapping (B-strict, decision 2):
        #  * reason=killed|exited (+ no signal) with exit_code 0 -> quiet close path;
        #  * non-zero exit with intact completion evidence -> settle but mark session
        #    abnormal, never auto-ACK, and raise a wake;
        #  * signaled/holder_lost/server_stop/host_shutdown/unknown -> never quiet,
        #    fail closed to attention.
        if not quiet_exit and not nonzero_exit:
            return close_attention(
                f"close_exit_not_quiet:{close_reason or close_exit_code}",
                details={"not_quiet_exit": True},
            )

        success_ready = False
        failure_reason = ""
        evidence_grade = "none"
        token_ok_for_ack = False
        evidence_kind = str(evidence.get("kind") or "")
        if close_evidence_ok:
            if binding == "report_token" or report_writable:
                if evidence_kind == "token_valid":
                    if not evidence.get("digest_changed"):
                        failure_reason = "report_stale"
                    else:
                        success_ready = True
                        evidence_grade = "report"
                        token_ok_for_ack = token_policy != "off"
                elif evidence_kind == "tokenless_ok":
                    success_ready = True
                    evidence_grade = "report"
                    token_ok_for_ack = False
                elif evidence_kind == "needs_confirmation":
                    failure_reason = str(evidence.get("reason") or "needs_confirmation")
                elif evidence_kind == "absent":
                    failure_reason = "report_missing_or_empty_on_close"
                elif evidence_kind == "waiting":
                    failure_reason = "report_not_stable_on_close"
                else:
                    failure_reason = "report_evidence_missing_on_close"
            else:
                if final_policy == "strict":
                    failure_reason = "report_required_unwritable"
                elif evidence_kind == "valid":
                    success_ready = True
                    evidence_grade = "screen_final" if final_policy == "screen" else "transcript_final"
                    token_ok_for_ack = bool(evidence.get("token_ok_for_ack"))
                elif evidence_kind == "needs_confirmation":
                    failure_reason = str(evidence.get("reason") or "needs_confirmation")
                elif evidence_kind == "waiting":
                    failure_reason = str(evidence.get("reason") or "evidence_not_stable_on_close")
                else:
                    failure_reason = "transcript_final_unavailable_on_close"
        else:
            failure_reason = "no_natural_completion_before_close"

        structural_binding = (not report_writable) and binding != "report_token"
        if success_ready and not close_q_ok and not structural_binding:
            # Structural bindings (transcript_final / screen_final) already
            # require evidence stability; there is no report file to sample.
            if close_elapsed < close_grace_seconds:
                res.update({
                    "action": "close_candidate",
                    "reason": "awaiting_complete_stable_close_samples",
                    "evidence_grade": evidence_grade,
                    "details": {
                        "close_elapsed": close_elapsed, "grace": close_grace_seconds,
                        "stable_seconds": close_stable_seconds, "samples": len(close_samples),
                        "natural_completion": natural_completion,
                    },
                })
                return res
            failure_reason = "close_samples_unstable_or_incomplete"
            success_ready = False

        if success_ready:
            abnormal = bool(nonzero_exit)
            ack_obs = dict(obs)
            if abnormal:
                ack_obs["session_abnormal"] = True
            ack = _auto_ack_allowed(
                pol, ack_obs, token_ok_for_ack=token_ok_for_ack,
                evidence_grade=evidence_grade,
                digest_ok=bool(evidence.get("digest_changed", True)),
            )
            res.update({
                "action": "settle", "settled": True, "terminal_state": "settled_on_close",
                "outcome": "settled_on_close", "evidence_grade": evidence_grade,
                "reason": "settled_on_close", "auto_ack": ack,
                "binding_used": (
                    "tokenless" if not token_ok_for_ack
                    else ("report_token" if binding == "report_token" else binding)
                ),
                "session_abnormal": abnormal,
                "details": {
                    "close_elapsed": close_elapsed, "grace": close_grace_seconds,
                    "stable_seconds": close_stable_seconds, "samples": len(close_samples),
                    "natural_completion": natural_completion,
                    "exit_reason": close.get("reason"), "exit_code": close.get("exit_code"),
                },
            })
            if abnormal:
                res["wake"] = True
                res["wake_kind"] = "pane_closed_nonzero_exit"
            return res

        if failure_reason in (
            "token_stale", "token_mismatch", "token_conflict", "token_malformed",
            "token_missing_strict", "token_half_written_strict", "content_unchanged",
        ):
            res.update({
                "action": "attention", "terminal_state": "needs_confirmation",
                "outcome": "pane_closed_mid_round", "reason": failure_reason,
                "wake": False, "wake_kind": None,
                "details": {"failure_reason": failure_reason, "close_elapsed": close_elapsed},
            })
            return res
        if failure_reason in (
            "report_missing_or_empty_on_close", "no_natural_completion_before_close",
            "report_stale",
        ):
            # Obvious failure: fail fast, do not wait the full grace window.
            if close_elapsed < close_fail_fast_seconds:
                res.update({"action": "close_candidate", "reason": failure_reason,
                            "details": {"close_elapsed": close_elapsed}})
                return res
            return close_attention(failure_reason)
        if failure_reason == "report_required_unwritable":
            return close_attention(failure_reason, outcome="report_required_unwritable")
        if close_elapsed < close_grace_seconds:
            res.update({
                "action": "close_candidate", "reason": failure_reason or "close_failure_pending",
                "details": {"close_elapsed": close_elapsed, "grace": close_grace_seconds},
            })
            return res
        return close_attention(failure_reason or "pane_closed_mid_round")

    # ---- normal live path --------------------------------------------------
    if not started:
        res.update({"action": "wait", "reason": "awaiting_delivery_start"})
        return res

    if blocked_or_error:
        res.update({"action": "wait", "reason": "worker_blocked_or_error"})
        return res

    if working:
        res.update({"action": "wait", "reason": "worker_working"})
        return res

    if not reported_status:
        # Non-OSC worker: delivery confirmed + prompt-ready + Q stable.
        if not prompt_ready:
            res.update({"action": "wait", "reason": "non_osc_prompt_not_ready"})
            return res
        if live_status not in ("idle", "done", "ready", "prompt_ready", "live", "unknown"):
            res.update({"action": "wait", "reason": f"non_osc_status_{live_status}"})
            return res
    else:
        # OSC-reported worker: only settle at idle/done (never while working/blocked/error).
        if live_status not in ("idle", "done"):
            res.update({"action": "wait", "reason": f"worker_status_{live_status}"})
            return res

    if final_policy == "screen":
        sf_inv = obs.get("screen_final_invalid") if isinstance(obs.get("screen_final_invalid"), dict) else {}
        if sf_inv and (bool(sf_inv.get("stable"))
                       or float(sf_inv.get("elapsed") or 0.0) >= quiet_seconds):
            res.update({
                "action": "attention", "terminal_state": "attention",
                "outcome": "no_result_capture", "reason": "no_result_capture",
                "wake": True, "wake_kind": "no_result_capture",
                "details": {
                    "screen_final_invalid": sf_inv,
                    "report_remote_unreachable": remote_round,
                    "completion_evidence_policy": str(
                        pol.get("completion_evidence_policy")
                        or round_doc.get("completion_evidence_policy")
                        or ("report_or_final" if remote_round else "report")
                    ),
                },
            })
            return res

    if remote_round and final_policy == "auto":
        # Remote default evidence mode: the worker completed (status gating
        # above), but neither local transcript nor remote report is bindable.
        # Record advisory Tier-1 attention with diagnostic metadata only.
        res.update({
            "action": "attention", "terminal_state": "attention",
            "outcome": "remote_final_evidence_unavailable",
            "reason": "remote_final_evidence_unavailable",
            "wake": False, "wake_kind": None,
            "details": {
                "report_remote_unreachable": True,
                "completion_evidence_policy": "report_or_final",
                "final_evidence": "auto",
            },
        })
        return res

    ev_kind = evidence.get("kind")
    if ev_kind == "needs_confirmation":
        res.update({
            "action": "needs_confirmation", "terminal_state": "needs_confirmation",
            "outcome": "needs_confirmation", "reason": str(evidence.get("reason") or "needs_confirmation"),
            "wake": False, "details": {"tokens": evidence.get("tokens")},
        })
        return res

    if ev_kind == "attention":
        details: Dict[str, Any] = {}
        if remote_round:
            details.update({
                "report_remote_unreachable": True,
                "completion_evidence_policy": str(
                    pol.get("completion_evidence_policy")
                    or round_doc.get("completion_evidence_policy")
                    or "report_or_final"
                ),
                "final_evidence": final_policy,
            })
        res.update({
            "action": "attention", "terminal_state": "attention",
            "outcome": str(evidence.get("reason") or "attention"),
            "reason": str(evidence.get("reason") or "attention"),
            "wake": True, "wake_kind": str(evidence.get("reason") or "attention"),
            "details": details,
        })
        return res

    if binding == "report_token" or report_writable:
        absent_reason = "report_missing" if not evidence.get("exists") else (
            "report_empty" if not evidence.get("non_empty") else "report_unavailable")
        if ev_kind == "absent":
            if evidence.get("absent_stable"):
                res.update({
                    "action": "attention", "terminal_state": "attention",
                    "outcome": absent_reason, "reason": absent_reason,
                    "wake": True, "wake_kind": absent_reason,
                })
            else:
                res.update({"action": "wait", "reason": "awaiting_report_file"})
            return res
        if ev_kind == "unreadable":
            res.update({"action": "wait", "reason": "report_unreadable"})
            return res
        if not evidence.get("digest_changed"):
            if evidence.get("exists") and evidence.get("non_empty") and evidence.get("stable"):
                res.update({
                    "action": "attention", "terminal_state": "attention",
                    "outcome": "report_stale", "reason": "report_content_unchanged_from_baseline",
                    "wake": True, "wake_kind": "report_stale",
                })
            else:
                res.update({"action": "wait", "reason": "awaiting_report_digest_change"})
            return res
        if ev_kind == "token_valid":
            if not evidence.get("stable"):
                res.update({"action": "wait", "reason": "report_not_quiet_yet"})
                return res
            token_ok = token_policy != "off"
            ack = _auto_ack_allowed(
                pol, obs,
                token_ok_for_ack=token_ok,
                evidence_grade="report",
                digest_ok=bool(evidence.get("digest_changed")),
            )
            res.update({
                "action": "settle", "settled": True, "terminal_state": "settled",
                "outcome": "settled", "evidence_grade": "report",
                "reason": "token_valid", "auto_ack": ack,
                "binding_used": "report_token" if token_ok else "tokenless",
                "details": {"tokens": evidence.get("tokens"), "stable_seconds": evidence.get("stable_seconds")},
            })
            return res
        if ev_kind == "tokenless_ok":
            res.update({
                "action": "settle", "settled": True, "terminal_state": "settled",
                "outcome": "settled", "evidence_grade": "report",
                "reason": str(evidence.get("reason") or "tokenless_degrade"),
                "auto_ack": False, "binding_used": "tokenless",
                "details": {"tokens": evidence.get("tokens"), "stable_seconds": evidence.get("stable_seconds")},
            })
            return res
        res.update({"action": "wait", "reason": str(evidence.get("reason") or "waiting_report_evidence")})
        return res

    # Structural unwritable / transcript binding.
    if ev_kind == "valid":
        evidence_grade = "screen_final" if final_policy == "screen" else "transcript_final"
        if evidence_grade == "screen_final":
            # screen never auto settles (explicit degraded mode); still requires leader explicit request.
            if not pol.get("allow_screen_settle"):
                res.update({"action": "wait", "reason": "screen_evidence_requires_explicit_settle"})
                return res
        token_ok = bool(evidence.get("token_ok_for_ack"))
        ack = _auto_ack_allowed(
            pol, obs, token_ok_for_ack=token_ok,
            evidence_grade=evidence_grade, digest_ok=True,
        )
        res.update({
            "action": "settle", "settled": True, "terminal_state": "settled",
            "outcome": "settled", "evidence_grade": evidence_grade,
            "reason": str(evidence.get("reason") or evidence_grade),
            "auto_ack": ack, "binding_used": binding if token_ok else "tokenless",
            "details": {"provenance": evidence.get("provenance")},
        })
        return res
    if ev_kind == "needs_confirmation":
        res.update({
            "action": "needs_confirmation", "terminal_state": "needs_confirmation",
            "outcome": "needs_confirmation", "reason": str(evidence.get("reason") or "needs_confirmation"),
            "wake": False,
        })
        return res
    if ev_kind == "waiting":
        res.update({"action": "wait", "reason": str(evidence.get("reason") or "awaiting_transcript_final")})
        return res
    # unavailable transcript (default Tier 1 inbox, not Tier 2)
    res.update({
        "action": "wait", "reason": str(evidence.get("reason") or "transcript_final_unavailable"),
        "details": {"tier1_signal": "transcript_unavailable"},
    })
    return res

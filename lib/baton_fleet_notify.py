"""Notification tiers, inbox episodes, and Tier-2 wake delivery (Phase 1G)."""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import pathlib
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from baton_fleet_state import (
    MAX_TIER2_ATTEMPTS_PER_RUN,
    NOTIFY_POLICIES,
    RunPaths,
    SidecarStore,
    TIER2_COALESCE_SECONDS,
    TIER2_MIN_INTERVAL_SECONDS,
    controller_lease_fresh,
    controller_state,
    coordinator_session_fingerprint,
    epoch_from_iso,
    now_epoch,
    now_utc,
    read_controller,
)

TIER2_MESSAGE = "系统只读告警：只做只读核查；不要自动 resend/verify/apply/commit/stop/clean，需要动作先询问用户"


def _notify_test_mode() -> bool:
    return (os.environ.get("BATON_TEST") or "").strip().lower() in ("1", "true", "yes", "on")


def tier2_coalesce_seconds() -> float:
    raw = os.environ.get("BATON_FLEET_TIER2_COALESCE_SECONDS")
    if raw is not None and raw.strip():
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 0.25 if _notify_test_mode() else TIER2_COALESCE_SECONDS


def tier2_min_interval_seconds() -> float:
    raw = os.environ.get("BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS")
    if raw is not None and raw.strip():
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return TIER2_MIN_INTERVAL_SECONDS

TIER2_WAKE_KINDS = frozenset({
    "blocked",
    "error",
    "startup_dialog_stuck",
    "trust_dialog",
    "pane_closed_mid_round",
    "report_missing",
    "report_empty",
    "report_stale",
    "delivery_unknown",
    "pane_closed_nonzero_exit",
    "report_required_unwritable",
    "no_result_capture",
    "steward_degraded",
    "crash_loop",
    "host_restarted",
})

TIER1_ONLY_KINDS = frozenset({
    "settled",
    "settled_on_close",
    "auto_ack",
    "auto_ack_skipped",
    "closed_after_settle",
    "ro_check_unverified",
    "rw_diff",
    "verification_summary",
    "needs_confirmation",
    "transcript_unavailable",
    "session_closed",
    "coordinator_lost_mid_round",
    "coordinator_agent_session_ended",
    "coordinator_lost",
    "unconfirmed",
})

KNOWN_AGENT_COMMANDS = frozenset({
    "claude", "claude-code", "codex", "agy", "antigravity", "grok", "pi", "omp",
    "opencode", "alma", "openbot", "node", "bun", "python", "python3", "aider",
})
SHELL_COMMANDS = frozenset({"zsh", "bash", "sh", "fish", "dash", "tcsh", "csh", "ksh", "tmux", "screen", "ssh"})


def _cmd_basename(argv: Any) -> str:
    if isinstance(argv, (list, tuple)) and argv:
        tok = str(argv[0] or "")
    elif isinstance(argv, str):
        parts = argv.strip().split()
        tok = parts[0] if parts else ""
    else:
        tok = ""
    if "=" in tok and tok.startswith("-"):
        tok = ""
    return pathlib.PurePosixPath(tok).name.lower()


def coordinator_identity_check(info: Any, *, expected_terminal: str = "") -> Dict[str, Any]:
    """Conservative positive coordinator agent-identity check.

    A wrapper shell (`zsh -lic ... claude`) is identified by its foreground
    process, never by the wrapper alone.  A dummy `sleep 14400` coordinator
    (owned_coordinator) or a shell prompt without a live agent is rejected.
    """
    if not isinstance(info, dict):
        return {"ok": False, "reason": "terminal_probe_unparseable"}
    if info.get("state") not in ("live",):
        return {"ok": False, "reason": f"terminal_state:{info.get('state')}"}
    addr = str(info.get("address") or "")
    if expected_terminal and addr and addr != expected_terminal:
        return {"ok": False, "reason": "terminal_mismatch"}
    name = str(info.get("name") or "")
    if name.startswith("flc-"):
        return {"ok": False, "reason": "owned_dummy_coordinator"}
    fg = info.get("foreground")
    fg_cmd = ""
    if isinstance(fg, dict):
        fg_cmd = _cmd_basename(fg.get("argv"))
    status = info.get("status") if isinstance(info.get("status"), dict) else {}
    status_app = str(status.get("app") or "").strip()
    argv = info.get("argv")
    argv_cmd = _cmd_basename(argv)
    # Dummy sleep coordinator explicit rejection.
    if fg_cmd in ("sleep", "tail", "cat"):
        return {"ok": False, "reason": "not_an_agent_session"}
    if fg_cmd in SHELL_COMMANDS:
        return {"ok": False, "reason": "wrapper_shell_not_agent"}
    if fg_cmd in KNOWN_AGENT_COMMANDS or status_app or (bool(fg) and fg_cmd and fg_cmd not in SHELL_COMMANDS):
        # A generic foreground process without status app is only accepted if it
        # is a known agent binary (not an arbitrary shell/pager).
        if not status_app and fg_cmd not in KNOWN_AGENT_COMMANDS:
            return {"ok": False, "reason": "agent_session_unconfirmed"}
        return {
            "ok": True, "reason": "agent_foreground", "foreground": fg_cmd,
            "status_app": status_app, "session_fingerprint": coordinator_session_fingerprint(info),
        }
    if argv_cmd in KNOWN_AGENT_COMMANDS and argv_cmd not in SHELL_COMMANDS:
        return {
            "ok": True, "reason": "agent_argv", "foreground": fg_cmd,
            "status_app": status_app, "session_fingerprint": coordinator_session_fingerprint(info),
        }
    return {"ok": False, "reason": "agent_session_unconfirmed"}


def validate_coordinator_for_tier2(
    paths: RunPaths,
    manifest: Dict[str, Any],
    hc_get: Callable[[str], Any],
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Fail-closed Tier-2 coordinator validation: terminal live + agent identity + fresh lease."""
    if manifest.get("owned_coordinator"):
        return {"ok": False, "reason": "owned_coordinator_no_tier2"}
    parent = str(manifest.get("parent_terminal") or "")
    if not parent:
        return {"ok": False, "reason": "missing_parent_terminal"}
    ctl = read_controller(paths)
    if not ctl:
        return {"ok": False, "reason": "missing_controller_lease"}
    ctl_state = controller_state(ctl)
    if ctl_state != "attached":
        return {"ok": False, "reason": f"controller_state:{ctl_state}", "controller_state": ctl_state}
    terminal = str(ctl.get("coordinator_terminal") or "")
    if not terminal:
        return {"ok": False, "reason": "missing_controller_terminal"}
    adopted_from = ctl.get("adopted_from")
    if not adopted_from and terminal != parent:
        return {"ok": False, "reason": "controller_terminal_mismatch"}
    if not controller_lease_fresh(ctl, now=now):
        return {"ok": False, "reason": "controller_lease_expired"}
    try:
        info = hc_get(terminal)
    except Exception as exc:
        return {"ok": False, "reason": f"terminal_probe_failed:{exc}"}
    ident = coordinator_identity_check(info, expected_terminal=terminal)
    if not ident.get("ok"):
        return {"ok": False, "reason": ident.get("reason") or "coordination_identity_failed"}
    stored_session = str(ctl.get("session_id") or "")
    if stored_session:
        got = str(ident.get("session_fingerprint") or "")
        if not got or got != stored_session:
            return {"ok": False, "reason": "coordinator_session_mismatch"}
    lease = ctl.get("lease") if isinstance(ctl.get("lease"), dict) else {}
    return {
        "ok": True,
        "reason": ident.get("reason"),
        "terminal": terminal,
        "identity": ident,
        "controller_state": ctl_state,
        "lease_id": str(lease.get("id") or ""),
        "session_id": stored_session,
        "session_fingerprint": str(ident.get("session_fingerprint") or ""),
    }


def _next_episode_id(inbox: Dict[str, Any]) -> str:
    return "ep-" + format(len(inbox.get("episodes") or []) + 1, "04d")


def episode_key(run_id: str, worker: Optional[str], round_num: Optional[int], kind: str) -> str:
    return f"{run_id}:{worker or '-'}:{round_num if round_num is not None else '-'}:{kind}"


def record_episode(
    inbox: Dict[str, Any],
    *,
    run_id: str,
    worker: Optional[str],
    round_num: Optional[int],
    kind: str,
    detail: str = "",
    tier: int = 1,
    wake: bool = False,
    delivery_id: Optional[str] = None,
    now: Optional[float] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create/coalesce an inbox episode. Returns the episode record."""
    ts = float(now if now is not None else now_epoch())
    key = episode_key(run_id, worker, round_num, kind)
    episodes = inbox.setdefault("episodes", [])
    index = inbox.setdefault("episode_index", {})
    existing = index.get(key)
    if existing:
        ep = next((e for e in episodes if e.get("episode_id") == existing), None)
        if ep is not None and ep.get("state") == "open":
            last = float(ep.get("last_seen_epoch") or ep.get("first_seen_epoch") or 0)
            if ts - last <= tier2_coalesce_seconds() or tier == 1:
                ep["last_seen"] = now_utc()
                ep["last_seen_epoch"] = ts
                ep["count"] = int(ep.get("count") or 1) + 1
                if detail:
                    ep["detail"] = detail
                if meta:
                    ep.setdefault("meta", {}).update(meta)
                return ep
    ep_id = _next_episode_id(inbox)
    ep = {
        "episode_id": ep_id,
        "key": key,
        "run_id": run_id,
        "worker": worker,
        "round": round_num,
        "delivery_id": delivery_id,
        "kind": kind,
        "tier": int(tier),
        "wake_requested": bool(wake),
        "state": "open",
        "first_seen": now_utc(),
        "first_seen_epoch": ts,
        "last_seen": now_utc(),
        "last_seen_epoch": ts,
        "detail": detail,
        "count": 1,
        "notified": False,
        "meta": dict(meta or {}),
    }
    episodes.append(ep)
    index[key] = ep_id
    return ep


def resolve_episode(inbox: Dict[str, Any], *, run_id: str, worker: Optional[str], round_num: Optional[int], kind: str) -> bool:
    key = episode_key(run_id, worker, round_num, kind)
    ep_id = (inbox.get("episode_index") or {}).get(key)
    for ep in inbox.get("episodes") or []:
        if ep.get("episode_id") == ep_id or ep.get("key") == key:
            if ep.get("state") != "resolved":
                ep["state"] = "resolved"
                ep["resolved_at"] = now_utc()
                return True
    return False


def count_tier2_attempts(inbox: Dict[str, Any]) -> int:
    return sum(
        1 for a in inbox.get("attempts") or []
        if a.get("tier") == 2 and a.get("status") in ("sent_ack", "sent_unknown", "dispatch_failed")
    )


def _episode_attempts(inbox: Dict[str, Any], ep: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [a for a in inbox.get("attempts") or [] if a.get("episode_id") == ep.get("episode_id")]


def plan_tier2_wakes(
    inbox: Dict[str, Any],
    manifest: Dict[str, Any],
    *,
    now: Optional[float] = None,
    pending_events: Sequence[Dict[str, Any]] = (),
    coordinator_unattached: bool = False,
) -> List[Dict[str, Any]]:
    """Plan Tier-2 attempts into inbox (persisting attempts before any send).

    Returns actions with ``status == "pending_send"`` that the caller may
    deliver after releasing the run lock.  Never sends anything itself.
    When ``coordinator_unattached`` is true (controller ended/lost/lease not
    attached), Tier-2 is fully suppressed: every pending event is recorded as
    a Tier-1 inbox episode only and existing open episodes are marked
    ``wake_suppressed`` so they are never sent later by accident.
    """
    ts = float(now if now is not None else now_epoch())
    policy = str(manifest.get("notify_policy") or "attention")
    if policy not in NOTIFY_POLICIES:
        policy = "attention"
    run_id = str(manifest.get("run_id") or "")
    planned: List[Dict[str, Any]] = []
    attempts = inbox.setdefault("attempts", [])

    def queue_attempt(ep: Dict[str, Any], detail: str) -> Optional[Dict[str, Any]]:
        if count_tier2_attempts(inbox) >= MAX_TIER2_ATTEMPTS_PER_RUN:
            ep["wake_suppressed"] = "run_cap_reached"
            return None
        prior = _episode_attempts(inbox, ep)
        if any(a.get("status") in ("sent_ack", "sent_unknown", "pending_send", "sending") for a in prior):
            ep["notified"] = True
            return None
        if prior:
            ep["notified"] = True
            return None
        # Run-level minimum interval between any two Tier-2 wakes.
        prior_all = [
            a for a in attempts
            if a.get("tier") == 2 and a.get("status") in (
                "pending_send", "sending", "sent_ack", "sent_ok", "sent_unknown", "dispatch_failed",
            )
        ]
        if prior_all:
            last_ts = max(
                float(a.get("planned_epoch") or a.get("attempt_epoch") or 0) for a in prior_all
            )
            if ts - last_ts < tier2_min_interval_seconds():
                ep["wake_deferred"] = "min_interval"
                return None
        not_before = ts + tier2_coalesce_seconds()
        attempt = {
            "attempt_id": f"att-{len(attempts) + 1:04d}",
            "episode_id": ep.get("episode_id"),
            "run_id": run_id,
            "worker": ep.get("worker"),
            "round": ep.get("round"),
            "kind": ep.get("kind"),
            "tier": 2,
            "status": "pending_send",
            "planned_at": now_utc(),
            "planned_epoch": ts,
            "not_before_epoch": not_before,
            "message": TIER2_MESSAGE,
            "detail": detail,
        }
        attempts.append(attempt)
        planned.append(attempt)
        ep.pop("wake_deferred", None)
        return attempt

    if policy == "none":
        # local inbox only; no Tier-2 wakes ever.
        return []

    if coordinator_unattached:
        # Tier-2 is fully suppressed while no coordinator agent session owns the
        # run.  Record all pending events in the local inbox (Tier 1) and mark
        # open wake episodes so they are not delivered after a later adopt.
        for ep in inbox.get("episodes") or []:
            if ep.get("state") == "open" and ep.get("wake_requested") and not ep.get("notified"):
                ep["wake_suppressed"] = "coordinator_unattached"
        for ev in pending_events:
            kind = str(ev.get("kind") or "event")
            if kind == "run_settled" and inbox.get("settled_wake_suppressed"):
                continue
            ep = record_episode(
                inbox, run_id=run_id, worker=ev.get("worker"),
                round_num=ev.get("round"), kind=kind,
                detail=str(ev.get("detail") or kind), tier=1, wake=False,
                delivery_id=ev.get("delivery_id"), now=ts, meta=ev.get("meta"),
            )
            if kind == "run_settled":
                inbox["settled_wake_suppressed"] = "coordinator_unattached"
                ep["wake_suppressed"] = "coordinator_unattached"
        return []

    if policy == "settled":
        # One wake when the run first reaches all-settled. No repeat later.
        # Caller supplies pending_events with kind run_settled.
        for ev in pending_events:
            if ev.get("kind") != "run_settled":
                continue
            if inbox.get("settled_wake_sent") or inbox.get("settled_wake_episode"):
                continue
            ep = record_episode(
                inbox, run_id=run_id, worker=None, round_num=None, kind="run_settled",
                detail=str(ev.get("detail") or "all rounds settled; queue empty"),
                tier=2, wake=True, now=ts,
            )
            att = queue_attempt(ep, str(ev.get("detail") or "run_settled"))
            if att is not None:
                inbox["settled_wake_episode"] = ep.get("episode_id")
            return planned
        return []

    # attention policy
    next_events: List[Dict[str, Any]] = list(pending_events)
    for ev in next_events:
        kind = str(ev.get("kind") or "")
        if not ev.get("wake"):
            continue
        if kind not in TIER2_WAKE_KINDS:
            # Non-whitelisted kinds are inbox-only (Tier 1).
            if ev.get("worker") or ev.get("round") is not None:
                record_episode(
                    inbox, run_id=run_id, worker=ev.get("worker"), round_num=ev.get("round"),
                    kind=kind or "event", detail=str(ev.get("detail") or ""), tier=1,
                    wake=False, delivery_id=ev.get("delivery_id"), now=ts, meta=ev.get("meta"),
                )
            continue
        ep = record_episode(
            inbox, run_id=run_id, worker=ev.get("worker"), round_num=ev.get("round"),
            kind=kind, detail=str(ev.get("detail") or kind), tier=2, wake=True,
            delivery_id=ev.get("delivery_id"), now=ts, meta=ev.get("meta"),
        )
        if ep.get("notified"):
            continue
        detail = f"{run_id} {ev.get('worker') or '-'} r{ev.get('round') if ev.get('round') is not None else '-'} {kind}"
        queue_attempt(ep, detail)
    # Retry episodes deferred by the run-level min interval / coalescing.
    for ep in inbox.get("episodes") or []:
        if ep.get("state") != "open" or not ep.get("wake_requested"):
            continue
        if ep.get("notified") or ep.get("wake_suppressed"):
            continue
        if str(ep.get("kind") or "") not in TIER2_WAKE_KINDS:
            continue
        if _episode_attempts(inbox, ep):
            continue
        cur_ep = (inbox.get("episode_index") or {}).get(str(ep.get("key") or ""))
        if cur_ep not in (None, ep.get("episode_id")):
            continue
        detail = f"{run_id} {ep.get('worker') or '-'} r{ep.get('round') if ep.get('round') is not None else '-'} {ep.get('kind')}"
        queue_attempt(ep, detail)
    return planned


def format_tier2_detail(manifest: Dict[str, Any], attempt: Dict[str, Any]) -> str:
    return (
        f"[Baton Fleet {manifest.get('run_id')} | worker={attempt.get('worker') or '-'} | "
        f"round={attempt.get('round') if attempt.get('round') is not None else '-'} | "
        f"kind={attempt.get('kind')} | detail={attempt.get('detail') or attempt.get('kind')}] "
        f"{TIER2_MESSAGE}"
    )


def send_tier2_via_hc(
    manifest: Dict[str, Any],
    attempt: Dict[str, Any],
    *,
    hc_bin: str,
    timeout: int = 90,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
    terminal: Optional[str] = None,
) -> Dict[str, Any]:
    """Deliver one planned Tier-2 wake via `hc send` (timeout >= 75s).

    Caller must have persisted the attempt and validated the coordinator.  An
    unknown result is final (no retry).  ``terminal`` must be the verified
    controller terminal; the old ``parent_terminal`` is never used as a
    fallback target when an explicit terminal is supplied.
    """
    if timeout < 75:
        timeout = 75
    terminal = str(terminal if terminal is not None else (manifest.get("parent_terminal") or ""))
    if not terminal:
        return {"status": "dispatch_failed", "ok": False, "error": "missing_terminal"}
    message = format_tier2_detail(manifest, attempt)
    cmd = [hc_bin, "send", "--json", terminal, message]
    run = runner or subprocess.run
    try:
        res = run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "sent_unknown", "ok": False, "unknown": True, "error": "timeout"}
    except Exception as exc:
        return {"status": "dispatch_failed", "ok": False, "error": str(exc)}
    out = (res.stdout or "").strip()
    err = (res.stderr or "").strip()
    parsed: Any = None
    if out:
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError:
            parsed = None
    if res.returncode != 0:
        if parsed is None and err:
            try:
                parsed = json.loads(err)
            except json.JSONDecodeError:
                parsed = None
        kind = parsed.get("kind") if isinstance(parsed, dict) else None
        if res.returncode == 10:
            return {"status": "dispatch_failed", "ok": False, "returncode": 10, "error": kind or "status_mismatch"}
        return {"status": "dispatch_failed", "ok": False, "returncode": res.returncode, "error": kind or err[:200]}
    if isinstance(parsed, dict):
        if parsed.get("ok") is True or parsed.get("terminal") or "turn" in parsed or "started" in parsed or "status" in parsed:
            return {"status": "sent_ack", "ok": True, "result": parsed}
        if parsed.get("ok") is False:
            return {"status": "dispatch_failed", "ok": False, "result": parsed}
    if not out and res.returncode == 0:
        return {"status": "sent_unknown", "ok": False, "unknown": True, "error": "empty_ack"}
    return {"status": "sent_ok", "ok": True}


def make_pending_event(*, kind: str, worker: Optional[str] = None, round_num: Optional[int] = None,
                       delivery_id: Optional[str] = None, wake: bool = False,
                       detail: str = "", meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "kind": kind, "worker": worker, "round": round_num,
        "delivery_id": delivery_id, "wake": bool(wake),
        "detail": detail, "meta": dict(meta or {}),
    }


def digest_text(inbox: Dict[str, Any], *, limit: int = 10) -> str:
    """Human-readable local inbox digest (read-only)."""
    episodes = list(inbox.get("episodes") or [])
    open_eps = [e for e in episodes if e.get("state") == "open"]
    lines: List[str] = []
    lines.append(f"Inbox: {len(open_eps)} open / {len(episodes)} total episodes")
    for ep in open_eps[-limit:]:
        lines.append(
            f"- [{ep.get('episode_id')}] {ep.get('kind')} worker={ep.get('worker') or '-'} "
            f"round={ep.get('round') if ep.get('round') is not None else '-'} "
            f"tier={ep.get('tier')} notified={ep.get('notified')} :: {ep.get('detail') or ''}"
        )
    attempts = list(inbox.get("attempts") or [])
    if attempts:
        lines.append(f"Tier-2 attempts: {len(attempts)} (run cap {MAX_TIER2_ATTEMPTS_PER_RUN})")
        for att in attempts[-5:]:
            lines.append(f"  - {att.get('attempt_id')} {att.get('kind')} -> {att.get('status')} {att.get('error') or ''}".rstrip())
    return "\n".join(lines) + "\n"

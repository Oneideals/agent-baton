"""Local poll observation adapter for tmux/pty warm-round runs (Phase 2).

tmux and pty backends do not have the hc event stream or a coordinator
terminal.  This module derives the same bounded observation vocabulary the
canonical evaluator expects from local polling instead:

* process liveness and exit facts (``_pane_status`` / ``_proc_status``),
* a per-round done sentinel baseline,
* optional OSC 7501 state parsed from the pane log,
* prompt-readiness / blocking-dialog detection from a bounded screen tail.

It deliberately has no top-level import of ``baton_fleet`` so it can be
imported by the sentinel, the Steward, and the manager without cycles; two
existing helpers (OSC parsing and the screen regex helpers) are reused through
a lazy import inside functions.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
from typing import Any, Dict, Optional, Tuple

import baton_fleet_stop_hook as stop_hook

POLL_SCREEN_TAIL_LINES = 80
POLL_SCREEN_FINAL_LINES = 300


def _fleet():
    import baton_fleet  # lazy: avoids a top-level import cycle
    return baton_fleet


def resolve_backend(backend: Any = None, worker: Optional[Dict[str, Any]] = None) -> Any:
    if backend is not None:
        return backend
    fleet = _fleet()
    return fleet.get_backend(str((worker or {}).get("backend") or "hc"))


def poll_baseline(worker: Dict[str, Any]) -> Dict[str, Any]:
    """Return a JSON-safe pre-send baseline for poll observation.

    ``done_mtime_ns`` is always present: ``None`` records that no done sentinel
    existed at reservation time, so any sentinel appearing later is fresh.
    """
    done_mtime_ns: Optional[int] = None
    dpath_s = worker.get("done_path")
    if dpath_s:
        try:
            st = os.stat(str(dpath_s))
            if stat.S_ISREG(st.st_mode):
                done_mtime_ns = int(st.st_mtime_ns)
        except OSError:
            done_mtime_ns = None
    log_size = 0
    lpath_s = worker.get("log_path")
    if lpath_s:
        try:
            st = os.stat(str(lpath_s))
            if stat.S_ISREG(st.st_mode):
                log_size = int(st.st_size)
        except OSError:
            log_size = 0
    return {
        "done_mtime_ns": done_mtime_ns,
        "log_size": log_size,
        **stop_hook.baseline_fields(worker),
    }


def _read_done_info(worker: Dict[str, Any], baseline: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if worker.get("last_delivery_unknown"):
        return None
    dpath_s = worker.get("done_path")
    if not dpath_s:
        return None
    dpath = pathlib.Path(str(dpath_s))
    try:
        st = dpath.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if isinstance(baseline, dict) and "done_mtime_ns" in baseline:
        base_ns = baseline.get("done_mtime_ns")
    else:
        base_ns = worker.get("boot_done_mtime_ns")
    if base_ns is not None and int(st.st_mtime_ns) <= int(base_ns):
        return None
    try:
        data = json.loads(dpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, str) or status.lower() not in ("done", "blocked", "error"):
        return None
    return {"status": status.lower(), "summary": str(data.get("summary") or "")}


def _proc_state(backend: Any, worker: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    name = str(getattr(backend, "name", "") or "")
    if name == "tmux" and hasattr(backend, "_pane_status"):
        return backend._pane_status(worker)
    if name == "pty" and hasattr(backend, "_proc_status"):
        state, code, _ = backend._proc_status(worker)
        return state, code
    # Generic/fallback backend (e.g. a test double exposing inspect_worker).
    if hasattr(backend, "inspect_worker"):
        info = backend.inspect_worker(worker)
        if isinstance(info, dict):
            state = str(info.get("state") or "unknown")
            code = info.get("exit_code")
            if state == "unknown" and info.get("live_status") == "missing":
                state = "missing"
            return state, (int(code) if isinstance(code, (int, float)) and not isinstance(code, bool) else None)
    raise RuntimeError("backend does not expose pollable worker state")


def _map_exit(raw_code: Any, state: str) -> Tuple[Optional[int], Optional[int], Optional[str]]:
    """Map backend exit status to (exit_code, signal, reason).

    PTY holder stores ``os.waitstatus_to_exitcode`` (negative == signal).
    """
    code: Optional[int] = None
    if isinstance(raw_code, (int, float)) and not isinstance(raw_code, bool):
        code = int(raw_code)
    if state == "missing":
        return None, None, "missing"
    if code is not None and code < 0:
        return None, -code, "exited"
    return code, None, "exited"


def _empty_osc() -> Dict[str, Any]:
    return {"has_osc7501": False, "state": None, "turn": 0, "kind": None, "msg": None}


def probe_worker(
    backend: Any,
    worker: Dict[str, Any],
    *,
    baseline: Optional[Dict[str, Any]] = None,
    lines: int = POLL_SCREEN_TAIL_LINES,
) -> Dict[str, Any]:
    """Return one bounded poll observation for a tmux/pty worker."""
    fleet = _fleet()
    name = str(getattr(backend, "name", "") or worker.get("backend") or "")
    result: Dict[str, Any] = {
        "purpose": "poll",
        "backend": name,
        "state": "unknown",
        "probe_error": False,
        "probe_error_detail": None,
        "live_status": "unknown",
        "reported": None,
        "working": False,
        "blocked_or_error": False,
        "trust_dialog": False,
        "prompt_ready": False,
        "turn": 0,
        "screen": "",
        "screen_error": None,
        "exit_code": None,
        "exit_signal": None,
        "exit_reason": None,
        "done_info": None,
        "done_status": None,
        "osc": dict(_empty_osc()),
        "osc_reported": False,
        "osc_state": None,
        "observation_source": "probe_error",
    }
    try:
        state, raw_code = _proc_state(backend, worker)
    except Exception as exc:
        result["probe_error"] = True
        result["probe_error_detail"] = str(exc)
        return result
    result["state"] = state
    if state not in ("live", "exited", "missing"):
        result["probe_error"] = True
        result["probe_error_detail"] = f"unconfirmed worker state: {state}"
        return result

    closed = state in ("exited", "missing")
    if closed:
        exit_code, exit_signal, exit_reason = _map_exit(raw_code, state)
        result["exit_code"] = exit_code
        result["exit_signal"] = exit_signal
        result["exit_reason"] = exit_reason
    else:
        result["exit_reason"] = None

    try:
        osc = fleet._read_osc_file(worker.get("log_path"))
        if not isinstance(osc, dict):
            osc = _empty_osc()
    except Exception:
        osc = _empty_osc()
    done_info = None
    try:
        done_info = _read_done_info(worker, baseline)
    except Exception:
        done_info = None
    result["osc"] = {
        "has_osc7501": bool(osc.get("has_osc7501")),
        "state": osc.get("state"),
        "turn": int(osc.get("turn") or 0),
    }
    result["osc_reported"] = bool(osc.get("has_osc7501"))
    result["osc_state"] = osc.get("state") if osc.get("has_osc7501") else None
    result["done_info"] = done_info
    result["done_status"] = done_info.get("status") if done_info else None
    result["turn"] = int(osc.get("turn") or 0)

    screen = ""
    if not closed and state == "live":
        try:
            screen = str(backend.read_screen(worker, lines=lines) or "")
        except Exception as exc:
            screen = ""
            result["screen_error"] = str(exc)
    result["screen"] = screen

    trust_dialog = False
    prompt_ready = False
    if screen:
        try:
            trust_dialog = bool(fleet.detect_folder_trust_keys(screen)) or bool(fleet._has_blocking_dialog(screen))
        except Exception:
            trust_dialog = False
        if not trust_dialog:
            try:
                prompt_ready = bool(fleet._is_prompt_ready_screen(screen))
            except Exception:
                prompt_ready = False
    result["trust_dialog"] = trust_dialog
    result["prompt_ready"] = prompt_ready

    if closed:
        # Close facts come from the process; reported status still reflects
        # whether a done sentinel or OSC channel exists for this worker.
        result["live_status"] = "exited" if state == "exited" else "missing"
        if done_info is not None or result["osc_reported"]:
            result["reported"] = True
        else:
            result["reported"] = False
        if done_info is not None and str(done_info.get("status") or "") in ("blocked", "error"):
            result["blocked_or_error"] = True
        result["observation_source"] = "done_sentinel" if done_info is not None else (
            "osc7501" if result["osc_reported"] else "closed"
        )
        return result

    # Live precedence: fresh done sentinel -> OSC 7501 -> non-OSC screen.
    if done_info is not None:
        status = str(done_info["status"])
        result["reported"] = True
        result["live_status"] = status
        result["working"] = False
        result["blocked_or_error"] = status in ("blocked", "error") or trust_dialog
        result["prompt_ready"] = bool(prompt_ready) and not trust_dialog
        result["observation_source"] = "done_sentinel"
        return result

    if result["osc_reported"]:
        osc_state = str(osc.get("state") or "idle")
        result["reported"] = True
        result["live_status"] = osc_state
        working = osc_state == "working" and not trust_dialog
        result["working"] = working
        result["blocked_or_error"] = osc_state in ("blocked", "error") or trust_dialog
        result["prompt_ready"] = bool(prompt_ready) or (
            osc_state in ("idle", "done") and not trust_dialog
        )
        result["observation_source"] = "osc7501"
        return result

    # Non-OSC adapter (e.g. pi/unknown CLIs): prompt readiness + screen tail.
    result["reported"] = False
    result["observation_source"] = "screen"
    if trust_dialog:
        result["blocked_or_error"] = True
        result["live_status"] = "blocked"
        result["working"] = False
        result["prompt_ready"] = False
    elif prompt_ready:
        result["live_status"] = "idle"
        result["working"] = False
    elif screen.strip():
        result["live_status"] = "working"
        result["working"] = True
    else:
        result["live_status"] = "unknown"
        result["working"] = False
    return result


def read_json(worker: Dict[str, Any], backend: Any = None, *, lines: int = POLL_SCREEN_FINAL_LINES) -> Dict[str, Any]:
    """Return an ``hc read --json`` shaped payload backed by the poll screen."""
    try:
        rt = resolve_backend(backend, worker)
        screen = str(rt.read_screen(worker, lines=max(1, int(lines))) or "")
    except Exception as exc:
        return {
            "text": "", "complete": False, "how": "poll_screen",
            "why": "error", "blocked": False, "error": True, "error_detail": str(exc),
        }
    if not screen.strip():
        return {
            "text": "", "complete": False, "how": "poll_screen",
            "why": "empty", "blocked": False, "error": False,
        }
    fleet = _fleet()
    try:
        blocked = bool(fleet.detect_folder_trust_keys(screen)) or bool(fleet._has_blocking_dialog(screen))
    except Exception:
        blocked = False
    return {
        "text": screen,
        "complete": True,
        "how": "poll_screen",
        "why": "blocked" if blocked else "ok",
        "blocked": blocked,
        "error": False,
    }


def _is_idle_ready(probe: Dict[str, Any]) -> bool:
    if probe.get("working") or probe.get("blocked_or_error") or probe.get("trust_dialog"):
        return False
    if probe.get("reported") is True:
        status = str(probe.get("live_status") or "")
        if status not in ("idle", "done"):
            return False
        if (
            status == "done"
            and probe.get("done_status") == "done"
            and not probe.get("osc_reported")
            and not probe.get("prompt_ready")
        ):
            # Without OSC evidence a done sentinel alone must not authorize a
            # send: empty/unreadable screens have prompt_ready=False and fail
            # closed exactly like a visible non-prompt screen.
            return False
        return True
    return bool(probe.get("prompt_ready"))


def send_attempt(
    worker: Dict[str, Any],
    prompt: str,
    *,
    backend: Any = None,
    if_idle: bool = True,
    baseline: Optional[Dict[str, Any]] = None,
    timeout: int = 20,
) -> Dict[str, Any]:
    """Type once into a poll-observed worker; never retry or resend.

    Returns the same outcome shape as ``Steward._send_round_attempt``:
    ``{"outcome": delivered|unknown|session_closed|nothing_typed|failed_blocked,
    "error": ..., "returncode": None, "parsed": ...}``.
    """
    rt = resolve_backend(backend, worker)
    probe = probe_worker(rt, worker, baseline=baseline)
    if probe.get("probe_error"):
        return {
            "outcome": "nothing_typed", "returncode": None, "parsed": None,
            "error": f"probe_error:{probe.get('probe_error_detail') or 'unknown'}",
        }
    if probe.get("state") in ("exited", "missing"):
        return {
            "outcome": "session_closed", "returncode": None, "parsed": None,
            "error": "terminal_closed_before_send",
        }
    if probe.get("blocked_or_error"):
        return {
            "outcome": "failed_blocked", "returncode": None, "parsed": None,
            "error": "worker_blocked_or_error",
        }
    if if_idle:
        if not _is_idle_ready(probe):
            return {
                "outcome": "nothing_typed", "returncode": None, "parsed": None,
                "error": f"status_mismatch:{probe.get('live_status')}",
            }
    try:
        sent = rt.send_message(dict(worker), prompt, wait_turn=False, timeout=timeout)
    except Exception as exc:
        return {"outcome": "unknown", "returncode": None, "parsed": None, "error": str(exc)}
    if not isinstance(sent, dict):
        return {"outcome": "unknown", "returncode": None, "parsed": None, "error": "unparseable_send_result"}
    delivered = sent.get("delivered")
    raw_result = sent.get("result")
    parsed = raw_result if isinstance(raw_result, dict) else {"result": raw_result}
    if delivered is True:
        return {"outcome": "delivered", "returncode": None, "parsed": parsed}
    if delivered is None:
        err = parsed.get("error") if isinstance(parsed, dict) else None
        return {
            "outcome": "unknown", "returncode": None,
            "parsed": parsed if isinstance(parsed, dict) else None,
            "error": str(err or "delivery_unknown"),
        }
    if delivered is False:
        # Confirm the rejection did not coincide with close/block before requeue.
        after = probe_worker(rt, worker, baseline=baseline)
        if after.get("probe_error"):
            return {
                "outcome": "nothing_typed", "returncode": None,
                "parsed": parsed if isinstance(parsed, dict) else None,
                "error": "send_rejected",
            }
        if after.get("state") in ("exited", "missing"):
            return {
                "outcome": "session_closed", "returncode": None,
                "parsed": parsed if isinstance(parsed, dict) else None,
                "error": "terminal_closed_before_send",
            }
        if after.get("blocked_or_error"):
            return {
                "outcome": "failed_blocked", "returncode": None,
                "parsed": parsed if isinstance(parsed, dict) else None,
                "error": "worker_blocked_or_error",
            }
        err = parsed.get("error") if isinstance(parsed, dict) else None
        return {
            "outcome": "nothing_typed", "returncode": None,
            "parsed": parsed if isinstance(parsed, dict) else None,
            "error": str(err or "send_rejected"),
        }
    return {
        "outcome": "nothing_typed", "returncode": None,
        "parsed": parsed if isinstance(parsed, dict) else None,
        "error": "send_result_not_delivered",
    }

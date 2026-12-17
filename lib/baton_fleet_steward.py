"""Warm-Round Steward runtime: per-run sentinel + steward process (Phase 1).

This module owns:
  * local hc event probing and the detached sentinel leader loop
  * the steward child loop (hc events subscription, reconciliation, canonical
    settlement, same-transaction auto-ACK, FIFO queue dequeue, close grace,
    Tier-2 notification execution, lazy ensure)

It intentionally avoids importing ``baton_fleet`` at module import time so the
CLI, fleet manager, and hidden sentinel entry point can share it without
cycles.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import pathlib
import queue as queue_mod
import secrets
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from baton_fleet_evidence import (
    DEFAULT_SCREEN_FINAL_LINES,
    archive_final_message,
    archive_report,
    archive_screen,
    clamp_screen_lines,
    close_samples_stable,
    find_transcript_final,
    parse_hc_read_result,
    read_report,
    sample_report,
    screen_final_evidence,
    sha256_text,
    snapshot_screen_text,
    update_quiet_tracker,
)
from baton_fleet_notify import (
    TIER2_WAKE_KINDS,
    coordinator_identity_check,
    digest_text,
    format_tier2_detail,
    make_pending_event,
    plan_tier2_wakes,
    record_episode,
    resolve_episode,
    send_tier2_via_hc,
    validate_coordinator_for_tier2,
)
from baton_fleet_prompt import followup_round_prompt, round_delivery_block
from baton_fleet_settle import (
    canonical_body_sha256,
    evaluate_round_settlement,
    strip_round_markers,
)
from baton_fleet_state import (
    ACTIVE_UNSETTLED_STATES,
    DEFAULT_CLOSE_GRACE_POLL_SECONDS,
    DEFAULT_CLOSE_GRACE_SECONDS,
    DEFAULT_NOTIFY_POLICY,
    DEFAULT_QUIET_SECONDS,
    FLEET_SCHEMA,
    ROUND_PROTOCOL,
    RunPaths,
    SIDECAR_SCHEMA,
    SidecarClosedError,
    SidecarStore,
    TERMINAL_ROUND_STATES,
    atomic_write_json,
    atomic_write_text,
    capabilities_for,
    completion_evidence_policy_for,
    controller_lease_fresh,
    controller_state,
    enqueue_item,
    epoch_from_iso,
    host_boot_id,
    is_poll_control,
    is_poll_manifest,
    is_protocol_v2,
    is_tombstoned,
    iso_from_epoch,
    make_supervision,
    mark_queue_items_session_closed,
    new_delivery_id,
    new_round_doc,
    now_epoch,
    now_utc,
    overlay_state_onto_manifest,
    pid_alive,
    pid_matches,
    pid_start,
    poll_capabilities,
    pop_queue_item,
    remote_hc_capabilities,
    round_binding as binding_for_round,
    queue_pending_count,
    read_control,
    read_controller,
    read_health,
    read_heartbeat,
    read_json,
    rebuild_settlement,
    run_lock,
    set_queue_paused,
    transition_control,
    write_control,
    write_health,
    write_heartbeat,
)
import baton_fleet_observe as observe
import baton_fleet_stop_hook as stop_hook

CLI_PATH = pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton"


# ---------------------------------------------------------------------------
# Environment / hc helpers
# ---------------------------------------------------------------------------

def _truthy_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _test_mode() -> bool:
    return _truthy_env("BATON_TEST")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(default)


def quiet_seconds() -> float:
    explicit = os.environ.get("BATON_FLEET_QUIET_SECONDS")
    if explicit is not None and explicit.strip():
        try:
            return max(0.05, float(explicit))
        except ValueError:
            pass
    return 0.25 if _test_mode() else DEFAULT_QUIET_SECONDS


def close_grace_poll_seconds() -> float:
    return _env_float("BATON_FLEET_CLOSE_POLL_SECONDS", 0.08 if _test_mode() else DEFAULT_CLOSE_GRACE_POLL_SECONDS)


def poll_seconds() -> float:
    return _env_float("BATON_FLEET_STEWARD_POLL_SECONDS", 0.08 if _test_mode() else 0.5)


def handshake_timeout() -> float:
    return _env_float("BATON_FLEET_HANDSHAKE_TIMEOUT", 5.0)


def delivery_unknown_grace_seconds() -> float:
    return _env_float("BATON_FLEET_DELIVERY_UNKNOWN_GRACE_SECONDS", 0.5 if _test_mode() else 30.0)


def steer_request_grace_seconds() -> float:
    return _env_float("BATON_FLEET_STEER_REQUEST_GRACE_SECONDS", 30.0)


def blocked_stable_seconds() -> float:
    return _env_float("BATON_FLEET_BLOCKED_STABLE_SECONDS", 0.2 if _test_mode() else 2.0)


def screen_poll_seconds() -> float:
    return _env_float("BATON_FLEET_SCREEN_POLL_SECONDS", 0.1 if _test_mode() else 2.0)


def heartbeat_stale_seconds() -> float:
    return _env_float("BATON_FLEET_HEARTBEAT_STALE_SECONDS", 15.0)


def send_timeout_seconds() -> float:
    return _env_float("BATON_FLEET_SEND_TIMEOUT", 90.0)


def hc_bin() -> str:
    override = (os.environ.get("BATON_HC_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("hc")
    if found:
        return found
    local = pathlib.Path.home() / ".local" / "bin" / "hc"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    raise FileNotFoundError("hc binary not found (set BATON_HC_BIN or install hc)")


def _steward_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in (
        "HC_TERMINAL_ID", "HERDR_PANE_ID", "HERDR_ENV", "HERDR_TERMINAL_ID",
        "TMUX_PANE", "TMUX",
    ):
        env.pop(key, None)
    env["BATON_FLEET_STEWARD_PROCESS"] = "1"
    return env


def _json_from_stdout(out: str, err: str) -> Any:
    text = (out or "").strip()
    if not text and (err or "").strip():
        text = (err or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # hc JSONL: use the last JSON object line
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None


def hc_json_call(args: Sequence[str], *, timeout: float = 20.0) -> Dict[str, Any]:
    """Run one hc command with --json after the subcommand and parse the result."""
    hc = hc_bin()
    if args and "--json" not in args:
        cmd = [hc, str(args[0]), "--json", *[str(a) for a in args[1:]]]
    else:
        cmd = [hc, *[str(a) for a in args]]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_steward_env())
    except subprocess.TimeoutExpired:
        return {"ok": False, "timeout": True, "error": "timeout"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    parsed = _json_from_stdout(res.stdout, res.stderr)
    return {
        "ok": res.returncode == 0,
        "returncode": res.returncode,
        "parsed": parsed,
        "stdout": res.stdout or "",
        "stderr": res.stderr or "",
    }


def hc_get_terminal(addr: str) -> Dict[str, Any]:
    """Return normalized {ok, info, missing, error}. Never asserts absence on transient errors."""
    call = hc_json_call(["get", addr], timeout=10.0)
    rc = int(call.get("returncode") or 0)
    parsed = call.get("parsed")
    err_text = str(call.get("stderr") or "")
    err_obj = parsed if isinstance(parsed, dict) and parsed.get("kind") and not (parsed.get("address") or parsed.get("state")) else None
    if call.get("timeout"):
        return {"ok": False, "missing": False, "error": "timeout", "info": None, "returncode": rc}
    if rc == 0 and isinstance(parsed, dict) and ("address" in parsed or "state" in parsed):
        return {"ok": True, "missing": False, "info": parsed, "returncode": 0}
    kind = ""
    if isinstance(err_obj, dict):
        kind = str(err_obj.get("kind") or err_obj.get("error") or "")
    if not kind:
        try:
            e = json.loads(err_text) if err_text.strip() else None
            if isinstance(e, dict):
                kind = str(e.get("kind") or e.get("error") or "")
        except Exception:
            kind = ""
    if rc == 3 or kind == "not_found" or "not_found" in err_text:
        return {"ok": False, "missing": True, "error": kind or "not_found", "info": None, "returncode": rc}
    return {"ok": False, "missing": False, "error": kind or call.get("error") or err_text[:200], "info": parsed if isinstance(parsed, dict) else None, "returncode": rc}


def hc_read_text(addr: str, *, lines: int = 80, timeout: float = 15.0) -> str:
    hc = hc_bin()
    try:
        res = subprocess.run([hc, "read", "--lines", str(int(lines)), addr], capture_output=True, text=True, timeout=timeout, env=_steward_env())
        return (res.stdout or "").strip()
    except Exception:
        return ""


def hc_read_json(addr: str, *, lines: int = 300, timeout: float = 25.0) -> Dict[str, Any]:
    call = hc_json_call(["read", "--lines", str(int(lines)), addr], timeout=timeout)
    parsed = call.get("parsed")
    if not call.get("ok") and not isinstance(parsed, dict):
        return {"text": call.get("stdout") or "", "complete": False, "how": "unknown", "why": "command_failed", "blocked": False, "error": True}
    return parse_hc_read_result(parsed)


def probe_events_support(run_id: str, *, timeout: float = 1.5) -> bool:
    """Probe whether local hc supports `events --json --label` snapshot protocol."""
    try:
        hc = hc_bin()
        proc = subprocess.Popen(
            [hc, "events", "--json", "--label", f"baton_fleet={run_id}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            text=True, start_new_session=True, env=_steward_env(),
        )
    except BaseException:
        return False
    ok = False
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.0, min(0.1, deadline - time.monotonic())))
            if not ready:
                if proc.poll() is not None:
                    # drain any remaining output
                    line = proc.stdout.readline() if proc.stdout else ""
                    if line:
                        try:
                            doc = json.loads(line.strip())
                            ok = isinstance(doc, dict) and isinstance(doc.get("seq"), int) and isinstance(doc.get("terminals"), list)
                        except Exception:
                            ok = False
                    break
                continue
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                break
            try:
                doc = json.loads(line.strip())
            except Exception:
                continue
            if isinstance(doc, dict) and isinstance(doc.get("seq"), int) and isinstance(doc.get("terminals"), list):
                ok = True
            break
    except BaseException:
        ok = False
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
    return ok


def events_snapshot(run_id: str, *, timeout: float = 3.0) -> Dict[str, Any]:
    """Read the first snapshot document from `hc events --json --label baton_fleet=<run>`.

    Returns ``{ok, seq, terminals, reason}``.  Used only during dispatch to
    validate that remote ``--on`` worker labels are visible to the local hc
    events stream before a v2 warm-round sidecar is opened.
    """
    try:
        hc = hc_bin()
        proc = subprocess.Popen(
            [hc, "events", "--json", "--label", f"baton_fleet={run_id}"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            text=True, start_new_session=True, env=_steward_env(),
        )
    except BaseException as exc:
        return {"ok": False, "reason": f"spawn_failed:{exc}", "terminals": [], "seq": None}
    snapshot: Optional[Dict[str, Any]] = None
    reason = "no_snapshot"
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.0, min(0.1, deadline - time.monotonic())))
            if not ready:
                if proc.poll() is not None:
                    line = proc.stdout.readline() if proc.stdout else ""
                    if line:
                        try:
                            doc = json.loads(line.strip())
                            if isinstance(doc, dict) and isinstance(doc.get("seq"), int) and isinstance(doc.get("terminals"), list):
                                snapshot = doc
                                break
                        except Exception:
                            reason = "invalid_snapshot_json"
                    break
                continue
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                break
            try:
                doc = json.loads(line.strip())
            except Exception:
                continue
            if isinstance(doc, dict) and isinstance(doc.get("seq"), int) and isinstance(doc.get("terminals"), list):
                snapshot = doc
                break
    except BaseException as exc:
        reason = f"read_failed:{exc}"
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=0.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
    if snapshot is None:
        return {"ok": False, "reason": reason, "terminals": [], "seq": None}
    return {"ok": True, "reason": None, "seq": int(snapshot.get("seq") or 0), "terminals": snapshot.get("terminals") or []}


def validate_remote_workers(run_id: str, workers: Sequence[Dict[str, Any]], *, timeout: float = 3.0) -> Dict[str, Any]:
    """Validate remote worker labels via `hc get` and the local `hc events` snapshot.

    A remote ``--on`` run only becomes a supervised v2 warm round when the local
    hc CLI reports each remote terminal with the expected fleet labels and the
    events snapshot exposes all of them.  Any failure is returned to dispatch,
    which rolls back before any prompt is delivered.
    """
    details: List[Dict[str, Any]] = []
    for w in workers:
        name = str(w.get("name") or "")
        addr = str(w.get("terminal") or "")
        mode = str(w.get("mode") or "")
        expected = {
            "baton_fleet": run_id,
            "baton_worker": name,
            "baton_mode": mode,
        }
        if not addr:
            return {"ok": False, "reason": "remote_terminal_missing", "worker": name,
                    "details": details}
        probe = hc_get_terminal(addr)
        if not probe.get("ok"):
            reason = "remote_terminal_missing" if probe.get("missing") else "remote_terminal_unavailable"
            return {"ok": False, "reason": reason, "worker": name,
                    "error": probe.get("error"), "details": details}
        info = probe.get("info") if isinstance(probe.get("info"), dict) else {}
        labels = info.get("labels") if isinstance(info.get("labels"), dict) else {}
        mismatched = [
            key for key, value in expected.items()
            if str(labels.get(key) if labels.get(key) is not None else "") != str(value)
        ]
        if mismatched:
            return {"ok": False, "reason": "remote_label_mismatch", "worker": name,
                    "missing_labels": mismatched, "labels": labels, "details": details}
        details.append({
            "name": name, "terminal": addr, "address": str(info.get("address") or addr),
            "labels": {k: str(labels.get(k)) for k in expected},
        })
    snap = events_snapshot(run_id, timeout=timeout)
    if not snap.get("ok"):
        return {"ok": False, "reason": "remote_events_unavailable",
                "error": snap.get("reason"), "details": details}
    by_addr: Dict[str, Dict[str, Any]] = {}
    for term in snap.get("terminals") or []:
        if isinstance(term, dict):
            addr = str(term.get("address") or term.get("name") or "")
            if addr:
                by_addr[addr] = term
    for item in details:
        term = by_addr.get(item["terminal"])
        if term is None:
            return {"ok": False, "reason": "remote_events_missing_worker",
                    "worker": item["name"], "terminal": item["terminal"],
                    "snapshot_seq": snap.get("seq"), "details": details}
        labels = term.get("labels") if isinstance(term.get("labels"), dict) else {}
        for key, value in item["labels"].items():
            if str(labels.get(key) if labels.get(key) is not None else "") != str(value):
                return {"ok": False, "reason": "remote_events_label_mismatch",
                        "worker": item["name"], "terminal": item["terminal"],
                        "missing_labels": [key], "snapshot_seq": snap.get("seq"),
                        "details": details}
    return {
        "ok": True, "reason": None, "snapshot_seq": snap.get("seq"),
        "terminals": [item["terminal"] for item in details],
        "details": details,
    }


# ---------------------------------------------------------------------------
# Supervisor process management
# ---------------------------------------------------------------------------

def _log_path(paths: RunPaths, kind: str) -> pathlib.Path:
    return paths.fleets_dir / f".{paths.run_id}.{kind}.log"


def _append_log(path: pathlib.Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


def read_steward_doc(paths: RunPaths) -> Dict[str, Any]:
    doc = read_json(paths.steward, None)
    return doc if isinstance(doc, dict) else {}


def sentinel_alive(paths: RunPaths) -> bool:
    doc = read_steward_doc(paths)
    if not doc:
        return False
    pid = int(doc.get("sentinel_pid") or 0)
    if pid <= 0:
        return False
    if doc.get("host_boot_id") and str(doc.get("host_boot_id")) != host_boot_id():
        return False
    ctl = read_control(paths)
    if ctl is not None:
        if str(ctl.get("state") or "") in ("closing", "closed"):
            return False
        if doc.get("epoch") is not None and int(doc.get("epoch")) != int(ctl.get("epoch") or 0):
            return False
    if is_tombstoned(paths):
        return False
    return pid_matches(pid, doc.get("sentinel_lstart"))


def supervisor_status(paths: RunPaths, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ctl = read_control(paths) or {}
    doc = read_steward_doc(paths)
    hb = read_heartbeat(paths)
    health = read_health(paths)
    alive = sentinel_alive(paths)
    out: Dict[str, Any] = {
        "sentinel_alive": alive,
        "sentinel_pid": doc.get("sentinel_pid"),
        "child_pid": doc.get("child_pid"),
        "epoch": doc.get("epoch") if doc.get("epoch") is not None else ctl.get("epoch"),
        "control_state": ctl.get("state"),
        "state": doc.get("state"),
        "last_heartbeat": hb.get("updated_at"),
        "last_reconcile": health.get("last_reconcile") or hb.get("last_reconcile"),
        "health_state": health.get("state"),
        "last_error": health.get("last_error") or doc.get("last_error"),
        "crash_loop": bool(doc.get("crash_loop") or health.get("crash_loop")),
        "affected_worker": health.get("affected_worker") or (manifest or {}).get("supervision", {}).get("affected_worker"),
        "affected_round": health.get("affected_round") or (manifest or {}).get("supervision", {}).get("affected_round"),
    }
    if manifest and isinstance(manifest.get("supervision"), dict):
        sup = manifest["supervision"]
        out.setdefault("mode", sup.get("mode"))
        out["mode"] = sup.get("mode")
        out["reason"] = sup.get("reason")
        if sup.get("degraded_reason"):
            out["degraded_reason"] = sup.get("degraded_reason")
    return out


def stop_supervisor(paths: RunPaths, *, timeout: float = 5.0) -> Dict[str, Any]:
    doc = read_steward_doc(paths)
    if not doc:
        return {"stopped": True, "reason": "no_supervisor"}
    s_pid = int(doc.get("sentinel_pid") or 0)
    c_pid = int(doc.get("child_pid") or 0)
    s_lstart = doc.get("sentinel_lstart")
    c_lstart = doc.get("child_lstart")
    stopped: List[int] = []

    def _term(pid: int, lstart: Optional[str]) -> None:
        if pid <= 0 or not pid_matches(pid, lstart):
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not pid_matches(pid, lstart):
                break
            time.sleep(0.05)
        if pid_matches(pid, lstart):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and pid_matches(pid, lstart):
                time.sleep(0.02)
        stopped.append(pid)

    _term(s_pid, s_lstart)
    _term(c_pid, c_lstart)
    # The sentinel usually kills its own child; verify both.
    try:
        if paths.run_dir.is_dir():
            doc.update({
                "state": "stopped", "stopped_at": now_utc(),
                "sentinel_pid": 0, "child_pid": 0,
            })
            atomic_write_json(paths.steward, doc, create_parent=False)
    except OSError:
        pass
    return {"stopped": True, "terminated": stopped}


def start_sentinel(
    paths: RunPaths,
    project: pathlib.Path,
    *,
    epoch: int,
    dispatch_pid: Optional[int] = None,
    dispatch_lstart: Optional[str] = None,
    wait_ready: bool = True,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Launch the detached sentinel leader and optionally wait for handshake_ready."""
    if sentinel_alive(paths):
        hb = read_heartbeat(paths)
        return {"ok": True, "already_running": True, "sentinel_pid": read_steward_doc(paths).get("sentinel_pid"),
                "ready": bool(hb), "epoch": epoch}
    paths.fleets_dir.mkdir(parents=True, exist_ok=True)
    try:
        paths.ready.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    log = _log_path(paths, "sentinel")
    argv = [
        sys.executable, "-B", str(CLI_PATH), "fleet", "__sentinel",
        "--run-id", paths.run_id,
        "--fleets-dir", str(paths.fleets_dir),
        "--project", str(project),
        "--epoch", str(int(epoch)),
        "--dispatch-pid", str(int(dispatch_pid if dispatch_pid is not None else os.getpid())),
        "--dispatch-lstart", str(dispatch_lstart if dispatch_lstart is not None else (pid_start(os.getpid()) or "")),
    ]
    try:
        log_fh = log.open("a", encoding="utf-8")
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True, env=_steward_env(),
            cwd=str(project) if project.is_dir() else None,
        )
        log_fh.close()
    except Exception as exc:
        return {"ok": False, "ready": False, "reason": f"spawn_failed:{exc}"}
    pid = int(proc.pid)
    if not wait_ready:
        return {"ok": True, "ready": False, "sentinel_pid": pid, "epoch": epoch}
    deadline = time.monotonic() + float(timeout if timeout is not None else handshake_timeout())
    ready_doc: Optional[Dict[str, Any]] = None
    reason = "handshake_timeout"
    while time.monotonic() < deadline:
        rdoc = read_json(paths.ready, None)
        if isinstance(rdoc, dict) and rdoc.get("handshake_ready") is True and int(rdoc.get("epoch") or 0) == int(epoch):
            ready_doc = rdoc
            break
        if proc.poll() is not None:
            reason = f"sentinel_exited:{proc.returncode}"
            break
        time.sleep(0.03)
    if ready_doc is None:
        stop_supervisor(paths, timeout=2.0)
        return {"ok": False, "ready": False, "sentinel_pid": pid, "reason": reason}
    return {"ok": True, "ready": True, "sentinel_pid": int(ready_doc.get("sentinel_pid") or pid),
            "child_pid": ready_doc.get("child_pid"), "snapshot_seq": ready_doc.get("snapshot_seq"), "epoch": epoch}


def _new_control_open(paths: RunPaths, manifest: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    epoch = secrets.randbelow(2**31 - 1) + 1
    doc = {
        "schema": SIDECAR_SCHEMA, "run_id": paths.run_id, "state": "open",
        "generation": 1, "epoch": epoch, "created_at": now_utc(),
    }
    if is_poll_manifest(manifest):
        doc["backend"] = str((manifest or {}).get("backend") or "")
        doc["observation_mode"] = "poll"
    return write_control(paths, doc, create_parent=True)


def ensure_supervisor(
    paths: RunPaths,
    project: pathlib.Path,
    manifest: Dict[str, Any],
    *,
    owned: bool,
    supervisable: bool,
) -> Dict[str, Any]:
    """Lazy ensure: only starts for owned, supervisable, v2 local-hc runs."""
    if not is_protocol_v2(manifest):
        return {"ok": False, "started": False, "reason": "legacy_protocol"}
    sup = manifest.get("supervision") if isinstance(manifest.get("supervision"), dict) else {}
    mode = str(sup.get("mode") or "")
    if mode == "unsupported":
        return {"ok": False, "started": False, "reason": sup.get("reason") or "unsupported"}
    if mode != "stewarded":
        return {"ok": False, "started": False, "reason": sup.get("degraded_reason") or mode or "supervision_not_enabled"}
    if not supervisable:
        return {"ok": False, "started": False, "reason": "not_supervisable"}
    if not owned:
        return {"ok": False, "started": False, "reason": "coordinator_not_attached"}
    ctl = read_control(paths)
    if is_tombstoned(paths):
        return {"ok": False, "started": False, "reason": "tombstoned"}
    if ctl is not None and str(ctl.get("state") or "") in ("closing", "closed"):
        return {"ok": False, "started": False, "reason": f"control_{ctl.get('state')}"}
    if not paths.run_dir.is_dir():
        return {"ok": False, "started": False, "reason": "run_dir_missing"}
    if ctl is None:
        ctl = _new_control_open(paths, manifest)
    epoch = int(ctl.get("epoch") or 0)
    if sentinel_alive(paths):
        return {"ok": True, "started": False, "already_running": True, "epoch": epoch}
    res = start_sentinel(paths, project, epoch=epoch, wait_ready=True)
    res["started"] = bool(res.get("ok"))
    return res


def main_events_supported(paths: RunPaths, project: pathlib.Path, epoch: int) -> bool:
    if is_poll_control(read_control(paths)):
        return True
    manifest = read_json(paths.manifest, None)
    if is_poll_manifest(manifest):
        return True
    return probe_events_support(paths.run_id)


# ---------------------------------------------------------------------------
# Sentinel
# ---------------------------------------------------------------------------

class Sentinel:
    def __init__(self, paths: RunPaths, project: pathlib.Path, epoch: int,
                 dispatch_pid: int = 0, dispatch_lstart: str = "") -> None:
        self.paths = paths
        self.project = project
        self.epoch = int(epoch)
        self.dispatch_pid = int(dispatch_pid or 0)
        self.dispatch_lstart = dispatch_lstart or ""
        self.stop_requested = False
        self.proc: Optional[subprocess.Popen] = None
        self.child_pid = 0
        self.child_lstart: Optional[str] = None
        self.restarts: List[float] = []
        self.crash_loop_reported = False
        self.last_heartbeat_seen: Optional[float] = None
        self.last_mono = time.monotonic()
        self.last_wall = time.time()
        self.last_stale_kill_mono = 0.0
        self.host_boot = host_boot_id()

    def _signal(self, signum: int, frame: Any) -> None:
        self.stop_requested = True

    def _write_doc(self, **updates: Any) -> None:
        if not self.paths.run_dir.is_dir():
            return
        doc = read_steward_doc(self.paths)
        doc.update({
            "schema": SIDECAR_SCHEMA,
            "run_id": self.paths.run_id,
            "epoch": self.epoch,
            "sentinel_pid": os.getpid(),
            "sentinel_lstart": pid_start(os.getpid()),
            "host_boot_id": self.host_boot,
            "child_pid": self.child_pid,
            "child_lstart": self.child_lstart,
            "updated_at": now_utc(),
            **updates,
        })
        try:
            atomic_write_json(self.paths.steward, doc, create_parent=False)
        except OSError:
            pass

    def _spawn_child(self) -> bool:
        log = _log_path(self.paths, "steward")
        argv = [
            sys.executable, "-B", str(CLI_PATH), "fleet", "__steward",
            "--run-id", self.paths.run_id,
            "--fleets-dir", str(self.paths.fleets_dir),
            "--project", str(self.project),
            "--epoch", str(self.epoch),
        ]
        try:
            log_fh = log.open("a", encoding="utf-8")
            self.proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True, env=_steward_env(),
                cwd=str(self.project) if self.project.is_dir() else None,
            )
            log_fh.close()
        except Exception as exc:
            self._write_doc(state="spawn_failed", last_error=str(exc))
            return False
        self.child_pid = int(self.proc.pid)
        self.child_lstart = pid_start(self.child_pid)
        # Give a fresh child a full stale window: reset the previous child's
        # heartbeat timestamp immediately after spawn.
        try:
            ctl_now = read_control(self.paths)
            write_heartbeat(self.paths, {
                "epoch": self.epoch, "child_pid": self.child_pid,
                "host_boot_id": self.host_boot, "loop": 0,
                "events_seq": 0, "snapshot_seq": 0,
                "control_state": str((ctl_now or {}).get("state") or "open"),
                "ts_epoch": time.time(), "mono": time.monotonic(),
                "last_reconcile": None, "spawn_reset": True,
            })
        except Exception:
            pass
        self._write_doc(state="running", restarts=len(self.restarts), crash_loop=self.crash_loop_reported)
        return True

    def _reap_orphan_child(self) -> None:
        """Stop a steward child left behind by a previous dead sentinel.

        Called only after this sentinel has acquired the per-run leader flock,
        so any live child recorded in ``steward.json`` cannot belong to a
        living leader.  Reaping before spawning keeps the single-steward
        invariant after a ``SIGKILL`` of the leader.
        """
        doc = read_steward_doc(self.paths)
        pid = int(doc.get("child_pid") or 0)
        if pid <= 0 or pid == os.getpid():
            return
        if int(doc.get("sentinel_pid") or 0) == os.getpid():
            return
        lstart = doc.get("child_lstart")
        if not pid_matches(pid, lstart):
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and pid_matches(pid, lstart):
            time.sleep(0.03)
        if pid_matches(pid, lstart):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and pid_matches(pid, lstart):
                time.sleep(0.02)

    def _kill_child(self, *, timeout: float = 3.0) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and self.proc.poll() is None:
                time.sleep(0.05)
            if self.proc.poll() is None:
                try:
                    self.proc.kill()
                except OSError:
                    pass
                try:
                    self.proc.wait(timeout=1.0)
                except Exception:
                    pass
        self.proc = None

    def _control_exit(self) -> bool:
        if is_tombstoned(self.paths):
            return True
        if not self.paths.run_dir.is_dir():
            return True
        ctl = read_control(self.paths)
        if ctl is None:
            return True
        if int(ctl.get("epoch") or 0) != self.epoch:
            return True
        if str(ctl.get("state") or "") in ("closing", "closed"):
            return True
        # dispatch owner gone while still provisional: rollback orphan workers by label
        if str(ctl.get("state") or "") == "provisional" and self.dispatch_pid:
            owner_ok = pid_matches(self.dispatch_pid, self.dispatch_lstart)
            if not owner_ok:
                self._cleanup_orphan_provisional(ctl)
                return True
        return False

    def _poll_spawn_worker_specs(self, ctl: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return backend worker dicts for every spawned poll worker we can find.

        Primary source is the provisional control's ``spawned_workers`` records
        written by dispatch immediately after each spawn.  Falls back to pty
        spec/state files under the run dir and tmux session names derived from
        the run id + roster to cover a kill between spawn and record.
        """
        workers: List[Dict[str, Any]] = []
        seen: set[str] = set()
        raw_entries = ctl.get("spawned_workers")
        raw_entries = raw_entries if isinstance(raw_entries, list) else []
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "")
            if not name or name in seen:
                continue
            w: Dict[str, Any] = {"name": name}
            for key in (
                "terminal", "sock_path", "state_path", "holder_pid", "pty_pid",
                "tmux_session", "tmux_pane", "tmux_kind", "log_path", "done_path",
                "backend",
            ):
                if entry.get(key) is not None:
                    w[key] = entry[key]
            if not w.get("terminal"):
                w["terminal"] = str(
                    w.get("tmux_pane") or w.get("tmux_session") or name
                )
            workers.append(w)
            seen.add(name)

        # Fallback 1: pty holder spec/state files created before/while spawning.
        pty_root = self.paths.run_dir / "pty"
        if pty_root.is_dir():
            for spec_path in sorted(pty_root.glob("*/spec.json")):
                name = spec_path.parent.name
                if not name or name in seen:
                    continue
                spec = read_json(spec_path, {})
                if not isinstance(spec, dict):
                    continue
                state_path_s = str(spec.get("state_path") or (spec_path.parent / "state.json"))
                state = read_json(pathlib.Path(state_path_s), {})
                w = {"name": name, "terminal": name, "state_path": state_path_s}
                for key in ("sock_path", "log_path"):
                    if spec.get(key):
                        w[key] = str(spec[key])
                if isinstance(state, dict):
                    if state.get("holder_pid") is not None:
                        w["holder_pid"] = state.get("holder_pid")
                    if state.get("pid") is not None:
                        w["pty_pid"] = state.get("pid")
                workers.append(w)
                seen.add(name)

        # Fallback 2: tmux sessions named from the run-id short token + roster.
        backend_hint = str(ctl.get("backend") or "").strip().lower()
        has_tmux_record = any(
            isinstance(e, dict) and str(e.get("backend") or "").strip().lower() == "tmux"
            for e in raw_entries
        )
        if backend_hint == "tmux" or has_tmux_record:
            roster = [str(n) for n in (ctl.get("worker_roster") or []) if n]
            short_tok = self.paths.run_id.rsplit("-", 1)[-1] if "-" in self.paths.run_id else ""
            if roster and short_tok:
                try:
                    import baton_fleet as fleet_mod
                    slug_fn = fleet_mod.sanitize_slug
                except Exception:
                    slug_fn = None
                if slug_fn is not None:
                    for name in roster:
                        if name in seen:
                            continue
                        sess = slug_fn(f"bf-{short_tok}-{name}", max_len=30)
                        workers.append({
                            "name": name, "terminal": sess,
                            "tmux_session": sess, "tmux_kind": "session",
                        })
                        seen.add(name)
        return workers

    def _terminate_poll_provisional(self, ctl: Dict[str, Any]) -> bool:
        """Terminate spawned workers of an orphaned provisional poll dispatch.

        Returns True only when every discovered worker is confirmed gone.
        """
        backend_name = str(ctl.get("backend") or "").strip().lower()
        raw_entries = ctl.get("spawned_workers")
        raw_entries = raw_entries if isinstance(raw_entries, list) else []
        if backend_name not in ("tmux", "pty"):
            for entry in raw_entries:
                if not isinstance(entry, dict):
                    continue
                cand = str(entry.get("backend") or "").strip().lower()
                if cand in ("tmux", "pty"):
                    backend_name = cand
                    break
        if backend_name not in ("tmux", "pty"):
            backend_name = "pty" if (self.paths.run_dir / "pty").is_dir() else "tmux"
        try:
            import baton_fleet as fleet_mod
            rt = fleet_mod.get_backend(backend_name)
        except Exception:
            return False
        workers = self._poll_spawn_worker_specs(ctl)
        if not workers:
            return True
        all_gone = True
        for w in workers:
            gone = False
            for _attempt in range(3):
                try:
                    rt.terminate_worker(w)
                except Exception:
                    pass
                try:
                    after = rt.inspect_worker(w)
                    state = str(after.get("state") or "")
                    if state in ("missing", "exited", "dead") and not after.get("working"):
                        gone = True
                        break
                except Exception:
                    pass
                time.sleep(0.1)
            if not gone:
                all_gone = False
        return all_gone

    def _remove_poll_orphan_artifacts(self) -> None:
        """Best-effort removal of an unpublished poll run's sandboxes + run dir."""
        rdir = self.paths.run_dir
        if not rdir.exists():
            return
        sandbox_root = rdir / "sandboxes"
        removed_worktree = False
        if sandbox_root.is_dir():
            try:
                children = list(sandbox_root.iterdir())
            except OSError:
                children = []
            for child in children:
                if not child.is_dir():
                    continue
                removed = False
                try:
                    if (child / ".git").exists():
                        subprocess.run(
                            ["git", "-C", str(self.project), "worktree", "remove", "--force", str(child)],
                            capture_output=True, text=True, timeout=20,
                        )
                        removed_worktree = True
                        removed = not child.exists()
                except Exception:
                    pass
                if not removed:
                    try:
                        shutil.rmtree(child, ignore_errors=True)
                    except Exception:
                        pass
        if removed_worktree:
            try:
                subprocess.run(
                    ["git", "-C", str(self.project), "worktree", "prune"],
                    capture_output=True, text=True, timeout=10,
                )
            except Exception:
                pass
        try:
            shutil.rmtree(rdir)
        except OSError:
            pass

    def _cleanup_orphan_provisional(self, ctl: Dict[str, Any]) -> None:
        try:
            if is_poll_control(ctl):
                # Stop our steward child first, then terminate any tmux/pty
                # workers spawned before manifest publication and clean up the
                # unpublished run artifacts when every worker is confirmed gone.
                try:
                    self._kill_child()
                except Exception:
                    pass
                all_gone = self._terminate_poll_provisional(ctl)
                if all_gone:
                    self._remove_poll_orphan_artifacts()
                try:
                    transition_control(self.paths, expected_epoch=self.epoch, state="closing",
                                       extra={"reason": "dispatch_owner_lost"})
                except Exception:
                    pass
                return
            manifest = read_json(self.paths.manifest, None)
            hc = hc_bin()
            # Real hc has no `get --label`; label-filtered listing is `ls --all --label K=V`.
            call = hc_json_call(["ls", "--all", "--label", f"baton_fleet={self.paths.run_id}"], timeout=8.0)
            parsed = call.get("parsed")
            terminals: List[str] = []

            def _collect(items: Any) -> None:
                if not isinstance(items, (list, tuple)):
                    return
                for t in items:
                    addr = None
                    if isinstance(t, dict):
                        for key in ("address", "terminal", "id", "name"):
                            if t.get(key):
                                addr = str(t[key])
                                break
                    elif isinstance(t, str):
                        addr = t
                    if addr and addr not in terminals:
                        terminals.append(addr)

            if isinstance(parsed, list):
                _collect(parsed)
            elif isinstance(parsed, dict):
                _collect(parsed.get("terminals"))
                _collect(parsed.get("sessions"))
                _collect(parsed.get("items"))
            # Also cover any roster terminals already visible in a partially written manifest.
            for w in (manifest or {}).get("workers") or []:
                if isinstance(w, dict) and w.get("terminal") and str(w["terminal"]) not in terminals:
                    terminals.append(str(w["terminal"]))
            for addr in terminals:
                try:
                    subprocess.run([hc, "kill", addr], capture_output=True, text=True, timeout=8, env=_steward_env())
                    subprocess.run([hc, "rm", addr], capture_output=True, text=True, timeout=8, env=_steward_env())
                except Exception:
                    pass
            try:
                transition_control(self.paths, expected_epoch=self.epoch, state="closing",
                                   extra={"reason": "dispatch_owner_lost"})
            except Exception:
                pass
        except Exception:
            pass

    def _handle_crash_loop(self, detail: str) -> None:
        try:
            manifest = read_json(self.paths.manifest, None)
            if not isinstance(manifest, dict):
                return
            planned = record_crash_loop(self.paths, manifest, detail)
            if planned:
                execute_tier2_attempts(self.paths, manifest, planned)
        except Exception:
            pass

    def _check_child_stale(self) -> bool:
        """Return True if the child appears hung (not counting host sleep)."""
        if self.proc is None or self.proc.poll() is not None:
            return False
        hb = read_heartbeat(self.paths)
        ts = hb.get("ts_epoch")
        if ts is None:
            return False
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            return False
        now_wall = time.time()
        now_mono = time.monotonic()
        wall_delta = now_wall - self.last_wall
        mono_delta = now_mono - self.last_mono
        self.last_wall = now_wall
        self.last_mono = now_mono
        # Host sleep appears as a wall-clock jump much larger than monotonic.
        if wall_delta - mono_delta > 10.0:
            # Do not kill a healthy child after host resume; give a fresh window.
            self.last_stale_kill_mono = now_mono
            return False
        age = now_wall - ts
        if age > heartbeat_stale_seconds():
            if now_mono - self.last_stale_kill_mono < heartbeat_stale_seconds():
                return False
            self.last_stale_kill_mono = now_mono
            return True
        return False

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._signal)
        signal.signal(signal.SIGINT, self._signal)
        if not self.paths.fleets_dir.is_dir():
            return 0
        lock_fh = None
        try:
            lock_path = self.paths.steward_lock
            lock_fh = lock_path.open("a+")
            import fcntl
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_fh.close()
                return 0
            self._reap_orphan_child()
            if not self._spawn_child():
                return 2
            while not self.stop_requested:
                if self._control_exit():
                    break
                exit_code = self.proc.poll() if self.proc is not None else 0
                if exit_code is not None:
                    self._kill_child()
                    if exit_code == 0:
                        # The steward only returns 0 after a clean shutdown (for
                        # example all warm workers closed and nothing pending).
                        # Do not restart it and trigger a false crash loop.
                        break
                    now_m = time.monotonic()
                    self.restarts = [t for t in self.restarts if now_m - t <= 60.0]
                    self.restarts.append(now_m)
                    self._write_doc(state="restarting", last_exit_code=exit_code,
                                    last_error=f"steward exited rc={exit_code}", restarts=len(self.restarts))
                    if len(self.restarts) > 5:
                        if not self.crash_loop_reported:
                            self.crash_loop_reported = True
                            self._handle_crash_loop(f"steward restarted >5 times in 60s (last rc={exit_code})")
                        time.sleep(min(30.0, 2.0 if _test_mode() else 30.0))
                    else:
                        backoff = [0.5, 2.0, 5.0, 30.0][min(len(self.restarts) - 1, 3)]
                        if _test_mode():
                            backoff = min(backoff, 0.2)
                        deadline = time.monotonic() + backoff
                        while time.monotonic() < deadline and not self.stop_requested:
                            if self._control_exit():
                                break
                            time.sleep(0.05)
                        if self.stop_requested or self._control_exit():
                            break
                    if not self._spawn_child():
                        break
                    continue
                if self._check_child_stale():
                    self._write_doc(state="restarting", last_error="stale_heartbeat_kill")
                    self._kill_child()
                    now_m = time.monotonic()
                    self.restarts = [t for t in self.restarts if now_m - t <= 60.0]
                    self.restarts.append(now_m)
                    if len(self.restarts) > 5 and not self.crash_loop_reported:
                        self.crash_loop_reported = True
                        self._handle_crash_loop("steward stale heartbeat restarted >5 times in 60s")
                    if not self._spawn_child():
                        break
                    continue
                time.sleep(0.1 if _test_mode() else 0.25)
            self._kill_child()
            self._write_doc(state="stopped", stopped_at=now_utc())
            return 0
        finally:
            try:
                if lock_fh is not None:
                    import fcntl
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                    lock_fh.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Crash-loop + Tier-2 attempt execution helpers
# ---------------------------------------------------------------------------

def record_crash_loop(paths: RunPaths, manifest: Dict[str, Any], detail: str) -> List[Dict[str, Any]]:
    planned: List[Dict[str, Any]] = []
    try:
        with run_lock(paths):
            if is_tombstoned(paths) or control_state_of(paths) in ("closing", "closed"):
                return []
            latest = read_json(paths.manifest, None)
            if not isinstance(latest, dict):
                return []
            if not is_protocol_v2(latest):
                return []
            sup = latest.get("supervision") if isinstance(latest.get("supervision"), dict) else {}
            is_poll = is_poll_manifest(latest) or is_poll_control(read_control(paths))
            backend = str(latest.get("backend") or "tmux")
            extra = {"crash_loop": True, "degraded_detail": detail}
            if is_poll:
                extra.update({"observation_mode": "poll", "backend": backend})
            sup_caps = sup.get("capabilities") if isinstance(sup.get("capabilities"), dict) else None
            if is_poll and not (isinstance(sup_caps, dict) and sup_caps.get("observation_mode") == "poll"):
                sup_caps = poll_capabilities(backend)
            sup = make_supervision(
                "degraded",
                sup.get("reason") or ("local_poll_backend" if is_poll else "local_hc_coordinator"),
                capabilities=sup_caps,
                degraded_reason="crash_loop", extra=extra,
            )
            latest["supervision"] = sup
            store = SidecarStore(paths)
            state = store.load_state()
            queue = store.load_queue()
            inbox = store.load_inbox()
            for w in latest.get("workers") or []:
                qrec = store.queue_worker(queue, str(w.get("name") or ""))
                if qrec.get("items"):
                    set_queue_paused(queue, str(w.get("name")), "paused_no_supervisor", "steward crash_loop")
            ev = make_pending_event(kind="crash_loop", wake=True, detail=detail, meta={"tier2": True})
            ctl_doc = read_controller(paths)
            coordinator_attached = False if is_poll else bool(
                isinstance(ctl_doc, dict)
                and controller_state(ctl_doc) == "attached"
                and controller_lease_fresh(ctl_doc)
            )
            if coordinator_attached:
                record_episode(inbox, run_id=paths.run_id, worker=None, round_num=None,
                               kind="crash_loop", detail=detail, tier=2, wake=True)
            planned = plan_tier2_wakes(inbox, latest, pending_events=[ev],
                                       coordinator_unattached=(not coordinator_attached))
            store.commit_locked(
                latest, state=state, queue=queue, inbox=inbox,
                audit_events=[{"event": "fleet_supervision_degraded", "reason": "crash_loop", "detail": detail}],
                expected_epoch=None,
            )
    except Exception:
        return []
    return planned


def control_state_of(paths: RunPaths) -> str:
    ctl = read_control(paths)
    if not ctl:
        return "open"
    return str(ctl.get("state") or "open")


def _hc_get_for_validation(addr: str) -> Dict[str, Any]:
    res = hc_get_terminal(addr)
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "hc get failed"))
    return res.get("info") or {}


def execute_tier2_attempts(paths: RunPaths, manifest: Dict[str, Any], attempts: Sequence[Dict[str, Any]]) -> None:
    for attempt in attempts:
        try:
            _execute_one_tier2(paths, manifest, attempt)
        except Exception as exc:
            try:
                with run_lock(paths):
                    inbox = SidecarStore(paths).load_inbox()
                    _mark_attempt(inbox, attempt, "dispatch_failed", error=str(exc))
                    SidecarStore(paths).commit_locked(None, inbox=inbox)
            except Exception:
                pass


def due_pending_tier2_attempts(paths: RunPaths, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Return persisted pending_send attempts whose coalesce window has elapsed."""
    ts = float(now if now is not None else time.time())
    try:
        inbox = SidecarStore(paths).load_inbox()
    except Exception:
        return []
    due: List[Dict[str, Any]] = []
    for att in inbox.get("attempts") or []:
        if not isinstance(att, dict) or att.get("status") != "pending_send":
            continue
        try:
            nb = float(att.get("not_before_epoch") or 0.0)
        except (TypeError, ValueError):
            nb = 0.0
        if nb <= ts:
            due.append(att)
    return due


def tier2_predicate_holds(paths: RunPaths, store: SidecarStore, manifest: Dict[str, Any],
                          attempt: Dict[str, Any]) -> Tuple[bool, str]:
    """Re-check the wake predicate right before sending (fail-closed)."""
    if is_tombstoned(paths):
        return False, "tombstoned"
    ctl = read_control(paths)
    if ctl is not None and str(ctl.get("state") or "") in ("closing", "closed"):
        return False, f"control_{ctl.get('state')}"
    if not is_protocol_v2(manifest):
        return False, "not_protocol_v2"
    if manifest.get("status") in ("cleaning", "cleaned"):
        return False, "run_cleaning"
    if not manifest.get("owned_coordinator"):
        controller = read_controller(paths)
        if not isinstance(controller, dict):
            return False, "missing_controller_lease"
        cstate = controller_state(controller)
        if cstate != "attached":
            return False, f"controller_state:{cstate}"
        if not controller_lease_fresh(controller):
            return False, "controller_lease_expired"
    policy = str(manifest.get("notify_policy") or "attention")
    if policy == "none":
        return False, "notify_policy_none"
    kind = str(attempt.get("kind") or "")
    if kind == "run_settled":
        return (manifest.get("status") == "settled"), f"run_status_{manifest.get('status')}"
    sup = manifest.get("supervision") if isinstance(manifest.get("supervision"), dict) else {}
    if kind in ("steward_degraded", "crash_loop"):
        return (str(sup.get("mode") or "") == "degraded"), f"supervision_{sup.get('mode')}"
    worker = str(attempt.get("worker") or "")
    round_num = attempt.get("round")
    if worker and round_num is not None:
        try:
            rn = int(round_num)
        except (TypeError, ValueError):
            rn = -1
        rounds = store.list_rounds()
        matches = [r for r in rounds if str(r.get("worker") or "") == worker and int(r.get("round") or 0) == rn]
        if matches:
            rnd = max(matches, key=lambda r: str(r.get("delivery_id") or ""))
            st = str(rnd.get("state") or "")
            outcome = str(rnd.get("outcome") or "")
            if kind == "pane_closed_nonzero_exit":
                # An abnormal-exit round may settle the round while still requiring a wake.
                return (
                    bool(rnd.get("session_abnormal")) and st in ("settled_on_close", "attention", "unconfirmed"),
                    f"round_{st}",
                )
            if st in ("settled", "settled_on_close", "session_closed", "cancelled"):
                return False, f"round_{st}"
            if kind == "delivery_unknown":
                return (st == "delivery_unknown" or outcome == "delivery_unknown"), f"round_{st}"
            if kind in ("report_missing", "report_empty", "report_stale", "report_required_unwritable"):
                return (st in ("attention", "needs_confirmation", "unconfirmed") or outcome == kind), f"round_{st}"
            if kind in ("pane_closed_mid_round", "pane_closed_nonzero_exit"):
                return (st in ("attention", "unconfirmed") or outcome == kind), f"round_{st}"
            if kind == "host_restarted":
                return (outcome == "host_restarted" or st in ("attention", "unconfirmed")), f"round_{st}"
    return True, "open_episode"


def _mark_attempt(inbox: Dict[str, Any], attempt: Dict[str, Any], status: str,
                  *, error: Optional[str] = None, result: Any = None) -> None:
    aid = attempt.get("attempt_id")
    for a in inbox.get("attempts") or []:
        if a.get("attempt_id") == aid:
            a["status"] = status
            a["updated_at"] = now_utc()
            if error:
                a["error"] = error
            if result is not None:
                a["result"] = result
            if status in ("sent_ack", "sent_ok", "sent_unknown", "dispatch_failed", "skipped_coordinator_invalid"):
                a["completed_at"] = now_utc()
    ep_id = attempt.get("episode_id")
    for ep in inbox.get("episodes") or []:
        if ep.get("episode_id") == ep_id:
            ep["notified"] = True
            ep["notified_at"] = now_utc()
            ep["notify_status"] = status
    if attempt.get("kind") == "run_settled":
        inbox["settled_wake_sent"] = True


def _execute_one_tier2(paths: RunPaths, manifest: Dict[str, Any], attempt: Dict[str, Any]) -> None:
    # 0) Respect the coalesce window; pending attempts are retried by the loop.
    try:
        not_before = float(attempt.get("not_before_epoch") or 0.0)
    except (TypeError, ValueError):
        not_before = 0.0
    if not_before > time.time():
        return
    # 1) Fail-closed coordinator validation outside the run lock.
    validation = validate_coordinator_for_tier2(paths, manifest, _hc_get_for_validation)
    if not validation.get("ok"):
        with run_lock(paths):
            store = SidecarStore(paths)
            inbox = store.load_inbox()
            target = next((a for a in inbox.get("attempts") or [] if a.get("attempt_id") == attempt.get("attempt_id")), None)
            if target is None or target.get("status") != "pending_send":
                return
            _mark_attempt(inbox, attempt, "skipped_coordinator_invalid", error=str(validation.get("reason")))
            store.commit_locked(
                None, inbox=inbox,
                audit_events=[{"event": "fleet_tier2_skipped", "attempt_id": attempt.get("attempt_id"),
                               "reason": validation.get("reason")}],
            )
        return
    # 2) Re-check the episode/predicate and persist sending state before external I/O.
    send_manifest = manifest
    send_terminal = str(validation.get("terminal") or "")
    with run_lock(paths):
        store = SidecarStore(paths)
        inbox = store.load_inbox()
        latest = read_json(paths.manifest, None)
        if isinstance(latest, dict):
            send_manifest = latest
        target = next((a for a in inbox.get("attempts") or [] if a.get("attempt_id") == attempt.get("attempt_id")), None)
        if target is None or target.get("status") != "pending_send":
            return
        ep_id = target.get("episode_id")
        ep = next((e for e in inbox.get("episodes") or [] if e.get("episode_id") == ep_id), None)
        if ep is None or ep.get("state") != "open" or not ep.get("wake_requested"):
            _mark_attempt(inbox, target, "skipped_resolved", error="episode_resolved")
            store.commit_locked(
                None, inbox=inbox,
                audit_events=[{"event": "fleet_tier2_skipped", "attempt_id": target.get("attempt_id"),
                               "reason": "episode_resolved"}],
            )
            return
        # Controller binding must still be the one validated outside the lock.
        controller = read_controller(paths)
        ctl_ok = bool(
            isinstance(controller, dict)
            and controller_state(controller) == "attached"
            and controller_lease_fresh(controller)
            and str(controller.get("coordinator_terminal") or "") == send_terminal
            and str((controller.get("lease") or {}).get("id") or "") == str(validation.get("lease_id") or "")
            and (
                not validation.get("session_id")
                or str(controller.get("session_id") or "") == str(validation.get("session_id") or "")
            )
        )
        if not ctl_ok:
            _mark_attempt(inbox, target, "skipped_coordinator_invalid", error="coordinator_changed")
            store.commit_locked(
                None, inbox=inbox,
                audit_events=[{"event": "fleet_tier2_skipped", "attempt_id": target.get("attempt_id"),
                               "reason": "coordinator_changed"}],
            )
            return
        ok, why = tier2_predicate_holds(paths, store, send_manifest, target)
        if not ok:
            _mark_attempt(inbox, target, "skipped_resolved", error=why)
            store.commit_locked(
                None, inbox=inbox,
                audit_events=[{"event": "fleet_tier2_skipped", "attempt_id": target.get("attempt_id"),
                               "reason": why}],
            )
            return
        target["status"] = "sending"
        target["sending_at"] = now_utc()
        store.commit_locked(None, inbox=inbox)
    res = send_tier2_via_hc(
        send_manifest, attempt, hc_bin=hc_bin(), timeout=90, terminal=send_terminal,
    )
    with run_lock(paths):
        store = SidecarStore(paths)
        inbox = store.load_inbox()
        _mark_attempt(inbox, attempt, str(res.get("status") or "dispatch_failed"),
                      error=res.get("error"), result=res.get("result"))
        store.commit_locked(
            None, inbox=inbox,
            audit_events=[{"event": "fleet_tier2_notify", "attempt_id": attempt.get("attempt_id"),
                           "kind": attempt.get("kind"), "status": res.get("status")}],
        )


# ---------------------------------------------------------------------------
# Steward reconcile loop
# ---------------------------------------------------------------------------

class Steward:
    def __init__(self, paths: RunPaths, project: pathlib.Path, epoch: int) -> None:
        self.paths = paths
        self.project = project
        self.epoch = int(epoch)
        self.stop_requested = False
        self.events_seq = 0
        self.snapshot_seq = 0
        self.events_proc: Optional[subprocess.Popen] = None
        self.events_q: "queue_mod.Queue[Any]" = queue_mod.Queue()
        self.reader_thread: Optional[threading.Thread] = None
        self.terminal_events: Dict[str, Dict[str, Any]] = {}
        self.screen_cache: Dict[str, Dict[str, Any]] = {}
        self.tf_samples_mem: Dict[str, List[Dict[str, Any]]] = {}
        self.tf_last_text: Dict[str, Dict[str, Any]] = {}
        self.screen_final_samples: Dict[str, List[Dict[str, Any]]] = {}
        self.blocked_since: Dict[str, float] = {}
        self.host_restarted = False
        self.pending_host_suspend = False
        self.boot_id = host_boot_id()
        self.last_boot_check = 0.0
        self.last_wall: Optional[float] = None
        self.last_mono: Optional[float] = None
        self.loop_count = 0
        self.last_error: Optional[str] = None
        self.last_reconcile: Optional[str] = None
        self.any_close_poll = False
        self.any_live = False
        self.coordinator_lost = False
        self.coordinator_agent_ended = False
        self.coordinator_attached = True
        self.coordinator_seen_live = False
        self.coordinator_probe: Dict[str, Any] = {}
        self.poll_mode = False
        self.poll_backend_name = ""
        self._poll_rt: Any = None
        self._watch_signals: List[str] = []
        self._hb_lock = threading.Lock()
        # The sentinel spawns this child directly; when the sentinel dies the
        # child is re-parented and must stop instead of becoming a second
        # steward.
        self.sentinel_parent_pid = os.getppid()

    def _signal(self, signum: int, frame: Any) -> None:
        self.stop_requested = True

    def _parent_alive(self) -> bool:
        parent = int(self.sentinel_parent_pid or 0)
        if parent <= 1 or parent == os.getpid():
            return True
        return os.getppid() == parent

    def _signal_snapshot(self, paths: Optional[List[str]] = None) -> Dict[str, Any]:
        watch = list(self._watch_signals if paths is None else paths)
        out: Dict[str, Any] = {}
        for path_s in watch:
            try:
                st = os.stat(path_s)
                out[path_s] = (int(st.st_size), int(st.st_mtime_ns))
            except OSError:
                out[path_s] = None
        return out

    def _wait_tick(self, seconds: float, prior: Optional[Dict[str, Any]] = None) -> None:
        """Sleep between reconciles; wake early when a watched Stop signal changes."""
        seconds = max(0.0, float(seconds))
        deadline = time.monotonic() + seconds
        watch = list(self._watch_signals)
        if not watch:
            while not self.stop_requested and self._parent_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(0.05, remaining))
            return
        baseline = prior if isinstance(prior, dict) else self._signal_snapshot(watch)
        step = 0.01 if _test_mode() else 0.04
        while not self.stop_requested and self._parent_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(step, remaining))
            if self._signal_snapshot(watch) != baseline:
                return

    def _sync_poll_mode(self, manifest: Optional[Dict[str, Any]] = None) -> bool:
        ctl = read_control(self.paths)
        if is_poll_control(ctl):
            self.poll_mode = True
            self.poll_backend_name = (
                str(ctl.get("backend") or "")
                or self.poll_backend_name
                or "tmux"
            )
            return True
        if manifest is None:
            manifest = read_json(self.paths.manifest, None)
        if is_poll_manifest(manifest):
            self.poll_mode = True
            self.poll_backend_name = (
                str((manifest or {}).get("backend") or "")
                or self.poll_backend_name
                or "tmux"
            )
            return True
        return self.poll_mode

    def _poll_backend(self, manifest: Optional[Dict[str, Any]] = None) -> Any:
        name = str((manifest or {}).get("backend") or self.poll_backend_name or "tmux")
        if self._poll_rt is None or getattr(self._poll_rt, "name", None) != name:
            import baton_fleet
            self._poll_rt = baton_fleet.get_backend(name)
        self.poll_backend_name = name
        return self._poll_rt

    # ---- event subscription ------------------------------------------
    def _reader(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    self.events_q.put(obj)
        except Exception:
            pass
        finally:
            self.events_q.put(None)

    def _start_events(self) -> Dict[str, Any]:
        if self._sync_poll_mode():
            self.events_seq = 0
            self.snapshot_seq = 0
            return {"ok": True, "poll_mode": True, "snapshot_seq": 0, "terminals": 0}
        hc = hc_bin()
        self.events_proc = subprocess.Popen(
            [hc, "events", "--json", "--label", f"baton_fleet={self.paths.run_id}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, start_new_session=True, env=_steward_env(),
        )
        self.reader_thread = threading.Thread(target=self._reader, args=(self.events_proc,), daemon=True)
        self.reader_thread.start()
        deadline = time.monotonic() + handshake_timeout()
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                item = self.events_q.get(timeout=min(0.2, remaining))
            except queue_mod.Empty:
                if self.events_proc.poll() is not None:
                    break
                continue
            if item is None:
                break
            if isinstance(item, dict) and isinstance(item.get("seq"), int) and isinstance(item.get("terminals"), list):
                self.snapshot_seq = int(item["seq"])
                self.events_seq = max(self.events_seq, self.snapshot_seq)
                return {"ok": True, "snapshot_seq": self.snapshot_seq, "terminals": len(item.get("terminals") or [])}
            # tolerate an early heartbeat/missed before snapshot? keep waiting briefly
        return {"ok": False, "reason": "no_snapshot"}

    def _write_ready(self, ok: bool, extra: Optional[Dict[str, Any]] = None) -> None:
        try:
            payload = {
                "schema": SIDECAR_SCHEMA, "run_id": self.paths.run_id, "epoch": self.epoch,
                "handshake_ready": bool(ok), "child_pid": os.getpid(),
                "snapshot_seq": self.snapshot_seq, "at": now_utc(),
            }
            if extra:
                payload.update(extra)
            atomic_write_json(self.paths.ready, payload, create_parent=True)
        except Exception:
            pass

    # ---- event processing --------------------------------------------
    def _terminal_state(self, terminal: str) -> Dict[str, Any]:
        return self.terminal_events.setdefault(terminal, {
            "status_events": [], "turn_events": [], "finished": None,
            "removed": None, "restarted_seq": None, "created_seq": None,
            "latest_status": None, "latest_reported": None, "latest_turn": None,
            "max_working_seq": None, "max_natural_seq": None,
        })

    def _handle_event(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        seq = msg.get("seq")
        if seq is None:
            seq = params.get("seq")
        if isinstance(seq, int):
            self.events_seq = max(self.events_seq, seq)
        if method == "heartbeat":
            return
        if method == "missed":
            # Event gap: snapshot params; force full reconcile next step and
            # discard pre-gap samples (host sleep / stream loss).
            self.terminal_events.clear()
            self.pending_host_suspend = True
            return
        if method != "event":
            return
        etype = str(params.get("type") or "")
        terminal = str(params.get("terminal") or "")
        data = params.get("data") if isinstance(params.get("data"), dict) else {}
        if not terminal:
            return
        st = self._terminal_state(terminal)
        seq_i = int(seq) if isinstance(seq, int) else self.events_seq
        if etype == "created":
            st["created_seq"] = seq_i
        elif etype == "restarted":
            st["restarted_seq"] = seq_i
            st["finished"] = None
            st["removed"] = None
        elif etype == "status":
            status = data.get("status")
            reported = bool(data.get("reported", status is not None))
            state = None
            if isinstance(status, dict):
                state = status.get("state") or status.get("status")
            st["latest_status"] = status
            st["latest_reported"] = reported
            st["status_events"].append({"seq": seq_i, "status": status, "state": state,
                                        "reported": reported, "status_ms": data.get("status_ms")})
            st["status_events"] = st["status_events"][-100:]
            if state == "working":
                st["max_working_seq"] = max(st.get("max_working_seq") or 0, seq_i)
            elif state in ("idle", "done") and not (isinstance(status, dict) and status.get("state") in ("blocked", "error")):
                st["max_natural_seq"] = max(st.get("max_natural_seq") or 0, seq_i)
        elif etype == "turn":
            turn = data.get("turn")
            tstate = data.get("state")
            st["turn_events"].append({"seq": seq_i, "turn": turn, "state": tstate})
            st["turn_events"] = st["turn_events"][-100:]
            if isinstance(turn, int):
                st["latest_turn"] = max(int(st.get("latest_turn") or 0), turn)
            if tstate == "working":
                st["max_working_seq"] = max(st.get("max_working_seq") or 0, seq_i)
            elif tstate in ("done", "idle"):
                st["max_natural_seq"] = max(st.get("max_natural_seq") or 0, seq_i)
        elif etype in ("finished", "lost"):
            st["finished"] = {
                "seq": seq_i, "reason": data.get("reason"), "exit_code": data.get("exit_code"),
                "signal": data.get("signal"), "finished_ms": data.get("finished_ms"),
                "detected_epoch": time.time(),
            }
        elif etype == "removed":
            st["removed"] = {"seq": seq_i, "detected_epoch": time.time()}

    def _drain_events(self) -> bool:
        """Drain queued events. Returns False when the events stream ended."""
        while True:
            try:
                item = self.events_q.get_nowait()
            except queue_mod.Empty:
                return True
            if item is None:
                return False
            if isinstance(item, dict) and isinstance(item.get("seq"), int) and isinstance(item.get("terminals"), list) and "method" not in item:
                self.snapshot_seq = max(self.snapshot_seq, int(item["seq"]))
                self.events_seq = max(self.events_seq, int(item["seq"]))
                continue
            self._handle_event(item)

    # ---- host sleep / boot id ----------------------------------------
    def _detect_host_events(self, now: float, mono: float) -> None:
        if self.last_wall is not None and self.last_mono is not None:
            wall_delta = now - self.last_wall
            mono_delta = mono - self.last_mono
            if wall_delta - mono_delta >= 10.0:
                self.pending_host_suspend = True
        self.last_wall = now
        self.last_mono = mono
        if mono - self.last_boot_check >= (0.5 if _test_mode() else 2.0):
            self.last_boot_check = mono
            bid = host_boot_id()
            if self.boot_id and bid and bid != self.boot_id:
                self.host_restarted = True
            self.boot_id = bid

    # ---- observations outside run lock --------------------------------
    def _probe_coordinator(self, manifest: Dict[str, Any]) -> None:
        """Observe the controller terminal/agent session (warm lifetime).

        The controller document is authoritative for the bound terminal and
        session fingerprint.  A wrapper shell (agent exited, terminal still
        live), a changed agent process (different fingerprint), or a finished
        terminal all mean the bound agent session is gone.  Transient probe
        errors never assert loss.
        """
        probe: Dict[str, Any] = {
            "kind": "attached", "terminal": "", "reason": "",
            "session_fingerprint": "", "controller_state": "",
            "lease_id": "", "lease_fresh": False, "lease_needs_refresh": False,
            "observed_at": now_utc(),
        }
        if self.poll_mode or is_poll_manifest(manifest):
            self.poll_mode = True
            self.coordinator_lost = False
            self.coordinator_agent_ended = False
            # Poll runs have no coordinator lease to attach to.  Keep internal
            # planning unattached so Tier-2 wakes degrade to Tier-1 inbox only.
            self.coordinator_attached = False
            probe.update(kind="poll", reason="poll_backend_no_coordinator",
                         observation_mode="poll", lease_fresh=False)
            self.coordinator_probe = probe
            return
        self.coordinator_probe = probe
        if manifest.get("owned_coordinator"):
            self.coordinator_lost = False
            self.coordinator_agent_ended = False
            self.coordinator_attached = True
            probe["kind"] = "owned"
            return
        controller = read_controller(self.paths)
        ctl_state = controller_state(controller) if isinstance(controller, dict) else ""
        terminal = str((controller or {}).get("coordinator_terminal") or manifest.get("parent_terminal") or "")
        probe["terminal"] = terminal
        probe["controller_state"] = ctl_state
        if isinstance(controller, dict):
            lease = controller.get("lease") if isinstance(controller.get("lease"), dict) else {}
            probe["lease_id"] = str(lease.get("id") or "")
            fresh = controller_lease_fresh(controller)
            probe["lease_fresh"] = fresh
            try:
                expires = float(lease.get("expires_epoch"))
            except (TypeError, ValueError):
                expires = None
            try:
                ttl = float(lease.get("ttl_seconds") or 600)
            except (TypeError, ValueError):
                ttl = 600.0
            if fresh and expires is not None:
                probe["lease_needs_refresh"] = (expires - time.time()) <= max(60.0, ttl * 0.5)
            if ctl_state and ctl_state != "attached":
                if ctl_state == "coordinator_agent_session_ended":
                    self.coordinator_lost = True
                    self.coordinator_agent_ended = True
                    self.coordinator_attached = False
                    probe["kind"] = "agent_ended"
                else:
                    self.coordinator_lost = True
                    self.coordinator_agent_ended = False
                    self.coordinator_attached = False
                    probe["kind"] = "lost"
                probe["reason"] = str(controller.get("end_reason") or ctl_state)
                return
        if not terminal:
            self.coordinator_lost = False
            self.coordinator_agent_ended = False
            self.coordinator_attached = True
            return
        res = hc_get_terminal(terminal)
        if res.get("ok"):
            info = res.get("info") if isinstance(res.get("info"), dict) else {}
            state = str(info.get("state") or "")
            if state == "live":
                ident = coordinator_identity_check(info, expected_terminal=terminal)
                if ident.get("ok"):
                    fp = str(ident.get("session_fingerprint") or "")
                    stored = str((controller or {}).get("session_id") or "")
                    if stored and fp and fp != stored:
                        self.coordinator_lost = True
                        self.coordinator_agent_ended = True
                        self.coordinator_attached = False
                        probe.update(kind="agent_ended", reason="coordinator_session_changed",
                                     session_fingerprint=fp)
                    else:
                        self.coordinator_lost = False
                        self.coordinator_agent_ended = False
                        self.coordinator_attached = True
                        self.coordinator_seen_live = True
                        probe.update(kind="attached", reason=str(ident.get("reason") or "agent_foreground"),
                                     session_fingerprint=fp)
                else:
                    reason = str(ident.get("reason") or "agent_session_unconfirmed")
                    if reason in ("wrapper_shell_not_agent", "not_an_agent_session",
                                  "owned_dummy_coordinator", "terminal_mismatch"):
                        self.coordinator_lost = True
                        self.coordinator_agent_ended = True
                        self.coordinator_attached = False
                        probe.update(kind="agent_ended", reason=reason)
                    else:
                        # Unconfirmed identity is not treated as an irreversible
                        # loss; Tier-2 validation still fails closed.
                        self.coordinator_attached = False
                        probe.update(kind="unconfirmed", reason=reason)
            elif state in ("finished", "exited", "dead"):
                self.coordinator_lost = True
                self.coordinator_agent_ended = False
                self.coordinator_attached = False
                probe.update(kind="lost", reason=f"terminal_{state}")
            else:
                probe.update(kind="indeterminate", reason=f"terminal_state:{state}")
        elif res.get("missing"):
            self.coordinator_lost = True
            self.coordinator_agent_ended = False
            self.coordinator_attached = False
            probe.update(kind="lost", reason="terminal_missing")
        else:
            # Transient probe errors never assert coordinator loss.
            probe.update(kind="indeterminate", reason=str(res.get("error") or "probe_error"))

    def _worker_dicts(self, manifest: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for w in manifest.get("workers") or []:
            name = str(w.get("name") or "")
            if name:
                out[name] = w
        return out

    def _read_screen_throttled(self, worker: Dict[str, Any], *, force: bool = False) -> str:
        name = str(worker.get("name") or "")
        now_m = time.monotonic()
        cache = self.screen_cache.get(name) or {}
        if not force and cache and now_m - float(cache.get("mono") or 0) < screen_poll_seconds():
            return str(cache.get("text") or "")
        text = hc_read_text(str(worker.get("terminal") or ""), lines=80)
        prev = cache.get("text")
        stable_count = int(cache.get("stable_count") or 0) + 1 if prev == text else 1
        self.screen_cache[name] = {"text": text, "mono": now_m, "stable_count": stable_count,
                                   "since": cache.get("since") if prev == text else now_m}
        return text

    def _record_poll_screen(self, worker: Dict[str, Any], text: str) -> Dict[str, Any]:
        name = str(worker.get("name") or "")
        now_m = time.monotonic()
        cache = self.screen_cache.get(name) or {}
        prev = cache.get("text")
        stable_count = int(cache.get("stable_count") or 0) + 1 if prev == text else 1
        entry = {
            "text": text, "mono": now_m, "stable_count": stable_count,
            "since": cache.get("since") if prev == text else now_m,
        }
        self.screen_cache[name] = entry
        return entry

    def _prepare(self, manifest: Dict[str, Any], rounds_snapshot: List[Dict[str, Any]],
                 state: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
        from baton_fleet import _has_blocking_dialog, _is_prompt_ready_screen, detect_folder_trust_keys
        if state is None:
            try:
                state = SidecarStore(self.paths).load_state()
            except Exception:
                state = None
        if isinstance(state, dict) and state.get("workers") and manifest.get("workers"):
            # Probe the sidecar-authoritative worker view, not the raw manifest
            # projection: follow-up delivery_unknown flags live only in state.
            manifest = copy.deepcopy(manifest)
            overlay_state_onto_manifest(manifest, state)
        active_by_worker: Dict[str, Dict[str, Any]] = {}
        for r in rounds_snapshot:
            if r.get("state") not in TERMINAL_ROUND_STATES:
                active_by_worker[str(r.get("worker") or "")] = r
        prepared: Dict[str, Dict[str, Any]] = {}
        final_ev = str(manifest.get("final_evidence") or "auto")
        is_remote_run = bool(manifest.get("machine"))
        for w in manifest.get("workers") or []:
            name = str(w.get("name") or "")
            terminal = str(w.get("terminal") or "")
            prep: Dict[str, Any] = {"name": name, "terminal": terminal, "prepared_epoch": time.time()}
            if w.get("status") == "stopped":
                prep.update({"stopped": True, "closed": True, "state": "stopped",
                             "live_status": "stopped", "working": False, "blocked_or_error": False})
                prepared[name] = prep
                continue
            rnd = active_by_worker.get(name)
            stop_sig = stop_hook.fresh_signal(w, rnd) if isinstance(rnd, dict) else None
            ev = self.terminal_events.get(terminal) or {}
            is_poll_worker = self.poll_mode or is_poll_manifest(manifest)
            poll_obs: Optional[Dict[str, Any]] = None
            poll_backend: Any = None
            poll_screen_stable = 0
            if is_poll_worker:
                poll_backend = self._poll_backend(manifest)
                poll_obs = observe.probe_worker(
                    poll_backend, w,
                    baseline=(rnd.get("baseline") if isinstance(rnd, dict) else None),
                    lines=observe.POLL_SCREEN_TAIL_LINES,
                )
                state = str(poll_obs.get("state") or "unknown")
                closed = state in ("exited", "missing")
                missing = state == "missing"
                probe_error = bool(poll_obs.get("probe_error"))
                hc_state = state
                exit_code = poll_obs.get("exit_code")
                exit_reason = poll_obs.get("exit_reason")
                exit_signal = poll_obs.get("exit_signal")
                exit_ok = bool(
                    closed
                    and isinstance(exit_code, (int, float)) and not isinstance(exit_code, bool)
                    and int(exit_code) == 0 and exit_signal is None
                )
                live_status = str(poll_obs.get("live_status") or "unknown")
                reported = poll_obs.get("reported")
                working = bool(poll_obs.get("working")) and not closed
                blocked = bool(poll_obs.get("blocked_or_error"))
                trust_dialog = bool(poll_obs.get("trust_dialog")) and not closed
                prompt_ready = bool(poll_obs.get("prompt_ready"))
                prompt_ready_raw = prompt_ready
                screen = str(poll_obs.get("screen") or "")
                cache_entry = self._record_poll_screen(w, screen)
                poll_screen_stable = int(cache_entry.get("stable_count") or 0)
                turn = int(poll_obs.get("turn") or 0)
            else:
                res = hc_get_terminal(terminal)
                info = res.get("info") if isinstance(res.get("info"), dict) else None
                closed = False
                missing = False
                probe_error = False
                hc_state = "unknown"
                exit_code = None
                exit_reason = None
                exit_signal = None
                if res.get("ok"):
                    hc_state = str((info or {}).get("state") or "unknown")
                    if hc_state == "live":
                        closed = False
                    elif hc_state in ("finished", "exited", "dead"):
                        closed = True
                        exit_code = (info or {}).get("exit_code")
                        exit_reason = (info or {}).get("reason")
                        exit_signal = (info or {}).get("signal")
                    elif hc_state == "missing":
                        closed = True
                        missing = True
                    else:
                        probe_error = True
                elif res.get("missing"):
                    closed = True
                    missing = True
                elif ev.get("finished") or ev.get("removed"):
                    closed = True
                    missing = ev.get("finished") is None
                else:
                    probe_error = True
                if closed:
                    fin = ev.get("finished") if isinstance(ev.get("finished"), dict) else None
                    if fin:
                        if fin.get("exit_code") is not None:
                            exit_code = fin.get("exit_code")
                        if fin.get("reason"):
                            exit_reason = fin.get("reason")
                        if fin.get("signal") is not None:
                            exit_signal = fin.get("signal")
                    # Presentation-only flag; canonical settlement maps exit independently.
                    exit_ok = bool(
                        isinstance(exit_code, (int, float)) and not isinstance(exit_code, bool)
                        and int(exit_code) == 0 and exit_signal is None
                    )
                else:
                    exit_ok = False

                raw_status = (info or {}).get("status")
                status_state = ""
                if isinstance(raw_status, dict):
                    status_state = str(raw_status.get("state") or raw_status.get("status") or "")
                elif isinstance(raw_status, str):
                    status_state = raw_status
                reported_field = (info or {}).get("reported")
                if isinstance(reported_field, bool):
                    reported = reported_field
                elif raw_status is not None:
                    reported = True
                elif info is not None:
                    reported = False
                else:
                    static = capabilities_for(str(w.get("agent") or ""))
                    reported = None if closed else bool(static.get("reported_status"))
                if closed:
                    live_status = "exited" if not missing else "missing"
                elif probe_error:
                    live_status = "unknown"
                elif status_state:
                    live_status = status_state
                else:
                    live_status = "unknown"
                working = (not closed) and live_status == "working"
                blocked = (not closed) and live_status in ("blocked", "error")
                turn_raw = (info or {}).get("turn")
                turn = int(turn_raw) if isinstance(turn_raw, (int, float)) else int(ev.get("latest_turn") or 0)
                event_turn = ev.get("latest_turn")
                if isinstance(event_turn, int) and event_turn > turn:
                    turn = event_turn
                # screen sampling
                screen = ""
                prompt_ready = True
                prompt_ready_raw = True
                trust_dialog = False
                if not closed:
                    need_screen = blocked or reported is False or bool(active_by_worker.get(name))
                    followup_stop = bool(
                        isinstance(rnd, dict) and rnd.get("stop_signal_followup_pending")
                    )
                    if need_screen:
                        screen = self._read_screen_throttled(
                            w, force=bool(stop_sig) or followup_stop
                        )
                        try:
                            trust_dialog = bool(detect_folder_trust_keys(screen)) or bool(_has_blocking_dialog(screen))
                        except Exception:
                            trust_dialog = False
                        if reported is False:
                            try:
                                prompt_ready = bool(_is_prompt_ready_screen(screen))
                            except Exception:
                                prompt_ready = False
                            prompt_ready_raw = prompt_ready
                        if trust_dialog:
                            blocked = True
                else:
                    # Closed terminals have no screen prompt to observe.
                    prompt_ready = False
                    prompt_ready_raw = False
            if (not is_poll_worker) and isinstance(rnd, dict) and rnd.get("stop_signal_followup_pending"):
                prep["stop_signal_followup"] = True
            report_path = pathlib.Path(str(rnd.get("report", {}).get("path") if rnd else (w.get("report_path") or "")))
            remote_round = bool(is_remote_run or (rnd and rnd.get("report_remote_unreachable")))
            if remote_round:
                # The report path lives on the remote machine; the local
                # steward must never read a stale/local file at that path.
                fresh_report = {
                    "exists": False, "non_empty": False, "size": None, "mtime_ns": None,
                    "sha256": None, "text": None, "error": "remote_report_unreachable",
                    "remote_unreachable": True,
                }
            else:
                fresh_report = read_report(report_path) if str(report_path) else {"exists": False, "non_empty": False, "text": None}
            fresh_report["ts"] = prep["prepared_epoch"]
            fresh_sample = {
                "exists": bool(fresh_report.get("exists")),
                "size": fresh_report.get("size"),
                "mtime_ns": fresh_report.get("mtime_ns"),
                "sha256": fresh_report.get("sha256"),
                "ts": prep["prepared_epoch"],
            }
            # event-derived observations for current active round
            event_obs = self._derive_event_obs(rnd, ev, fresh_report, turn, reported, closed=closed)
            # explicit screen_final capture (only while live; pre-close capture)
            screen_final_capture: Optional[Dict[str, Any]] = None
            if (not closed) and rnd and not bool(rnd.get("report_writable", True)) and final_ev == "screen":
                do_read = True
                if remote_round and not is_poll_worker:
                    # Remote screen reads go through `hc read` (stitched output
                    # can take up to ~15s).  Only sample after delivery is
                    # confirmed and post-delivery progress was observed, and
                    # never sample pre-start/boot screens: those would settle as
                    # stale screen_final evidence or poison the sample pair.
                    delivered_confirmed = bool(
                        rnd.get("delivery_confirmed_by") in ("backend_ack", "manual_ack")
                        or w.get("delivery_confirmed_by") in ("backend_ack", "manual_ack")
                        or rnd.get("state") in ("delivered", "running")
                    )
                    progress_reasons = {
                        "working_observed", "turn_advanced", "report_digest_changed",
                        "event_idle_or_done", "transcript_final", "done_sentinel_observed",
                    }
                    existing_start = list(rnd.get("start_evidence") or [])
                    persisted_progress = bool(set(existing_start) & progress_reasons)
                    base_turn = int((rnd.get("baseline") or {}).get("turn") or 0)
                    current_progress = bool(
                        working
                        or (event_obs.get("working_seq") or 0) > 0
                        or int(turn or 0) > base_turn
                        or event_obs.get("digest_changed")
                        or (event_obs.get("natural_before_close")
                            and (event_obs.get("natural_seq") or 0) > 0)
                    )
                    has_progress = bool(
                        persisted_progress or current_progress
                        or rnd.get("natural_completion_observed")
                    )
                    if has_progress and not persisted_progress:
                        # First progress observation for this round: discard any
                        # samples retained from before delivery/start.
                        self.screen_final_samples.pop(name, None)
                    arr_existing = self.screen_final_samples.get(name) or []
                    if not (delivered_confirmed and has_progress):
                        do_read = False
                        # Never retain samples captured before round progress.
                        self.screen_final_samples.pop(name, None)
                    else:
                        candidate = (not working) and (not blocked)
                        if candidate:
                            if reported is False:
                                candidate = bool(prompt_ready)
                            else:
                                candidate = live_status in ("idle", "done")
                        if not candidate:
                            do_read = False
                        elif arr_existing:
                            # One fresh read per quiet window; no fixed sample cap.
                            last_ts = float(arr_existing[-1].get("ts") or 0.0)
                            if prep["prepared_epoch"] - last_ts < quiet_seconds():
                                do_read = False
                if do_read:
                    if is_poll_worker:
                        rr = observe.read_json(w, poll_backend, lines=DEFAULT_SCREEN_FINAL_LINES)
                    else:
                        rr = hc_read_json(terminal, lines=clamp_screen_lines(DEFAULT_SCREEN_FINAL_LINES), timeout=25.0)
                    rc = parse_hc_read_result(rr)
                    samp = {
                        "text": rc.get("text") or "", "complete": bool(rc.get("complete")),
                        "blocked": bool(rc.get("blocked")), "error": bool(rc.get("error")),
                        "how": rc.get("how"), "ts": prep["prepared_epoch"], "why": rc.get("why"),
                        "non_empty": bool(rc.get("non_empty")),
                        "truncated": bool(rc.get("truncated")),
                    }
                    arr = self.screen_final_samples.setdefault(name, [])
                    arr.append(samp)
                    arr[:] = arr[-4:]
                    ev_scr = screen_final_evidence(arr, lines=DEFAULT_SCREEN_FINAL_LINES, quiet_seconds=quiet_seconds())
                    if ev_scr.get("valid"):
                        ev_scr["captured_at_epoch"] = prep["prepared_epoch"]
                        if remote_round and not is_poll_worker:
                            ev_scr["after_progress"] = True
                        screen_final_capture = ev_scr
                    else:
                        # keep last text for diagnostics (run-dir only)
                        last_any = arr[-1] if arr else None
                        usable = bool(
                            last_any and last_any.get("complete")
                            and not last_any.get("blocked") and not last_any.get("error")
                            and str(last_any.get("text") or "").strip()
                        )
                        screen_final_capture = {
                            "valid": False, "reason": ev_scr.get("reason"),
                            "text": (last_any or {}).get("text") or "",
                            "complete": bool((last_any or {}).get("complete")),
                            "blocked": bool((last_any or {}).get("blocked")),
                            "error": bool((last_any or {}).get("error")),
                            "stable": False, "how": (last_any or {}).get("how"),
                            "lines": DEFAULT_SCREEN_FINAL_LINES, "sha256": None,
                            "how_read": (last_any or {}).get("how"),
                            "why": (last_any or {}).get("why"),
                            "non_empty": bool((last_any or {}).get("non_empty")),
                            "truncated": bool((last_any or {}).get("truncated")),
                            "usable": usable,
                        }
                        if remote_round and not is_poll_worker:
                            screen_final_capture["after_progress"] = True
            # transcript_final candidate
            tf_candidate: Optional[Dict[str, Any]] = None
            tf_reason = None
            if rnd and inactive_binding_needs_transcript(rnd, manifest, final_ev):
                baseline_epoch = None
                delivery_baseline = rnd.get("delivered_at") or rnd.get("delivery_attempt_at")
                if delivery_baseline:
                    baseline_epoch = epoch_from_iso(delivery_baseline)
                elif rnd.get("delivery_attempt_epoch") is not None:
                    try:
                        baseline_epoch = float(rnd.get("delivery_attempt_epoch"))
                    except (TypeError, ValueError):
                        baseline_epoch = None
                elif rnd.get("delivered_epoch") is not None:
                    try:
                        baseline_epoch = float(rnd.get("delivered_epoch"))
                    except (TypeError, ValueError):
                        baseline_epoch = None
                if baseline_epoch is None:
                    # No delivery attempt recorded yet: never attribute an older
                    # transcript message to this round.
                    tf_candidate = None
                    tf_reason = "not_delivered"
                    tf = {"valid": False, "reason": "not_delivered"}
                else:
                    try:
                        tf = find_transcript_final(
                            self.project, w, rnd, run_id=self.paths.run_id,
                            delivery_baseline_epoch=baseline_epoch,
                        )
                    except Exception as exc:
                        tf = {"valid": False, "reason": f"transcript_error:{exc}"}
                    if tf.get("valid"):
                        tf_candidate = tf
                    else:
                        tf_reason = str(tf.get("reason") or "unavailable")
            # Prompt-ready hardening for non-OSC workers: a visible prompt is
            # only trusted after the same screen text was sampled at least
            # twice and stayed unchanged for quiet_seconds().
            cache_snap = self.screen_cache.get(name) or {}
            screen_stable_count = (
                poll_screen_stable if is_poll_worker
                else int(cache_snap.get("stable_count") or 0)
            )
            screen_since = float(cache_snap.get("since") or 0.0) if cache_snap else 0.0
            screen_stable_seconds = (
                max(0.0, time.monotonic() - screen_since)
                if (screen_stable_count >= 2 and screen_since > 0.0) else 0.0
            )
            screen_quiet = bool(
                (not closed) and screen_stable_count >= 2
                and screen_stable_seconds >= quiet_seconds()
            )
            static_reported = bool(capabilities_for(
                str(w.get("agent") or ""), report_writable=True
            ).get("reported_status"))
            reported_gate = reported if isinstance(reported, bool) else static_reported
            prompt_ready_raw = bool(prompt_ready_raw)
            if not reported_gate:
                prompt_ready = bool(prompt_ready_raw and screen_quiet)
            else:
                prompt_ready = prompt_ready_raw
            prep.update({
                "stopped": False, "closed": closed, "missing": missing, "hc_state": hc_state,
                "probe_error": probe_error, "live_status": live_status, "reported": reported,
                "working": working, "blocked_or_error": blocked, "trust_dialog": trust_dialog,
                "prompt_ready": prompt_ready, "prompt_ready_raw": prompt_ready_raw,
                "screen_quiet": screen_quiet, "turn": turn, "screen": screen,
                "screen_stable_count": screen_stable_count,
                "screen_stable_seconds": screen_stable_seconds,
                "fresh_report": fresh_report, "fresh_sample": fresh_sample,
                "exit_code": exit_code, "exit_reason": exit_reason, "exit_signal": exit_signal,
                "exit_ok": exit_ok, "missing_terminal": missing,
                "screen_final_capture": screen_final_capture,
                "remote_round": remote_round,
                "transcript_candidate": tf_candidate, "transcript_reason": tf_reason,
                "event_obs": event_obs,
                "stop_signal": stop_sig,
            })
            if is_poll_worker and isinstance(poll_obs, dict):
                prep.update({
                    "observation_mode": "poll",
                    "poll": True,
                    "poll_backend": str(manifest.get("backend") or getattr(poll_backend, "name", "") or ""),
                    "done_status": poll_obs.get("done_status"),
                    "done_summary": ((poll_obs.get("done_info") or {}).get("summary") if isinstance(poll_obs.get("done_info"), dict) else None),
                    "osc_reported": bool(poll_obs.get("osc_reported")),
                    "osc_state": poll_obs.get("osc_state"),
                    "poll_observation_source": poll_obs.get("observation_source"),
                    "screen_error": poll_obs.get("screen_error"),
                })
            prepared[name] = prep
        return prepared

    def _derive_event_obs(self, rnd: Optional[Dict[str, Any]], ev: Dict[str, Any],
                          fresh_report: Dict[str, Any], turn: int,
                          reported: Optional[bool], closed: bool = False) -> Dict[str, Any]:
        if not rnd:
            return {}
        floor = int(rnd.get("event_floor_seq") or 0)
        baseline = rnd.get("baseline") or {}
        base_turn = int(baseline.get("turn") or 0)
        base_sha = (rnd.get("report") or {}).get("baseline_sha256")
        base_exists = bool((rnd.get("report") or {}).get("baseline_exists"))
        digest_changed = bool(fresh_report.get("sha256")) and (
            fresh_report.get("sha256") != base_sha or (not base_exists and base_sha is None)
        )
        turn_advanced = turn > base_turn
        status_events = [e for e in (ev.get("status_events") or []) if int(e.get("seq") or 0) > floor]
        turn_events = [e for e in (ev.get("turn_events") or []) if int(e.get("seq") or 0) > floor]
        # Working events (any reported source) establish that work started after floor.
        working_seqs = [int(e.get("seq") or 0) for e in status_events if e.get("state") == "working"]
        working_seqs += [int(e.get("seq") or 0) for e in turn_events if e.get("state") == "working"]
        working_seq = max(working_seqs) if working_seqs else None

        def _status_natural(e: Dict[str, Any]) -> bool:
            if e.get("state") not in ("idle", "done"):
                return False
            if e.get("reported") is False:
                return False
            status = e.get("status")
            if isinstance(status, dict):
                if status.get("blocked") or status.get("error"):
                    return False
                inner = str(status.get("state") or status.get("status") or "")
                if inner in ("blocked", "error", "working"):
                    return False
            return True

        natural_seqs: List[int] = []
        for e in status_events:
            if not _status_natural(e):
                continue
            seq_e = int(e.get("seq") or 0)
            had_work_before = any(w < seq_e for w in working_seqs)
            # Exclude boot/stale idle status events that belong to an earlier
            # turn: a natural status event must be backed by observed work.
            # Once the terminal is closed, an exit-induced turn bump or late
            # report write must not impersonate a natural completion.
            if had_work_before or (not closed and (turn_advanced or digest_changed)):
                natural_seqs.append(seq_e)
        natural_seqs += [int(e.get("seq") or 0) for e in turn_events
                         if e.get("state") in ("idle", "done")
                         and isinstance(e.get("turn"), int) and e["turn"] > base_turn
                         and (not closed or any(w < int(e.get("seq") or 0) for w in working_seqs))]
        natural_seq = max(natural_seqs) if natural_seqs else None
        finished = ev.get("finished") if isinstance(ev.get("finished"), dict) else None
        removed = ev.get("removed") if isinstance(ev.get("removed"), dict) else None
        finished_seq = None
        if finished and finished.get("seq") is not None:
            finished_seq = int(finished["seq"])
        elif removed and removed.get("seq") is not None:
            finished_seq = int(removed["seq"])
        if finished_seq is not None and finished_seq <= floor:
            finished_seq = None
        # Natural completion event must precede finish/removal and must not be
        # followed by another working event for this delivery.
        natural_before_close = bool(natural_seq and (finished_seq is None or natural_seq < finished_seq))
        if natural_before_close and working_seq is not None and natural_seq < working_seq:
            natural_before_close = False
        post_close_working = bool(
            working_seq is not None and finished_seq is not None and working_seq > finished_seq
        )
        restarted_seq = ev.get("restarted_seq")
        identity_changed = bool(restarted_seq is not None and int(restarted_seq) > floor)
        return {
            "floor": floor, "baseline_turn": base_turn, "turn": turn,
            "digest_changed": digest_changed,
            "working_seq": working_seq, "natural_seq": natural_seq,
            "natural_before_close": natural_before_close,
            "finished_seq": finished_seq, "post_close_working": post_close_working,
            "identity_changed": identity_changed,
            "turn_advanced": turn_advanced,
        }

    # ---- canonical step under run lock --------------------------------
    def _step(self, manifest_in: Dict[str, Any], prepared: Dict[str, Dict[str, Any]],
              now: float) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], float]:
        qsec = quiet_seconds()
        planned: List[Dict[str, Any]] = []
        jobs: List[Dict[str, Any]] = []
        project_events: List[Dict[str, Any]] = []
        poll_hint = poll_seconds()
        self.any_close_poll = False
        self.any_live = False
        with run_lock(self.paths):
            if is_tombstoned(self.paths):
                raise SidecarClosedError("tombstoned")
            ctl = read_control(self.paths)
            if ctl is not None:
                if int(ctl.get("epoch") or 0) != self.epoch:
                    raise SidecarClosedError("epoch changed")
                if str(ctl.get("state") or "") in ("closing", "closed"):
                    raise SidecarClosedError(f"control {ctl.get('state')}")
                if str(ctl.get("state") or "") == "provisional":
                    return planned, jobs, project_events, poll_hint
            manifest = read_json(self.paths.manifest, None)
            if not isinstance(manifest, dict) or not is_protocol_v2(manifest):
                return planned, jobs, project_events, poll_hint
            store = SidecarStore(self.paths)
            state = store.load_state()
            queue = store.load_queue()
            inbox = store.load_inbox()
            old_settlement = store.load_settlement()
            rounds = store.list_rounds()
            rounds_by_key: Dict[Tuple[str, int, str], Dict[str, Any]] = {
                (str(r.get("worker") or ""), int(r.get("round") or 0), str(r.get("delivery_id") or "")): r
                for r in rounds
            }
            state_dirty = False
            queue_dirty = False
            inbox_dirty = False
            manifest_dirty = False
            settlement_dirty = False
            audit: List[Dict[str, Any]] = []
            changed_rounds: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
            pending_events: List[Dict[str, Any]] = []
            workers = manifest.get("workers") or []
            workers_by_name = {str(w.get("name") or ""): w for w in workers}

            def mark_round(r: Dict[str, Any]) -> None:
                r["updated_at"] = now_utc()
                changed_rounds[(str(r.get("worker") or ""), int(r.get("round") or 0), str(r.get("delivery_id") or ""))] = r

            def sw_for(name: str) -> Dict[str, Any]:
                nonlocal state_dirty
                before = copy.deepcopy((state.get("workers") or {}).get(name))
                sw = store.state_worker(state, name)
                if before is None:
                    state_dirty = True
                return sw

            # ---- controller binding / coordinator session transitions ----
            controller = read_controller(self.paths)
            is_poll_run = self.poll_mode or is_poll_manifest(manifest) or is_poll_control(ctl)
            if is_poll_run:
                # Poll-observed local backends have no coordinator terminal or
                # lease.  Internal planning stays unattached (Tier-1 only); the
                # public controller view is synthesized by the manager.
                self.coordinator_lost = False
                self.coordinator_agent_ended = False
                self.coordinator_attached = False
            elif isinstance(controller, dict) and not manifest.get("owned_coordinator"):
                probe = self.coordinator_probe if isinstance(self.coordinator_probe, dict) else {}
                lease = controller.get("lease") if isinstance(controller.get("lease"), dict) else {}
                probe_matches = bool(
                    probe
                    and str(probe.get("terminal") or "") == str(controller.get("coordinator_terminal") or "")
                    and str(probe.get("lease_id") or "") == str(lease.get("id") or "")
                )
                cstate = controller_state(controller)
                if cstate == "attached" and probe_matches and probe.get("kind") == "agent_ended":
                    controller["state"] = "coordinator_agent_session_ended"
                    controller["ended_at"] = now_utc()
                    controller["end_reason"] = str(probe.get("reason") or "agent_session_ended")
                    try:
                        atomic_write_json(self.paths.controller, controller, create_parent=True)
                    except Exception:
                        pass
                    audit.append({
                        "event": "fleet_coordinator_agent_session_ended",
                        "terminal": controller.get("coordinator_terminal"),
                        "reason": controller.get("end_reason"),
                        "session_id": controller.get("session_id"),
                    })
                    if _open_episode(inbox, self.paths.run_id, None, None,
                                     "coordinator_agent_session_ended") is None:
                        record_episode(
                            inbox, run_id=self.paths.run_id, worker=None, round_num=None,
                            kind="coordinator_agent_session_ended",
                            detail=f"coordinator agent session ended ({controller.get('end_reason')}); Tier-2 suppressed",
                            tier=1, wake=False, now=now,
                        )
                        inbox_dirty = True
                elif cstate == "attached" and probe_matches and probe.get("kind") == "lost":
                    controller["state"] = "coordinator_lost"
                    controller["ended_at"] = now_utc()
                    controller["end_reason"] = str(probe.get("reason") or "coordinator_lost")
                    try:
                        atomic_write_json(self.paths.controller, controller, create_parent=True)
                    except Exception:
                        pass
                    audit.append({
                        "event": "fleet_coordinator_lost",
                        "terminal": controller.get("coordinator_terminal"),
                        "reason": controller.get("end_reason"),
                        "session_id": controller.get("session_id"),
                    })
                    if _open_episode(inbox, self.paths.run_id, None, None, "coordinator_lost") is None:
                        record_episode(
                            inbox, run_id=self.paths.run_id, worker=None, round_num=None,
                            kind="coordinator_lost",
                            detail=f"coordinator terminal lost ({controller.get('end_reason')}); Tier-2 suppressed",
                            tier=1, wake=False, now=now,
                        )
                        inbox_dirty = True
                elif (cstate == "attached" and probe_matches and probe.get("kind") == "attached"
                      and probe.get("lease_needs_refresh")):
                    # Auxiliary steward observation of a confirmed live agent
                    # process refreshes the lease before expiry.
                    lease = dict(lease)
                    try:
                        ttl = int(lease.get("ttl_seconds") or 600)
                    except (TypeError, ValueError):
                        ttl = 600
                    now_e = now_epoch()
                    lease.update({
                        "expires_at": iso_from_epoch(now_e + ttl),
                        "expires_epoch": now_e + ttl,
                        "ttl_seconds": ttl,
                        "refreshed_at": now_utc(),
                    })
                    controller["lease"] = lease
                    controller["last_activity"] = now_utc()
                    if not controller.get("session_id") and probe.get("session_fingerprint"):
                        controller["session_id"] = str(probe.get("session_fingerprint") or "")
                    try:
                        atomic_write_json(self.paths.controller, controller, create_parent=True)
                    except Exception:
                        pass
                now_state = controller_state(controller)
                if now_state == "attached":
                    # Tier-2 planning is fail-closed: attached requires the probe
                    # to match this controller document and confirm the live agent
                    # session while its lease is fresh.  Expired leases and
                    # unconfirmed/indeterminate probes keep the controller state
                    # attached but suppress Tier-2 into the Tier-1 inbox only.
                    probe_live = bool(
                        probe_matches
                        and probe.get("kind") == "attached"
                        and controller_lease_fresh(controller)
                    )
                    self.coordinator_lost = False
                    self.coordinator_agent_ended = False
                    self.coordinator_attached = probe_live
                elif now_state == "coordinator_agent_session_ended":
                    self.coordinator_lost = True
                    self.coordinator_agent_ended = True
                    self.coordinator_attached = False
                else:
                    self.coordinator_lost = True
                    self.coordinator_agent_ended = False
                    self.coordinator_attached = False
            elif controller is None and not manifest.get("owned_coordinator"):
                self.coordinator_attached = not self.coordinator_lost

            # ---- operation lease state ----
            lease = state.get("operation_lease") if isinstance(state.get("operation_lease"), dict) else None
            lease_active = False
            if lease:
                exp = lease.get("expires_epoch")
                try:
                    exp_f = float(exp) if exp is not None else 0.0
                except (TypeError, ValueError):
                    exp_f = 0.0
                if exp_f and now <= exp_f:
                    lease_active = True
                else:
                    if not lease.get("expired"):
                        lease["expired"] = True
                        lease["expired_at"] = now_utc()
                        state["lease_expired"] = True
                        state_dirty = True
                        lease_worker = str(lease.get("worker") or "")
                        targets = [lease_worker] if lease_worker else [str(w.get("name") or "") for w in workers]
                        for wn in targets:
                            if not wn:
                                continue
                            qrec = store.queue_worker(queue, wn)
                            if qrec.get("items"):
                                if set_queue_paused(queue, wn, "paused_verify",
                                                    "operation lease expired during verify/apply; rerun verify/apply"):
                                    queue_dirty = True
                        audit.append({"event": "fleet_operation_lease_expired", "worker": lease_worker or None})

            # ---- active rounds evaluation ----
            for w in workers:
                name = str(w.get("name") or "")
                sw = sw_for(name)
                if w.get("status") == "stopped" or sw.get("status") == "stopped":
                    # ensure any dangling active round is closed without wake
                    for rnd in [r for r in rounds if r.get("worker") == name and r.get("state") not in TERMINAL_ROUND_STATES]:
                        rnd["state"] = "session_closed"
                        rnd["outcome"] = "session_closed"
                        rnd["settled_at"] = now_utc()
                        rnd["final_reason"] = "worker_stopped"
                        mark_round(rnd)
                        settlement_dirty = True
                    continue
                prep = prepared.get(name) or {}
                if prep.get("stopped"):
                    continue
                if self.coordinator_lost:
                    qrec = (queue.get("workers") or {}).get(name)
                    if qrec and qrec.get("items"):
                        if set_queue_paused(queue, name, "paused_coordinator_lost",
                                            "coordinator terminal is gone; queue paused"):
                            queue_dirty = True
                active_rounds = [r for r in rounds if r.get("worker") == name and r.get("state") not in TERMINAL_ROUND_STATES]
                active_rounds.sort(key=lambda r: int(r.get("round") or 0))
                rnd = active_rounds[-1] if active_rounds else None
                if prep.get("hc_state") == "live" or (prep.get("closed") is False and not prep.get("probe_error")):
                    self.any_live = True

                # persistent blocked / trust dialog attention (worker-level, active round if any)
                if not prep.get("closed"):
                    if prep.get("blocked_or_error"):
                        first = self.blocked_since.setdefault(name, now)
                        if now - first >= blocked_stable_seconds():
                            kind = "trust_dialog" if prep.get("trust_dialog") else (
                                "error" if prep.get("live_status") == "error" else "blocked"
                            )
                            detail = f"worker {name} {kind} status sustained"
                            rn = int(rnd.get("round") if rnd else 0) or None
                            did = rnd.get("delivery_id") if rnd else None
                            if rnd:
                                rnd["blocked_since"] = rnd.get("blocked_since") or iso_now(first)
                                mark_round(rnd)
                            existing_open = _open_episode(inbox, self.paths.run_id, name, rn, kind)
                            if existing_open is None or not existing_open.get("notified"):
                                pending_events.append(make_pending_event(
                                    kind=kind, worker=name, round_num=rn, delivery_id=did,
                                    wake=True, detail=detail,
                                ))
                        if rnd:
                            rnd["last_observation"] = _compact_obs(prep, extra={"blocked_sustained": True})
                            mark_round(rnd)
                    else:
                        self.blocked_since.pop(name, None)
                        for kind in ("blocked", "error", "trust_dialog"):
                            for r in rounds:
                                if r.get("worker") == name and resolve_episode(
                                    inbox, run_id=self.paths.run_id, worker=name,
                                    round_num=int(r.get("round") or 0) or None, kind=kind,
                                ):
                                    inbox_dirty = True

                if rnd is None:
                    # closed worker with queued items -> session closed
                    if prep.get("closed"):
                        qrec = (queue.get("workers") or {}).get(name)
                        if qrec and any(it.get("state") == "queued" for it in qrec.get("items") or []):
                            mark_queue_items_session_closed(queue, name)
                            queue_dirty = True
                        settled_any = [
                            r for r in rounds
                            if r.get("worker") == name and r.get("state") in ("settled", "settled_on_close")
                        ]
                        last_settled_round = max(int(r.get("round") or 0) for r in settled_any) if settled_any else 0
                        last_settled_round = last_settled_round or None
                        if settled_any and _open_episode(
                            inbox, self.paths.run_id, name, last_settled_round, "closed_after_settle"
                        ) is None:
                            record_episode(
                                inbox, run_id=self.paths.run_id, worker=name,
                                round_num=last_settled_round,
                                kind="closed_after_settle",
                                detail="warm worker closed after settled round(s)",
                                tier=1, wake=False, now=now,
                            )
                            inbox_dirty = True
                    continue

                # ---- evaluate active round ----
                rkey = (name, int(rnd.get("round") or 0), str(rnd.get("delivery_id") or ""))
                # Optional Stop-hook hint: bookkeeping only (never settlement
                # evidence). Consume it once and take one quick follow-up sample.
                stop_sig = prep.get("stop_signal") if isinstance(prep.get("stop_signal"), dict) else None
                stop_sig_consumed = False
                if stop_sig is not None:
                    try:
                        sig_at = float(stop_sig.get("at") or 0.0)
                    except (TypeError, ValueError, OverflowError):
                        sig_at = 0.0
                    if not math.isfinite(sig_at):
                        sig_at = 0.0
                    if sig_at > 0.0:
                        try:
                            prev_seen = float(rnd.get("stop_signal_seen_at") or 0.0)
                        except (TypeError, ValueError, OverflowError):
                            prev_seen = 0.0
                        if not math.isfinite(prev_seen):
                            prev_seen = 0.0
                        if sig_at > prev_seen:
                            rnd["stop_signal_seen_at"] = sig_at
                            rnd["stop_signal_seen_at_utc"] = now_utc()
                            rnd["stop_signal_followup_pending"] = True
                            stop_sig_consumed = True
                            mark_round(rnd)
                        poll_hint = min(poll_hint, 0.01 if _test_mode() else 0.05)
                if (prep.get("stop_signal_followup") and rnd.get("stop_signal_followup_pending")
                        and not stop_sig_consumed):
                    rnd.pop("stop_signal_followup_pending", None)
                    mark_round(rnd)
                ev_obs = prep.get("event_obs") if isinstance(prep.get("event_obs"), dict) else {}
                # quiet tracker for report binding
                binding = str(rnd.get("binding") or "report_token")
                report_writable = bool(rnd.get("report_writable", True))
                fresh_report = dict(prep.get("fresh_report") or {})
                sample = dict(prep.get("fresh_sample") or {})
                if report_writable or binding == "report_token":
                    quiet = update_quiet_tracker(rnd.get("quiet"), sample, now=now, quiet_seconds=qsec)
                    if quiet != rnd.get("quiet"):
                        rnd["quiet"] = quiet
                        mark_round(rnd)
                else:
                    quiet = rnd.get("quiet") or {"samples": []}
                # transcript stability tracker
                tf_obs: Dict[str, Any] = {}
                tf = prep.get("transcript_candidate")
                if isinstance(tf, dict) and tf.get("valid"):
                    tf_sample = {
                        "exists": True, "size": len(str(tf.get("text") or "").encode("utf-8")),
                        "mtime_ns": 0, "sha256": tf.get("raw_text_sha256") or hashlib.sha256(str(tf.get("text") or "").encode("utf-8")).hexdigest(),
                        "ts": now,
                    }
                    tq = update_quiet_tracker(rnd.get("tf_quiet"), tf_sample, now=now, quiet_seconds=qsec)
                    rnd["tf_quiet"] = tq
                    mark_round(rnd)
                    tf_obs = dict(tf)
                    tf_obs["stable"] = bool(tq.get("stable"))
                    tf_obs["samples"] = tq.get("samples") or []
                else:
                    if prep.get("transcript_reason"):
                        rnd["transcript_reason"] = prep.get("transcript_reason")
                # screen_final capture
                remote_round = bool(rnd.get("report_remote_unreachable") or manifest.get("machine"))
                progress_reasons = {
                    "working_observed", "turn_advanced", "report_digest_changed",
                    "event_idle_or_done", "transcript_final", "done_sentinel_observed",
                }
                persisted_progress_before = bool(
                    set(rnd.get("start_evidence") or []) & progress_reasons
                )
                base_turn_pre = int(((rnd.get("baseline") or {}).get("turn")) or 0)
                remote_progress_now = bool(
                    prep.get("working")
                    or (ev_obs.get("working_seq") or 0) > 0
                    or (int(prep.get("turn") or 0) > base_turn_pre and not prep.get("closed"))
                    or (ev_obs.get("natural_before_close")
                        and (ev_obs.get("natural_seq") or 0) > 0)
                )
                if remote_round and prep.get("working"):
                    # New working phase: earlier idle captures/samples are stale.
                    self.screen_final_samples.pop(name, None)
                    if isinstance(rnd.get("screen_capture"), dict):
                        rnd.pop("screen_capture", None)
                        mark_round(rnd)
                if remote_round and remote_progress_now and not persisted_progress_before:
                    self.screen_final_samples.pop(name, None)
                    prev_saved = rnd.get("screen_capture")
                    if isinstance(prev_saved, dict) and not prev_saved.get("after_progress"):
                        rnd.pop("screen_capture", None)
                        mark_round(rnd)
                sf_capture = prep.get("screen_final_capture")
                if sf_capture:
                    prev_cap = rnd.get("screen_capture") if isinstance(rnd.get("screen_capture"), dict) else {}
                    invalid_since = (
                        prev_cap.get("invalid_since_epoch")
                        if prev_cap.get("valid") is False and not prev_cap.get("usable") else None
                    )
                    rnd["screen_capture"] = {
                        "text": sf_capture.get("text"), "complete": sf_capture.get("complete"),
                        "blocked": sf_capture.get("blocked"), "error": sf_capture.get("error"),
                        "stable": sf_capture.get("stable"), "valid": sf_capture.get("valid"),
                        "how": sf_capture.get("how"), "lines": sf_capture.get("lines"),
                        "sha256": sf_capture.get("sha256"),
                        "captured_at": sf_capture.get("captured_at") or now_utc(),
                        "captured_at_epoch": sf_capture.get("captured_at_epoch"),
                        "truncated": sf_capture.get("truncated"),
                        "reason": sf_capture.get("reason"),
                        "why": sf_capture.get("why"),
                        "usable": bool(sf_capture.get("usable", True)),
                        "after_progress": bool(sf_capture.get("after_progress", False)),
                    }
                    if sf_capture.get("valid"):
                        sf_obs = dict(sf_capture)
                        sf_obs["captured_at"] = rnd["screen_capture"].get("captured_at")
                    else:
                        sf_obs = {}
                        if rnd["screen_capture"].get("usable"):
                            # A usable but not-yet-stable sample (changed pair):
                            # keep sampling; do not escalate a capture failure.
                            rnd["screen_capture"].pop("invalid_since_epoch", None)
                            rnd["screen_capture"]["invalid_elapsed"] = 0.0
                        else:
                            if invalid_since is None:
                                invalid_since = now
                            rnd["screen_capture"]["invalid_since_epoch"] = invalid_since
                            rnd["screen_capture"]["invalid_elapsed"] = max(0.0, now - float(invalid_since))
                else:
                    sf_obs = {}
                if not sf_obs and not report_writable and str(manifest.get("final_evidence") or "auto") == "screen":
                    saved = rnd.get("screen_capture") if isinstance(rnd.get("screen_capture"), dict) else None
                    if (saved and saved.get("valid")
                            and (not remote_round or saved.get("after_progress") is True)):
                        sf_obs = dict(saved)
                # Explicit screen capture failures become a terminal diagnostic
                # after the quiet window instead of waiting forever.
                screen_final_invalid: Optional[Dict[str, Any]] = None
                saved_cap = rnd.get("screen_capture") if isinstance(rnd.get("screen_capture"), dict) else None
                if (not sf_obs and str(manifest.get("final_evidence") or "auto") == "screen"
                        and saved_cap and saved_cap.get("valid") is False
                        and not saved_cap.get("usable")
                        and (not remote_round or saved_cap.get("after_progress") is True)):
                    inv_elapsed = float(saved_cap.get("invalid_elapsed") or 0.0)
                    try:
                        since = float(saved_cap.get("invalid_since_epoch"))
                    except (TypeError, ValueError):
                        since = now
                    inv_elapsed = max(inv_elapsed, max(0.0, now - since))
                    if inv_elapsed != saved_cap.get("invalid_elapsed"):
                        saved_cap["invalid_elapsed"] = inv_elapsed
                        mark_round(rnd)
                    screen_final_invalid = {
                        "reason": saved_cap.get("reason"),
                        "complete": bool(saved_cap.get("complete")),
                        "blocked": bool(saved_cap.get("blocked")),
                        "error": bool(saved_cap.get("error")),
                        "how": saved_cap.get("how"),
                        "why": saved_cap.get("why"),
                        "lines": saved_cap.get("lines"),
                        "elapsed": inv_elapsed,
                        "stable": bool(inv_elapsed >= qsec),
                    }
                # ---- start evidence ----
                baseline = rnd.get("baseline") or {}
                base_turn = int(baseline.get("turn") or 0)
                base_sha = (rnd.get("report") or {}).get("baseline_sha256")
                base_exists = bool((rnd.get("report") or {}).get("baseline_exists"))
                delivered_confirmed = (
                    rnd.get("delivery_confirmed_by") == "backend_ack"
                    or sw.get("delivery_confirmed_by") == "backend_ack"
                    or rnd.get("state") in ("delivered", "running")
                )
                digest_changed = bool(fresh_report.get("sha256")) and (
                    fresh_report.get("sha256") != base_sha or (not base_exists and base_sha is None)
                )
                reported = prep.get("reported")
                if reported is None:
                    reported = bool(capabilities_for(str(w.get("agent") or "")).get("reported_status"))
                reasons: List[str] = []
                if delivered_confirmed:
                    if prep.get("working") or (ev_obs.get("working_seq") or 0) > 0:
                        reasons.append("working_observed")
                    # Exit-induced turn bumps are not start/completion evidence.
                    if int(prep.get("turn") or 0) > base_turn and not prep.get("closed"):
                        reasons.append("turn_advanced")
                    if digest_changed:
                        reasons.append("report_digest_changed")
                    if ev_obs.get("natural_before_close") and (ev_obs.get("natural_seq") or 0) > 0:
                        reasons.append("event_idle_or_done")
                    if tf_obs.get("valid"):
                        reasons.append("transcript_final")
                    if prep.get("poll") and prep.get("done_status") == "done":
                        reasons.append("done_sentinel_observed")
                    if not reported and prep.get("prompt_ready"):
                        # Effective prompt_ready for non-OSC workers already
                        # requires a stable prompt across quiet_seconds; report/
                        # transcript quiet trackers do not exist for screen-only
                        # policies, so gate start evidence on screen quiet alone.
                        reasons.append("non_osc_prompt_ready_quiet")
                existing_reasons = list(rnd.get("start_evidence") or [])
                changed_start = False
                for reason in reasons:
                    if reason not in existing_reasons:
                        existing_reasons.append(reason)
                        changed_start = True
                if changed_start:
                    rnd["start_evidence"] = existing_reasons[-12:]
                    mark_round(rnd)
                started = bool(rnd.get("start_evidence"))
                has_progress_evidence = bool(
                    set(rnd.get("start_evidence") or [])
                    & {"working_observed", "turn_advanced", "report_digest_changed",
                       "event_idle_or_done", "transcript_final", "done_sentinel_observed"}
                )
                # natural completion observed while live; require progress evidence
                # so a pre-delivery idle status is never mistaken for completion.
                if (not prep.get("closed")) and started and (not prep.get("working")) and not prep.get("blocked_or_error") and has_progress_evidence:
                    if reported and prep.get("live_status") in ("idle", "done"):
                        if not rnd.get("natural_completion_observed"):
                            rnd["natural_completion_observed"] = True
                            rnd["natural_completion_at"] = now_utc()
                            mark_round(rnd)
                    elif (not reported) and prep.get("prompt_ready"):
                        qstable = bool((quiet or {}).get("stable")) or bool((rnd.get("tf_quiet") or {}).get("stable"))
                        if qstable and not rnd.get("natural_completion_observed"):
                            rnd["natural_completion_observed"] = True
                            rnd["natural_completion_at"] = now_utc()
                            mark_round(rnd)
                # Event-observed natural idle/done before `finished` is valid for
                # both live and close paths (fast close after completion).
                if ev_obs.get("natural_before_close") and started and (ev_obs.get("natural_seq") or 0) > 0:
                    if not rnd.get("natural_completion_observed"):
                        rnd["natural_completion_observed"] = True
                        rnd["natural_completion_at"] = now_utc()
                        rnd["natural_completion_seq"] = ev_obs.get("natural_seq")
                        mark_round(rnd)
                # Poll fast-close hint: a freshly written done sentinel (or an
                # OSC idle/done transition attributed to this round by turn
                # advancement) supplies natural-completion evidence even if the
                # pane closes before the next live observation.
                if prep.get("poll") and bool(prep.get("closed")) and started and has_progress_evidence and not prep.get("blocked_or_error"):
                    poll_natural = bool(
                        prep.get("done_status") == "done"
                        or (prep.get("osc_reported") and prep.get("osc_state") in ("idle", "done")
                            and bool(ev_obs.get("turn_advanced")))
                    )
                    if poll_natural and not rnd.get("natural_completion_observed"):
                        rnd["natural_completion_observed"] = True
                        rnd["natural_completion_at"] = now_utc()
                        rnd["natural_completion_source"] = "poll"
                        mark_round(rnd)
                # close observation
                closed = bool(prep.get("closed"))
                close_doc = rnd.get("close") if isinstance(rnd.get("close"), dict) else {}
                identity_changed_obs = bool(ev_obs.get("identity_changed"))
                if closed:
                    self.any_close_poll = True
                    poll_hint = min(poll_hint, close_grace_poll_seconds())
                    if not close_doc.get("detected_at"):
                        close_doc = {
                            "detected_at": now_utc(), "detected_at_epoch": now,
                            "samples": [], "closed": True,
                            "reason": None, "exit_code": None, "signal": None,
                        }
                    close_doc["closed"] = True
                    # Preserve the first exit facts we observed if the terminal
                    # disappears from hc on later polls.
                    for _k, _v in (("reason", prep.get("exit_reason")),
                                   ("exit_code", prep.get("exit_code")),
                                   ("signal", prep.get("exit_signal"))):
                        if _v is not None or _k not in close_doc:
                            if _v is not None:
                                close_doc[_k] = _v
                    close_doc["missing"] = bool(prep.get("missing"))
                    close_doc["exit_ok"] = bool(prep.get("exit_ok"))
                    close_doc["observed_natural_completion"] = bool(
                        close_doc.get("observed_natural_completion") or rnd.get("natural_completion_observed")
                    )
                    if (ev_obs.get("post_close_working") or False):
                        close_doc["post_close_working"] = True
                    if started:
                        csample = {**sample, "ts": now}
                        samples = list(close_doc.get("samples") or [])
                        samples.append(csample)
                        samples = samples[-128:]
                        close_doc["samples"] = samples
                        st = close_samples_stable(samples, quiet_seconds=qsec)
                        close_doc["stable"] = st["stable"]
                        close_doc["stable_seconds"] = st["stable_seconds"]
                        close_doc["complete_samples"] = st["complete_samples"]
                    close_doc["elapsed"] = max(0.0, now - float(close_doc.get("detected_at_epoch") or now))
                    rnd["close"] = close_doc
                    mark_round(rnd)
                    if rnd.get("state") != "close_candidate":
                        rnd["state"] = "close_candidate"
                        mark_round(rnd)
                elif close_doc.get("detected_at") and not closed and not prep.get("probe_error"):
                    identity_changed_obs = True
                    close_doc["reopened_at"] = now_utc()
                    close_doc["closed"] = False
                    rnd["close"] = close_doc
                    mark_round(rnd)
                # host events persisted
                if self.pending_host_suspend:
                    rnd["suspend_invalidated_auto_ack"] = True
                    rnd["quiet"] = {"samples": []}
                    if isinstance(rnd.get("close"), dict):
                        rnd["close"]["samples"] = []
                        rnd["close"]["stable"] = False
                        rnd["close"]["stable_seconds"] = 0.0
                    rnd["tf_quiet"] = {"samples": []}
                    mark_round(rnd)
                # policy
                static_cap = capabilities_for(str(w.get("agent") or ""), report_writable=True)
                reported_policy = bool(reported) if reported is not None else bool(static_cap.get("reported_status"))
                auto_ack_capable = bool(
                    not is_poll_run
                    and not prep.get("poll")
                    and reported_policy
                    and static_cap.get("reported_status")
                    and manifest.get("supervision", {}).get("mode") == "stewarded"
                    and not rnd.get("suspend_invalidated_auto_ack")
                    and not rnd.get("steer")
                )
                prior_settled = [r for r in rounds if r.get("worker") == name
                                 and r.get("state") in ("settled", "settled_on_close")
                                 and int(r.get("round") or 0) < int(rnd.get("round") or 0)]
                prior_settled.sort(key=lambda r: int(r.get("round") or 0))
                prev_canon = prior_settled[-1].get("canonical_sha256") if prior_settled else None
                final_ev = str(manifest.get("final_evidence") or rnd.get("final_evidence") or "auto")
                token_pol = str(manifest.get("token_policy") or rnd.get("token_policy") or "preferred")
                close_grace = dict(manifest.get("close_grace") or {"enabled": True, "seconds": DEFAULT_CLOSE_GRACE_SECONDS})
                env_cg = os.environ.get("BATON_FLEET_CLOSE_GRACE_SECONDS")
                if env_cg and _test_mode() and close_grace.get("enabled", True):
                    try:
                        close_grace = {"enabled": True, "seconds": float(env_cg)}
                    except ValueError:
                        pass
                remote_round = bool(rnd.get("report_remote_unreachable") or manifest.get("machine"))
                auto_ack_capable = bool(auto_ack_capable and not remote_round)
                policy = {
                    "report_writable": report_writable,
                    "report_remote_unreachable": remote_round,
                    "completion_evidence_policy": rnd.get("completion_evidence_policy") or completion_evidence_policy_for(
                        report_writable, report_remote_unreachable=remote_round),
                    "binding": binding,
                    "final_evidence": final_ev,
                    "token_policy": token_pol,
                    "quiet_seconds": qsec,
                    "reported_status": reported_policy,
                    "auto_ack_capable": auto_ack_capable,
                    "close_grace": close_grace,
                    "previous_canonical_sha256": prev_canon,
                    "has_previous_archive": bool(prev_canon),
                    "run_id": self.paths.run_id,
                    "worker": name,
                    "delivery_id": rnd.get("delivery_id"),
                    "round": int(rnd.get("round") or 0),
                    "allow_screen_settle": bool(
                        not report_writable and final_ev == "screen" and str(manifest.get("final_evidence") or "") == "screen"
                    ),
                    "delivery_unknown_grace_seconds": delivery_unknown_grace_seconds(),
                }
                close_obs = {
                    "closed": closed,
                    "elapsed": float(close_doc.get("elapsed") or 0.0),
                    "observed_natural_completion": bool(close_doc.get("observed_natural_completion")),
                    "post_close_working": bool(close_doc.get("post_close_working")),
                    "samples": close_doc.get("samples") or [],
                    "stable": bool(close_doc.get("stable")),
                    "stable_seconds": float(close_doc.get("stable_seconds") or 0.0),
                    "exit_ok": bool(close_doc.get("exit_ok", False)),
                    "reason": close_doc.get("reason"),
                    "exit_code": close_doc.get("exit_code"),
                    "signal": close_doc.get("signal"),
                }
                report_obs = dict(fresh_report)
                report_obs["absent_stable_seconds"] = float((quiet or {}).get("absent_stable_seconds") or 0.0)
                delivery_unknown = bool(
                    rnd.get("state") == "delivery_unknown" or sw.get("last_delivery_unknown")
                    or rnd.get("delivery_confirmed_by") is None and sw.get("delivery_confirmed_by") != "backend_ack"
                    and rnd.get("state") == "reserved"
                )
                # Only treat delivery_unknown after a send attempt was marked unknown
                delivery_unknown = delivery_unknown and bool(rnd.get("delivery_unknown") or sw.get("last_delivery_unknown"))
                attempt_epoch = float(rnd.get("delivery_attempt_epoch") or epoch_from_iso(rnd.get("created_at")) or now)
                steer_doc = rnd.get("steer") if isinstance(rnd.get("steer"), dict) else {}
                steer_state = str(steer_doc.get("state") or "") if steer_doc else ""
                steer_req_epoch = epoch_from_iso(steer_doc.get("requested_at")) if steer_doc else None
                steer_req_age = max(0.0, now - float(steer_req_epoch)) if steer_req_epoch else 0.0
                obs_eval = {
                    "stopped": False,
                    "session_closed": False,
                    "report_remote_unreachable": remote_round,
                    "host_restarted": bool(self.host_restarted),
                    "host_suspended": bool(self.pending_host_suspend),
                    "delivery_started": started,
                    "start_evidence": list(rnd.get("start_evidence") or []),
                    "delivery_unknown": delivery_unknown,
                    "delivery_unknown_elapsed": max(0.0, now - attempt_epoch),
                    "steer_requested": steer_state == "requested",
                    "steer_requested_stale": bool(
                        steer_state == "requested" and steer_req_age >= steer_request_grace_seconds()
                    ),
                    "steer": bool(steer_doc) and steer_state not in ("idle_new_round", "requested"),
                    "steer_ambiguous": bool(steer_doc) and steer_state in ("ambiguous", "unknown"),
                    "identity_changed": identity_changed_obs,
                    "live_status": prep.get("live_status"),
                    "reported": reported_policy,
                    "working": bool(prep.get("working")),
                    "blocked_or_error": bool(prep.get("blocked_or_error")),
                    "prompt_ready": bool(prep.get("prompt_ready", True)),
                    "prompt_ready_raw": bool(prep.get("prompt_ready_raw", prep.get("prompt_ready", True))),
                    "screen_stable_seconds": float(prep.get("screen_stable_seconds") or 0.0),
                    "report": report_obs,
                    "quiet": quiet,
                    "transcript_final": tf_obs,
                    "screen_final": sf_obs,
                    "screen_final_invalid": screen_final_invalid,
                    "close": close_obs if closed else {"closed": False},
                }
                rnd["last_observation"] = _compact_obs(
                    prep, close=close_obs if closed else None, reasons=reasons,
                    extra=({"report_remote_unreachable": True,
                            "completion_evidence_policy": rnd.get("completion_evidence_policy")}
                           if remote_round else None),
                )
                decision = evaluate_round_settlement(rnd, obs_eval, policy)
                action = str(decision.get("action") or "wait")
                # Coordinator gone mid-round:
                # - follow_coordinator (default): no auto ACK/wake; an unsettled
                #   round that dies with the coordinator is recorded as
                #   coordinator_lost_mid_round (Tier 1).
                # - outlive_parent: existing in-flight rounds continue through
                #   the strict evaluator (closed rounds classified per rules);
                #   Tier-2 wakes and auto-ACK are suppressed and results stay
                #   in the Tier-1 inbox.
                outlive_run = str(manifest.get("warm_lifetime") or "") == "outlive_parent"
                if self.coordinator_lost and outlive_run:
                    if action == "settle":
                        decision["auto_ack"] = False
                    decision["wake"] = False
                    decision["wake_kind"] = None
                elif self.coordinator_lost and action != "terminal":
                    if prep.get("closed"):
                        decision = {
                            "action": "attention", "terminal_state": "attention",
                            "outcome": "coordinator_lost_mid_round",
                            "reason": "coordinator_lost_mid_round",
                            "wake": False, "wake_kind": None, "auto_ack": False,
                            "settled": False, "evidence_grade": "none",
                            "details": {
                                "coordinator_lost": True,
                                "original_action": action,
                                "original_reason": decision.get("reason"),
                            },
                        }
                        action = "attention"
                    else:
                        if action == "settle":
                            decision["auto_ack"] = False
                        decision["wake"] = False
                        decision["wake_kind"] = None
                # delivery unknown elapsed from reservation attempt time
                rnd["last_decision"] = {
                    "action": action, "reason": decision.get("reason"),
                    "outcome": decision.get("outcome"), "evidence_grade": decision.get("evidence_grade"),
                    "wake_kind": decision.get("wake_kind"), "auto_ack": bool(decision.get("auto_ack")),
                    "at": now_utc(),
                }
                if action == "wait":
                    if self.pending_host_suspend:
                        audit.append({"event": "fleet_host_suspended_reconcile", "worker": name,
                                      "round": rnd.get("round")})
                    t1 = (decision.get("details") or {}).get("tier1_signal")
                    if t1:
                        rn = int(rnd.get("round") or 0)
                        if _open_episode(inbox, self.paths.run_id, name, rn, str(t1)) is None:
                            record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                           kind=str(t1), detail=str(decision.get("reason") or t1),
                                           tier=1, wake=False, delivery_id=rnd.get("delivery_id"), now=now)
                            inbox_dirty = True
                    mark_round(rnd)
                elif action == "close_candidate":
                    if rnd.get("state") != "close_candidate":
                        rnd["state"] = "close_candidate"
                        settlement_dirty = True
                    mark_round(rnd)
                elif action == "terminal":
                    # already terminal; no-op
                    pass
                elif action == "settle":
                    _finalize_settle(
                        rnd, decision, obs_eval, manifest, state, sw, queue, inbox,
                        audit, project_events, now, self.paths, store,
                    )
                    state_dirty = queue_dirty = inbox_dirty = True
                    settlement_dirty = True
                    rn = int(rnd.get("round") or 0)
                    did = rnd.get("delivery_id")
                    outcome_kind = str(decision.get("outcome") or "settled")
                    wake = bool(decision.get("wake"))
                    kind = str(decision.get("wake_kind") or outcome_kind)
                    if wake and kind in TIER2_WAKE_KINDS and not self.coordinator_attached:
                        # No attached verified coordinator: Tier-1 inbox only.
                        ep = record_episode(
                            inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                            kind=kind, detail=str(decision.get("reason") or kind),
                            tier=1, wake=False, delivery_id=did, now=now,
                            meta={"outcome": outcome_kind, "session_abnormal": bool(decision.get("session_abnormal"))},
                        )
                        ep["wake_suppressed"] = "coordinator_unattached"
                        inbox_dirty = True
                    elif wake and kind in TIER2_WAKE_KINDS:
                        record_episode(
                            inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                            kind=kind, detail=str(decision.get("reason") or kind),
                            tier=2, wake=True, delivery_id=did, now=now,
                            meta={"outcome": outcome_kind, "session_abnormal": bool(decision.get("session_abnormal"))},
                        )
                        inbox_dirty = True
                        pending_events.append(make_pending_event(
                            kind=kind, worker=name, round_num=rn, delivery_id=did,
                            wake=True, detail=str(decision.get("reason") or kind),
                        ))
                    else:
                        record_episode(
                            inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                            kind=outcome_kind,
                            detail=f"{outcome_kind} ({decision.get('evidence_grade') or 'none'})",
                            tier=1, wake=False, delivery_id=did, now=now,
                        )
                        inbox_dirty = True
                    if decision.get("auto_ack"):
                        record_episode(
                            inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                            kind="auto_ack", detail=f"auto-acknowledged round {rn}",
                            tier=1, wake=False, delivery_id=did, now=now,
                        )
                        inbox_dirty = True
                    if closed:
                        qrec = (queue.get("workers") or {}).get(name)
                        if qrec and any(it.get("state") == "queued" for it in qrec.get("items") or []):
                            mark_queue_items_session_closed(queue, name)
                            queue_dirty = True
                    mark_round(rnd)
                else:
                    # needs_confirmation / attention / unconfirmed / session_closed
                    terminal_state = str(decision.get("terminal_state") or action)
                    was_terminal = rnd.get("state") in TERMINAL_ROUND_STATES and rnd.get("state") == terminal_state
                    if not was_terminal:
                        rnd["state"] = terminal_state
                        rnd["outcome"] = str(decision.get("outcome") or terminal_state)
                        rnd["evidence_grade"] = str(decision.get("evidence_grade") or "none")
                        rnd["settled_at"] = now_utc()
                        rnd["final_reason"] = decision.get("reason")
                        rnd["decision_details"] = decision.get("details") or {}
                        if remote_round:
                            cap = rnd.get("screen_capture") if isinstance(rnd.get("screen_capture"), dict) else {}
                            diag_text = str(cap.get("text") or "")
                            if not diag_text:
                                diag_text = str(prep.get("screen") or "")
                            if not diag_text:
                                diag_text = str((self.screen_cache.get(name) or {}).get("text") or "")
                            diag_meta = archive_diagnostic_screen(
                                self.paths, rnd, diag_text,
                                complete=bool(cap.get("complete")),
                                how=cap.get("how") or "screen",
                                lines=cap.get("lines"),
                                truncated=bool(cap.get("truncated")),
                                reason=cap.get("reason") or ("captured_at_terminal" if diag_text else "no_diagnostic_screen"),
                            )
                            rnd["diagnostic_screen"] = diag_meta
                            dd = rnd.get("decision_details") if isinstance(rnd.get("decision_details"), dict) else {}
                            dd["diagnostic_screen"] = {
                                k: diag_meta.get(k)
                                for k in ("available", "path", "sha256", "bytes", "complete",
                                          "how", "lines", "truncated", "reason", "captured_at")
                                if diag_meta.get(k) is not None
                            }
                            rnd["decision_details"] = dd
                        sw["phase"] = terminal_state
                        if terminal_state == "session_closed":
                            mark_queue_items_session_closed(queue, name)
                            queue_dirty = True
                            sw.pop("pending_round", None)
                        elif decision.get("outcome") == "delivery_unknown":
                            sw["last_delivery_unknown"] = True
                            sw["delivery_phase"] = "unknown"
                        else:
                            sw.pop("pending_round", None)
                            sw["round"] = max(int(sw.get("round") or 1), int(rnd.get("round") or 1))
                            sw["accepted_round"] = max(int(sw.get("accepted_round") or 0), int(rnd.get("round") or 0))
                        state_dirty = True
                        qrec = (queue.get("workers") or {}).get(name)
                        if qrec and qrec.get("items") and terminal_state != "session_closed":
                            if set_queue_paused(queue, name, "paused_attention",
                                                f"round {rnd.get('round')} {terminal_state}: {decision.get('reason')}"):
                                queue_dirty = True
                        wake = bool(decision.get("wake"))
                        kind = str(decision.get("wake_kind") or decision.get("outcome") or terminal_state)
                        did = rnd.get("delivery_id")
                        rn = int(rnd.get("round") or 0)
                        if terminal_state == "needs_confirmation":
                            if _open_episode(inbox, self.paths.run_id, name, rn, "needs_confirmation") is None:
                                record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                               kind="needs_confirmation", detail=str(decision.get("reason") or ""),
                                               tier=1, wake=False, delivery_id=did, now=now)
                                inbox_dirty = True
                        elif wake and kind in TIER2_WAKE_KINDS and not self.coordinator_attached:
                            # No attached verified coordinator: Tier-1 inbox only.
                            ep = record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                                kind=kind, detail=str(decision.get("reason") or kind),
                                                tier=1, wake=False, delivery_id=did, now=now)
                            ep["wake_suppressed"] = "coordinator_unattached"
                            inbox_dirty = True
                        elif wake and kind in TIER2_WAKE_KINDS:
                            record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                           kind=kind, detail=str(decision.get("reason") or kind),
                                           tier=2, wake=True, delivery_id=did, now=now)
                            inbox_dirty = True
                            pending_events.append(make_pending_event(
                                kind=kind, worker=name, round_num=rn, delivery_id=did,
                                wake=True, detail=str(decision.get("reason") or kind),
                            ))
                        elif terminal_state == "session_closed":
                            if _open_episode(inbox, self.paths.run_id, name, rn, "session_closed") is None:
                                record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                               kind="session_closed", detail=str(decision.get("reason") or ""),
                                               tier=1, wake=False, delivery_id=did, now=now)
                                inbox_dirty = True
                        else:
                            t1_kind = str(decision.get("outcome") or terminal_state)
                            detail = str(decision.get("reason") or t1_kind)
                            if _open_episode(inbox, self.paths.run_id, name, rn, t1_kind) is None:
                                record_episode(inbox, run_id=self.paths.run_id, worker=name, round_num=rn,
                                               kind=t1_kind, detail=detail,
                                               tier=1, wake=False, delivery_id=did, now=now)
                                inbox_dirty = True
                        audit.append({
                            "event": "fleet_round_terminal", "worker": name, "round": rn,
                            "delivery_id": did, "state": terminal_state,
                            "outcome": rnd.get("outcome"), "reason": decision.get("reason"),
                        })
                        settlement_dirty = True
                        mark_round(rnd)
                # resolve transcript/blocked episodes on settle handled above; record direct wake for blocked events
                if action == "wait" and prep.get("blocked_or_error"):
                    pass

            # ---- dequeue pass ----
            for w in workers:
                name = str(w.get("name") or "")
                sw = sw_for(name)
                if w.get("status") == "stopped" or sw.get("status") == "stopped":
                    continue
                prep = prepared.get(name) or {}
                if prep.get("stopped"):
                    continue
                active_for = [r for r in rounds if r.get("worker") == name and r.get("state") not in TERMINAL_ROUND_STATES]
                if active_for:
                    continue
                qrec = (queue.get("workers") or {}).get(name)
                if not qrec:
                    continue
                if self.coordinator_lost and (qrec.get("items") or []):
                    # Warm lifetime default follow_coordinator: once the coordinator
                    # terminal is gone, never auto-deliver queued follow-up rounds.
                    if set_queue_paused(queue, name, "paused_coordinator_lost",
                                        "coordinator terminal is gone; queue paused"):
                        queue_dirty = True
                    continue
                items = qrec.get("items") or []
                if not items:
                    # clear auto-clearable pause when idle queue is empty
                    if qrec.get("paused_reason") in ("paused_worker_blocked", "paused_send_failed"):
                        if set_queue_paused(queue, name, None):
                            queue_dirty = True
                    continue
                if prep.get("closed"):
                    mark_queue_items_session_closed(queue, name)
                    queue_dirty = True
                    continue
                # auto-clear transient send failure pauses once worker is idle
                if qrec.get("paused_reason") in ("paused_worker_blocked", "paused_send_failed") and not prep.get("blocked_or_error"):
                    if set_queue_paused(queue, name, None):
                        queue_dirty = True
                if qrec.get("paused_reason"):
                    continue
                if lease_active:
                    continue
                if prep.get("probe_error") or prep.get("stopped"):
                    continue
                reported = prep.get("reported")
                if reported is None:
                    reported = bool(capabilities_for(str(w.get("agent") or "")).get("reported_status"))
                idle_ready = False
                if not prep.get("working") and not prep.get("blocked_or_error"):
                    if reported:
                        idle_ready = prep.get("live_status") in ("idle", "done")
                    else:
                        idle_ready = bool(prep.get("prompt_ready"))
                if not idle_ready:
                    continue
                next_round = max([int(r.get("round") or 0) for r in rounds if r.get("worker") == name] + [0]) + 1
                max_rounds = manifest.get("scene_max_rounds")
                if max_rounds is not None and next_round > int(max_rounds):
                    if set_queue_paused(queue, name, "scene_max_rounds",
                                        f"next round {next_round} exceeds scene max_rounds={max_rounds}"):
                        queue_dirty = True
                    audit.append({"event": "fleet_queue_paused_scene_max_rounds", "worker": name,
                                  "next_round": next_round, "max_rounds": max_rounds})
                    continue
                item = pop_queue_item(queue, name)
                if item is None:
                    continue
                queue_dirty = True
                message = str(item.get("message") or "")
                payload_msg = message
                scene_id = manifest.get("scene")
                if scene_id and (item.get("followup") or next_round >= 2):
                    try:
                        from baton_cast import load_scene
                        sc = load_scene(str(scene_id))
                        if sc.get("followup"):
                            payload_msg = f"[复核轮 {next_round}] {sc['followup']}\n\n{message}"
                    except Exception:
                        pass
                delivery_id = new_delivery_id()
                report_path = pathlib.Path(str(w.get("report_path") or ""))
                remote_round = bool(manifest.get("machine") or w.get("report_remote_unreachable"))
                report_writable = bool(w.get("report_writable", True)) and not remote_round
                report_remote_unreachable = remote_round
                final_ev = str(manifest.get("final_evidence") or "auto")
                token_pol = str(manifest.get("token_policy") or "preferred")
                round_binding = binding_for_round(report_writable, final_ev,
                                                  report_remote_unreachable=report_remote_unreachable)
                completion_policy = completion_evidence_policy_for(
                    report_writable, report_remote_unreachable=report_remote_unreachable)
                prompt = followup_round_prompt(
                    run_id=self.paths.run_id, worker=w, round_num=next_round,
                    delivery_id=delivery_id, message=payload_msg,
                    report_path=report_path, report_writable=report_writable,
                    binding=round_binding,
                )
                fresh_rep = prep.get("fresh_report") or {}
                baseline = {
                    "report_exists": False if remote_round else bool(fresh_rep.get("exists")),
                    "report_size": None if remote_round else fresh_rep.get("size"),
                    "report_mtime_ns": None if remote_round else fresh_rep.get("mtime_ns"),
                    "report_sha256": None if remote_round else fresh_rep.get("sha256"),
                    "turn": int(prep.get("turn") or 0),
                    "event_floor_seq": self.events_seq,
                }
                if prep.get("poll"):
                    baseline.update(observe.poll_baseline(w))
                elif w.get("stop_signal_path"):
                    baseline.update(stop_hook.baseline_fields(w))
                rnd = new_round_doc(
                    run_id=self.paths.run_id, worker=name, round_num=next_round,
                    delivery_id=delivery_id, prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                    baseline=baseline, report_path=str(report_path),
                    report_writable=report_writable, binding=round_binding,
                    token_policy=token_pol, final_evidence=final_ev,
                    round_state="reserved",
                    report_remote_unreachable=report_remote_unreachable,
                    completion_evidence_policy=completion_policy,
                )
                # A fresh round must not reuse screen samples captured for the
                # previous round on the same warm terminal.
                self.screen_final_samples.pop(name, None)
                rnd["delivery_owner"] = "steward"
                rnd["queue_id"] = item.get("queue_id")
                rnd["source"] = item.get("source")
                rnd["event_floor_seq"] = self.events_seq
                rnd["delivery_attempt_at"] = now_utc()
                rnd["delivery_attempt_epoch"] = now
                rnd["baseline"]["turn"] = int(prep.get("turn") or 0)
                rounds.append(rnd)
                rounds_by_key[(name, next_round, delivery_id)] = rnd
                mark_round(rnd)
                prev_sw = copy.deepcopy(sw)
                sw["pending_round"] = next_round
                sw["delivery_id"] = delivery_id
                for _k in ("delivery_acknowledged_at", "delivery_acknowledged_by",
                           "delivery_acknowledged_evidence", "delivery_acknowledged_id",
                           "delivery_resolution"):
                    sw.pop(_k, None)
                sw["delivery_phase"] = "reserved"
                sw["last_delivery_attempt_at"] = now_utc()
                sw["phase"] = "reserved"
                state_dirty = True
                if manifest.get("status") == "settled":
                    manifest["status"] = "running"
                    manifest_dirty = True
                audit.append({
                    "event": "fleet_round_reserved", "worker": name, "round": next_round,
                    "delivery_id": delivery_id, "queue_id": item.get("queue_id"),
                })
                settlement_dirty = True
                worker_spec = copy.deepcopy(w)
                if state.get("workers"):
                    overlay_state_onto_manifest({"workers": [worker_spec]}, state)
                jobs.append({
                    "worker": name, "terminal": str(w.get("terminal") or ""),
                    "round_doc": rnd, "prompt": prompt, "queue_item": item,
                    "prev_sw": prev_sw, "delivery_id": delivery_id,
                    "round_num": next_round,
                    "worker_spec": worker_spec,
                    "poll": bool(prep.get("poll")),
                    "poll_backend": str(manifest.get("backend") or self.poll_backend_name or ""),
                })

            # ---- settlement / run status / notify planning ----
            settlement = rebuild_settlement(manifest, rounds, queue)
            norm_new = _norm_settlement(settlement)
            if _norm_settlement(old_settlement) != norm_new:
                settlement_dirty = True
            outlive_run = str(manifest.get("warm_lifetime") or "") == "outlive_parent"
            if settlement.get("all_settled"):
                if manifest.get("status") == "running":
                    manifest["status"] = "settled"
                    manifest_dirty = True
                    audit.append({"event": "fleet_run_settled", "rounds": len(rounds)})
                if str(manifest.get("notify_policy") or DEFAULT_NOTIFY_POLICY) == "settled":
                    if (not inbox.get("settled_wake_sent") and not inbox.get("settled_wake_episode")
                            and not inbox.get("settled_wake_suppressed")):
                        pending_events.append(make_pending_event(
                            kind="run_settled", wake=True, detail="all rounds settled; queue empty",
                        ))
            else:
                if manifest.get("status") == "settled":
                    manifest["status"] = "running"
                    manifest_dirty = True
            if outlive_run and settlement.get("all_settled") and not self.coordinator_attached and self.any_live:
                if not manifest.get("dormant_warm"):
                    manifest["dormant_warm"] = True
                    manifest["dormant_since"] = now_utc()
                    manifest_dirty = True
                    audit.append({"event": "fleet_run_dormant_warm", "live_workers": True})
            else:
                if manifest.get("dormant_warm") or manifest.get("dormant_since"):
                    manifest["dormant_warm"] = False
                    manifest.pop("dormant_since", None)
                    manifest_dirty = True
            # Always plan: this also retries open wake_requested episodes that
            # were deferred by the run-level minimum interval/coalescing.
            had_pending_events = bool(pending_events)
            planned = plan_tier2_wakes(
                inbox, manifest, now=now, pending_events=pending_events,
                coordinator_unattached=(not self.coordinator_attached),
            )
            if planned or had_pending_events:
                inbox_dirty = True
            if planned:
                for att in planned:
                    audit.append({"event": "fleet_tier2_planned", "attempt_id": att.get("attempt_id"),
                                  "kind": att.get("kind"), "worker": att.get("worker"),
                                  "round": att.get("round")})
            if inbox_dirty or planned:
                inbox_dirty = True

            rounds_to_write = list(changed_rounds.values())
            if state_dirty or queue_dirty or settlement_dirty or inbox_dirty or manifest_dirty or rounds_to_write or audit:
                try:
                    store.commit_locked(
                        manifest if manifest_dirty else None,
                        state=state if state_dirty else None,
                        queue=queue if queue_dirty else None,
                        settlement=settlement if settlement_dirty else None,
                        inbox=inbox if inbox_dirty else None,
                        rounds=rounds_to_write,
                        audit_events=audit,
                        expected_epoch=self.epoch,
                    )
                except SidecarClosedError:
                    raise
            self.pending_host_suspend = False
        return planned, jobs, project_events, poll_hint

    # ---- send jobs outside lock ---------------------------------------
    def _send_round_attempt(self, terminal: str, prompt: str, *, if_idle: bool = True,
                            worker: Optional[Dict[str, Any]] = None, poll: bool = False,
                            baseline: Optional[Dict[str, Any]] = None,
                            backend: Any = None) -> Dict[str, Any]:
        if poll:
            w = copy.deepcopy(worker) if isinstance(worker, dict) else {}
            w["terminal"] = str(w.get("terminal") or terminal)
            if backend is None:
                backend = observe.resolve_backend(
                    None, {"backend": w.get("backend") or self.poll_backend_name or "tmux"}
                )
            return observe.send_attempt(
                w, prompt, backend=backend, if_idle=if_idle, baseline=baseline,
            )
        hc = hc_bin()
        w = worker if isinstance(worker, dict) else None
        unguarded_send = False
        if if_idle and w is not None:
            # Real `hc send --if idle` rejects terminals whose program never
            # reported status (pi/omp/unknown CLIs are "working until exit").
            # For those non-OSC workers, preflight `hc get` + the screen prompt
            # and send without `--if idle`; fail closed on any uncertainty.
            probe = hc_get_terminal(terminal)
            if not probe.get("ok"):
                if probe.get("missing"):
                    return {"outcome": "session_closed", "error": "not_found",
                            "returncode": probe.get("returncode")}
                return {"outcome": "nothing_typed",
                        "error": f"probe_error:{probe.get('error') or 'unknown'}",
                        "returncode": probe.get("returncode")}
            info = probe.get("info") if isinstance(probe.get("info"), dict) else {}
            hc_state = str(info.get("state") or "live")
            if hc_state != "live":
                return {"outcome": "session_closed", "error": hc_state or "not_live",
                        "returncode": 0}
            raw_status = info.get("status")
            status_state = ""
            if isinstance(raw_status, dict):
                status_state = str(raw_status.get("state") or raw_status.get("status") or "")
            elif isinstance(raw_status, str):
                status_state = raw_status
            reported_field = info.get("reported")
            if isinstance(reported_field, bool):
                reported_send = reported_field
            elif raw_status is not None:
                reported_send = True
            else:
                reported_send = bool(capabilities_for(
                    str(w.get("agent") or ""), report_writable=True
                ).get("reported_status"))
            if not reported_send:
                if status_state in ("blocked", "error"):
                    return {"outcome": "failed_blocked",
                            "error": f"status:{status_state}", "returncode": 0}
                screen = hc_read_text(terminal, lines=80)
                try:
                    from baton_fleet import (
                        _has_blocking_dialog, _is_prompt_ready_screen, detect_folder_trust_keys,
                    )
                    dialog = bool(detect_folder_trust_keys(screen)) or bool(_has_blocking_dialog(screen))
                    prompt_ok = bool(_is_prompt_ready_screen(screen))
                except Exception:
                    dialog = False
                    prompt_ok = False
                if dialog:
                    return {"outcome": "failed_blocked", "error": "blocked_dialog", "returncode": 0}
                if not prompt_ok:
                    return {"outcome": "nothing_typed", "error": "non_osc_prompt_not_ready",
                            "returncode": 0}
                unguarded_send = True
        cmd = [hc, "send"]
        if if_idle and not unguarded_send:
            cmd.extend(["--if", "idle"])
        cmd.extend(["--json", terminal, prompt])
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=send_timeout_seconds(), env=_steward_env())
        except subprocess.TimeoutExpired:
            return {"outcome": "unknown", "error": "timeout", "returncode": None, "parsed": None}
        except Exception as exc:
            return {"outcome": "unknown", "error": str(exc), "returncode": None, "parsed": None}
        parsed = _json_from_stdout(res.stdout, res.stderr)
        rc = res.returncode
        err_kind = ""
        if isinstance(parsed, dict):
            raw_err = parsed.get("error")
            if isinstance(raw_err, dict):
                err_kind = str(raw_err.get("kind") or raw_err.get("error") or raw_err.get("code") or "")
            else:
                err_kind = str(parsed.get("kind") or raw_err or "")
        if not err_kind and (res.stderr or "").strip():
            try:
                e = json.loads(res.stderr.strip())
                if isinstance(e, dict):
                    err_obj = e.get("error") if isinstance(e.get("error"), dict) else e
                    err_kind = str(err_obj.get("kind") or err_obj.get("error") or "")
            except Exception:
                pass
        kind_l = f"{err_kind} {(res.stderr or '')}".lower()
        if rc == 0:
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                if "status_mismatch" in kind_l or "not_idle" in kind_l:
                    return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or "status_mismatch"}
                if "not_found" in kind_l or "finished" in kind_l or "gone" in kind_l:
                    return {"outcome": "session_closed", "returncode": rc, "parsed": parsed, "error": err_kind or "not_found"}
                if "blocked" in kind_l:
                    return {"outcome": "failed_blocked", "returncode": rc, "parsed": parsed, "error": err_kind or "blocked"}
                return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or "send_error"}
            if isinstance(parsed, dict) and (
                "status" in parsed or "turn" in parsed or "started" in parsed
                or parsed.get("ok") is True or parsed.get("terminal")
            ):
                if parsed.get("ok") is False:
                    return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or "ok_false"}
                return {"outcome": "delivered", "returncode": rc, "parsed": parsed}
            if isinstance(parsed, dict) and not parsed:
                return {"outcome": "unknown", "returncode": rc, "parsed": parsed, "error": "empty_json"}
            if isinstance(parsed, str):
                return {"outcome": "delivered", "returncode": rc, "parsed": {"raw": parsed}}
            return {"outcome": "unknown", "returncode": rc, "parsed": parsed, "error": "unparseable_ack"}
        if rc == 10 or "status_mismatch" in kind_l:
            return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or "status_mismatch"}
        if rc in (3, 11) or "not_found" in kind_l or "finished" in kind_l:
            return {"outcome": "session_closed", "returncode": rc, "parsed": parsed, "error": err_kind or f"rc_{rc}"}
        if rc == 9 or "blocked" in kind_l:
            return {"outcome": "failed_blocked", "returncode": rc, "parsed": parsed, "error": err_kind or "blocked"}
        if rc == 7 or "needs_target" in kind_l:
            return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or "needs_target"}
        return {"outcome": "nothing_typed", "returncode": rc, "parsed": parsed, "error": err_kind or (res.stderr or "").strip()[:200]}

    def _execute_send_job(self, job: Dict[str, Any]) -> None:
        poll = bool(job.get("poll"))
        poll_worker = job.get("worker_spec") if isinstance(job.get("worker_spec"), dict) else None
        stop_refresh = (
            (not poll)
            and isinstance(poll_worker, dict)
            and bool(poll_worker.get("stop_signal_path"))
        )
        baseline = (((job.get("round_doc") or {}).get("baseline") or {}) if poll else None)
        if poll or stop_refresh:
            name = str(job["worker"])
            did = str(job["delivery_id"])
            rn = int(job["round_num"])
            skip = False
            try:
                with run_lock(self.paths):
                    ctl = read_control(self.paths)
                    if (
                        is_tombstoned(self.paths)
                        or (ctl is not None and (
                            int(ctl.get("epoch") or 0) != self.epoch
                            or str(ctl.get("state") or "") in ("closing", "closed", "provisional")
                        ))
                    ):
                        skip = True
                    else:
                        store = SidecarStore(self.paths)
                        rnd = store.load_round(name, rn, did)
                        if rnd is None or str(rnd.get("state") or "") != "reserved":
                            skip = True
                        else:
                            # Refresh the done-sentinel / Stop-signal baseline
                            # immediately before typing (mirroring the initial
                            # send path): a prior round's sentinel or Stop
                            # hook may have landed after reservation and must
                            # not look fresh for this round.
                            if poll:
                                fresh = observe.poll_baseline(poll_worker or {})
                                audit_event = {
                                    "event": "fleet_poll_send_baseline_refreshed",
                                    "worker": name, "round": rn, "delivery_id": did,
                                    "done_mtime_ns": fresh.get("done_mtime_ns"),
                                }
                            else:
                                fresh = stop_hook.baseline_fields(poll_worker or {})
                                audit_event = {
                                    "event": "fleet_stop_send_baseline_refreshed",
                                    "worker": name, "round": rn, "delivery_id": did,
                                    "stop_signal_last_at": fresh.get("stop_signal_last_at"),
                                }
                            new_baseline = dict(rnd.get("baseline") or {})
                            new_baseline.update(fresh)
                            rnd["baseline"] = new_baseline
                            rnd["updated_at"] = now_utc()
                            store.commit_locked(
                                None, rounds=[rnd],
                                audit_events=[audit_event],
                                expected_epoch=self.epoch,
                            )
                            if isinstance(job.get("round_doc"), dict):
                                job["round_doc"]["baseline"] = dict(new_baseline)
                            baseline = new_baseline
                            if poll:
                                state_now = store.load_state()
                                manifest_now = read_json(self.paths.manifest, None)
                                if isinstance(manifest_now, dict):
                                    eff_manifest = copy.deepcopy(manifest_now)
                                    if state_now.get("workers"):
                                        overlay_state_onto_manifest(eff_manifest, state_now)
                                    match = next((
                                        w for w in eff_manifest.get("workers") or []
                                        if str(w.get("name") or "") == name
                                    ), None)
                                    if isinstance(match, dict):
                                        poll_worker = match
            except SidecarClosedError:
                skip = True
            if skip:
                return
        res = self._send_round_attempt(
            str(job["terminal"]), str(job["prompt"]), if_idle=True,
            worker=poll_worker,
            poll=poll,
            baseline=baseline,
            backend=(
                observe.resolve_backend(None, {"backend": job.get("poll_backend") or self.poll_backend_name or "tmux"})
                if poll else None
            ),
        )
        outcome = res.get("outcome")
        if outcome == "delivered":
            # A successful send changes the screen; drop cached stability so the
            # next poll cannot attribute the pre-send prompt to the new round.
            self.screen_cache.pop(str(job.get("worker") or ""), None)
        now = time.time()
        try:
            with run_lock(self.paths):
                ctl = read_control(self.paths)
                if is_tombstoned(self.paths) or (ctl is not None and str(ctl.get("state") or "") in ("closing", "closed")):
                    return
                store = SidecarStore(self.paths)
                manifest = read_json(self.paths.manifest, None)
                state = store.load_state()
                queue = store.load_queue()
                inbox = store.load_inbox()
                rounds = store.list_rounds()
                name = str(job["worker"])
                did = str(job["delivery_id"])
                rn = int(job["round_num"])
                rnd = store.load_round(name, rn, did)
                if rnd is None:
                    return
                sw = store.state_worker(state, name)
                sw_changed = False
                manifest_dirty = False
                rounds_changed: List[Dict[str, Any]] = []
                audit: List[Dict[str, Any]] = []
                state_changed = False
                queue_changed = False
                if outcome == "delivered":
                    if rnd.get("state") == "reserved":
                        rnd["state"] = "delivered"
                        rnd["delivery_confirmed_by"] = "backend_ack"
                        rnd["delivered_at"] = now_utc()
                        rnd["delivered_epoch"] = now
                        rnd["send_result"] = _compact_send_result(res.get("parsed"))
                        rounds_changed.append(rnd)
                    sw.update({
                        "round": rn, "accepted_round": rn, "pending_round": None,
                        "delivery_confirmed_by": "backend_ack", "delivery_id": did,
                        "delivery_phase": "delivered", "phase": "running",
                        "last_delivery_unknown": False, "first_message": {"sent": True},
                        "last_delivered_at": now_utc(),
                        "last_wait_timeout": False, "last_wait_error": False,
                    })
                    for _k in ("delivery_acknowledged_at", "delivery_acknowledged_by",
                               "delivery_acknowledged_evidence", "delivery_acknowledged_id",
                               "delivery_resolution"):
                        sw.pop(_k, None)
                    sw.pop("pending_round", None)
                    state_changed = True
                    audit.append({"event": "fleet_round_delivered", "worker": name, "round": rn,
                                  "delivery_id": did, "confirmed_by": "backend_ack"})
                elif outcome == "unknown":
                    rnd["state"] = "delivery_unknown"
                    rnd["delivery_unknown"] = True
                    rnd["delivery_unknown_at"] = now_utc()
                    rnd["send_result"] = {"error": res.get("error"), "returncode": res.get("returncode")}
                    rounds_changed.append(rnd)
                    sw["last_delivery_unknown"] = True
                    sw["delivery_phase"] = "unknown"
                    sw["phase"] = "delivery_unknown"
                    sw["pending_round"] = rn
                    sw["delivery_id"] = did
                    sw["first_message"] = {"sent": False, "delivery_unknown": True,
                                           "reason": f"submission acknowledgement lost for {name}; inspect before retrying"}
                    state_changed = True
                    audit.append({"event": "fleet_round_delivery_unknown", "worker": name, "round": rn,
                                  "delivery_id": did, "error": res.get("error")})
                elif outcome == "session_closed":
                    rnd["state"] = "session_closed"
                    rnd["outcome"] = "session_closed"
                    rnd["final_reason"] = res.get("error") or "terminal_closed_before_send"
                    rnd["settled_at"] = now_utc()
                    rounds_changed.append(rnd)
                    sw["phase"] = "session_closed"
                    sw.pop("pending_round", None)
                    state_changed = True
                    mark_queue_items_session_closed(queue, name)
                    queue_changed = True
                    audit.append({"event": "fleet_round_session_closed", "worker": name, "round": rn,
                                  "delivery_id": did, "reason": rnd["final_reason"]})
                else:
                    # nothing_typed / failed_blocked: rollback reservation, requeue item at front
                    dropped_round = False
                    if rnd.get("state") == "reserved":
                        try:
                            self.paths.round_file(name, rn, did).unlink()
                        except FileNotFoundError:
                            pass
                        dropped_round = True
                    prev = job.get("prev_sw") or {}
                    current_sw = sw
                    merged = copy.deepcopy(prev)
                    reservation_fields = {
                        "pending_round", "delivery_id", "delivery_phase", "phase",
                        "last_delivery_unknown", "first_message",
                        "delivery_acknowledged_at", "delivery_acknowledged_by",
                        "delivery_acknowledged_evidence", "delivery_acknowledged_id",
                        "delivery_resolution",
                    }
                    for k, v in (current_sw or {}).items():
                        if k not in reservation_fields:
                            merged[k] = copy.deepcopy(v)
                    merged["delivery_epoch"] = max(
                        int(prev.get("delivery_epoch") or 0),
                        int((current_sw or {}).get("delivery_epoch") or 0),
                    )
                    merged.pop("pending_round", None)
                    state.setdefault("workers", {})[name] = merged
                    state_changed = True
                    qrec = store.queue_worker(queue, name)
                    item = dict(job["queue_item"])
                    existing_ids = [it.get("queue_id") for it in qrec.get("items") or []]
                    if item.get("queue_id") not in existing_ids:
                        qrec.setdefault("items", []).insert(0, item)
                    if outcome == "failed_blocked":
                        set_queue_paused(queue, name, "paused_worker_blocked", str(res.get("error") or "blocked"))
                    else:
                        set_queue_paused(queue, name, "paused_send_failed", str(res.get("error") or "send_rejected"))
                    queue_changed = True
                    audit.append({"event": "fleet_round_send_rejected_requeued", "worker": name,
                                  "round": rn, "delivery_id": did, "reason": res.get("error"),
                                  "outcome": outcome})
                    if dropped_round:
                        job["_dropped_round"] = True
                # Rebuild settlement from the post-mutation round set (never the
                # stale snapshot loaded before rnd was mutated/unlinked).
                synced_rounds: List[Dict[str, Any]] = []
                replaced_round = False
                for r in rounds:
                    if (str(r.get("worker") or "") == name and int(r.get("round") or 0) == rn
                            and str(r.get("delivery_id") or "") == did):
                        if job.get("_dropped_round"):
                            continue
                        synced_rounds.append(rnd)
                        replaced_round = True
                    else:
                        synced_rounds.append(r)
                if not job.get("_dropped_round") and not replaced_round:
                    synced_rounds.append(rnd)
                settlement = rebuild_settlement(manifest or {}, synced_rounds, queue)
                if manifest is not None:
                    all_settled = bool(settlement.get("all_settled"))
                    if all_settled and manifest.get("status") == "running":
                        manifest["status"] = "settled"
                        manifest_dirty = True
                    elif not all_settled and manifest.get("status") == "settled":
                        manifest["status"] = "running"
                        manifest_dirty = True
                try:
                    store.commit_locked(
                        manifest if manifest_dirty else None,
                        state=state if state_changed else None,
                        queue=queue if queue_changed else None,
                        settlement=settlement,
                        rounds=rounds_changed,
                        audit_events=audit,
                        expected_epoch=self.epoch,
                    )
                except SidecarClosedError:
                    return
        except Exception as exc:
            self.last_error = f"send_job:{exc}"

    # ---- loop ----------------------------------------------------------
    def _write_heartbeat(self, control_state: str, extra: Optional[Dict[str, Any]] = None) -> None:
        hb = {
            "epoch": self.epoch, "child_pid": os.getpid(),
            "host_boot_id": self.boot_id, "loop": self.loop_count,
            "events_seq": self.events_seq, "snapshot_seq": self.snapshot_seq,
            "control_state": control_state,
            "ts_epoch": time.time(), "mono": time.monotonic(),
            "last_reconcile": self.last_reconcile,
        }
        if extra:
            hb.update(extra)
        with self._hb_lock:
            write_heartbeat(self.paths, hb)

    def _write_health(self, control_state: str, workers_summary: Optional[List[Dict[str, Any]]] = None,
                      last_error: Optional[str] = None) -> None:
        write_health(self.paths, {
            "state": "degraded" if last_error else "ok",
            "epoch": self.epoch, "child_pid": os.getpid(),
            "control_state": control_state, "last_reconcile": self.last_reconcile,
            "events_seq": self.events_seq, "last_error": last_error,
            "workers": workers_summary or [],
        })

    def run(self) -> int:
        signal.signal(signal.SIGTERM, self._signal)
        signal.signal(signal.SIGINT, self._signal)
        try:
            start = self._start_events()
        except Exception as exc:
            self._write_ready(False, {"error": str(exc)})
            return 2
        if not start.get("ok"):
            self._write_ready(False, {"error": start.get("reason") or "handshake_failed"})
            self._stop_events()
            return 2
        self._write_ready(True, {
            "sentinel_pid": read_steward_doc(self.paths).get("sentinel_pid"),
            **({"poll_mode": True, "observation_mode": "poll"} if self.poll_mode else {}),
        })
        # Decouple liveness from the reconcile loop: a blocking `hc get/read`
        # call can legitimately exceed the stale-heartbeat window.  A small
        # background thread refreshes the heartbeat while the loop works.
        hb_stop = threading.Event()

        def _hb_tick() -> None:
            interval = max(0.05, min(heartbeat_stale_seconds() / 3.0, 1.0))
            while not hb_stop.wait(interval):
                try:
                    ctl_now = read_control(self.paths)
                    self._write_heartbeat(str((ctl_now or {}).get("state") or "open"))
                except Exception:
                    pass

        hb_thread = threading.Thread(target=_hb_tick, name="baton-fleet-heartbeat", daemon=True)
        hb_thread.start()
        last_health = 0.0
        try:
            while not self.stop_requested:
                if not self._parent_alive():
                    break
                self.loop_count += 1
                now = time.time()
                mono = time.monotonic()
                self._detect_host_events(now, mono)
                stream_ok = self._drain_events()
                ctl = read_control(self.paths)
                if is_tombstoned(self.paths) or not self.paths.run_dir.is_dir():
                    break
                if ctl is not None:
                    if int(ctl.get("epoch") or 0) != self.epoch:
                        break
                    cstate = str(ctl.get("state") or "open")
                    if cstate in ("closing", "closed"):
                        break
                else:
                    cstate = "open"
                manifest = read_json(self.paths.manifest, None)
                if not isinstance(manifest, dict):
                    if cstate == "provisional":
                        self._write_heartbeat(cstate)
                        time.sleep(0.05 if _test_mode() else 0.1)
                        continue
                    if not self.paths.run_dir.is_dir():
                        break
                    self._write_heartbeat(cstate)
                    time.sleep(0.05 if _test_mode() else 0.25)
                    continue
                if not self.poll_mode:
                    self._sync_poll_mode(manifest)
                if manifest.get("status") in ("cleaning", "cleaned"):
                    break
                if cstate == "provisional":
                    self._write_heartbeat(cstate)
                    time.sleep(0.05 if _test_mode() else 0.1)
                    continue
                if not is_protocol_v2(manifest):
                    break
                self._watch_signals = [
                    str(w.get("stop_signal_path"))
                    for w in manifest.get("workers") or []
                    if isinstance(w, dict) and w.get("stop_signal_path")
                ]
                if not stream_ok:
                    # events stream ended unexpectedly -> sentinel restarts child
                    self._write_health(cstate, last_error="events_stream_ended")
                    return 3
                try:
                    self._probe_coordinator(manifest)
                except Exception:
                    pass
                # Prepare observations outside the run lock.
                watch_baseline = self._signal_snapshot()
                snapshot_store = SidecarStore(self.paths)
                snapshot_rounds = snapshot_store.list_rounds()
                snapshot_state = snapshot_store.load_state()
                try:
                    prepared = self._prepare(manifest, snapshot_rounds, state=snapshot_state)
                except Exception as exc:
                    self.last_error = f"prepare:{exc}"
                    self._write_heartbeat(cstate)
                    time.sleep(poll_seconds())
                    continue
                try:
                    planned, jobs, project_events, poll_hint = self._step(manifest, prepared, now)
                except SidecarClosedError:
                    break
                except Exception as exc:
                    self.last_error = f"step:{exc}"
                    self._write_heartbeat(cstate, extra={"last_error": self.last_error})
                    self._write_health(cstate, last_error=self.last_error)
                    time.sleep(poll_seconds())
                    continue
                for job in jobs:
                    self._execute_send_job(job)
                if planned:
                    execute_tier2_attempts(self.paths, manifest, planned)
                try:
                    due = due_pending_tier2_attempts(self.paths, now=time.time())
                    if due:
                        manifest_due = read_json(self.paths.manifest, None)
                        if isinstance(manifest_due, dict):
                            execute_tier2_attempts(self.paths, manifest_due, due)
                except Exception:
                    pass
                for ev in project_events:
                    _append_project_event(self.paths, manifest, ev)
                self.last_reconcile = now_utc()
                self.last_error = None
                self._write_heartbeat(cstate)
                if mono - last_health >= 0.5:
                    last_health = mono
                    ws = [{"name": w.get("name"), "live": bool((prepared.get(str(w.get("name") or "")) or {}).get("hc_state") == "live")}
                          for w in manifest.get("workers") or []]
                    self._write_health(cstate, workers_summary=ws)
                # Exit when all warm workers are closed/stopped and nothing is pending.
                if not self.any_live:
                    state = SidecarStore(self.paths).load_state()
                    queue = SidecarStore(self.paths).load_queue()
                    rounds = SidecarStore(self.paths).list_rounds()
                    inbox_exit = SidecarStore(self.paths).load_inbox()
                    pending_tier2 = any(
                        isinstance(a, dict) and a.get("status") in ("pending_send", "sending")
                        for a in inbox_exit.get("attempts") or []
                    )
                    active_left = any(r.get("state") not in TERMINAL_ROUND_STATES for r in rounds)
                    pending_queue = queue_pending_count(queue)
                    if str(manifest.get("warm_lifetime") or "") == "outlive_parent":
                        # Dormant paused_coordinator_lost queue items are waiting
                        # for an explicit adopt and must not keep the steward alive.
                        pending_queue = 0
                        for wn, qrec in (queue.get("workers") or {}).items():
                            if qrec.get("paused_reason") == "paused_coordinator_lost":
                                continue
                            pending_queue += sum(1 for it in qrec.get("items") or [] if it.get("state") == "queued")
                    closed_all = True
                    for w in manifest.get("workers") or []:
                        wn = str(w.get("name") or "")
                        if (w.get("status") == "stopped"
                                or (state.get("workers") or {}).get(wn, {}).get("status") == "stopped"):
                            continue
                        p = prepared.get(wn) or {}
                        if not p.get("closed"):
                            closed_all = False
                            break
                    if not active_left and pending_queue == 0 and not pending_tier2 and closed_all:
                        break
                self._wait_tick(max(0.01, poll_hint), watch_baseline)
        finally:
            hb_stop.set()
            try:
                hb_thread.join(timeout=1.0)
            except Exception:
                pass
            self._stop_events()
            try:
                write_health(self.paths, {"state": "stopped", "last_reconcile": self.last_reconcile})
            except Exception:
                pass
        return 0

    def _stop_events(self) -> None:
        proc = self.events_proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        self.events_proc = None


# ---------------------------------------------------------------------------
# Steward helper functions
# ---------------------------------------------------------------------------

def iso_now(epoch: float) -> str:
    return now_utc() if not epoch else _iso(epoch)


def _iso(epoch: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def inactive_binding_needs_transcript(rnd: Dict[str, Any], manifest: Dict[str, Any], final_ev: str) -> bool:
    if bool(rnd.get("report_remote_unreachable")) or manifest.get("machine"):
        # Remote workers have no bindable local transcript; never scan local
        # CLI sessions for a remote round.
        return False
    if bool(rnd.get("report_writable", True)):
        return False
    return final_ev == "auto"


def _open_episode(inbox: Dict[str, Any], run_id: str, worker: Optional[str], round_num: Optional[int], kind: str) -> Optional[Dict[str, Any]]:
    key = f"{run_id}:{worker or '-'}:{round_num if round_num is not None else '-'}:{kind}"
    ep_id = (inbox.get("episode_index") or {}).get(key)
    for ep in inbox.get("episodes") or []:
        if ep.get("episode_id") == ep_id and ep.get("state") == "open":
            return ep
    return None


def _compact_obs(prep: Dict[str, Any], extra: Optional[Dict[str, Any]] = None, close: Optional[Dict[str, Any]] = None,
                 reasons: Optional[List[str]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "at": now_utc(),
        "hc_state": prep.get("hc_state"), "live_status": prep.get("live_status"),
        "reported": prep.get("reported"), "turn": prep.get("turn"),
        "working": bool(prep.get("working")), "blocked_or_error": bool(prep.get("blocked_or_error")),
        "trust_dialog": bool(prep.get("trust_dialog")), "closed": bool(prep.get("closed")),
        "report_exists": bool((prep.get("fresh_report") or {}).get("exists")),
        "prompt_ready": bool(prep.get("prompt_ready", True)),
        "prompt_ready_raw": bool(prep.get("prompt_ready_raw", prep.get("prompt_ready", True))),
        "screen_stable_count": int(prep.get("screen_stable_count") or 0),
        "screen_stable_seconds": round(float(prep.get("screen_stable_seconds") or 0.0), 3),
    }
    if prep.get("probe_error"):
        out["probe_error"] = True
    if prep.get("poll"):
        out["observation_mode"] = "poll"
        if prep.get("done_status"):
            out["done_status"] = prep.get("done_status")
        if prep.get("osc_reported"):
            out["osc_reported"] = True
        if prep.get("osc_state"):
            out["osc_state"] = prep.get("osc_state")
        if prep.get("poll_observation_source"):
            out["observation_source"] = prep.get("poll_observation_source")
        screen_tail = "\n".join(str(prep.get("screen") or "").splitlines()[-15:])
        if screen_tail:
            out["screen_tail"] = screen_tail[-2000:]
    if reasons:
        out["start_reasons"] = list(reasons)
    if close is not None:
        out["close"] = {k: close.get(k) for k in ("closed", "elapsed", "observed_natural_completion", "post_close_working", "stable", "stable_seconds", "exit_ok")}
    if extra:
        out.update(extra)
    return out


def _compact_send_result(parsed: Any) -> Dict[str, Any]:
    if not isinstance(parsed, dict):
        return {}
    out = {}
    for k in ("ok", "terminal", "status", "turn", "started"):
        if k in parsed:
            out[k] = parsed.get(k)
    return out


def _norm_settlement(doc: Dict[str, Any]) -> Any:
    if not isinstance(doc, dict):
        return None
    return {
        "all_settled": bool(doc.get("all_settled")),
        "workers": {
            k: {kk: vv for kk, vv in (v or {}).items()}
            for k, v in (doc.get("workers") or {}).items()
        },
    }


def archive_diagnostic_screen(
    paths: RunPaths, rnd: Dict[str, Any], text: str, *,
    complete: bool = False, how: Optional[str] = None, lines: Optional[int] = None,
    truncated: bool = False, reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Archive an advisory screenshot in the run directory only.

    Returns metadata (never raw text) suitable for round docs, inbox details,
    and CLI views.  Raw screen content stays in ``rounds/<...>.screen.txt``.
    """
    body = str(text or "")
    if not body.strip():
        return {
            "available": False, "reason": reason or "no_diagnostic_screen",
            "captured_at": now_utc(), "diagnostic_only": True, "redacted": False,
        }
    worker = str(rnd.get("worker") or "")
    rn = int(rnd.get("round") or 0)
    did = str(rnd.get("delivery_id") or "")
    rel = f"rounds/{paths.round_file(worker, rn, did, '.screen.txt').name}"
    captured_at = now_utc()
    arch: Dict[str, Any] = {}
    try:
        arch = archive_screen(
            paths, worker=worker, round_num=rn, delivery_id=did, text=body,
            kind="fleet-screen-diagnostic", complete=bool(complete),
            how=how or "screen", lines=lines, captured_at=captured_at,
            truncated=bool(truncated),
        )
        written = bool(arch.get("available"))
        error = None
    except Exception as exc:
        written = False
        error = str(exc)
    meta: Dict[str, Any] = {
        "available": True,
        "path": rel if written else None,
        "source_path": rel if written else None,
        "sha256": sha256_text(body),
        "bytes": arch.get("bytes") if written else len(body.encode("utf-8")),
        "complete": bool(complete),
        "how": how or "screen",
        "lines": lines,
        "truncated": bool(truncated or arch.get("truncated", False)),
        "reason": reason,
        "captured_at": captured_at,
        "diagnostic_only": True,
        "degraded": True,
        "redacted": bool(arch.get("redacted", False)),
    }
    if error:
        meta["error"] = error
    return meta


def _finalize_settle(
    rnd: Dict[str, Any], decision: Dict[str, Any], obs_eval: Dict[str, Any],
    manifest: Dict[str, Any], state: Dict[str, Any], sw: Dict[str, Any],
    queue: Dict[str, Any], inbox: Dict[str, Any], audit: List[Dict[str, Any]],
    project_events: List[Dict[str, Any]], now: float, paths: RunPaths, store: SidecarStore,
) -> None:
    name = str(rnd.get("worker") or "")
    rn = int(rnd.get("round") or 0)
    did = str(rnd.get("delivery_id") or "")
    outcome = str(decision.get("outcome") or "settled")
    grade = str(decision.get("evidence_grade") or "none")
    binding_used = str(decision.get("binding_used") or rnd.get("binding") or "report_token")
    report = obs_eval.get("report") or {}
    tf = obs_eval.get("transcript_final") or {}
    sf = obs_eval.get("screen_final") or {}
    provenance: Dict[str, Any] = {}
    canonical_sha = None
    if grade == "report":
        text = str(report.get("text") or "")
        canonical_sha = canonical_body_sha256(text)
        provenance = archive_report(paths, worker=name, round_num=rn, delivery_id=did, text=text)
        provenance["canonical_sha256"] = canonical_sha
    elif grade == "transcript_final":
        text = str(tf.get("text") or "")
        canonical_sha = canonical_body_sha256(text)
        provenance = archive_final_message(paths, worker=name, round_num=rn, delivery_id=did, evidence=tf)
        provenance["canonical_sha256"] = canonical_sha
    elif grade == "screen_final":
        text = str(sf.get("text") or "")
        canonical_sha = canonical_body_sha256(text)
        arch: Dict[str, Any] = {}
        try:
            arch = archive_screen(
                paths, worker=name, round_num=rn, delivery_id=did, text=text,
                kind="fleet-screen-final", complete=bool(sf.get("complete")),
                how="screen", lines=sf.get("lines"), captured_at=sf.get("captured_at"),
                truncated=bool(sf.get("truncated")),
            )
        except Exception:
            arch = {}
        provenance = {
            "source_path": arch.get("path") if arch.get("available") else None,
            "session_id": None, "message_ts": sf.get("captured_at"),
            "captured_at": sf.get("captured_at"),
            "how": "screen", "complete": bool(sf.get("complete")), "lines": sf.get("lines"),
            "sha256": sf.get("sha256") or sha256_text(text),
            "bytes": arch.get("bytes") if arch else len(text.encode("utf-8")),
            "redacted": bool(arch.get("redacted", False)),
            "truncated": bool(arch.get("truncated", sf.get("truncated"))),
            "degraded": True, "canonical_sha256": canonical_sha,
            "complete_how": sf.get("how"),
            "archived_at": arch.get("archived_at"),
        }
    terminal_state = str(decision.get("terminal_state") or "settled")
    if terminal_state not in ("settled", "settled_on_close"):
        terminal_state = "settled"
    rnd["state"] = terminal_state
    rnd["outcome"] = outcome
    rnd["evidence_grade"] = grade
    rnd["binding_used"] = binding_used
    rnd["settled_at"] = now_utc()
    rnd["report_absent"] = bool(not report.get("non_empty"))
    rnd["report_remote_unreachable"] = bool(obs_eval.get("report_remote_unreachable", False))
    rnd["session_abnormal"] = bool(decision.get("session_abnormal"))
    rnd["report_digest"] = decision.get("report_digest") or report.get("sha256")
    rnd["canonical_sha256"] = canonical_sha
    rnd["provenance"] = provenance
    rnd["final_reason"] = decision.get("reason")
    acks = []
    if decision.get("auto_ack"):
        ack = {
            "automatic": True, "actor": "steward", "at": now_utc(),
            "evidence_grade": grade, "binding": binding_used,
        }
        rnd["auto_acked"] = True
        rnd["delivery_acknowledged"] = True
        rnd["delivery_resolution"] = "auto_ack_settle"
        rnd["ack"] = ack
        sw["delivery_acknowledged_at"] = ack["at"]
        sw["delivery_acknowledged_by"] = "steward"
        sw["delivery_acknowledged_evidence"] = [f"{grade}:{outcome}:{rnd.get('report_digest') or canonical_sha or ''}"]
        sw["delivery_acknowledged_id"] = did
        sw["delivery_resolution"] = "auto_ack_settle"
        sw["last_delivery_unknown"] = False
        sw["first_message"] = {"sent": True}
        audit.append({
            "event": "fleet_acknowledge", "automatic": True, "actor": "steward",
            "worker": name, "round": rn, "delivery_id": did,
            "evidence": sw["delivery_acknowledged_evidence"],
        })
        project_events.append({
            "kind": "fleet_acknowledge",
            "tool": "steward",
            "summary": f"Auto-acknowledged and settled fleet {paths.run_id} worker {name} round {rn} ({grade})",
            "fleet_run_id": paths.run_id,
            "worker": name,
            "automatic": True,
            "evidence": sw["delivery_acknowledged_evidence"],
        })
    sw["round"] = rn
    sw["accepted_round"] = rn
    sw.pop("pending_round", None)
    sw["delivery_id"] = did
    sw["delivery_confirmed_by"] = rnd.get("delivery_confirmed_by") or sw.get("delivery_confirmed_by")
    sw["delivery_phase"] = "settled"
    sw["phase"] = "idle"
    sw["last_delivery_unknown"] = False
    sw["first_message"] = {"sent": True}
    audit.append({
        "event": "fleet_round_settled", "worker": name, "round": rn, "delivery_id": did,
        "outcome": outcome, "evidence_grade": grade, "auto_ack": bool(decision.get("auto_ack")),
        "binding_used": binding_used,
    })
    # A settled round clears the attention pause that blocked its queue.
    qrec = (queue.get("workers") or {}).get(name)
    if qrec and qrec.get("paused_reason") == "paused_attention":
        set_queue_paused(queue, name, None)
    # Resolve transient inbox episodes for this worker/round.
    for kind in ("blocked", "error", "trust_dialog", "transcript_unavailable"):
        resolve_episode(inbox, run_id=paths.run_id, worker=name, round_num=rn, kind=kind)
        resolve_episode(inbox, run_id=paths.run_id, worker=name, round_num=None, kind=kind)


def _append_project_event(paths: RunPaths, manifest: Dict[str, Any], event: Dict[str, Any]) -> None:
    try:
        import baton_core
        home = os.environ.get("AGENT_BATON_HOME") or str(pathlib.Path.home() / ".agent-baton")
        store = baton_core.Store(pathlib.Path(home))
        project = pathlib.Path(str(manifest.get("project") or ""))
        if not str(project):
            return
        if manifest.get("is_git"):
            store.append_project_event(project, event)
        else:
            store.append_event({**event, "project": str(project), "non_git": True})
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Hidden CLI entry points
# ---------------------------------------------------------------------------

def sentinel_cli(*, run_id: str, fleets_dir: str, project: str, epoch: int,
                 dispatch_pid: int = 0, dispatch_lstart: str = "") -> int:
    paths = RunPaths(pathlib.Path(fleets_dir), run_id)
    return Sentinel(
        paths, pathlib.Path(project), int(epoch),
        dispatch_pid=int(dispatch_pid or 0), dispatch_lstart=dispatch_lstart or "",
    ).run()


def steward_cli(*, run_id: str, fleets_dir: str, project: str, epoch: int) -> int:
    paths = RunPaths(pathlib.Path(fleets_dir), run_id)
    return Steward(paths, pathlib.Path(project), int(epoch)).run()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="baton fleet internal steward")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("__sentinel", "__steward"):
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--fleets-dir", required=True)
        p.add_argument("--project", required=True)
        p.add_argument("--epoch", type=int, required=True)
        if name == "__sentinel":
            p.add_argument("--dispatch-pid", type=int, default=0)
            p.add_argument("--dispatch-lstart", default="")
    ns = parser.parse_args(argv)
    if ns.cmd == "__sentinel":
        return sentinel_cli(
            run_id=ns.run_id, fleets_dir=ns.fleets_dir, project=ns.project,
            epoch=ns.epoch, dispatch_pid=ns.dispatch_pid, dispatch_lstart=ns.dispatch_lstart,
        )
    return steward_cli(
        run_id=ns.run_id, fleets_dir=ns.fleets_dir, project=ns.project, epoch=ns.epoch,
    )


if __name__ == "__main__":
    raise SystemExit(main())

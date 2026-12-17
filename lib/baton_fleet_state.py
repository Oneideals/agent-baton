"""Warm-Round Steward persistent state layer (Phase 0).

This module owns the protocol constants, the run sidecar layout, scoped
commits, control/tombstone/controller files, the FIFO queue document, and
run/worker capability classification.  It deliberately has no top-level
import of ``baton_fleet`` so the CLI, MCP server, sentinel, and steward can
share one authoritative implementation.
"""
from __future__ import annotations

import copy
import datetime as dt
import errno
import hashlib
import json
import os
import pathlib
import secrets
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import fcntl

FLEET_SCHEMA = 2
FLEET_SCHEMA_V1 = 1
ROUND_PROTOCOL = "warm-round-v1"
SETTLE_PROTOCOL = "canonical-v1"
SIDECAR_SCHEMA = 1

DEFAULT_CLOSE_GRACE_SECONDS = 8
MIN_CLOSE_GRACE_SECONDS = 3
MAX_CLOSE_GRACE_SECONDS = 15
DEFAULT_NOTIFY_POLICY = "attention"
NOTIFY_POLICIES = ("attention", "none", "settled")
DEFAULT_TOKEN_POLICY = "preferred"
TOKEN_POLICIES = ("preferred", "strict", "off")
FINAL_EVIDENCE_POLICIES = ("auto", "screen", "strict")
DEFAULT_QUIET_SECONDS = 2.0
DEFAULT_CLOSE_GRACE_POLL_SECONDS = 0.25
CONTROLLER_TTL_SECONDS = 600
MAX_TIER2_ATTEMPTS_PER_RUN = 3
TIER2_COALESCE_SECONDS = 5.0
TIER2_MIN_INTERVAL_SECONDS = 60.0
REPORT_ARCHIVE_MAX_BYTES = 64 * 1024

CONTROL_STATES = ("provisional", "open", "closing", "closed")
TERMINAL_ROUND_STATES = frozenset({
    "settled", "settled_on_close", "needs_confirmation", "failed",
    "session_closed", "cancelled", "attention", "unconfirmed",
})
ACTIVE_UNSETTLED_STATES = frozenset({
    "reserved", "delivered", "running", "pending_delivery", "delivery_unknown",
    "close_candidate",
})

# Capability matrix: conservative defaults for every supported adapter plus
# unknown CLIs. Runtime ``reported`` from `hc get` remains authoritative for
# OSC-based settle/ACK, this matrix only records static expectations.
AGENT_CAPABILITIES: Dict[str, Dict[str, Any]] = {
    "claude": {"reported_status": True, "prompt_ready": True, "transcript": "claude", "auto_ack_capable": True},
    "codex": {"reported_status": True, "prompt_ready": True, "transcript": "codex", "auto_ack_capable": True},
    "agy": {"reported_status": True, "prompt_ready": True, "transcript": "antigravity", "auto_ack_capable": True},
    "grok": {"reported_status": True, "prompt_ready": True, "transcript": "grok", "auto_ack_capable": True},
    "omp": {"reported_status": True, "prompt_ready": True, "transcript": "omp", "auto_ack_capable": True},
    "pi": {"reported_status": False, "prompt_ready": True, "transcript": "pi", "auto_ack_capable": False},
    "opencode": {"reported_status": False, "prompt_ready": True, "transcript": "opencode", "auto_ack_capable": False},
    "alma": {"reported_status": False, "prompt_ready": True, "transcript": "alma", "auto_ack_capable": False},
    "openbot": {"reported_status": False, "prompt_ready": True, "transcript": "openbot", "auto_ack_capable": False},
}
UNKNOWN_AGENT_CAPABILITIES: Dict[str, Any] = {
    "reported_status": False, "prompt_ready": True, "transcript": None, "auto_ack_capable": False,
}


def now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def now_epoch() -> float:
    return time.time()


def iso_from_epoch(value: float) -> str:
    return dt.datetime.fromtimestamp(float(value), dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def epoch_from_iso(value: Any) -> Optional[float]:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.timestamp()


def is_protocol_v2(manifest: Dict[str, Any]) -> bool:
    """Explicit protocol gate. Never infer v2 from the presence of new fields."""
    return (
        isinstance(manifest, dict)
        and manifest.get("fleet_schema") == FLEET_SCHEMA
        and manifest.get("round_protocol") == ROUND_PROTOCOL
    )


def legacy_manifest(manifest: Dict[str, Any]) -> bool:
    return not is_protocol_v2(manifest)


def capabilities_for(agent: str, *, report_writable: bool = True, observed_reported: Optional[bool] = None) -> Dict[str, Any]:
    base = dict(AGENT_CAPABILITIES.get(str(agent or ""), UNKNOWN_AGENT_CAPABILITIES))
    if observed_reported is not None:
        base["reported_status"] = bool(observed_reported)
    base["auto_ack_capable"] = bool(base.get("reported_status")) and bool(report_writable)
    base["auto_ack"] = "on" if base["auto_ack_capable"] else "off"
    return base


def event_capabilities(events_supported: bool, local_hc: bool = True) -> Dict[str, Any]:
    return {
        "events": bool(events_supported),
        "turn": bool(events_supported),
        "reported_status": bool(local_hc),
        "live_close_capture": bool(local_hc),
        "auto_ack": bool(local_hc and events_supported),
    }


POLL_BACKENDS = ("tmux", "pty")


def is_poll_backend(name: Any) -> bool:
    return str(name or "") in POLL_BACKENDS


def poll_capabilities(backend: Optional[str] = None) -> Dict[str, Any]:
    """Capability matrix for local tmux/pty poll-observed runs.

    Event streaming, turn events, and automatic ACK are deliberately absent.
    Reported status, screen prompt readiness, and live close capture come from
    bounded local polling instead of ``hc events``.
    """
    caps = event_capabilities(False, False)
    caps.update({
        "reported_status": True,
        "live_close_capture": True,
        "auto_ack": False,
        "auto_ack_capable": False,
        "screen": True,
        "prompt_ready": True,
        "observation_mode": "poll",
        "poll_backend": str(backend or ""),
    })
    return caps


def remote_hc_capabilities(events_supported: bool = False) -> Dict[str, Any]:
    """Restricted capabilities for local-hc-observed runs on a remote machine.

    ``hc get/read/events`` still report terminal state, turn progress, and
    reported status for remote addresses, but the worker's report file is on
    the remote machine, local transcripts cannot bind to it, and automatic ACK
    is never allowed.  Screen evidence is explicit-only (``--final-evidence
    screen``).
    """
    caps = event_capabilities(events_supported, True)
    caps.update({
        "remote_machine": True,
        "report_writable": False,
        "report_remote_unreachable": True,
        "transcript_final": False,
        "screen_final": "explicit",
        "auto_ack": False,
        "auto_ack_capable": False,
    })
    return caps


def completion_evidence_policy_for(report_writable: bool, *, report_remote_unreachable: bool = False) -> str:
    if report_remote_unreachable or not report_writable:
        return "report_or_final"
    return "report"


def round_binding(report_writable: bool, final_evidence: str, *,
                  report_remote_unreachable: bool = False) -> str:
    """Delivery-binding strength for a round.

    Remote reports are unreachable from the local steward, so remote rounds
    bind to the final message.  Local structural-unwritable rounds only bind
    to the local transcript under ``auto``; ``screen``/``strict`` do not use
    the transcript.
    """
    if report_remote_unreachable:
        return "final_message_token"
    if report_writable:
        return "report_token"
    if str(final_evidence or "auto") == "auto":
        return "transcript_binding"
    return "final_message_token"


def observation_mode_of(doc: Any) -> str:
    if not isinstance(doc, dict):
        return "events"
    mode = str(doc.get("observation_mode") or "").strip().lower()
    if mode:
        return mode
    if is_poll_backend(doc.get("backend")) and not doc.get("machine"):
        return "poll"
    return "events"


def is_poll_control(control: Any) -> bool:
    if not isinstance(control, dict):
        return False
    if str(control.get("observation_mode") or "").strip().lower() == "poll":
        return True
    return is_poll_backend(control.get("backend"))


def is_poll_manifest(manifest: Any) -> bool:
    """True only for an explicitly poll-observed local tmux/pty manifest.

    Legacy tmux/pty manifests (no poll observation marker) are never treated
    as poll-supervised by accident.
    """
    if not isinstance(manifest, dict):
        return False
    if not is_poll_backend(manifest.get("backend")):
        return False
    if manifest.get("machine") or manifest.get("owned_coordinator"):
        return False
    if str(manifest.get("observation_mode") or "").strip().lower() == "poll":
        return True
    sup = manifest.get("supervision")
    if isinstance(sup, dict) and str(sup.get("mode") or "") in ("stewarded", "degraded"):
        if str(sup.get("observation_mode") or "").strip().lower() == "poll":
            return True
        caps = sup.get("capabilities")
        if isinstance(caps, dict) and str(caps.get("observation_mode") or "").strip().lower() == "poll":
            return True
        if sup.get("mode") == "stewarded" and is_poll_backend(sup.get("backend")):
            return True
    return False


def resolve_supervision_eligibility(manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Return supervision eligibility for a dispatch/run before steward startup."""
    backend = str(manifest.get("backend") or "hc")
    if backend in POLL_BACKENDS:
        if manifest.get("machine"):
            return {
                "eligible": False,
                "mode": "unsupported",
                "reason": "remote_machine",
                "capabilities": event_capabilities(False, False),
                "observation_mode": "poll",
                "backend": backend,
            }
        if manifest.get("owned_coordinator"):
            return {
                "eligible": False,
                "mode": "unsupported",
                "reason": "owned_coordinator",
                "capabilities": event_capabilities(False, False),
                "observation_mode": "poll",
                "backend": backend,
            }
        return {
            "eligible": True,
            "mode": "candidate",
            "reason": "local_poll_backend",
            "capabilities": poll_capabilities(backend),
            "observation_mode": "poll",
            "backend": backend,
        }
    if manifest.get("owned_coordinator"):
        return {
            "eligible": False,
            "mode": "unsupported",
            "reason": "owned_coordinator",
            "capabilities": event_capabilities(False, False),
        }
    if manifest.get("machine"):
        return {
            "eligible": True,
            "mode": "candidate",
            "reason": "remote_hc_coordinator",
            "capabilities": remote_hc_capabilities(False),
        }
    return {
        "eligible": True,
        "mode": "candidate",
        "reason": "local_hc_coordinator",
        "capabilities": event_capabilities(False, True),
    }


def make_supervision(mode: str, reason: str, *, capabilities: Optional[Dict[str, Any]] = None,
                     degraded_reason: Optional[str] = None, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    doc: Dict[str, Any] = {
        "mode": mode,
        "reason": reason,
        "degraded": mode in ("degraded", "crash_loop"),
        "capabilities": capabilities or event_capabilities(mode == "stewarded", mode in ("stewarded", "degraded", "candidate")),
        "updated_at": now_utc(),
    }
    if degraded_reason:
        doc["degraded_reason"] = degraded_reason
        doc["degraded_at"] = now_utc()
    if extra:
        doc.update(extra)
    return doc


def default_close_grace(enabled: bool = True, seconds: int = DEFAULT_CLOSE_GRACE_SECONDS) -> Dict[str, Any]:
    if not enabled:
        return {"enabled": False, "seconds": 0}
    return {"enabled": True, "seconds": int(seconds)}


def validate_close_grace_seconds(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"close grace seconds must be an integer between {MIN_CLOSE_GRACE_SECONDS} and {MAX_CLOSE_GRACE_SECONDS}")
    if value < MIN_CLOSE_GRACE_SECONDS or value > MAX_CLOSE_GRACE_SECONDS:
        raise ValueError(f"close grace seconds must be between {MIN_CLOSE_GRACE_SECONDS} and {MAX_CLOSE_GRACE_SECONDS}")
    return value


def validate_notify_policy(raw: Any) -> str:
    value = str(raw or DEFAULT_NOTIFY_POLICY).strip().lower()
    if value not in NOTIFY_POLICIES:
        raise ValueError(f"invalid notify policy {raw!r}; expected one of: {', '.join(NOTIFY_POLICIES)}")
    return value


def validate_token_policy(raw: Any) -> str:
    value = str(raw or DEFAULT_TOKEN_POLICY).strip().lower()
    if value not in TOKEN_POLICIES:
        raise ValueError(f"invalid token policy {raw!r}; expected one of: {', '.join(TOKEN_POLICIES)}")
    return value


def validate_final_evidence(raw: Any) -> str:
    value = str(raw or "auto").strip().lower()
    if value not in FINAL_EVIDENCE_POLICIES:
        raise ValueError(f"invalid final-evidence policy {raw!r}; expected one of: {', '.join(FINAL_EVIDENCE_POLICIES)}")
    return value


def new_queue_id() -> str:
    return "q-" + secrets.token_hex(8)


def new_delivery_id() -> str:
    return secrets.token_hex(12)


def new_lease_id() -> str:
    return "lease-" + secrets.token_hex(8)


@dataclass(frozen=True)
class RunPaths:
    fleets_dir: pathlib.Path
    run_id: str

    @property
    def run_dir(self) -> pathlib.Path:
        return self.fleets_dir / self.run_id

    @property
    def manifest(self) -> pathlib.Path:
        return self.run_dir / "manifest.json"

    @property
    def workers_dir(self) -> pathlib.Path:
        return self.run_dir / "workers"

    @property
    def rounds_dir(self) -> pathlib.Path:
        return self.run_dir / "rounds"

    @property
    def state(self) -> pathlib.Path:
        return self.run_dir / "state.json"

    @property
    def queue(self) -> pathlib.Path:
        return self.run_dir / "queue.json"

    @property
    def settlement(self) -> pathlib.Path:
        return self.run_dir / "settlement.json"

    @property
    def inbox(self) -> pathlib.Path:
        return self.run_dir / "inbox.json"

    @property
    def audit(self) -> pathlib.Path:
        return self.run_dir / "audit.jsonl"

    @property
    def steward(self) -> pathlib.Path:
        return self.run_dir / "steward.json"

    @property
    def heartbeat(self) -> pathlib.Path:
        return self.run_dir / "heartbeat.json"

    @property
    def health(self) -> pathlib.Path:
        return self.run_dir / "health.json"

    @property
    def run_lock(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.lock"

    @property
    def steward_lock(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.steward.lock"

    @property
    def control(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.control.json"

    @property
    def tombstone(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.tombstone"

    @property
    def controller(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.controller.json"

    @property
    def ready(self) -> pathlib.Path:
        return self.fleets_dir / f".{self.run_id}.ready.json"

    def round_file(self, worker: str, round_num: int, delivery_id: str, ext: str = ".json") -> pathlib.Path:
        return self.rounds_dir / f"{safe_worker_slug(worker)}.r{int(round_num)}.{safe_token(delivery_id)}{ext}"

    def round_glob(self, worker: str) -> str:
        return f"{safe_worker_slug(worker)}.r*.*.json"


def safe_worker_slug(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(name or "worker"))
    if cleaned in ("", ".", ".."):
        return "worker"
    return cleaned


def safe_token(token: str) -> str:
    cleaned = "".join(ch for ch in str(token or "") if ch.isalnum() or ch in "-_")
    return cleaned or "notoken"


class SidecarClosedError(RuntimeError):
    """The run directory/control state no longer accepts sidecar commits."""


class AtomicNoCreateError(FileNotFoundError):
    """Parent directory disappeared; never resurrect a purged run directory."""


def atomic_write_json(path: pathlib.Path, payload: Any, *, mode: int = 0o600, create_parent: bool = False) -> pathlib.Path:
    path = pathlib.Path(path)
    parent = path.parent
    if not parent.is_dir():
        if create_parent:
            parent.mkdir(parents=True, exist_ok=True)
        else:
            raise AtomicNoCreateError(f"parent directory does not exist: {parent}")
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(parent))
    fd_owned = True
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_owned = False
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return path
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def atomic_write_text(path: pathlib.Path, text: str, *, mode: int = 0o600, create_parent: bool = False) -> pathlib.Path:
    path = pathlib.Path(path)
    parent = path.parent
    if not parent.is_dir():
        if create_parent:
            parent.mkdir(parents=True, exist_ok=True)
        else:
            raise AtomicNoCreateError(f"parent directory does not exist: {parent}")
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(parent))
    fd_owned = True
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_owned = False
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return path
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def read_json(path: pathlib.Path, default: Any = None) -> Any:
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return copy.deepcopy(default)
    except OSError:
        return copy.deepcopy(default)
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return copy.deepcopy(default)


def read_control(paths: RunPaths) -> Optional[Dict[str, Any]]:
    doc = read_json(paths.control, None)
    return doc if isinstance(doc, dict) else None


def control_state(paths: RunPaths) -> str:
    doc = read_control(paths)
    if not doc:
        return "open"  # legacy / sidecar-less fallback
    return str(doc.get("state") or "open")


def is_tombstoned(paths: RunPaths) -> bool:
    return paths.tombstone.exists()


def write_control(paths: RunPaths, doc: Dict[str, Any], *, create_parent: bool = True) -> Dict[str, Any]:
    payload = {
        "schema": SIDECAR_SCHEMA,
        **doc,
        "updated_at": now_utc(),
    }
    atomic_write_json(paths.control, payload, create_parent=create_parent)
    return payload


def create_provisional_control(paths: RunPaths, *, owner_pid: int, owner_lstart: Optional[str],
                               boot_id: Optional[str], workers: Sequence[str], epoch: Optional[int] = None,
                               backend: Optional[str] = None,
                               observation_mode: Optional[str] = None) -> Dict[str, Any]:
    paths.fleets_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": SIDECAR_SCHEMA,
        "run_id": paths.run_id,
        "state": "provisional",
        "generation": 1,
        "epoch": int(epoch if epoch is not None else secrets.randbelow(2**31 - 1) + 1),
        "owner_pid": int(owner_pid),
        "owner_lstart": owner_lstart,
        "host_boot_id": boot_id,
        "worker_roster": list(workers),
        "created_at": now_utc(),
    }
    if backend:
        doc["backend"] = str(backend)
    if observation_mode:
        doc["observation_mode"] = str(observation_mode)
    return write_control(paths, doc, create_parent=True)


def transition_control(paths: RunPaths, *, expected_epoch: Optional[int], state: str,
                       extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if state not in CONTROL_STATES:
        raise ValueError(f"invalid control state: {state}")
    cur = read_control(paths) or {
        "schema": SIDECAR_SCHEMA, "run_id": paths.run_id, "generation": 1,
        "epoch": secrets.randbelow(2**31 - 1) + 1, "created_at": now_utc(),
    }
    if expected_epoch is not None and int(cur.get("epoch") or 0) != int(expected_epoch):
        raise SidecarClosedError("control epoch changed; stale actor")
    cur["state"] = state
    if extra:
        cur.update(extra)
    return write_control(paths, cur, create_parent=False)


def record_control_spawn(paths: RunPaths, *, expected_epoch: Optional[int],
                         worker: Dict[str, Any]) -> bool:
    """Record a provisional worker's runtime metadata in the control document.

    Dispatch publishes its manifest only after every worker is spawned and the
    sidecar is initialized.  Recording each successful spawn immediately lets
    the sentinel terminate orphaned tmux/pty workers if the dispatcher dies
    before manifest publication (for example SIGKILL or SIGTERM).  Only
    applies while the run is still provisional; returns True when recorded.
    """
    doc = read_control(paths)
    if not isinstance(doc, dict) or str(doc.get("state") or "") != "provisional":
        return False
    if expected_epoch is not None and int(doc.get("epoch") or 0) != int(expected_epoch):
        return False
    name = str(worker.get("name") or "")
    if not name:
        return False
    entries = [
        e for e in (doc.get("spawned_workers") or [])
        if isinstance(e, dict) and str(e.get("name") or "") != name
    ]
    entries.append(copy.deepcopy(worker))
    doc["spawned_workers"] = entries
    try:
        write_control(paths, doc, create_parent=False)
    except OSError:
        return False
    return True


def write_tombstone(paths: RunPaths, *, reason: str, epoch: Optional[int] = None,
                    worker_terminals: Sequence[str] = ()) -> Dict[str, Any]:
    doc = {
        "schema": SIDECAR_SCHEMA,
        "run_id": paths.run_id,
        "reason": reason,
        "epoch": epoch,
        "worker_terminals": list(worker_terminals),
        "created_at": now_utc(),
    }
    try:
        atomic_write_json(paths.tombstone, doc, create_parent=True)
    except Exception:
        pass
    return doc


def clear_stale_control_files(paths: RunPaths) -> None:
    for p in (paths.control, paths.tombstone, paths.controller, paths.ready):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def coordinator_session_fingerprint(info: Any) -> str:
    """Return a stable opaque fingerprint for the foreground agent session.

    The fingerprint binds a controller lease to one concrete agent process in
    one terminal.  It intentionally ignores volatile fields such as status
    text or last activity.  When the agent exits and the terminal falls back
    to a shell (or a new agent process starts), the fingerprint changes.
    """
    if not isinstance(info, dict):
        return ""
    parts: List[str] = [str(info.get("address") or "")]
    fg = info.get("foreground")
    if isinstance(fg, dict):
        parts.extend([
            str(fg.get("pid") if fg.get("pid") is not None else ""),
            json.dumps(fg.get("argv") if fg.get("argv") is not None else [], ensure_ascii=False, sort_keys=True),
            str(fg.get("cwd") or ""),
        ])
    else:
        parts.append("")
        parts.append("")
        parts.append("")
    argv = info.get("argv")
    if not isinstance(fg, dict) and argv is not None:
        parts.append(json.dumps(argv, ensure_ascii=False, sort_keys=True))
    raw = "\x1f".join(parts)
    return "sess-" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]


def controller_doc(*, run_id: str, coordinator_terminal: str, session_id: Optional[str] = None,
                   ttl_seconds: int = CONTROLLER_TTL_SECONDS, adopted_from: Optional[str] = None,
                   state: str = "attached", adopted_at: Optional[str] = None,
                   adopt_history: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    now = now_epoch()
    doc: Dict[str, Any] = {
        "schema": SIDECAR_SCHEMA,
        "run_id": run_id,
        "coordinator_terminal": coordinator_terminal,
        "session_id": session_id or "",
        "attached_at": now_utc(),
        "lease": {
            "id": new_lease_id(),
            "expires_at": iso_from_epoch(now + ttl_seconds),
            "expires_epoch": now + ttl_seconds,
            "ttl_seconds": int(ttl_seconds),
            "refreshed_at": now_utc(),
        },
        "last_activity": now_utc(),
        "adopted_from": adopted_from,
        "state": state,
    }
    if adopted_at is not None:
        doc["adopted_at"] = adopted_at
    if adopt_history:
        doc["adopt_history"] = copy.deepcopy(list(adopt_history))
    return doc


def write_controller(paths: RunPaths, *, coordinator_terminal: str, session_id: Optional[str] = None,
                     ttl_seconds: int = CONTROLLER_TTL_SECONDS, adopted_from: Optional[str] = None,
                     state: str = "attached", adopted_at: Optional[str] = None,
                     adopt_history: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    doc = controller_doc(
        run_id=paths.run_id, coordinator_terminal=coordinator_terminal,
        session_id=session_id, ttl_seconds=ttl_seconds, adopted_from=adopted_from,
        state=state, adopted_at=adopted_at, adopt_history=adopt_history,
    )
    atomic_write_json(paths.controller, doc, create_parent=True)
    return doc


def controller_state(doc: Optional[Dict[str, Any]]) -> str:
    if not isinstance(doc, dict):
        return ""
    return str(doc.get("state") or "attached")


def read_controller(paths: RunPaths) -> Optional[Dict[str, Any]]:
    doc = read_json(paths.controller, None)
    return doc if isinstance(doc, dict) else None


def refresh_controller_lease(paths: RunPaths, *, ttl_seconds: int = CONTROLLER_TTL_SECONDS,
                             terminal: Optional[str] = None) -> Optional[Dict[str, Any]]:
    doc = read_controller(paths)
    if not doc:
        return None
    if terminal is not None and str(doc.get("coordinator_terminal") or "") != str(terminal):
        # Do not let a different terminal silently steal the lease.
        return doc
    now = now_epoch()
    lease = dict(doc.get("lease") or {})
    lease.update({
        "expires_at": iso_from_epoch(now + ttl_seconds),
        "expires_epoch": now + ttl_seconds,
        "ttl_seconds": int(ttl_seconds),
        "refreshed_at": now_utc(),
    })
    doc["lease"] = lease
    doc["last_activity"] = now_utc()
    try:
        atomic_write_json(paths.controller, doc, create_parent=True)
    except Exception:
        return doc
    return doc


def controller_lease_fresh(doc: Optional[Dict[str, Any]], *, now: Optional[float] = None) -> bool:
    if not isinstance(doc, dict):
        return False
    lease = doc.get("lease")
    if not isinstance(lease, dict):
        return False
    expires = lease.get("expires_epoch")
    if expires is None:
        expires = epoch_from_iso(lease.get("expires_at"))
    if expires is None:
        return False
    return float(expires) > float(now if now is not None else now_epoch())


def host_boot_id() -> str:
    for p in ("/proc/sys/kernel/random/boot_id",):
        try:
            val = pathlib.Path(p).read_text(encoding="utf-8").strip()
            if val:
                return val
        except OSError:
            pass
    try:
        import subprocess
        res = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "unknown"


def pid_start(pid: int) -> Optional[str]:
    try:
        import subprocess
        res = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=3)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def pid_matches(pid: int, lstart: Optional[str]) -> bool:
    if not pid_alive(pid):
        return False
    if not lstart:
        return True
    current = pid_start(pid)
    return current is None or current == lstart


@contextmanager
def file_lock(path: pathlib.Path, *, blocking: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+")
    locked = False
    try:
        flags = fcntl.LOCK_EX
        if not blocking:
            flags |= fcntl.LOCK_NB
        try:
            fcntl.flock(fh.fileno(), flags)
            locked = True
        except BlockingIOError:
            yield None
            return
        yield fh
    finally:
        try:
            if locked:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def run_lock(paths: RunPaths):
    return file_lock(paths.run_lock, blocking=True)


class SidecarStore:
    """Read/write authority for one run's sidecar documents."""

    def __init__(self, paths: RunPaths):
        self.paths = paths

    # ---- raw documents -------------------------------------------------
    def load_state(self) -> Dict[str, Any]:
        doc = read_json(self.paths.state, None)
        if not isinstance(doc, dict):
            doc = {
                "schema": SIDECAR_SCHEMA, "run_id": self.paths.run_id,
                "revision": 0, "workers": {},
            }
        doc.setdefault("schema", SIDECAR_SCHEMA)
        doc.setdefault("run_id", self.paths.run_id)
        doc.setdefault("revision", 0)
        doc.setdefault("workers", {})
        return doc

    def load_queue(self) -> Dict[str, Any]:
        doc = read_json(self.paths.queue, None)
        if not isinstance(doc, dict):
            doc = {
                "schema": SIDECAR_SCHEMA, "run_id": self.paths.run_id,
                "revision": 0, "workers": {},
            }
        doc.setdefault("schema", SIDECAR_SCHEMA)
        doc.setdefault("run_id", self.paths.run_id)
        doc.setdefault("revision", 0)
        doc.setdefault("workers", {})
        return doc

    def load_settlement(self) -> Dict[str, Any]:
        doc = read_json(self.paths.settlement, None)
        if not isinstance(doc, dict):
            doc = {"schema": SIDECAR_SCHEMA, "run_id": self.paths.run_id, "workers": {}, "all_settled": False}
        return doc

    def load_inbox(self) -> Dict[str, Any]:
        doc = read_json(self.paths.inbox, None)
        if not isinstance(doc, dict):
            doc = {"schema": SIDECAR_SCHEMA, "run_id": self.paths.run_id, "episodes": [], "attempts": [], "episode_index": {}}
        doc.setdefault("schema", SIDECAR_SCHEMA)
        doc.setdefault("run_id", self.paths.run_id)
        doc.setdefault("episodes", [])
        doc.setdefault("attempts", [])
        doc.setdefault("episode_index", {})
        return doc

    def load_round(self, worker: str, round_num: int, delivery_id: str) -> Optional[Dict[str, Any]]:
        doc = read_json(self.paths.round_file(worker, round_num, delivery_id), None)
        return doc if isinstance(doc, dict) else None

    def list_rounds(self, worker: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.paths.rounds_dir.is_dir():
            return []
        if worker:
            files = sorted(self.paths.rounds_dir.glob(self.paths.round_glob(worker)))
        else:
            files = sorted(self.paths.rounds_dir.glob("*.json"))
        out: List[Dict[str, Any]] = []
        for fp in files:
            if fp.name.startswith("."):
                continue
            doc = read_json(fp, None)
            if isinstance(doc, dict):
                out.append(doc)
        out.sort(key=lambda r: (str(r.get("worker") or ""), int(r.get("round") or 0)))
        return out

    def active_round_for(self, worker: str, fallback_round: Optional[int] = None) -> Optional[Dict[str, Any]]:
        rounds = [r for r in self.list_rounds(worker) if r.get("worker") == worker or not r.get("worker")]
        rounds.sort(key=lambda r: int(r.get("round") or 0), reverse=True)
        for r in rounds:
            if r.get("state") not in TERMINAL_ROUND_STATES:
                return r
        if fallback_round is not None:
            for r in rounds:
                if int(r.get("round") or 0) == int(fallback_round):
                    return r
        return None

    # ---- controlled writes --------------------------------------------
    def _check_open_for_commit(self, *, allow_states: Sequence[str] = ("open", "provisional"),
                               expected_epoch: Optional[int] = None) -> None:
        if is_tombstoned(self.paths):
            raise SidecarClosedError("run is tombstoned/closed")
        if not self.paths.run_dir.is_dir():
            raise SidecarClosedError("run directory no longer exists")
        ctl = read_control(self.paths)
        if ctl is None:
            raise SidecarClosedError("missing control state")
        if expected_epoch is not None and int(ctl.get("epoch") or 0) != int(expected_epoch):
            raise SidecarClosedError("control epoch changed; stale actor")
        state = str(ctl.get("state") or "")
        if state not in allow_states:
            raise SidecarClosedError(f"control state is {state!r}; refusing commit")

    def commit_locked(
        self,
        manifest: Optional[Dict[str, Any]],
        *,
        state: Optional[Dict[str, Any]] = None,
        queue: Optional[Dict[str, Any]] = None,
        settlement: Optional[Dict[str, Any]] = None,
        inbox: Optional[Dict[str, Any]] = None,
        rounds: Sequence[Dict[str, Any]] = (),
        round_files: Sequence[Tuple[str, str, str, str, Any]] = (),
        audit_events: Sequence[Dict[str, Any]] = (),
        expected_epoch: Optional[int] = None,
        allow_states: Sequence[str] = ("open", "provisional"),
        manifest_required: bool = True,
    ) -> None:
        """Write sidecar documents in the fixed order round -> queue -> state -> settlement -> audit -> manifest.

        Caller MUST hold the run lock.  Never creates the run directory; a
        closing/closed/tombstoned run raises SidecarClosedError.
        """
        self._check_open_for_commit(allow_states=allow_states, expected_epoch=expected_epoch)
        rounds_dir = self.paths.rounds_dir
        for rnd in rounds:
            if not rounds_dir.is_dir():
                raise SidecarClosedError("rounds directory missing")
            worker = str(rnd.get("worker") or "worker")
            rn = int(rnd.get("round") or 0)
            did = str(rnd.get("delivery_id") or "none")
            atomic_write_json(self.paths.round_file(worker, rn, did), rnd, create_parent=False)
        for worker, rn, did, ext, content in round_files:
            if not rounds_dir.is_dir():
                raise SidecarClosedError("rounds directory missing")
            path = self.paths.round_file(worker, int(rn), did, ext)
            if isinstance(content, (dict, list)):
                atomic_write_json(path, content, create_parent=False)
            else:
                atomic_write_text(path, str(content), create_parent=False)
        if queue is not None:
            queue = dict(queue)
            queue["schema"] = SIDECAR_SCHEMA
            queue["revision"] = int(queue.get("revision") or 0) + 1
            queue["updated_at"] = now_utc()
            atomic_write_json(self.paths.queue, queue, create_parent=False)
        if state is not None:
            state = dict(state)
            state["schema"] = SIDECAR_SCHEMA
            state["revision"] = int(state.get("revision") or 0) + 1
            state["updated_at"] = now_utc()
            atomic_write_json(self.paths.state, state, create_parent=False)
        if settlement is not None:
            settlement = dict(settlement)
            settlement["schema"] = SIDECAR_SCHEMA
            settlement["updated_at"] = now_utc()
            atomic_write_json(self.paths.settlement, settlement, create_parent=False)
        if inbox is not None:
            inbox = dict(inbox)
            inbox["schema"] = SIDECAR_SCHEMA
            inbox["updated_at"] = now_utc()
            atomic_write_json(self.paths.inbox, inbox, create_parent=False)
        if audit_events:
            existing = ""
            try:
                existing = self.paths.audit.read_text(encoding="utf-8")
            except FileNotFoundError:
                existing = ""
            lines = [json.dumps({"ts": now_utc(), **ev}, ensure_ascii=False) for ev in audit_events]
            prefix = existing
            if prefix and not prefix.endswith("\n"):
                prefix += "\n"
            atomic_write_text(self.paths.audit, prefix + "\n".join(lines) + "\n", create_parent=False)
        if manifest is not None:
            if manifest_required and not self.paths.manifest.is_file():
                raise SidecarClosedError("manifest missing; refusing resurrect")
            if self.paths.run_dir.is_dir():
                atomic_write_json(self.paths.manifest, manifest, create_parent=False)

    def append_audit(self, event: Dict[str, Any]) -> None:
        if not self.paths.run_dir.is_dir():
            return
        try:
            existing = self.paths.audit.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing = ""
        line = json.dumps({"ts": now_utc(), **event}, ensure_ascii=False) + "\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        try:
            atomic_write_text(self.paths.audit, existing + line, create_parent=False)
        except OSError:
            pass

    # ---- higher-level helpers -----------------------------------------
    def state_worker(self, state: Dict[str, Any], worker: str) -> Dict[str, Any]:
        workers = state.setdefault("workers", {})
        rec = workers.setdefault(worker, {})
        rec.setdefault("round", 1)
        rec.setdefault("delivery_epoch", 0)
        rec.setdefault("accepted_round", 0)
        rec.setdefault("phase", "idle")
        return rec

    def queue_worker(self, queue: Dict[str, Any], worker: str) -> Dict[str, Any]:
        workers = queue.setdefault("workers", {})
        rec = workers.setdefault(worker, {})
        rec.setdefault("epoch", 0)
        rec.setdefault("items", [])
        rec.setdefault("paused_reason", None)
        rec.setdefault("paused_at", None)
        return rec

    def latest_settled_round(self, worker: str) -> Optional[Dict[str, Any]]:
        settled = [r for r in self.list_rounds(worker) if r.get("worker") == worker and r.get("state") in ("settled", "settled_on_close")]
        if not settled:
            return None
        settled.sort(key=lambda r: int(r.get("round") or 0))
        return settled[-1]

    def merged_workers(self, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Overlay authoritative sidecar runtime fields onto manifest workers."""
        state = self.load_state()
        queue = self.load_queue()
        out: List[Dict[str, Any]] = []
        for w in manifest.get("workers", []):
            merged = copy.deepcopy(w)
            name = str(w.get("name") or "")
            sr = (state.get("workers") or {}).get(name) or {}
            for key, val in sr.items():
                if key in ("created_at", "updated_at"):
                    continue
                merged[key] = copy.deepcopy(val)
            qrec = (queue.get("workers") or {}).get(name) or {}
            merged["queue"] = {
                "pending": len(qrec.get("items") or []),
                "queue_ids": [it.get("queue_id") for it in qrec.get("items") or []],
                "epoch": qrec.get("epoch", sr.get("delivery_epoch", 0)),
                "paused_reason": qrec.get("paused_reason"),
            }
            active = self.active_round_for(name)
            merged["active_round"] = active
            latest = self.latest_settled_round(name)
            if latest:
                merged["last_settled_round"] = {
                    "round": latest.get("round"),
                    "delivery_id": latest.get("delivery_id"),
                    "outcome": latest.get("outcome"),
                    "evidence_grade": latest.get("evidence_grade"),
                    "settled_at": latest.get("settled_at"),
                }
            out.append(merged)
        return out

    def merged_manifest(self, manifest: Dict[str, Any]) -> Dict[str, Any]:
        merged = copy.deepcopy(manifest)
        merged["workers"] = self.merged_workers(manifest)
        settlement = self.load_settlement()
        if settlement:
            merged["settlement"] = settlement
        return merged


# ---------------------------------------------------------------------------
# Queue operations (pure document transforms; caller commits under run lock)
# ---------------------------------------------------------------------------

def _queue_worker(queue: Dict[str, Any], worker: str) -> Dict[str, Any]:
    workers = queue.setdefault("workers", {})
    rec = workers.setdefault(worker, {})
    rec.setdefault("epoch", 0)
    rec.setdefault("items", [])
    rec.setdefault("paused_reason", None)
    rec.setdefault("paused_at", None)
    return rec


def enqueue_item(queue: Dict[str, Any], worker: str, message: str, *, followup: bool = False,
                 scene_id: Optional[str] = None, source: str = "fleet send") -> Dict[str, Any]:
    rec = _queue_worker(queue, worker)
    item = {
        "queue_id": new_queue_id(),
        "message": message,
        "followup": bool(followup),
        "scene_id": scene_id,
        "source": source,
        "created_at": now_utc(),
        "state": "queued",
    }
    rec["items"].append(item)
    rec["epoch"] = int(rec.get("epoch") or 0) + 1
    return item


def pop_queue_item(queue: Dict[str, Any], worker: str) -> Optional[Dict[str, Any]]:
    rec = (queue.get("workers") or {}).get(worker)
    if not rec or not rec.get("items"):
        return None
    return rec["items"].pop(0)


def cancel_queue_item(queue: Dict[str, Any], worker: str, queue_id: str) -> Optional[Dict[str, Any]]:
    rec = (queue.get("workers") or {}).get(worker)
    if not rec:
        return None
    for idx, item in enumerate(rec.get("items") or []):
        if item.get("queue_id") == queue_id:
            rec["items"].pop(idx)
            return item
    return None


def clear_queue(queue: Dict[str, Any], worker: str) -> List[Dict[str, Any]]:
    rec = (queue.get("workers") or {}).get(worker)
    if not rec:
        return []
    items = list(rec.get("items") or [])
    rec["items"] = []
    return items


def mark_queue_items_session_closed(queue: Dict[str, Any], worker: str, reason: str = "session_closed") -> List[Dict[str, Any]]:
    rec = (queue.get("workers") or {}).get(worker)
    if not rec:
        return []
    items = [it for it in rec.get("items") or [] if it.get("state") == "queued"]
    for it in items:
        it["state"] = reason
        it["closed_at"] = now_utc()
    rec["items"] = [it for it in rec.get("items") or [] if it.get("state") == "queued"]
    return items


def set_queue_paused(queue: Dict[str, Any], worker: str, reason: Optional[str], detail: Optional[str] = None) -> bool:
    rec = (queue.get("workers") or {}).get(worker)
    if rec is None:
        return False
    changed = rec.get("paused_reason") != reason
    rec["paused_reason"] = reason
    rec["paused_at"] = now_utc() if reason else None
    if detail is not None:
        rec["paused_detail"] = detail
    elif not reason:
        rec.pop("paused_detail", None)
    return changed


def queue_is_paused(queue: Dict[str, Any], worker: str) -> Optional[str]:
    rec = (queue.get("workers") or {}).get(worker)
    if not rec:
        return None
    return rec.get("paused_reason")


def queue_pending_count(queue: Dict[str, Any], worker: Optional[str] = None) -> int:
    workers = queue.get("workers") or {}
    names = [worker] if worker else list(workers.keys())
    return sum(len((workers.get(n) or {}).get("items") or []) for n in names)


# ---------------------------------------------------------------------------
# Round document helpers
# ---------------------------------------------------------------------------

def new_round_doc(*, run_id: str, worker: str, round_num: int, delivery_id: str,
                  prompt_sha256: str, baseline: Dict[str, Any], report_path: str,
                  report_writable: bool, binding: str, token_policy: str,
                  final_evidence: str, round_state: str = "reserved",
                  report_remote_unreachable: bool = False,
                  completion_evidence_policy: Optional[str] = None) -> Dict[str, Any]:
    return {
        "schema": SIDECAR_SCHEMA,
        "run_id": run_id,
        "worker": worker,
        "round": int(round_num),
        "delivery_id": delivery_id,
        "state": round_state,
        "created_at": now_utc(),
        "updated_at": now_utc(),
        "prompt_sha256": prompt_sha256,
        "delivery_confirmed_by": None,
        "delivered_at": None,
        "settled_at": None,
        "outcome": None,
        "evidence_grade": "none",
        "binding": binding,
        "token_policy": token_policy,
        "final_evidence": final_evidence,
        "report": {
            "path": report_path,
            "writable": bool(report_writable),
            "baseline_exists": baseline.get("report_exists", False),
            "baseline_size": baseline.get("report_size"),
            "baseline_mtime_ns": baseline.get("report_mtime_ns"),
            "baseline_sha256": baseline.get("report_sha256"),
        },
        "baseline": dict(baseline),
        "report_absent": not bool(report_writable),
        "report_writable": bool(report_writable),
        "report_remote_unreachable": bool(report_remote_unreachable),
        "completion_evidence_policy": (
            completion_evidence_policy
            or completion_evidence_policy_for(bool(report_writable),
                                              report_remote_unreachable=bool(report_remote_unreachable))
        ),
        "delivery_resolution": None,
        "delivery_acknowledged": False,
        "auto_acked": False,
        "ack": None,
        "start_evidence": [],
        "last_observation": {},
        "quiet": {"samples": []},
        "close": {},
        "steer": None,
        "provenance": None,
    }


def touch_round(rnd: Dict[str, Any]) -> Dict[str, Any]:
    rnd["updated_at"] = now_utc()
    return rnd


def is_terminal_round(rnd: Optional[Dict[str, Any]]) -> bool:
    return bool(rnd and rnd.get("state") in TERMINAL_ROUND_STATES)


def rebuild_settlement(manifest: Dict[str, Any], rounds: Sequence[Dict[str, Any]],
                       queue: Dict[str, Any]) -> Dict[str, Any]:
    workers = manifest.get("workers") or []
    by_worker: Dict[str, List[Dict[str, Any]]] = {}
    for r in rounds:
        by_worker.setdefault(str(r.get("worker") or ""), []).append(r)
    out_workers: Dict[str, Any] = {}
    all_settled = True
    for w in workers:
        name = str(w.get("name") or "")
        rs = sorted(by_worker.get(name, []), key=lambda r: int(r.get("round") or 0))
        active = [r for r in rs if r.get("state") not in TERMINAL_ROUND_STATES]
        settled = [r for r in rs if r.get("state") in ("settled", "settled_on_close")]
        stalled = [r for r in rs if r.get("state") in ("needs_confirmation", "attention", "unconfirmed", "failed", "session_closed")]
        pending = queue_pending_count(queue, name)
        # Outlive runs may pause undelivered queue items after the coordinator
        # is lost; those items are intentionally dormant and must not keep the
        # already-delivered rounds from settling.
        effective_pending = pending
        qrec = (queue.get("workers") or {}).get(name) or {}
        if (str(manifest.get("warm_lifetime") or "") == "outlive_parent"
                and qrec.get("paused_reason") == "paused_coordinator_lost"):
            effective_pending = 0
        # all_settled follows protocol wording: every accepted round is terminal
        # (including attention/needs_confirmation) and the queue is empty.
        worker_done = not active and effective_pending == 0
        if not worker_done:
            all_settled = False
        out_workers[name] = {
            "rounds_total": len(rs),
            "latest_round": int(rs[-1].get("round") or 0) if rs else 0,
            "settled_round": max((int(r.get("round") or 0) for r in settled), default=0),
            "active_round": active[-1].get("round") if active else None,
            "active_delivery_id": active[-1].get("delivery_id") if active else None,
            "active_state": active[-1].get("state") if active else None,
            "needs_confirmation": [r.get("round") for r in rs if r.get("state") == "needs_confirmation"],
            "attention_rounds": [r.get("round") for r in rs if r.get("state") in ("attention", "unconfirmed", "failed")],
            "pending_queue": pending,
            "last_outcome": rs[-1].get("outcome") if rs else None,
            "last_evidence_grade": rs[-1].get("evidence_grade") if rs else None,
            "all_settled": worker_done,
        }
    # stopped workers count as settled for run-level purposes
    for w in workers:
        name = str(w.get("name") or "")
        if w.get("status") == "stopped" and name in out_workers:
            out_workers[name]["all_settled"] = True
    all_settled = all(bool((out_workers.get(str(w.get("name") or "")) or {}).get("all_settled")) for w in workers)
    return {
        "schema": SIDECAR_SCHEMA,
        "run_id": manifest.get("run_id"),
        "workers": out_workers,
        "all_settled": all_settled,
        "updated_at": now_utc(),
    }


def overlay_state_onto_manifest(manifest: Dict[str, Any], state: Dict[str, Any]) -> None:
    """Project authoritative runtime fields into manifest workers for legacy readers/tests."""
    workers = manifest.get("workers") or []
    smap = state.get("workers") or {}
    for w in workers:
        sr = smap.get(str(w.get("name") or ""))
        if not isinstance(sr, dict):
            continue
        for key in (
            "round", "delivery_id", "pending_round", "last_delivery_unknown",
            "last_delivery_attempt_at", "last_delivered_at", "first_message",
            "delivery_acknowledged_at", "delivery_acknowledged_by",
            "delivery_acknowledged_evidence", "delivery_acknowledged_id",
            "delivery_confirmed_by", "status", "stopped_at", "stop_reason",
            "terminal_cleaned", "stop_screen_path", "delivery_epoch",
            "last_wait_timeout", "last_wait_error", "accepted_round",
            "queue_paused_reason", "supervision_degraded",
        ):
            if key in sr:
                w[key] = copy.deepcopy(sr[key])


def read_heartbeat(paths: RunPaths) -> Dict[str, Any]:
    doc = read_json(paths.heartbeat, None)
    return doc if isinstance(doc, dict) else {}


def write_heartbeat(paths: RunPaths, doc: Dict[str, Any]) -> None:
    if not paths.run_dir.is_dir():
        return
    try:
        atomic_write_json(paths.heartbeat, {"schema": SIDECAR_SCHEMA, "updated_at": now_utc(), **doc}, create_parent=False)
    except OSError:
        pass


def read_health(paths: RunPaths) -> Dict[str, Any]:
    doc = read_json(paths.health, None)
    return doc if isinstance(doc, dict) else {}


def write_health(paths: RunPaths, doc: Dict[str, Any]) -> None:
    if not paths.run_dir.is_dir():
        return
    try:
        atomic_write_json(paths.health, {"schema": SIDECAR_SCHEMA, "updated_at": now_utc(), **doc}, create_parent=False)
    except OSError:
        pass

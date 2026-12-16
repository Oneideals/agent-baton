"""Maintenance-window state, switch receipts and post-switch boundaries (M5b).

The module records the cutover as a durable state machine rather than implicit
operator memory.  All pre-open checks fail closed; opening the new write point
is an explicit, recorded transition.  Failure decisions follow plan section 7.3
and never allow switching back to the legacy JSONL store after new writes have
been accepted.
"""
from __future__ import annotations

import json
import pathlib
from typing import Any

from .common import MigrationError, atomic_write_json, utcnow

PRE_OPEN_STATES = (
    "prepared",
    "old_paused",
    "snapshot_frozen",
    "imported",
    "reconciled",
    "switched",
)
ORDER = {state: index for index, state in enumerate(PRE_OPEN_STATES + ("open",))}
ALLOWED_NEXT = {
    "prepared": {"old_paused", "aborted"},
    "old_paused": {"snapshot_frozen", "aborted"},
    "snapshot_frozen": {"imported", "aborted"},
    "imported": {"reconciled", "aborted"},
    "reconciled": {"switched", "aborted"},
    "switched": {"open", "aborted"},
    "open": {"post_open_incident", "closed"},
    "aborted": set(),
    "post_open_incident": {"recovered"},
    "recovered": {"open", "post_open_incident"},
    "closed": set(),
}


class MaintenanceWriteBlocked(RuntimeError):
    """A business write was attempted before the window opened new writes."""


def _load(path: pathlib.Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MigrationError("window_state_corrupt", f"window state is unreadable: {exc}") from exc
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise MigrationError("window_state_corrupt", "unsupported window state")
    return record


def _save(path: pathlib.Path, record: dict[str, Any]) -> None:
    record["updated_at"] = utcnow()
    atomic_write_json(path, record)


def create_window(
    window_dir: pathlib.Path | str,
    *,
    snapshot_dir: pathlib.Path | str,
    batch_id: str,
    snapshot_digest: str,
    operator: str = "rehearsal",
) -> dict[str, Any]:
    directory = pathlib.Path(window_dir)
    directory.mkdir(parents=True, exist_ok=True)
    record_path = directory / "window-state.json"
    if record_path.exists():
        raise MigrationError("window_exists", "window directory already has a state record")
    record = {
        "schema_version": 1,
        "window_id": "win_" + utcnow().replace("-", "").replace(":", "").replace(".", "")[:20],
        "operator": operator,
        "state": "prepared",
        "snapshot_dir": str(pathlib.Path(snapshot_dir)),
        "batch_id": batch_id,
        "snapshot_digest": snapshot_digest,
        "writes_open": False,
        "created_at": utcnow(),
        "updated_at": utcnow(),
        "history": [{"state": "prepared", "at": utcnow()}],
        "evidence": {},
    }
    _save(record_path, record)
    return record


def get_window(window_dir: pathlib.Path | str) -> dict[str, Any]:
    return _load(pathlib.Path(window_dir) / "window-state.json")


PROTECTED_TRANSITIONS = {"switched", "open", "post_open_incident", "recovered", "closed"}


def _write_gate(directory: pathlib.Path, record: dict[str, Any], *, open_: bool, reason: str | None = None) -> None:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "writes_open": open_,
        "window_id": record["window_id"],
        "updated_at": utcnow(),
    }
    if open_:
        payload["opened_at"] = record.get("opened_at")
    else:
        payload["closed_at"] = utcnow()
        if reason:
            payload["reason"] = reason
    atomic_write_json(directory / "write-gate.json", payload)


def _apply_transition(
    directory: pathlib.Path,
    record: dict[str, Any],
    target: str,
    *,
    evidence: dict[str, Any] | None = None,
    note: str | None = None,
    gate_reason: str | None = None,
) -> dict[str, Any]:
    path = directory / "window-state.json"
    current = record["state"]
    if target not in ALLOWED_NEXT.get(current, set()):
        raise MigrationError(
            "invalid_window_transition",
            f"cannot move maintenance window from {current} to {target}",
            details={"current": current, "target": target},
        )
    now = utcnow()
    record["state"] = target
    if evidence:
        for key, value in evidence.items():
            record["evidence"][key] = {"value": value, "recorded_at": now}
    record["history"].append({"state": target, "at": now, "note": note})
    if target == "open":
        record["writes_open"] = True
        record["opened_at"] = now
    elif target == "aborted":
        record["writes_open"] = False
        record["aborted_at"] = now
        _write_gate(directory, record, open_=False, reason=gate_reason or note)
    elif target == "post_open_incident":
        record["writes_open"] = False
        record["incident_at"] = now
        _write_gate(directory, record, open_=False, reason=gate_reason or note)
    elif target == "recovered":
        record["writes_open"] = False
        _write_gate(directory, record, open_=False, reason=gate_reason or note)
    elif target == "closed":
        record["writes_open"] = False
        record["closed_at"] = now
        _write_gate(directory, record, open_=False, reason=gate_reason or note)
    record["updated_at"] = now
    _save(path, record)
    if target == "open":
        # State is durable before the gate opens; a crash in between fails closed.
        _write_gate(directory, record, open_=True)
    return record


def transition(
    window_dir: pathlib.Path | str,
    target: str,
    *,
    evidence: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Advance only ordinary pre-open states.

    Protected transitions require their verification-specific entrypoints:
    ``record_switch``, ``open_writes``, ``record_incident`` and
    ``record_recovery``.
    """
    if target in PROTECTED_TRANSITIONS:
        raise MigrationError(
            "protected_transition",
            f"transition to {target} requires a verified operation",
            details={"target": target},
        )
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    return _apply_transition(
        directory, record, target, evidence=evidence, note=note,
        gate_reason=note if target == "aborted" else None,
    )


def _evidence_value(record: dict[str, Any], key: str) -> Any:
    item = record.get("evidence", {}).get(key)
    return item.get("value") if isinstance(item, dict) else None


def check_switch_ready(
    window_dir: pathlib.Path | str,
    *,
    source_drift: dict[str, Any] | None = None,
    old_writes_stopped: bool = False,
    backup_verified: bool = False,
    recovery_ready: bool = False,
    clients_ready: bool = False,
    authorization_valid: bool = False,
    checks: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Return a fail-closed readiness verdict before switching clients."""
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    blockers: list[str] = []
    if record["state"] != "reconciled":
        blockers.append(f"window state is {record['state']}, expected reconciled")
    drift = source_drift
    if drift is None:
        blockers.append("source drift check not supplied")
    else:
        if drift.get("ok") is not True or drift.get("drift") is True:
            blockers.append("source drift detected or unverifiable")
        if drift.get("expected_batch_id") != record["batch_id"]:
            blockers.append("source drift batch does not match the frozen snapshot")
    for name, ok in (
        ("old_writes_stopped", old_writes_stopped),
        ("backup_verified", backup_verified),
        ("recovery_ready", recovery_ready),
        ("clients_ready", clients_ready),
        ("authorization_valid", authorization_valid),
    ):
        if ok is not True:
            blockers.append(f"{name} is not confirmed")
    for name, ok in (checks or {}).items():
        if ok is not True:
            blockers.append(f"check failed: {name}")
    verdict = {
        "ok": not blockers,
        "blockers": blockers,
        "recorded_at": utcnow(),
        "batch_id": record["batch_id"],
    }
    if blockers:
        return verdict
    record["evidence"]["switch_readiness"] = {
        "value": {
            "ok": True,
            "batch_id": record["batch_id"],
            "source_drift": {
                key: drift.get(key)
                for key in ("ok", "drift", "expected_batch_id", "current_batch_id", "file_changes")
            },
            "old_writes_stopped": True,
            "backup_verified": True,
            "recovery_ready": True,
            "clients_ready": True,
            "authorization_valid": True,
            "checks": checks or {},
        },
        "recorded_at": utcnow(),
    }
    _save(directory / "window-state.json", record)
    return verdict


def _switch_readiness_valid(record: dict[str, Any], readiness: Any) -> bool:
    if not isinstance(readiness, dict) or readiness.get("ok") is not True:
        return False
    if readiness.get("batch_id") != record["batch_id"]:
        return False
    drift = readiness.get("source_drift")
    if not isinstance(drift, dict) or drift.get("ok") is not True or drift.get("drift") is True:
        return False
    if drift.get("expected_batch_id") != record["batch_id"]:
        return False
    flags = (
        "old_writes_stopped", "backup_verified", "recovery_ready",
        "clients_ready", "authorization_valid",
    )
    return all(readiness.get(name) is True for name in flags)


def record_switch(window_dir: pathlib.Path | str, *, note: str | None = None) -> dict[str, Any]:
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    readiness = _evidence_value(record, "switch_readiness")
    if not _switch_readiness_valid(record, readiness):
        raise MigrationError("switch_not_ready", "verified switch readiness has not been recorded")
    if record["state"] != "reconciled":
        raise MigrationError("invalid_window_transition", "reconciliation must complete before switch")
    return _apply_transition(directory, record, "switched", note=note)


def record_incident(
    window_dir: pathlib.Path | str,
    reason: str,
    *,
    note: str | None = None,
) -> dict[str, Any]:
    """Pause new writes after switch on a post-open incident."""
    if not isinstance(reason, str) or not reason.strip():
        raise MigrationError("invalid_request", "incident reason is required")
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    if record["state"] != "open":
        raise MigrationError(
            "incident_not_open",
            "post-open incident can only be recorded while writes are open",
            details={"state": record["state"]},
        )
    return _apply_transition(
        directory, record, "post_open_incident",
        evidence={"incident": {"reason": reason, "recorded_at": utcnow()}},
        note=note or reason, gate_reason=reason,
    )


def record_recovery(
    window_dir: pathlib.Path | str,
    *,
    checks: dict[str, bool],
    note: str | None = None,
) -> dict[str, Any]:
    """Record explicit recovery verification while the write gate stays closed."""
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    if record["state"] != "post_open_incident":
        raise MigrationError(
            "recovery_not_incident",
            "recovery verification requires a post-open incident",
            details={"state": record["state"]},
        )
    if not isinstance(checks, dict) or not checks or any(value is not True for value in checks.values()):
        raise MigrationError("recovery_not_verified", "all recovery verification checks must pass")
    verification = {
        "ok": True,
        "batch_id": record["batch_id"],
        "checks": dict(checks),
        "verified_at": utcnow(),
    }
    return _apply_transition(
        directory, record, "recovered",
        evidence={"recovery_verification": verification},
        note=note,
    )


def _recovery_verification_valid(record: dict[str, Any], verification: Any) -> bool:
    if not isinstance(verification, dict) or verification.get("ok") is not True:
        return False
    if verification.get("batch_id") != record["batch_id"]:
        return False
    checks = verification.get("checks")
    if not isinstance(checks, dict) or not checks:
        return False
    return all(value is True for value in checks.values())


def pre_open_abort(window_dir: pathlib.Path | str, reason: str) -> dict[str, Any]:
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    if record["state"] not in PRE_OPEN_STATES:
        raise MigrationError(
            "abort_not_pre_open",
            "pre-open abort is only allowed before new writes are opened",
            details={"state": record["state"]},
        )
    updated = _apply_transition(directory, record, "aborted", note=reason, gate_reason=reason)
    updated["restore_actions"] = {
        "keep_new_write_point_closed": True,
        "isolate_import_batch": True,
        "restore_legacy_clients_and_tasks": True,
        "verify_legacy_read_write": True,
        "legacy_sources_unchanged": True,
    }
    _save(directory / "window-state.json", updated)
    return updated


def _gate_present(directory: pathlib.Path) -> bool:
    return (directory / "write-gate.json").is_file()


def close_window(
    window_dir: pathlib.Path | str,
    reason: str,
    *,
    note: str | None = None,
) -> dict[str, Any]:
    """Close a running window on purpose: the terminal, non-recoverable exit.

    Before this entrypoint existed the only way to end an open window was to
    hand-edit ``write-gate.json``, which left the state record claiming
    ``open`` while the gate said closed — the exact ambiguity that made
    ``open_writes`` unable to tell a deliberate close from a crash.  Closing is
    a protected transition with its own recorded reason and no way back: a
    closed window never re-opens, because re-opening would mean the new write
    point accepted writes across two separate authorizations.
    """
    if not isinstance(reason, str) or not reason.strip():
        raise MigrationError("invalid_request", "a close reason is required")
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    if record["state"] != "open":
        raise MigrationError(
            "close_not_open",
            "only an open window can be closed normally",
            details={"state": record["state"]},
        )
    return _apply_transition(
        directory, record, "closed",
        evidence={"planned_close": {"reason": reason, "recorded_at": utcnow()}},
        note=note or reason,
        gate_reason=reason,
    )


def open_writes(window_dir: pathlib.Path | str, *, note: str | None = None) -> dict[str, Any]:
    directory = pathlib.Path(window_dir)
    record = _load(directory / "window-state.json")
    if record["state"] == "open":
        # Recover from a crash between persisting the open state and writing the
        # gate file: only restore the gate if the original opening evidence is valid.
        if record.get("writes_open") is not True:
            raise MigrationError("open_not_ready", "window state has no open write marker")
        if not writes_are_open(directory):
            # A gate file that exists but says closed is a deliberate close, not a
            # crash: re-opening it here would silently undo an operator decision.
            if _gate_present(directory):
                raise MigrationError(
                    "gate_deliberately_closed",
                    "the write gate was closed on purpose; re-opening requires a recorded recovery",
                    details={"state": record["state"]},
                )
            if (
                _switch_readiness_valid(record, _evidence_value(record, "switch_readiness"))
                or _recovery_verification_valid(
                    record, _evidence_value(record, "recovery_verification")
                )
            ):
                _write_gate(directory, record, open_=True)
            else:
                raise MigrationError("open_not_ready", "verified opening evidence is missing")
        return record
    if record["state"] == "switched":
        if not _switch_readiness_valid(record, _evidence_value(record, "switch_readiness")):
            raise MigrationError("open_not_ready", "verified switch readiness evidence is missing")
    elif record["state"] == "recovered":
        if not _recovery_verification_valid(
            record, _evidence_value(record, "recovery_verification")
        ):
            raise MigrationError("recovery_not_verified", "recovery verification evidence is missing")
    else:
        raise MigrationError(
            "open_not_ready",
            "new writes can only be opened after a recorded switch or verified recovery",
            details={"state": record["state"]},
        )
    return _apply_transition(directory, record, "open", note=note)


def writes_are_open(window_dir: pathlib.Path | str) -> bool:
    directory = pathlib.Path(window_dir)
    gate = directory / "write-gate.json"
    if not gate.is_file():
        return False
    try:
        data = json.loads(gate.read_text(encoding="utf-8"))
        record = get_window(directory)
    except (OSError, ValueError, MigrationError):
        return False
    return bool(
        isinstance(data, dict)
        and data.get("writes_open") is True
        and record.get("state") == "open"
        and record.get("writes_open") is True
    )


class GatedMemoryClient:
    """Client wrapper that keeps new writes closed until the window opens.

    Reads always pass through; mutations raise ``MaintenanceWriteBlocked`` while
    the gate is closed, so rehearsals can exercise CLI/read entrypoints before
    the cutover without accepting writes.
    """

    MUTATIONS = {
        "create_memory",
        "revise_memory",
        "revoke_memory",
        "delete_memory",
        "set_visibility",
    }

    def __init__(self, client, window_dir: pathlib.Path | str) -> None:
        self._client = client
        self._window_dir = pathlib.Path(window_dir)
        self.blocked_write_attempts = 0

    def __getattr__(self, name: str):
        attr = getattr(self._client, name)
        if name in self.MUTATIONS:
            def guarded(*args, **kwargs):
                if not writes_are_open(self._window_dir):
                    self.blocked_write_attempts += 1
                    raise MaintenanceWriteBlocked(
                        "new memory writes are closed during the maintenance window"
                    )
                return attr(*args, **kwargs)
            return guarded
        return attr


def failure_decision(
    *,
    phase: str,
    kind: str,
    governance_uncertain: bool = False,
    writes_maybe_accepted: bool = False,
) -> dict[str, Any]:
    """Return the normalized recovery action for a failure per plan 7.3."""
    if kind not in ("service", "engine", "governance", "window"):
        raise MigrationError("invalid_request", "unknown failure kind")
    uncertain_governance = (
        kind == "governance" or governance_uncertain or phase == "uncertain" or writes_maybe_accepted
    )
    if phase == "before_open" and not uncertain_governance:
        return {
            "boundary": "before_open",
            "action": "abort_and_restore_old",
            "keep_new_closed": True,
            "isolate_batch": True,
            "restore_legacy_clients_and_tasks": True,
            "verify_legacy_read_write": True,
            "sources_unchanged": True,
        }
    if phase not in ("after_open", "uncertain", "before_open"):
        raise MigrationError("invalid_request", "phase must be before_open, after_open or uncertain")
    if uncertain_governance:
        return {
            "boundary": "after_open",
            "action": "pause_uncertain_reads_and_writes",
            "inspect_switch_record_and_receipts": True,
            "assume_post_open_if_writes_possible": True,
            "writes_maybe_accepted": bool(writes_maybe_accepted or phase != "before_open"),
            "restore_from": "independent_backup",
            "replay": ["later_changes", "deletes", "permission_changes"],
            "verify_before_reopen": True,
            "forbid_old_db_switch": True,
        }
    if kind == "engine":
        return {
            "boundary": "after_open",
            "action": "keep_new_write_point_with_lexical_fallback",
            "new_governance_db_is_sole_write_point": True,
            "lexical_fallback": True,
            "forbid_old_db_switch": True,
        }
    return {
        "boundary": "after_open",
        "action": "keep_new_write_point_with_compatible_fallback",
        "new_governance_db_is_sole_write_point": True,
        "compatible_fallback_read_only": True,
        "forbid_old_db_switch": True,
    }

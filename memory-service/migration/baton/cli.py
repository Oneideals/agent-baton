"""Command-line entry for the M5b one-time BATON import/reconciliation tools."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

from . import fallback, window
from .common import MigrationError, atomic_write_json, read_json
from .importer import import_snapshot
from .plan import build_plan, plan_summary
from .reconcile import reconcile_snapshot
from .source import check_source_drift, create_source_snapshot, verify_snapshot


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2))


def _client(args, *, public: bool = False):
    from clients.memory_client import MemoryClient

    token = getattr(args, "public_token", None) if public else getattr(args, "token", None)
    if not token:
        return None
    return MemoryClient(args.base_url, token)


def _cmd_snapshot(args) -> int:
    manifest = create_source_snapshot(args.source, args.out)
    _print({
        "ok": True,
        "batch_id": manifest["batch_id"],
        "snapshot_digest": manifest["snapshot_digest"],
        "counts": manifest["counts"],
        "files": [
            {"source_id": item["source_id"], "role": item["role"], "sha256": item["sha256"]}
            for item in manifest["files"]
        ],
        "duplicates": [
            {"event_id": item["event_id"], "duplicate_count": len(item.get("duplicate_locations", []))}
            for item in manifest["duplicates"]
        ],
    })
    return 0


def _cmd_verify_snapshot(args) -> int:
    report = verify_snapshot(args.snapshot, restore_dir=args.restore_dir)
    _print(report)
    return 0 if report.get("ok") else 1


def _cmd_check_drift(args) -> int:
    report = check_source_drift(args.snapshot, args.source)
    _print(report)
    return 0 if report.get("ok") else 1


def _cmd_plan(args) -> int:
    plan = build_plan(args.snapshot)
    summary = plan_summary(plan)
    if args.out:
        atomic_write_json(pathlib.Path(args.out), summary)
    _print(summary)
    return 0


def _cmd_import(args) -> int:
    client = _client(args)
    if client is None:
        raise MigrationError("invalid_request", "--token is required")
    workdir = args.workdir or str(pathlib.Path(args.snapshot) / "import-work")
    result = import_snapshot(args.snapshot, client, workdir=workdir, max_operations=args.max_operations)
    if args.out:
        atomic_write_json(pathlib.Path(args.out), result)
    _print(result)
    return 0


def _cmd_reconcile(args) -> int:
    owner = _client(args)
    if owner is None:
        raise MigrationError("invalid_request", "--token is required")
    public = _client(args, public=True)
    if public is None:
        raise MigrationError("invalid_request", "--public-token is required")
    if not args.service_db:
        raise MigrationError("invalid_request", "--service-db is required")
    report = reconcile_snapshot(
        args.snapshot,
        owner,
        public_client=public,
        service_db=args.service_db,
        batch_state=args.batch_state,
        as_of=args.as_of,
        time_intent=args.time_intent,
        timezone=args.timezone,
    )
    if args.out:
        atomic_write_json(pathlib.Path(args.out), report)
    _print(report)
    return 0 if report.get("ok") else 2


def _cmd_window_create(args) -> int:
    plan = build_plan(args.snapshot)
    record = window.create_window(
        args.dir, snapshot_dir=args.snapshot, batch_id=plan["batch_id"],
        snapshot_digest=plan["snapshot_digest"], operator=args.operator,
    )
    _print(record)
    return 0


def _parse_window_checks(values: list[str] | None) -> dict[str, bool]:
    checks: dict[str, bool] = {}
    for raw in values or []:
        name, separator, raw_value = raw.partition("=")
        name = name.strip()
        if not separator or not name:
            raise MigrationError("invalid_request", "--check must use NAME=true or NAME=false")
        normalized = raw_value.strip().lower()
        if normalized not in ("true", "false"):
            raise MigrationError("invalid_request", "--check value must be true or false")
        if name in checks:
            raise MigrationError("invalid_request", f"duplicate --check name: {name}")
        checks[name] = normalized == "true"
    return checks


def _load_window_drift(path_value: str | None) -> dict[str, Any] | None:
    if path_value is None:
        return None
    report = read_json(pathlib.Path(path_value), code="invalid_request")
    if not isinstance(report, dict):
        raise MigrationError("invalid_request", "--drift must contain a JSON object")
    return report


def _cmd_window_transition(args) -> int:
    record = window.transition(args.dir, args.target, note=args.note)
    _print(record)
    return 0


def _cmd_window_abort(args) -> int:
    _print(window.pre_open_abort(args.dir, reason=args.reason))
    return 0


def _cmd_window_check_ready(args) -> int:
    verdict = window.check_switch_ready(
        args.dir,
        source_drift=_load_window_drift(args.drift),
        old_writes_stopped=args.old_writes_stopped,
        backup_verified=args.backup_verified,
        recovery_ready=args.recovery_ready,
        clients_ready=args.clients_ready,
        authorization_valid=args.authorization_valid,
        checks=_parse_window_checks(args.check),
    )
    _print(verdict)
    return 0 if verdict.get("ok") else 1


def _cmd_window_record_switch(args) -> int:
    _print(window.record_switch(args.dir, note=args.note))
    return 0


def _cmd_window_close(args) -> int:
    _print(window.close_window(args.dir, args.reason, note=args.note))
    return 0


def _cmd_window_record_incident(args) -> int:
    _print(window.record_incident(args.dir, args.reason, note=args.note))
    return 0


def _cmd_window_record_recovery(args) -> int:
    _print(window.record_recovery(
        args.dir, checks=_parse_window_checks(args.check), note=args.note,
    ))
    return 0


def _cmd_window_failure_decision(args) -> int:
    _print(window.failure_decision(
        phase=args.phase,
        kind=args.kind,
        governance_uncertain=args.governance_uncertain,
        writes_maybe_accepted=args.writes_maybe_accepted,
    ))
    return 0


def _cmd_window_open(args) -> int:
    _print(window.open_writes(args.dir, note=args.note))
    return 0


def _cmd_window_status(args) -> int:
    record = window.get_window(args.dir)
    record["writes_open_now"] = window.writes_are_open(args.dir)
    _print(record)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m migration.baton", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("snapshot", help="freeze legacy BATON sources into a read-only snapshot")
    p.add_argument("--source", required=True)
    p.add_argument("--out", required=True)
    p.set_defaults(func=_cmd_snapshot)

    p = sub.add_parser("verify-snapshot", help="verify snapshot digests and optionally restore copies")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--restore-dir", default=None)
    p.set_defaults(func=_cmd_verify_snapshot)

    p = sub.add_parser("check-drift", help="compare a snapshot with the current legacy source")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--source", required=True)
    p.set_defaults(func=_cmd_check_drift)

    p = sub.add_parser("plan", help="build a text-free migration plan from a snapshot")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--out", default=None)
    p.set_defaults(func=_cmd_plan)

    p = sub.add_parser("import", help="idempotently import a snapshot through Memory API v1")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--workdir", default=None)
    p.add_argument("--max-operations", type=int, default=None)
    p.add_argument("--out", default=None)
    p.set_defaults(func=_cmd_import)

    p = sub.add_parser("reconcile", help="compare snapshot and imported service at one instant")
    p.add_argument("--snapshot", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--public-token", required=True)
    p.add_argument("--service-db", required=True)
    p.add_argument("--batch-state", default=None)
    p.add_argument("--as-of", default=None)
    p.add_argument("--time-intent", choices=["instant", "date"], default="instant")
    p.add_argument("--timezone", default=None)
    p.add_argument("--out", default=None)
    p.set_defaults(func=_cmd_reconcile)

    p = sub.add_parser("window-create", help="create a maintenance window state record")
    p.add_argument("--dir", required=True)
    p.add_argument("--snapshot", required=True)
    p.add_argument("--operator", default="rehearsal")
    p.set_defaults(func=_cmd_window_create)

    p = sub.add_parser(
        "window-transition",
        help="advance a maintenance window state (non-protected states only)",
    )
    p.add_argument("--dir", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_transition)

    p = sub.add_parser("window-abort", help="pre-open abort that restores legacy operation")
    p.add_argument("--dir", required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=_cmd_window_abort)

    p = sub.add_parser(
        "window-check-ready",
        aliases=["window-check-switch-ready"],
        help="record fail-closed switch readiness evidence from a drift report",
    )
    p.add_argument("--dir", required=True)
    p.add_argument("--drift", default=None, help="path to check-drift JSON report")
    p.add_argument("--old-writes-stopped", action="store_true")
    p.add_argument("--backup-verified", action="store_true")
    p.add_argument("--recovery-ready", action="store_true")
    p.add_argument("--clients-ready", action="store_true")
    p.add_argument("--authorization-valid", action="store_true")
    p.add_argument(
        "--check", action="append", default=[],
        help="additional boolean readiness check as NAME=true|false (repeatable)",
    )
    p.set_defaults(func=_cmd_window_check_ready)

    p = sub.add_parser(
        "window-record-switch",
        aliases=["window-switch"],
        help="record the protected transition to switched after readiness is verified",
    )
    p.add_argument("--dir", required=True)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_record_switch)

    p = sub.add_parser("window-open", help="open new writes after the recorded switch")
    p.add_argument("--dir", required=True)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_open)

    p = sub.add_parser(
        "window-close",
        help="close an open window on purpose (terminal; new writes stay closed)",
    )
    p.add_argument("--dir", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_close)

    p = sub.add_parser(
        "window-record-incident",
        aliases=["window-incident"],
        help="record a post-open incident and close the write gate",
    )
    p.add_argument("--dir", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_record_incident)

    p = sub.add_parser(
        "window-record-recovery",
        aliases=["window-recovery"],
        help="record verified recovery checks while keeping the write gate closed",
    )
    p.add_argument("--dir", required=True)
    p.add_argument(
        "--check", action="append", default=[],
        help="recovery check as NAME=true|false (repeatable; all must be true)",
    )
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_window_record_recovery)

    p = sub.add_parser(
        "window-failure-decision",
        help="print the normalized failure boundary decision",
    )
    p.add_argument("--phase", required=True, choices=["before_open", "after_open", "uncertain"])
    p.add_argument("--kind", required=True, choices=["service", "engine", "governance", "window"])
    p.add_argument("--governance-uncertain", action="store_true")
    p.add_argument("--writes-maybe-accepted", action="store_true")
    p.set_defaults(func=_cmd_window_failure_decision)

    p = sub.add_parser("window-status", help="show the maintenance window state")
    p.add_argument("--dir", required=True)
    p.set_defaults(func=_cmd_window_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "fallback":
        return fallback.main(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except MigrationError as exc:
        error = exc.as_dict()
        error["ok"] = False
        print(json.dumps({"ok": False, "error": error}, ensure_ascii=False, sort_keys=True, indent=2))
        return 1
    except Exception as exc:  # client network errors and unexpected failures stay fail-closed
        print(json.dumps({
            "ok": False,
            "error": {"code": "unexpected_error", "message": f"{type(exc).__name__}: {exc}"},
        }, ensure_ascii=False, sort_keys=True, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

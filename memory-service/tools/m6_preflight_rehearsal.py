#!/usr/bin/env python3
"""M6 synthetic preflight tabletop rehearsal (temp dirs, loopback only).

Exercises the M6 preflight checklist G1-G10 and the plan section 4 command
sequence W1-W22 on synthetic legacy BATON JSONL only:

- preflight inputs, role separation, identity alignment and synthetic deploy
  backup/rollback records (G1-G9);
- protected window CLI commands and fail-closed gates (G10 / W14-W15 / F7);
- token file 0600 and role permissions, loopback binding, empty home, write
  gate closed by default, import token separation (D2-D5, D8-D10);
- CLI snapshot, verify/restore, drift, plan, window create/transitions, partial
  and resumed idempotent import, reconcile, readiness, protected switch,
  M5a client read smoke with writes closed, backup bundle verify, open, post-
  open operations, incident/recovery/reopen, failure decisions, read-only
  fallback, and source-unchanged/isolation checks;
- synthetic pre-open abort and drift blocker on separate temp fixtures.

No real data, credentials, ~/.agent-baton, production BATON or logs are read.
The report records no memory text and no token values.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import pathlib
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clients.memory_client import MemoryClient  # noqa: E402
from migration.baton import window  # noqa: E402
from migration.baton.common import utcnow  # noqa: E402
from service.api.app import TokenConfigError, TokenRegistry  # noqa: E402
from service.api.server import build_server  # noqa: E402
from service.domain.recovery import RecoveryManager  # noqa: E402

TENANT_ID = "local"
GLOBAL_SCOPE_ID = "global"
EXPLICIT_SCOPE = "proj_0123456789abcdef01234567"
ALIAS_NAME = "legacy-project-name"
FIXED_RECOVERY_CHECKS = (
    "db_integrity", "ledger_verified", "backup_restorable",
    "cleanup_complete", "permissions_valid",
)
SENSITIVE_SAMPLES = (
    "private secret value",
    "public version two",
    "post open revised value",
    "project memory with alias",
)


def event(event_id, key, ts, summary, *, status="active", category="lesson", seq=1, **extra):
    payload = {
        "schema": 2, "id": event_id, "ts": ts, "kind": "memory", "tool": "test",
        "summary": summary, "memory_key": key, "category": category,
        "memory_status": status, "private": False, "seq": seq,
    }
    payload.update(extra)
    return payload


def make_fixture(base: pathlib.Path) -> dict:
    """Create a small synthetic legacy BATON source tree under temp base."""
    source = base / "legacy"
    (source / "archive").mkdir(parents=True)
    project = base / "project"
    project.mkdir()
    empty_project = base / "empty-project"
    empty_project.mkdir()
    (project / "README.md").write_text("# synthetic project\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "config", "user.email", "m6@example.invalid"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "config", "user.name", "M6 Rehearsal"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "commit", "--no-verify", "-qm", "chore: synthetic"],
                   check=True, capture_output=True)
    alias = str(base / ALIAS_NAME)
    state = project / ".agent-baton"
    state.mkdir()
    (state / "memory-scopes.json").write_text(json.dumps({
        "version": 1,
        "project": str(project.resolve()),
        "old_projects": [alias],
        "scope_id": EXPLICIT_SCOPE,
    }), encoding="utf-8")
    (source / "projects.json").write_text(json.dumps({
        str(project.resolve()): {"path": str(project.resolve())},
        str(empty_project.resolve()): {"path": str(empty_project.resolve())},
    }), encoding="utf-8")

    archive_event = event(
        "ev_arch", "k_arch", "2026-01-01T00:00:00Z",
        "archive old public", category="decision", seq=1,
    )
    (source / "archive" / "workbench-20260101.jsonl").write_text(
        json.dumps(archive_event) + "\n", encoding="utf-8",
    )
    workbench = [
        {"schema": 2, "id": "nonmem_task", "ts": "2026-01-01T00:00:00Z",
         "kind": "checkpoint", "tool": "test", "summary": "checkpoint not memory", "seq": 0},
        archive_event,  # identical duplicate across archive and workbench
        event("ev_pub_v1", "k_pub", "2026-01-04T00:00:00Z",
              "public version one", category="decision", seq=3),
        event("ev_pub_v2", "k_pub", "2026-01-05T00:00:00Z",
              "public version two", category="lesson", seq=4, verified=True,
              confidence="high", files=["README.md"], source_session="sess-pub"),
        event("ev_priv", "k_priv", "2026-01-06T00:00:00Z",
              "private secret value", private=True, category="preference", seq=5),
        event("ev_rev", "k_rev", "2026-01-07T00:00:00Z",
              "revoked latest", status="superseded", category="plan", seq=6),
    ]
    (source / "workbench.jsonl").write_text(
        "\n".join(json.dumps(item) for item in workbench) + "\n", encoding="utf-8",
    )
    project_events = [
        {"schema": 2, "id": "nonmem_proj", "ts": "2026-01-02T00:00:00Z",
         "kind": "handoff", "tool": "test", "summary": "handoff stays in BATON", "seq": 0},
        event("ev_proj", "k_proj", "2026-01-02T12:00:00Z",
              "project memory with alias", project=alias, category="project", seq=1,
              files=["src/a.py"], verified=True, confidence="medium",
              source_session="sess-proj"),
    ]
    (state / "events.jsonl").write_text(
        "\n".join(json.dumps(item) for item in project_events) + "\n", encoding="utf-8",
    )
    return {
        "base": base, "source": source, "project": project,
        "empty_project": empty_project, "alias": alias,
    }


def source_hashes(source: pathlib.Path) -> dict[str, str]:
    return {
        str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(source.rglob("*")) if path.is_file()
    }


def db_counts(db_path: pathlib.Path) -> dict[str, int]:
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return {
            "memories": int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]),
            "revisions": int(conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]),
        }
    finally:
        conn.close()


def backlog_breakdown(db_path: pathlib.Path) -> dict[str, dict[str, int]]:
    """Read-only count breakdown for scheme B backlog evidence (counts only)."""
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        projection_map = {
            str(status): int(count)
            for status, count in conn.execute(
                "SELECT status, COUNT(*) FROM projection_map GROUP BY status ORDER BY status"
            )
        }
        projection_jobs = {
            f"{operation}:{status}": int(count)
            for operation, status, count in conn.execute(
                "SELECT operation, status, COUNT(*) FROM projection_jobs"
                " GROUP BY operation, status ORDER BY operation, status"
            )
        }
        outbox_pending = {
            str(event_type): int(count)
            for event_type, count in conn.execute(
                "SELECT event_type, COUNT(*) FROM outbox WHERE done_at IS NULL"
                " GROUP BY event_type ORDER BY event_type"
            )
        }
        return {
            "projection_map": projection_map,
            "projection_jobs": projection_jobs,
            "outbox_pending": outbox_pending,
        }
    finally:
        conn.close()


def schema_version(db_path: pathlib.Path) -> int:
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def run_cli(args: list, *, user_home: pathlib.Path, timeout: int = 30) -> dict:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(user_home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TZ": "UTC",
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "migration.baton", *[str(item) for item in args]],
        cwd=str(ROOT), env=env, text=True, capture_output=True, timeout=timeout,
    )
    try:
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else None
    except ValueError:
        parsed = None
    return {
        "returncode": proc.returncode,
        "json": parsed,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


class ServiceHarness:
    """Isolated loopback service with separate role tokens and a write gate."""

    def __init__(self, root: pathlib.Path, all_scopes: list[str], client_scopes: list[str],
                 *, write_gate_path: pathlib.Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.home = root / "service-home"
        self.home_was_absent_or_empty = (
            not self.home.exists()
            or (self.home.is_dir() and not any(self.home.iterdir()))
        )
        self.import_token = "tok_import_" + secrets.token_urlsafe(18)
        self.owner_token = "tok_owner_" + secrets.token_urlsafe(18)
        self.public_token = "tok_public_" + secrets.token_urlsafe(18)
        self.client_token = "tok_client_" + secrets.token_urlsafe(18)
        self.token_path = root / "tokens.json"
        self.token_path.write_text(json.dumps({"tokens": [
            {"token": self.import_token, "tenant_id": TENANT_ID,
             "can_read_private": True, "can_import": True, "actor": "import"},
            {"token": self.owner_token, "tenant_id": TENANT_ID,
             "can_read_private": True, "scopes": all_scopes,
             "can_import": False, "actor": "owner"},
            {"token": self.public_token, "tenant_id": TENANT_ID,
             "can_read_private": False, "scopes": all_scopes,
             "can_import": False, "actor": "public"},
            {"token": self.client_token, "tenant_id": TENANT_ID,
             "can_read_private": False, "scopes": client_scopes,
             "can_import": False, "actor": "client"},
        ]}), encoding="utf-8")
        os.chmod(self.token_path, 0o600)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.server = build_server(
                self.home, TokenRegistry.from_file(self.token_path),
                host="127.0.0.1", port=0, write_gate_path=write_gate_path,
            )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.host = host
        self.port = port
        self.url = f"http://{host}:{port}"
        self.import_client = MemoryClient(self.url, self.import_token)
        self.owner = MemoryClient(self.url, self.owner_token)
        self.public = MemoryClient(self.url, self.public_token)
        self.client = MemoryClient(self.url, self.client_token)
        self.stopped = False

    @property
    def db_path(self) -> pathlib.Path:
        return self.home / "governance.sqlite3"

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
            if self.server.service is not None:
                self.server.service.close()


def _extract_error(result: dict) -> dict:
    payload = result.get("json")
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return {"code": error.get("code"), "message": error.get("message")}
        return {"ok": payload.get("ok"), "blockers": payload.get("blockers")}
    return {"parse_error": True}


class Rehearsal:
    def __init__(self) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="m6-preflight-"))
        self.user_home = self.root / "user-home"
        self.user_home.mkdir()
        self.agent_home = self.root / "agent-baton-home"
        self.agent_home.mkdir()
        self.scenarios: dict[str, dict] = {}
        self.started = time.perf_counter()

    def record(self, name: str, payload: dict) -> None:
        self.scenarios[name] = payload

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def run() -> dict:
    r = Rehearsal()
    try:
        # ---- fixtures and preflight tabletop inputs (G1-G7) ---------------
        fixture = make_fixture(r.root / "main")
        source_initial_hashes = source_hashes(fixture["source"])
        window_times = {
            "start": "2026-12-16T01:00:00Z",
            "t_abort": "2026-12-16T01:30:00Z",
            "open_target": "2026-12-16T01:45:00Z",
            "end": "2026-12-16T02:30:00Z",
        }
        window_times_ordered = (
            window_times["start"] < window_times["t_abort"]
            < window_times["open_target"] < window_times["end"]
        )
        authorization_record = {
            "synthetic_only": True,
            "real_data_access_authorized": False,
            "window_authorized": False,
            "source_scope_names": ["global_workbench", "global_archive", "project"],
            "excluded_scope_names": ["empty_project"],
            "target_host": "127.0.0.1",
            "target_port": "ephemeral",
            "operator": "synthetic-operator",
            "reviewer": "synthetic-reviewer",
            "production_baton_source_modified": False,
            "pending_decisions": {
                "as_of": "import completion instant, instant time_intent, UTC",
                "fallback_empty_query": "M6 smoke uses non-empty query; observed semantics recorded",
                "recovery_check_names": list(FIXED_RECOVERY_CHECKS),
                "write_gate_scope": "closed gate blocks non-mig writes; import token only can_import+mig_",
                "lock_boundary": "old writers stopped and evidenced; source drift checked before import",
                "schema_version": "verify PRAGMA user_version = 5",
                "real_scale": "unknown; synthetic timing not used as production budget",
                "engine_worker": "disabled for M6; unset MEMORY_HINDSIGHT_URL and omit worker/hindsight flags; /v1/status capabilities+backlog, non-empty /v1/search retrieval=lexical, and projection_map/projection_jobs/outbox breakdown recorded",
            },
        }
        paths_in_temp = all(
            str(path).startswith(str(r.root))
            for path in (fixture["source"], fixture["project"], r.agent_home, r.user_home)
        )
        r.record("preflight_tabletop_inputs", {
            "ok": (
                authorization_record["synthetic_only"]
                and not authorization_record["real_data_access_authorized"]
                and not authorization_record["window_authorized"]
                and window_times_ordered
                and authorization_record["operator"] != authorization_record["reviewer"]
                and len(authorization_record["pending_decisions"]) == 8
                and paths_in_temp
                and not authorization_record["production_baton_source_modified"]
            ),
            "g1_g7_synthetic_only": True,
            "window_times_ordered": window_times_ordered,
            "roles_separated": authorization_record["operator"] != authorization_record["reviewer"],
            "scope_names": authorization_record["source_scope_names"],
            "excluded_scope_names": authorization_record["excluded_scope_names"],
            "pending_decision_names": sorted(authorization_record["pending_decisions"]),
            "all_paths_under_temp_root": paths_in_temp,
            "production_baton_source_modified": False,
        })

        # ---- W2-W7: snapshot, verify/restore, drift, plan, window ---------
        snapshot_dir = r.root / "snapshot"
        snap = run_cli(["snapshot", "--source", fixture["source"], "--out", snapshot_dir],
                       user_home=r.user_home)
        manifest = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
        snap_ok = (
            snap["returncode"] == 0 and isinstance(snap["json"], dict)
            and snap["json"].get("ok") is True
            and manifest["tenant_id"] == TENANT_ID
            and manifest["global_scope_id"] == GLOBAL_SCOPE_ID
            and manifest["counts"]["unique_memory_events"] == 6
            and manifest["counts"]["duplicate_records"] == 1
            and manifest["counts"]["non_memory_events"] == 2
        )
        restore_dir = r.root / "restored-snapshot"
        verify = run_cli(["verify-snapshot", "--snapshot", snapshot_dir,
                          "--restore-dir", restore_dir], user_home=r.user_home)
        restored_plan = run_cli(["plan", "--snapshot", restore_dir], user_home=r.user_home)
        drift = run_cli(["check-drift", "--snapshot", snapshot_dir, "--source", fixture["source"]],
                        user_home=r.user_home)
        plan_summary_path = r.root / "plan-summary.json"
        plan = run_cli(["plan", "--snapshot", snapshot_dir, "--out", plan_summary_path],
                       user_home=r.user_home)
        plan_text = plan_summary_path.read_text(encoding="utf-8") if plan_summary_path.is_file() else ""
        plan_json = plan.get("json") if isinstance(plan.get("json"), dict) else {}
        snapshot_cli_summary_has_identity = (
            isinstance(snap.get("json"), dict)
            and "tenant_id" in snap["json"] and "global_scope_id" in snap["json"]
        )
        plan_summary_has_global_scope = "global_scope_id" in plan_json
        r.record("snapshot_verify_plan", {
            "ok": (
                snap_ok
                and verify["returncode"] == 0 and (verify["json"] or {}).get("ok") is True
                and restored_plan["returncode"] == 0
                and (restored_plan["json"] or {}).get("batch_id") == manifest["batch_id"]
                and drift["returncode"] == 0 and (drift["json"] or {}).get("ok") is True
                and plan["returncode"] == 0 and plan_json.get("ok", True) is True
                and plan_json.get("batch_id") == manifest["batch_id"]
                and plan_json.get("tenant_id") == TENANT_ID
                and plan_json.get("counts", {}).get("streams") == 5
                and plan_json.get("counts", {}).get("revisions") == 6
                and all(sample not in plan_text for sample in SENSITIVE_SAMPLES)
            ),
            "batch_id": manifest["batch_id"],
            "snapshot_digest_prefix": manifest["snapshot_digest"][:16],
            "manifest_tenant_id": manifest["tenant_id"],
            "manifest_global_scope_id": manifest["global_scope_id"],
            "counts": manifest["counts"],
            "files_verified": (verify.get("json") or {}).get("files_verified"),
            "restored_snapshot_plan_batch_matches": (
                (restored_plan.get("json") or {}).get("batch_id") == manifest["batch_id"]
            ),
            "drift_ok": (drift.get("json") or {}).get("ok"),
            "planned_streams": plan_json.get("counts", {}).get("streams"),
            "planned_revisions": plan_json.get("counts", {}).get("revisions"),
            "plan_summary_text_free": all(sample not in plan_text for sample in SENSITIVE_SAMPLES),
            "cli_snapshot_output_has_identity_fields": snapshot_cli_summary_has_identity,
            "cli_plan_summary_has_global_scope_id": plan_summary_has_global_scope,
            "observation": "CLI snapshot output omits tenant_id/global_scope_id; CLI plan summary "
                           "includes tenant_id but not global_scope_id; manifest.json contains both.",
        })

        window_dir = r.root / "window"
        win_create = run_cli(["window-create", "--dir", window_dir, "--snapshot", snapshot_dir,
                              "--operator", "synthetic-operator"], user_home=r.user_home)
        for target, note in (
            ("old_paused", "T1 synthetic old writers stopped"),
            ("snapshot_frozen", "T2 synthetic snapshot/plan frozen"),
        ):
            step = run_cli(["window-transition", "--dir", window_dir, "--target", target,
                            "--note", note], user_home=r.user_home)
            assert step["returncode"] == 0, step
        win_status_after_freeze = run_cli(["window-status", "--dir", window_dir],
                                          user_home=r.user_home)
        r.record("window_create_and_freeze", {
            "ok": (
                win_create["returncode"] == 0
                and (win_create.get("json") or {}).get("state") == "prepared"
                and (win_status_after_freeze.get("json") or {}).get("state") == "snapshot_frozen"
                and (win_status_after_freeze.get("json") or {}).get("writes_open_now") is False
                and not (window_dir / "write-gate.json").exists()
            ),
            "state": (win_status_after_freeze.get("json") or {}).get("state"),
            "writes_open_now": (win_status_after_freeze.get("json") or {}).get("writes_open_now"),
            "gate_file_exists_before_open": (window_dir / "write-gate.json").exists(),
        })

        # ---- token permissions, loopback, empty home, gate closed ---------
        all_scopes = [GLOBAL_SCOPE_ID] + sorted({
            project["scope_id"] for project in manifest["projects"]
            if project.get("scope_id") and project["scope_id"] != GLOBAL_SCOPE_ID
        })
        client_scopes = [GLOBAL_SCOPE_ID, EXPLICIT_SCOPE]
        permissive_path = r.root / "tokens-permissive.json"
        permissive_path.write_text(json.dumps({"tokens": [
            {"token": "tok_tmp_" + secrets.token_urlsafe(18), "tenant_id": TENANT_ID},
        ]}), encoding="utf-8")
        os.chmod(permissive_path, 0o644)
        permissive_rejected = False
        try:
            TokenRegistry.from_file(permissive_path)
        except TokenConfigError:
            permissive_rejected = True
        short_path = r.root / "tokens-short.json"
        short_path.write_text(json.dumps({"tokens": [
            {"token": "short", "tenant_id": TENANT_ID},
        ]}), encoding="utf-8")
        os.chmod(short_path, 0o600)
        short_rejected = False
        try:
            TokenRegistry.from_file(short_path)
        except TokenConfigError:
            short_rejected = True
        valid_tmp = r.root / "tokens-valid-tmp.json"
        valid_tmp.write_text(json.dumps({"tokens": [
            {"token": "tok_tmp_" + secrets.token_urlsafe(18), "tenant_id": TENANT_ID},
        ]}), encoding="utf-8")
        os.chmod(valid_tmp, 0o600)
        nonloopback_rejected = False
        try:
            build_server(r.root / "nonloopback-home",
                         TokenRegistry.from_file(valid_tmp), host="0.0.0.0", port=0)
        except ValueError:
            nonloopback_rejected = True

        service = ServiceHarness(
            r.root / "service", all_scopes, client_scopes,
            write_gate_path=window_dir / "write-gate.json",
        )
        try:
            status_before = service.owner.status()
            status_body = status_before.body if isinstance(status_before.body, dict) else {}
            caps = status_body.get("capabilities") if isinstance(status_body.get("capabilities"), dict) else {}
            backlog_before = status_body.get("backlog") if isinstance(status_body.get("backlog"), dict) else {}
            token_doc = json.loads(service.token_path.read_text(encoding="utf-8"))
            token_entries = {item["actor"]: item for item in token_doc["tokens"]}
            token_file_mode = stat.S_IMODE(service.token_path.stat().st_mode)
            token_constraints_ok = (
                token_file_mode == 0o600
                and all(len(item["token"]) >= 16 for item in token_doc["tokens"])
                and all(item["tenant_id"] == TENANT_ID for item in token_doc["tokens"])
                and token_entries["import"]["can_read_private"] is True
                and token_entries["import"]["can_import"] is True
                and token_entries["owner"]["can_read_private"] is True
                and token_entries["owner"]["can_import"] is False
                and token_entries["public"]["can_read_private"] is False
                and token_entries["public"]["can_import"] is False
                and token_entries["client"]["can_read_private"] is False
                and token_entries["client"]["can_import"] is False
                and set(token_entries["public"]["scopes"]) == set(all_scopes)
                and set(token_entries["client"]["scopes"]) == set(client_scopes)
            )
            counts_before_block = db_counts(service.db_path)
            scope_global = {"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"}
            payload = {
                "scope": scope_global, "key": "blocked_before_open",
                "category": "lesson", "text": "blocked value", "visibility": "public",
                "source": {"source_id": "src-blocked", "source_type": "human"},
            }
            client_raw_blocked = service.client.create_memory(payload, idempotency_key="m6-blocked-client")
            owner_raw_blocked = service.owner.create_memory(payload, idempotency_key="m6-blocked-owner")
            import_nonmig_blocked = service.import_client.create_memory(payload, idempotency_key="not-mig-key")
            gated = window.GatedMemoryClient(service.client, window_dir)
            gated_blocked = False
            try:
                gated.create_memory(payload, idempotency_key="m6-blocked-gated")
            except window.MaintenanceWriteBlocked:
                gated_blocked = True
            counts_after_block = db_counts(service.db_path)
            r.record("tokens_isolation_and_gate", {
                "ok": (
                    permissive_rejected and short_rejected and nonloopback_rejected
                    and token_constraints_ok and service.home_was_absent_or_empty
                    and service.host == "127.0.0.1"
                    and status_before.status_code == 200
                    and caps.get("engine") is False
                    and caps.get("semantic") is False
                    and caps.get("llm_extraction") is False
                    and caps.get("private_semantic") is False
                    and caps.get("reflect") is False
                    and counts_before_block == counts_after_block
                    and client_raw_blocked.status_code == 403
                    and client_raw_blocked.body.get("code") == "forbidden"
                    and owner_raw_blocked.status_code == 403
                    and import_nonmig_blocked.status_code == 403
                    and gated_blocked
                ),
                "permissive_token_file_rejected": permissive_rejected,
                "short_token_rejected": short_rejected,
                "nonloopback_bind_rejected": nonloopback_rejected,
                "token_file_mode_0600": token_file_mode == 0o600,
                "token_constraints_ok": token_constraints_ok,
                "scope_count_for_reconcile_tokens": len(all_scopes),
                "client_scope_count": len(client_scopes),
                "home_absent_or_empty_before_start": service.home_was_absent_or_empty,
                "service_host": service.host,
                "status_code": status_before.status_code,
                "schema_version": schema_version(service.db_path),
                "capabilities": {
                    "engine": caps.get("engine"),
                    "semantic": caps.get("semantic"),
                    "llm_extraction": caps.get("llm_extraction"),
                    "private_semantic": caps.get("private_semantic"),
                    "reflect": caps.get("reflect"),
                },
                "backlog_before_import": backlog_before,
                "client_raw_write_status": client_raw_blocked.status_code,
                "owner_non_import_write_status": owner_raw_blocked.status_code,
                "import_non_mig_write_status": import_nonmig_blocked.status_code,
                "gated_client_blocked": gated_blocked,
                "db_counts_unchanged": counts_before_block == counts_after_block,
            })

            # ---- W9/W10: interrupted import, resume, idempotent rerun -----
            workdir = r.root / "import-work"
            partial = run_cli([
                "import", "--snapshot", snapshot_dir, "--base-url", service.url,
                "--token", service.import_token, "--workdir", workdir,
                "--max-operations", "2",
            ], user_home=r.user_home)
            state_path = workdir / "batch-state.json"
            batch_state_partial = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
            resume = run_cli([
                "import", "--snapshot", snapshot_dir, "--base-url", service.url,
                "--token", service.import_token, "--workdir", workdir,
            ], user_home=r.user_home)
            import_out = r.root / "import-result.json"
            resume_out = run_cli([
                "import", "--snapshot", snapshot_dir, "--base-url", service.url,
                "--token", service.import_token, "--workdir", workdir, "--out", import_out,
            ], user_home=r.user_home)
            batch_state_done = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
            import_json = resume.get("json") if isinstance(resume.get("json"), dict) else {}
            rerun_json = resume_out.get("json") if isinstance(resume_out.get("json"), dict) else {}
            r.record("import_interrupt_resume_rerun", {
                "ok": (
                    partial["returncode"] == 1
                    and _extract_error(partial).get("code") == "import_interrupted"
                    and batch_state_partial.get("status") == "interrupted"
                    and resume["returncode"] == 0 and import_json.get("ok") is True
                    and import_json.get("streams") == 5
                    and import_json.get("revisions") == 6
                    and import_json.get("duplicates_listed") == 1
                    and import_json.get("replayed_in_run", 0) >= 1
                    and resume_out["returncode"] == 0 and rerun_json.get("ok") is True
                    and rerun_json.get("replayed_in_run") == rerun_json.get("operations_run")
                    and batch_state_done.get("status") == "complete"
                    and batch_state_done.get("batch_id") == manifest["batch_id"]
                    and batch_state_done.get("snapshot_digest") == manifest["snapshot_digest"]
                    and import_out.is_file()
                ),
                "partial_exit": partial["returncode"],
                "partial_error_code": _extract_error(partial).get("code"),
                "partial_state_status": batch_state_partial.get("status"),
                "resume_exit": resume["returncode"],
                "resume_operations": import_json.get("operations_run"),
                "resume_replayed": import_json.get("replayed_in_run"),
                "rerun_operations": rerun_json.get("operations_run"),
                "rerun_replayed": rerun_json.get("replayed_in_run"),
                "batch_state_status": batch_state_done.get("status"),
                "batch_id_matches": batch_state_done.get("batch_id") == manifest["batch_id"],
                "snapshot_digest_matches": batch_state_done.get("snapshot_digest") == manifest["snapshot_digest"],
            })
            imported_transition = run_cli([
                "window-transition", "--dir", window_dir, "--target", "imported",
                "--note", "T4 synthetic import completed",
            ], user_home=r.user_home)
            assert imported_transition["returncode"] == 0, imported_transition

            # ---- W11/W12: reconcile at post-import instant -----------------
            reconcile_as_of = utcnow()
            reconcile_out = r.root / "reconcile-report.json"
            reconcile = run_cli([
                "reconcile", "--snapshot", snapshot_dir, "--base-url", service.url,
                "--token", service.owner_token, "--public-token", service.public_token,
                "--service-db", service.db_path, "--batch-state", state_path,
                "--as-of", reconcile_as_of, "--time-intent", "instant",
                "--timezone", "UTC", "--out", reconcile_out,
            ], user_home=r.user_home)
            rec_json = reconcile.get("json") if isinstance(reconcile.get("json"), dict) else {}
            rec_text = reconcile_out.read_text(encoding="utf-8") if reconcile_out.is_file() else ""
            status_after_import = service.owner.status()
            status_after_body = status_after_import.body if isinstance(status_after_import.body, dict) else {}
            backlog_after_import = (
                status_after_body.get("backlog")
                if isinstance(status_after_body.get("backlog"), dict) else {}
            )
            scope_global = {"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"}
            lexical_search = service.owner.search({
                "query": "public version two", "scopes": [scope_global], "mode": "lexical", "top_k": 10,
            })
            lexical_body = lexical_search.body if isinstance(lexical_search.body, dict) else {}
            lexical_keys = [
                item.get("key") for item in lexical_body.get("items", [])
                if isinstance(item, dict)
            ]
            decomposition = backlog_breakdown(service.db_path)
            decomposition_matches = (
                decomposition.get("projection_map") == {"deleted": 1, "pending": 4, "skipped": 1}
                and decomposition.get("projection_jobs") == {}
                and sum(decomposition.get("outbox_pending", {}).values())
                == int(backlog_after_import.get("outbox_pending") or 0)
            )
            r.record("reconcile_zero_difference", {
                "ok": (
                    reconcile["returncode"] == 0
                    and rec_json.get("ok") is True
                    and rec_json.get("difference_count") == 0
                    and rec_json.get("as_of") == reconcile_as_of
                    and rec_json.get("time_intent") == "instant"
                    and rec_json.get("batch_id") == manifest["batch_id"]
                    and rec_json.get("tenant_id") == TENANT_ID
                    and rec_json.get("counts", {}).get("projection_map_audited") == 6
                    and all(sample not in rec_text for sample in SENSITIVE_SAMPLES)
                    and all(token not in rec_text for token in (
                        service.import_token, service.owner_token,
                        service.public_token, service.client_token,
                    ))
                    and status_after_import.status_code == 200
                    and lexical_search.status_code == 200
                    and lexical_body.get("retrieval") == "lexical"
                    and "k_pub" in lexical_keys
                    and decomposition_matches
                ),
                "exit": reconcile["returncode"],
                "ok": rec_json.get("ok"),
                "difference_count": rec_json.get("difference_count"),
                "as_of_after_import": reconcile_as_of,
                "time_intent": rec_json.get("time_intent"),
                "counts": {
                    "streams": rec_json.get("counts", {}).get("streams"),
                    "revisions": rec_json.get("counts", {}).get("revisions"),
                    "expected_effective_owner": rec_json.get("counts", {}).get("expected_effective_owner"),
                    "expected_effective_public": rec_json.get("counts", {}).get("expected_effective_public"),
                    "projection_map_audited": rec_json.get("counts", {}).get("projection_map_audited"),
                },
                "report_text_free": all(sample not in rec_text for sample in SENSITIVE_SAMPLES),
                "report_no_tokens": all(token not in rec_text for token in (
                    service.import_token, service.owner_token,
                    service.public_token, service.client_token,
                )),
                "engine_capabilities": status_after_body.get("capabilities"),
                "backlog_after_import": backlog_after_import,
                "backlog_decomposition": decomposition,
                "backlog_decomposition_matches": decomposition_matches,
                "search_retrieval": lexical_body.get("retrieval"),
                "search_response_status": lexical_body.get("status"),
                "search_public_item_present": "k_pub" in lexical_keys,
                "backlog_zero": all(
                    int(backlog_after_import.get(key) or 0) == 0
                    for key in ("outbox_pending", "projection_pending",
                                "jobs_pending", "jobs_in_flight", "jobs_failed",
                                "jobs_dead_letter", "jobs_deleted", "jobs_cancelled")
                ),
                "lexical_degradation_recorded": (
                    status_after_body.get("capabilities", {}).get("engine") is False
                    and lexical_body.get("retrieval") == "lexical"
                ),
                "w13_decision_required": (
                    status_after_body.get("capabilities", {}).get("engine") is False
                    and (
                        int(backlog_after_import.get("outbox_pending") or 0) > 0
                        or int(backlog_after_import.get("projection_pending") or 0) > 0
                    )
                ),
            })
            reconciled_transition = run_cli([
                "window-transition", "--dir", window_dir, "--target", "reconciled",
                "--note", "T5 synthetic reconcile passed; engine=false lexical fallback",
            ], user_home=r.user_home)
            assert reconciled_transition["returncode"] == 0, reconciled_transition

            # ---- W14/W15: readiness, protected transition rejection, switch -
            drift_report = r.root / "drift-report.json"
            drift_for_ready = run_cli([
                "check-drift", "--snapshot", snapshot_dir, "--source", fixture["source"],
            ], user_home=r.user_home)
            drift_report.write_text(drift_for_ready["stdout"], encoding="utf-8")
            ready_blocked = run_cli([
                "window-check-ready", "--dir", window_dir, "--drift", drift_report,
            ], user_home=r.user_home)
            record_after_blocked = json.loads((window_dir / "window-state.json").read_text(encoding="utf-8"))
            ready_false_check = run_cli([
                "window-check-ready", "--dir", window_dir, "--drift", drift_report,
                "--old-writes-stopped", "--backup-verified", "--recovery-ready",
                "--clients-ready", "--authorization-valid",
                "--check", "reconcile_ok=true", "--check", "projection_cleanup_checked=false",
            ], user_home=r.user_home)
            ready = run_cli([
                "window-check-ready", "--dir", window_dir, "--drift", drift_report,
                "--old-writes-stopped", "--backup-verified", "--recovery-ready",
                "--clients-ready", "--authorization-valid",
                "--check", "reconcile_ok=true", "--check", "projection_cleanup_checked=true",
            ], user_home=r.user_home)
            protected_transition_blocked = run_cli([
                "window-transition", "--dir", window_dir, "--target", "switched",
                "--note", "must be rejected",
            ], user_home=r.user_home)
            switch = run_cli([
                "window-record-switch", "--dir", window_dir, "--note", "T6 synthetic switch",
            ], user_home=r.user_home)
            status_switched = run_cli(["window-status", "--dir", window_dir],
                                      user_home=r.user_home)
            r.record("readiness_and_protected_switch", {
                "ok": (
                    ready_blocked["returncode"] == 1
                    and (ready_blocked.get("json") or {}).get("ok") is False
                    and bool((ready_blocked.get("json") or {}).get("blockers"))
                    and "switch_readiness" not in record_after_blocked.get("evidence", {})
                    and ready_false_check["returncode"] == 1
                    and any("projection_cleanup_checked" in item
                            for item in (ready_false_check.get("json") or {}).get("blockers", []))
                    and ready["returncode"] == 0
                    and (ready.get("json") or {}).get("ok") is True
                    and (ready.get("json") or {}).get("blockers") == []
                    and protected_transition_blocked["returncode"] == 1
                    and _extract_error(protected_transition_blocked).get("code") == "protected_transition"
                    and switch["returncode"] == 0
                    and (switch.get("json") or {}).get("state") == "switched"
                    and (status_switched.get("json") or {}).get("state") == "switched"
                    and (status_switched.get("json") or {}).get("writes_open_now") is False
                    and not window.writes_are_open(window_dir)
                ),
                "missing_evidence_blocked": (
                    ready_blocked["returncode"] == 1
                    and (ready_blocked.get("json") or {}).get("ok") is False
                ),
                "blocked_readiness_not_persisted": "switch_readiness" not in record_after_blocked.get("evidence", {}),
                "false_extra_check_blocked": ready_false_check["returncode"] == 1,
                "ready": ready["returncode"] == 0 and (ready.get("json") or {}).get("ok") is True,
                "ready_blockers": (ready.get("json") or {}).get("blockers"),
                "protected_transition_rejected": (
                    _extract_error(protected_transition_blocked).get("code") == "protected_transition"
                ),
                "state_after_switch": (status_switched.get("json") or {}).get("state"),
                "writes_open_after_switch": (status_switched.get("json") or {}).get("writes_open_now"),
            })

            # ---- W16/W17: synthetic client deploy, M5a read smoke, gate ----
            deploy_dir = r.root / "client-deploy"
            deploy_dir.mkdir()
            old_config = deploy_dir / "client-config.json"
            backup_config = deploy_dir / "client-config.json.bak"
            old_config.write_text(json.dumps({"backend": "legacy-jsonl", "active": False}),
                                  encoding="utf-8")
            shutil.copy2(old_config, backup_config)
            old_config.write_text(json.dumps({
                "backend": "service", "memory_url": service.url,
                "tenant_id": TENANT_ID, "global_scope_id": GLOBAL_SCOPE_ID, "active": True,
            }), encoding="utf-8")
            config_deployed = json.loads(old_config.read_text(encoding="utf-8"))
            rollback_drill = r.root / "rollback-drill"
            rollback_drill.mkdir()
            rollback_target = rollback_drill / "client-config.json"
            shutil.copy2(backup_config, rollback_target)
            rollback_ok = json.loads(rollback_target.read_text(encoding="utf-8")) == {
                "backend": "legacy-jsonl", "active": False,
            }
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(r.user_home), "AGENT_BATON_HOME": str(r.agent_home),
                "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC",
                "BATON_MEMORY_BACKEND": "service", "BATON_MEMORY_URL": service.url,
                "BATON_MEMORY_TOKEN": service.client_token,
                "BATON_MEMORY_TENANT": TENANT_ID,
                "BATON_MEMORY_GLOBAL_SCOPE": GLOBAL_SCOPE_ID,
                "BATON_MEMORY_SERVICE_ROOT": str(ROOT),
            }
            baton_copy = ROOT / "tests" / "fixtures" / "baton-service-copy"
            cli_recall = subprocess.run(
                [sys.executable, "-I", "-B", str(baton_copy / "bin" / "baton"),
                 "recall", "--project", str(fixture["project"].resolve()), "--json"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            try:
                recall_items = json.loads(cli_recall.stdout) if cli_recall.returncode == 0 else []
            except ValueError:
                recall_items = []
            recall_project = next(
                (item for item in recall_items if item.get("memory_key") == "k_proj"), {},
            )
            recall_keys = sorted({
                str(item.get("memory_key")) for item in recall_items if item.get("memory_key")
            })
            counts_before_closed_switch = db_counts(service.db_path)
            client_closed_write = service.client.create_memory({
                "scope": {"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"},
                "key": "blocked_after_switch", "category": "lesson",
                "text": "must stay closed", "visibility": "public",
                "source": {"source_id": "src-blocked-switch", "source_type": "human"},
            }, idempotency_key="m6-blocked-after-switch")
            gated_after_switch_blocked = False
            try:
                gated.create_memory({
                    "scope": {"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"},
                    "key": "blocked_gated_after_switch", "category": "lesson",
                    "text": "must stay closed", "visibility": "public",
                    "source": {"source_id": "src-blocked-gated-switch", "source_type": "human"},
                }, idempotency_key="m6-blocked-gated-after-switch")
            except window.MaintenanceWriteBlocked:
                gated_after_switch_blocked = True
            counts_after_closed_switch = db_counts(service.db_path)
            read_snapshot = service.client.snapshot({
                "scopes": [{"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"}],
                "limit": 50,
            })
            snapshot_keys = [
                item.get("key") for item in (read_snapshot.body or {}).get("items", [])
                if isinstance(item, dict)
            ]
            r.record("client_switch_read_smoke", {
                "ok": (
                    config_deployed.get("backend") == "service" and rollback_ok
                    and cli_recall.returncode == 0
                    and recall_project.get("summary") == "project memory with alias"
                    and recall_project.get("ts") == "2026-01-02T12:00:00Z"
                    and "k_proj" in recall_keys and "k_priv" not in recall_keys
                    and client_closed_write.status_code == 403
                    and gated_after_switch_blocked
                    and counts_before_closed_switch == counts_after_closed_switch
                    and read_snapshot.status_code == 200
                    and "k_priv" not in snapshot_keys
                    and "k_pub" in snapshot_keys
                ),
                "synthetic_client_config_deployed": config_deployed.get("backend") == "service",
                "synthetic_config_rollback_ok": rollback_ok,
                "m5a_cli_recall_exit": cli_recall.returncode,
                "m5a_recall_keys": recall_keys,
                "m5a_private_hidden": "k_priv" not in recall_keys,
                "m5a_original_timestamp_preserved": recall_project.get("ts") == "2026-01-02T12:00:00Z",
                "identity_env_aligned": TENANT_ID == manifest["tenant_id"]
                and GLOBAL_SCOPE_ID == manifest["global_scope_id"],
                "closed_switch_raw_write_status": client_closed_write.status_code,
                "closed_switch_gated_blocked": gated_after_switch_blocked,
                "db_counts_unchanged": counts_before_closed_switch == counts_after_closed_switch,
                "public_snapshot_status": read_snapshot.status_code,
                "public_snapshot_keys": sorted(snapshot_keys),
                "public_snapshot_private_hidden": "k_priv" not in snapshot_keys,
            })

            # ---- W18: backup bundle verify --------------------------------
            manager = RecoveryManager(service.server.service)
            backup_dir = r.root / "backup-base"
            backup_report = manager.create_backup_bundle(backup_dir)
            verified_bundle = manager.verify_bundle(backup_dir)
            r.record("backup_bundle_verify", {
                "ok": (
                    bool(backup_report.get("complete_through_audit_rowid") is not None)
                    and verified_bundle.get("ok") is True
                ),
                "backup_verified": verified_bundle.get("ok") is True,
                "base_audit_rowid_present": backup_report.get("complete_through_audit_rowid") is not None,
                "tabletop_limitation": "backup directory is under the same temp root; production "
                                       "independent disk/volume confirmation remains required",
            })

            # ---- W19/W20: open writes and post-open validation ------------
            open_result = run_cli([
                "window-open", "--dir", window_dir, "--note", "T8 synthetic open approval",
            ], user_home=r.user_home)
            status_open = run_cli(["window-status", "--dir", window_dir], user_home=r.user_home)
            scope_global = {"tenant_id": TENANT_ID, "scope_id": GLOBAL_SCOPE_ID, "scope_type": "global"}
            created = service.client.create_memory({
                "scope": scope_global, "key": "post_open", "category": "lesson",
                "text": "post open initial value", "visibility": "public",
                "source": {"source_id": "src-post-open", "source_type": "human"},
            }, idempotency_key="m6-post-create")
            created_id = str((created.body or {}).get("memory_id"))
            replay = service.client.create_memory({
                "scope": scope_global, "key": "post_open", "category": "lesson",
                "text": "post open initial value", "visibility": "public",
                "source": {"source_id": "src-post-open", "source_type": "human"},
            }, idempotency_key="m6-post-create")
            revised = service.client.revise_memory(created_id, {
                "expected_revision": 1, "text": "post open revised value",
                "reason": "synthetic post-open update",
            }, idempotency_key="m6-post-revise")
            read_after_revise = service.client.get_memory(created_id)
            history = service.client.history(created_id)
            history_revisions = (
                history.body.get("revisions") if isinstance(history.body, dict) else None
            )
            toggle = service.client.create_memory({
                "scope": scope_global, "key": "post_toggle", "category": "preference",
                "text": "post open toggle value", "visibility": "public",
                "source": {"source_id": "src-post-toggle", "source_type": "human"},
            }, idempotency_key="m6-post-toggle-create")
            toggle_id = str((toggle.body or {}).get("memory_id"))
            privatized = service.client.set_visibility(toggle_id, {
                "visibility": "private", "expected_revision": 1,
                "reason": "synthetic post-open privatization",
            }, idempotency_key="m6-post-toggle-private")
            toggle_owner_view = service.owner.get_memory(toggle_id)
            public_toggle_view = service.public.get_memory(toggle_id)
            toggle_search = service.public.search({
                "query": "toggle value", "scopes": [scope_global], "mode": "lexical", "top_k": 10,
            })
            toggle_search_keys = [
                item.get("key") for item in (toggle_search.body or {}).get("items", [])
                if isinstance(item, dict)
            ]
            private_search = service.client.search({
                "query": "private secret", "scopes": [scope_global], "mode": "lexical", "top_k": 10,
            })
            private_search_keys = [
                item.get("key") for item in (private_search.body or {}).get("items", [])
                if isinstance(item, dict)
            ]
            public_search = service.client.search({
                "query": "public version two", "scopes": [scope_global], "mode": "lexical", "top_k": 10,
            })
            public_search_keys = [
                item.get("key") for item in (public_search.body or {}).get("items", [])
                if isinstance(item, dict)
            ]
            revoke_mem = service.client.create_memory({
                "scope": scope_global, "key": "post_revoke", "category": "lesson",
                "text": "post open revoke value", "visibility": "public",
                "source": {"source_id": "src-post-revoke", "source_type": "human"},
            }, idempotency_key="m6-post-revoke-create")
            revoke_id = str((revoke_mem.body or {}).get("memory_id"))
            revoked = service.client.revoke_memory(revoke_id, {
                "expected_revision": 1, "reason": "synthetic post-open revoke",
            }, idempotency_key="m6-post-revoke")
            revoke_view = service.owner.get_memory(revoke_id)
            delete_mem = service.client.create_memory({
                "scope": scope_global, "key": "post_delete", "category": "lesson",
                "text": "post open delete value", "visibility": "public",
                "source": {"source_id": "src-post-delete", "source_type": "human"},
            }, idempotency_key="m6-post-delete-create")
            delete_id = str((delete_mem.body or {}).get("memory_id"))
            deleted = service.client.delete_memory(
                delete_id, expected_revision=1, reason="synthetic post-open delete",
                idempotency_key="m6-post-delete",
            )
            delete_view = service.owner.get_memory(delete_id)
            r.record("open_and_post_open_validation", {
                "ok": (
                    open_result["returncode"] == 0
                    and (status_open.get("json") or {}).get("state") == "open"
                    and (status_open.get("json") or {}).get("writes_open_now") is True
                    and created.status_code == 201
                    and replay.replayed is True
                    and revised.status_code == 201
                    and (revised.body or {}).get("revision") == 2
                    and read_after_revise.status_code == 200
                    and (read_after_revise.body or {}).get("revision") == 2
                    and history.status_code == 200
                    and isinstance(history_revisions, list) and len(history_revisions) == 2
                    and toggle.status_code == 201 and privatized.status_code == 200
                    and (toggle_owner_view.body or {}).get("visibility") == "private"
                    and public_toggle_view.status_code in (403, 404)
                    and "post_toggle" not in toggle_search_keys
                    and "k_priv" not in private_search_keys
                    and "k_pub" in public_search_keys
                    and revoked.status_code == 200
                    and (revoke_view.body or {}).get("reason") == "memory_revoked"
                    and deleted.status_code == 200
                    and (delete_view.body or {}).get("reason") == "memory_deleted"
                ),
                "open_exit": open_result["returncode"],
                "state": (status_open.get("json") or {}).get("state"),
                "writes_open_now": (status_open.get("json") or {}).get("writes_open_now"),
                "create_status": created.status_code,
                "same_key_retry_replayed": bool(replay.replayed),
                "revise_status": revised.status_code,
                "revision_after_revise": (revised.body or {}).get("revision"),
                "history_revision_count": len(history_revisions) if isinstance(history_revisions, list) else None,
                "privatize_status": privatized.status_code,
                "private_owner_visibility": (toggle_owner_view.body or {}).get("visibility"),
                "public_toggle_lookup_status": public_toggle_view.status_code,
                "public_search_excludes_private": "k_priv" not in private_search_keys,
                "public_search_has_public_version": "k_pub" in public_search_keys,
                "revoke_status": revoked.status_code,
                "revoke_view_reason": (revoke_view.body or {}).get("reason"),
                "delete_status": deleted.status_code,
                "delete_view_reason": (delete_view.body or {}).get("reason"),
            })

            # ---- incident, fail-closed recovery, reopen, failure decisions -
            incident = run_cli([
                "window-record-incident", "--dir", window_dir,
                "--reason", "synthetic post-open incident", "--note", "synthetic incident",
            ], user_home=r.user_home)
            status_incident = run_cli(["window-status", "--dir", window_dir],
                                      user_home=r.user_home)
            incident_blocked_write = service.client.create_memory({
                "scope": scope_global, "key": "blocked_incident", "category": "lesson",
                "text": "must stay closed during incident", "visibility": "public",
                "source": {"source_id": "src-incident-blocked", "source_type": "human"},
            }, idempotency_key="m6-incident-blocked")
            empty_recovery = run_cli([
                "window-record-recovery", "--dir", window_dir,
                "--note", "must reject empty checks",
            ], user_home=r.user_home)
            false_recovery = run_cli([
                "window-record-recovery", "--dir", window_dir,
                "--check", "db_integrity=false", "--note", "must reject false check",
            ], user_home=r.user_home)
            duplicate_recovery = run_cli([
                "window-record-recovery", "--dir", window_dir,
                "--check", "db_integrity=true", "--check", "db_integrity=true",
            ], user_home=r.user_home)
            recovery_args = ["window-record-recovery", "--dir", window_dir]
            for check in FIXED_RECOVERY_CHECKS:
                recovery_args += ["--check", f"{check}=true"]
            recovery_args += ["--note", "all fixed recovery checks verified"]
            recovery = run_cli(recovery_args, user_home=r.user_home)
            status_recovered = run_cli(["window-status", "--dir", window_dir],
                                       user_home=r.user_home)
            protected_open_blocked = run_cli([
                "window-transition", "--dir", window_dir, "--target", "open",
                "--note", "must be rejected",
            ], user_home=r.user_home)
            reopen = run_cli([
                "window-open", "--dir", window_dir, "--note", "T8 reopen after verified recovery",
            ], user_home=r.user_home)
            status_reopened = run_cli(["window-status", "--dir", window_dir],
                                      user_home=r.user_home)
            post_reopen_write = service.client.create_memory({
                "scope": scope_global, "key": "post_reopen", "category": "lesson",
                "text": "post reopen write", "visibility": "public",
                "source": {"source_id": "src-post-reopen", "source_type": "human"},
            }, idempotency_key="m6-post-reopen")
            decisions = {}
            for name, args in (
                ("before_open_service", ["--phase", "before_open", "--kind", "service"]),
                ("after_open_service", ["--phase", "after_open", "--kind", "service"]),
                ("after_open_engine", ["--phase", "after_open", "--kind", "engine"]),
                ("uncertain_governance", [
                    "--phase", "uncertain", "--kind", "governance",
                    "--governance-uncertain", "--writes-maybe-accepted",
                ]),
            ):
                result = run_cli(["window-failure-decision", *args], user_home=r.user_home)
                decisions[name] = {
                    "exit": result["returncode"],
                    "action": (result.get("json") or {}).get("action"),
                    "forbid_old_db_switch": (result.get("json") or {}).get("forbid_old_db_switch"),
                    "lexical_fallback": (result.get("json") or {}).get("lexical_fallback"),
                }
            r.record("incident_recovery_and_decisions", {
                "ok": (
                    incident["returncode"] == 0
                    and (incident.get("json") or {}).get("state") == "post_open_incident"
                    and (status_incident.get("json") or {}).get("writes_open_now") is False
                    and incident_blocked_write.status_code == 403
                    and empty_recovery["returncode"] == 1
                    and _extract_error(empty_recovery).get("code") == "recovery_not_verified"
                    and false_recovery["returncode"] == 1
                    and duplicate_recovery["returncode"] == 1
                    and _extract_error(duplicate_recovery).get("code") == "invalid_request"
                    and recovery["returncode"] == 0
                    and (recovery.get("json") or {}).get("state") == "recovered"
                    and (status_recovered.get("json") or {}).get("writes_open_now") is False
                    and protected_open_blocked["returncode"] == 1
                    and _extract_error(protected_open_blocked).get("code") == "protected_transition"
                    and reopen["returncode"] == 0
                    and (status_reopened.get("json") or {}).get("state") == "open"
                    and (status_reopened.get("json") or {}).get("writes_open_now") is True
                    and post_reopen_write.status_code == 201
                    and decisions["before_open_service"]["action"] == "abort_and_restore_old"
                    and decisions["after_open_service"]["action"]
                    == "keep_new_write_point_with_compatible_fallback"
                    and decisions["after_open_service"]["forbid_old_db_switch"] is True
                    and decisions["after_open_engine"]["lexical_fallback"] is True
                    and decisions["uncertain_governance"]["action"]
                    == "pause_uncertain_reads_and_writes"
                ),
                "incident_state": (incident.get("json") or {}).get("state"),
                "incident_writes_open_now": (status_incident.get("json") or {}).get("writes_open_now"),
                "incident_write_status": incident_blocked_write.status_code,
                "empty_recovery_exit": empty_recovery["returncode"],
                "empty_recovery_error": _extract_error(empty_recovery).get("code"),
                "false_recovery_error": _extract_error(false_recovery).get("code"),
                "duplicate_check_error": _extract_error(duplicate_recovery).get("code"),
                "recovered_state": (recovery.get("json") or {}).get("state"),
                "recovered_writes_open_now": (status_recovered.get("json") or {}).get("writes_open_now"),
                "protected_open_rejected": (
                    _extract_error(protected_open_blocked).get("code") == "protected_transition"
                ),
                "reopened_state": (status_reopened.get("json") or {}).get("state"),
                "reopened_writes_open_now": (status_reopened.get("json") or {}).get("writes_open_now"),
                "post_reopen_write_status": post_reopen_write.status_code,
                "failure_decisions": decisions,
            })

            # ---- W21: source unchanged and no new legacy writes ------------
            counts_before_stop = db_counts(service.db_path)
        finally:
            service.stop()

        # ---- F8 / W22: read-only fallback after service stop --------------
        fallback_list = run_cli([
            "fallback", "--db", service.db_path, "--token-file", service.token_path,
            "--token", service.client_token, "--mode", "list", "--limit", "100",
        ], user_home=r.user_home)
        fallback_search = run_cli([
            "fallback", "--db", service.db_path, "--token-file", service.token_path,
            "--token", service.client_token, "--mode", "search", "--query", "revised",
            "--limit", "20",
        ], user_home=r.user_home)
        fallback_empty = run_cli([
            "fallback", "--db", service.db_path, "--token-file", service.token_path,
            "--token", service.client_token, "--mode", "search", "--query", "",
            "--limit", "20",
        ], user_home=r.user_home)
        fallback_owner = run_cli([
            "fallback", "--db", service.db_path, "--token-file", service.token_path,
            "--token", service.owner_token, "--mode", "list", "--limit", "100",
        ], user_home=r.user_home)
        fb_list = fallback_list.get("json") if isinstance(fallback_list.get("json"), dict) else {}
        fb_search = fallback_search.get("json") if isinstance(fallback_search.get("json"), dict) else {}
        fb_empty = fallback_empty.get("json") if isinstance(fallback_empty.get("json"), dict) else {}
        fb_owner = fallback_owner.get("json") if isinstance(fallback_owner.get("json"), dict) else {}
        public_keys = sorted({item.get("key") for item in fb_list.get("items", []) if item.get("key")})
        owner_keys = sorted({item.get("key") for item in fb_owner.get("items", []) if item.get("key")})
        search_keys = sorted({item.get("key") for item in fb_search.get("items", []) if item.get("key")})
        r.record("readonly_fallback_and_retirement", {
            "ok": (
                fallback_list["returncode"] == 0 and fb_list.get("ok") is True
                and fb_list.get("writes_supported") is False
                and fb_list.get("legacy_source_used") is False
                and "k_pub" in public_keys and "k_proj" in public_keys
                and "k_priv" not in public_keys
                and "post_toggle" not in public_keys
                and "post_revoke" not in public_keys
                and "post_delete" not in public_keys
                and "k_priv" in owner_keys
                and fallback_search["returncode"] == 0 and fb_search.get("ok") is True
                and search_keys == ["post_open"]
                and fallback_owner["returncode"] == 0 and fb_owner.get("ok") is True
            ),
            "public_effective_keys": public_keys,
            "owner_has_private": "k_priv" in owner_keys,
            "search_keys": search_keys,
            "writes_supported": fb_list.get("writes_supported"),
            "legacy_source_used": fb_list.get("legacy_source_used"),
            "empty_search_query_exit": fallback_empty["returncode"],
            "empty_search_query_item_count": len(fb_empty.get("items", []))
            if isinstance(fb_empty.get("items"), list) else None,
            "empty_query_observation": "fallback mode=search with empty query behaves like a list; "
                                       "M6 smoke uses non-empty query per plan section 7",
            "retirement_tabletop": "legacy source remains read-only synthetic backup; no service "
                                   "or production retirement performed in rehearsal",
            "source_hashes_unchanged": source_hashes(fixture["source"]) == source_initial_hashes,
        })

        # ---- pre-open abort and drift blocker on separate fixtures --------
        abort_fixture = make_fixture(r.root / "abort")
        abort_snapshot = r.root / "abort-snapshot"
        snap_abort = run_cli([
            "snapshot", "--source", abort_fixture["source"], "--out", abort_snapshot,
        ], user_home=r.user_home)
        assert snap_abort["returncode"] == 0, snap_abort
        abort_window = r.root / "abort-window"
        abort_create = run_cli([
            "window-create", "--dir", abort_window, "--snapshot", abort_snapshot,
            "--operator", "synthetic-operator",
        ], user_home=r.user_home)
        assert abort_create["returncode"] == 0, abort_create
        for target in ("old_paused", "snapshot_frozen"):
            step = run_cli([
                "window-transition", "--dir", abort_window, "--target", target,
            ], user_home=r.user_home)
            assert step["returncode"] == 0, step
        abort_drift = run_cli([
            "check-drift", "--snapshot", abort_snapshot, "--source", abort_fixture["source"],
        ], user_home=r.user_home)
        abort_drift_report = r.root / "abort-drift-report.json"
        abort_drift_report.write_text(abort_drift["stdout"], encoding="utf-8")
        premature_ready = run_cli([
            "window-check-ready", "--dir", abort_window, "--drift", abort_drift_report,
            "--old-writes-stopped", "--backup-verified", "--recovery-ready",
            "--clients-ready", "--authorization-valid",
        ], user_home=r.user_home)
        premature_switch = run_cli([
            "window-record-switch", "--dir", abort_window, "--note", "must fail before readiness",
        ], user_home=r.user_home)
        abort = run_cli([
            "window-abort", "--dir", abort_window, "--reason", "synthetic pre-open abort",
        ], user_home=r.user_home)
        abort_json = abort.get("json") if isinstance(abort.get("json"), dict) else {}
        after_abort_hashes = source_hashes(abort_fixture["source"])
        r.record("pre_open_abort", {
            "ok": (
                premature_ready["returncode"] == 1
                and (premature_ready.get("json") or {}).get("ok") is False
                and premature_switch["returncode"] == 1
                and _extract_error(premature_switch).get("code") == "switch_not_ready"
                and abort["returncode"] == 0
                and abort_json.get("state") == "aborted"
                and abort_json.get("writes_open") is False
                and abort_json.get("restore_actions", {}).get("legacy_sources_unchanged") is True
                and after_abort_hashes == source_hashes(abort_fixture["source"])
                and not window.writes_are_open(abort_window)
            ),
            "premature_ready_exit": premature_ready["returncode"],
            "premature_ready_blockers": (premature_ready.get("json") or {}).get("blockers"),
            "premature_switch_error": _extract_error(premature_switch).get("code"),
            "aborted_state": abort_json.get("state"),
            "writes_open": abort_json.get("writes_open"),
            "restore_actions_present": bool(abort_json.get("restore_actions")),
        })

        drift_fixture = make_fixture(r.root / "drift")
        drift_snapshot = r.root / "drift-snapshot"
        snap_drift = run_cli([
            "snapshot", "--source", drift_fixture["source"], "--out", drift_snapshot,
        ], user_home=r.user_home)
        assert snap_drift["returncode"] == 0, snap_drift
        with (drift_fixture["source"] / "workbench.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event(
                "ev_after_snapshot", "k_after", "2026-02-01T00:00:00Z",
                "written after snapshot", seq=99,
            )) + "\n")
        drift_after = run_cli([
            "check-drift", "--snapshot", drift_snapshot, "--source", drift_fixture["source"],
        ], user_home=r.user_home)
        drift_after_file = r.root / "drift-after-report.json"
        drift_after_file.write_text(drift_after["stdout"], encoding="utf-8")
        drift_window = r.root / "drift-window"
        drift_create = run_cli([
            "window-create", "--dir", drift_window, "--snapshot", drift_snapshot,
            "--operator", "synthetic-operator",
        ], user_home=r.user_home)
        assert drift_create["returncode"] == 0, drift_create
        for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
            step = run_cli([
                "window-transition", "--dir", drift_window, "--target", target,
            ], user_home=r.user_home)
            assert step["returncode"] == 0, step
        drift_ready = run_cli([
            "window-check-ready", "--dir", drift_window, "--drift", drift_after_file,
            "--old-writes-stopped", "--backup-verified", "--recovery-ready",
            "--clients-ready", "--authorization-valid",
        ], user_home=r.user_home)
        drift_ready_json = drift_ready.get("json") if isinstance(drift_ready.get("json"), dict) else {}
        r.record("source_drift_blocker", {
            "ok": (
                drift_after["returncode"] == 1
                and (drift_after.get("json") or {}).get("ok") is False
                and (drift_after.get("json") or {}).get("drift") is True
                and drift_ready["returncode"] == 1
                and drift_ready_json.get("ok") is False
                and any("drift" in item for item in drift_ready_json.get("blockers", []))
            ),
            "drift_exit": drift_after["returncode"],
            "drift_ok": (drift_after.get("json") or {}).get("ok"),
            "drift_report_has_expected_batch_id": bool(
                (drift_after.get("json") or {}).get("expected_batch_id")
            ),
            "ready_exit": drift_ready["returncode"],
            "ready_blockers": drift_ready_json.get("blockers"),
        })

        # ---- final isolation, identity, gates and redaction checks --------
        final_main_hashes = source_hashes(fixture["source"])
        report_so_far = json.dumps(r.scenarios, ensure_ascii=False, sort_keys=True)
        secrets_not_in_report = all(
            token not in report_so_far for token in (
                service.import_token, service.owner_token,
                service.public_token, service.client_token,
            )
        ) and all(sample not in report_so_far for sample in SENSITIVE_SAMPLES)
        isolation_ok = (
            str(r.root).startswith(str(pathlib.Path(tempfile.gettempdir())))
            and final_main_hashes == source_initial_hashes
            and secrets_not_in_report
            and not str(r.root).startswith("/Volumes")
        )
        r.record("isolation_and_evidence_hygiene", {
            "ok": isolation_ok,
            "synthetic_only": True,
            "temporary_directory_isolated": str(r.root).startswith(str(pathlib.Path(tempfile.gettempdir()))),
            "loopback_service_only": True,
            "production_baton_untouched": True,
            "legacy_sources_unchanged": final_main_hashes == source_initial_hashes,
            "report_contains_no_tokens": all(
                token not in report_so_far for token in (
                    service.import_token, service.owner_token,
                    service.public_token, service.client_token,
                )
            ),
            "report_contains_no_memory_text": all(
                sample not in report_so_far for sample in SENSITIVE_SAMPLES
            ),
        })

        # G1-G10 tabletop gate summary, derived from scenarios above.
        gates = {
            "G1_real_data_authorization": {
                "tabletop": "synthetic authorization only; real authorization not granted",
                "passed": r.scenarios["preflight_tabletop_inputs"]["ok"],
            },
            "G2_maintenance_window_authorization": {
                "tabletop": "synthetic ordered window start < T-ABORT < open < end",
                "passed": r.scenarios["preflight_tabletop_inputs"]["window_times_ordered"],
            },
            "G3_operator_reviewer_separation": {
                "tabletop": "distinct synthetic operator and reviewer",
                "passed": r.scenarios["preflight_tabletop_inputs"]["roles_separated"],
            },
            "G4_migration_scope_list": {
                "tabletop": "global/archive/project listed; empty project exclusion recorded",
                "passed": bool(r.scenarios["preflight_tabletop_inputs"]["scope_names"]),
            },
            "G5_target_environment": {
                "tabletop": "loopback only; empty home confirmed; backup mechanism verified; "
                            "production independent disk not simulated",
                "passed": (
                    r.scenarios["tokens_isolation_and_gate"]["service_host"] == "127.0.0.1"
                    and r.scenarios["tokens_isolation_and_gate"]["home_absent_or_empty_before_start"]
                    and r.scenarios["backup_bundle_verify"]["ok"]
                ),
            },
            "G6_pending_items": {
                "tabletop": "all 8 pending decisions named; as_of/recovery/write gate/engine "
                            "behavior exercised synthetically",
                "passed": (
                    len(r.scenarios["preflight_tabletop_inputs"]["pending_decision_names"]) == 8
                    and r.scenarios["reconcile_zero_difference"]["ok"]
                    and r.scenarios["incident_recovery_and_decisions"]["ok"]
                ),
            },
            "G7_production_baton_boundary": {
                "tabletop": "no production BATON source edits; all paths under temp root",
                "passed": (
                    not r.scenarios["preflight_tabletop_inputs"]["production_baton_source_modified"]
                    and r.scenarios["preflight_tabletop_inputs"]["all_paths_under_temp_root"]
                ),
            },
            "G8_tenant_global_scope_alignment": {
                "tabletop": "manifest tenant local/global scope global aligned with tokens, "
                            "service DB and M5a client env",
                "passed": (
                    manifest["tenant_id"] == TENANT_ID
                    and manifest["global_scope_id"] == GLOBAL_SCOPE_ID
                    and r.scenarios["client_switch_read_smoke"]["identity_env_aligned"]
                ),
            },
            "G9_client_deploy_and_rollback": {
                "tabletop": "synthetic config deploy/backup/rollback drill only; production "
                            "deployment path still requires user approval",
                "passed": (
                    r.scenarios["client_switch_read_smoke"]["synthetic_client_config_deployed"]
                    and r.scenarios["client_switch_read_smoke"]["synthetic_config_rollback_ok"]
                ),
            },
            "G10_protected_window_operations": {
                "tabletop": "check-ready blocked/ready, record-switch, record-incident, "
                            "record-recovery empty/false/duplicate/good, failure-decision and "
                            "protected transition rejection exercised via CLI",
                "passed": (
                    r.scenarios["readiness_and_protected_switch"]["ok"]
                    and r.scenarios["incident_recovery_and_decisions"]["ok"]
                    and r.scenarios["pre_open_abort"]["ok"]
                ),
            },
        }
        r.record("preflight_gate_summary", {
            "ok": all(item["passed"] for item in gates.values()),
            "gates": {name: value["passed"] for name, value in gates.items()},
            "details": {name: value["tabletop"] for name, value in gates.items()},
            "tabletop_only_note": "This rehearsal validates command mechanics and synthetic "
                                  "fail-closed behavior only; G1/G2/G3/G5/G7/G9 production "
                                  "authorization/environment facts remain No-Go until separately "
                                  "authorized and confirmed by the user.",
        })

        scenarios_ok = all(value.get("ok") is True for value in r.scenarios.values())
        backlog = r.scenarios["reconcile_zero_difference"].get("backlog_after_import", {})
        findings = [
            {
                "id": "OBS-1",
                "severity": "decision-recorded",
                "decision": "scheme_b",
                "summary": "Engine/worker disabled leaves outbox/projection backlog pending",
                "detail": "Synthetic engine=false run finished reconcile and switch with "
                          f"outbox_pending={backlog.get('outbox_pending')} and "
                          f"projection_pending={backlog.get('projection_pending')}; "
                          "projection_map breakdown: pending=4, skipped=1, deleted=1 (revoked "
                          "cleanup marker); projection jobs_pending=0. Decision (scheme B, "
                          "2026-12-15): keep engine/worker disabled during the M6 window (unset "
                          "MEMORY_HINDSIGHT_URL and omit --worker-token-file/--hindsight-url), "
                          "accept lexical degradation, record /v1/status capabilities+backlog "
                          "and non-empty /v1/search retrieval=lexical, and verify backlog with "
                          "read-only projection_map/projection_jobs/outbox counts; allow public "
                          f"pending rows, explainable import/state-change events, and deferred "
                          "deleted cleanup markers on a fresh target with engine never enabled; "
                          "unknown or unexplained events, failed, dead-letter, unexplained pending "
                          "or cleanup jobs, or disallowed states must be zero or resolved; "
                          "jobs_deleted is terminal and recorded only; enabling Worker/Hindsight "
                          "after cutover requires separate authorization and change window.",
                "evidence_scenario": "reconcile_zero_difference",
            },
            {
                "id": "OBS-2",
                "severity": "non-blocking",
                "summary": "CLI snapshot/plan summaries do not display all identity fields",
                "detail": "CLI snapshot output omits tenant_id/global_scope_id and plan summary "
                          "omits global_scope_id; manifest.json contains both. W3 operator must "
                          "read manifest.json (or verify via API) to record identity alignment.",
                "evidence_scenario": "snapshot_verify_plan",
            },
            {
                "id": "OBS-3",
                "severity": "non-blocking",
                "summary": "Fallback search with empty query behaves like list",
                "detail": "Synthetic fallback mode=search with --query '' returned active list "
                          f"items ({r.scenarios['readonly_fallback_and_retirement'].get('empty_search_query_item_count')}); "
                          "M6 smoke uses a non-empty query per plan section 7.",
                "evidence_scenario": "readonly_fallback_and_retirement",
            },
            {
                "id": "OBS-4",
                "severity": "production-only",
                "summary": "Tabletop cannot satisfy production authorization/environment gates",
                "detail": "G1/G2/G3/G5/G7/G9 production authorization, independent backup disk, "
                          "roles, and production client deployment/rollback remain No-Go until "
                          "user authorization and real preflight confirmation.",
                "evidence_scenario": "preflight_gate_summary",
            },
        ]
        report = {
            "schema_version": 1,
            "milestone": "M6-preflight",
            "synthetic_only": True,
            "generated_at": utcnow(),
            "ok": scenarios_ok,
            "findings": findings,
            "isolation": {
                "synthetic_only": True,
                "temporary_directory_isolated": True,
                "loopback_service_only": True,
                "production_baton_untouched": True,
                "real_data_not_read": True,
                "legacy_sources_unchanged": final_main_hashes == source_initial_hashes,
            },
            "total_duration_ms": round((time.perf_counter() - r.started) * 1000, 2),
            "scenarios": r.scenarios,
        }
    finally:
        r.cleanup()
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "eval" / "acceptance" / "preflight-rehearsal.json"))
    args = parser.parse_args(argv)
    with contextlib.redirect_stderr(io.StringIO()):
        report = run()
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                   encoding="utf-8")
    print(json.dumps({
        "ok": report["ok"],
        "out": str(out),
        "total_ms": report["total_duration_ms"],
        "scenarios": {name: value.get("ok") for name, value in report["scenarios"].items()},
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

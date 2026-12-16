#!/usr/bin/env python3
"""M5b synthetic migration rehearsal (isolated temp dirs, loopback only).

Exercises plan section 7 with synthetic legacy BATON JSONL and an isolated
Memory Service: snapshot/verify/restore, fail-closed source errors, idempotent
import with interruption and lost-response rerun, same-instant reconciliation,
maintenance-window gates, pre-open abort, source drift, switch, post-open
writes/retries/revocation/deletion/visibility, engine lexical fallback,
M4 backup/restore with increments, governance read-only fallback, and failure
decision boundaries.  It records per-step timing and disk-space peak.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clients.memory_client import MemoryClient, MemoryUnavailable  # noqa: E402
from migration.baton import fallback, window  # noqa: E402
from migration.baton.common import MigrationError, utcnow  # noqa: E402
from migration.baton.importer import ImportInterrupted, import_snapshot  # noqa: E402
from migration.baton.plan import build_plan, plan_summary  # noqa: E402
from migration.baton.reconcile import reconcile_snapshot  # noqa: E402
from migration.baton.source import (  # noqa: E402
    check_source_drift,
    create_source_snapshot,
    verify_snapshot,
)
from service.api.app import TokenRegistry  # noqa: E402
from service.api.server import build_server  # noqa: E402
from service.domain.recovery import RecoveryManager, export_increments  # noqa: E402

ALIAS_NAME = "legacy-project-name"
EXPLICIT_SCOPE = "proj_0123456789abcdef01234567"


def event(event_id, key, ts, summary, *, status="active", category="lesson", seq=1, **extra):
    payload = {
        "schema": 2, "id": event_id, "ts": ts, "kind": "memory", "tool": "test",
        "summary": summary, "memory_key": key, "category": category,
        "memory_status": status, "private": False, "seq": seq,
    }
    payload.update(extra)
    return payload


def make_fixture(base: pathlib.Path, *, variant: str = "normal") -> dict:
    source = base / "legacy"
    source.mkdir(parents=True)
    (source / "archive").mkdir()
    project = base / "project"
    project.mkdir()
    empty_project = base / "empty-project"
    empty_project.mkdir()
    if variant == "normal":
        subprocess.run(["git", "-C", str(project), "init", "-q"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(project), "config", "user.email", "m5b@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(project), "config", "user.name", "M5b"], check=True)
        (project / "README.md").write_text("# synthetic project\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(project), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(project), "commit", "--no-verify", "-qm", "chore: synthetic"], check=True)
    alias = str(base / ALIAS_NAME)
    state = project / ".agent-baton"
    state.mkdir()
    (state / "memory-scopes.json").write_text(json.dumps({
        "version": 1, "project": str(project.resolve()), "old_projects": [alias],
        "scope_id": EXPLICIT_SCOPE,
    }), encoding="utf-8")
    (source / "projects.json").write_text(json.dumps({
        str(project.resolve()): {"path": str(project.resolve())},
        str(empty_project.resolve()): {"path": str(empty_project.resolve())},
    }), encoding="utf-8")

    arch = event("ev_arch", "k_arch", "2026-01-01T00:00:00Z", "archive old public",
                 status="superseded", category="decision", seq=1, superseded_by="ev_equal_new")
    equal_old = event("ev_equal_old", "k_eq", "2026-01-03T00:00:00Z",
                      "equal timestamp archive", category="decision", seq=2)
    archive_lines = [arch, equal_old]
    if variant == "conflict_id":
        archive_lines.append(event("ev_arch", "k_arch", "2026-01-01T00:00:00Z",
                                   "conflicting duplicate", status="superseded",
                                   category="decision", seq=3))
    (source / "archive" / "workbench-20260101.jsonl").write_text(
        "\n".join(json.dumps(item) for item in archive_lines) + "\n", encoding="utf-8"
    )
    workbench = [
        {"schema": 2, "id": "nonmem_task", "ts": "2026-01-01T00:00:00Z",
         "kind": "checkpoint", "tool": "test", "summary": "checkpoint not memory", "seq": 0},
        arch,  # identical content duplicate across archive + workbench
        event("ev_equal_new", "k_eq", "2026-01-03T00:00:00Z",
              "equal timestamp workbench", category="decision", seq=2),
        event("ev_pub_v1", "k_pub", "2026-01-04T00:00:00Z",
              "public version one", category="decision", seq=3),
        event("ev_pub_v2", "k_pub", "2026-01-05T00:00:00Z",
              "public version two", category="lesson", seq=4, verified=True,
              confidence="high", files=["README.md"], source_session="sess-pub"),
        event("ev_priv", "k_priv", "2026-01-06T00:00:00Z",
              "private secret value", private=True, category="preference", seq=5),
        event("ev_exp", "k_exp", "2026-01-07T00:00:00Z",
              "expired value", expires_at="2020-01-01T00:00:00Z", seq=6),
        event("ev_future", "k_future", "2026-01-08T00:00:00Z",
              "future expiring value", expires_at="2099-01-01T00:00:00Z", seq=7),
        event("ev_rev", "k_rev", "2026-01-09T00:00:00Z",
              "revoked latest", status="superseded", category="plan", seq=8),
        event("ev_mix_v1", "k_mix", "2026-01-10T00:00:00Z",
              "mixed version one public", category="progress", seq=9),
        event("ev_mix_v2", "k_mix", "2026-01-11T00:00:00Z",
              "mixed version two private", category="progress", private=True, seq=10),
    ]
    if variant == "private_public":
        workbench = [item for item in workbench if item.get("id") not in ("ev_mix_v1", "ev_mix_v2")]
        workbench.append(event("ev_mix_v1", "k_mix", "2026-01-10T00:00:00Z",
                               "mixed version one private", category="progress", private=True, seq=9))
        workbench.append(event("ev_mix_v2", "k_mix", "2026-01-11T00:00:00Z",
                               "mixed version two public", category="progress", private=False, seq=10))
    if variant == "dup_seq":
        workbench.append(event("ev_dupseq", "k_dupseq", "2026-01-12T00:00:00Z",
                               "duplicate seq", seq=4))
    text = "\n".join(json.dumps(item) for item in workbench) + "\n"
    if variant == "corrupt_json":
        text += "{not-json\n"
    (source / "workbench.jsonl").write_text(text, encoding="utf-8")

    project_events = [
        {"schema": 2, "id": "nonmem_proj", "ts": "2026-01-02T00:00:00Z",
         "kind": "handoff", "tool": "test", "summary": "handoff stays in BATON", "seq": 0},
        event("ev_proj", "k_proj", "2026-01-02T12:00:00Z",
              "project memory with alias", project=alias, category="project", seq=1,
              files=["src/a.py"], verified=True, confidence="medium", source_session="sess-proj"),
    ]
    if variant == "private_public":
        project_events.append(event("ev_proj_host", "k_proj", "2026-01-02T13:00:00Z",
                                    "project host memory", project=str(project.resolve()),
                                    category="project", seq=2))
    if variant == "bad_alias":
        project_events.append(event("ev_unmapped", "k_bad", "2026-01-12T00:00:00Z",
                                    "unknown project", project="/not/the/registered/project",
                                    category="project", seq=2))
    (state / "events.jsonl").write_text(
        "\n".join(json.dumps(item) for item in project_events) + "\n", encoding="utf-8"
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


class ServiceHarness:
    def __init__(self, root: pathlib.Path, scopes: list[str], *, write_gate_path=None) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.home = root / "service-home"
        self.owner_token = "tok_owner_" + secrets.token_urlsafe(18)
        self.public_token = "tok_public_" + secrets.token_urlsafe(18)
        self.token_path = root / "tokens.json"
        self.token_path.write_text(json.dumps({"tokens": [
            {"token": self.owner_token, "tenant_id": "local", "can_read_private": True,
             "can_import": True, "actor": "owner"},
            {"token": self.public_token, "tenant_id": "local", "can_read_private": False,
             "scopes": scopes, "actor": "public"},
        ]}), encoding="utf-8")
        os.chmod(self.token_path, 0o600)
        with contextlib.redirect_stdout(sys.stderr), contextlib.redirect_stderr(sys.stderr):
            self.server = build_server(self.home, TokenRegistry.from_file(self.token_path),
                                       host="127.0.0.1", port=0, write_gate_path=write_gate_path)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self.owner = MemoryClient(self.url, self.owner_token)
        self.public = MemoryClient(self.url, self.public_token)
        self.stopped = False

    @property
    def db_path(self) -> pathlib.Path:
        return self.home / "governance.sqlite3"

    def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.server.service is not None:
            self.server.service.close()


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


class Rehearsal:
    def __init__(self, out_path: pathlib.Path) -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="m5b-accept-"))
        self.out_path = out_path
        self.steps_ms: dict[str, float] = {}
        self.space_samples: list[dict] = []
        self.space_peak = 0
        self.scenarios: dict[str, dict] = {}
        self.started = time.perf_counter()

    def sample_space(self, label: str) -> int:
        total = 0
        for path in self.root.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                pass
        self.space_samples.append({"step": label, "bytes": total})
        self.space_peak = max(self.space_peak, total)
        return total

    def record(self, name: str, payload: dict) -> None:
        self.scenarios[name] = payload
        self.sample_space(name)

    def timed(self, name: str, fn):
        start = time.perf_counter()
        try:
            return fn()
        finally:
            self.steps_ms[name] = round((time.perf_counter() - start) * 1000, 2)
            self.sample_space(name)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def expect_code(fn, code: str) -> dict:
    try:
        fn()
    except MigrationError as exc:
        return {"raised": exc.code, "expected": code, "ok": exc.code == code}
    return {"raised": None, "expected": code, "ok": False}


def run(out_path: pathlib.Path) -> dict:
    r = Rehearsal(out_path)
    try:
        # ---- 1. snapshot / verify / restore ---------------------------------
        fixture = make_fixture(r.root / "main")
        initial_hashes = source_hashes(fixture["source"])
        snapshot_dir = r.root / "snapshot"
        manifest = r.timed("snapshot", lambda: create_source_snapshot(fixture["source"], snapshot_dir))
        restored_to = r.root / "restored-snapshot"
        verify = r.timed("verify_snapshot_restore", lambda: verify_snapshot(snapshot_dir, restore_dir=restored_to))
        drift_ok = r.timed("source_drift_check", lambda: check_source_drift(snapshot_dir, fixture["source"]))
        plan = r.timed("plan", lambda: build_plan(snapshot_dir))
        plan_summary_text = json.dumps(plan_summary(plan))
        snapshot_ok = (
            manifest["counts"] == {
                "source_files": 5, "events_total": 15,
                "memory_events_occurrences": 13, "unique_memory_events": 12,
                "duplicate_records": 1, "non_memory_events": 2, "projects": 2,
            }
            and verify["ok"] and verify["files_verified"] == 5
            and drift_ok["ok"] and not drift_ok["drift"]
            and plan["counts"]["streams"] == 9 and plan["counts"]["revisions"] == 12
            and plan["counts"]["private_streams"] == 2 and plan["counts"]["revoked_streams"] == 2
            and manifest["projects"][0]["scope_id"] == EXPLICIT_SCOPE
            and manifest["projects"][1]["events_present"] is False
            and manifest["duplicates"][0]["event_id"] == "ev_arch"
            and "private secret value" not in plan_summary_text
            and "public version two" not in plan_summary_text
        )
        equal_stream = next(s for s in plan["streams"] if s["key"] == "k_eq")
        equal_order_ok = [e["event_id"] for e in equal_stream["events"]] == ["ev_equal_old", "ev_equal_new"]
        r.record("snapshot_verify_plan", {
            "ok": snapshot_ok and equal_order_ok,
            "counts": manifest["counts"],
            "plan_counts": plan["counts"],
            "files_verified": verify["files_verified"],
            "restored_digest_match": verify["ok"],
            "drift_ok": drift_ok["ok"],
            "duplicate_listed_separately": manifest["duplicates"][0]["event_id"] == "ev_arch",
            "equal_timestamp_legacy_order": equal_order_ok,
            "non_memory_preserved_in_snapshot": manifest["counts"]["non_memory_events"] == 2,
            "plan_summary_has_no_memory_text": (
                "private secret value" not in plan_summary_text
                and "public version two" not in plan_summary_text
            ),
            "batch_id": manifest["batch_id"],
        })

        # ---- 2. fail-closed source errors -----------------------------------
        source_errors: dict[str, dict] = {}
        missing = make_fixture(r.root / "missing")
        shutil.rmtree(missing["empty_project"])
        source_errors["missing_unmounted_project"] = r.timed(
            "error_source_missing",
            lambda: expect_code(lambda: create_source_snapshot(missing["source"], r.root / "snap-missing"),
                                "source_missing"),
        )
        corrupt = make_fixture(r.root / "corrupt", variant="corrupt_json")
        source_errors["corrupt_json"] = expect_code(
            lambda: create_source_snapshot(corrupt["source"], r.root / "snap-corrupt"), "source_corrupt")
        dup_seq = make_fixture(r.root / "dupseq", variant="dup_seq")
        source_errors["ambiguous_seq"] = expect_code(
            lambda: create_source_snapshot(dup_seq["source"], r.root / "snap-dupseq"), "sequence_ambiguous")
        bad_alias = make_fixture(r.root / "badalias", variant="bad_alias")
        source_errors["unmapped_project_identity"] = expect_code(
            lambda: create_source_snapshot(bad_alias["source"], r.root / "snap-badalias"),
            "unmapped_project_scope")
        conflict = make_fixture(r.root / "conflict", variant="conflict_id")
        source_errors["same_id_content_conflict"] = expect_code(
            lambda: create_source_snapshot(conflict["source"], r.root / "snap-conflict"),
            "same_id_content_conflict")
        private_public = make_fixture(r.root / "privpub", variant="private_public")
        pp_snap = r.root / "snap-privpub"
        create_source_snapshot(private_public["source"], pp_snap)
        source_errors["private_public_transition"] = expect_code(lambda: build_plan(pp_snap),
                                                                 "private_public_transition")
        busy = make_fixture(r.root / "busy")
        busy_lock = busy["source"] / ".lock"
        busy_lock.write_text("", encoding="utf-8")
        handle = open(busy_lock, "r+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            source_errors["busy_lock"] = expect_code(
                lambda: create_source_snapshot(busy["source"], r.root / "snap-busy"), "source_busy")
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
        drift_fixture = make_fixture(r.root / "drift")
        drift_snap = r.root / "snap-drift"
        create_source_snapshot(drift_fixture["source"], drift_snap)
        with (drift_fixture["source"] / "workbench.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event("ev_after", "k_after", "2026-02-01T00:00:00Z",
                                      "written after snapshot", seq=99)) + "\n")
        drift_after = check_source_drift(drift_snap, drift_fixture["source"])
        r.record("fail_closed_sources", {
            "ok": all(item["ok"] for item in source_errors.values())
            and not drift_after["ok"] and drift_after["drift"],
            "cases": source_errors,
            "drift_detected_after_source_write": not drift_after["ok"] and drift_after["drift"],
            "drift_file_changes": len(drift_after.get("file_changes", [])),
        })

        # ---- 2.5 empty project events are valid zero-event projects ---------
        zero_fixture = make_fixture(r.root / "zero-project-events")
        zero_project = r.root / "zero-project-events" / "zero-project"
        zero_state = zero_project / ".agent-baton"
        zero_state.mkdir(parents=True)
        (zero_state / "events.jsonl").write_text("", encoding="utf-8")
        zero_registry = json.loads(
            (zero_fixture["source"] / "projects.json").read_text(encoding="utf-8")
        )
        zero_registry[str(zero_project.resolve())] = {"path": str(zero_project.resolve())}
        (zero_fixture["source"] / "projects.json").write_text(
            json.dumps(zero_registry), encoding="utf-8"
        )
        zero_hashes_before = source_hashes(zero_fixture["source"])
        zero_snap = r.root / "snap-zero-project-events"
        zero_manifest = r.timed(
            "snapshot_zero_project_events",
            lambda: create_source_snapshot(zero_fixture["source"], zero_snap),
        )
        zero_verify = r.timed(
            "verify_zero_project_events",
            lambda: verify_snapshot(zero_snap, restore_dir=r.root / "restore-zero-project-events"),
        )
        zero_drift = check_source_drift(zero_snap, zero_fixture["source"])
        zero_plan = build_plan(zero_snap)
        zero_entry = next(
            item for item in zero_manifest["projects"]
            if item["registry_path"] == str(zero_project.resolve())
        )
        zero_file = next(
            item for item in zero_manifest["files"]
            if item["source_id"] == zero_entry["events_source_id"]
        )
        r.record("empty_project_events_allowed", {
            "ok": (
                zero_entry["events_present"] is True
                and zero_file["role"] == "project_events"
                and zero_file["events"] == 0
                and zero_file["memory_events"] == 0
                and zero_file["non_memory_events"] == 0
                and zero_file["bytes"] == 0
                and zero_verify["ok"]
                and zero_drift["ok"] and not zero_drift["drift"]
                and zero_manifest["counts"]["projects"] == 3
                and zero_manifest["counts"]["source_files"] == 6
                and zero_plan["counts"]["streams"] == 9
                and zero_plan["counts"]["revisions"] == 12
                and source_hashes(zero_fixture["source"]) == zero_hashes_before
            ),
            "zero_event_project_present": zero_entry["events_present"],
            "zero_event_source_bytes": zero_file["bytes"],
            "zero_event_source_events": zero_file["events"],
            "counts": zero_manifest["counts"],
            "plan_counts": zero_plan["counts"],
            "verify_ok": zero_verify["ok"],
            "drift_ok": zero_drift["ok"],
            "source_unchanged": source_hashes(zero_fixture["source"]) == zero_hashes_before,
        })

        # ---- 3. import / interrupted rerun / lost response / reconcile ------
        scopes = ["global"] + [project["scope_id"] for project in plan["projects"]]
        service = ServiceHarness(
            r.root / "service", scopes, write_gate_path=r.root / "window" / "write-gate.json",
        )
        workdir = r.root / "import-work"
        try:
            partial: dict = {}
            try:
                r.timed("import_interrupted_max_ops",
                        lambda: import_snapshot(snapshot_dir, service.owner, workdir=workdir, max_operations=3))
                partial["ok"] = False
            except ImportInterrupted as exc:
                state = json.loads((workdir / "batch-state.json").read_text(encoding="utf-8"))
                partial = {
                    "ok": state["status"] == "interrupted" and exc.code == "import_interrupted",
                    "recorded_operations": len(state["operations"]),
                    "status": state["status"],
                }
            r.record("import_interrupted", partial)
            imported = r.timed(
                "import_resume", lambda: import_snapshot(snapshot_dir, service.owner, workdir=workdir)
            )
            initial_report = r.timed("reconcile_initial", lambda: reconcile_snapshot(
                snapshot_dir, service.owner, public_client=service.public,
                service_db=service.db_path, batch_state=workdir / "batch-state.json",
            ))
            rerun = r.timed(
                "import_rerun_same_snapshot",
                lambda: import_snapshot(snapshot_dir, service.owner, workdir=workdir),
            )
            rerun_report = r.timed("reconcile_after_rerun", lambda: reconcile_snapshot(
                snapshot_dir, service.owner, public_client=service.public,
                service_db=service.db_path, batch_state=workdir / "batch-state.json",
            ))
            r.record("import_resume_rerun_reconcile", {
                "ok": (
                    imported["ok"] and initial_report["ok"] and rerun["ok"] and rerun_report["ok"]
                    and imported["streams"] == 9 and imported["revisions"] == 12
                    and imported["duplicates_listed"] == 1
                    and initial_report["counts"]["expected_effective_owner"] == 6
                    and initial_report["counts"]["expected_effective_public"] == 4
                    and initial_report["counts"]["projection_map_audited"] == 12
                    and initial_report["difference_count"] == 0 and rerun_report["difference_count"] == 0
                    and rerun["replayed_in_run"] == rerun["operations_run"]
                    and rerun_report["counts"]["revisions"] == 12
                ),
                "import_operations": imported["operations_run"],
                "import_revisions": imported["revisions"],
                "duplicates_listed": imported["duplicates_listed"],
                "effective_owner": initial_report["counts"]["expected_effective_owner"],
                "effective_public": initial_report["counts"]["expected_effective_public"],
                "reconcile_differences": initial_report["difference_count"],
                "rerun_operations": rerun["operations_run"],
                "rerun_replayed": rerun["replayed_in_run"],
                "rerun_differences": rerun_report["difference_count"],
                "revisions_after_rerun": rerun_report["counts"]["revisions"],
                "reconcile_report_batch_id": initial_report["batch_id"],
                "legacy_fields_preserved": initial_report["legacy_fields_preserved"],
                "projection_map_audited": initial_report["counts"]["projection_map_audited"],
            })

            # Lost-response retry on a fresh isolated service.
            lost_service = ServiceHarness(r.root / "lost-service", scopes)
            try:
                class DropFirstCreate:
                    def __init__(self, inner):
                        self.inner = inner
                        self.dropped = False

                    def __getattr__(self, name):
                        attr = getattr(self.inner, name)
                        if name == "create_memory":
                            def wrapped(*args, **kwargs):
                                response = attr(*args, **kwargs)
                                if not self.dropped and not response.replayed:
                                    self.dropped = True
                                    raise MemoryUnavailable("synthetic lost response")
                                return response
                            return wrapped
                        return attr

                lost_work = r.root / "lost-work"
                lost_client = DropFirstCreate(lost_service.owner)
                lost_error = expect_code(
                    lambda: import_snapshot(snapshot_dir, lost_client, workdir=lost_work),
                    "service_unavailable")
                lost_resume = import_snapshot(snapshot_dir, lost_service.owner, workdir=lost_work)
                lost_report = reconcile_snapshot(
                    snapshot_dir, lost_service.owner, public_client=lost_service.public,
                    service_db=lost_service.db_path, batch_state=lost_work / "batch-state.json",
                )
                r.record("lost_response_retry", {
                    "ok": (
                        lost_error["ok"] and lost_resume["ok"] and lost_report["ok"]
                        and lost_resume["replayed_in_run"] > 0
                        and lost_report["counts"]["revisions"] == 12
                    ),
                    "interrupted": lost_error,
                    "replayed_in_run": lost_resume["replayed_in_run"],
                    "revisions": lost_report["counts"]["revisions"],
                    "reconcile_differences": lost_report["difference_count"],
                })
            finally:
                lost_service.stop()

            # ---- 4. pre-open abort and drift switch blocker -----------------
            window_pre = r.root / "window-pre"
            window.create_window(
                window_pre, snapshot_dir=snapshot_dir,
                batch_id=manifest["batch_id"], snapshot_digest=manifest["snapshot_digest"],
            )
            for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
                window.transition(window_pre, target)
            missing_evidence = window.check_switch_ready(window_pre, source_drift=drift_ok)
            drift_ready = window.check_switch_ready(
                window_pre, source_drift=drift_after, old_writes_stopped=True,
                backup_verified=True, recovery_ready=True, clients_ready=True,
                authorization_valid=True,
            )
            abort = window.pre_open_abort(window_pre, "synthetic pre-switch abort")
            r.record("pre_switch_abort", {
                "ok": (
                    not missing_evidence["ok"] and not drift_ready["ok"]
                    and any("drift" in item for item in drift_ready["blockers"])
                    and abort["state"] == "aborted" and abort["writes_open"] is False
                    and abort["restore_actions"]["legacy_sources_unchanged"]
                    and source_hashes(fixture["source"]) == initial_hashes
                ),
                "missing_evidence_blocked": not missing_evidence["ok"],
                "drift_blocked": not drift_ready["ok"],
                "blockers": drift_ready["blockers"],
                "aborted_state": abort["state"],
                "restore_actions": abort["restore_actions"],
                "legacy_sources_unchanged": source_hashes(fixture["source"]) == initial_hashes,
            })

            # ---- 5. unified switch with writes still closed -----------------
            window_dir = r.root / "window"
            window.create_window(
                window_dir, snapshot_dir=snapshot_dir,
                batch_id=manifest["batch_id"], snapshot_digest=manifest["snapshot_digest"],
            )
            for target in ("old_paused", "snapshot_frozen", "imported", "reconciled"):
                window.transition(window_dir, target)
            ready = window.check_switch_ready(
                window_dir, source_drift=drift_ok, old_writes_stopped=True,
                backup_verified=True, recovery_ready=True, clients_ready=True,
                authorization_valid=True,
            )
            window.record_switch(window_dir, note="synthetic unified switch")
            gated = window.GatedMemoryClient(service.owner, window_dir)
            counts_before = db_counts(service.db_path)
            blocked_error = None
            try:
                gated.create_memory({
                    "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                    "key": "blocked_before_open", "category": "lesson",
                    "text": "must not be accepted before open", "visibility": "public",
                    "source": {"source_id": "src-blocked", "source_type": "human"},
                }, idempotency_key="m5b-blocked-create")
            except window.MaintenanceWriteBlocked as exc:
                blocked_error = str(exc)
            counts_after_block = db_counts(service.db_path)
            raw_blocked = service.owner.create_memory({
                "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
                "key": "raw_blocked_before_open", "category": "lesson",
                "text": "raw HTTP write must be blocked before open", "visibility": "public",
                "source": {"source_id": "src-raw-blocked", "source_type": "human"},
            }, idempotency_key="raw-not-import-key")
            counts_after_raw = db_counts(service.db_path)
            read_probe = gated.snapshot({
                "scopes": [{"tenant_id": "local", "scope_id": "global", "scope_type": "global"}],
                "limit": 50,
            })
            # CLI read smoke through the isolated M5a BATON copy while gate closed.
            bhome = r.root / "baton-home"
            uhome = r.root / "user-home"
            bhome.mkdir()
            uhome.mkdir()
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(uhome), "AGENT_BATON_HOME": str(bhome),
                "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC",
                "BATON_MEMORY_BACKEND": "service", "BATON_MEMORY_URL": service.url,
                "BATON_MEMORY_TOKEN": service.owner_token,
                "BATON_MEMORY_SERVICE_ROOT": str(ROOT),
            }
            baton_copy = ROOT / "tests" / "fixtures" / "baton-service-copy"
            cli = subprocess.run(
                [sys.executable, "-I", "-B", str(baton_copy / "bin" / "baton"),
                 "recall", "--project", str(fixture["project"].resolve()), "--json"],
                env=env, text=True, capture_output=True, timeout=20,
            )
            try:
                cli_items = json.loads(cli.stdout) if cli.returncode == 0 else []
            except ValueError:
                cli_items = []
            cli_project = next((item for item in cli_items if item.get("memory_key") == "k_proj"), {})
            counts_after_cli = db_counts(service.db_path)
            r.record("switch_gated_reads", {
                "ok": (
                    ready["ok"] and blocked_error is not None
                    and raw_blocked.status_code == 403
                    and raw_blocked.body.get("code") == "forbidden"
                    and counts_before == counts_after_block == counts_after_raw == counts_after_cli
                    and read_probe.status_code == 200
                    and cli.returncode == 0
                    and cli_project.get("summary") == "project memory with alias"
                    and cli_project.get("ts") == "2026-01-02T12:00:00Z"
                ),
                "switch_ready": ready["ok"],
                "window_state_after_switch": window.get_window(window_dir)["state"],
                "writes_closed_before_open": not window.writes_are_open(window_dir),
                "blocked_write_attempts": gated.blocked_write_attempts,
                "blocked_write_error": blocked_error,
                "counts_before": counts_before,
                "counts_after_blocked_write": counts_after_block,
                "raw_http_blocked_status": raw_blocked.status_code,
                "raw_http_blocked_code": raw_blocked.body.get("code"),
                "counts_after_raw_http_blocked": counts_after_raw,
                "counts_after_cli_read": counts_after_cli,
                "read_snapshot_status": read_probe.status_code,
                "capabilities_cli_recall_imported": cli.returncode == 0,
                "cli_original_timestamp_preserved": cli_project.get("ts") == "2026-01-02T12:00:00Z",
                "entrypoints_reference": "M5a acceptance covers MCP/startup/Fleet/handoff/daily preview; "
                                         "CLI recall on imported data verified here with writes closed",
            })

            # ---- 6. open new writes, backup, post-open changes ---------------
            opened = window.open_writes(window_dir, note="synthetic open after switch")
            manager = RecoveryManager(service.server.service)
            bundle = r.root / "backup-base"
            backup_report = r.timed("backup_bundle", lambda: manager.create_backup_bundle(bundle))
            verified_bundle = r.timed("verify_bundle", lambda: manager.verify_bundle(bundle))
            base_cursor = backup_report["complete_through_audit_rowid"]
            post_ops = r.timed("post_open_operations", lambda: _post_open_operations(
                gated, service, initial_report,
            ))
            r.record("post_open_operations", post_ops)

            # ---- 7. engine failure lexical fallback --------------------------
            semantic = r.timed("engine_lexical_fallback", lambda: service.public.search({
                "query": "public version two",
                "scopes": [{"tenant_id": "local", "scope_id": "global", "scope_type": "global"}],
                "mode": "semantic", "top_k": 5,
            }))
            body = semantic.body if isinstance(semantic.body, dict) else {}
            r.record("engine_failure_lexical_fallback", {
                "ok": (
                    semantic.status_code == 200 and body.get("status") == "degraded"
                    and body.get("retrieval") == "lexical"
                    and any(item.get("key") == "k_pub" and item.get("text") == "public version two"
                            for item in body.get("items", []))
                ),
                "http_status": semantic.status_code,
                "response_status": body.get("status"),
                "retrieval": body.get("retrieval"),
                "item_keys": [item.get("key") for item in body.get("items", [])],
                "new_write_point_preserved": window.get_window(window_dir)["state"] == "open",
            })

            # ---- 8. post-switch backup restore with increments ---------------
            increments = r.timed("export_increments", lambda: export_increments(
                service.server.service, since_audit_rowid=base_cursor,
            ))
            source_cursor = int(service.server.service.db.conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM audit"
            ).fetchone()[0])
            increments_path = r.root / "increments.json"
            increments_path.write_text(json.dumps(increments, ensure_ascii=False, sort_keys=True),
                                       encoding="utf-8")
            staging = r.root / "restore-staging"
            restore = r.timed("restore_to_staging", lambda: manager.restore_to_staging(
                bundle, staging, ledger_path=service.server.service.ledger.path,
                increments=increments_path, expected_final_audit_rowid=source_cursor,
            ))
            staged_view = r.timed("inspect_staging", lambda: _inspect_staged_db(
                staging / "governance.sqlite3", post_ops["memory_ids"],
            ))
            published_home = r.root / "published-home"
            published = r.timed("publish_restored", lambda: manager.publish_restored(staging, published_home))
            r.record("post_switch_backup_restore", {
                "ok": (
                    backup_report["complete_through_audit_rowid"] == base_cursor
                    and verified_bundle["ok"] and restore["verified"]
                    and restore["ledger_replayed"] >= 1 and staged_view["ok"]
                    and published_home.is_dir()
                ),
                "base_audit_rowid": base_cursor,
                "source_final_audit_rowid": source_cursor,
                "increment_counts": restore.get("increments"),
                "ledger_replayed": restore.get("ledger_replayed"),
                "verified": restore["verified"],
                "staged_view": staged_view,
                "published": bool(published),
            })
        finally:
            service.stop()

        # ---- 9. service-down read-only fallback on original + restored DB ----
        original_db = service.db_path
        published_db = r.root / "published-home" / "governance.sqlite3"
        public_list = r.timed("fallback_original", lambda: fallback.fallback_query(
            original_db, token_file=service.token_path, token=service.public_token,
            tenant_id="local", mode="list", limit=50,
        ))
        public_published = fallback.fallback_query(
            published_db, token_file=service.token_path, token=service.public_token,
            tenant_id="local", mode="list", limit=50,
        )
        owner_published = fallback.fallback_query(
            published_db, token_file=service.token_path, token=service.owner_token,
            tenant_id="local", mode="list", limit=50,
        )
        search = fallback.fallback_query(
            published_db, token_file=service.token_path, token=service.public_token,
            tenant_id="local", query="revised", limit=10,
        )
        cli = subprocess.run(
            [sys.executable, "-B", "-m", "migration.baton", "fallback",
             "--db", str(original_db), "--token-file", str(service.token_path),
             "--token", service.public_token, "--mode", "list", "--limit", "50"],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                 "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC"},
            cwd=str(ROOT), text=True, capture_output=True, timeout=20,
        )
        try:
            cli_body = json.loads(cli.stdout)
        except ValueError:
            cli_body = {}
        public_keys = {item["key"] for item in public_list["items"]}
        published_public_keys = {item["key"] for item in public_published["items"]}
        owner_keys = {item["key"] for item in owner_published["items"]}
        r.record("post_switch_fallback", {
            "ok": (
                public_keys == {"post_open", "k_pub", "k_proj"}
                and published_public_keys == {"post_open", "k_pub", "k_proj"}
                and {"post_open", "k_pub", "k_proj", "post_toggle", "k_priv", "k_mix"} <= owner_keys
                and "k_eq" not in owner_keys and "k_future" not in owner_keys
                and "k_exp" not in owner_keys
                and [item["key"] for item in search["items"]] == ["post_open"]
                and search["items"][0]["text"] == "post open revised value"
                and public_list["writes_supported"] is False
                and public_list["legacy_source_used"] is False
                and cli.returncode == 0 and cli_body.get("ok") is True
            ),
            "public_effective_keys": sorted(public_keys),
            "published_public_effective_keys": sorted(published_public_keys),
            "published_owner_effective_keys": sorted(owner_keys),
            "search_keys": [item["key"] for item in search["items"]],
            "writes_supported": public_list["writes_supported"],
            "legacy_source_used": public_list["legacy_source_used"],
            "cli_fallback_ok": cli.returncode == 0 and cli_body.get("ok") is True,
        })

        # ---- 10. failure boundary decisions --------------------------------
        decisions = {
            "before_open": window.failure_decision(phase="before_open", kind="service"),
            "after_open_service": window.failure_decision(phase="after_open", kind="service"),
            "after_open_engine": window.failure_decision(phase="after_open", kind="engine"),
            "uncertain_governance": window.failure_decision(
                phase="uncertain", kind="governance", governance_uncertain=True,
                writes_maybe_accepted=True,
            ),
        }
        r.record("failure_boundary_decisions", {
            "ok": (
                decisions["before_open"]["action"] == "abort_and_restore_old"
                and decisions["after_open_service"]["action"]
                == "keep_new_write_point_with_compatible_fallback"
                and decisions["after_open_service"]["forbid_old_db_switch"] is True
                and decisions["after_open_engine"]["lexical_fallback"] is True
                and decisions["uncertain_governance"]["action"]
                == "pause_uncertain_reads_and_writes"
                and decisions["uncertain_governance"]["assume_post_open_if_writes_possible"] is True
                and decisions["uncertain_governance"]["replay"]
                == ["later_changes", "deletes", "permission_changes"]
            ),
            "decisions": decisions,
        })

        # ---- 11. isolation / completeness ----------------------------------
        final_hashes = source_hashes(fixture["source"])
        isolation_ok = (
            final_hashes == initial_hashes
            and str(r.root).startswith(str(pathlib.Path(tempfile.gettempdir())))
            and not any(str(r.root).startswith("/Volumes") for _ in [0])
        )
        r.record("isolation_and_retirement_inputs", {
            "ok": isolation_ok,
            "synthetic_only": True,
            "legacy_sources_unchanged_sha256": final_hashes == initial_hashes,
            "tempdir_isolated": str(r.root).startswith(str(pathlib.Path(tempfile.gettempdir()))),
            "service_bind": "127.0.0.1 loopback only",
            "old_implementation_retirement": "old JSONL remains read-only backup; no new writes; "
                                             "M6 retains report and controlled backup",
        })
        scenarios_ok = all(value.get("ok") is True for value in r.scenarios.values())
        total_ms = round((time.perf_counter() - r.started) * 1000, 2)
        report = {
            "schema_version": 1,
            "milestone": "M5b",
            "synthetic_only": True,
            "generated_at": utcnow(),
            "ok": scenarios_ok,
            "isolation": {
                "synthetic_only": True,
                "temporary_directory_isolated": True,
                "loopback_service_only": True,
                "production_baton_untouched": True,
                "legacy_sources_unchanged": final_hashes == initial_hashes,
            },
            "total_duration_ms": total_ms,
            "steps_ms": r.steps_ms,
            "space": {
                "peak_bytes": r.space_peak,
                "peak_mib": round(r.space_peak / (1024 * 1024), 3),
                "samples": r.space_samples,
            },
            "scenarios": r.scenarios,
        }
    finally:
        r.cleanup()
    return report


def _post_open_operations(gated, service: ServiceHarness, report: dict) -> dict:
    created = gated.create_memory({
        "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
        "key": "post_open", "category": "lesson", "text": "post open initial value",
        "visibility": "public",
        "source": {"source_id": "src-post-open", "source_type": "human"},
    }, idempotency_key="m5b-post-create")
    replay = service.owner.create_memory({
        "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
        "key": "post_open", "category": "lesson", "text": "post open initial value",
        "visibility": "public",
        "source": {"source_id": "src-post-open", "source_type": "human"},
    }, idempotency_key="m5b-post-create")
    memory_id = created.body.get("memory_id") if isinstance(created.body, dict) else None
    revised = gated.revise_memory(str(memory_id), {
        "expected_revision": 1, "text": "post open revised value", "reason": "post open update",
    }, idempotency_key="m5b-post-revise")
    toggle = gated.create_memory({
        "scope": {"tenant_id": "local", "scope_id": "global", "scope_type": "global"},
        "key": "post_toggle", "category": "preference", "text": "post open toggle value",
        "visibility": "public",
        "source": {"source_id": "src-post-toggle", "source_type": "human"},
    }, idempotency_key="m5b-post-toggle-create")
    toggle_id = toggle.body.get("memory_id") if isinstance(toggle.body, dict) else None
    privatized = gated.set_visibility(str(toggle_id), {
        "visibility": "private", "expected_revision": 1, "reason": "post open permission change",
    }, idempotency_key="m5b-post-toggle-private")
    global_streams = {item["key"]: item for item in report["streams"]
                      if item["scope_type"] == "global"}
    by_key = {key: item["memory_id"] for key, item in global_streams.items()}
    deleted = gated.delete_memory(
        by_key["k_eq"], expected_revision=global_streams["k_eq"]["revision_count"],
        reason="post open delete test", idempotency_key="m5b-post-delete-k-eq",
    )
    revoked = gated.revoke_memory(by_key["k_future"], {
        "expected_revision": 1, "reason": "post open revoke test",
    }, idempotency_key="m5b-post-revoke-k-future")
    projection = service.owner.get_memory(str(memory_id)).body
    toggle_projection = service.owner.get_memory(str(toggle_id)).body
    deleted_projection = service.owner.get_memory(by_key["k_eq"]).body
    revoked_projection = service.owner.get_memory(by_key["k_future"]).body
    ok = (
        created.status_code == 201 and replay.replayed
        and revised.status_code == 201 and revised.body.get("revision") == 2
        and toggle.status_code == 201 and privatized.status_code == 200
        and deleted.status_code == 200 and revoked.status_code == 200
        and projection.get("status") == "ok" and projection.get("revision") == 2
        and projection.get("text") == "post open revised value"
        and toggle_projection.get("visibility") == "private"
        and deleted_projection.get("status") == "empty"
        and deleted_projection.get("reason") == "memory_deleted"
        and revoked_projection.get("status") == "empty"
        and revoked_projection.get("reason") == "memory_revoked"
    )
    return {
        "ok": ok,
        "create_status": created.status_code,
        "retry_replayed": replay.replayed,
        "revise_status": revised.status_code,
        "revise_revision": revised.body.get("revision"),
        "visibility_change_status": privatized.status_code,
        "delete_status": deleted.status_code,
        "revoke_status": revoked.status_code,
        "read_revision": projection.get("revision"),
        "read_text": projection.get("text"),
        "toggle_visibility": toggle_projection.get("visibility"),
        "deleted_reason": deleted_projection.get("reason"),
        "revoked_reason": revoked_projection.get("reason"),
        "memory_ids": {
            "post_open": memory_id, "post_toggle": toggle_id,
            "k_eq": by_key["k_eq"], "k_future": by_key["k_future"],
        },
    }


def _inspect_staged_db(db_path: pathlib.Path, memory_ids: dict) -> dict:
    uri = "file:" + urllib.parse.quote(str(db_path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        def memory_row(memory_id: str):
            return conn.execute(
                "SELECT m.projection_status, m.deleted_at, m.current_revision, r.text, r.visibility, r.status"
                " FROM memories m JOIN revisions r ON r.memory_id = m.memory_id"
                " AND r.revision = m.current_revision WHERE m.memory_id = ?",
                (memory_id,),
            ).fetchone()

        post = memory_row(memory_ids["post_open"])
        toggle = memory_row(memory_ids["post_toggle"])
        deleted = memory_row(memory_ids["k_eq"])
        revoked = memory_row(memory_ids["k_future"])
        view = {
            "post_open_text": post["text"] if post else None,
            "post_open_revision": post["current_revision"] if post else None,
            "post_toggle_visibility": toggle["visibility"] if toggle else None,
            "k_eq_deleted": bool(deleted and deleted["deleted_at"]),
            "k_future_projection_status": revoked["projection_status"] if revoked else None,
        }
        view["ok"] = (
            view["post_open_text"] == "post open revised value"
            and view["post_open_revision"] == 2
            and view["post_toggle_visibility"] == "private"
            and view["k_eq_deleted"] is True
            and view["k_future_projection_status"] == "revoked"
        )
        return view
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "eval" / "acceptance" / "migration-rehearsal.json"))
    args = parser.parse_args(argv)
    report = run(pathlib.Path(args.out))
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "ok": report["ok"],
        "out": str(out),
        "total_ms": report.get("total_duration_ms"),
        "peak_space_bytes": report["space"]["peak_bytes"],
        "scenarios": {name: value.get("ok") for name, value in report["scenarios"].items()},
    }, ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

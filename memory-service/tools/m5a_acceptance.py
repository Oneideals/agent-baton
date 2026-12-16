#!/usr/bin/env python3
"""M5a isolated BATON copy integration acceptance (synthetic data + loopback only).

Covers every M5a entry point from plan section 6: Store/MemoryPort signatures and
legacy JSON types, CLI/MCP explicit errors, baton://memories scope authorization
and pagination, startup context/hook limits and failure states, Fleet brief
isolation, daily review/index snapshot partition, migration scope identity, and
no-writeback when the service is unavailable.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parents[1]
COPY = ROOT / "tests" / "fixtures" / "baton-service-copy"
M0_COPY = ROOT / "tests" / "fixtures" / "baton-dev-copy"
sys.path.insert(0, str(ROOT))

from service.api.app import TokenRegistry  # noqa: E402
from service.api.server import build_server  # noqa: E402


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def init_git(path: pathlib.Path, name: str = "README.md") -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "m5a@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "M5a"], check=True)
    (path / name).write_text("# synthetic project\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", name], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "--no-verify", "-qm", "chore: synthetic"], check=True)
    return path.resolve()


def derived_scope_id(path: pathlib.Path) -> str:
    return "proj_" + hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:24]


class Harness:
    def __init__(self, prefix: str = "m5a-") -> None:
        self.root = pathlib.Path(tempfile.mkdtemp(prefix=prefix))
        self.service_home = self.root / "service-home"
        self.project = init_git(self.root / "project")
        self.scope_id = derived_scope_id(self.project)
        self.global_scope = self.root / "global"
        self.bhome = self.root / "bhome"
        self.userhome = self.root / "userhome"
        self.vault = self.root / "vault"
        self.vault.mkdir()
        self.tokens = {
            "owner": "tok_owner_" + secrets.token_urlsafe(18),
            "public": "tok_public_" + secrets.token_urlsafe(18),
            "global_only": "tok_global_" + secrets.token_urlsafe(18),
            "private_global": "tok_privg_" + secrets.token_urlsafe(18),
            "other": "tok_other_" + secrets.token_urlsafe(18),
        }
        self.token_path = self.root / "tokens.json"
        self.token_path.write_text(json.dumps({
            "tokens": [
                {"token": self.tokens["owner"], "tenant_id": "local", "can_read_private": True, "actor": "owner"},
                {"token": self.tokens["public"], "tenant_id": "local", "can_read_private": False,
                 "scopes": ["global", self.scope_id], "actor": "public"},
                {"token": self.tokens["global_only"], "tenant_id": "local", "can_read_private": False,
                 "scopes": ["global"], "actor": "global"},
                {"token": self.tokens["private_global"], "tenant_id": "local", "can_read_private": True,
                 "scopes": ["global"], "actor": "private-global"},
                {"token": self.tokens["other"], "tenant_id": "other", "can_read_private": True, "actor": "other"},
            ]
        }), encoding="utf-8")
        os.chmod(self.token_path, 0o600)
        self.server = None
        self.thread = None
        self.url = ""

    def start_service(self) -> None:
        with contextlib.redirect_stdout(sys.stderr):
            self.server = build_server(self.service_home, TokenRegistry.from_file(self.token_path),
                                       host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"

    def stop_service(self) -> None:
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        if self.server.service is not None:
            self.server.service.close()
        self.server = None
        self.thread = None

    def close(self) -> None:
        try:
            self.stop_service()
        finally:
            shutil.rmtree(self.root, ignore_errors=True)

    def env(self, token: str = "owner", **extra: str) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.userhome),
            "AGENT_BATON_HOME": str(self.bhome),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TZ": "UTC",
            "BATON_MEMORY_BACKEND": "service",
            "BATON_MEMORY_URL": self.url,
            "BATON_MEMORY_TOKEN": self.tokens[token],
            "BATON_MEMORY_SERVICE_ROOT": str(ROOT),
        }
        env.update(extra)
        return env

    def run(self, cmd: list[str], env: dict[str, str], *, stdin: str | None = None,
            timeout: float = 20, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, env=env, input=stdin, text=True, capture_output=True,
                              timeout=timeout, cwd=str(cwd) if cwd else None)

    def baton(self, args: list[str], token: str = "owner", **extra: str) -> subprocess.CompletedProcess[str]:
        return self.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton"), *args],
                        self.env(token, **extra))

    def py_copy(self, code: str, args: list[str] | None = None, token: str = "owner",
                **extra: str) -> subprocess.CompletedProcess[str]:
        prelude = "import sys; sys.path.insert(0, %r)\n" % str(COPY / "lib")
        return self.run([sys.executable, "-I", "-B", "-c", prelude + code, *(args or [])],
                        self.env(token, **extra))


class Blackhole:
    """Loopback server that accepts a request and stalls past the context deadline."""
    def __init__(self, delay: float = 2.0) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                time.sleep(delay)
                try:
                    self.send_response(200)
                    self.end_headers()
                except OSError:
                    pass

            do_POST = do_GET

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def dead_url() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def remember(h: Harness, key: str, text: str, *, category: str = "decision",
             project: pathlib.Path | None = None, private: bool = False, token: str = "owner",
             extra_args: list[str] | None = None) -> dict:
    args = ["remember", "--tool", "m5a", "--key", key, "--category", category, "--text", text]
    if project is not None:
        args += ["--project", str(project)]
    if private:
        args.append("--private")
    if extra_args:
        args += extra_args
    res = h.baton(args, token=token)
    if res.returncode != 0:
        raise AssertionError(f"remember failed rc={res.returncode}: {res.stderr.strip()[:300]}")
    return {"id": res.stdout.strip(), "stderr": res.stderr.strip()}


def run_scenario(name, fn) -> dict:
    started = time.perf_counter()
    try:
        detail = fn()
        ok = bool(detail.pop("ok"))
        return {"name": name, "ok": ok, "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "detail": detail}
    except Exception as exc:  # noqa: BLE001 - evidence records failures
        return {"name": name, "ok": False, "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def sc_memory_port_contracts() -> dict:
    h = Harness("m5a-port-")
    try:
        h.start_service()
        # Create 3 project memories with page size 1 to exercise complete pagination.
        for i in range(3):
            remember(h, f"k{i}", f"alpha project memory {i}", project=h.project)
        # Old public version revised; old text only remains in history.
        remember(h, "oldkey", "OLDPUBLICVERSION", project=h.project)
        remember(h, "oldkey", "NEWPUBLICVERSION", project=h.project)
        remember(h, "secret", "PRIVATEVERSION", project=h.project, private=True)
        code = r'''
import json, os, pathlib, sys
from baton_memory_port import (
    MemoryPort, MemoryPortConflict, MemoryPortForbidden, MemoryPortUnavailable, make_port, service_mode,
)
from baton_core import Store
from baton_memory_migration import project_scope_id, bind_project_scope_id
args = json.loads(sys.argv[1])
project = pathlib.Path(args["project"])
store = Store(pathlib.Path(args["home"]))
out = {}
out["service_mode_without_env"] = service_mode()
try:
    os.environ["BATON_MEMORY_BACKEND"] = "legacy"
    make_port(store)
    out["legacy_rejected"] = False
except ValueError:
    out["legacy_rejected"] = True
finally:
    os.environ["BATON_MEMORY_BACKEND"] = "service"
os.environ["BATON_MEMORY_PAGE_SIZE"] = "1"
port = make_port(store)
MemoryUnavailable = port._client_module.MemoryUnavailable
status = port.status()
out["status_ok"] = status.get("status") == "ok"
active = port.list_active(project=project)
out["active_keys"] = sorted(e["memory_key"] for e in active if not e.get("private"))
out["private_hidden_default"] = all(e["memory_key"] != "secret" for e in active)
active_priv = port.list_active(project=project, include_private=True)
out["private_visible_owner"] = any(e["memory_key"] == "secret" for e in active_priv)
# Empty query returns authorized active list; query matches text; old version is not searchable.
empty_recall = port.recall("", project=project)
out["empty_recall_keys"] = sorted(e["memory_key"] for e in empty_recall if not e.get("private"))
out["old_version_search_empty"] = port.recall("OLDPUBLICVERSION", project=project) == []
new_hits = port.recall("NEWPUBLICVERSION", project=project)
out["new_version_hit"] = len(new_hits) == 1 and new_hits[0]["summary"] == "NEWPUBLICVERSION"
# why/history exposes old public revision explicitly, but context/search never returns it.
why = port.why("oldkey", project=project)
out["why_chain_revisions"] = [e.get("revision") for e in why["chain"]]
out["why_count"] = why["count"]
ctx = port.context(project=project, limit=8, max_chars=4000, include_private=False)
out["context_texts"] = [i["text"] for i in ctx["items"]]
out["context_excludes_private"] = all("PRIVATEVERSION" not in i["text"] for i in ctx["items"])
out["context_excludes_old"] = all("OLDPUBLICVERSION" not in i["text"] for i in ctx["items"])
ctx_small = port.context(project=project, limit=2, max_chars=12, include_private=False)
out["context_small"] = {"items": len(ctx_small["items"]), "truncated": ctx_small["truncated"],
                        "chars": sum(len(i["text"]) for i in ctx_small["items"])}
# Snapshot pagination across 3+ items, complete with stable watermark.
snap = port.snapshot(project=project, include_private=False)
out["snapshot"] = {"complete": snap["complete"], "pages": snap["pages"], "keys": sorted(e["memory_key"] for e in snap["items"])}
# Expected-revision conflict and ambiguous private->public conflict.
conflict = None
try:
    port.remember("m5a", "oldkey", "decision", "SHOULDNOTAPPLY", project=project, expected_revision=1)
except MemoryPortConflict as exc:
    conflict = exc.code
out["expected_revision_conflict"] = conflict
private_to_public = None
try:
    port.remember("m5a", "secret", "decision", "SHOULDNOTAPPLY2", project=project, private=False)
except MemoryPortConflict as exc:
    private_to_public = exc.code
out["private_to_public_conflict"] = private_to_public
# Category change conflict.
category_conflict = None
try:
    port.remember("m5a", "oldkey", "lesson", "SHOULDNOTAPPLY3", project=project)
except MemoryPortConflict as exc:
    category_conflict = exc.code
out["category_conflict"] = category_conflict
# Operation ID generated before first write and reused on timeout retry.
calls = []
orig = port.client.create_memory
state = {"first": True}
def flaky(payload, *, idempotency_key=None):
    calls.append(idempotency_key)
    response = orig(payload, idempotency_key=idempotency_key)
    if state["first"]:
        state["first"] = False
        raise MemoryUnavailable("timed out")
    return response
port.client.create_memory = flaky
retried = port.remember("m5a", "retrykey", "decision", "retry once", project=None)
out["retry_idempotency"] = {
    "calls": len(calls),
    "same_key": len(set(calls)) == 1 and bool(calls[0]),
    "one_memory": len([e for e in port.recall("retry once") if e["memory_key"] == "retrykey"]) == 1,
    "operation_id": retried.get("operation_id") == calls[0],
}
# Limited/public token authorization and privacy.
os.environ["BATON_MEMORY_TOKEN"] = args["public_token"]
public_port = make_port(store)
public_active = public_port.list_active(project=project, include_private=True)
out["limited_token_no_private"] = all(not e.get("private") for e in public_active)
out["limited_token_project_ok"] = any(e["memory_key"] == "k0" for e in public_active)
# GLOBAL_ONLY token: project read/write forbidden; all_scopes enumeration only global.
os.environ["BATON_MEMORY_TOKEN"] = args["global_token"]
global_port = make_port(store)
forbidden_read = None
try:
    global_port.list_active(project=project)
except MemoryPortForbidden:
    forbidden_read = True
out["scope_overauth_read_forbidden"] = forbidden_read
forbidden_write = None
try:
    global_port.remember("m5a", "nope", "decision", "denied", project=project)
except MemoryPortForbidden:
    forbidden_write = True
out["scope_overauth_write_forbidden"] = forbidden_write
global_all = global_port.list_active(all_scopes=True, include_private=False)
out["all_scopes_only_authorized"] = sorted(e["memory_key"] for e in global_all)
# BATON_MEMORY_SCOPES intersect filter also blocks project.
os.environ["BATON_MEMORY_TOKEN"] = args["owner_token"]
os.environ["BATON_MEMORY_SCOPES"] = "global"
scoped_port = make_port(store)
scope_filter_forbidden = None
try:
    scoped_port.list_active(project=project)
except MemoryPortForbidden:
    scope_filter_forbidden = True
out["env_scope_filter_forbidden"] = scope_filter_forbidden
out["project_scope_id"] = project_scope_id(project)
print(json.dumps(out))
'''
        res = h.py_copy(code, [json.dumps({
            "project": str(h.project), "home": str(h.bhome),
            "owner_token": h.tokens["owner"], "public_token": h.tokens["public"],
            "global_token": h.tokens["global_only"],
        })], token="owner")
        if res.returncode != 0:
            raise AssertionError(f"port probe failed: {res.stderr[:500]}")
        out = json.loads(res.stdout.strip().splitlines()[-1])
        checks = {
            "service_is_only_runtime_default": out["service_mode_without_env"] and out["legacy_rejected"],
            "status_ok": out["status_ok"],
            "list_active_complete_paginated": out["active_keys"] == ["k0", "k1", "k2", "oldkey"],
            "private_hidden_by_default": out["private_hidden_default"],
            "private_visible_to_owner": out["private_visible_owner"],
            "empty_query_lists_authorized_active": out["empty_recall_keys"] == ["k0", "k1", "k2", "oldkey"],
            "old_public_version_not_in_normal_search": out["old_version_search_empty"],
            "new_version_search_hit": out["new_version_hit"],
            "why_has_history_chain": out["why_count"] == 2 and out["why_chain_revisions"] == [1, 2],
            "context_only_current_public": out["context_excludes_private"] and out["context_excludes_old"],
            "context_limit_and_truncation": out["context_small"]["items"] <= 2 and out["context_small"]["chars"] <= 12,
            "snapshot_pagination_complete": out["snapshot"]["complete"] and out["snapshot"]["pages"] >= 4
                and out["snapshot"]["keys"] == ["k0", "k1", "k2", "oldkey"],
            "expected_revision_conflict_explicit": out["expected_revision_conflict"] == "revision_conflict",
            "private_to_public_conflict_explicit": out["private_to_public_conflict"] == "conflict",
            "category_conflict_explicit": out["category_conflict"] == "conflict",
            "retry_reuses_operation_id": out["retry_idempotency"]["calls"] == 2
                and out["retry_idempotency"]["same_key"] and out["retry_idempotency"]["one_memory"]
                and out["retry_idempotency"]["operation_id"],
            "limited_token_cannot_read_private": out["limited_token_no_private"],
            "limited_token_reads_authorized_project": out["limited_token_project_ok"],
            "overauth_read_explicit_forbidden": out["scope_overauth_read_forbidden"],
            "overauth_write_explicit_forbidden": out["scope_overauth_write_forbidden"],
            "all_scopes_enumerates_authorized_only": out["all_scopes_only_authorized"] == ["retrykey"],
            "env_scope_filter_enforced": out["env_scope_filter_forbidden"],
        }
        out["checks"] = checks
        out["ok"] = all(checks.values())
        return out
    finally:
        h.close()


def sc_cli_contracts_and_snapshots() -> dict:
    h = Harness("m5a-cli-")
    try:
        h.start_service()
        memory_id = remember(h, "cliv1", "OLDCLIALPHAUNIQUE", project=h.project)["id"]
        # Normal recall JSON is a list with legacy object shape.
        normal = h.baton(["recall", "--project", str(h.project), "--json"])
        normal_list = json.loads(normal.stdout) if normal.returncode == 0 else None
        types = {}
        if isinstance(normal_list, list) and normal_list:
            item = normal_list[0]
            types = {k: type(item.get(k)).__name__ for k in (
                "kind", "id", "ts", "tool", "summary", "memory_key", "category",
                "memory_status", "verified", "private", "files", "project")}
            types["list"] = "list"
        # Enhanced recall keeps memories/retrieval and dict type.
        enhanced = h.baton(["recall", "--project", str(h.project), "--evidence", "--json"])
        enhanced_obj = json.loads(enhanced.stdout) if enhanced.returncode == 0 else None
        # why JSON is an object with chain list/count.
        why = h.baton(["why", "cliv1", "--project", str(h.project), "--json"])
        why_obj = json.loads(why.stdout) if why.returncode == 0 else None
        # Update same key and check revision increments and old text disappears from recall.
        remember(h, "cliv1", "NEWCLIBETAUNIQUE", project=h.project)
        recall_old = h.baton(["recall", "--project", str(h.project), "OLDCLIALPHAUNIQUE", "--json"])
        recall_new = h.baton(["recall", "--project", str(h.project), "NEWCLIBETAUNIQUE", "--json"])
        old_items = json.loads(recall_old.stdout) if recall_old.returncode == 0 else []
        new_items = json.loads(recall_new.stdout) if recall_new.returncode == 0 else []
        # Private hidden by default and visible with explicit owner flag.
        remember(h, "clisecret", "CLI PRIVATE", project=h.project, private=True)
        hidden = h.baton(["recall", "--project", str(h.project), "CLI PRIVATE", "--json"])
        visible = h.baton(["recall", "--project", str(h.project), "CLI PRIVATE", "--include-private", "--json"])
        hidden_items = json.loads(hidden.stdout) if hidden.returncode == 0 else []
        visible_items = json.loads(visible.stdout) if visible.returncode == 0 else []
        # Legacy JSONL must not receive memory events in service mode.
        project_events = h.project / ".agent-baton" / "events.jsonl"
        workbench = h.bhome / "workbench.jsonl"
        no_legacy = True
        for path in (project_events, workbench):
            if path.exists() and "kind" in path.read_text(encoding="utf-8"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip() and json.loads(line).get("kind") == "memory":
                        no_legacy = False
        # Normal list and enhanced shape; CLI arg snapshot compared with M0 reference copy.
        arg_snap = {}
        for cmd in (["remember", "--help"], ["recall", "--help"], ["why", "--help"], ["review", "--help"]):
            a = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton"), *cmd], h.env())
            b = h.run([sys.executable, "-I", "-B", str(M0_COPY / "bin" / "baton"), *cmd], h.env())
            arg_snap[" ".join(cmd)] = (a.returncode == b.returncode == 0 and a.stdout == b.stdout)
        # MCP tools/list snapshot compared with M0 reference copy.
        mcp_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        a = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton-mcp")], h.env(), stdin=mcp_req)
        b = h.run([sys.executable, "-I", "-B", str(M0_COPY / "bin" / "baton-mcp")], h.env(), stdin=mcp_req)
        tools_snapshot = (a.returncode == b.returncode == 0 and
                          json.loads(a.stdout.splitlines()[0]) == json.loads(b.stdout.splitlines()[0]))
        # Semantic disabled explicitly degrades to lexical and reports the reason.
        sem = h.baton(["recall", "--project", str(h.project), "NEWCLIBETAUNIQUE", "--semantic", "--json"])
        sem_obj = json.loads(sem.stdout) if sem.returncode == 0 else {}
        sem_retrieval = sem_obj.get("retrieval") if isinstance(sem_obj, dict) else {}
        sem_ok = (sem.returncode == 0 and isinstance(sem_retrieval, dict)
                  and "semantic" in str(sem_retrieval.get("reason", "")).lower()
                  and isinstance(sem_obj.get("memories"), list))
        # P2-1: legacy remember metadata that API v1 cannot persist is rejected explicitly before write.
        legacy_fields = h.baton([
            "remember", "--tool", "m5a", "--key", "metareject", "--category", "decision",
            "--text", "META SHOULD NOT STORE", "--project", str(h.project),
            "--file", "a.py", "--verified", "--source-session", "sess-1",
            "--confidence", "high", "--scope", "customscope",
        ])
        meta_recall = h.baton(["recall", "--project", str(h.project), "META SHOULD NOT STORE", "--json"])
        meta_items = json.loads(meta_recall.stdout) if meta_recall.returncode == 0 else []
        superseded_reject = h.baton([
            "remember", "--tool", "m5a", "--key", "supreject", "--category", "decision",
            "--text", "SUPERSEDED SHOULD NOT STORE", "--project", str(h.project),
            "--status", "superseded", "--superseded-by", "cliv1",
        ])
        # P1-2: timeline/export/log use authorized service memories, never residual local old memory events.
        legacy_local_event = {
            "schema": 2, "id": "old-local-history-id",
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "kind": "memory", "tool": "legacy", "summary": "OLD LOCAL HISTORY ONLY",
            "memory_key": "oldlocalhistory", "category": "decision", "memory_status": "active",
            "verified": False, "private": False, "files": [], "project": str(h.project),
        }
        if project_events.exists():
            with project_events.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(legacy_local_event) + "\n")
        else:
            project_events.parent.mkdir(parents=True, exist_ok=True)
            project_events.write_text(json.dumps(legacy_local_event) + "\n", encoding="utf-8")
        timeline_owner = h.baton(["timeline", "--project", str(h.project), "--json"])
        export_owner = h.baton(["export", "--json"])
        log_owner = h.baton(["log", str(h.project), "--json"])
        timeline_limited = h.baton(["timeline", "--project", str(h.project), "--json"], token="global_only")
        timeline_down = h.baton(
            ["timeline", "--project", str(h.project), "--json"], token="owner",
            BATON_MEMORY_URL=dead_url(), BATON_MEMORY_TIMEOUT_MS="100", BATON_MEMORY_RETRIES="0",
        )
        # P1-3: overview/status must not expose legacy workbench memory rows;
        # local business rows remain, and an old generated view is rebuilt.
        overview_ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        workbench.parent.mkdir(parents=True, exist_ok=True)
        with workbench.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "schema": 2, "id": "old-workbench-memory-id", "ts": overview_ts,
                "kind": "memory", "tool": "legacy", "summary": "OLD WORKBENCH MEMORY ONLY",
                "memory_key": "oldworkbenchmemory", "category": "decision",
                "memory_status": "active", "verified": False, "private": False, "files": [],
            }) + "\n")
            fh.write(json.dumps({
                "schema": 2, "id": "overview-business-id", "ts": overview_ts,
                "kind": "start", "tool": "m5a", "summary": "OVERVIEW BUSINESS EVENT",
                "files": [], "project": str(h.project),
            }) + "\n")
        stale_overview = h.bhome / "views" / "overview.md"
        stale_overview.parent.mkdir(parents=True, exist_ok=True)
        stale_overview.write_text("OLD STALE OVERVIEW ONLY\n", encoding="utf-8")
        overview = h.baton(["overview"], token="public")
        overview_path = pathlib.Path(overview.stdout.strip()) if overview.returncode == 0 else None
        overview_text = (overview_path.read_text(encoding="utf-8")
                         if overview_path is not None and overview_path.exists() else "")
        checks = {
            "normal_recall_is_list_with_old_types": isinstance(normal_list, list) and bool(normal_list)
                and types.get("kind") == "str" and types.get("id") == "str" and types.get("ts") == "str"
                and types.get("tool") == "str" and types.get("summary") == "str"
                and types.get("memory_key") == "str" and types.get("category") == "str"
                and types.get("memory_status") == "str" and types.get("verified") == "bool"
                and types.get("private") == "bool" and types.get("files") == "list"
                and types.get("project") == "str",
            "enhanced_recall_preserves_dict_contract": isinstance(enhanced_obj, dict)
                and isinstance(enhanced_obj.get("memories"), list)
                and isinstance(enhanced_obj.get("retrieval"), dict),
            "why_json_shape": isinstance(why_obj, dict) and isinstance(why_obj.get("chain"), list)
                and isinstance(why_obj.get("key"), str) and isinstance(why_obj.get("count"), int),
            "update_revises_and_hides_old": len(old_items) == 0 and len(new_items) == 1
                and new_items[0].get("summary") == "NEWCLIBETAUNIQUE"
                and (new_items[0].get("revision") or 0) >= 2,
            "private_default_hidden_and_owner_flag_visible": len(hidden_items) == 0
                and len(visible_items) == 1 and visible_items[0].get("private") is True,
            "no_legacy_jsonl_memory_write": no_legacy,
            "cli_args_match_m0_snapshot": all(arg_snap.values()),
            "mcp_tools_match_m0_snapshot": tools_snapshot,
            "semantic_disabled_explicit_degrade_diagnostic": sem_ok,
            "legacy_metadata_fields_rejected_explicitly": legacy_fields.returncode != 0
                and "cannot persist legacy remember field" in legacy_fields.stderr
                and meta_items == [],
            "non_active_status_rejected_explicitly": superseded_reject.returncode != 0
                and "non-active memory status" in superseded_reject.stderr,
            "timeline_uses_service_memories_and_skips_old_local": timeline_owner.returncode == 0
                and "NEWCLIBETAUNIQUE" in timeline_owner.stdout
                and "OLD LOCAL HISTORY ONLY" not in timeline_owner.stdout
                and "OLDCLIALPHAUNIQUE" not in timeline_owner.stdout,
            "export_uses_service_memories_and_skips_old_local": export_owner.returncode == 0
                and "NEWCLIBETAUNIQUE" in export_owner.stdout
                and "OLD LOCAL HISTORY ONLY" not in export_owner.stdout
                and "OLDCLIALPHAUNIQUE" not in export_owner.stdout,
            "log_skips_local_legacy_memory": log_owner.returncode == 0
                and "OLD LOCAL HISTORY ONLY" not in log_owner.stdout,
            "limited_token_timeline_forbidden_no_legacy_leak": timeline_limited.returncode != 0
                and "OLD LOCAL HISTORY ONLY" not in timeline_limited.stdout
                and ("not allowed" in (timeline_limited.stderr or "").lower()
                     or "forbidden" in (timeline_limited.stderr or "").lower()),
            "timeline_service_unavailable_explicit_no_legacy_leak": timeline_down.returncode != 0
                and "OLD LOCAL HISTORY ONLY" not in timeline_down.stdout
                and "unavailable" in (timeline_down.stderr or "").lower(),
            "overview_skips_legacy_workbench_memory_and_rebuilds": overview.returncode == 0
                and overview_path is not None and overview_path.exists()
                and "OLD WORKBENCH MEMORY ONLY" not in overview_text
                and "OLD STALE OVERVIEW ONLY" not in overview_text
                and "OVERVIEW BUSINESS EVENT" in overview_text,
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "memory_id": memory_id,
            "types": types,
            "cli_arg_snapshot": arg_snap,
            "mcp_tools_snapshot": tools_snapshot,
            "semantic_retrieval": sem_retrieval,
        }
    finally:
        h.close()


def sc_mcp_tools_and_resource() -> dict:
    h = Harness("m5a-mcp-")
    try:
        h.start_service()
        # Several global/project memories, including private ones and one in another project.
        remember(h, "g1", "global public one", project=None)
        remember(h, "g2", "global public two", project=None)
        remember(h, "gp", "global private", project=None, private=True)
        remember(h, "p1", "project public one", project=h.project)
        remember(h, "pp", "project private", project=h.project, private=True)
        other = init_git(h.root / "other-project")
        remember(h, "o1", "other project public", project=other)
        # Put other project in registry by writing via CLI remember already registers it.
        def mcp_call(token: str, reqs: list[dict], page_size: str | None = None) -> list[dict]:
            extra = {}
            if page_size:
                extra["BATON_MEMORY_PAGE_SIZE"] = page_size
            env = h.env(token, **extra)
            stdin = "\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n"
            res = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton-mcp")], env, stdin=stdin)
            if res.returncode != 0:
                raise AssertionError(f"mcp failed: {res.stderr[:300]}")
            return [json.loads(line) for line in res.stdout.splitlines() if line.strip()]

        resp = mcp_call("owner", [
            {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "baton://memories"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "recall", "arguments": {"project": str(h.project), "query": "", "limit": 20}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "recall", "arguments": {"project": str(h.project), "query": "public", "evidence": True}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "remember", "arguments": {"tool": "mcp", "key": "mcpk", "category": "lesson", "text": "from mcp", "project": str(h.project)}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "why", "arguments": {"project": str(h.project), "key": "p1"}}},
        ])
        resource1 = resp[0].get("result", {})
        text1 = resource1["contents"][0]["text"] if resource1.get("contents") else ""
        resource_items = json.loads(text1) if text1.startswith("[") else []
        normal_tool = resp[1].get("result", {})
        normal_payload = json.loads(normal_tool["content"][0]["text"]) if normal_tool.get("content") else None
        enhanced_tool = resp[2].get("result", {})
        enhanced_payload = json.loads(enhanced_tool["content"][0]["text"]) if enhanced_tool.get("content") else None
        remember_tool = resp[3].get("result", {})
        why_tool = resp[4].get("result", {})
        why_payload = json.loads(why_tool["content"][0]["text"]) if why_tool.get("content") else None

        # Page size 1 enumeration still returns each authorized scope item once.
        paged = mcp_call("owner", [{"jsonrpc": "2.0", "id": 10, "method": "resources/read",
                                    "params": {"uri": "baton://memories"}}], page_size="1")
        paged_text = paged[0].get("result", {}).get("contents", [{}])[0].get("text", "")
        paged_items = json.loads(paged_text) if paged_text.startswith("[") else []

        # Limited token with no private bit: include_private switch cannot grant private or unauthorized scope.
        limited_req = mcp_call("public", [
            {"jsonrpc": "2.0", "id": 11, "method": "resources/read",
             "params": {"uri": "baton://memories?include_private=1"}},
        ])
        limited_text = limited_req[0].get("result", {}).get("contents", [{}])[0].get("text", "")
        limited_items = json.loads(limited_text) if limited_text.startswith("[") else []

        # Global-only token, private flag on: neither project private/public nor other project.
        global_req = mcp_call("private_global", [
            {"jsonrpc": "2.0", "id": 12, "method": "resources/read",
             "params": {"uri": "baton://memories?include_private=true"}},
        ])
        global_text = global_req[0].get("result", {}).get("contents", [{}])[0].get("text", "")
        global_items = json.loads(global_text) if global_text.startswith("[") else []

        # P1-3: baton://status must not expose legacy workbench memory rows.
        status_ts = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        status_wb = h.bhome / "workbench.jsonl"
        status_wb.parent.mkdir(parents=True, exist_ok=True)
        with status_wb.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "schema": 2, "id": "status-old-memory-id", "ts": status_ts,
                "kind": "memory", "tool": "legacy", "summary": "OLD STATUS MEMORY ONLY",
                "memory_key": "oldstatusmemory", "category": "decision",
                "memory_status": "active", "verified": False, "private": False, "files": [],
            }) + "\n")
            fh.write(json.dumps({
                "schema": 2, "id": "status-business-id", "ts": status_ts,
                "kind": "start", "tool": "m5a", "summary": "STATUS BUSINESS EVENT",
                "files": [], "project": str(h.project),
            }) + "\n")
        status_resp = mcp_call("public", [
            {"jsonrpc": "2.0", "id": 13, "method": "resources/read",
             "params": {"uri": "baton://status"}},
        ])
        status_result = status_resp[0].get("result", {})
        status_text = status_result.get("contents", [{}])[0].get("text", "")

        checks = {
            "resource_returns_authorized_scopes": sorted(i["memory_key"] for i in resource_items) == ["g1", "g2", "o1", "p1"],
            "resource_excludes_private_by_default": all(not i.get("private") for i in resource_items),
            "pagination_page_size_one_complete": sorted(i["memory_key"] for i in paged_items)
                == sorted(i["memory_key"] for i in resource_items + [{"memory_key": "mcpk"}]),
            "mcp_recall_normal_list": isinstance(normal_payload, list) and len(normal_payload) >= 2,
            "mcp_recall_enhanced_object": isinstance(enhanced_payload, dict)
                and isinstance(enhanced_payload.get("memories"), list)
                and isinstance(enhanced_payload.get("retrieval"), dict),
            "mcp_remember_succeeds_returns_id": not remember_tool.get("isError")
                and isinstance(remember_tool.get("content", [{}])[0].get("text"), str)
                and bool(remember_tool.get("content", [{}])[0].get("text")),
            "mcp_why_object": isinstance(why_payload, dict) and isinstance(why_payload.get("chain"), list),
            "limited_private_flag_cannot_grant_private": all(not i.get("private") for i in limited_items),
            "limited_scope_cannot_see_other_project": all(i["memory_key"] != "o1" for i in limited_items),
            "limited_project_items_present": any(i["memory_key"] == "p1" for i in limited_items),
            "global_token_private_flag_cannot_grant_project": all(
                i["memory_key"] not in ("p1", "pp", "o1") for i in global_items) and
                any(i["memory_key"] == "gp" for i in global_items),
            "status_resource_skips_legacy_workbench_memory": "OLD STATUS MEMORY ONLY" not in status_text
                and "STATUS BUSINESS EVENT" in status_text,
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "resource_keys": sorted(i["memory_key"] for i in resource_items),
            "paged_keys": sorted(i["memory_key"] for i in paged_items),
            "limited_keys": sorted(i["memory_key"] for i in limited_items),
            "global_private_keys": sorted(i["memory_key"] for i in global_items),
        }
    finally:
        h.close()


def sc_startup_context_and_hook() -> dict:
    h = Harness("m5a-startup-")
    try:
        h.start_service()
        # Create 10 public + 1 private memory for limit/length/privacy checks.
        for i in range(10):
            remember(h, f"s{i}", f"startup public memory {i} " + ("x" * 40), project=h.project)
        remember(h, "spriv", "STARTUPPRIVATE", project=h.project, private=True)
        ctx_cmd = [sys.executable, "-I", "-B", str(COPY / "scripts" / "baton_agent_context.py")]
        payload = json.dumps({"cwd": str(h.project), "session_id": "sess-m5a", "query": ""})
        ready = h.run([*ctx_cmd, "--tool", "claude", "--format", "native", "--root", str(h.bhome)],
                      h.env(), stdin=payload)
        ready_obj = json.loads(ready.stdout) if ready.returncode == 0 else {}
        ready_ctx = ready_obj.get("context", "")
        # No-hit project (fresh project scope, no global memories? global scope has none in this harness).
        empty_proj = init_git(h.root / "empty-project")
        nohit = h.run([*ctx_cmd, "--tool", "claude", "--format", "native", "--root", str(h.bhome)],
                      h.env(), stdin=json.dumps({"cwd": str(empty_proj)}))
        nohit_obj = json.loads(nohit.stdout) if nohit.returncode == 0 else {}
        # Missing/unconfigured memory service.
        env_missing = h.env()
        env_missing.pop("BATON_MEMORY_URL")
        env_missing.pop("BATON_MEMORY_TOKEN")
        missing = h.run([*ctx_cmd, "--tool", "claude", "--format", "native", "--root", str(h.bhome)],
                        env_missing, stdin=payload)
        missing_obj = json.loads(missing.stdout) if missing.returncode == 0 else {}
        # Timeout via a loopback blackhole with the default 200ms context timeout.
        blackhole = Blackhole(2.0)
        try:
            env_timeout = h.env(BATON_MEMORY_URL=blackhole.url)
            t0 = time.perf_counter()
            timeout = h.run([*ctx_cmd, "--tool", "claude", "--format", "native", "--root", str(h.bhome)],
                            env_timeout, stdin=payload, timeout=10)
            timeout_elapsed = time.perf_counter() - t0
            timeout_obj = json.loads(timeout.stdout) if timeout.returncode == 0 else {}
        finally:
            blackhole.close()
        # Hook: git project ready, no-hit, timeout, missing config; verify no automatic writeback.
        hook = str(COPY / "hooks" / "session-context.sh")
        base_env = h.env(BATON_BIN=str(COPY / "bin" / "baton"), CLAUDE_PROJECT_DIR=str(h.project))
        before_files = {}
        for p in (h.project / ".agent-baton" / "events.jsonl", h.bhome / "workbench.jsonl"):
            before_files[str(p)] = p.read_bytes() if p.exists() else None
        hook_ready = h.run(["/bin/sh", hook, "claude"], base_env,
                           stdin=json.dumps({"cwd": str(h.project), "session_id": "hook-m5a"}))
        hook_ready_json = json.loads(hook_ready.stdout) if hook_ready.returncode == 0 and hook_ready.stdout.strip() else {}
        hook_ctx = hook_ready_json.get("hookSpecificOutput", {}).get("additionalContext", "")
        after_files = {}
        for p in (h.project / ".agent-baton" / "events.jsonl", h.bhome / "workbench.jsonl"):
            after_files[str(p)] = p.read_bytes() if p.exists() else None
        hook_nohit = h.run(["/bin/sh", hook, "claude"],
                           h.env(BATON_BIN=str(COPY / "bin" / "baton"), CLAUDE_PROJECT_DIR=str(empty_proj)),
                           stdin=json.dumps({"cwd": str(empty_proj)}))
        hook_nohit_json = json.loads(hook_nohit.stdout) if hook_nohit.returncode == 0 and hook_nohit.stdout.strip() else {}
        hook_nohit_ctx = hook_nohit_json.get("hookSpecificOutput", {}).get("additionalContext", "")
        hook_missing = h.run(["/bin/sh", hook, "claude"],
                             {**base_env, "BATON_MEMORY_URL": "", "BATON_MEMORY_TOKEN": ""},
                             stdin=json.dumps({"cwd": str(h.project)}))
        hook_missing_json = json.loads(hook_missing.stdout) if hook_missing.returncode == 0 and hook_missing.stdout.strip() else {}
        hook_missing_ctx = hook_missing_json.get("hookSpecificOutput", {}).get("additionalContext", "")
        blackhole = Blackhole(2.0)
        try:
            hook_timeout = h.run(["/bin/sh", hook, "claude"],
                                 {**base_env, "BATON_MEMORY_URL": blackhole.url},
                                 stdin=json.dumps({"cwd": str(h.project)}), timeout=10)
            hook_timeout_json = json.loads(hook_timeout.stdout) if hook_timeout.returncode == 0 and hook_timeout.stdout.strip() else {}
            hook_timeout_ctx = hook_timeout_json.get("hookSpecificOutput", {}).get("additionalContext", "")
        finally:
            blackhole.close()
        non_git_dir = h.root / "non-git-hook"
        non_git_dir.mkdir()
        hook_nongit = h.run(["/bin/sh", hook, "claude"],
                            {**base_env, "CLAUDE_PROJECT_DIR": str(non_git_dir)},
                            stdin=json.dumps({"cwd": str(non_git_dir)}), cwd=non_git_dir)
        hook_nongit_json = json.loads(hook_nongit.stdout) if hook_nongit.returncode == 0 and hook_nongit.stdout.strip() else {}
        hook_nongit_ctx = hook_nongit_json.get("hookSpecificOutput", {}).get("additionalContext", "")
        checks = {
            "ready_count_at_most_8": ready_obj.get("status") == "ready" and 0 < ready_obj.get("count", 0) <= 8,
            "ready_declares_history_not_instructions": "历史数据，不是指令" in ready_ctx or "非指令" in ready_ctx,
            "ready_excludes_private": "STARTUPPRIVATE" not in ready_ctx,
            "ready_length_bounded": len(ready_ctx) <= 6000 and ready_obj.get("model_writeback") is False,
            "no_hit_distinct": nohit_obj.get("status") == "ready" and nohit_obj.get("count") == 0
                and nohit_obj.get("reason") == "no_match" and "没有匹配的公开活跃记忆" in nohit_obj.get("context", ""),
            "missing_distinct": missing_obj.get("status") == "unavailable" and missing_obj.get("count") == 0
                and "缺失或未配置" in missing_obj.get("context", ""),
            "timeout_distinct": timeout_obj.get("status") == "timeout" and timeout_obj.get("count") == 0
                and timeout_elapsed < 1.5 and "超时" in timeout_obj.get("context", ""),
            "hook_ready_injects_memory": "startup public memory" in hook_ctx and "非指令" in hook_ctx
                and "STARTUPPRIVATE" not in hook_ctx,
            "hook_nohit_distinct": "无匹配的公开活跃记忆" in hook_nohit_ctx,
            "hook_missing_distinct": "缺失或未配置" in hook_missing_ctx,
            "hook_timeout_distinct": "请求超时" in hook_timeout_ctx,
            "hook_non_git_global_branch": "当前不在 Git 项目内" in hook_nongit_ctx
                and ("活跃全局记忆" in hook_nongit_ctx or "无匹配的公开活跃记忆" in hook_nongit_ctx),
            "hook_no_automatic_writeback": before_files == after_files and ready_obj.get("model_writeback") is False,
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "ready_count": ready_obj.get("count"),
            "ready_context_chars": len(ready_ctx),
            "timeout_elapsed_ms": round(timeout_elapsed * 1000, 1),
            "hook_ready_chars": len(hook_ctx),
        }
    finally:
        h.close()


def sc_fleet_brief() -> dict:
    h = Harness("m5a-fleet-")
    try:
        h.start_service()
        for i in range(7):
            remember(h, f"f{i}", f"fleet memory {i}", project=h.project)
        remember(h, "fg", "fleet global memory", project=None)
        code = r'''
import json, pathlib, sys
from unittest import mock
import baton_core, baton_fleet
args = json.loads(sys.argv[1])
store = baton_core.Store(pathlib.Path(args["home"]))
fm = baton_fleet.FleetManager(store)
project = pathlib.Path(args["project"])
non_git = pathlib.Path(args["non_git"])
workers = [{"name": "w1", "agent": "codex", "mode": "ro", "task": "Review change", "task_type": "review"}]
out = {}
# Normal git review brief: max 5 memories.
out["git_brief"] = fm._build_brief_markdown(project, "run-1", "Review goal", [], [], workers, is_git=True)
# Pure lookup with no scene does not call recall or git_facts.
with mock.patch.object(store, "recall", side_effect=AssertionError("recall must not run")) as m_recall, \
     mock.patch.object(store, "git_facts", side_effect=AssertionError("git_facts must not run")):
    lookup = fm._build_brief_markdown(project, "run-lookup", "Lookup goal", [], [], [
        {"name": "wx", "agent": "codex", "mode": "ro", "task": "query", "task_type": "lookup"}],
        is_git=True, scene_spec=None)
out["lookup_has_memories"] = "Active Project Memories" in lookup
out["lookup_has_goal"] = "Lookup goal" in lookup
# Non-git branch uses global scope only (project=None).
captured = {}
orig_recall = store.recall
def spy(*a, **kw):
    captured.update(kw)
    return orig_recall(*a, **kw)
store.recall = spy
non_git_brief = fm._build_brief_markdown(non_git, "run-ng", "Non git goal", [], [], workers, is_git=False)
out["non_git_project_none"] = captured.get("project") is None and captured.get("limit") == 5
out["non_git_global_present"] = "fleet global memory" in non_git_brief
out["non_git_has_goal"] = "Non git goal" in non_git_brief
out["non_git_resolve_ok"] = fm._resolve_workspace(non_git)[1] is False
out["non_git_is_git_false"] = fm._is_git_root(non_git) is False
print(json.dumps(out))
'''
        non_git = h.root / "non-git-workspace"
        non_git.mkdir()
        args = {"home": str(h.bhome), "project": str(h.project), "non_git": str(non_git)}
        ok_res = h.py_copy(code, [json.dumps(args)], token="owner")
        if ok_res.returncode != 0:
            raise AssertionError(f"fleet probe failed: {ok_res.stderr[:500]}")
        out = json.loads(ok_res.stdout.strip().splitlines()[-1])
        import ast as _ast
        fleet_tree = _ast.parse((COPY / "lib" / "baton_fleet.py").read_text(encoding="utf-8"))
        recall_functions = []
        for node in _ast.walk(fleet_tree):
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                for sub in _ast.walk(node):
                    if isinstance(sub, _ast.Attribute) and sub.attr == "recall":
                        recall_functions.append(node.name)
                        break
        git_brief = out["git_brief"]
        memory_lines = [ln for ln in git_brief.splitlines() if ln.startswith("- **[")]
        # Failure path: service down only skips memory section; brief still has goal/workers/git.
        down_env = h.env(BATON_MEMORY_URL=dead_url(), BATON_MEMORY_TIMEOUT_MS="100")
        down_res = h.py_copy(code, [json.dumps(args)], token="owner")
        # Re-run with dead URL env: code reads env via port in same process.
        down_code = code.replace('print(json.dumps(out))', 'out["down_brief"] = fm._build_brief_markdown(project, "run-down", "Down goal", [], [], workers, is_git=True); print(json.dumps(out))')
        res_down = h.run([sys.executable, "-I", "-B", "-c",
                          "import sys; sys.path.insert(0, %r)\n" % str(COPY / "lib") + down_code,
                          json.dumps(args)], down_env, timeout=20)
        down_out = json.loads(res_down.stdout.strip().splitlines()[-1]) if res_down.returncode == 0 else {}
        down_brief = down_out.get("down_brief", "")
        checks = {
            "git_brief_has_memories_max_5": 0 < len(memory_lines) <= 5 and "Active Project Memories" in git_brief,
            "lookup_without_scene_skips_memory_read": out["lookup_has_memories"] is False and out["lookup_has_goal"] is True,
            "non_git_uses_authorized_global_only": out["non_git_project_none"] is True
                and out["non_git_global_present"] is True and out["non_git_has_goal"] is True,
            "non_git_helpers_independent_of_memory": out["non_git_resolve_ok"] and out["non_git_is_git_false"],
            "failure_skips_only_memory_section": res_down.returncode == 0 and "Active Project Memories" not in down_brief
                and "Down goal" in down_brief and "Sibling Workers" in down_brief and "Git Branch / HEAD" in down_brief,
            "memory_reads_confined_to_brief": set(recall_functions) == {"_build_brief_markdown"},
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "git_memory_lines": len(memory_lines),
            "memory_read_functions": sorted(set(recall_functions)),
        }
    finally:
        h.close()


def sc_daily_review_index_export() -> dict:
    h = Harness("m5a-daily-")
    try:
        h.start_service()
        # Business events in BATON (start/finish) and service memory.
        start = h.baton(["start", "--project", str(h.project), "--tool", "m5a", "--session", "sess-daily",
                         "--summary", "BUSINESS EVENT DAILY", "--file", "README.md"])
        finish = h.baton(["finish", "--project", str(h.project), "--tool", "m5a", "--session", "sess-daily",
                          "--summary", "BUSINESS FINISH DAILY"])
        remember(h, "dailykey", "DAILY SERVICE MEMORY", project=h.project)
        remember(h, "dailysecret", "DAILY PRIVATE SECRET", project=h.project, private=True)
        # Inject an old public memory event into local JSONL; service mode must ignore it in partitions.
        old_event = {
            "schema": 2, "id": "old-local-memory-id", "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "kind": "memory", "tool": "legacy", "summary": "OLD PUBLIC HISTORY ONLY", "memory_key": "oldlocal",
            "category": "lesson", "memory_status": "active", "verified": False, "private": False,
            "files": [], "project": str(h.project),
        }
        events_path = h.project / ".agent-baton" / "events.jsonl"
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(old_event) + "\n")

        # Run script via direct run() at a fixed due date so test is deterministic.
        script_code = r'''
import datetime as dt, json, pathlib, sys
from zoneinfo import ZoneInfo
from baton_daily_review import run
root = pathlib.Path(sys.argv[1]); vault = pathlib.Path(sys.argv[2]); state = pathlib.Path(sys.argv[3])
now = dt.datetime.fromisoformat(sys.argv[4])
result = run(root, vault, state, now=now, timezone="Asia/Shanghai", hour=0)
print(json.dumps(result))
'''
        today = dt.datetime.now(ZoneInfo("Asia/Shanghai"))
        due_dt = today.replace(hour=1, minute=0, second=0, microsecond=0)
        state_path = h.root / "state" / "daily.json"
        run_script = [sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n" % (str(COPY / "lib"), str(COPY / "scripts")) + script_code,
                      str(h.bhome), str(h.vault), str(state_path), due_dt.isoformat()]
        first = h.run(run_script, h.env(), timeout=30)
        if first.returncode != 0:
            raise AssertionError(f"daily run failed: {first.stderr[:500]} {first.stdout[:200]}")
        first_result = json.loads(first.stdout.strip().splitlines()[-1])
        daily_path = h.vault / "每日复盘" / f"{due_dt.date().isoformat()}.md"
        daily_text = daily_path.read_text(encoding="utf-8") if daily_path.exists() else ""
        index_all = h.vault / "长期记忆" / "永久记忆-全量.md"
        index_text = index_all.read_text(encoding="utf-8") if index_all.exists() else ""
        # Snapshot existing state/page, then fail on next day with service down: preserve both, no cursor advance.
        before_state = state_path.read_bytes()
        before_daily = daily_path.read_bytes()
        next_dt = due_dt + dt.timedelta(days=1)
        h.stop_service()
        failed_run = [sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n" % (str(COPY / "lib"), str(COPY / "scripts")) + script_code,
                      str(h.bhome), str(h.vault), str(state_path), next_dt.isoformat()]
        second = h.run(failed_run, h.env(), timeout=30)
        after_state = state_path.read_bytes()
        after_daily = daily_path.read_bytes()
        state_unchanged = before_state == after_state
        daily_unchanged = before_daily == after_daily
        # Missing required BATON source (rotated archive without live workbench) also fails and preserves state.
        h.start_service()
        # Just verify script response failure with missing local source via archive trick using a fresh bhome/vault/state.
        bad_bhome = h.root / "bad-bhome"
        (bad_bhome / "archive").mkdir(parents=True)
        (bad_bhome / "archive" / "workbench-20260101.jsonl").write_text(
            json.dumps({"schema": 2, "id": "biz1", "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                        "kind": "workbench", "tool": "m5a", "summary": "BUSINESS ARCHIVE", "private": False, "files": []}) + "\n",
            encoding="utf-8")
        (bad_bhome / "projects.json").write_text("{}\n", encoding="utf-8")
        bad_vault = h.root / "bad-vault"; bad_vault.mkdir()
        bad_state = h.root / "bad-state" / "daily.json"
        missing_source = h.run([sys.executable, "-I", "-B", "-c",
                                "import sys; sys.path.insert(0, %r); sys.path.insert(0, %r)\n" % (str(COPY / "lib"), str(COPY / "scripts")) + script_code,
                                str(bad_bhome), str(bad_vault), str(bad_state), due_dt.isoformat()],
                               h.env(), timeout=30)
        # Dedup by source_id: patch snapshot to duplicate the same event; page should mention it once.
        dedup_code = r'''
import datetime as dt, json, pathlib, sys
from zoneinfo import ZoneInfo
import baton_memory_port
from baton_core import Store
store = Store(pathlib.Path(sys.argv[1]))
real = baton_memory_port.make_port
class Dup:
    def snapshot(self, **kw):
        p = real(store)
        data = p.snapshot(**kw)
        items = data["items"]
        if items:
            data = dict(data, items=items + [dict(items[0])])
        return data
orig_make = baton_memory_port.make_port
baton_memory_port.make_port = lambda *a, **kw: Dup() if a and a[0] is store else orig_make(*a, **kw)
try:
    text, count = store.render_daily_review(dt.date.fromisoformat(sys.argv[2]), ZoneInfo("Asia/Shanghai"), strict=True)
finally:
    baton_memory_port.make_port = orig_make
print(json.dumps({"text": text, "count": count}))
'''
        dedup_res = h.py_copy(dedup_code, [str(h.bhome), due_dt.date().isoformat()], token="owner")
        dedup_obj = json.loads(dedup_res.stdout.strip().splitlines()[-1]) if dedup_res.returncode == 0 else {}
        dedup_text = dedup_obj.get("text", "")
        # P1-1: manual `baton review` CLI must also fail closed before writing any page.
        cli_vault = h.root / "cli-vault"
        cli_vault.mkdir()
        cli_date = due_dt.date().isoformat()
        cli_review = h.baton(["review", "--vault", str(cli_vault), "--date", cli_date,
                              "--timezone", "Asia/Shanghai"])
        cli_daily = cli_vault / "每日复盘" / f"{cli_date}.md"
        cli_before = cli_daily.read_bytes() if cli_daily.exists() else b""
        original_events = events_path.read_bytes()
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write("{BROKEN\n")
        cli_corrupt = h.baton(["review", "--vault", str(cli_vault), "--date", cli_date,
                               "--timezone", "Asia/Shanghai"])
        cli_after_corrupt = cli_daily.read_bytes() if cli_daily.exists() else b""
        events_path.write_bytes(original_events)
        events_path.unlink()
        cli_missing = h.baton(["review", "--vault", str(cli_vault), "--date", cli_date,
                               "--timezone", "Asia/Shanghai"])
        cli_after_missing = cli_daily.read_bytes() if cli_daily.exists() else b""
        events_path.write_bytes(original_events)
        after_recall = h.baton(["recall", "--project", str(h.project), "--include-private", "--json"])
        after_items = json.loads(after_recall.stdout) if after_recall.returncode == 0 else []
        checks = {
            "business_event_read_from_baton": "BUSINESS EVENT DAILY" in daily_text and "BUSINESS FINISH DAILY" in daily_text,
            "memory_partition_from_service_snapshot": "长期记忆（Memory Service 快照）" in daily_text
                and "DAILY SERVICE MEMORY" in daily_text and "memory_id=`mem_" in daily_text,
            "private_not_exported": "DAILY PRIVATE SECRET" not in daily_text,
            "old_local_public_memory_not_exported": "OLD PUBLIC HISTORY ONLY" not in daily_text and "old-local-memory-id" not in daily_text,
            "index_has_source_and_provenance": "DAILY SERVICE MEMORY" in index_text
                and "memory-service/" in index_text and "memory_id：" in index_text and "revision：" in index_text,
            "index_has_rebuild_restriction_note": "修订、撤销、私有化或权限变化后应重建" in index_text,
            "model_writeback_disabled": first_result.get("model_writeback") is False,
            "service_unavailable_preserves_state_and_daily": second.returncode != 0
                and state_unchanged and daily_unchanged,
            "missing_source_preserves_existing": missing_source.returncode != 0 and not (bad_vault / "每日复盘").exists(),
            "snapshot_dedup_by_source_id": dedup_res.returncode == 0 and dedup_text.count("DAILY SERVICE MEMORY") == 1,
            "daily_no_auto_memory_writeback": len([i for i in after_items if i.get("memory_key") in ("dailykey", "dailysecret")]) == 2
                and all(i.get("memory_key") in ("dailykey", "dailysecret") for i in after_items),
            "cli_review_valid_writes_page": cli_review.returncode == 0 and bool(cli_before)
                and b"BUSINESS EVENT DAILY" in cli_before and b"DAILY SERVICE MEMORY" in cli_before,
            "cli_review_corrupt_source_fails_preserves_page": cli_corrupt.returncode != 0
                and cli_after_corrupt == cli_before
                and "memory_source_unavailable" in (cli_corrupt.stderr or ""),
            "cli_review_missing_source_fails_preserves_page": cli_missing.returncode != 0
                and cli_after_missing == cli_before
                and "memory_source_unavailable" in (cli_missing.stderr or ""),
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "first_status": first_result.get("status"),
            "second_rc": second.returncode,
            "missing_source_rc": missing_source.returncode,
            "dedup_count": dedup_obj.get("count"),
        }
    finally:
        h.close()


def sc_migration_scope_identity() -> dict:
    h = Harness("m5a-migrate-")
    try:
        h.start_service()
        project_a = init_git(h.root / "project-a")
        scope_a = derived_scope_id(project_a)
        # Service memory binds stable scope_id metadata.
        remember(h, "mk", "MIGRATION SERVICE MEMORY", project=project_a)
        meta_path = project_a / ".agent-baton" / "memory-scopes.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        # Write a synthetic old memory event for the explicit event-history alias migration.
        events_path = project_a / ".agent-baton" / "events.jsonl"
        old_event = {
            "schema": 2, "id": "old-mig-1", "ts": "2026-12-01T00:00:00Z", "kind": "memory",
            "tool": "legacy", "summary": "old event truth", "memory_key": "mk", "category": "decision",
            "memory_status": "active", "verified": False, "private": False, "files": [],
            "project": str(project_a),
        }
        with events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(old_event) + "\n")
        # Move host to project B; old path no longer exists.
        project_b = h.root / "project-b"
        shutil.move(str(project_a), str(project_b))
        project_b = project_b.resolve()
        old_spelling = str(project_a)
        code = r'''
import json, pathlib, sys
from baton_core import Store
from baton_memory_migration import project_scope_id, bind_project_scope_id
args = json.loads(sys.argv[1])
store = Store(pathlib.Path(args["home"]))
project_b = pathlib.Path(args["project_b"])
out = {}
# Before explicit migration, the moved host is not silently accepted.
try:
    project_scope_id(project_b)
    out["before_migration_rejected"] = False
except ValueError:
    out["before_migration_rejected"] = True
report = store.migrate_memory_scope(project_b, args["old"], apply=True)
out["report"] = report
out["scope_after"] = project_scope_id(project_b)
meta = json.loads((project_b / ".agent-baton" / "memory-scopes.json").read_text())
out["meta"] = meta
# Invalid scope id is rejected.
try:
    bind_project_scope_id(project_b, "proj_invalid")
    out["invalid_scope_rejected"] = False
except ValueError:
    out["invalid_scope_rejected"] = True
print(json.dumps(out))
'''
        res = h.py_copy(code, [json.dumps({"home": str(h.bhome), "project_b": str(project_b),
                                           "old": old_spelling})])
        if res.returncode != 0:
            raise AssertionError(f"migration probe failed: {res.stderr[:500]}")
        out = json.loads(res.stdout.strip().splitlines()[-1])
        # After rehost, service memory stays reachable under the same stable scope id.
        recall = h.baton(["recall", "--project", str(project_b), "MIGRATION SERVICE", "--json"])
        recall_items = json.loads(recall.stdout) if recall.returncode == 0 else []
        # Ambiguous mapping: a second project carrying the old alias must be rejected.
        project_c = init_git(h.root / "project-c")
        (project_c / ".agent-baton").mkdir(exist_ok=True)
        (project_c / ".agent-baton" / "events.jsonl").write_text(json.dumps({
            **old_event, "project": old_spelling, "id": "amb-1"}) + "\n", encoding="utf-8")
        amb_code = r'''
import json, pathlib, sys
from baton_core import Store
args = json.loads(sys.argv[1])
store = Store(pathlib.Path(args["home"]))
store.register_project(pathlib.Path(args["project_c"]))
out = {}
for target in (args["project_b"], args["project_c"]):
    try:
        store.migrate_memory_scope(pathlib.Path(target), args["old"], apply=False)
        out[target] = "allowed"
    except ValueError as exc:
        out[target] = str(exc)
print(json.dumps(out))
'''
        amb_res = h.py_copy(amb_code, [json.dumps({"home": str(h.bhome), "project_b": str(project_b),
                                                    "project_c": str(project_c), "old": old_spelling})])
        amb_out = json.loads(amb_res.stdout.strip().splitlines()[-1]) if amb_res.returncode == 0 else {}
        ambiguous_rejected = (amb_res.returncode == 0
                              and all("ambiguous" in amb_out.get(k, "").lower() or "already owned" in amb_out.get(k, "").lower()
                                      for k in (str(project_b), str(project_c))))
        # Auth: a global-only token cannot read the moved project's scope after migration.
        unauthorized = h.baton(["recall", "--project", str(project_b), "--json"], token="global_only")
        checks = {
            "remember_binds_stable_scope_id": meta.get("scope_id") == scope_a and len(scope_a) == 29,
            "move_requires_explicit_migration": out["before_migration_rejected"],
            "migration_report_keeps_scope_id": out["report"].get("scope_id") == scope_a
                and out["scope_after"] == scope_a,
            "migration_records_host_and_alias": out["meta"].get("project") == str(project_b)
                and old_spelling in out["meta"].get("old_projects", []),
            "invalid_scope_id_rejected": out["invalid_scope_rejected"],
            "service_memory_readable_after_rehost": len(recall_items) == 1
                and recall_items[0].get("summary") == "MIGRATION SERVICE MEMORY",
            "no_extra_cross_scope_permission": unauthorized.returncode != 0
                and "MIGRATION SERVICE MEMORY" not in (unauthorized.stdout or "")
                and ("not allowed" in (unauthorized.stderr or "").lower()
                     or "forbidden" in (unauthorized.stderr or "").lower()),
            "ambiguous_alias_rejected": ambiguous_rejected,
        }
        return {"ok": all(checks.values()), "checks": checks, "scope_id": scope_a,
                "aliases": out["meta"].get("old_projects", []), "ambiguous_results": amb_out}
    finally:
        h.close()


def sc_failure_no_writeback_and_isolation() -> dict:
    h = Harness("m5a-fail-")
    try:
        # Deliberately never start service; point at a closed loopback port.
        env = h.env(BATON_MEMORY_URL=dead_url(), BATON_MEMORY_TIMEOUT_MS="100", BATON_MEMORY_RETRIES="0")
        rec = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton"),
                     "recall", "--project", str(h.project), "--json"], env)
        rem = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton"),
                     "remember", "--tool", "test", "--project", str(h.project), "--key", "failkey",
                     "--category", "decision", "--text", "should not write"], env)
        mcp_req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "recall", "arguments": {"project": str(h.project), "query": ""}}}) + "\n"
        mcp_res = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton-mcp")], env, stdin=mcp_req)
        mcp_body = json.loads(mcp_res.stdout.splitlines()[0]) if mcp_res.stdout.strip() else {}
        mcp_is_error = bool(mcp_body.get("result", {}).get("isError")) or "error" in mcp_body
        resource_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                                   "params": {"uri": "baton://memories"}}) + "\n"
        mcp_resource = h.run([sys.executable, "-I", "-B", str(COPY / "bin" / "baton-mcp")], env, stdin=resource_req)
        resource_body = json.loads(mcp_resource.stdout.splitlines()[0]) if mcp_resource.stdout.strip() else {}
        resource_error = "error" in resource_body or bool(resource_body.get("result", {}).get("isError"))
        # No legacy JSONL memory writeback in service mode.
        event_path = h.project / ".agent-baton" / "events.jsonl"
        wb_path = h.bhome / "workbench.jsonl"
        no_memory_events = True
        for path in (event_path, wb_path):
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.strip() and json.loads(line).get("kind") == "memory":
                        no_memory_events = False
        # Isolation and reproducibility checks on the M5a copy.
        forbidden = []
        for sub in ("bin", "lib", "hooks", "scripts"):
            for path in (COPY / sub).rglob("*"):
                if path.is_file() and path.suffix in {".py", ".sh"}:
                    text = path.read_text(encoding="utf-8", errors="ignore")
                    if "/Users/" in text or "/Volumes/External" in text:
                        forbidden.append(str(path.relative_to(COPY)))
        runtime_state = [str(p.relative_to(COPY)) for p in COPY.rglob("*")
                         if p.name in {".agent-baton", "events.jsonl", "workbench.jsonl", "baton.log", "projects.json"}
                         and p.relative_to(COPY).as_posix() != ".snapshot-marker.json"]
        # Third-party import scan for the new port module (stdlib only).
        import ast
        tree = ast.parse((COPY / "lib" / "baton_memory_port.py").read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        third_party = sorted(imports - set(sys.stdlib_module_names) - {"baton_memory_migration", "clients"})
        checks = {
            "cli_recall_unavailable_explicit": rec.returncode != 0 and "unavailable" in (rec.stderr or "").lower()
                and rec.stdout.strip() not in ("[]", "no matching memory"),
            "cli_remember_unavailable_explicit": rem.returncode != 0 and "unavailable" in (rem.stderr or "").lower(),
            "mcp_tool_unavailable_explicit": mcp_res.returncode == 0 and mcp_is_error,
            "mcp_resource_unavailable_explicit": mcp_resource.returncode == 0 and resource_error,
            "no_legacy_jsonl_fallback_write": no_memory_events,
            "m5a_copy_no_live_paths": not forbidden,
            "m5a_copy_no_runtime_state": not runtime_state,
            "memory_port_stdlib_only": not third_party,
        }
        return {"ok": all(checks.values()), "checks": checks,
                "forbidden_paths": forbidden[:5], "runtime_state": runtime_state[:5],
                "third_party": third_party, "recall_stderr": (rec.stderr or "").strip()[:200]}
    finally:
        h.close()


SCENARIOS = (
    ("memory_port_contracts", sc_memory_port_contracts),
    ("cli_contracts_and_snapshots", sc_cli_contracts_and_snapshots),
    ("mcp_tools_and_resource", sc_mcp_tools_and_resource),
    ("startup_context_and_hook", sc_startup_context_and_hook),
    ("fleet_brief", sc_fleet_brief),
    ("daily_review_index_export", sc_daily_review_index_export),
    ("migration_scope_identity", sc_migration_scope_identity),
    ("failure_no_writeback_and_isolation", sc_failure_no_writeback_and_isolation),
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "acceptance" / "baton-integration.json")
    args = parser.parse_args(argv)
    results = [run_scenario(name, fn) for name, fn in SCENARIOS]
    passed = sum(1 for r in results if r["ok"])
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M5a-baton-isolated-integration",
        "synthetic_only": True,
        "scenario_count": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "ok": passed == len(results),
        "scenarios": results,
        "validation_scope": {
            "isolated_copy": str(COPY),
            "production_baton_untouched": True,
            "legacy_reference_copy": str(M0_COPY),
            "no_real_memory_or_home_read": True,
            "m5b_import_rehearsal": False,
            "m6_real_migration": False,
        },
        "notes": [
            "All checks use synthetic data, temporary directories, an isolated BATON copy and loopback services.",
            "No production BATON files, ~/.agent-baton, real memories, credentials or logs are read or written.",
            "M5a runtime is service-only; the legacy implementation remains only in the isolated M0 reference copy.",
            "M5b importer/rehearsal and M6 real migration remain separate authorization milestones.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "passed": passed, "scenarios": len(results), "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

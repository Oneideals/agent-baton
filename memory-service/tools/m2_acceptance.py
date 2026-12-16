#!/usr/bin/env python3
"""M2 independent-service acceptance run on synthetic data.

Starts the loopback HTTP service against temporary ``MEMORY_HOME`` directories
and exercises the Memory API v1, lexical retrieval, context, snapshots, status,
client, CLI and MCP with no retrieval engine configured.  Writes reproducible
evidence to ``eval/acceptance/independent-service.json``.

    python3 -I -B tools/m2_acceptance.py
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clients.cli import main as cli_main  # noqa: E402
from clients.mcp_server import MCPMemoryServer  # noqa: E402
from clients.memory_client import MemoryClient  # noqa: E402
from contracts.schemas import get_schema  # noqa: E402
from contracts.semantics import check_search_semantics  # noqa: E402
from contracts.validate import validate_document  # noqa: E402
from service.api.app import MemoryAPI, TokenConfigError, TokenRegistry  # noqa: E402
from service.api.server import MemoryHTTPServer, build_server  # noqa: E402
from service.domain.service import MemoryService  # noqa: E402

HASH = "sha256:" + "c" * 64
OWNER_TOKEN = "eval-owner-token-0001"
LIMITED_TOKEN = "eval-limited-token-0002"
OTHER_TOKEN = "eval-other-token-0003"
SCOPE = {"tenant_id": "tenant-eval", "scope_id": "proj-atlas", "scope_type": "project"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def payload(**overrides) -> dict:
    base = {
        "scope": dict(SCOPE),
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for the governance store",
        "visibility": "public",
        "source": {"source_id": "src-eval-1", "source_type": "human", "content_hash": HASH},
    }
    base.update(overrides)
    return base


@contextlib.contextmanager
def running(home: pathlib.Path):
    home.mkdir(parents=True, exist_ok=True)
    token_path = home.parent / (home.name + "-tokens.json")
    token_path.write_text(
        json.dumps({
            "tokens": [
                {"token": OWNER_TOKEN, "tenant_id": "tenant-eval", "can_read_private": True, "actor": "owner"},
                {"token": LIMITED_TOKEN, "tenant_id": "tenant-eval", "can_read_private": False,
                 "scopes": ["proj-atlas"], "actor": "limited"},
                {"token": OTHER_TOKEN, "tenant_id": "tenant-other", "can_read_private": True, "actor": "other"},
            ]
        }),
        encoding="utf-8",
    )
    os.chmod(token_path, 0o600)
    tokens = TokenRegistry.from_file(token_path)
    server = build_server(home, tokens, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base_url = f"http://{host}:{port}"
    try:
        yield base_url, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if server.service is not None:
            server.service.close()


def check_search(response_body: dict) -> bool:
    return (
        validate_document(response_body, get_schema("SEARCH_RESPONSE")) == []
        and check_search_semantics(response_body) == []
    )


def scenario(name, fn) -> dict:
    home = pathlib.Path(tempfile.mkdtemp(prefix=f"m2-{name}-"))
    try:
        detail = fn(home)
        ok = bool(detail.pop("ok"))
        return {"name": name, "ok": ok, "detail": detail}
    except Exception as exc:  # noqa: BLE001 - evidence records failures instead of hiding them
        return {"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(home, ignore_errors=True)


def sc_http_write_query_revise(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        created = client.create_memory(payload(text="Atlas uses MySQL for storage"), idempotency_key="c1")
        memory_id = created.body["memory_id"]
        first = client.search({"query": "MySQL", "scopes": [SCOPE]})
        revised = client.revise_memory(
            memory_id,
            {"expected_revision": 1, "text": "Atlas uses PostgreSQL for storage", "reason": "migration"},
            idempotency_key="r1",
        )
        old = client.search({"query": "MySQL", "scopes": [SCOPE]})
        new = client.search({"query": "PostgreSQL", "scopes": [SCOPE]})
        history = client.history(memory_id)
        ok = (
            created.status_code == 201
            and first.status_code == 200 and check_search(first.body) and first.body["status"] == "ok"
            and first.body["items"][0]["memory_id"] == memory_id
            and revised.status_code == 201 and revised.body["revision"] == 2
            and old.status_code == 200 and old.body["status"] == "empty"
            and new.body["status"] == "ok" and new.body["items"][0]["revision"] == 2
            and history.status_code == 200 and len(history.body["revisions"]) == 2
        )
        return {
            "ok": ok,
            "create_status": created.status_code,
            "revise_status": revised.status_code,
            "old_query_status": old.body.get("status"),
            "new_revision": new.body["items"][0]["revision"] if new.body.get("items") else None,
        }


def sc_idempotent_replay(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, server):
        client = MemoryClient(url, OWNER_TOKEN)
        first = client.create_memory(payload(), idempotency_key="dup")
        second = client.create_memory(payload(), idempotency_key="dup")
        revisions = server.service.db.conn.execute("SELECT COUNT(*) FROM revisions").fetchone()[0]
        ok = (
            first.status_code == 201 and second.status_code == 201
            and second.replayed and first.body == second.body and revisions == 1
        )
        return {
            "ok": ok,
            "replayed": second.replayed,
            "same_body": first.body == second.body,
            "revisions": revisions,
        }


def sc_time_semantics(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        client.create_memory(
            payload(text="Database validity boundary note", expires_at="2099-01-02T00:00:00+08:00"),
            idempotency_key="t1",
        )
        instant = client.search({
            "query": "validity boundary",
            "scopes": [SCOPE],
            "as_of": "2099-01-02T00:00:00+08:00",
            "timezone": "Asia/Shanghai",
            "time_intent": "instant",
        })
        date = client.search({
            "query": "validity boundary",
            "scopes": [SCOPE],
            "as_of": "2099-01-02T00:00:00+08:00",
            "timezone": "Asia/Shanghai",
            "time_intent": "date",
        })
        past = client.search({
            "query": "validity boundary", "scopes": [SCOPE], "as_of": "2000-01-01T00:00:00+00:00"
        })
        ok = (
            instant.body["status"] == "ok" and date.body["status"] == "empty"
            and past.body["status"] == "empty"
            and all(check_search(body.body) for body in (instant, date, past))
        )
        return {
            "ok": ok,
            "instant": instant.body["status"],
            "date": date.body["status"],
            "before_recorded": past.body["status"],
        }


def sc_privacy(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, server):
        owner = MemoryClient(url, OWNER_TOKEN)
        limited = MemoryClient(url, LIMITED_TOKEN)
        private = owner.create_memory(
            payload(key="project.private", text="secret launch plan alpha", visibility="private"),
            idempotency_key="p1",
        )
        hidden = limited.search({"query": "secret launch plan", "scopes": [SCOPE]})
        owner_result = owner.search({"query": "secret launch plan", "scopes": [SCOPE]})
        fts_private = server.service.db.conn.execute(
            "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (private.body["memory_id"],)
        ).fetchone()[0]
        public = owner.create_memory(
            payload(key="project.public", text="public launch plan beta"), idempotency_key="p2"
        )
        privatised = owner.set_visibility(
            public.body["memory_id"],
            {"visibility": "private", "expected_revision": 1, "reason": "privacy"},
            idempotency_key="p3",
        )
        after = limited.search({"query": "public launch plan", "scopes": [SCOPE]})
        owner_after = owner.search({"query": "public launch plan", "scopes": [SCOPE]})
        ok = (
            hidden.body["status"] == "empty" and owner_result.body["status"] == "ok"
            and fts_private == 0
            and privatised.status_code == 200 and privatised.body["revision"] == 2
            and after.body["status"] == "empty" and owner_after.body["status"] == "ok"
            and owner_after.body["items"][0]["revision"] == 2
        )
        return {
            "ok": ok,
            "limited_private_status": hidden.body["status"],
            "owner_private_status": owner_result.body["status"],
            "fts_private_rows": fts_private,
            "privatised_revision": privatised.body.get("revision"),
        }


def sc_engine_offline(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        client.create_memory(payload(text="Engine offline lexical fallback item"), idempotency_key="e1")
        hybrid = client.search({"query": "lexical fallback", "scopes": [SCOPE], "mode": "hybrid"})
        semantic_empty = client.search({"query": "nomatchtokenzzz", "scopes": [SCOPE], "mode": "semantic"})
        snapshot = client.snapshot({"scopes": [SCOPE]})
        snapshot_valid = validate_document(snapshot.body, get_schema("SNAPSHOT_RESPONSE")) == []
        ok = (
            hybrid.body["status"] == "degraded" and bool(hybrid.body.get("reason"))
            and hybrid.body["retrieval"] == "lexical" and hybrid.body["items"]
            and semantic_empty.body["status"] == "degraded" and semantic_empty.body["items"] == []
            and snapshot.status_code == 200 and snapshot_valid and snapshot.body["complete"]
            and len(snapshot.body["items"]) == 1
            and check_search(hybrid.body) and check_search(semantic_empty.body)
        )
        return {
            "ok": ok,
            "hybrid": hybrid.body["status"],
            "semantic_miss": semantic_empty.body["status"],
            "snapshot_complete": snapshot.body["complete"],
            "snapshot_items": len(snapshot.body["items"]),
        }


def sc_snapshot_pagination(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        ids = []
        for index in range(3):
            created = client.create_memory(
                payload(key=f"project.item.{index}", text=f"snapshot note {index}"),
                idempotency_key=f"s{index}",
            )
            ids.append(created.body["memory_id"])
        first = client.snapshot({"scopes": [SCOPE], "limit": 2})
        second = client.snapshot({"scopes": [SCOPE], "limit": 2, "cursor": first.body["next_page"]})
        seen = {item["memory_id"] for item in first.body["items"] + second.body["items"]}
        ok = (
            first.body["complete"] is False and first.body.get("next_page")
            and second.body["complete"] is True and len(first.body["items"]) == 2
            and len(second.body["items"]) == 1 and seen == set(ids)
        )
        return {
            "ok": ok,
            "first_complete": first.body["complete"],
            "second_complete": second.body["complete"],
            "total_items": len(seen),
        }


def sc_context_budget(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        client.create_memory(payload(key="project.long", text="y" * 80), idempotency_key="x1")
        response = client.context({"scopes": [SCOPE], "max_chars": 12})
        valid = validate_document(response.body, get_schema("CONTEXT_RESPONSE")) == []
        ok = (
            response.status_code == 200 and valid and response.body["truncated"] is True
            and response.body["generated_by"] == "none"
            and len(response.body["items"][0]["text"]) == 12
        )
        return {
            "ok": ok,
            "truncated": response.body["truncated"],
            "item_chars": len(response.body["items"][0]["text"]) if response.body["items"] else 0,
        }


def sc_governance_unavailable(home):
    service = MemoryService.open(home)
    api = MemoryAPI(service)
    token_file = home / "tokens.json"
    from service.api.app import TokenEntry
    from service.domain.viewer import Viewer

    viewer = Viewer(tenant_id="tenant-eval", can_read_private=True)
    created = api.handle(
        "POST",
        "/v1/memories",
        headers={"Idempotency-Key": "u1"},
        body=payload(),
        viewer=viewer,
    )
    service.close()
    unavailable = api.handle(
        "POST",
        "/v1/search",
        body={"query": "SQLite", "scopes": [SCOPE]},
        viewer=viewer,
    )
    valid = validate_document(unavailable.body, get_schema("ERROR_RESPONSE")) == []
    ok = (
        created.status_code == 201 and unavailable.status_code == 503
        and unavailable.body.get("code") == "dependency_unavailable" and valid
        and "items" not in unavailable.body
    )
    return {
        "ok": ok,
        "create_status": created.status_code,
        "unavailable_status": unavailable.status_code,
        "code": unavailable.body.get("code"),
    }


def sc_client_cli_mcp(home):
    home.mkdir(parents=True, exist_ok=True)
    with running(home) as (url, _server):
        client = MemoryClient(url, OWNER_TOKEN)
        cli_out = io.StringIO()
        with contextlib.redirect_stdout(cli_out):
            cli_code = cli_main([
                "--url", url, "--token", OWNER_TOKEN,
                "create",
                "--scope", "tenant-eval:proj-atlas:project",
                "--key", "project.cli.note",
                "--category", "observation",
                "--text", "CLI PostgreSQL integration note",
                "--source-id", "cli-src-1",
                "--idempotency-key", "cli-c1",
            ])
        cli_created = json.loads(cli_out.getvalue()) if cli_code == 0 else {}
        cli_search_out = io.StringIO()
        with contextlib.redirect_stdout(cli_search_out):
            cli_search_code = cli_main([
                "--url", url, "--token", OWNER_TOKEN,
                "search", "PostgreSQL",
                "--scope", "tenant-eval:proj-atlas:project",
            ])
        cli_found = json.loads(cli_search_out.getvalue()) if cli_search_code == 0 else {}
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "memory_search", "arguments": {"query": "PostgreSQL", "scopes": [SCOPE]}},
            },
        ]
        stdin = io.StringIO("\n".join(json.dumps(line) for line in lines) + "\n")
        stdout = io.StringIO()
        MCPMemoryServer(client, stdin=stdin, stdout=stdout).serve_forever()
        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        mcp_search = json.loads(responses[2]["result"]["content"][0]["text"]) if len(responses) >= 3 else {}
        ok = (
            cli_code == 0 and cli_created.get("revision") == 1
            and cli_search_code == 0 and cli_found.get("status") == "ok"
            and len(responses) == 3 and responses[0]["result"]["serverInfo"]["name"] == "memory-service"
            and mcp_search.get("status") == "ok" and not responses[2]["result"]["isError"]
        )
        return {
            "ok": ok,
            "cli_create_revision": cli_created.get("revision"),
            "cli_search_status": cli_found.get("status"),
            "mcp_tool_count": len(responses[1]["result"]["tools"]) if len(responses) > 1 else 0,
            "mcp_search_status": mcp_search.get("status"),
        }


def sc_security_guards(home):
    home.mkdir(parents=True, exist_ok=True)
    token_path = home / "tokens.json"
    token_path.write_text(
        json.dumps({"tokens": [{"token": OWNER_TOKEN, "tenant_id": "tenant-eval", "can_read_private": True}]}),
        encoding="utf-8",
    )
    os.chmod(token_path, 0o644)
    permissive_rejected = False
    try:
        TokenRegistry.from_file(token_path)
    except TokenConfigError:
        permissive_rejected = True
    os.chmod(token_path, 0o600)
    tokens = TokenRegistry.from_file(token_path)
    non_loopback_rejected = False
    try:
        build_server(home, tokens, host="0.0.0.0", port=0)
    except ValueError:
        non_loopback_rejected = True
    with running(home / "live") as (url, _server):
        owner = MemoryClient(url, OWNER_TOKEN)
        other = MemoryClient(url, OTHER_TOKEN)
        created = owner.create_memory(payload(), idempotency_key="g1")
        cross = other.get_memory(created.body["memory_id"])
        import urllib.error
        import urllib.request

        missing_auth_code = None
        request = urllib.request.Request(url + "/v1/status")
        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            missing_auth_code = exc.code
            exc.read()
        ok = (
            permissive_rejected and non_loopback_rejected
            and created.status_code == 201 and cross.status_code == 404
            and missing_auth_code == 403
        )
        return {
            "ok": ok,
            "token_file_0644_rejected": permissive_rejected,
            "non_loopback_rejected": non_loopback_rejected,
            "cross_tenant_status": cross.status_code,
            "missing_auth_status": missing_auth_code,
        }


SCENARIOS = [
    ("http_write_query_revise", sc_http_write_query_revise),
    ("idempotent_replay_over_http", sc_idempotent_replay),
    ("time_semantics_instant_date", sc_time_semantics),
    ("privacy_visibility_and_index", sc_privacy),
    ("engine_offline_degraded_and_snapshot", sc_engine_offline),
    ("snapshot_pagination", sc_snapshot_pagination),
    ("context_budget", sc_context_budget),
    ("governance_unavailable_503", sc_governance_unavailable),
    ("client_cli_mcp", sc_client_cli_mcp),
    ("security_guards", sc_security_guards),
]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "acceptance" / "independent-service.json")
    args = parser.parse_args(argv)
    results = [scenario(name, fn) for name, fn in SCENARIOS]
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M2-independent-service",
        "ok": all(item["ok"] for item in results),
        "scenarios": results,
        "notes": [
            "Synthetic data only; every scenario runs against a temporary MEMORY_HOME and loopback port.",
            "No retrieval engine is configured (EmptyEngine): basic writes, lexical reads and full snapshots work; semantic/hybrid requests degrade explicitly.",
            "Governance store failure returns 503 dependency_unavailable, never an empty search result.",
            "Runtime uses Python standard library only; no third-party packages are installed or imported.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "scenarios": len(results), "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

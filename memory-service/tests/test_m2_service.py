"""M2 independent service acceptance tests (synthetic data only).

Covers the M2 exit criteria:

* Memory API v1 over loopback HTTP with bearer tokens, Idempotency-Key and
  frozen v1 response schemas/semantics;
* lexical/key-path search, context and complete snapshots with time semantics,
  visibility and governance filtering;
* engine offline still serves reads/writes and complete snapshots; governance
  store offline reports unavailable (never empty);
* lightweight client, standalone CLI and stdlib MCP stdio server.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import socket
import sqlite3
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from clients.cli import main as cli_main
from clients.mcp_server import MCPMemoryServer
from clients.memory_client import MemoryClient, MemoryUnavailable
from contracts.schemas import get_schema
from contracts.semantics import check_search_semantics
from contracts.validate import validate_document
from service.api.app import MemoryAPI, TokenConfigError, TokenRegistry
from service.api.server import MemoryHTTPServer, build_server
from service.domain.service import MemoryService
from service.domain.viewer import Viewer

HASH = "sha256:" + "b" * 64
SCOPE_A = {"tenant_id": "tenant-a", "scope_id": "proj-atlas", "scope_type": "project"}
SCOPE_B = {"tenant_id": "tenant-a", "scope_id": "proj-beacon", "scope_type": "project"}
SCOPE_OTHER_TENANT = {"tenant_id": "tenant-b", "scope_id": "proj-atlas", "scope_type": "project"}
OWNER_TOKEN = "test-token-owner-0000000000000001"
LIMITED_TOKEN = "test-token-limited-000000000000002"
OTHER_TOKEN = "test-token-other-0000000000000003"


def create_payload(**overrides) -> dict:
    payload = {
        "scope": dict(SCOPE_A),
        "key": "project.database",
        "category": "decision",
        "text": "Use SQLite for the governance store",
        "visibility": "public",
        "source": {"source_id": "src-0001", "source_type": "human", "content_hash": HASH},
    }
    payload.update(overrides)
    return payload


class M2Case(unittest.TestCase):
    tokens_enabled = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-m2-")
        self.home = pathlib.Path(self._tmp.name)
        self.service = MemoryService.open(self.home)
        self.tokens = None
        if self.tokens_enabled:
            self.tokens = TokenRegistry([
                self._entry(OWNER_TOKEN, tenant="tenant-a", can_read_private=True),
                self._entry(LIMITED_TOKEN, tenant="tenant-a", can_read_private=False, scopes=["proj-atlas"]),
                self._entry(OTHER_TOKEN, tenant="tenant-b", can_read_private=True),
            ])
        self.api = MemoryAPI(self.service, self.tokens)

    def tearDown(self) -> None:
        try:
            self.service.close()
        finally:
            self._tmp.cleanup()

    @staticmethod
    def _entry(token, *, tenant, can_read_private=False, scopes=None, actor="test"):
        from service.api.app import TokenEntry

        return TokenEntry(
            token=token,
            tenant_id=tenant,
            can_read_private=can_read_private,
            scopes=frozenset(scopes) if scopes is not None else None,
            actor=actor,
        )

    def viewer(self, tenant="tenant-a", can_read_private=True, scopes=None) -> Viewer:
        return Viewer(
            tenant_id=tenant,
            can_read_private=can_read_private,
            scopes=frozenset(scopes) if scopes is not None else None,
            actor="test",
        )

    def create(self, **overrides) -> dict:
        key = overrides.pop("idempotency_key", None)
        payload = create_payload(**overrides)
        result = self.service.create(payload, idempotency_key=key or ("idem-" + str(len(overrides)) + self._counter()))
        self.assertIn(result.status_code, (200, 201), result.body)
        return result.body

    _count = 0

    def _counter(self) -> str:
        type(self)._count += 1
        return str(type(self)._count)

    def assert_schema(self, body: dict, name: str) -> None:
        errors = validate_document(body, get_schema(name))
        self.assertEqual(errors, [], f"{name} schema errors: {errors}")

    def search(self, query, *, viewer=None, **overrides) -> dict:
        payload = {"query": query, "scopes": [dict(SCOPE_A)]}
        payload.update(overrides)
        response = self.api.handle(
            "POST", "/v1/search", body=payload, viewer=viewer or self.viewer()
        )
        self.assertEqual(response.status_code, 200, response.body)
        body = response.body
        self.assert_schema(body, "SEARCH_RESPONSE")
        self.assertEqual(check_search_semantics(body), [], body)
        return body


class RetrievalTest(M2Case):
    def test_lexical_search_returns_authoritative_evidence(self) -> None:
        created = self.create(text="The project uses PostgreSQL 16 on port 5432.")
        body = self.search("PostgreSQL")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["retrieval"], "lexical")
        self.assertEqual(len(body["items"]), 1)
        item = body["items"][0]
        self.assertEqual(item["memory_id"], created["memory_id"])
        self.assertEqual(item["revision"], 1)
        self.assertEqual(item["source_id"], "src-0001")
        self.assertEqual(item["evidence"], [{"source_id": "src-0001", "revision": 1}])
        self.assertGreater(item["score"], 0.0)

    def test_key_path_beats_lexical_and_finds_unindexed_key(self) -> None:
        created = self.create(key="project.api.default_port", text="The service listens on 8080.")
        body = self.search("project.api.default_port")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["items"][0]["memory_id"], created["memory_id"])
        self.assertEqual(body["items"][0]["score"], 1.0)

    def test_cjk_short_query_falls_back_to_like(self) -> None:
        created = self.create(text="订单服务已经切换到 PostgreSQL 16。")
        body = self.search("订单")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["items"][0]["memory_id"], created["memory_id"])
        body_long = self.search("订单服务")
        self.assertEqual(body_long["status"], "ok")
        self.assertEqual(body_long["items"][0]["memory_id"], created["memory_id"])

    def test_scope_isolation_and_category_filter(self) -> None:
        atlas = self.create(key="project.db", text="Atlas uses PostgreSQL.")
        beacon = self.create(scope=dict(SCOPE_B), key="project.db", text="Beacon uses PostgreSQL.")
        atlas_only = self.search("PostgreSQL")
        self.assertEqual([i["memory_id"] for i in atlas_only["items"]], [atlas["memory_id"]])
        both = self.search("PostgreSQL", scopes=[dict(SCOPE_A), dict(SCOPE_B)])
        self.assertEqual({i["memory_id"] for i in both["items"]}, {atlas["memory_id"], beacon["memory_id"]})
        wrong_category = self.search("PostgreSQL", category="lesson")
        self.assertEqual(wrong_category["status"], "empty")

    def test_private_not_in_fts_and_requires_read_permission(self) -> None:
        created = self.create(text="secret launch code alpha", visibility="private")
        fts_count = self.service.db.conn.execute(
            "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (created["memory_id"],)
        ).fetchone()[0]
        self.assertEqual(fts_count, 0)
        hidden = self.search("secret launch code", viewer=self.viewer(can_read_private=False))
        self.assertEqual(hidden["status"], "empty")
        visible = self.search("secret launch code", viewer=self.viewer(can_read_private=True))
        self.assertEqual(visible["status"], "ok")
        self.assertEqual(visible["items"][0]["memory_id"], created["memory_id"])

    def test_revision_supersedes_old_text_in_search(self) -> None:
        created = self.create(text="Use MySQL for the primary database.")
        revised = self.service.revise(
            created["memory_id"],
            {"expected_revision": 1, "text": "Use PostgreSQL for the primary database.", "reason": "migration"},
            idempotency_key="idem-revise-1",
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        self.assertEqual(self.search("MySQL")["status"], "empty")
        body = self.search("PostgreSQL")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["items"][0]["revision"], 2)
        self.assertEqual(body["items"][0]["text"], "Use PostgreSQL for the primary database.")

    def test_revoke_and_delete_hide_from_search(self) -> None:
        revoked = self.create(key="project.revoked", text="revoked database note")
        self.service.revoke(
            revoked["memory_id"],
            {"expected_revision": 1, "reason": "wrong"},
            idempotency_key="idem-revoke",
        )
        self.assertEqual(self.search("revoked database note")["status"], "empty")
        deleted = self.create(key="project.deleted", text="deleted database note")
        self.service.delete(
            deleted["memory_id"], expected_revision=1, reason="erase", idempotency_key="idem-delete"
        )
        self.assertEqual(self.search("deleted database note")["status"], "empty")
        self.assertEqual(
            self.service.db.conn.execute(
                "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (deleted["memory_id"],)
            ).fetchone()[0],
            0,
        )

    def test_privatise_removes_from_shared_fts_but_owner_can_read(self) -> None:
        created = self.create(text="public database note")
        self.service.set_visibility(
            created["memory_id"],
            visibility="private",
            expected_revision=1,
            reason="privacy",
            idempotency_key="idem-priv",
        )
        self.assertEqual(
            self.service.db.conn.execute(
                "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (created["memory_id"],)
            ).fetchone()[0],
            0,
        )
        self.assertEqual(self.search("public database note", viewer=self.viewer(can_read_private=False))["status"], "empty")
        owner = self.search("public database note", viewer=self.viewer(can_read_private=True))
        self.assertEqual(owner["status"], "ok")
        self.assertEqual(owner["items"][0]["revision"], 2)

    def test_recorded_after_as_of_is_invisible(self) -> None:
        self.create(text="database recorded recently")
        self.assertEqual(self.search("database", as_of="2000-01-01T00:00:00+00:00")["status"], "empty")
        future = self.search("database", as_of="2099-01-01T00:00:00+00:00")
        self.assertEqual(future["status"], "ok")

    def test_time_intent_boundary_semantics(self) -> None:
        self.create(text="database boundary note", expires_at="2099-01-02T00:00:00+08:00")
        instant = self.search(
            "database boundary note",
            as_of="2099-01-02T00:00:00+08:00",
            timezone="Asia/Shanghai",
            time_intent="instant",
        )
        self.assertEqual(instant["status"], "ok")
        date_intent = self.search(
            "database boundary note",
            as_of="2099-01-02T00:00:00+08:00",
            timezone="Asia/Shanghai",
            time_intent="date",
        )
        self.assertEqual(date_intent["status"], "empty")
        earlier_date = self.search(
            "database boundary note",
            as_of="2099-01-01T12:00:00+08:00",
            timezone="Asia/Shanghai",
            time_intent="date",
        )
        self.assertEqual(earlier_date["status"], "ok")

    def test_future_valid_from_hides_revision(self) -> None:
        created = self.create(text="old database value")
        revised = self.service.revise(
            created["memory_id"],
            {
                "expected_revision": 1,
                "text": "future database value",
                "reason": "schedule",
                "valid_from": "2099-01-01T00:00:00+00:00",
            },
            idempotency_key="idem-future",
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        self.assertEqual(self.search("future database value")["status"], "empty")

    def test_invalid_time_fields_rejected_with_422_and_receipt(self) -> None:
        bad = self.service.create(
            create_payload(key="project.badtime", event_time="not-a-time"),
            idempotency_key="idem-badtime",
            request_id="req-badtime",
        )
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(bad.body["code"], "invalid_request")
        self.assert_schema(bad.body, "ERROR_RESPONSE")
        replay = self.service.create(
            create_payload(key="project.badtime", event_time="not-a-time"),
            idempotency_key="idem-badtime",
            request_id="req-badtime",
        )
        self.assertEqual(replay.status_code, 422)
        self.assertEqual(replay.body, bad.body)
        self.assertTrue(replay.replayed)
        no_tz = self.service.create(
            create_payload(key="project.badtime.expiry", expires_at="2099-01-01T00:00:00"),
            idempotency_key="idem-badtime2",
        )
        self.assertEqual(no_tz.status_code, 422)
        self.assertEqual(no_tz.body["code"], "invalid_request")

        created = self.create(key="project.revtime", text="valid note")
        bad_revise = self.service.revise(
            created["memory_id"],
            {"expected_revision": 1, "text": "x", "reason": "r", "valid_from": "bad"},
            idempotency_key="idem-badrev",
        )
        self.assertEqual(bad_revise.status_code, 422)
        self.assertEqual(bad_revise.body["code"], "invalid_request")
        reversed_range = self.service.revise(
            created["memory_id"],
            {
                "expected_revision": 1,
                "text": "x",
                "reason": "r",
                "valid_from": "2099-01-02T00:00:00+00:00",
                "valid_to": "2099-01-01T00:00:00+00:00",
            },
            idempotency_key="idem-badrev2",
        )
        self.assertEqual(reversed_range.status_code, 422)
        self.assertEqual(reversed_range.body["code"], "invalid_request")

    def test_corrupt_stored_time_reports_unavailable_not_empty(self) -> None:
        created = self.create(key="project.corrupt", text="corrupt timestamp note")
        self.service.db.conn.execute(
            "UPDATE revisions SET valid_from = 'not-a-time' WHERE memory_id = ?",
            (created["memory_id"],),
        )
        response = self.api.handle(
            "POST",
            "/v1/search",
            body={"query": "corrupt timestamp note", "scopes": [dict(SCOPE_A)]},
            viewer=self.viewer(),
        )
        self.assertEqual(response.status_code, 503, response.body)
        self.assertEqual(response.body["code"], "dependency_unavailable")
        self.assertNotEqual(response.body.get("status"), "empty")

    def test_engine_offline_degrades_with_reason_never_empty(self) -> None:
        self.create(text="PostgreSQL lexical fallback note")
        hybrid = self.search("PostgreSQL", mode="hybrid")
        self.assertEqual(hybrid["status"], "degraded")
        self.assertTrue(hybrid["reason"])
        self.assertEqual(hybrid["retrieval"], "lexical")
        self.assertEqual(hybrid["coverage"], "partial")
        self.assertEqual(hybrid["items"][0]["text"], "PostgreSQL lexical fallback note")
        semantic_miss = self.search("nomatchtokenxyz", mode="semantic")
        self.assertEqual(semantic_miss["status"], "degraded")
        self.assertTrue(semantic_miss["reason"])
        self.assertEqual(semantic_miss["items"], [])

    def test_min_receipt_adds_directly_readable_revision(self) -> None:
        first = self.create(key="project.first", text="alpha one")
        second = self.create(key="project.second", text="beta two")
        body = self.search("nothingmatchesthisquery", min_receipt=second["receipt"])
        self.assertEqual(body["status"], "ok")
        self.assertEqual([i["memory_id"] for i in body["items"]], [second["memory_id"]])
        self.assertNotEqual(first["memory_id"], second["memory_id"])
        prefix = self.search("nothingmatchesthisquery", min_receipt=second["receipt"][:-2])
        self.assertEqual(prefix["status"], "empty")
        wildcard = self.search("nothingmatchesthisquery", min_receipt="%")
        self.assertEqual(wildcard["status"], "empty")

    def test_open_conflict_returns_conflict_without_items(self) -> None:
        first = self.create(key="project.port", text="Default port is 8001.")
        second = self.create(key="project.port.alt", text="Default port is 8002.")
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO conflicts (conflict_id, tenant_id, scope_id, key, detected_at, status)"
            " VALUES ('cfl_1', 'tenant-a', 'proj-atlas', 'project.port', '2026-12-14T00:00:00+00:00', 'open')"
        )
        for index, body in enumerate((first, second), start=1):
            conn.execute(
                "INSERT INTO conflict_claims (conflict_id, memory_id, revision, claim_id, role)"
                " VALUES ('cfl_1', ?, 1, ?, 'candidate')",
                (body["memory_id"], f"clm_c{index}"),
            )
        conn.execute("COMMIT")
        body = self.search("project.port")
        self.assertEqual(body["status"], "conflict")
        self.assertEqual(body["items"], [])
        self.assertEqual(len(body["conflicts"]), 1)
        self.assertEqual(len(body["conflicts"][0]["candidates"]), 2)

    def test_conflict_filters_revoked_deleted_and_invisible_claims(self) -> None:
        first = self.create(key="project.port", text="Default port is 8001 SECRET REVOKED")
        second = self.create(key="project.port.alt", text="Default port is 8002")
        conn = self.service.db.conn
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO conflicts (conflict_id, tenant_id, scope_id, key, detected_at, status)"
            " VALUES ('cfl_filter', 'tenant-a', 'proj-atlas', 'project.port', '2026-12-14T00:00:00+00:00', 'open')"
        )
        for index, body in enumerate((first, second), start=1):
            conn.execute(
                "INSERT INTO conflict_claims (conflict_id, memory_id, revision, claim_id, role)"
                " VALUES ('cfl_filter', ?, 1, ?, 'candidate')",
                (body["memory_id"], f"clm_f{index}"),
            )
        conn.execute("COMMIT")
        self.service.revoke(
            first["memory_id"],
            {"expected_revision": 1, "reason": "wrong"},
            idempotency_key="idem-conflict-revoke",
        )
        body = self.search("project.port")
        self.assertEqual(body["status"], "conflict")
        self.assertEqual(
            [c["memory_id"] for c in body["conflicts"][0]["candidates"]],
            [second["memory_id"]],
        )
        self.assertNotIn("SECRET REVOKED", json.dumps(body))
        self.service.delete(
            second["memory_id"],
            expected_revision=1,
            reason="erase",
            idempotency_key="idem-conflict-delete",
        )
        after = self.search("project.port")
        self.assertNotEqual(after["status"], "conflict")
        self.assertEqual(after["conflicts"], [])

    def test_context_budget_and_query(self) -> None:
        self.create(key="project.long", text="x" * 50)
        short = self.api.handle(
            "POST",
            "/v1/context",
            body={"scopes": [dict(SCOPE_A)], "max_chars": 10},
            viewer=self.viewer(),
        )
        self.assertEqual(short.status_code, 200)
        self.assert_schema(short.body, "CONTEXT_RESPONSE")
        self.assertTrue(short.body["truncated"])
        self.assertEqual(short.body["generated_by"], "none")
        self.assertEqual(len(short.body["items"][0]["text"]), 10)
        queried = self.api.handle(
            "POST",
            "/v1/context",
            body={"scopes": [dict(SCOPE_A)], "query": "project.long", "limit": 1},
            viewer=self.viewer(),
        )
        self.assertEqual(queried.status_code, 200)
        self.assert_schema(queried.body, "CONTEXT_RESPONSE")
        self.assertEqual(queried.body["items"][0]["key"], "project.long")
        self.assertFalse(queried.body["truncated"])

    def test_snapshot_complete_pagination_and_private_filter(self) -> None:
        ids = []
        for index in range(3):
            payload = self.create(key=f"project.item.{index}", text=f"note number {index}")
            ids.append(payload["memory_id"])
        private = self.create(key="project.private", text="private snapshot note", visibility="private")
        first = self.api.handle(
            "POST", "/v1/snapshots", body={"scopes": [dict(SCOPE_A)], "limit": 2}, viewer=self.viewer()
        )
        self.assertEqual(first.status_code, 200, first.body)
        self.assert_schema(first.body, "SNAPSHOT_RESPONSE")
        self.assertFalse(first.body["complete"])
        self.assertEqual(len(first.body["items"]), 2)
        self.assertTrue(first.body["next_page"])
        seen = [item["memory_id"] for item in first.body["items"]]
        cursor = first.body["next_page"]
        while cursor:
            page = self.api.handle(
                "POST",
                "/v1/snapshots",
                body={"scopes": [dict(SCOPE_A)], "limit": 2, "cursor": cursor},
                viewer=self.viewer(),
            )
            self.assertEqual(page.status_code, 200, page.body)
            self.assert_schema(page.body, "SNAPSHOT_RESPONSE")
            seen.extend(item["memory_id"] for item in page.body["items"])
            if page.body["complete"]:
                cursor = None
            else:
                cursor = page.body["next_page"]
        self.assertEqual(set(seen), set(ids) | {private["memory_id"]})
        hidden = self.api.handle(
            "POST",
            "/v1/snapshots",
            body={"scopes": [dict(SCOPE_A)]},
            viewer=self.viewer(can_read_private=False),
        )
        self.assertEqual(hidden.status_code, 200)
        self.assertNotIn(private["memory_id"], {item["memory_id"] for item in hidden.body["items"]})
        self.assertEqual(len(hidden.body["items"]), 3)

    def test_search_rejects_cross_tenant_and_disallowed_scope(self) -> None:
        payload = {"query": "x", "scopes": [dict(SCOPE_OTHER_TENANT)]}
        response = self.api.handle("POST", "/v1/search", body=payload, viewer=self.viewer())
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.body["code"], "forbidden")
        self.assert_schema(response.body, "ERROR_RESPONSE")
        restricted = self.viewer(scopes=["proj-atlas"])
        response2 = self.api.handle(
            "POST", "/v1/search", body={"query": "x", "scopes": [dict(SCOPE_B)]}, viewer=restricted
        )
        self.assertEqual(response2.status_code, 403)

    def test_invalid_search_request_returns_422(self) -> None:
        response = self.api.handle(
            "POST", "/v1/search", body={"query": "", "scopes": [dict(SCOPE_A)]}, viewer=self.viewer()
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.body["code"], "invalid_request")
        self.assert_schema(response.body, "ERROR_RESPONSE")


class ApiDispatcherTest(M2Case):
    tokens_enabled = True

    def auth_headers(self, token=OWNER_TOKEN, **extra) -> dict:
        headers = {"Authorization": f"Bearer {token}"}
        headers.update(extra)
        return headers

    def test_token_file_permissions_and_authentication(self) -> None:
        token_path = self.home / "tokens.json"
        document = {
            "tokens": [
                {"token": OWNER_TOKEN, "tenant_id": "tenant-a", "can_read_private": True, "actor": "owner"}
            ]
        }
        token_path.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(token_path, 0o600)
        registry = TokenRegistry.from_file(token_path)
        api = MemoryAPI(self.service, registry)
        missing = api.handle("GET", "/v1/status")
        self.assertEqual(missing.status_code, 403)
        self.assert_schema(missing.body, "ERROR_RESPONSE")
        wrong = api.handle("GET", "/v1/status", headers={"Authorization": "Bearer test-token-wrong-0000000000000004"})
        self.assertEqual(wrong.status_code, 403)
        ok = api.handle("GET", "/v1/status", headers=self.auth_headers(OWNER_TOKEN))
        self.assertEqual(ok.status_code, 200)
        self.assert_schema(ok.body, "STATUS_RESPONSE")
        os.chmod(token_path, 0o644)
        with self.assertRaises(TokenConfigError):
            TokenRegistry.from_file(token_path)
        weak = self.home / "weak.json"
        weak.write_text(json.dumps({"tokens": [{"token": "short", "tenant_id": "tenant-a"}]}), encoding="utf-8")
        os.chmod(weak, 0o600)
        with self.assertRaises(TokenConfigError):
            TokenRegistry.from_file(weak)

    def test_token_file_rejects_non_boolean_can_read_private(self) -> None:
        for index, value in enumerate(("false", 1, None)):
            token_path = self.home / f"bool-tokens-{index}.json"
            token_path.write_text(
                json.dumps({
                    "tokens": [
                        {
                            "token": OWNER_TOKEN,
                            "tenant_id": "tenant-a",
                            "can_read_private": value,
                        }
                    ]
                }),
                encoding="utf-8",
            )
            os.chmod(token_path, 0o600)
            with self.assertRaises(TokenConfigError):
                TokenRegistry.from_file(token_path)

    def test_token_file_missing_raises_config_error(self) -> None:
        with self.assertRaises(TokenConfigError):
            TokenRegistry.from_file(self.home / "missing-tokens.json")

    def test_retired_token_entry_cannot_authenticate(self) -> None:
        token_path = self.home / "retired-tokens.json"
        document = {
            "tokens": [
                {"token": OWNER_TOKEN, "tenant_id": "tenant-a", "can_read_private": True, "actor": "owner"},
                {
                    "token": "retired-token-abcdefghijklmnop",
                    "tenant_id": "tenant-a",
                    "actor": "retired-role",
                    "retired_at": "2026-12-15T07:55:56.307Z",
                },
            ],
            "retired_roles": [
                {"actor": "retired-role", "retired_at": "2026-12-15T07:55:56.307Z", "retired_reason": "test"},
            ],
        }
        token_path.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(token_path, 0o600)
        registry = TokenRegistry.from_file(token_path)
        self.assertEqual(registry.retired_actors, ["retired-role"])
        api = MemoryAPI(self.service, registry)
        retired = api.handle(
            "GET", "/v1/status",
            headers={"Authorization": "Bearer retired-token-abcdefghijklmnop"},
        )
        self.assertEqual(retired.status_code, 403)
        self.assertEqual(retired.body.get("code"), "forbidden")
        still_valid = api.handle("GET", "/v1/status", headers=self.auth_headers(OWNER_TOKEN))
        self.assertEqual(still_valid.status_code, 200)

    def test_token_file_rejects_malformed_retired_at_and_all_retired(self) -> None:
        malformed = self.home / "malformed-retired.json"
        malformed.write_text(
            json.dumps({
                "tokens": [
                    {"token": OWNER_TOKEN, "tenant_id": "tenant-a", "retired_at": 20261215},
                ]
            }),
            encoding="utf-8",
        )
        os.chmod(malformed, 0o600)
        with self.assertRaises(TokenConfigError):
            TokenRegistry.from_file(malformed)
        all_retired = self.home / "all-retired.json"
        all_retired.write_text(
            json.dumps({
                "tokens": [
                    {"token": OWNER_TOKEN, "tenant_id": "tenant-a", "retired_at": "2026-12-15T00:00:00Z"},
                ]
            }),
            encoding="utf-8",
        )
        os.chmod(all_retired, 0o600)
        with self.assertRaises(TokenConfigError):
            TokenRegistry.from_file(all_retired)

    def test_private_deleted_or_revoked_memory_hidden_from_limited_token(self) -> None:
        headers = self.auth_headers(**{"Idempotency-Key": "idem-private-del"})
        created = self.api.handle(
            "POST",
            "/v1/memories",
            headers=headers,
            body=create_payload(key="project.private.del", text="private deleted note", visibility="private"),
        )
        self.assertEqual(created.status_code, 201, created.body)
        deleted_id = created.body["memory_id"]
        limited = self.auth_headers(LIMITED_TOKEN)
        self.assertEqual(self.api.handle("GET", f"/v1/memories/{deleted_id}", headers=limited).status_code, 404)
        deleted = self.api.handle(
            "DELETE",
            f"/v1/memories/{deleted_id}?expected_revision=1",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-private-del-ok"}),
        )
        self.assertEqual(deleted.status_code, 200, deleted.body)
        self.assertEqual(self.api.handle("GET", f"/v1/memories/{deleted_id}", headers=limited).status_code, 404)

        revoked = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-private-rev"}),
            body=create_payload(key="project.private.rev", text="private revoked note", visibility="private"),
        )
        revoked_id = revoked.body["memory_id"]
        self.assertEqual(
            self.api.handle(
                "POST",
                f"/v1/memories/{revoked_id}/revoke",
                headers=self.auth_headers(**{"Idempotency-Key": "idem-private-rev-ok"}),
                body={"expected_revision": 1, "reason": "revoke"},
            ).status_code,
            200,
        )
        self.assertEqual(self.api.handle("GET", f"/v1/memories/{revoked_id}", headers=limited).status_code, 404)

    def test_limited_token_cannot_mutate_or_publish_private_memory(self) -> None:
        created = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-private-write-create"}),
            body=create_payload(key="project.private.write", text="private write secret", visibility="private"),
        )
        self.assertEqual(created.status_code, 201, created.body)
        memory_id = created.body["memory_id"]
        limited = self.auth_headers(LIMITED_TOKEN)
        self.assertEqual(self.api.handle("GET", f"/v1/memories/{memory_id}", headers=limited).status_code, 404)
        self.assertEqual(
            self.api.handle("GET", f"/v1/memories/{memory_id}/history", headers=limited).status_code, 404
        )
        attempts = [
            ("POST", f"/v1/memories/{memory_id}/revisions",
             self.auth_headers(LIMITED_TOKEN, **{"Idempotency-Key": "idem-limited-rev"}),
             {"expected_revision": 1, "text": "overwrite", "reason": "attempt"}),
            ("POST", f"/v1/memories/{memory_id}/revoke",
             self.auth_headers(LIMITED_TOKEN, **{"Idempotency-Key": "idem-limited-revoke"}),
             {"expected_revision": 1, "reason": "attempt"}),
            ("POST", f"/v1/memories/{memory_id}/visibility",
             self.auth_headers(LIMITED_TOKEN, **{"Idempotency-Key": "idem-limited-vis"}),
             {"visibility": "public", "expected_revision": 1, "reason": "attempt"}),
            ("DELETE", f"/v1/memories/{memory_id}?expected_revision=1&reason=attempt",
             self.auth_headers(LIMITED_TOKEN, **{"Idempotency-Key": "idem-limited-del"}),
             None),
        ]
        for method, path, headers, body in attempts:
            with self.subTest(method=method, path=path):
                response = self.api.handle(method, path, headers=headers, body=body)
                self.assertEqual(response.status_code, 404, response.body)
                self.assertEqual(response.body.get("code"), "not_found")
        owner = self.api.handle("GET", f"/v1/memories/{memory_id}", headers=self.auth_headers())
        self.assertEqual(owner.status_code, 200, owner.body)
        self.assertEqual(owner.body.get("text"), "private write secret")
        self.assertEqual(owner.body.get("visibility"), "private")

    def test_write_endpoints_require_idempotency_and_replay(self) -> None:
        payload = create_payload()
        missing = self.api.handle("POST", "/v1/memories", headers=self.auth_headers(), body=payload)
        self.assertEqual(missing.status_code, 422)
        self.assertEqual(missing.body["code"], "invalid_request")
        created = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-http-create"}),
            body=payload,
        )
        self.assertEqual(created.status_code, 201, created.body)
        self.assert_schema(created.body, "CREATE_MEMORY_RESPONSE")
        self.assertNotIn("Idempotent-Replayed", created.headers)
        replay = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-http-create"}),
            body=payload,
        )
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(replay.body, created.body)
        self.assertEqual(replay.headers.get("Idempotent-Replayed"), "true")
        memory_id = created.body["memory_id"]

        no_key_revise = self.api.handle(
            "POST",
            f"/v1/memories/{memory_id}/revisions",
            headers=self.auth_headers(),
            body={"expected_revision": 1, "text": "Use PostgreSQL", "reason": "change"},
        )
        self.assertEqual(no_key_revise.status_code, 422)
        revised = self.api.handle(
            "POST",
            f"/v1/memories/{memory_id}/revisions",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-http-revise"}),
            body={"expected_revision": 1, "text": "Use PostgreSQL", "reason": "change"},
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        self.assert_schema(revised.body, "CREATE_MEMORY_RESPONSE")
        stale = self.api.handle(
            "POST",
            f"/v1/memories/{memory_id}/revisions",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-http-stale"}),
            body={"expected_revision": 1, "text": "Stale", "reason": "stale"},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.body["code"], "revision_conflict")
        self.assert_schema(stale.body, "ERROR_RESPONSE")

        projection = self.api.handle("GET", f"/v1/memories/{memory_id}", headers=self.auth_headers())
        self.assertEqual(projection.status_code, 200)
        self.assertEqual(projection.body["text"], "Use PostgreSQL")
        history = self.api.handle("GET", f"/v1/memories/{memory_id}/history", headers=self.auth_headers())
        self.assertEqual(history.status_code, 200)
        self.assert_schema(history.body, "HISTORY_RESPONSE")

        missing_query = self.api.handle(
            "DELETE", f"/v1/memories/{memory_id}", headers=self.auth_headers(**{"Idempotency-Key": "idem-del"})
        )
        self.assertEqual(missing_query.status_code, 422)
        deleted = self.api.handle(
            "DELETE",
            f"/v1/memories/{memory_id}?expected_revision=2",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-del-ok"}),
            body=None,
        )
        self.assertEqual(deleted.status_code, 200, deleted.body)
        self.assert_schema(deleted.body, "DELETE_MEMORY_RESPONSE")

    def test_cross_tenant_resources_are_not_found(self) -> None:
        created = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-cross"}),
            body=create_payload(),
        )
        memory_id = created.body["memory_id"]
        other = self.auth_headers(OTHER_TOKEN)
        self.assertEqual(self.api.handle("GET", f"/v1/memories/{memory_id}", headers=other).status_code, 404)
        self.assertEqual(
            self.api.handle("GET", f"/v1/memories/{memory_id}/history", headers=other).status_code, 404
        )
        revise = self.api.handle(
            "POST",
            f"/v1/memories/{memory_id}/revisions",
            headers={**other, "Idempotency-Key": "idem-cross-revise"},
            body={"expected_revision": 1, "text": "hijack", "reason": "x"},
        )
        self.assertEqual(revise.status_code, 404)
        limited = self.auth_headers(LIMITED_TOKEN)
        # LIMITED_TOKEN has tenant-a but only proj-atlas; create a proj-beacon memory as owner.
        beacon = self.api.handle(
            "POST",
            "/v1/memories",
            headers=self.auth_headers(**{"Idempotency-Key": "idem-beacon"}),
            body=create_payload(scope=dict(SCOPE_B), key="project.beacon", text="beacon note"),
        )
        self.assertEqual(beacon.status_code, 201, beacon.body)
        denied = self.api.handle("GET", f"/v1/memories/{beacon.body['memory_id']}", headers=limited)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.body["code"], "forbidden")

    def test_status_shape_and_unavailable_store(self) -> None:
        status = self.api.handle("GET", "/v1/status", headers=self.auth_headers())
        self.assertEqual(status.status_code, 200)
        self.assert_schema(status.body, "STATUS_RESPONSE")
        self.assertEqual(status.body["status"], "ok")
        self.assertTrue(status.body["capabilities"]["governance"])
        self.assertTrue(status.body["capabilities"]["lexical_search"])
        self.assertFalse(status.body["capabilities"]["engine"])
        self.service.close()
        unavailable = self.api.handle(
            "POST",
            "/v1/search",
            headers=self.auth_headers(),
            body={"query": "PostgreSQL", "scopes": [dict(SCOPE_A)]},
        )
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(unavailable.body["code"], "dependency_unavailable")
        self.assert_schema(unavailable.body, "ERROR_RESPONSE")
        self.assertNotIn("empty", json.dumps(unavailable.body))


class HttpAndClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-m2-http-")
        self.home = pathlib.Path(self._tmp.name) / "home"
        self.home.mkdir()
        token_path = pathlib.Path(self._tmp.name) / "tokens.json"
        token_path.write_text(
            json.dumps({
                "tokens": [
                    {"token": OWNER_TOKEN, "tenant_id": "tenant-a", "can_read_private": True, "actor": "owner"},
                    {"token": LIMITED_TOKEN, "tenant_id": "tenant-a", "can_read_private": False,
                     "scopes": ["proj-atlas"], "actor": "limited"},
                    {"token": OTHER_TOKEN, "tenant_id": "tenant-b", "can_read_private": True, "actor": "other"},
                ]
            }),
            encoding="utf-8",
        )
        os.chmod(token_path, 0o600)
        self.tokens = TokenRegistry.from_file(token_path)
        self.server = build_server(self.home, self.tokens, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self.client = MemoryClient(self.base_url, OWNER_TOKEN)

    def tearDown(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
        finally:
            if self.server.service is not None:
                self.server.service.close()
            self._tmp.cleanup()

    def test_http_roundtrip_client_and_replay_header(self) -> None:
        payload = create_payload()
        created = self.client.create_memory(payload, idempotency_key="idem-client-create")
        self.assertEqual(created.status_code, 201, created.body)
        self.assertFalse(created.replayed)
        body = created.body
        memory_id = body["memory_id"]
        replay = self.client.create_memory(payload, idempotency_key="idem-client-create")
        self.assertEqual(replay.status_code, 201)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.body, body)

        found = self.client.search({"query": "SQLite", "scopes": [dict(SCOPE_A)]})
        self.assertEqual(found.status_code, 200)
        self.assertEqual(found.body["status"], "ok")
        self.assertEqual(found.body["items"][0]["memory_id"], memory_id)

        revised = self.client.revise_memory(
            memory_id,
            {"expected_revision": 1, "text": "Use PostgreSQL for the store", "reason": "switch"},
            idempotency_key="idem-client-revise",
        )
        self.assertEqual(revised.status_code, 201, revised.body)
        history = self.client.history(memory_id)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.body["revisions"]), 2)

        context = self.client.context({"scopes": [dict(SCOPE_A)], "query": "PostgreSQL"})
        self.assertEqual(context.status_code, 200)
        self.assertEqual(context.body["generated_by"], "none")
        snapshot = self.client.snapshot({"scopes": [dict(SCOPE_A)]})
        self.assertEqual(snapshot.status_code, 200)
        self.assertTrue(snapshot.body["complete"])
        status = self.client.status()
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.body["status"], "ok")

        deleted = self.client.delete_memory(memory_id, expected_revision=2, reason="erase", idempotency_key="idem-client-delete")
        self.assertEqual(deleted.status_code, 200, deleted.body)
        after = self.client.search({"query": "PostgreSQL", "scopes": [dict(SCOPE_A)]})
        self.assertEqual(after.body["status"], "empty")

    def test_http_unauthorized_and_unreachable(self) -> None:
        request = urllib.request.Request(
            self.base_url + "/v1/status",
            headers={"Authorization": "Bearer test-token-wrong-0000000000000004"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 403)
        parsed = json.loads(caught.exception.read().decode("utf-8"))
        self.assertEqual(parsed["code"], "forbidden")
        self.assertEqual(validate_document(parsed, get_schema("ERROR_RESPONSE")), [])
        # closed port -> explicit unavailability, never an empty result
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        dead = MemoryClient(f"http://127.0.0.1:{port}", OWNER_TOKEN, timeout=0.5)
        with self.assertRaises(MemoryUnavailable):
            dead.status()

    def test_server_refuses_non_loopback(self) -> None:
        with self.assertRaises(ValueError):
            MemoryHTTPServer(("0.0.0.0", 0), self.server.api, self.server.service)
        with self.assertRaises(ValueError):
            build_server(self.home, self.tokens, host="192.168.1.10", port=0)

    def _raw_exchange(self, request: bytes) -> tuple[int, dict, dict]:
        host, port = self.server.server_address[:2]
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(request)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks)
        head, _, body = raw.partition(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        return status, headers, json.loads(body.decode("utf-8"))

    def test_oversized_or_chunked_request_is_rejected_and_connection_closed(self) -> None:
        oversized = (
            b"POST /v1/status HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Length: 999999999\r\n\r\n"
        )
        status, headers, body = self._raw_exchange(oversized)
        self.assertEqual(status, 422)
        self.assertEqual(headers.get("connection"), "close")
        self.assertEqual(body["code"], "invalid_request")
        invalid_length = (
            b"POST /v1/status HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Content-Length: not-a-number\r\n\r\n"
        )
        status2, headers2, body2 = self._raw_exchange(invalid_length)
        self.assertEqual(status2, 422)
        self.assertEqual(headers2.get("connection"), "close")
        self.assertEqual(body2["code"], "invalid_request")
        chunked = (
            b"POST /v1/status HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n"
        )
        status3, headers3, body3 = self._raw_exchange(chunked)
        self.assertEqual(status3, 422)
        self.assertEqual(headers3.get("connection"), "close")
        self.assertEqual(body3["code"], "invalid_request")

    def test_ipv6_loopback_binding(self) -> None:
        try:
            server = build_server(self.home / "v6", self.tokens, host="::1", port=0)
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _, port = server.server_address[:2]
            client = MemoryClient(f"http://[::1]:{port}", OWNER_TOKEN, timeout=5)
            response = client.status()
            self.assertEqual(response.status_code, 200, response.body)
            self.assertEqual(response.body["status"], "ok")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            if server.service is not None:
                server.service.close()

    def test_cli_create_search_status(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main([
                "--url", self.base_url, "--token", OWNER_TOKEN,
                "status",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["status"], "ok")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main([
                "--url", self.base_url, "--token", OWNER_TOKEN,
                "create",
                "--scope", "tenant-a:proj-atlas:project",
                "--key", "project.cli.note",
                "--category", "observation",
                "--text", "CLI created a PostgreSQL note",
                "--source-id", "cli-src-1",
                "--idempotency-key", "idem-cli-create",
            ])
        self.assertEqual(code, 0)
        created = json.loads(out.getvalue())
        self.assertEqual(created["revision"], 1)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main([
                "--url", self.base_url, "--token", OWNER_TOKEN,
                "search", "PostgreSQL",
                "--scope", "tenant-a:proj-atlas:project",
            ])
        self.assertEqual(code, 0)
        found = json.loads(out.getvalue())
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["items"][0]["memory_id"], created["memory_id"])

    def test_mcp_stdio_initialize_list_and_call(self) -> None:
        self.client.create_memory(
            create_payload(key="project.mcp.note", text="MCP PostgreSQL note"),
            idempotency_key="idem-mcp-create",
        )
        lines = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_search",
                    "arguments": {"query": "PostgreSQL", "scopes": [dict(SCOPE_A)]},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_status", "arguments": {}},
            },
        ]
        stdin = io.StringIO("\n".join(json.dumps(line) for line in lines) + "\n")
        stdout = io.StringIO()
        server = MCPMemoryServer(MemoryClient(self.base_url, OWNER_TOKEN), stdin=stdin, stdout=stdout)
        self.assertEqual(server.serve_forever(), 0)
        responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "memory-service")
        tool_names = {tool["name"] for tool in responses[1]["result"]["tools"]}
        self.assertIn("memory_search", tool_names)
        search_payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(search_payload["status"], "ok")
        self.assertFalse(responses[2]["result"]["isError"])
        status_payload = json.loads(responses[3]["result"]["content"][0]["text"])
        self.assertEqual(status_payload["status"], "ok")


class FtsMigrationTest(unittest.TestCase):
    def test_v1_database_backfills_fts_after_upgrade(self) -> None:
        with tempfile.TemporaryDirectory(prefix="memory-service-m2-mig-") as tmp:
            home = pathlib.Path(tmp)
            service = MemoryService.open(home)
            created = service.create(create_payload(text="legacy PostgreSQL note"), idempotency_key="idem-mig")
            self.assertEqual(created.status_code, 201)
            service.close()
            conn = sqlite3.connect(str(home / "governance.sqlite3"))
            try:
                conn.execute("DROP TABLE revision_fts")
                conn.execute("PRAGMA user_version = 1")
                conn.commit()
            finally:
                conn.close()
            reopened = MemoryService.open(home)
            try:
                self.assertTrue(reopened.db.fts_available)
                api = MemoryAPI(reopened)
                response = api.handle(
                    "POST",
                    "/v1/search",
                    body={"query": "PostgreSQL", "scopes": [dict(SCOPE_A)]},
                    viewer=Viewer(tenant_id="tenant-a", can_read_private=True),
                )
                self.assertEqual(response.status_code, 200, response.body)
                self.assertEqual(response.body["status"], "ok")
                self.assertEqual(response.body["items"][0]["memory_id"], created.body["memory_id"])
            finally:
                reopened.close()

    def test_v2_missing_or_empty_fts_is_rebuilt_on_open(self) -> None:
        for index, damage in enumerate(("DROP TABLE revision_fts", "DELETE FROM revision_fts")):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory(
                prefix=f"memory-service-m2-fts-{index}-"
            ) as tmp:
                home = pathlib.Path(tmp)
                service = MemoryService.open(home)
                created = service.create(
                    create_payload(text="self healing PostgreSQL note"),
                    idempotency_key=f"idem-fts-heal-{index}",
                )
                self.assertEqual(created.status_code, 201)
                memory_id = created.body["memory_id"]
                service.close()
                conn = sqlite3.connect(str(home / "governance.sqlite3"))
                try:
                    conn.execute(damage)
                    conn.execute("PRAGMA user_version = 2")
                    conn.commit()
                finally:
                    conn.close()
                reopened = MemoryService.open(home)
                try:
                    self.assertTrue(reopened.db.fts_available)
                    count = reopened.db.conn.execute(
                        "SELECT COUNT(*) FROM revision_fts WHERE memory_id = ?", (memory_id,)
                    ).fetchone()[0]
                    self.assertEqual(count, 1)
                    api = MemoryAPI(reopened)
                    response = api.handle(
                        "POST",
                        "/v1/search",
                        body={"query": "self healing", "scopes": [dict(SCOPE_A)]},
                        viewer=Viewer(tenant_id="tenant-a", can_read_private=True),
                    )
                    self.assertEqual(response.status_code, 200, response.body)
                    self.assertEqual(response.body["status"], "ok")
                    self.assertEqual(response.body["items"][0]["memory_id"], memory_id)
                finally:
                    reopened.close()


if __name__ == "__main__":
    unittest.main()

"""Stdlib MCP stdio server exposing the Memory Service as tools (M2).

Implements the minimal MCP JSON-RPC surface (``initialize``, ``ping``,
``tools/list``, ``tools/call``) over newline-delimited JSON on stdin/stdout.
No third-party MCP SDK or BATON runtime is imported.
"""
from __future__ import annotations

import json
import os
import sys

from clients.memory_client import MemoryClient, MemoryUnavailable

SERVER_INFO = {"name": "memory-service", "version": "0.1.0.dev0"}
DEFAULT_PROTOCOL = "2024-11-05"

SCOPE_SCHEMA = {
    "type": "object",
    "properties": {
        "tenant_id": {"type": "string"},
        "scope_id": {"type": "string"},
        "scope_type": {"type": "string", "enum": ["global", "project", "personal"]},
    },
    "required": ["tenant_id", "scope_id", "scope_type"],
}

TOOLS = [
    {
        "name": "memory_status",
        "description": "Report service health, version and pending backlog.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "memory_search",
        "description": "Search authoritative memory revisions with evidence and time semantics.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scopes": {"type": "array", "items": SCOPE_SCHEMA},
                "top_k": {"type": "integer"},
                "category": {"type": "string"},
                "as_of": {"type": "string"},
                "timezone": {"type": "string"},
                "time_intent": {"type": "string", "enum": ["instant", "date"]},
                "mode": {"type": "string", "enum": ["lexical", "semantic", "hybrid"]},
                "min_receipt": {"type": "string"},
            },
            "required": ["query", "scopes"],
        },
    },
    {
        "name": "memory_context",
        "description": "Build bounded startup/context items without a generative model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scopes": {"type": "array", "items": SCOPE_SCHEMA},
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "max_chars": {"type": "integer"},
                "category": {"type": "string"},
                "as_of": {"type": "string"},
                "timezone": {"type": "string"},
                "time_intent": {"type": "string", "enum": ["instant", "date"]},
            },
            "required": ["scopes"],
        },
    },
    {
        "name": "memory_snapshot",
        "description": "Export a complete, paginated snapshot from the governance store.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scopes": {"type": "array", "items": SCOPE_SCHEMA},
                "limit": {"type": "integer"},
                "cursor": {"type": "string"},
                "category": {"type": "string"},
                "as_of": {"type": "string"},
                "timezone": {"type": "string"},
                "time_intent": {"type": "string", "enum": ["instant", "date"]},
            },
            "required": ["scopes"],
        },
    },
    {
        "name": "memory_create",
        "description": "Create a memory (requires Idempotency-Key semantics).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": SCOPE_SCHEMA,
                "key": {"type": "string"},
                "category": {"type": "string"},
                "text": {"type": "string"},
                "visibility": {"type": "string", "enum": ["public", "private"]},
                "source": {"type": "object"},
                "event_time": {"type": "string"},
                "expires_at": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["scope", "key", "category", "text", "visibility", "source"],
        },
    },
    {
        "name": "memory_revise",
        "description": "Append a revision to an existing memory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "expected_revision": {"type": "integer"},
                "text": {"type": "string"},
                "reason": {"type": "string"},
                "valid_from": {"type": "string"},
                "valid_to": {"type": "string"},
                "occurred_start": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["memory_id", "expected_revision", "text", "reason"],
        },
    },
    {
        "name": "memory_revoke",
        "description": "Revoke a memory terminally.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "expected_revision": {"type": "integer"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["memory_id", "expected_revision", "reason"],
        },
    },
    {
        "name": "memory_delete",
        "description": "Delete a memory and purge its text.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "expected_revision": {"type": "integer"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["memory_id", "expected_revision"],
        },
    },
    {
        "name": "memory_visibility",
        "description": "Change visibility between public and private.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {"type": "string"},
                "visibility": {"type": "string", "enum": ["public", "private"]},
                "expected_revision": {"type": "integer"},
                "reason": {"type": "string"},
                "idempotency_key": {"type": "string"},
            },
            "required": ["memory_id", "visibility", "expected_revision", "reason"],
        },
    },
    {
        "name": "memory_get",
        "description": "Read the current projection of a memory.",
        "inputSchema": {
            "type": "object",
            "properties": {"memory_id": {"type": "string"}},
            "required": ["memory_id"],
        },
    },
    {
        "name": "memory_history",
        "description": "Read the revision history of a memory.",
        "inputSchema": {
            "type": "object",
            "properties": {"memory_id": {"type": "string"}},
            "required": ["memory_id"],
        },
    },
]

TOOL_NAMES = {tool["name"] for tool in TOOLS}


class MCPMemoryServer:
    def __init__(self, client: MemoryClient, stdin=None, stdout=None) -> None:
        self.client = client
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout

    # -- JSON-RPC ----------------------------------------------------------
    def handle_message(self, message: dict):
        if not isinstance(message, dict):
            return self._error(None, -32600, "invalid request")
        has_id = "id" in message
        message_id = message.get("id")
        method = message.get("method")
        if method == "notifications/initialized" or (method or "").startswith("notifications/"):
            return None
        if method == "initialize":
            params = message.get("params") or {}
            protocol = params.get("protocolVersion") or DEFAULT_PROTOCOL
            return self._result(message_id, {
                "protocolVersion": protocol,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            })
        if method == "ping":
            return self._result(message_id, {})
        if method == "tools/list":
            return self._result(message_id, {"tools": TOOLS})
        if method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if name not in TOOL_NAMES:
                return self._error(message_id, -32602, f"unknown tool: {name}")
            if not isinstance(arguments, dict):
                return self._error(message_id, -32602, "arguments must be an object")
            return self._result(message_id, self._call_tool(name, arguments))
        if not has_id:
            return None
        return self._error(message_id, -32601, f"method not found: {method}")

    @staticmethod
    def _result(message_id, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    @staticmethod
    def _error(message_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": message}}

    def _call_tool(self, name: str, arguments: dict) -> dict:
        try:
            response = self._dispatch_tool(name, arguments)
        except MemoryUnavailable as exc:
            return {"content": [{"type": "text", "text": f"memory service unavailable: {exc}"}], "isError": True}
        except (KeyError, TypeError, ValueError) as exc:
            return {"content": [{"type": "text", "text": f"invalid arguments: {exc}"}], "isError": True}
        text = json.dumps(response.body, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": response.status_code >= 400}

    def _dispatch_tool(self, name: str, arguments: dict):
        client = self.client
        if name == "memory_status":
            return client.status()
        if name == "memory_search":
            return client.search(arguments)
        if name == "memory_context":
            return client.context(arguments)
        if name == "memory_snapshot":
            return client.snapshot(arguments)
        if name == "memory_create":
            return client.create_memory(arguments, idempotency_key=arguments.get("idempotency_key"))
        if name == "memory_revise":
            body = {key: value for key, value in arguments.items()
                    if key not in ("memory_id", "idempotency_key")}
            return client.revise_memory(
                arguments["memory_id"], body, idempotency_key=arguments.get("idempotency_key")
            )
        if name == "memory_revoke":
            body = {key: value for key, value in arguments.items()
                    if key not in ("memory_id", "idempotency_key")}
            return client.revoke_memory(
                arguments["memory_id"], body, idempotency_key=arguments.get("idempotency_key")
            )
        if name == "memory_delete":
            return client.delete_memory(
                arguments["memory_id"],
                expected_revision=int(arguments["expected_revision"]),
                reason=arguments.get("reason", "deleted via MCP"),
                idempotency_key=arguments.get("idempotency_key"),
            )
        if name == "memory_visibility":
            body = {key: value for key, value in arguments.items()
                    if key not in ("memory_id", "idempotency_key")}
            return client.set_visibility(
                arguments["memory_id"], body, idempotency_key=arguments.get("idempotency_key")
            )
        if name == "memory_get":
            return client.get_memory(arguments["memory_id"])
        if name == "memory_history":
            return client.history(arguments["memory_id"])
        raise KeyError(name)

    # -- stdio loop --------------------------------------------------------
    def serve_forever(self) -> int:
        for line in self.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = self._error(None, -32700, "parse error")
            else:
                response = self.handle_message(message)
            if response is not None:
                self.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                self.stdout.flush()
        return 0


def resolve_config(env=None) -> tuple[str, str | None]:
    """Resolve URL/token from the client_exec contract, then legacy names."""
    source = os.environ if env is None else env
    base_url = (source.get("BATON_MEMORY_URL") or source.get("MEMORY_URL")
                or "http://127.0.0.1:8787")
    token = source.get("BATON_MEMORY_TOKEN") or source.get("MEMORY_TOKEN")
    return base_url, token


def main() -> int:
    base_url, token = resolve_config()
    if not token:
        print("error: BATON_MEMORY_TOKEN or MEMORY_TOKEN is required", file=sys.stderr)
        return 2
    server = MCPMemoryServer(MemoryClient(base_url, token))
    return server.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())

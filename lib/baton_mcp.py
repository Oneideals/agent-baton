import json
import os
import pathlib
import sys
from typing import Any, Dict, Optional

import baton_core as hc

PROTOCOL_VERSION = "2026-07-28"
SERVER_NAME = "agent-baton"
SERVER_VERSION = "2.4.0"

TOOLS = [
    {"name": "status", "description": "Get project status", "inputSchema": {
        "type": "object", "properties": {"project": {"type": "string"}}, "required": ["project"]}},
    {"name": "start", "description": "Register a work lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}},
                       "session": {"type": "string"}},
        "required": ["project", "tool", "summary"]}},
    {"name": "heartbeat", "description": "Renew a lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "summary": {"type": "string"}},
        "required": ["project", "tool", "session"]}},
    {"name": "finish", "description": "Close a lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "summary": {"type": "string"}},
        "required": ["project", "tool", "session", "summary"]}},
    {"name": "checkpoint", "description": "Create a local WIP commit", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "session": {"type": "string"}},
        "required": ["project", "tool", "summary"]}},
    {"name": "remember", "description": "Store a durable memory", "inputSchema": {
        "type": "object",
        "properties": {"tool": {"type": "string"}, "key": {"type": "string"},
                       "category": {"type": "string"}, "text": {"type": "string"},
                       "project": {"type": "string"}},
        "required": ["tool", "key", "category", "text"]}},
    {"name": "recall", "description": "Retrieve durable memories", "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "project": {"type": "string"},
                       "limit": {"type": "integer"}}}},
    {"name": "handoff", "description": "Create a structured handoff", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "to": {"type": "string"}},
        "required": ["project", "tool", "summary"]}},
    {"name": "pickup", "description": "List or accept handoffs", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "accept": {"type": "string"}},
        "required": ["project", "tool"]}},
]

RESOURCES = [
    {"uri": "baton://status", "name": "status", "description": "Current baton overview"},
    {"uri": "baton://leases", "name": "leases", "description": "Active leases"},
    {"uri": "baton://memories", "name": "memories", "description": "Active non-private memories"},
    {"uri": "baton://checkpoints", "name": "checkpoints", "description": "Pending local WIP checkpoints"},
    {"uri": "baton://issues", "name": "issues", "description": "Open issues"},
]

PROMPTS = [
    {"name": "session-start", "description": "Start-of-session baton checklist"},
    {"name": "pre-release", "description": "Pre-release verification and five-section checklist"},
    {"name": "handoff-template", "description": "Structured cross-agent handoff template"},
]

PROMPT_TEXT = {
    "session-start": "Run `baton status <project>` and `baton recall --project <project>` before editing. Register files with `baton start`.",
    "pre-release": "Run the full test suite, diff check, then use `baton sync-git` with five-section release inputs.",
    "handoff-template": "Include goal, files, constraints, verification, and rollback in the handoff envelope.",
}


def _text_result(value: Any) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=2)}]}


def _tool_result(value: Any) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=2)}], "isError": False}


def _tool_error(exc: Exception) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def _call_tool(name: str, arguments: Dict[str, Any], store: hc.Store) -> Dict[str, Any]:
    project = pathlib.Path(arguments.get("project", "."))
    try:
        if name == "status":
            return _tool_result(store.project_status(project))
        if name == "start":
            return _tool_result(store.start(project, arguments["tool"], arguments["summary"], arguments.get("files", []), arguments.get("session")))
        if name == "heartbeat":
            return _tool_result(store.heartbeat(project, arguments["tool"], arguments["session"], arguments.get("summary", "")))
        if name == "finish":
            return _tool_result(store.finish(project, arguments["tool"], arguments["summary"], arguments["session"]))
        if name == "checkpoint":
            return _tool_result(store.checkpoint(project, arguments["tool"], arguments["summary"], arguments.get("session")))
        if name == "remember":
            event = store.remember(
                arguments["tool"], arguments["key"], arguments["category"], arguments["text"],
                pathlib.Path(arguments["project"]) if arguments.get("project") else None,
            )
            return _tool_result(event)
        if name == "recall":
            return _tool_result(store.recall(
                arguments.get("query", ""),
                pathlib.Path(arguments["project"]) if arguments.get("project") else None,
                arguments.get("category"),
                arguments.get("limit", 20),
            ))
        if name == "handoff":
            return _tool_result(store.handoff(project, arguments["tool"], arguments["summary"], arguments.get("to", "any")))
        if name == "pickup":
            return _tool_result(store.pickup(project, arguments["tool"], arguments.get("accept")))
        return _tool_error(ValueError(f"Unknown tool: {name}"))
    except Exception as exc:
        return _tool_error(exc)


def _read_resource(uri: str, store: hc.Store) -> Dict[str, Any]:
    payload: Any
    if uri == "baton://status":
        payload = store.render_overview()
    elif uri == "baton://leases":
        payload = store.all_events(include_private=False)
    elif uri == "baton://memories":
        payload = store.active_memories(include_private=False)
    elif uri == "baton://checkpoints":
        payload = {"checkpoints": "see baton checkpoints per project"}
    elif uri == "baton://issues":
        payload = {"issues": []}
    else:
        raise ValueError(f"Unknown resource: {uri}")
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, ensure_ascii=False, default=str)}]}


def _error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def handle_request(request: Dict[str, Any], store: hc.Store) -> Optional[Dict[str, Any]]:
    request_id = request.get("id")
    method = request.get("method")
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        return {"jsonrpc": "2.0", "id": request_id, "result": _call_tool(params.get("name", ""), params.get("arguments") or {}, store)}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": RESOURCES}}
    if method == "resources/read":
        try:
            result = _read_resource((request.get("params") or {}).get("uri", ""), store)
        except Exception as exc:
            return _error(request_id, -32000, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": PROMPTS}}
    if method == "prompts/get":
        name = (request.get("params") or {}).get("name", "")
        if name not in PROMPT_TEXT:
            return _error(request_id, -32602, f"Unknown prompt: {name}")
        return {"jsonrpc": "2.0", "id": request_id, "result": {"messages": [{"role": "user", "content": {"type": "text", "text": PROMPT_TEXT[name]}}]}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                    "prompts": {"listChanged": False},
                },
            },
        }
    return _error(request_id, -32601, f"Method not found: {method}")


def _store_from_env() -> hc.Store:
    root = pathlib.Path(os.environ.get("AGENT_BATON_HOME", pathlib.Path.home() / ".agent-baton"))
    return hc.Store(root)


def serve_stdin() -> int:
    store = _store_from_env()
    for raw in sys.stdin:
        if not raw.strip():
            continue
        try:
            request = json.loads(raw)
        except json.JSONDecodeError:
            response = _error(None, -32700, "Parse error")
        else:
            response = handle_request(request, store)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0

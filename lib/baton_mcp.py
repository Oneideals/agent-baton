import json
import os
import pathlib
import sys
import urllib.parse
from typing import Any, Dict, Optional

import baton_core

PROTOCOL_VERSION = "2026-07-28"
SERVER_NAME = "agent-baton"
SERVER_VERSION = "2.4.0"

TOOLS = [
    {"name": "status", "description": "Get project status", "inputSchema": {
        "type": "object", "properties": {"project": {"type": "string", "description": "Project path (default: current directory)"}}}},
    {"name": "start", "description": "Register a work lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}},
                       "session": {"type": "string"},
                       "intent": {"type": "string", "enum": ["read", "write", "delete", "generate"]}},
        "required": ["tool", "summary"]}},
    {"name": "heartbeat", "description": "Renew a lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "summary": {"type": "string"}},
        "required": ["tool", "session"]}},
    {"name": "finish", "description": "Close a lease", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "summary": {"type": "string"},
                       "issues": {"type": "array", "items": {"type": "object"}}},
        "required": ["tool", "session", "summary"]}},
    {"name": "checkpoint", "description": "Create a local WIP commit", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "session": {"type": "string"},
                       "files": {"type": "array", "items": {"type": "string"}}},
        "required": ["tool", "summary"]}},
    {"name": "remember", "description": "Store a durable memory", "inputSchema": {
        "type": "object",
        "properties": {"tool": {"type": "string"}, "key": {"type": "string"},
                       "category": {"type": "string"}, "text": {"type": "string"},
                       "project": {"type": "string"},
                       "files": {"type": "array", "items": {"type": "string"}},
                       "status": {"type": "string", "enum": ["active", "superseded"]},
                       "verified": {"type": "boolean"},
                       "private": {"type": "boolean"},
                       "scope": {"type": "string"},
                       "source_session": {"type": "string"},
                       "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                       "expires_at": {"type": "string"},
                       "superseded_by": {"type": "string"}},
        "required": ["tool", "key", "category", "text"]}},
    {"name": "recall", "description": "Retrieve durable memories", "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "project": {"type": "string"},
                       "category": {"type": "string"}, "limit": {"type": "integer"},
                       "top_k": {"type": "integer"}, "include_private": {"type": "boolean"}}}},
    {"name": "why", "description": "Inspect a memory key's source and evolution chain", "inputSchema": {
        "type": "object",
        "properties": {"key": {"type": "string"}, "project": {"type": "string"},
                       "include_private": {"type": "boolean"}},
        "required": ["key"]}},
    {"name": "timeline", "description": "Inspect unified ordered baton events", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "limit": {"type": "integer"},
                       "include_private": {"type": "boolean"}}}},
    {"name": "checkpoints", "description": "List pending local WIP checkpoints", "inputSchema": {
        "type": "object", "properties": {"project": {"type": "string"}}}},
    {"name": "rollback", "description": "Roll back local unpushed WIP checkpoints", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "steps": {"type": "integer"},
                       "sha": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "force": {"type": "boolean"},
                       "files": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "doctor", "description": "Run health or security audit", "inputSchema": {
        "type": "object", "properties": {"security": {"type": "boolean"}}}},
    {"name": "handoff", "description": "Create a structured unbounded L0+L1+L2 handoff bundle", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tool": {"type": "string"},
            "summary": {"type": "string"},
            "to": {"type": "string"},
            "context": {"type": "string"},
            "session": {"type": "string"},
            "account": {"type": "string"},
            "workstream": {"type": "string"},
            "from_session": {"type": "string"},
            "attach_transcript": {"type": "boolean"},
            "no_transcript": {"type": "boolean"},
            "budget": {"type": "string", "enum": ["minimal", "standard", "verbose", "full"]},
            "since_compact": {"type": "boolean"},
            "before_user": {"type": "integer"},
            "last_n": {"type": "integer"},
            "goal": {"type": "string"},
            "completed": {"type": "array", "items": {"type": "string"}},
            "breakpoint": {"type": "string"},
            "decisions": {"type": "array", "items": {"type": "string"}},
            "next_steps": {"type": "array", "items": {"type": "string"}},
            "verification": {"type": "array", "items": {"type": "string"}},
            "constraints": {"type": "array", "items": {"type": "string"}},
            "rollback": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["tool", "summary"]}},
    {"name": "pickup", "description": "List or accept pending handoffs (supports cross-account same-tool pickup)", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tool": {"type": "string"},
            "accept": {"type": "boolean"},
            "session": {"type": "string"},
            "account": {"type": "string"},
            "allow_same_tool": {"type": "boolean"},
            "handoff_id": {"type": "string"},
            "workstream": {"type": "string"},
        },
        "required": ["tool"]}},
    {"name": "sessions", "description": "List recent local sessions across all 9 supported AI tools (read-only)", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tools": {"type": "array", "items": {"type": "string"}},
            "exclude_sessions": {"type": "array", "items": {"type": "string"}},
            "all_projects": {"type": "boolean"},
            "limit": {"type": "integer"},
        }}},
    {"name": "resume", "description": "Claim pending handoff or offline-rescue an abrupt session from local tool stores", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tool": {"type": "string"},
            "account": {"type": "string"},
            "session": {"type": "string"},
            "workstream": {"type": "string"},
            "handoff_id": {"type": "string"},
            "allow_same_tool": {"type": "boolean"},
            "rescue": {"type": "boolean"},
            "auto_rescue": {"type": "boolean"},
            "from_tool": {"type": "string"},
            "from_session": {"type": "string"},
            "budget": {"type": "string", "enum": ["minimal", "standard", "verbose", "full"]},
            "since_compact": {"type": "boolean"},
            "before_user": {"type": "integer"},
            "last_n": {"type": "integer"},
            "accept": {"type": "boolean"},
        },
        "required": ["tool"]}},
    {"name": "handoff_dismiss", "description": "Dismiss stale pending handoffs or unclaimed rescue envelopes", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "handoff_id": {"type": "string"},
            "stale_rescue_only": {"type": "boolean"},
            "tool": {"type": "string"},
            "session": {"type": "string"},
        }}},
    {"name": "transcript", "description": "Query full lossless transcript stored inside a handoff bundle", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "handoff_id": {"type": "string"},
            "search": {"type": "string"},
            "turn": {"type": "string"},
            "tail": {"type": "integer"},
            "user_only": {"type": "boolean"},
            "failures_only": {"type": "boolean"},
        },
        "required": ["handoff_id"]}},
]

RESOURCES = [
    {"uri": "baton://status", "name": "status", "description": "Current baton overview"},
    {"uri": "baton://leases", "name": "leases", "description": "Active leases"},
    {"uri": "baton://memories", "name": "memories", "description": "Active non-private memories"},
    {"uri": "baton://checkpoints", "name": "checkpoints", "description": "Pending local WIP checkpoints"},
    {"uri": "baton://issues", "name": "issues", "description": "Open issues"},
    {"uri": "baton://handoffs", "name": "handoffs", "description": "Pending cross-tool/cross-account handoffs"},
]

PROMPTS = [
    {"name": "session-start", "description": "Start-of-session baton checklist"},
    {"name": "pre-release", "description": "Pre-release verification and five-section checklist"},
    {"name": "handoff-template", "description": "Structured cross-agent handoff template"},
]

PROMPT_TEXT = {
    "session-start": "Run `baton status <project>` and `baton recall --project <project>` before editing. Check for pending handoffs with `baton resume <project> --tool <tool>` (or `--rescue` if the previous account hit quota abruptly). Register files with `baton start`.",
    "pre-release": "Run the full test suite, diff check, then use `baton sync-git` with five-section release inputs.",
    "handoff-template": "Create a lossless L0+L1+L2 handoff with `baton handoff --project <dir> --tool <tool> --account <acct> --summary <text> --goal <goal> --breakpoint <file:line> --decision <dead-end-or-choice> --next <step> --verification <cmd> --constraint <rule> --rollback <anchor>`. If switching abruptly after quota exhaustion, run `baton resume <dir> --tool <new-tool> --rescue` in the new session.",
}


def _tool_result(value: Any) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, indent=2)}], "isError": False}


def _tool_error(exc: Exception) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _parse_int(value: Any, default: Optional[int], name: str, *, min_value: int = 1) -> Optional[int]:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer >= {min_value}")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer >= {min_value}") from exc
    if parsed < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return parsed


def _parse_turn_range(turn_arg: Any) -> Optional[tuple[int, int]]:
    if turn_arg is None or turn_arg == "":
        return None
    if isinstance(turn_arg, bool):
        raise ValueError("turn must be a positive integer or START..END range")
    s = str(turn_arg).strip()
    if not s:
        return None
    if ".." in s:
        a, b = s.split("..", 1)
        start = _parse_int(a.strip(), None, "turn start", min_value=1)
        end = _parse_int(b.strip(), None, "turn end", min_value=1)
        assert start is not None and end is not None
        if start > end:
            raise ValueError(f"invalid turn range {s}: start must be <= end")
        return (start, end)
    n = _parse_int(s, None, "turn", min_value=1)
    assert n is not None
    return (n, n)


def _opt_project(arguments: Dict[str, Any]) -> Optional[pathlib.Path]:
    return pathlib.Path(arguments["project"]) if arguments.get("project") else None


def _handle_status(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.project_status(project)


def _handle_start(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.start(
        project, arguments["tool"], arguments["summary"],
        arguments.get("files", []), arguments.get("session"),
        intent=arguments.get("intent") or "write",
    )


def _handle_heartbeat(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.heartbeat(project, arguments["tool"], arguments["session"], arguments.get("summary", ""))


def _handle_finish(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.finish(
        project, arguments["tool"], arguments["summary"], arguments["session"],
        issues=arguments.get("issues"),
    )


def _handle_checkpoint(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.checkpoint(
        project, arguments["tool"], arguments["summary"],
        arguments.get("session"), files=arguments.get("files"),
    )


def _handle_remember(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    return store.remember(
        arguments["tool"], arguments["key"], arguments["category"], arguments["text"],
        _opt_project(arguments),
        files=arguments.get("files"),
        status=arguments.get("status") or "active",
        verified=_parse_bool(arguments.get("verified"), False),
        private=_parse_bool(arguments.get("private"), False),
        scope=arguments.get("scope"),
        source_session=arguments.get("source_session"),
        confidence=arguments.get("confidence"),
        expires_at=arguments.get("expires_at"),
        superseded_by=arguments.get("superseded_by"),
    )


def _handle_recall(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 20, "limit", min_value=1)
    top_k_v = _parse_int(arguments.get("top_k"), None, "top_k", min_value=1)
    return store.recall(
        arguments.get("query", ""),
        _opt_project(arguments),
        arguments.get("category"),
        limit_v if limit_v is not None else 20,
        top_k=top_k_v,
        include_private=_parse_bool(arguments.get("include_private"), False),
    )


def _handle_why(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    return store.why(
        arguments["key"],
        include_private=_parse_bool(arguments.get("include_private"), False),
        project=_opt_project(arguments),
    )


def _handle_timeline(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 50, "limit", min_value=1)
    return store.timeline(
        project=_opt_project(arguments),
        limit=limit_v if limit_v is not None else 50,
        include_private=_parse_bool(arguments.get("include_private"), False),
    )


def _handle_checkpoints(store: baton_core.Store, _arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.list_checkpoints(project)


def _handle_rollback(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    steps_v = _parse_int(arguments.get("steps"), 1, "steps", min_value=1)
    return store.rollback(
        project,
        steps=steps_v if steps_v is not None else 1,
        sha=arguments.get("sha"),
        tool=arguments.get("tool") or "agent",
        session_id=arguments.get("session"),
        force=_parse_bool(arguments.get("force"), False),
        files=arguments.get("files"),
    )


def _handle_doctor(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if _parse_bool(arguments.get("security"), False):
        return store.security_report()
    return {"problems": store.doctor()}


def _handle_handoff(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    attach_tr = (not _parse_bool(arguments.get("no_transcript"), False)) and _parse_bool(arguments.get("attach_transcript"), True)
    return store.handoff(
        project,
        arguments["tool"],
        arguments["summary"],
        to_tool=arguments.get("to") or "any",
        context=arguments.get("context") or "",
        session_id=arguments.get("session"),
        files=arguments.get("files"),
        account=arguments.get("account"),
        workstream=arguments.get("workstream") or "default",
        from_session=arguments.get("from_session"),
        attach_transcript=attach_tr,
        budget=arguments.get("budget") or "standard",
        since_compact=_parse_bool(arguments.get("since_compact"), False),
        before_user=_parse_int(arguments.get("before_user"), None, "before_user", min_value=1),
        last_n=_parse_int(arguments.get("last_n"), None, "last_n", min_value=1),
        goal=arguments.get("goal"),
        completed=arguments.get("completed"),
        breakpoint=arguments.get("breakpoint"),
        decisions=arguments.get("decisions"),
        next_steps=arguments.get("next_steps"),
        verification=arguments.get("verification"),
        constraints=arguments.get("constraints"),
        rollback=arguments.get("rollback"),
    )


def _handle_pickup(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.pickup(
        project,
        arguments["tool"],
        accept=_parse_bool(arguments.get("accept"), False),
        session_id=arguments.get("session"),
        account=arguments.get("account"),
        allow_same_tool=_parse_bool(arguments.get("allow_same_tool"), False),
        handoff_id=arguments.get("handoff_id"),
        workstream=arguments.get("workstream"),
    )


def _handle_sessions(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 20, "limit", min_value=1)
    return store.list_local_sessions(
        project,
        tools=arguments.get("tools"),
        all_projects=_parse_bool(arguments.get("all_projects"), False),
        limit=limit_v if limit_v is not None else 20,
        exclude_sessions=arguments.get("exclude_sessions") or (),
    )


def _handle_handoff_dismiss(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.dismiss_handoff(
        project,
        handoff_id=arguments.get("handoff_id"),
        stale_rescue_only=_parse_bool(arguments.get("stale_rescue_only"), False),
        tool=arguments.get("tool") or "agent",
        session_id=arguments.get("session") or "",
    )


def _handle_resume(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.resume(
        project,
        arguments["tool"],
        account=arguments.get("account"),
        session_id=arguments.get("session"),
        workstream=arguments.get("workstream"),
        handoff_id=arguments.get("handoff_id"),
        rescue=_parse_bool(arguments.get("rescue"), False),
        auto_rescue=_parse_bool(arguments.get("auto_rescue"), False),
        from_tool=arguments.get("from_tool"),
        from_session=arguments.get("from_session"),
        budget=arguments.get("budget") or "standard",
        since_compact=_parse_bool(arguments.get("since_compact"), False),
        before_user=_parse_int(arguments.get("before_user"), None, "before_user", min_value=1),
        last_n=_parse_int(arguments.get("last_n"), None, "last_n", min_value=1),
        accept=_parse_bool(arguments.get("accept"), True),
        allow_same_tool=_parse_bool(arguments.get("allow_same_tool"), False),
    )


def _handle_transcript(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    turn_range = _parse_turn_range(arguments.get("turn"))
    tail_v = _parse_int(arguments.get("tail"), None, "tail", min_value=1)
    return store.transcript_query(
        project,
        arguments["handoff_id"],
        search=arguments.get("search"),
        turn_range=turn_range,
        tail=tail_v,
        user_only=_parse_bool(arguments.get("user_only"), False),
        failures_only=_parse_bool(arguments.get("failures_only"), False),
    )


_TOOL_HANDLERS = {
    "status": _handle_status,
    "start": _handle_start,
    "heartbeat": _handle_heartbeat,
    "finish": _handle_finish,
    "checkpoint": _handle_checkpoint,
    "remember": _handle_remember,
    "recall": _handle_recall,
    "why": _handle_why,
    "timeline": _handle_timeline,
    "checkpoints": _handle_checkpoints,
    "rollback": _handle_rollback,
    "doctor": _handle_doctor,
    "handoff": _handle_handoff,
    "pickup": _handle_pickup,
    "sessions": _handle_sessions,
    "resume": _handle_resume,
    "handoff_dismiss": _handle_handoff_dismiss,
    "transcript": _handle_transcript,
}


def _call_tool(name: str, arguments: Dict[str, Any], store: baton_core.Store) -> Dict[str, Any]:
    if not isinstance(arguments, dict):
        return _tool_error(ValueError("tool arguments must be an object"))
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return _tool_error(ValueError(f"Unknown tool: {name}"))
    try:
        raw_proj = arguments.get("project")
        project = pathlib.Path(raw_proj if raw_proj is not None else ".")
        return _tool_result(handler(store, arguments, project))
    except Exception as exc:
        return _tool_error(exc)


def _read_resource(uri: str, store: baton_core.Store) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(uri)
    base_uri = f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme else uri
    qs = urllib.parse.parse_qs(parsed.query)
    include_private = _parse_bool((qs.get("include_private") or [None])[0], False)
    payload: Any
    if base_uri == "baton://status":
        payload = store.render_overview()
    elif base_uri == "baton://leases":
        rows = []
        for proj in store.registered_projects():
            st = store.project_status(proj)
            if st.get("active_leases") or st.get("expired_leases"):
                rows.append({
                    "project": str(proj),
                    "active_leases": st.get("active_leases", []),
                    "expired_leases": st.get("expired_leases", []),
                })
        payload = rows
    elif base_uri == "baton://memories":
        payload = store.active_memories(include_private=include_private)
    elif base_uri == "baton://checkpoints":
        cp_rows = []
        for proj in store.registered_projects():
            try:
                cp = store.list_checkpoints(proj)
            except Exception:
                continue
            if cp.get("checkpoints"):
                cp_rows.append(cp)
        payload = {"checkpoints": cp_rows}
    elif base_uri == "baton://issues":
        all_issues = []
        for proj in store.registered_projects():
            st = store.project_status(proj)
            for iss in st.get("open_issues", []):
                all_issues.append(dict(iss, project=str(proj)))
        payload = {"issues": all_issues}
    elif base_uri == "baton://handoffs":
        handoff_rows = []
        for proj in store.registered_projects():
            for h in store.list_handoffs(proj, limit=20):
                item = {
                    "project": str(proj),
                    "handoff_id": h.get("handoff_id"),
                    "status": h.get("status", "pending"),
                    "mode": h.get("mode", "handoff"),
                    "workstream": h.get("workstream", "default"),
                    "tool": h.get("tool"),
                    "to_tool": h.get("to_tool"),
                    "summary": h.get("summary", ""),
                    "ts": h.get("ts", ""),
                    "accepted_by": h.get("accepted_by", ""),
                    "accepted_at": h.get("accepted_at", ""),
                }
                if h.get("bundle_path"):
                    md = store.resolve_bundle_file(proj, str(h["bundle_path"]), "HANDOFF.md")
                    if md and md.exists():
                        item["handoff_md_path"] = str(md)
                handoff_rows.append(item)
        payload = handoff_rows
    else:
        raise ValueError(f"Unknown resource: {uri}")
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(payload, ensure_ascii=False, default=str)}]}


def _error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def handle_request(request: Any, store: baton_core.Store) -> Optional[Dict[str, Any]]:
    if not isinstance(request, dict):
        return _error(None, -32600, "Invalid Request: JSON-RPC message must be an object")
    request_id = request.get("id")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        return _error(request_id, -32600, "Invalid Request: missing method")
    if method == "notifications/initialized":
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params: expected object")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _error(request_id, -32602, "Invalid params: arguments must be an object")
        tname = params.get("name", "")
        if not isinstance(tname, str):
            return _error(request_id, -32602, "Invalid params: tool name must be a string")
        return {"jsonrpc": "2.0", "id": request_id, "result": _call_tool(tname, args, store)}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": RESOURCES}}
    if method == "resources/read":
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params: expected object")
        uri = params.get("uri", "")
        if not isinstance(uri, str):
            return _error(request_id, -32602, "Invalid params: uri must be a string")
        try:
            result = _read_resource(uri, store)
        except Exception as exc:
            return _error(request_id, -32000, str(exc))
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"prompts": PROMPTS}}
    if method == "prompts/get":
        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Invalid params: expected object")
        name = params.get("name", "")
        if not isinstance(name, str) or name not in PROMPT_TEXT:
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


def _store_from_env() -> baton_core.Store:
    root = pathlib.Path(os.environ.get("AGENT_BATON_HOME", pathlib.Path.home() / ".agent-baton"))
    return baton_core.Store(root)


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
            try:
                response = handle_request(request, store)
            except Exception as exc:
                req_id = request.get("id") if isinstance(request, dict) else None
                response = _error(req_id, -32603, f"Internal error: {exc}")
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0

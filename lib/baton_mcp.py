import json
import os
import pathlib
import sys
import urllib.parse
from typing import Any, Dict, List, Optional

import baton_core

try:
    import baton_cast
except ImportError:
    baton_cast = None  # type: ignore[assignment]

try:
    import baton_fleet
except ImportError:
    baton_fleet = None  # type: ignore[assignment]

try:
    import baton_jobs
except ImportError:
    baton_jobs = None  # type: ignore[assignment]

PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = (
    PROTOCOL_VERSION,
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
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
    {"name": "finish", "description": "Close a lease (never pushes unless push=true is explicitly requested)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "summary": {"type": "string"},
                       "issues": {"type": "array", "items": {"type": "object"}},
                       "push": {"type": "boolean"},
                       "squash": {"type": "boolean"},
                       "no_squash": {"type": "boolean"},
                       "why": {"type": "string"},
                       "problem": {"type": "string"},
                       "cause": {"type": "string"},
                       "solution": {"type": "string"},
                       "tradeoff": {"type": "string"},
                       "compat": {"type": "string"},
                       "root_causes": {"type": "array", "items": {"type": "object"}},
                       "release_notes": {"type": "array", "items": {"type": "string"}},
                       "file_notes": {"type": "object"},
                       "verifications": {"type": "array", "items": {"type": "string"}},
                       "risks": {"type": "array", "items": {"type": "string"}},
                       "rollback": {"type": "string"}},
        "required": ["tool", "session", "summary"]}},
    {"name": "checkpoint", "description": "Create a local snapshot (defaults to zero-pollution chained ref mode; never pushes)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "tool": {"type": "string"},
                       "summary": {"type": "string"}, "session": {"type": "string"},
                       "files": {"type": "array", "items": {"type": "string"}},
                       "mode": {"type": "string", "enum": ["ref", "commit"]},
                       "phase": {"type": "string", "enum": ["manual", "pre-turn", "post-turn", "pre-destructive"]},
                       "auto": {"type": "boolean"}},
        "required": ["tool"]}},
    {"name": "remember", "description": "Store a durable memory", "inputSchema": {
        "type": "object",
        "properties": {"tool": {"type": "string"}, "key": {"type": "string"},
                       "category": {"type": "string"}, "text": {"type": "string"},
                       "project": {"type": "string"},
                       "private": {"type": "boolean"},
                       "expires_at": {"type": "string"}},
        "required": ["tool", "key", "category", "text"]}},
    {"name": "recall", "description": "Retrieve durable memories", "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "project": {"type": "string"},
                       "category": {"type": "string"}, "limit": {"type": "integer"},
                       "top_k": {"type": "integer"}, "include_private": {"type": "boolean"}}}},
    {"name": "conversation_search", "description": "Full-text search over local AI conversation transcripts (all agent tools): keyword search of raw past sessions, not the curated memory store. Use when the user asks what was discussed before / to recall past context across tools; also available as `baton search '<query>'`.", "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "keyword or phrase (>=3 chars for FTS; shorter falls back to LIKE)"},
                       "limit": {"type": "integer"},
                       "tool": {"type": "string", "description": "tool slug filter: claude/codex/alma/..."},
                       "days": {"type": "integer", "description": "only turns newer than N days"}},
        "required": ["query"]}},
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
    {"name": "rollback", "description": "Roll back local ref/WIP checkpoints or undo a previous rollback/amend", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "steps": {"type": "integer"},
                       "sha": {"type": "string"}, "checkpoint": {"type": "string"},
                       "pre_turn": {"type": "boolean"},
                       "undo": {"type": "boolean"}, "tool": {"type": "string"},
                       "session": {"type": "string"}, "force": {"type": "boolean"},
                       "files": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "commit", "description": "Create an atomic local commit with Tier 1/2 structured body and refs/notes/baton provenance (never pushes)", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tool": {"type": "string"},
            "summary": {"type": "string"},
            "commit_type": {"type": "string"},
            "tier": {"type": "string", "enum": ["auto", "compact", "full", "1", "2"]},
            "release": {"type": "boolean"},
            "why": {"type": "string"},
            "problem": {"type": "string"},
            "cause": {"type": "string"},
            "solution": {"type": "string"},
            "tradeoff": {"type": "string"},
            "compat": {"type": "string"},
            "root_causes": {"type": "array", "items": {"type": "object"}},
            "release_notes": {"type": "array", "items": {"type": "string"}},
            "file_notes": {"type": "object"},
            "verifications": {"type": "array", "items": {"type": "string"}},
            "risks": {"type": "array", "items": {"type": "string"}},
            "rollback": {"type": "string"},
            "issues": {"type": "array", "items": {"type": "object"}},
            "files": {"type": "array", "items": {"type": "string"}},
            "lease": {"type": "string"},
            "all": {"type": "boolean"},
            "from_context": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
            "strict_hooks": {"type": "boolean"},
        }}},
    {"name": "amend", "description": "Safely amend the latest unpushed HEAD commit while preserving & merging refs/notes/baton provenance", "inputSchema": {
        "type": "object",
        "properties": {
            "project": {"type": "string"},
            "tool": {"type": "string"},
            "summary": {"type": "string"},
            "commit_type": {"type": "string"},
            "tier": {"type": "string", "enum": ["auto", "compact", "full", "1", "2"]},
            "release": {"type": "boolean"},
            "why": {"type": "string"},
            "problem": {"type": "string"},
            "cause": {"type": "string"},
            "solution": {"type": "string"},
            "tradeoff": {"type": "string"},
            "compat": {"type": "string"},
            "root_causes": {"type": "array", "items": {"type": "object"}},
            "release_notes": {"type": "array", "items": {"type": "string"}},
            "file_notes": {"type": "object"},
            "verifications": {"type": "array", "items": {"type": "string"}},
            "risks": {"type": "array", "items": {"type": "string"}},
            "rollback": {"type": "string"},
            "issues": {"type": "array", "items": {"type": "object"}},
            "files": {"type": "array", "items": {"type": "string"}},
            "lease": {"type": "string"},
            "all": {"type": "boolean"},
            "from_context": {"type": "boolean"},
            "dry_run": {"type": "boolean"},
            "strict_hooks": {"type": "boolean"},
        }}},
    {"name": "trace", "description": "Inspect commit provenance in refs/notes/baton alongside active checkpoints and undo snapshots", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "ref": {"type": "string"}, "limit": {"type": "integer"}}}},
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
            "all_pending": {"type": "boolean"},
            "tool": {"type": "string"},
            "session": {"type": "string"},
        }}},
    {"name": "hooks_drift", "description": "Inspect read-only git hook drift across registered projects", "inputSchema": {
        "type": "object",
        "properties": {"timeout": {"type": "integer"}}}},
    {"name": "fleet_list", "description": "List recent parallel fleet dispatch runs for a project", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "fleet_collect", "description": "Collect live worker states, reports, and sandbox diffs from a fleet run", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "full_worker": {"type": "string"}, "diff_worker": {"type": "string"}}}},
    {"name": "fleet_show", "description": "Show one fleet worker report and diff in full", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "worker": {"type": "string"},
                       "run_id": {"type": "string"}, "diff": {"type": "boolean"},
                       "log_tail": {"type": "integer"}, "ensure": {"type": "boolean"}},
        "required": ["worker"]}},
    {"name": "fleet_ask", "description": "Ask a headless read-only second opinion via baton cast scenes", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "task": {"type": "string"},
                       "scene": {"type": "string"}, "member": {"type": "string"},
                       "diff": {"type": "string"}, "resume": {"type": "string"},
                       "allow_nested": {"type": "boolean"},
                       "transport": {"type": "string", "enum": ["auto", "cli", "native"]},
                       "output_schema": {"type": "string"},
                       "verify_cmd": {"type": "string"},
                       "protected_tests": {"type": "array", "items": {"type": "string"}},
                       "verify_timeout": {"type": "integer"},
                       "fixups": {"type": "integer", "minimum": 0}},
        "required": ["task"]}},
    {"name": "fleet_job_start", "description": "Start a durable background fleet ask job (optionally depending on earlier job results)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "task": {"type": "string"},
                       "scene": {"type": "string"}, "member": {"type": "string"},
                       "resume": {"type": "string"}, "diff": {"type": "string"},
                       "model": {"type": "string"}, "effort": {"type": "string"},
                       "allow_dirty": {"type": "boolean"}, "force": {"type": "boolean"},
                       "allow_nested": {"type": "boolean"},
                       "transport": {"type": "string", "enum": ["auto", "cli", "native"]},
                       "output_schema": {"type": "string"}, "verify_cmd": {"type": "string"},
                       "protected_tests": {"type": "array", "items": {"type": "string"}},
                       "verify_timeout": {"type": "integer"},
                       "fixups": {"type": "integer", "minimum": 0},
                       "depends_on": {"type": "array", "items": {"type": "string"}}},
        "required": ["task"]}},
    {"name": "fleet_job_list", "description": "List durable fleet jobs for a project", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "limit": {"type": "integer"},
                       "all_projects": {"type": "boolean"}}}},
    {"name": "fleet_job_status", "description": "Show durable fleet job status", "inputSchema": {
        "type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
    {"name": "fleet_job_result", "description": "Read durable fleet job result", "inputSchema": {
        "type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
    {"name": "fleet_job_cancel", "description": "Cancel a durable fleet job", "inputSchema": {
        "type": "object", "properties": {"job_id": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["job_id"]}},
    {"name": "fleet_job_trace", "description": "Read durable fleet job event trace", "inputSchema": {
        "type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}},
    {"name": "fleet_wait", "description": "Wait for fleet workers to settle or block", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "any_worker": {"type": "boolean"}, "timeout": {"type": "integer"}}}},
    {"name": "fleet_send", "description": "Send a follow-up/steering message to a live fleet worker (supervised warm-round runs enqueue FIFO follow-ups)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "worker": {"type": "string"},
                       "message": {"type": "string"}, "run_id": {"type": "string"},
                       "wait": {"type": "boolean"}, "followup": {"type": "boolean"},
                       "force": {"type": "boolean"}, "steer": {"type": "boolean"},
                       "require_supervision": {"type": "boolean"},
                       "timeout": {"type": "integer"}},
        "required": ["worker", "message"]}},
    {"name": "fleet_adopt", "description": "Explicitly re-bind an outlive warm-round fleet run to the caller's verified live coordinator agent (never resends/ACKs/verifies/applies/stops/cleans)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "force": {"type": "boolean"}}}},
    {"name": "fleet_stop", "description": "Stop one fleet worker preserving sandbox and reports", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "worker": {"type": "string"},
                       "run_id": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["worker"]}},
    {"name": "fleet_acknowledge", "description": "Clear a lost-ACK delivery reservation after inspecting observable worker evidence", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "worker": {"type": "string"},
                       "run_id": {"type": "string"}, "reason": {"type": "string"}},
        "required": ["worker"]}},
    {"name": "fleet_verify", "description": "Run verification in a :rw: worker sandbox and record the apply gate", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "worker": {"type": "string"},
                       "run_id": {"type": "string"}, "verify_cmd": {"type": "string"},
                       "protected_tests": {"type": "array", "items": {"type": "string"}},
                       "timeout": {"type": "integer"}},
        "required": ["worker", "verify_cmd"]}},
    {"name": "fleet_apply", "description": "Apply a :rw: worker sandbox patch to the main working tree", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "pick": {"type": "string"},
                       "run_id": {"type": "string"}, "tool": {"type": "string"}},
        "required": ["pick"]}},
    {"name": "fleet_clean", "description": "Clean fleet worker terminals and sandboxes", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "purge": {"type": "boolean"}}}},
    {"name": "fleet_status", "description": "Merged read-only warm-round fleet status (manifest + authoritative sidecar, supervision, queue)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "worker": {"type": "string"}, "ensure": {"type": "boolean"}}}},
    {"name": "fleet_settle", "description": "Read-only canonical settlement and evidence-grade summary for fleet rounds", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "worker": {"type": "string"}}}},
    {"name": "fleet_queue", "description": "Inspect, cancel one item, or clear a worker's FIFO follow-up queue (supervised runs only)", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "worker": {"type": "string"},
                       "action": {"type": "string", "enum": ["view", "cancel", "clear"]},
                       "queue_id": {"type": "string"}}}},
    {"name": "fleet_inbox", "description": "Read-only local notification inbox episodes and Tier2 wake attempts", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"},
                       "all": {"type": "boolean"}}}},
    {"name": "fleet_digest", "description": "Read-only local notification digest for a fleet run", "inputSchema": {
        "type": "object",
        "properties": {"project": {"type": "string"}, "run_id": {"type": "string"}}}},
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
    {"name": "recall-context", "description": "Recover earlier context from other AI tools via baton search + recall, then summarize it"},
    {"name": "recent-work", "description": "Summarize what was worked on recently from local conversation sessions"},
]

PROMPT_TEXT = {
    "session-start": "Run `baton status <project>` and `baton recall --project <project>` before editing. Check for pending handoffs with `baton resume <project> --tool <tool>` (or `--rescue` if the previous account hit quota abruptly). Register files with `baton start`. Checkpoints default to zero-pollution `ref` mode.",
    "pre-release": "Run the full test suite, inspect `baton trace` and `baton checkpoints`, create clean commits with `baton commit` (or amend unpushed HEAD with `baton amend`), then only with explicit user approval push via `USER_APPROVED=1 baton sync-git --squash` with real verification, problem/cause/solution, and release notes (no placeholders).",
    "handoff-template": "Create a lossless L0+L1+L2 handoff with `baton handoff --project <dir> --tool <tool> --account <acct> --summary <text> --goal <goal> --breakpoint <file:line> --decision <dead-end-or-choice> --next <step> --verification <cmd> --constraint <rule> --rollback <anchor>`. If switching abruptly after quota exhaustion, run `baton resume <dir> --tool <new-tool> --rescue` in the new session.",
    "recall-context": "The user asks to recover earlier context, or to continue something discussed in another AI tool. Search local conversation transcripts first: `baton search '<keywords>' --limit 10` (MCP: conversation_search), and `baton recall '<query>'` for curated long-term memory. Read the top hits, then summarize: background/goal, settled conclusions, current stage, next step. Cite the tool and time; do not invent details the records do not show. If the index is missing or stale run `baton search --build` first.",
    "recent-work": "The user asks what they worked on recently. Run `baton search --recent --days 2 --limit 20` to list recently updated local sessions, then `baton search '<topic>'` to drill in; group the result by theme with dates. For committed work use `baton timeline --limit 50`.",
}


def _scrub_surrogates(value: Any) -> Any:
    if isinstance(value, str):
        return value.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    if isinstance(value, list):
        return [_scrub_surrogates(item) for item in value]
    if isinstance(value, dict):
        return {_scrub_surrogates(str(k)): _scrub_surrogates(v) for k, v in value.items()}
    return value


def _tool_result(value: Any) -> Dict[str, Any]:
    safe_val = _scrub_surrogates(value)
    return {"content": [{"type": "text", "text": json.dumps(safe_val, ensure_ascii=False, indent=2, default=str)}], "isError": False}


def _tool_error(exc: Exception) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": _scrub_surrogates(str(exc))}], "isError": True}


def _req_str(arguments: Dict[str, Any], name: str) -> str:
    val = arguments.get(name)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return val


def _opt_str(arguments: Dict[str, Any], name: str, default: Optional[str] = None) -> Optional[str]:
    val = arguments.get(name)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    return val


def _opt_str_list(arguments: Dict[str, Any], name: str) -> Optional[List[str]]:
    if name not in arguments or arguments[name] is None:
        return None
    val = arguments[name]
    if not isinstance(val, list):
        raise ValueError(f"{name} must be an array of strings")
    return [str(x) for x in val if x is not None]


def _opt_dict_list(arguments: Dict[str, Any], name: str) -> Optional[List[Dict[str, Any]]]:
    if name not in arguments or arguments[name] is None:
        return None
    val = arguments[name]
    if not isinstance(val, list) or any(not isinstance(x, dict) for x in val):
        raise ValueError(f"{name} must be an array of objects")
    if name == "root_causes":
        for idx, item in enumerate(val):
            fixes = item.get("fixes")
            if fixes is not None and (not isinstance(fixes, list) or any(not isinstance(f, str) for f in fixes)):
                raise ValueError(f"root_causes[{idx}].fixes must be an array of strings")
    return val


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def _opt_bool(arguments: Dict[str, Any], name: str, default: bool = False) -> bool:
    value = arguments.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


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
        if start is None or end is None:
            raise ValueError(f"invalid turn range {s}: both start and end are required")
        if start > end:
            raise ValueError(f"invalid turn range {s}: start must be <= end")
        return (start, end)
    n = _parse_int(s, None, "turn", min_value=1)
    if n is None:
        raise ValueError(f"invalid turn value: {s}")
    return (n, n)


def _opt_project(arguments: Dict[str, Any]) -> Optional[pathlib.Path]:
    raw = _opt_str(arguments, "project")
    return pathlib.Path(raw).expanduser() if raw and raw.strip() else None


def _opt_str_dict(arguments: Dict[str, Any], name: str) -> Optional[Dict[str, str]]:
    if name not in arguments or arguments[name] is None:
        return None
    val = arguments[name]
    if not isinstance(val, dict):
        raise ValueError(f"{name} must be an object mapping file paths to notes")
    return {str(k): str(v) for k, v in val.items() if k and v is not None}


def _handle_status(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.project_status(project)


def _handle_start(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    sess = _opt_str(arguments, "session")
    return store.start(
        project,
        _req_str(arguments, "tool"),
        _req_str(arguments, "summary"),
        _opt_str_list(arguments, "files") or [],
        sess,
        intent=_opt_str(arguments, "intent") or "write",
        # Mirror the CLI (`pid_ephemeral=(args.pid is None)`): the MCP server has no
        # host PID to report, so record an ephemeral lease rather than the server's
        # own PID — otherwise liveness tracks the server process, not the agent.
        pid_ephemeral=True,
    )


def _handle_heartbeat(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.heartbeat(
        project,
        _req_str(arguments, "tool"),
        _req_str(arguments, "session"),
        _opt_str(arguments, "summary") or "",
    )


def _handle_finish(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.finish(
        project,
        _req_str(arguments, "tool"),
        _req_str(arguments, "summary"),
        _req_str(arguments, "session"),
        issues=_opt_dict_list(arguments, "issues"),
        push=_parse_bool(arguments.get("push"), False),
        root_causes=_opt_dict_list(arguments, "root_causes"),
        release_notes=_opt_str_list(arguments, "release_notes"),
        file_notes=_opt_str_dict(arguments, "file_notes"),
        no_squash=_parse_bool(arguments.get("no_squash"), False),
        squash=_parse_bool(arguments.get("squash"), False),
        verifications=_opt_str_list(arguments, "verifications"),
        risks=_opt_str_list(arguments, "risks"),
        rollback=_opt_str(arguments, "rollback"),
        why=_opt_str(arguments, "why"),
        problem=_opt_str(arguments, "problem"),
        cause=_opt_str(arguments, "cause"),
        solution=_opt_str(arguments, "solution"),
        tradeoff=_opt_str(arguments, "tradeoff"),
        compat=_opt_str(arguments, "compat"),
    )


def _handle_checkpoint(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    auto_v = _parse_bool(arguments.get("auto"), False)
    summary_v = _opt_str(arguments, "summary")
    if not (summary_v and summary_v.strip()):
        if auto_v:
            summary_v = "auto safety checkpoint"
        else:
            raise ValueError("missing required string field: summary")
    return store.checkpoint(
        project,
        _req_str(arguments, "tool"),
        summary_v,
        _opt_str(arguments, "session"),
        files=_opt_str_list(arguments, "files"),
        mode=_opt_str(arguments, "mode"),
        auto=auto_v,
        phase=_opt_str(arguments, "phase"),
    )


def _handle_remember(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    return store.remember(
        _req_str(arguments, "tool"),
        _req_str(arguments, "key"),
        _req_str(arguments, "category"),
        _req_str(arguments, "text"),
        _opt_project(arguments),
        files=_opt_str_list(arguments, "files"),
        status=_opt_str(arguments, "status") or "active",
        verified=_parse_bool(arguments.get("verified"), False),
        private=_parse_bool(arguments.get("private"), False),
        scope=_opt_str(arguments, "scope"),
        source_session=_opt_str(arguments, "source_session"),
        confidence=_opt_str(arguments, "confidence"),
        expires_at=_opt_str(arguments, "expires_at"),
        superseded_by=_opt_str(arguments, "superseded_by"),
    )


def _handle_recall(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 20, "limit", min_value=1)
    top_k_v = _parse_int(arguments.get("top_k"), None, "top_k", min_value=1)
    query = _opt_str(arguments, "query") or ""
    project = _opt_project(arguments)
    category = _opt_str(arguments, "category")
    limit = limit_v if limit_v is not None else 20
    include_private = _parse_bool(arguments.get("include_private"), False)
    return store.recall(
        query, project, category, limit,
        top_k=top_k_v, include_private=include_private,
    )


def _handle_conversation_search(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    import baton_convo_search as bcs
    query = _req_str(arguments, "query")
    limit_v = _parse_int(arguments.get("limit"), 12, "limit", min_value=1)
    days_v = _parse_int(arguments.get("days"), 0, "days", min_value=0)
    tool = _opt_str(arguments, "tool") or ""
    return bcs.search(query, limit=limit_v or 12, tool=tool, days=days_v or 0)


def _handle_why(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    return store.why(
        _req_str(arguments, "key"),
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
        sha=_opt_str(arguments, "sha"),
        tool=_opt_str(arguments, "tool") or "agent",
        session_id=_opt_str(arguments, "session"),
        force=_parse_bool(arguments.get("force"), False),
        files=_opt_str_list(arguments, "files"),
        checkpoint=_opt_str(arguments, "checkpoint"),
        undo=_parse_bool(arguments.get("undo"), False),
        pre_turn=_parse_bool(arguments.get("pre_turn"), False),
    )


def _reject_mojibake_tree(value: Any, path: str = "arguments") -> None:
    if isinstance(value, str):
        if "\ufffd" in value:
            bad = value.index("\ufffd")
            raise ValueError(
                f"{path} 含 U+FFFD 替换字符（第 {bad} 字符附近：{value[max(0, bad - 12):bad + 12]!r}），拒绝写入提交历史"
            )
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _reject_mojibake_tree(item, f"{path}[{idx}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            _reject_mojibake_tree(k, f"{path}.key")
            _reject_mojibake_tree(v, f"{path}.{k}")


def _handle_commit(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    _reject_mojibake_tree(arguments, "commit")
    release = _parse_bool(arguments.get("release"), False)
    return store.commit(
        project,
        tool=_opt_str(arguments, "tool") or "agent",
        summary=_opt_str(arguments, "summary"),
        commit_type=_opt_str(arguments, "commit_type"),
        tier="full" if release else (_opt_str(arguments, "tier") or "auto"),
        why=_opt_str(arguments, "why"),
        problem=_opt_str(arguments, "problem"),
        cause=_opt_str(arguments, "cause"),
        solution=_opt_str(arguments, "solution"),
        tradeoff=_opt_str(arguments, "tradeoff"),
        root_causes=_opt_dict_list(arguments, "root_causes"),
        release_notes=_opt_str_list(arguments, "release_notes"),
        file_notes=_opt_str_dict(arguments, "file_notes"),
        verifications=_opt_str_list(arguments, "verifications"),
        risks=_opt_str_list(arguments, "risks"),
        compat=_opt_str(arguments, "compat"),
        rollback=_opt_str(arguments, "rollback"),
        issues=_opt_dict_list(arguments, "issues"),
        files=_opt_str_list(arguments, "files"),
        lease_id=_opt_str(arguments, "lease"),
        stage_all=_parse_bool(arguments.get("all"), False),
        from_context=_parse_bool(arguments.get("from_context"), False),
        dry_run=_parse_bool(arguments.get("dry_run"), False),
        strict_hooks=_parse_bool(arguments.get("strict_hooks"), False),
    )


def _handle_amend(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    _reject_mojibake_tree(arguments, "amend")
    release = _parse_bool(arguments.get("release"), False)
    return store.amend(
        project,
        tool=_opt_str(arguments, "tool") or "agent",
        summary=_opt_str(arguments, "summary"),
        commit_type=_opt_str(arguments, "commit_type"),
        tier="full" if release else _opt_str(arguments, "tier"),
        why=_opt_str(arguments, "why"),
        problem=_opt_str(arguments, "problem"),
        cause=_opt_str(arguments, "cause"),
        solution=_opt_str(arguments, "solution"),
        tradeoff=_opt_str(arguments, "tradeoff"),
        root_causes=_opt_dict_list(arguments, "root_causes"),
        release_notes=_opt_str_list(arguments, "release_notes"),
        file_notes=_opt_str_dict(arguments, "file_notes"),
        verifications=_opt_str_list(arguments, "verifications"),
        risks=_opt_str_list(arguments, "risks"),
        compat=_opt_str(arguments, "compat"),
        rollback=_opt_str(arguments, "rollback"),
        issues=_opt_dict_list(arguments, "issues"),
        files=_opt_str_list(arguments, "files"),
        lease_id=_opt_str(arguments, "lease"),
        stage_all=_parse_bool(arguments.get("all"), False),
        dry_run=_parse_bool(arguments.get("dry_run"), False),
        from_context=_parse_bool(arguments.get("from_context"), False),
        strict_hooks=_parse_bool(arguments.get("strict_hooks"), False),
    )


def _handle_trace(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 10, "limit", min_value=1)
    return store.trace(
        project,
        ref=_opt_str(arguments, "ref") or "HEAD",
        limit=limit_v if limit_v is not None else 10,
    )


def _handle_doctor(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if _parse_bool(arguments.get("security"), False):
        return store.security_report()
    return {"problems": store.doctor()}


def _handle_handoff(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    attach_tr = (not _parse_bool(arguments.get("no_transcript"), False)) and _parse_bool(arguments.get("attach_transcript"), True)
    return store.handoff(
        project,
        _req_str(arguments, "tool"),
        _req_str(arguments, "summary"),
        to_tool=_opt_str(arguments, "to") or "any",
        context=_opt_str(arguments, "context") or "",
        session_id=_opt_str(arguments, "session"),
        files=_opt_str_list(arguments, "files"),
        account=_opt_str(arguments, "account"),
        workstream=_opt_str(arguments, "workstream") or "default",
        from_session=_opt_str(arguments, "from_session"),
        attach_transcript=attach_tr,
        budget=_opt_str(arguments, "budget") or "standard",
        since_compact=_parse_bool(arguments.get("since_compact"), False),
        before_user=_parse_int(arguments.get("before_user"), None, "before_user", min_value=1),
        last_n=_parse_int(arguments.get("last_n"), None, "last_n", min_value=1),
        goal=_opt_str(arguments, "goal"),
        completed=_opt_str_list(arguments, "completed"),
        breakpoint=_opt_str(arguments, "breakpoint"),
        decisions=_opt_str_list(arguments, "decisions"),
        next_steps=_opt_str_list(arguments, "next_steps"),
        verification=_opt_str_list(arguments, "verification"),
        constraints=_opt_str_list(arguments, "constraints"),
        rollback=_opt_str(arguments, "rollback"),
    )


def _handle_pickup(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    sess = _opt_str(arguments, "session")
    return store.pickup(
        project,
        _req_str(arguments, "tool"),
        accept=_parse_bool(arguments.get("accept"), False),
        session_id=sess,
        account=_opt_str(arguments, "account"),
        allow_same_tool=_parse_bool(arguments.get("allow_same_tool"), False),
        handoff_id=_opt_str(arguments, "handoff_id"),
        workstream=_opt_str(arguments, "workstream"),
        # Mirror the CLI (`pid_ephemeral=(args.pid is None)`): the MCP server has no
        # host PID to report, so record an ephemeral lease rather than the server's
        # own PID — otherwise liveness tracks the server process, not the agent.
        pid_ephemeral=True,
    )


def _handle_sessions(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    limit_v = _parse_int(arguments.get("limit"), 20, "limit", min_value=1)
    return store.list_local_sessions(
        project,
        tools=_opt_str_list(arguments, "tools"),
        all_projects=_parse_bool(arguments.get("all_projects"), False),
        limit=limit_v if limit_v is not None else 20,
        exclude_sessions=_opt_str_list(arguments, "exclude_sessions") or (),
    )


def _handle_handoff_dismiss(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    return store.dismiss_handoff(
        project,
        handoff_id=_opt_str(arguments, "handoff_id"),
        stale_rescue_only=_parse_bool(arguments.get("stale_rescue_only"), False),
        all_pending=_parse_bool(arguments.get("all_pending"), False),
        tool=_opt_str(arguments, "tool") or "agent",
        session_id=_opt_str(arguments, "session") or "",
    )


def _handle_resume(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    sess = _opt_str(arguments, "session")
    return store.resume(
        project,
        _req_str(arguments, "tool"),
        account=_opt_str(arguments, "account"),
        session_id=sess,
        workstream=_opt_str(arguments, "workstream"),
        handoff_id=_opt_str(arguments, "handoff_id"),
        rescue=_parse_bool(arguments.get("rescue"), False),
        auto_rescue=_parse_bool(arguments.get("auto_rescue"), False),
        from_tool=_opt_str(arguments, "from_tool"),
        from_session=_opt_str(arguments, "from_session"),
        budget=_opt_str(arguments, "budget") or "standard",
        since_compact=_parse_bool(arguments.get("since_compact"), False),
        before_user=_parse_int(arguments.get("before_user"), None, "before_user", min_value=1),
        last_n=_parse_int(arguments.get("last_n"), None, "last_n", min_value=1),
        accept=_parse_bool(arguments.get("accept"), True),
        allow_same_tool=_parse_bool(arguments.get("allow_same_tool"), False),
        # Mirror the CLI (`pid_ephemeral=(args.pid is None)`): the MCP server has no
        # host PID to report, so record an ephemeral lease rather than the server's
        # own PID — otherwise liveness tracks the server process, not the agent.
        pid_ephemeral=True,
    )


def _handle_transcript(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    turn_range = _parse_turn_range(arguments.get("turn"))
    tail_v = _parse_int(arguments.get("tail"), None, "tail", min_value=1)
    return store.transcript_query(
        project,
        _req_str(arguments, "handoff_id"),
        search=_opt_str(arguments, "search"),
        turn_range=turn_range,
        tail=tail_v,
        user_only=_parse_bool(arguments.get("user_only"), False),
        failures_only=_parse_bool(arguments.get("failures_only"), False),
    )


def _handle_hooks_drift(store: baton_core.Store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    timeout_v = _parse_int(arguments.get("timeout"), 15, "timeout", min_value=1)
    return store.hooks_drift(timeout=timeout_v if timeout_v is not None else 15)


def _handle_fleet_list(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    limit_v = _parse_int(arguments.get("limit"), 15, "limit", min_value=1)
    return baton_fleet.FleetManager(store).list_runs(project, limit=limit_v if limit_v is not None else 15)


def _handle_fleet_collect(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).collect(
        project,
        run_id=_opt_str(arguments, "run_id"),
        full_worker=_opt_str(arguments, "full_worker"),
        diff_worker=_opt_str(arguments, "diff_worker"),
    )


def _handle_fleet_show(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).show_worker(
        project,
        _req_str(arguments, "worker"),
        run_id=_opt_str(arguments, "run_id"),
        diff=_parse_bool(arguments.get("diff"), False),
        log_tail=_parse_int(arguments.get("log_tail"), None, "log_tail", min_value=1),
        ensure=_parse_bool(arguments.get("ensure"), False),
    )


def _handle_fleet_ask(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_cast is None:
        raise RuntimeError("baton_cast module unavailable")
    if arguments.get("members") is not None:
        raise ValueError(
            "fleet_ask does not support 'members'; pass a single 'member' or invoke multiple fleet_ask/fleet_job_start calls"
        )
    if arguments.get("timeout") is not None:
        raise ValueError(
            "fleet_ask does not support 'timeout'; configure BATON_CAST_TIMEOUT (minutes) or pass 'verify_timeout' (seconds)"
        )
    target = _opt_str(arguments, "member")
    return baton_cast.run_ask(
        project,
        _req_str(arguments, "task"),
        scene_id=_opt_str(arguments, "scene") or "ask",
        to=target,
        diff_base=_opt_str(arguments, "diff"),
        resume=_opt_str(arguments, "resume"),
        allow_nested=_parse_bool(arguments.get("allow_nested"), False),
        transport=_opt_str(arguments, "transport") or "",
        output_schema=_opt_str(arguments, "output_schema") or None,
        verify_cmd=_opt_str(arguments, "verify_cmd") or "",
        protected_tests=_opt_str_list(arguments, "protected_tests") or [],
        verify_timeout=float(_parse_int(arguments.get("verify_timeout"), 600, "verify_timeout", min_value=1) or 600),
        fixups=_parse_int(arguments.get("fixups"), 0, "fixups", min_value=0) or 0,
    )


def _handle_fleet_wait(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    timeout_v = _parse_int(arguments.get("timeout"), 300, "timeout", min_value=1) or 300
    return baton_fleet.FleetManager(store).wait(
        project, _opt_str(arguments, "run_id"),
        any_worker=_parse_bool(arguments.get("any_worker"), False), timeout=timeout_v,
    )


def _handle_fleet_send(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    timeout_v = _parse_int(arguments.get("timeout"), 180, "timeout", min_value=1) or 180
    return baton_fleet.FleetManager(store).send_to_worker(
        project, _req_str(arguments, "worker"), _req_str(arguments, "message"),
        run_id=_opt_str(arguments, "run_id"),
        wait_turn=_parse_bool(arguments.get("wait"), False),
        timeout=timeout_v,
        followup=_parse_bool(arguments.get("followup"), False),
        force=_parse_bool(arguments.get("force"), False),
        steer=_parse_bool(arguments.get("steer"), False),
        require_supervision=_parse_bool(arguments.get("require_supervision"), False),
    )


def _handle_fleet_stop(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).stop_worker(
        project, _req_str(arguments, "worker"),
        run_id=_opt_str(arguments, "run_id"),
        reason=_opt_str(arguments, "reason") or "user requested",
    )


def _handle_fleet_acknowledge(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).acknowledge_worker(
        project, _req_str(arguments, "worker"),
        run_id=_opt_str(arguments, "run_id"),
        reason=_opt_str(arguments, "reason") or "coordinator inspected worker evidence",
    )


def _handle_fleet_verify(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    timeout_v = _parse_int(arguments.get("timeout"), 300, "timeout", min_value=1) or 300
    return baton_fleet.FleetManager(store).verify_worker(
        project, _req_str(arguments, "worker"),
        run_id=_opt_str(arguments, "run_id"),
        verify_cmd=_req_str(arguments, "verify_cmd"),
        protected_tests=_opt_str_list(arguments, "protected_tests") or [],
        timeout=float(timeout_v),
    )


def _handle_fleet_apply(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).apply_worker(
        project, _req_str(arguments, "pick"),
        run_id=_opt_str(arguments, "run_id"),
        tool=_opt_str(arguments, "tool") or "fleet",
    )


def _handle_fleet_clean(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).clean(
        project, _opt_str(arguments, "run_id"),
        purge_reports=_parse_bool(arguments.get("purge"), False),
    )


def _handle_fleet_adopt(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).adopt(
        project, _opt_str(arguments, "run_id"),
        force=_parse_bool(arguments.get("force"), False),
    )


def _handle_fleet_status(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).status(
        project, _opt_str(arguments, "run_id"),
        worker=_opt_str(arguments, "worker"),
        ensure=_parse_bool(arguments.get("ensure"), False),
    )


def _handle_fleet_settle(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).settle_view(
        project, _opt_str(arguments, "run_id"), worker=_opt_str(arguments, "worker"),
    )


def _handle_fleet_queue(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    fm = baton_fleet.FleetManager(store)
    action = (_opt_str(arguments, "action") or "view").strip().lower()
    if action == "view":
        return fm.queue_view(
            project, _opt_str(arguments, "run_id"), worker=_opt_str(arguments, "worker"),
        )
    if action == "cancel":
        return fm.cancel_queued(
            project, _req_str(arguments, "queue_id"),
            worker=_opt_str(arguments, "worker"), run_id=_opt_str(arguments, "run_id"),
        )
    if action == "clear":
        return fm.queue_clear(
            project, _req_str(arguments, "worker"), run_id=_opt_str(arguments, "run_id"),
        )
    raise ValueError("action must be one of view, cancel, clear")


def _handle_fleet_inbox(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).inbox_view(
        project, _opt_str(arguments, "run_id"),
        all_episodes=_parse_bool(arguments.get("all"), False),
    )


def _handle_fleet_digest(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_fleet is None:
        raise RuntimeError("baton_fleet module unavailable")
    return baton_fleet.FleetManager(store).digest_view(project, _opt_str(arguments, "run_id"))


def _handle_fleet_job_start(store: baton_core.Store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    deps = _opt_str_list(arguments, "depends_on") or []
    request = {
        "project": str(project.resolve()),
        "task": _req_str(arguments, "task"),
        "scene_id": _opt_str(arguments, "scene") or "ask",
        "to": _opt_str(arguments, "member"),
        "resume": _opt_str(arguments, "resume"),
        "diff_base": _opt_str(arguments, "diff"),
        "model": _opt_str(arguments, "model") or "",
        "effort": _opt_str(arguments, "effort") or "",
        "allow_dirty": _parse_bool(arguments.get("allow_dirty"), False),
        "force": _parse_bool(arguments.get("force"), False),
        "allow_nested": _parse_bool(arguments.get("allow_nested"), False),
        "transport": _opt_str(arguments, "transport") or "",
        "output_schema": _opt_str(arguments, "output_schema") or "",
        "verify_cmd": _opt_str(arguments, "verify_cmd") or "",
        "protected_tests": _opt_str_list(arguments, "protected_tests") or [],
        "verify_timeout": float(_parse_int(arguments.get("verify_timeout"), 600, "verify_timeout", min_value=1) or 600),
        "fixups": _parse_int(arguments.get("fixups"), 0, "fixups", min_value=0) or 0,
        "depends_on": deps,
    }
    return baton_jobs.start_background(project, request, depends_on=deps)


def _handle_fleet_job_list(_store, arguments: Dict[str, Any], project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    limit_v = _parse_int(arguments.get("limit"), 20, "limit", min_value=1) or 20
    return baton_jobs.list_jobs(
        project, limit=limit_v,
        all_projects=_parse_bool(arguments.get("all_projects"), False),
    )


def _handle_fleet_job_status(_store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    return baton_jobs.get_job(_req_str(arguments, "job_id"))


def _handle_fleet_job_result(_store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    return baton_jobs.job_result(_req_str(arguments, "job_id"))


def _handle_fleet_job_cancel(_store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    return baton_jobs.cancel_job(_req_str(arguments, "job_id"), reason=_opt_str(arguments, "reason") or "cancelled by user")


def _handle_fleet_job_trace(_store, arguments: Dict[str, Any], _project: pathlib.Path) -> Any:
    if baton_jobs is None:
        raise RuntimeError("baton_jobs module unavailable")
    return baton_jobs.trace_job(_req_str(arguments, "job_id"))


_TOOL_HANDLERS = {
    "status": _handle_status,
    "start": _handle_start,
    "heartbeat": _handle_heartbeat,
    "finish": _handle_finish,
    "checkpoint": _handle_checkpoint,
    "remember": _handle_remember,
    "recall": _handle_recall,
    "conversation_search": _handle_conversation_search,
    "why": _handle_why,
    "timeline": _handle_timeline,
    "checkpoints": _handle_checkpoints,
    "rollback": _handle_rollback,
    "commit": _handle_commit,
    "amend": _handle_amend,
    "trace": _handle_trace,
    "doctor": _handle_doctor,
    "handoff": _handle_handoff,
    "pickup": _handle_pickup,
    "sessions": _handle_sessions,
    "resume": _handle_resume,
    "handoff_dismiss": _handle_handoff_dismiss,
    "transcript": _handle_transcript,
    "hooks_drift": _handle_hooks_drift,
    "fleet_list": _handle_fleet_list,
    "fleet_collect": _handle_fleet_collect,
    "fleet_show": _handle_fleet_show,
    "fleet_ask": _handle_fleet_ask,
    "fleet_wait": _handle_fleet_wait,
    "fleet_send": _handle_fleet_send,
    "fleet_adopt": _handle_fleet_adopt,
    "fleet_stop": _handle_fleet_stop,
    "fleet_acknowledge": _handle_fleet_acknowledge,
    "fleet_verify": _handle_fleet_verify,
    "fleet_apply": _handle_fleet_apply,
    "fleet_clean": _handle_fleet_clean,
    "fleet_status": _handle_fleet_status,
    "fleet_settle": _handle_fleet_settle,
    "fleet_queue": _handle_fleet_queue,
    "fleet_inbox": _handle_fleet_inbox,
    "fleet_digest": _handle_fleet_digest,
    "fleet_job_start": _handle_fleet_job_start,
    "fleet_job_list": _handle_fleet_job_list,
    "fleet_job_status": _handle_fleet_job_status,
    "fleet_job_result": _handle_fleet_job_result,
    "fleet_job_cancel": _handle_fleet_job_cancel,
    "fleet_job_trace": _handle_fleet_job_trace,
}


def _call_tool(name: str, arguments: Dict[str, Any], store: baton_core.Store) -> Dict[str, Any]:
    if not isinstance(arguments, dict):
        return _tool_error(ValueError("tool arguments must be an object"))
    handler = _TOOL_HANDLERS.get(name)
    if handler is None:
        return _tool_error(ValueError(f"Unknown tool: {name}"))
    try:
        raw_proj = arguments.get("project")
        if raw_proj is None or raw_proj == "":
            project = pathlib.Path(".")
        elif isinstance(raw_proj, str):
            project = pathlib.Path(raw_proj).expanduser()
        else:
            raise ValueError("project must be a string")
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
        overview = store.render_overview()
        return {
            "contents": [{
                "uri": uri,
                "mimeType": "text/markdown",
                "text": _scrub_surrogates(overview if isinstance(overview, str) else str(overview)),
            }]
        }
    elif base_uri == "baton://leases":
        rows = []
        for proj in store.registered_projects():
            try:
                st = store.project_status(proj)
            except Exception:
                continue
            if st.get("active_leases") or st.get("expired_leases"):
                rows.append({
                    "project": str(proj),
                    "active_leases": st.get("active_leases", []),
                    "expired_leases": st.get("expired_leases", []),
                })
        payload = rows
    elif base_uri == "baton://memories":
        payload = store.active_memories(include_private=include_private, all_scopes=True)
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
            try:
                st = store.project_status(proj)
            except Exception:
                continue
            for iss in st.get("open_issues", []):
                all_issues.append(dict(iss, project=str(proj)))
        payload = {"issues": all_issues}
    elif base_uri == "baton://handoffs":
        handoff_rows = []
        for proj in store.registered_projects():
            try:
                ho_list = store.list_handoffs(proj, limit=20)
            except Exception:
                continue
            for h in ho_list:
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
                    try:
                        md = store.resolve_bundle_file(proj, str(h["bundle_path"]), "HANDOFF.md")
                    except Exception:
                        md = None
                    if md and md.exists():
                        item["handoff_md_path"] = str(md)
                handoff_rows.append(item)
        payload = handoff_rows
    else:
        raise ValueError(f"Unknown resource: {uri}")
    return {"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(_scrub_surrogates(payload), ensure_ascii=False, default=str)}]}


def _error(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": _scrub_surrogates(message)},
    }


def handle_request(request: Any, store: baton_core.Store) -> Optional[Dict[str, Any]]:
    if not isinstance(request, dict):
        return _error(None, -32600, "Invalid Request: JSON-RPC message must be an object")
    has_id = "id" in request
    request_id = request.get("id")
    method = request.get("method")
    if not isinstance(method, str) or not method:
        if not has_id:
            return None
        return _error(request_id, -32600, "Invalid Request: missing method")
    if not has_id or method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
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
        params = request.get("params")
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto = req_ver if isinstance(req_ver, str) and req_ver in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": proto,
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
    root = pathlib.Path(os.environ.get("AGENT_BATON_HOME", "~/.agent-baton")).expanduser()
    return baton_core.Store(root)


def serve_stdin(store: Optional[baton_core.Store] = None) -> int:
    store = store or _store_from_env()
    buf = getattr(sys.stdin, "buffer", None)
    try:
        if buf is not None:
            while True:
                raw_bytes = buf.readline()
                if not raw_bytes:
                    break
                if not raw_bytes.strip():
                    continue
                try:
                    raw = raw_bytes.decode("utf-8", "strict")
                    request = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    response = _error(None, -32700, "Parse error")
                else:
                    try:
                        response = handle_request(request, store)
                    except Exception as exc:
                        req_id = request.get("id") if isinstance(request, dict) else None
                        response = _error(req_id, -32603, f"Internal error: {exc}")
                if response is not None:
                    sys.stdout.write(json.dumps(_scrub_surrogates(response), ensure_ascii=False) + "\n")
                    sys.stdout.flush()
        else:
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
                    sys.stdout.write(json.dumps(_scrub_surrogates(response), ensure_ascii=False) + "\n")
                    sys.stdout.flush()
    except BrokenPipeError:
        return 0
    return 0

"""Independent CLI for the Memory Service (stdlib only, no BATON imports)."""
from __future__ import annotations

import argparse
import json
import os
import sys

from clients.memory_client import MemoryClient, MemoryUnavailable


def _parse_scope(value: str) -> dict:
    parts = value.split(":", 2)
    if len(parts) != 3 or not all(parts):
        raise argparse.ArgumentTypeError("scope must be tenant_id:scope_id:scope_type")
    tenant_id, scope_id, scope_type = parts
    if scope_type not in ("global", "project", "personal"):
        raise argparse.ArgumentTypeError("scope_type must be global, project or personal")
    return {"tenant_id": tenant_id, "scope_id": scope_id, "scope_type": scope_type}


def _client(args: argparse.Namespace) -> MemoryClient:
    base_url = (args.url or os.environ.get("BATON_MEMORY_URL")
                or os.environ.get("MEMORY_URL") or "http://127.0.0.1:8787")
    token = (args.token or os.environ.get("BATON_MEMORY_TOKEN")
             or os.environ.get("MEMORY_TOKEN"))
    if not token:
        raise SystemExit("error: --token or BATON_MEMORY_TOKEN/MEMORY_TOKEN is required")
    return MemoryClient(base_url, token)


def _emit(response) -> int:
    print(json.dumps(response.body, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if response.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="memory-cli", description="Independent memory service CLI")
    parser.add_argument("--url", default=None, help="service URL (default $BATON_MEMORY_URL, $MEMORY_URL or http://127.0.0.1:8787)")
    parser.add_argument("--token", default=None, help="bearer token (default $BATON_MEMORY_TOKEN or $MEMORY_TOKEN)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create", help="create a memory")
    p.add_argument("--scope", required=True, type=_parse_scope)
    p.add_argument("--key", required=True)
    p.add_argument("--category", required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--source-id", required=True)
    p.add_argument("--source-type", default="agent", choices=["agent", "human", "import", "system"])
    p.add_argument("--visibility", default="public", choices=["public", "private"])
    p.add_argument("--event-time")
    p.add_argument("--expires-at")
    p.add_argument("--idempotency-key")

    p = sub.add_parser("revise", help="append a revision")
    p.add_argument("memory_id")
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--text", required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--valid-from")
    p.add_argument("--valid-to")
    p.add_argument("--occurred-start")
    p.add_argument("--idempotency-key")

    p = sub.add_parser("revoke", help="revoke a memory")
    p.add_argument("memory_id")
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--reason", required=True)
    p.add_argument("--idempotency-key")

    p = sub.add_parser("delete", help="delete a memory")
    p.add_argument("memory_id")
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--reason", default="deleted via CLI")
    p.add_argument("--idempotency-key")

    p = sub.add_parser("visibility", help="change visibility")
    p.add_argument("memory_id")
    p.add_argument("--visibility", required=True, choices=["public", "private"])
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--reason", required=True)
    p.add_argument("--idempotency-key")

    p = sub.add_parser("get", help="read the current memory projection")
    p.add_argument("memory_id")

    p = sub.add_parser("history", help="read revision history")
    p.add_argument("memory_id")

    p = sub.add_parser("search", help="search memories")
    p.add_argument("query")
    p.add_argument("--scope", action="append", required=True, type=_parse_scope)
    p.add_argument("--top-k", type=int)
    p.add_argument("--category")
    p.add_argument("--as-of")
    p.add_argument("--timezone")
    p.add_argument("--time-intent", choices=["instant", "date"])
    p.add_argument("--mode", choices=["lexical", "semantic", "hybrid"])
    p.add_argument("--min-receipt")

    p = sub.add_parser("context", help="build bounded context")
    p.add_argument("--scope", action="append", required=True, type=_parse_scope)
    p.add_argument("--query")
    p.add_argument("--limit", type=int)
    p.add_argument("--max-chars", type=int)
    p.add_argument("--category")
    p.add_argument("--as-of")
    p.add_argument("--timezone")
    p.add_argument("--time-intent", choices=["instant", "date"])

    p = sub.add_parser("snapshot", help="export a full consistent snapshot")
    p.add_argument("--scope", action="append", required=True, type=_parse_scope)
    p.add_argument("--limit", type=int)
    p.add_argument("--cursor")
    p.add_argument("--category")
    p.add_argument("--as-of")
    p.add_argument("--timezone")
    p.add_argument("--time-intent", choices=["instant", "date"])

    sub.add_parser("status", help="service status")
    return parser


def _clean(mapping: dict) -> dict:
    return {key: value for key, value in mapping.items() if value is not None}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    client = _client(args)
    try:
        if args.command == "create":
            payload = {
                "scope": args.scope,
                "key": args.key,
                "category": args.category,
                "text": args.text,
                "source": {"source_id": args.source_id, "source_type": args.source_type},
                "visibility": args.visibility,
            }
            if args.event_time:
                payload["event_time"] = args.event_time
            if args.expires_at:
                payload["expires_at"] = args.expires_at
            response = client.create_memory(payload, idempotency_key=args.idempotency_key)
        elif args.command == "revise":
            payload = _clean({
                "expected_revision": args.expected_revision,
                "text": args.text,
                "reason": args.reason,
                "valid_from": args.valid_from,
                "valid_to": args.valid_to,
                "occurred_start": args.occurred_start,
            })
            response = client.revise_memory(args.memory_id, payload, idempotency_key=args.idempotency_key)
        elif args.command == "revoke":
            response = client.revoke_memory(
                args.memory_id,
                {"expected_revision": args.expected_revision, "reason": args.reason},
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "delete":
            response = client.delete_memory(
                args.memory_id,
                expected_revision=args.expected_revision,
                reason=args.reason,
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "visibility":
            response = client.set_visibility(
                args.memory_id,
                {
                    "visibility": args.visibility,
                    "expected_revision": args.expected_revision,
                    "reason": args.reason,
                },
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "get":
            response = client.get_memory(args.memory_id)
        elif args.command == "history":
            response = client.history(args.memory_id)
        elif args.command == "search":
            response = client.search(_clean({
                "query": args.query,
                "scopes": args.scope,
                "top_k": args.top_k,
                "category": args.category,
                "as_of": args.as_of,
                "timezone": args.timezone,
                "time_intent": args.time_intent,
                "mode": args.mode,
                "min_receipt": args.min_receipt,
            }))
        elif args.command == "context":
            response = client.context(_clean({
                "scopes": args.scope,
                "query": args.query,
                "limit": args.limit,
                "max_chars": args.max_chars,
                "category": args.category,
                "as_of": args.as_of,
                "timezone": args.timezone,
                "time_intent": args.time_intent,
            }))
        elif args.command == "snapshot":
            response = client.snapshot(_clean({
                "scopes": args.scope,
                "limit": args.limit,
                "cursor": args.cursor,
                "category": args.category,
                "as_of": args.as_of,
                "timezone": args.timezone,
                "time_intent": args.time_intent,
            }))
        else:
            response = client.status()
    except MemoryUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    return _emit(response)


if __name__ == "__main__":
    raise SystemExit(main())

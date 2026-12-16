"""Identifier, clock and content-hash helpers for the governance core."""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any


def utcnow() -> str:
    """Timezone-aware ISO 8601 with millisecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def memory_id() -> str:
    return "mem_" + uuid.uuid4().hex


def source_id() -> str:
    return "src_" + uuid.uuid4().hex


def claim_id() -> str:
    return "clm_" + uuid.uuid4().hex


def conflict_id() -> str:
    return "cfl_" + uuid.uuid4().hex


def event_id() -> str:
    return "evt_" + uuid.uuid4().hex


def receipt_id() -> str:
    return "rcpt_" + secrets.token_hex(12)


def request_id() -> str:
    return "req_" + secrets.token_hex(12)


def content_hash(payload: Any) -> str:
    """Deterministic ``sha256:<hex>`` over canonical JSON."""
    material = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(material).hexdigest()


def text_hash(text: str) -> str:
    return content_hash({"text": text})

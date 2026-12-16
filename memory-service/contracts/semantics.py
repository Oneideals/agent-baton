"""Cross-field rules a shape validator cannot express.

The central rule is that a failure of the authoritative path must never look
like a successful empty result, and degraded/unavailable responses must name a
reason.
"""
from __future__ import annotations

from typing import Any


def check_search_semantics(payload: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    status = payload.get("status")
    items = payload.get("items", [])
    if status in {"degraded", "unavailable"} and not payload.get("reason"):
        errors.append(f"{status} response must include a reason")
    if status == "ok" and not items:
        errors.append("ok response must contain at least one item")
    if status == "empty" and items:
        errors.append("empty response must not contain items")
    if status == "insufficient_evidence" and items:
        errors.append("insufficient_evidence response must not expose candidate items as answers")
    if status == "conflict" and not payload.get("conflicts"):
        errors.append("conflict response must list the conflicting candidates")
    return errors

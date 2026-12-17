"""Warm-round-v1 prompt fragments shared by dispatch and the steward."""
from __future__ import annotations

import pathlib
import shlex
from typing import Any, Dict, Optional

from baton_fleet_state import ROUND_PROTOCOL


def round_metadata_line(round_num: int, delivery_id: str) -> str:
    return f"[Baton round metadata] round={int(round_num)} delivery_id={delivery_id}"


def head_marker(round_num: int, delivery_id: str) -> str:
    return f"<!-- baton-round: {int(round_num)} {delivery_id} -->"


def tail_marker(round_num: int, delivery_id: str) -> str:
    return f"<!-- baton-round-end: {int(round_num)} {delivery_id} -->"


def round_delivery_block(*, round_num: int, delivery_id: str, report_path: pathlib.Path,
                         report_writable: bool, binding: str = "report_token") -> str:
    """Round identity + report contract appended to v2 prompts."""
    meta = round_metadata_line(round_num, delivery_id)
    head = head_marker(round_num, delivery_id)
    tail = tail_marker(round_num, delivery_id)
    if report_writable:
        lines = [
            f"{meta}",
            f"   Round report contract: overwrite `{report_path}` with this round's complete result.",
            f"   The first 3 non-empty lines MUST include this exact standalone marker line: `{head}`",
            f"   End the report with this exact standalone line: `{tail}`",
            "   Never append a previous round's report; stale or missing markers cannot be settled.",
        ]
        return "\n".join(lines) + "\n"
    lines = [
        f"{meta}",
        "   This workspace cannot write a report file. Print a short summary first, then the complete "
        "result in your final reply, conclusion first, plain text.",
        "   Begin the final reply with the stable line `FLEET FINAL RESULT`, followed within the first 3 non-empty "
        f"lines by this exact standalone marker line: `{head}` and end with `{tail}`.",
        "   Do not attempt a report write, disable sandboxes, or bypass permissions.",
    ]
    return "\n".join(lines) + "\n"


def completion_step_v2(*, binding: str = "report_token", report_writable: bool = True) -> str:
    return (
        "   b) Completion: keep the full final response and the assigned report; write only for this round. "
        "The coordinator's steward observes the terminal and report; do NOT invoke hc send from the worker.\n"
    )


def followup_round_prompt(
    *,
    run_id: str,
    worker: Dict[str, Any],
    round_num: int,
    delivery_id: str,
    message: str,
    report_path: pathlib.Path,
    report_writable: bool,
    binding: str,
) -> str:
    """Build a self-contained follow-up round prompt (same deliverable contract)."""
    mode_rule = (
        "READ-ONLY MODE: Do NOT create, edit, or delete any workspace/repository files "
        "(except writing your assigned report file below)."
        if worker.get("mode") == "ro"
        else f"READ-WRITE SANDBOX MODE: stay inside `{worker.get('cwd') or worker.get('sandbox') or ''}`; do NOT git push."
    )
    header = (
        f"[Baton Fleet Run {run_id} | Worker: {worker.get('name')} ({worker.get('agent')}) | "
        f"Mode: {str(worker.get('mode') or 'ro').upper()} | Round: {int(round_num)}]\n"
        f"Assignment (follow-up round {int(round_num)}):\n{message}\n\n"
        f"Round Protocol ({ROUND_PROTOCOL}):\n"
        f"1. This is a fresh round on the same live session; treat the message above as the complete current assignment.\n"
        f"2. Mode constraint: {mode_rule}\n"
        f"3. Deliverable contract:\n"
        + (f"   a) Overwrite the result report at: `{report_path}`\n" if report_writable
           else "   a) Report file writes are unavailable in this workspace; deliver in the final reply.\n")
        + round_delivery_block(
            round_num=round_num, delivery_id=delivery_id, report_path=report_path,
            report_writable=report_writable, binding=binding,
        )
        + completion_step_v2(binding=binding, report_writable=report_writable)
    )
    return header

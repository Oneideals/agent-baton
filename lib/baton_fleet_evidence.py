"""Evidence ladder, report sampling, provenance archives (Phase 0).

Pure filesystem/transcript helpers used by the canonical evaluator and
steward.  No state mutation except ``archive_*`` helpers which only write
inside the run's ``rounds/`` directory through the sidecar writer.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from baton_fleet_state import (
    REPORT_ARCHIVE_MAX_BYTES,
    RunPaths,
    SidecarStore,
    atomic_write_text,
    epoch_from_iso,
    is_protocol_v2,
    now_utc,
)

MAX_REPORT_READ_BYTES = 16 * 1024 * 1024
DEFAULT_SCREEN_FINAL_LINES = 300
MAX_SCREEN_FINAL_LINES = 1000
ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)


def normalize_screen_text(text: Any) -> str:
    """Strip ANSI escapes and normalize line endings/whitespace for screen evidence."""
    out = ANSI_ESCAPE_RE.sub("", str(text or ""))
    out = out.replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in out.split("\n")).strip("\n")


def clamp_screen_lines(lines: Any, default: int = DEFAULT_SCREEN_FINAL_LINES) -> int:
    try:
        value = int(lines)
    except (TypeError, ValueError):
        value = default
    return max(1, min(MAX_SCREEN_FINAL_LINES, value))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_report(path: pathlib.Path) -> Dict[str, Any]:
    """Read report file for token/evidence checks.  Never follows directories."""
    out: Dict[str, Any] = {
        "exists": False, "non_empty": False, "size": None, "mtime_ns": None,
        "sha256": None, "text": None, "error": None,
    }
    try:
        st = path.stat()
    except FileNotFoundError:
        return out
    except OSError as exc:
        out["error"] = f"stat:{exc}"
        return out
    if not path.is_file():
        out["error"] = "not_a_file"
        return out
    out.update({"exists": True, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)})
    if st.st_size <= 0:
        return out
    if st.st_size > MAX_REPORT_READ_BYTES:
        # Large report: still hash for stability, but do not parse/unbounded load.
        try:
            h = hashlib.sha256()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            out.update({"sha256": h.hexdigest(), "non_empty": True, "error": "report_too_large"})
        except OSError as exc:
            out["error"] = f"read:{exc}"
        return out
    try:
        data = path.read_bytes()
    except OSError as exc:
        out["error"] = f"read:{exc}"
        return out
    out.update({
        "non_empty": len(data) > 0,
        "sha256": sha256_bytes(data),
        "text": data.decode("utf-8", errors="replace"),
    })
    return out


def sample_report(path: pathlib.Path) -> Dict[str, Any]:
    """Small complete stat/sha sample used for quiet and close-grace stability."""
    out: Dict[str, Any] = {
        "exists": False, "size": None, "mtime_ns": None, "sha256": None,
        "ts": dt.datetime.now(dt.timezone.utc).timestamp(),
    }
    try:
        st = path.stat()
    except FileNotFoundError:
        return out
    except OSError:
        out["error"] = "stat_failed"
        return out
    if not path.is_file():
        return out
    out.update({"exists": True, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)})
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        out["sha256"] = h.hexdigest()
    except OSError:
        out["error"] = "read_failed"
        out["sha256"] = None
    return out


def update_quiet_tracker(
    tracker: Optional[Dict[str, Any]],
    sample: Dict[str, Any],
    *,
    now: Optional[float] = None,
    quiet_seconds: float = 2.0,
    max_samples: int = 6,
) -> Dict[str, Any]:
    """Update Q (quiet) samples for report presence/content.

    `stable` requires a trailing run of present/complete observations with
    identical content (same sha256/size/mtime_ns) spanning at least
    ``quiet_seconds``.  A later changed or removed observation resets the run
    and can never reuse an older pair.  The run start is carried in the
    tracker, so fast poll intervals settle once content has truly been quiet
    even when the sample window holds only a few observations.
    Absence stability is tracked separately when the file does not exist.
    """
    ts = float(now if now is not None else sample.get("ts") or dt.datetime.now(dt.timezone.utc).timestamp())
    tracker = dict(tracker or {})
    samples: List[Dict[str, Any]] = list(tracker.get("samples") or [])
    prev_sample = samples[-1] if samples else None
    prev_stable_sha = tracker.get("stable_sha256")
    prev_stable_since = tracker.get("stable_since")
    sample_clean = {
        "exists": bool(sample.get("exists")),
        "size": sample.get("size"),
        "mtime_ns": sample.get("mtime_ns"),
        "sha256": sample.get("sha256"),
        "ts": ts,
    }
    if sample_clean["exists"] and sample_clean["sha256"]:
        complete = sample_clean["size"] is not None and sample_clean["mtime_ns"] is not None
    else:
        complete = True
    sample_clean["complete"] = complete
    samples.append(sample_clean)
    samples = samples[-max_samples:]

    def _is_empty_or_missing(s: Dict[str, Any]) -> bool:
        if not s.get("exists"):
            return True
        size = s.get("size")
        return size is not None and int(size) == 0 and not s.get("sha256")

    # Presence stability (content samples): continue the trailing run only
    # when the previous observation was present/complete and identical. A
    # stale earlier run must never mark the report stable after a later
    # observation changed or removed it.
    new_present_complete = bool(
        sample_clean.get("exists") and sample_clean.get("complete") and sample_clean.get("sha256")
    )
    prev_present_complete = bool(
        prev_sample
        and prev_sample.get("exists")
        and prev_sample.get("complete")
        and prev_sample.get("sha256")
    )
    same = bool(
        new_present_complete
        and prev_present_complete
        and prev_sample.get("sha256") == sample_clean.get("sha256")
        and prev_sample.get("size") == sample_clean.get("size")
        and prev_sample.get("mtime_ns") == sample_clean.get("mtime_ns")
    )
    if same:
        prev_ts = float(prev_sample.get("ts") or 0.0)
        run_start = prev_ts
        # Extend the prior trailing run when it was the same content.  The
        # guard on prev_ts >= stable_since keeps stale/foreign trackers from
        # inventing a longer span.
        try:
            since = float(prev_stable_since) if prev_stable_since is not None else None
        except (TypeError, ValueError):
            since = None
        if (
            prev_stable_sha == sample_clean.get("sha256")
            and since is not None
            and prev_ts >= since
        ):
            run_start = since
        span = max(0.0, ts - run_start)
        stable = span >= quiet_seconds
        tracker.update({
            "samples": samples, "stable": stable, "stable_seconds": span,
            "stable_sha256": sample_clean.get("sha256"), "stable_since": run_start,
        })
        if stable:
            return tracker
    else:
        tracker.update({
            "samples": samples, "stable": False, "stable_seconds": 0.0,
            "stable_sha256": None, "stable_since": None,
        })

    # Absence stability (for report_writable missing/empty -> attention after quiet).
    # An existing zero-byte report is treated as absent for stability tracking,
    # while the observation keeps ``exists=True`` so the reason is report_empty.
    if _is_empty_or_missing(sample_clean):
        tracker["absent_stable_seconds"] = abs_stable_seconds(samples, now=ts, quiet_seconds=quiet_seconds)
    else:
        tracker["absent_stable_seconds"] = 0.0
    return tracker


def abs_stable_seconds(samples: Sequence[Dict[str, Any]], *, now: float, quiet_seconds: float = 2.0) -> float:
    """Seconds since the last present sample (or first absent/empty sample) for absent files."""
    last_existing = None
    first_absent = None
    for s in samples:
        present = bool(s.get("exists")) and not (
            s.get("size") is not None and int(s.get("size") or 0) == 0 and not s.get("sha256")
        )
        if present:
            last_existing = s.get("ts")
            first_absent = None
        elif first_absent is None:
            first_absent = s.get("ts")
    if first_absent is None:
        return 0.0
    start = max(float(first_absent), float(last_existing or 0))
    return max(0.0, float(now) - start)


def close_samples_stable(
    samples: Sequence[Dict[str, Any]],
    *,
    quiet_seconds: float = 2.0,
    min_samples: int = 2,
) -> Dict[str, Any]:
    """B-strict close sample check: trailing run of complete identical samples spans quiet_seconds."""
    def _complete(s: Any) -> bool:
        return bool(
            isinstance(s, dict) and s.get("exists") and s.get("sha256")
            and s.get("size") is not None and s.get("mtime_ns") is not None
        )

    def _same(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        return (
            a.get("sha256") == b.get("sha256")
            and a.get("size") == b.get("size")
            and a.get("mtime_ns") == b.get("mtime_ns")
        )

    complete = [s for s in samples if _complete(s)]
    # Absent report samples are not success samples; stability only meaningful for present file.
    if len(complete) < min_samples or not samples or not _complete(samples[-1]):
        return {"stable": False, "stable_seconds": 0.0, "samples": len(samples), "complete_samples": len(complete)}
    # Walk back the trailing run of identical complete samples ending at the
    # latest sample.  Stability holds when that run spans the quiet window; a
    # changed or incomplete latest sample resets the run.
    latest = samples[-1]
    first = latest
    for s in reversed(samples[:-1]):
        if not _complete(s) or not _same(s, latest):
            break
        first = s
    span = max(0.0, float(latest.get("ts") or 0) - float(first.get("ts") or 0))
    stable = bool(span >= quiet_seconds)
    return {"stable": stable, "stable_seconds": span, "samples": len(samples), "complete_samples": len(complete)}


def parse_hc_read_result(raw: Any) -> Dict[str, Any]:
    """Parse `hc read --json --lines N` (ReadResult {text, complete, how, why})."""
    if not isinstance(raw, dict):
        return {
            "text": normalize_screen_text(raw),
            "complete": False,
            "how": "unknown",
            "why": "unparseable",
            "blocked": False,
            "error": True,
            "non_empty": bool(normalize_screen_text(raw).strip()),
            "truncated": False,
        }
    text = normalize_screen_text(raw.get("text"))
    why = raw.get("why")
    raw_error = raw.get("error")
    if not why:
        if isinstance(raw_error, str) and raw_error:
            why = raw_error
        elif raw_error:
            why = str(raw.get("kind") or "error")
        elif raw.get("kind"):
            why = str(raw.get("kind"))
    complete = bool(raw.get("complete"))
    blocked = why == "blocked"
    # Preserve an explicit transport/parse error flag across repeated parsing:
    # `hc_read_json` falls back to a synthetic error dict on timeout/non-JSON.
    error = bool(raw_error) or why in ("error", "command_failed", "unparseable")
    return {
        "text": text,
        "complete": complete,
        "how": str(raw.get("how") or "unknown"),
        "why": why,
        "blocked": blocked,
        "error": error,
        "non_empty": bool(text.strip()),
        "truncated": bool(raw.get("truncated", False)),
    }


def screen_final_evidence(
    samples: Sequence[Dict[str, Any]],
    *,
    lines: int = 300,
    quiet_seconds: float = 2.0,
    captured_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Build explicit screen_final evidence from stable complete ReadResult samples."""
    def _is_usable(s: Any) -> bool:
        return bool(
            isinstance(s, dict) and s.get("complete") and not s.get("blocked") and not s.get("error")
            and str(s.get("text") or "").strip()
        )

    last_two = list(samples)[-2:]
    if len(last_two) < 2 or not all(_is_usable(s) for s in last_two):
        return {"valid": False, "reason": "screen_samples_insufficient"}
    a, b = last_two[0], last_two[1]
    sa = sha256_text(str(a.get("text") or ""))
    sb = sha256_text(str(b.get("text") or ""))
    span = float(b.get("ts") or 0) - float(a.get("ts") or 0)
    if sa != sb or span < quiet_seconds:
        return {"valid": False, "reason": "screen_unstable"}
    text = str(b.get("text") or "")
    return {
        "valid": True,
        "text": text,
        "complete": True,
        "stable": True,
        "blocked": False,
        "error": False,
        "lines": int(lines),
        "captured_at": captured_at or now_utc(),
        "sha256": sb,
        "truncated": bool(b.get("truncated")),
        "degraded": True,
        "how": str(b.get("how") or "unknown"),
    }


# ---------------------------------------------------------------------------
# Transcript final message evidence (baton_transcripts adapters)
# ---------------------------------------------------------------------------

def _turn_epoch(ts: Any) -> Optional[float]:
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    ep = epoch_from_iso(ts)
    if ep is not None:
        return ep
    try:
        import baton_transcripts as bt
        norm = bt.normalize_timestamp(ts)
        return epoch_from_iso(norm)
    except Exception:
        return None


def _cwd_matches(candidate: str, roots: Sequence[str]) -> bool:
    if not candidate:
        return False
    cpath = pathlib.Path(candidate).expanduser().resolve() if candidate.startswith(("/", "~")) else None
    for root in roots:
        if not root:
            continue
        try:
            r = pathlib.Path(root).expanduser().resolve()
        except Exception:
            continue
        if cpath is not None:
            if cpath == r or cpath.is_relative_to(r) or r.is_relative_to(cpath):
                return True
        elif str(candidate) == str(root) or str(root).startswith(str(candidate)):
            return True
    return False


def find_transcript_final(
    project_root: pathlib.Path,
    worker: Dict[str, Any],
    round_doc: Dict[str, Any],
    *,
    run_id: Optional[str] = None,
    delivery_baseline_epoch: Optional[float] = None,
    transcript_samples: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Locate a unique current-round final assistant message in local transcripts.

    Multi-binding cwd match + session contains run_id/worker marker + final
    assistant message timestamp >= delivery baseline + unique non-empty.
    """
    try:
        import baton_transcripts as bt
    except Exception as exc:
        return {"valid": False, "reason": f"transcripts_unavailable:{exc}"}
    agent = str(worker.get("agent") or "")
    try:
        tool = bt.canonical_tool_name(agent)
    except Exception:
        return {"valid": False, "reason": "unknown_agent_adapter"}
    if tool not in bt.ADAPTERS:
        return {"valid": False, "reason": "adapter_unavailable"}
    rid = str(run_id or round_doc.get("run_id") or "")
    name = str(worker.get("name") or round_doc.get("worker") or "")
    roots = [str(project_root), str(worker.get("cwd") or ""), str(worker.get("sandbox") or "")]
    baseline = delivery_baseline_epoch
    if baseline is None:
        baseline = epoch_from_iso(round_doc.get("delivered_at") or round_doc.get("created_at"))
    candidates: List[Dict[str, Any]] = []
    try:
        sessions = bt.discover_sessions(project_root, tools=[tool], all_projects=False, limit=30)
    except Exception:
        sessions = []
    for desc in sessions:
        if desc.tool != tool:
            continue
        if not _cwd_matches(desc.cwd, roots):
            # Discovery already matches project/subdir, but sandbox cwds may differ
            # across tools; require at least one binding cwd match.
            continue
        try:
            tr = bt.load_transcript(tool, desc.session_id, project_root)
        except Exception:
            continue
        if tr is None or not tr.turns:
            continue
        marker_match = False
        for t in tr.turns:
            text = str(t.text or "")
            if rid and rid in text:
                marker_match = True
                break
            if name and name in text:
                marker_match = True
                break
        if not marker_match:
            continue
        assistant_turns = [
            t for t in tr.turns
            if t.role == "assistant" and not t.is_compaction and str(t.text or "").strip()
            # A mid-turn assistant message that also issues tool calls is not a
            # final answer; accepting it would stabilize during a long tool run.
            and not getattr(t, "tool_calls", None)
        ]
        if not assistant_turns:
            continue
        last_a = assistant_turns[-1]
        msg_epoch = _turn_epoch(last_a.ts)
        if baseline is not None and (msg_epoch is None or msg_epoch + 0.5 < float(baseline)):
            continue
        text = bt.redact_unbounded(str(last_a.text or ""))
        if not text.strip():
            continue
        candidates.append({
            "valid": True,
            "text": text,
            "raw_text_sha256": sha256_text(str(last_a.text or "")),
            "source_path": tr.source_path or desc.source_path,
            "session_id": tr.session_id or desc.session_id,
            "message_ts": last_a.ts,
            "message_epoch": msg_epoch,
            "delivery_baseline_epoch": float(baseline) if baseline is not None else None,
            "how": "transcript_final",
            "tool": tool,
            "marker_match": marker_match,
            "run_id": rid,
            "worker": name,
            "title": desc.title,
            "bytes": len(text.encode("utf-8")),
            "redacted": text != str(last_a.text or ""),
            "truncated": False,
            "complete": True,
        })
    # Deduplicate by (session_id, source_path, message_ts)
    uniq: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for c in candidates:
        uniq[(str(c["session_id"]), str(c["source_path"]), str(c["message_ts"]))] = c
    candidates = list(uniq.values())
    if len(candidates) == 0:
        return {"valid": False, "reason": "transcript_candidate_not_found"}
    if len(candidates) > 1:
        # Multiple sessions matching the same marker are ambiguous: never guess.
        sessions = {str(c.get("session_id") or c.get("source_path") or "") for c in candidates}
        if len(sessions) > 1:
            return {"valid": False, "reason": "transcript_ambiguous_candidates", "count": len(sessions)}
    return candidates[0]


# ---------------------------------------------------------------------------
# Provenance archives
# ---------------------------------------------------------------------------

def _archive_excerpt(text: str) -> Tuple[str, bool, int]:
    raw = str(text or "")
    data = raw.encode("utf-8")
    truncated = len(data) > REPORT_ARCHIVE_MAX_BYTES
    if truncated:
        data = data[:REPORT_ARCHIVE_MAX_BYTES]
        raw = data.decode("utf-8", errors="ignore")
    return raw, truncated, len(raw.encode("utf-8"))


def archive_final_message(paths: RunPaths, *, worker: str, round_num: int, delivery_id: str,
                          evidence: Dict[str, Any]) -> Dict[str, Any]:
    """Write rounds/<worker>.r<N>.<did>.final-message.md (max 64KiB) with provenance header."""
    text, truncated, nbytes = _archive_excerpt(str(evidence.get("text") or ""))
    provenance = {
        "source_path": evidence.get("source_path"),
        "session_id": evidence.get("session_id"),
        "message_ts": evidence.get("message_ts"),
        "how": evidence.get("how") or "transcript_final",
        "complete": bool(evidence.get("complete", True)),
        "lines": evidence.get("lines"),
        "sha256": evidence.get("raw_text_sha256") or sha256_text(str(evidence.get("text") or "")),
        "bytes": nbytes,
        "redacted": bool(evidence.get("redacted", False)),
        "truncated": bool(truncated or evidence.get("truncated", False)),
        "archived_at": now_utc(),
    }
    header = "\n".join([
        "---",
        "kind: fleet-final-message",
        f"run_id: {json.dumps(paths.run_id)}",
        f"worker: {json.dumps(worker)}",
        f"round: {int(round_num)}",
        f"delivery_id: {json.dumps(delivery_id)}",
        f"source_path: {json.dumps(provenance['source_path'])}",
        f"session_id: {json.dumps(provenance['session_id'])}",
        f"message_ts: {json.dumps(provenance['message_ts'])}",
        f"how: {json.dumps(provenance['how'])}",
        f"complete: {'true' if provenance['complete'] else 'false'}",
        f"sha256: {json.dumps(provenance['sha256'])}",
        f"bytes: {provenance['bytes']}",
        f"redacted: {'true' if provenance['redacted'] else 'false'}",
        f"truncated: {'true' if provenance['truncated'] else 'false'}",
        "---",
        "",
    ])
    content = header + text + ("\n" if text and not text.endswith("\n") else "")
    if paths.rounds_dir.is_dir():
        atomic_write_text(paths.round_file(worker, round_num, delivery_id, ".final-message.md"), content, create_parent=False)
    return provenance


def archive_report(paths: RunPaths, *, worker: str, round_num: int, delivery_id: str,
                   text: str) -> Dict[str, Any]:
    body, truncated, nbytes = _archive_excerpt(str(text or ""))
    content = body + ("\n" if body and not body.endswith("\n") else "")
    if paths.rounds_dir.is_dir():
        atomic_write_text(paths.round_file(worker, round_num, delivery_id, ".report.md"), content, create_parent=False)
    return {
        "source_path": f"rounds/{paths.round_file(worker, round_num, delivery_id, '.report.md').name}",
        "sha256": sha256_text(str(text or "")),
        "bytes": nbytes,
        "truncated": truncated,
        "how": "report_archive",
        "redacted": False,
        "complete": not truncated,
    }


def _redact_screen_text(text: str) -> str:
    try:
        import baton_transcripts as bt
        return str(bt.redact_unbounded(str(text or "")))
    except Exception:
        return str(text or "")


def archive_screen(
    paths: RunPaths, *, worker: str, round_num: int, delivery_id: str, text: str,
    kind: str = "fleet-screen-final", complete: bool = True, how: str = "screen",
    lines: Optional[int] = None, captured_at: Optional[str] = None,
    truncated: bool = False, source_path: Optional[str] = None,
    session_id: Optional[str] = None, message_ts: Optional[str] = None,
) -> Dict[str, Any]:
    """Write ``rounds/<worker>.r<N>.<did>.screen.txt`` with provenance header.

    Mirrors ``archive_final_message``: redact credentials before applying the
    64 KiB archive cap and prefix a YAML provenance header.
    """
    raw = str(text or "")
    redacted_text = _redact_screen_text(raw)
    redacted = redacted_text != raw
    body, cut, nbytes = _archive_excerpt(redacted_text)
    is_truncated = bool(cut or truncated)
    archived_at = now_utc()
    path = paths.round_file(worker, round_num, delivery_id, ".screen.txt")
    rel = f"rounds/{path.name}"
    provenance: Dict[str, Any] = {
        "source_path": source_path or rel,
        "session_id": session_id,
        "message_ts": message_ts or captured_at,
        "captured_at": captured_at or archived_at,
        "how": how or "screen",
        "complete": bool(complete),
        "lines": lines,
        "sha256": sha256_text(raw),
        "bytes": nbytes,
        "redacted": redacted,
        "truncated": is_truncated,
        "archived_at": archived_at,
        "kind": kind,
    }
    header = "\n".join([
        "---",
        f"kind: {kind}",
        f"run_id: {json.dumps(paths.run_id)}",
        f"worker: {json.dumps(worker)}",
        f"round: {int(round_num)}",
        f"delivery_id: {json.dumps(delivery_id)}",
        f"source_path: {json.dumps(provenance['source_path'])}",
        f"session_id: {json.dumps(provenance['session_id'])}",
        f"message_ts: {json.dumps(provenance['message_ts'])}",
        f"captured_at: {json.dumps(provenance['captured_at'])}",
        f"how: {json.dumps(provenance['how'])}",
        f"complete: {'true' if provenance['complete'] else 'false'}",
        f"lines: {json.dumps(provenance['lines'])}",
        f"sha256: {json.dumps(provenance['sha256'])}",
        f"bytes: {provenance['bytes']}",
        f"redacted: {'true' if provenance['redacted'] else 'false'}",
        f"truncated: {'true' if provenance['truncated'] else 'false'}",
        f"archived_at: {json.dumps(archived_at)}",
        "---",
        "",
    ])
    content = header + body + ("\n" if body and not body.endswith("\n") else "")
    written = False
    if paths.rounds_dir.is_dir():
        atomic_write_text(path, content, create_parent=False)
        written = True
    provenance["available"] = written
    provenance["path"] = rel if written else None
    return provenance


def snapshot_screen_text(paths: RunPaths, *, worker: str, round_num: int, delivery_id: str,
                         text: str, **kwargs: Any) -> pathlib.Path:
    path = paths.round_file(worker, round_num, delivery_id, ".screen.txt")
    res = archive_screen(paths, worker=worker, round_num=round_num,
                         delivery_id=delivery_id, text=text, **kwargs)
    if not res.get("available"):
        atomic_write_text(path, str(text or ""), create_parent=False)
    return path


def compare_workspace_snapshot(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """Return RO workspace tamper summary comparing two workspace snapshots."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return {"clean": None, "unavailable": True}
    before_entries = before.get("entries") or {}
    after_entries = after.get("entries") or {}
    unexpected: List[str] = []
    further: List[str] = []
    reverted: List[str] = []
    for rel, bval in before_entries.items():
        aval = after_entries.get(rel)
        if aval is None:
            reverted.append(rel)
        elif aval != bval:
            further.append(rel)
    for rel in after_entries:
        if rel not in before_entries:
            unexpected.append(rel)
    head_changed = (
        before.get("is_git") and (before.get("head") != after.get("head") or before.get("branch") != after.get("branch"))
    )
    clean = not unexpected and not further and not reverted and not head_changed
    return {
        "clean": clean,
        "ro_head_changed": {
            "before_head": before.get("head"), "after_head": after.get("head"),
            "before_branch": before.get("branch"), "after_branch": after.get("branch"),
        } if head_changed else None,
        "ro_unexpected_edits": unexpected,
        "ro_further_modified": further,
        "ro_reverted_or_deleted": reverted,
    }


def evidence_grade_label(grade: Any) -> str:
    value = str(grade or "none")
    return value if value in ("report", "transcript_final", "screen_final", "none") else "none"

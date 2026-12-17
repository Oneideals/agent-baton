"""Optional worker Stop-hook accelerator for warm-round fleet runs (P2-C).

The warm-round protocol never depends on hooks: settlement is derived from
canonical observation (reports, terminal/process facts, OSC status, done
sentinels, transcript/screen evidence).  This module adds a strictly additive
low-latency hint for local workers:

* a tiny hook script (this file, run directly with ``python3 -I``) appends one
  bounded JSON record when a worker CLI fires its Stop hook;
* the Steward uses a fresh record only to wake from its polling sleep early,
  bypass a screen-read throttle once, and take one quick follow-up sample;
* the record is never accepted as start/completion evidence and is ignored
  when missing, stale, corrupt, or unwritable.

Claude Code workers can opt in per dispatch with
``--stop-hook-accelerator``; the dispatch injects the hook through the same
session-local ``--settings`` JSON it already passes, never by editing user
settings.  Other local CLIs get ``BATON_FLEET_STOP_SIGNAL`` in their worker
environment so a user-installed Stop hook can call this script; the signal
file is a hint only.  ``BATON_FLEET_STOP_SIGNAL`` is unset outside opt-in runs.

This module intentionally has no top-level imports from other baton modules
so the hook can run under isolated Python (``-I``).
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import shlex
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

STOP_SIGNAL_ENV = "BATON_FLEET_STOP_SIGNAL"
STOP_SIGNAL_SCHEMA = 1
STOP_SIGNAL_EVENT = "stop"
MAX_SIGNAL_BYTES = 1024 * 1024
TAIL_READ_BYTES = 128 * 1024
HOOK_STDIN_LIMIT = 1024 * 1024
STOP_HOOK_NAME = "Stop"


def script_path() -> pathlib.Path:
    return pathlib.Path(__file__).resolve()


def signal_path_for(workers_dir: Any, worker_name: str) -> pathlib.Path:
    """Return the per-worker signal JSONL path (worker names are already slugs)."""
    safe = "".join(
        ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(worker_name or "")
    ).strip(".")
    if not safe:
        safe = "worker"
    return pathlib.Path(str(workers_dir)) / f"{safe}.stop-signal.jsonl"


def _finite_epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out) or out <= 0:
        return None
    return out


def _coerce_floor(value: Any) -> Optional[float]:
    """Coerce persisted numeric state to a finite non-negative floor.

    Returns None for corrupt/overflowing/NaN values so callers can fail closed
    instead of accidentally accepting stale records or crashing.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out) or out < 0:
        return None
    return out


def _payload_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only small metadata fields; never store message/prompt content."""
    out: Dict[str, Any] = {}
    for key in ("hook_event_name", "session_id", "transcript_path", "cwd"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            out[key] = val[:1024]
    if isinstance(payload.get("stop_hook_active"), bool):
        out["stop_hook_active"] = bool(payload["stop_hook_active"])
    return out


def _read_hook_stdin() -> Optional[Dict[str, Any]]:
    """Best-effort bounded stdin JSON read; never blocks the worker for long."""
    stream = getattr(sys, "stdin", None)
    if stream is None:
        return {}
    try:
        fd = stream.fileno()
    except Exception:
        try:
            raw = stream.read(65536)
        except Exception:
            return {}
        try:
            data = json.loads(raw or "{}")
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    chunks: List[bytes] = []
    total = 0
    deadline = time.monotonic() + 0.25
    try:
        import select

        while total < HOOK_STDIN_LIMIT:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
            except Exception:
                break
            if not ready:
                break
            chunk = os.read(fd, min(65536, HOOK_STDIN_LIMIT - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except Exception:
        return {}
    if not chunks:
        return {}
    try:
        data = json.loads(b"".join(chunks).decode("utf-8", "replace") or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def write_signal(
    signal_path: Any,
    payload: Optional[Dict[str, Any]] = None,
    *,
    now: Optional[float] = None,
) -> bool:
    """Append one Stop hint record; returns False on any error, never raises.

    The signal file lives in the worker-writable directory, so the writer is
    deliberately defensive: it refuses symlinks/FIFOs/non-regular files, only
    writes files owned by the current user, forces 0600 on existing files
    (including ones created by an earlier run), and never blocks on a held
    lock (a missed hint is harmless; a hung Stop hook is not).
    """
    path_s = str(signal_path or "").strip()
    if not path_s:
        return False
    path = pathlib.Path(path_s)
    fd: Optional[int] = None
    try:
        stamp = now if now is not None else time.time()
        at = _finite_epoch(stamp)
        if at is None:
            return False
        record: Dict[str, Any] = {
            "schema": STOP_SIGNAL_SCHEMA,
            "event": STOP_SIGNAL_EVENT,
            "at": at,
            "pid": os.getpid(),
        }
        if isinstance(payload, dict):
            record.update(_payload_fields(payload))
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0)
        flags |= getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(path), flags, 0o600)
        st = os.fstat(fd)
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode):
            return False
        geteuid = getattr(os, "geteuid", None)
        if callable(geteuid) and hasattr(st, "st_uid") and int(st.st_uid) != int(geteuid()):
            return False
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        locked = False
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            # Another writer holds the lock: skip this optional hint rather
            # than trapping the worker's Stop hook.
            return False
        except Exception:
            locked = False
        try:
            if os.fstat(fd).st_size > MAX_SIGNAL_BYTES:
                os.ftruncate(fd, 0)
            os.write(fd, line)
        finally:
            if locked:
                try:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
        return True
    except Exception:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _sanitize_record(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    if raw.get("event") != STOP_SIGNAL_EVENT:
        return None
    at = _finite_epoch(raw.get("at"))
    if at is None:
        return None
    out: Dict[str, Any] = {"event": STOP_SIGNAL_EVENT, "at": at}
    if isinstance(raw.get("schema"), int) and not isinstance(raw.get("schema"), bool):
        out["schema"] = int(raw["schema"])
    if isinstance(raw.get("pid"), int) and not isinstance(raw.get("pid"), bool):
        out["pid"] = int(raw["pid"])
    out.update(_payload_fields(raw))
    return out


def read_latest_signal(
    signal_path: Any,
    *,
    since_epoch: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Return the newest valid Stop hint record newer than ``since_epoch``."""
    path_s = str(signal_path or "").strip()
    if not path_s:
        return None
    try:
        path = pathlib.Path(path_s)
        st = path.stat()
        if st.st_size <= 0:
            return None
        offset = max(0, int(st.st_size) - TAIL_READ_BYTES)
        with path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(TAIL_READ_BYTES)
    except Exception:
        return None
    lines = data.splitlines()
    if offset > 0 and lines:
        # First line may be truncated mid-record; skip it.
        lines = lines[1:]
    floor: Optional[float] = None
    if since_epoch is not None:
        floor = _coerce_floor(since_epoch)
        if floor is None:
            # Invalid floor: fail closed.
            return None
    best: Optional[Dict[str, Any]] = None
    for raw_line in reversed(lines):
        try:
            rec = _sanitize_record(json.loads(raw_line.decode("utf-8", "replace")))
        except Exception:
            rec = None
        if rec is None:
            continue
        if floor is not None and float(rec["at"]) <= floor:
            continue
        if best is None or float(rec["at"]) > float(best["at"]):
            best = rec
    return best


def baseline_fields(worker: Dict[str, Any]) -> Dict[str, Any]:
    """Pre-send baseline snapshot for a worker with an accelerator signal path."""
    path_s = str((worker or {}).get("stop_signal_path") or "").strip()
    if not path_s:
        return {}
    out: Dict[str, Any] = {
        "stop_signal_last_at": 0.0,
        "stop_signal_size": 0,
        "stop_signal_mtime_ns": 0,
    }
    try:
        st = pathlib.Path(path_s).stat()
        out["stop_signal_size"] = int(st.st_size)
        out["stop_signal_mtime_ns"] = int(st.st_mtime_ns)
    except OSError:
        return out
    rec = read_latest_signal(path_s)
    if rec is not None:
        out["stop_signal_last_at"] = float(rec["at"])
    return out


def fresh_signal(worker: Dict[str, Any], round_doc: Any) -> Optional[Dict[str, Any]]:
    """Return a Stop hint newer than the round baseline and already-seen record."""
    if not isinstance(worker, dict) or not isinstance(round_doc, dict):
        return None
    path_s = str(worker.get("stop_signal_path") or "").strip()
    if not path_s:
        return None
    baseline = round_doc.get("baseline") if isinstance(round_doc.get("baseline"), dict) else {}
    raw_base = baseline.get("stop_signal_last_at")
    if raw_base is None:
        base_at: Optional[float] = 0.0
    else:
        base_at = _coerce_floor(raw_base)
        if base_at is None:
            return None
    raw_seen = round_doc.get("stop_signal_seen_at")
    if raw_seen is None:
        seen_at: Optional[float] = 0.0
    else:
        seen_at = _coerce_floor(raw_seen)
        if seen_at is None:
            return None
    floor = max(base_at, seen_at)
    if "stop_signal_last_at" not in baseline and round_doc.get("stop_signal_seen_at") is None:
        # Externally created round without accelerator baseline: fall back to
        # the delivery attempt epoch rather than accepting an old record.
        raw_attempt = round_doc.get("delivery_attempt_epoch")
        if raw_attempt is not None:
            attempt = _coerce_floor(raw_attempt)
            if attempt is None:
                return None
            floor = max(floor, attempt)
    return read_latest_signal(path_s, since_epoch=floor)


def hook_command(signal_path: Any) -> str:
    """Shell command string for a Claude Code Stop hook entry."""
    return " ".join([
        shlex.quote(sys.executable),
        "-I",
        shlex.quote(str(script_path())),
        "--signal",
        shlex.quote(str(signal_path)),
    ])


def inject_claude_hook(
    argv: Sequence[str],
    *,
    signal_path: Any,
) -> Tuple[List[str], Dict[str, Any]]:
    """Merge a session-local Stop hook into a Claude CLI ``--settings`` JSON.

    Returns ``(argv, info)`` where ``info`` has ``injected`` and ``reason``.
    Existing settings and hooks are preserved; non-Claude commands, inline
    settings that are not JSON objects, explicit ``disableAllHooks: true`` and
    malformed hook collections are left untouched (fail-open, hint only).
    """
    out = [str(a) for a in argv]
    info: Dict[str, Any] = {"injected": False, "reason": None}
    if not out or pathlib.Path(out[0]).name != "claude":
        info["reason"] = "agent_not_supported"
        return out, info
    cmd = hook_command(signal_path)
    entry = {
        "matcher": "",
        "hooks": [{"type": "command", "command": cmd, "timeout": 5}],
    }
    idx: Optional[int] = None
    inline_prefix = ""
    for i, arg in enumerate(out):
        if arg == "--settings" and i + 1 < len(out):
            idx = i + 1
            break
        if arg.startswith("--settings="):
            idx = i
            inline_prefix = "--settings="
            break
    if idx is None:
        settings: Dict[str, Any] = {"hooks": {"Stop": [entry]}}
        out.extend([
            "--settings",
            json.dumps(settings, ensure_ascii=False, separators=(",", ":")),
        ])
        info["injected"] = True
        return out, info
    raw = out[idx][len(inline_prefix):] if inline_prefix else out[idx]
    try:
        settings = json.loads(raw)
    except Exception:
        info["reason"] = "settings_not_json"
        return out, info
    if not isinstance(settings, dict):
        info["reason"] = "settings_not_object"
        return out, info
    if settings.get("disableAllHooks") is True:
        info["reason"] = "hooks_disabled_in_settings"
        return out, info
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
        settings["hooks"] = hooks
    if not isinstance(hooks, dict):
        info["reason"] = "invalid_existing_hooks"
        return out, info
    stop = hooks.get("Stop")
    if stop is None:
        stop = []
        hooks["Stop"] = stop
    if not isinstance(stop, list):
        info["reason"] = "invalid_existing_stop_hooks"
        return out, info
    exists = False
    for group in stop:
        if not isinstance(group, dict):
            continue
        group_hooks = group.get("hooks")
        if not isinstance(group_hooks, list):
            continue
        for hook in group_hooks:
            if isinstance(hook, dict) and hook.get("command") == cmd:
                exists = True
                break
        if exists:
            break
    if not exists:
        stop.append(entry)
    new_raw = json.dumps(settings, ensure_ascii=False, separators=(",", ":"))
    out[idx] = (inline_prefix + new_raw) if inline_prefix else new_raw
    info["injected"] = True
    return out, info


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    signal_arg = ""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--signal" and i + 1 < len(args):
            signal_arg = args[i + 1]
            i += 2
            continue
        if arg.startswith("--signal="):
            signal_arg = arg.split("=", 1)[1]
            i += 1
            continue
        i += 1
    signal_path = signal_arg.strip() or (os.environ.get(STOP_SIGNAL_ENV) or "").strip()
    if not signal_path:
        return 0
    try:
        payload = _read_hook_stdin() or {}
    except Exception:
        payload = {}
    event = payload.get("hook_event_name") if isinstance(payload, dict) else None
    if isinstance(event, str) and event and event.strip().lower() != STOP_HOOK_NAME.lower():
        # Script wired to another hook event: do not emit a Stop hint.
        return 0
    try:
        write_signal(signal_path, payload if isinstance(payload, dict) else {})
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

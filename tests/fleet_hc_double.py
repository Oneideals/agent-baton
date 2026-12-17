#!/usr/bin/env python3
"""Stateful fake `hc` CLI double used by fleet integration tests.

State lives in a JSON file named by ``FLEET_HC_DOUBLE_STATE``.  Tests mutate
that file (or call helpers from ``fleet_test_support``); the double itself only
simulates the hc surface used by Baton's fleet/steward code.  Never touches a
real hc server.
"""
from __future__ import annotations

import fcntl
import json
import os
import pathlib
import signal
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional


def _state_path() -> pathlib.Path:
    raw = (os.environ.get("FLEET_HC_DOUBLE_STATE") or "").strip()
    if not raw:
        print(json.dumps({"kind": "no_state", "error": "FLEET_HC_DOUBLE_STATE unset"}), file=sys.stderr)
        sys.exit(2)
    return pathlib.Path(raw)


def _lock_path() -> pathlib.Path:
    sp = _state_path()
    return sp.with_name(sp.name + ".lock")


class StateLock:
    def __enter__(self):
        self.fh = open(_lock_path(), "a+")
        fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()


def load_state() -> Dict[str, Any]:
    sp = _state_path()
    for _ in range(50):
        try:
            return json.loads(sp.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"seq": 0, "terminals": {}, "events": [], "calls": [], "send_log": []}
        except json.JSONDecodeError:
            time.sleep(0.01)
    return {"seq": 0, "terminals": {}, "events": [], "calls": [], "send_log": []}


def save_state(state: Dict[str, Any]) -> None:
    sp = _state_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=sp.name + ".", suffix=".tmp", dir=str(sp.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, sp)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def record_call(state: Dict[str, Any], argv: List[str]) -> None:
    state.setdefault("calls", []).append({"argv": list(argv), "ts": time.time()})


def terminal_public(term: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in term.items() if k not in (
        "read", "send_behavior", "send_response", "keys_sent", "sends", "ls_hidden",
    )}
    out.setdefault("address", term.get("address") or term.get("name") or "")
    out.setdefault("state", "live")
    out.setdefault("status", {"state": "idle"})
    out.setdefault("reported", True)
    out.setdefault("turn", 0)
    out.setdefault("exit_code", None)
    out.setdefault("reason", None)
    out.setdefault("signal", None)
    out.setdefault("foreground", {"argv": ["claude"], "cwd": "/tmp", "name": "claude", "pid": 4242})
    out.setdefault("labels", {})
    out.setdefault("parent", None)
    out.setdefault("title", None)
    out.setdefault("finished_ms", None)
    out.setdefault("keep", True)
    out.setdefault("rm", False)
    out.setdefault("notify", False)
    return out


def err_json(code: int, payload: Dict[str, Any]) -> None:
    print(json.dumps(payload), file=sys.stderr)
    sys.exit(code)


def emit(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _label_filters(args: List[str]) -> Dict[str, str]:
    filters: Dict[str, str] = {}
    i = 0
    while i < len(args):
        if args[i] == "--label" and i + 1 < len(args):
            k, _, v = args[i + 1].partition("=")
            filters[k] = v
            i += 2
        elif args[i].startswith("--label="):
            k, _, v = args[i][len("--label="):].partition("=")
            filters[k] = v
            i += 1
        else:
            i += 1
    return filters


def _matches(term: Dict[str, Any], filters: Dict[str, str]) -> bool:
    labels = term.get("labels") or {}
    return all(str(labels.get(k)) == str(v) for k, v in filters.items())


def cmd_run(args: List[str], state: Dict[str, Any]) -> None:
    name = ""
    labels: Dict[str, str] = {}
    cwd = ""
    parent = None
    keep = False
    no_notify = False
    outlive = False
    machine = ""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--name" and i + 1 < len(args):
            name = args[i + 1]
            i += 2
        elif a == "--label" and i + 1 < len(args):
            k, _, v = args[i + 1].partition("=")
            labels[k] = v
            i += 2
        elif a == "--cwd" and i + 1 < len(args):
            cwd = args[i + 1]
            i += 2
        elif a == "--parent" and i + 1 < len(args):
            parent = args[i + 1]
            i += 2
        elif a == "--keep":
            keep = True
            i += 1
        elif a == "--no-notify":
            no_notify = True
            i += 1
        elif a == "--outlive-parent":
            outlive = True
            i += 1
        elif a in ("--bg", "--all"):
            i += 1
        elif a == "--on" and i + 1 < len(args):
            machine = args[i + 1]
            i += 2
        else:
            i += 1
    if not name:
        name = f"term-{len(state.get('terminals') or {}) + 1}"
    addr = f"{machine}/{name}" if machine else name
    term = {
        "address": addr, "name": name, "machine": machine or None, "state": "live",
        "status": {"state": "idle"}, "reported": True, "turn": 0,
        "foreground": {"argv": ["claude"], "cwd": cwd or "/tmp", "name": "claude", "pid": 4000 + len(state.get("terminals") or {})},
        "labels": labels, "parent": parent, "keep": keep, "notify": not no_notify,
        "outlive_parent": outlive, "die_with_parent": not outlive,
        "cwd": cwd,
    }
    defaults = state.get("spawn_defaults")
    if isinstance(defaults, dict):
        for k, v in defaults.items():
            if k in ("address", "name", "labels", "parent"):
                continue
            term[k] = v
    state.setdefault("terminals", {})[addr] = term
    save_state(state)
    emit({"ok": True, "address": addr, "name": name, "state": "live"})


def cmd_get(args: List[str], state: Dict[str, Any]) -> None:
    positional = [a for a in args if not a.startswith("--")]
    addr = positional[0] if positional else ""
    term = (state.get("terminals") or {}).get(addr)
    if term is None or term.get("removed"):
        err_json(3, {"kind": "not_found", "error": "not_found", "address": addr})
    emit(terminal_public(term))


def cmd_ls(args: List[str], state: Dict[str, Any]) -> None:
    filters = _label_filters(args)
    items = []
    for addr, term in sorted((state.get("terminals") or {}).items()):
        if term.get("removed"):
            continue
        if not _matches(term, filters):
            continue
        items.append(terminal_public(term))
    emit({"terminals": items})


def cmd_read(args: List[str], state: Dict[str, Any]) -> None:
    want_json = "--json" in args
    lines_limit: Optional[int] = None
    positional: List[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--lines" and i + 1 < len(args):
            try:
                lines_limit = int(args[i + 1])
            except (TypeError, ValueError):
                lines_limit = None
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        positional.append(a)
        i += 1
    addr = positional[0] if positional else ""
    term = (state.get("terminals") or {}).get(addr)
    if term is None or term.get("removed"):
        if want_json:
            err_json(3, {"kind": "not_found", "error": "not_found", "address": addr})
        err_json(3, {"kind": "not_found", "error": "not_found"})
    rd = term.get("read")
    if isinstance(rd, dict):
        text = str(rd.get("text") or "")
        payload = {
            "text": text,
            "complete": bool(rd.get("complete", True)),
            "how": rd.get("how") or "json",
            "why": rd.get("why"),
        }
        if "truncated" in rd:
            payload["truncated"] = bool(rd.get("truncated"))
        else:
            payload["truncated"] = bool(
                lines_limit is not None and len(text.splitlines()) > lines_limit
            )
    else:
        text = str(term.get("screen") or rd or "")
        payload = {
            "text": text, "complete": True, "how": "json", "why": None,
            "truncated": bool(lines_limit is not None and len(text.splitlines()) > lines_limit),
        }
    if want_json:
        emit(payload)
    else:
        print(payload["text"], flush=True)


def cmd_send(args: List[str], state: Dict[str, Any]) -> None:
    want_json = "--json" in args
    if_idle = False
    positional: List[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--if" and i + 1 < len(args):
            if_idle = args[i + 1] == "idle"
            i += 2
        elif a.startswith("--if="):
            if_idle = a.split("=", 1)[1] == "idle"
            i += 1
        elif a.startswith("--"):
            i += 1
        else:
            positional.append(a)
            i += 1
    if len(positional) < 2:
        err_json(2, {"kind": "bad_args", "error": "usage: hc send [--if idle] [--json] ADDR MESSAGE"})
    addr, message = positional[0], positional[1]
    term = (state.get("terminals") or {}).get(addr)
    if term is None or term.get("removed"):
        err_json(3, {"kind": "not_found", "error": "not_found", "address": addr})
    if str(term.get("state") or "live") != "live":
        err_json(3, {"kind": "not_found", "error": "finished", "address": addr})
    behavior = str(term.get("send_behavior") or state.get("send_behavior") or "accept")
    reported = term.get("reported", True) is not False
    if behavior == "status_mismatch" or (if_idle and behavior != "accept_ignore_if"):
        status = term.get("status")
        st = status.get("state") if isinstance(status, dict) else status
        # Real hc treats a program that never reported status as working until
        # it exits: `--if idle` requires reported=True and state exactly "idle".
        if if_idle and (not reported or st != "idle"):
            record_call(state, ["send", addr, message])
            save_state(state)
            err_json(10, {"kind": "status_mismatch", "error": "status_mismatch", "state": st})
    if behavior == "status_mismatch":
        record_call(state, ["send", addr, message])
        save_state(state)
        err_json(10, {"kind": "status_mismatch", "error": "status_mismatch"})
    if behavior == "send_error":
        record_call(state, ["send", addr, message])
        save_state(state)
        err_json(1, {"kind": "send_error", "error": "send_error"})
    if behavior == "blocked":
        record_call(state, ["send", addr, message])
        save_state(state)
        err_json(9, {"kind": "blocked", "error": "blocked"})
    state.setdefault("send_log", []).append({"addr": addr, "message": message, "if_idle": if_idle, "ts": time.time()})
    term.setdefault("sends", []).append({"message": message, "if_idle": if_idle, "ts": time.time()})
    if "screen_after_send" in term:
        term["screen"] = term.get("screen_after_send")
    record_call(state, ["send", addr, message])
    save_state(state)
    if behavior == "unknown":
        # rc 0 with an unparseable body -> callers must treat submission as unknown
        print("not-json", flush=True)
        return
    if behavior == "empty_json":
        print("{}", flush=True)
        return
    if behavior == "ok_false":
        emit({"ok": False, "kind": "send_failed"})
        return
    turn = term.get("turn") if isinstance(term.get("turn"), int) else 0
    if behavior == "accept" and state.get("auto_turn"):
        term["turn"] = int(turn) + 1
        save_state(state)
    emit({"status": "sent", "turn": turn, "started": True, "wait": False})


def cmd_keys(args: List[str], state: Dict[str, Any]) -> None:
    positional = [a for a in args if not a.startswith("--")]
    addr = positional[0] if positional else ""
    keys = positional[1:]
    term = (state.get("terminals") or {}).get(addr)
    if term is None or term.get("removed"):
        err_json(3, {"kind": "not_found", "error": "not_found"})
    term.setdefault("keys_sent", []).append(keys)
    record_call(state, ["keys", addr, *keys])
    save_state(state)
    emit({"ok": True})


def cmd_kill(args: List[str], state: Dict[str, Any]) -> None:
    positional = [a for a in args if not a.startswith("--")]
    addr = positional[0] if positional else ""
    term = (state.get("terminals") or {}).get(addr)
    if term is None or term.get("removed"):
        err_json(3, {"kind": "not_found", "error": "not_found"})
    term["state"] = "finished"
    term["reason"] = term.get("kill_reason") or "killed"
    term["exit_code"] = term.get("kill_exit_code", 0)
    term["finished_ms"] = int(time.time() * 1000)
    record_call(state, ["kill", addr])
    save_state(state)
    emit({"ok": True})


def cmd_rm(args: List[str], state: Dict[str, Any]) -> None:
    positional = [a for a in args if not a.startswith("--")]
    addr = positional[0] if positional else ""
    term = (state.get("terminals") or {}).get(addr)
    if term is None:
        err_json(3, {"kind": "not_found", "error": "not_found"})
    term["removed"] = True
    record_call(state, ["rm", addr])
    save_state(state)
    emit({"ok": True})


def cmd_wait(args: List[str], state: Dict[str, Any]) -> None:
    record_call(state, ["wait", *args])
    save_state(state)
    emit({"ok": True, "children": []})


def cmd_events(args: List[str], state_path: pathlib.Path) -> None:
    filters = _label_filters(args)
    state = load_state()
    base_seq = int(state.get("seq") or 0)
    snapshot_terms = []
    for addr, term in sorted((state.get("terminals") or {}).items()):
        if term.get("removed") or not _matches(term, filters):
            continue
        snapshot_terms.append(terminal_public(term))
    emit({"channel": None, "seq": base_seq, "terminals": snapshot_terms})
    last_seq = base_seq
    stop = {"flag": False}

    def _on_sig(signum, frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    poll = float(os.environ.get("FLEET_HC_DOUBLE_EVENTS_POLL") or 0.03)
    hb_every = float(os.environ.get("FLEET_HC_DOUBLE_HEARTBEAT") or 15.0)
    last_hb = time.monotonic()
    while not stop["flag"]:
        try:
            state = load_state()
        except Exception:
            time.sleep(poll)
            continue
        for ev in state.get("events") or []:
            seq = int(ev.get("seq") or 0)
            if seq <= last_seq:
                continue
            last_seq = seq
            emit(ev)
        if time.monotonic() - last_hb >= hb_every:
            last_hb = time.monotonic()
            emit({"jsonrpc": "2.0", "method": "heartbeat", "params": {"seq": last_seq}})
        time.sleep(poll)


def main(argv: List[str]) -> None:
    if not argv:
        err_json(2, {"kind": "bad_args", "error": "missing command"})
    cmd, rest = argv[0], argv[1:]
    with StateLock():
        state = load_state()
        record_call(state, argv)
        save_state(state)
        if cmd == "run":
            cmd_run(rest, state)
        elif cmd == "get":
            cmd_get(rest, state)
        elif cmd == "ls":
            cmd_ls(rest, state)
        elif cmd == "read":
            cmd_read(rest, state)
        elif cmd == "send":
            cmd_send(rest, state)
        elif cmd == "keys":
            cmd_keys(rest, state)
        elif cmd == "kill":
            cmd_kill(rest, state)
        elif cmd == "rm":
            cmd_rm(rest, state)
        elif cmd == "wait":
            cmd_wait(rest, state)
        elif cmd == "events":
            pass
        else:
            err_json(2, {"kind": "unknown_command", "error": f"unknown command {cmd}"})
    if cmd == "events":
        # Releaes lock before streaming.
        cmd_events(rest, _state_path())


if __name__ == "__main__":
    main(sys.argv[1:])

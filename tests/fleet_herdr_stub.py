#!/usr/bin/env python3
"""Stateful Herdr CLI double: stage tabs, pane focus, and placement failures."""
import json
import os
from pathlib import Path
import sys

path = Path(os.environ["FAKE_HERDR_STATE"])
hc_path = Path(os.environ["FAKE_HC_STATE"])
state = json.loads(path.read_text("utf-8")) if path.exists() else {}
state.setdefault("calls", [])
state.setdefault("active_space", "sp_main")
state.setdefault("active_tab", "tb_main")
state.setdefault("focused_pane", "p_main")
state.setdefault("tabs", [{"id": "tb_main", "name": "main", "terminals": [{"terminal": "t_caller", "pane": "p_main"}]}])
args = sys.argv[1:]
state["calls"].append(args)


def reply(value, code=0):
    path.write_text(json.dumps(state, indent=2), "utf-8")
    print(json.dumps(value))
    sys.exit(code)


if args == ["status"]:
    if state.get("fail_status"):
        reply({"error": "herdr ui not running"}, 1)
    reply({"space": state["active_space"], "tab": state["active_tab"], "focused_pane": state["focused_pane"], "agent": "t_caller"})
if args == ["ls"]:
    tabs = [dict(tab, active=tab["id"] == state["active_tab"]) for tab in state["tabs"]]
    reply({"spaces": [{"id": state["active_space"], "name": "repo", "folder": os.getcwd(), "active": True, "tabs": tabs}]})
command = args[1] if len(args) > 1 and args[0] == "do" else ""
payload = json.loads(args[2]) if len(args) > 2 else {}
if command == "terminal.peek":
    hc = json.loads(hc_path.read_text("utf-8")) if hc_path.exists() else {"sent": []}
    state["peek_saw_sent"] = [s.get("target") for s in hc.get("sent", [])]
    if state.get("fail_peek"):
        reply({"error": "peek unavailable"}, 1)
if command == "terminal.keep":
    if state.get("fail_keep"):
        reply({"error": "cannot keep headless child"}, 1)
    terminal = {"terminal": payload["terminal"], "pane": f"p_{payload['terminal']}"}
    if "place" not in payload:
        tab = {"id": f"tb_stage_{len(state['tabs'])}", "name": "new", "terminals": [terminal]}
        state["tabs"].append(tab)
        state["active_tab"] = tab["id"]
    else:
        tab = next(tab for tab in state["tabs"] if tab["id"] == state["active_tab"])
        tab["terminals"].append(terminal)
    state["focused_pane"] = terminal["pane"]
if command == "pane.focus":
    for tab in state["tabs"]:
        for terminal in tab["terminals"]:
            if terminal.get("pane") == payload.get("pane"):
                state["active_tab"] = tab["id"]
                state["focused_pane"] = terminal["pane"]
if command == "tab.rename":
    tab = next(tab for tab in state["tabs"] if tab["id"] == payload["id"])
    tab["name"] = payload["name"]
if command == "tab.select":
    state["active_tab"] = payload["id"]
reply({"ok": True})

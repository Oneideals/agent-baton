import json
import os
import pathlib
import sys

def read_payload():
    raw = sys.stdin.read().strip()
    return json.loads(raw) if raw else {}

def project():
    return os.environ.get("BATON_PROJECT", os.getcwd())

def touched(payload):
    params = payload.get("parameters") or {}
    for key in ("path", "file_path", "file", "target"):
        if params.get(key):
            return str(params[key])
    return ""

def print_context(message):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": payload_event(), "additionalContext": message}}, ensure_ascii=False))

def payload_event():
    return os.environ.get("BATON_HOOK_EVENT", "unknown")

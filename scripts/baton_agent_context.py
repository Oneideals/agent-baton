#!/usr/bin/env python3
"""Native PI/OMP context reader and Claude SessionStart command (fail open)."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from baton_agent_context import build_context, claude_output, unavailable


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=["claude", "pi", "omp"], required=True)
    parser.add_argument("--format", choices=["native", "claude"], default="native")
    parser.add_argument("--root", default=os.environ.get("AGENT_BATON_HOME", "~/.agent-baton"))
    args = parser.parse_args()
    try:
        raw = sys.stdin.read(16385)
        if len(raw) > 16384:
            raise ValueError("input too large")
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            raise ValueError("input must be an object")
        # Host cwd wins over inherited BATON_PROJECT/CLAUDE_PROJECT_DIR.
        snapshot = build_context(args.root, payload.get("cwd", os.getcwd()), args.tool,
                                 payload.get("session_id", ""), payload.get("query", ""))
    except Exception:
        # Never leak payloads/exception paths and never block the host session.
        snapshot = unavailable(args.tool)
    print(json.dumps(claude_output(snapshot) if args.format == "claude" else snapshot,
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

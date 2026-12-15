#!/usr/bin/env python3
"""Explicitly install PI/OMP read-only context; never change Claude/gate settings."""
import argparse
import json
import os
from pathlib import Path
import sys


def install(tool, home, python):
    if tool not in {"pi", "omp"}:
        raise ValueError("only pi/omp can be installed by this command")
    python = Path(python).expanduser().resolve()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Python executable is unavailable")
    root = Path(__file__).resolve().parents[1]
    template = root / "integrations" / "agent-context" / "extension.ts"
    text = template.read_text(encoding="utf-8")
    for placeholder, value in {"__BATON_TOOL__": tool, "__BATON_PYTHON__": str(python),
                               "__BATON_SCRIPT__": str(root / "scripts" / "baton_agent_context.py")}.items():
        text = text.replace(json.dumps(placeholder), json.dumps(value))
    destination = Path(home).expanduser().absolute() / f".{tool}" / "agent" / "extensions" / "baton-context.ts"
    for parent in [*reversed(destination.parents), destination]:
        if parent.is_symlink():
            raise ValueError("refusing symlink destination or parent")
    if destination.exists():
        if destination.is_file() and destination.read_text(encoding="utf-8") == text:
            return {"status": "up-to-date", "tool": tool, "path": str(destination)}
        raise ValueError("existing extension differs; preserve it and review manually")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return {"status": "installed", "tool": tool, "path": str(destination),
            "model_writeback": False, "activation": "reload or restart agent"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=["pi", "omp"], required=True)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.tool, args.home, args.python)))
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

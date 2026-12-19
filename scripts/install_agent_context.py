#!/usr/bin/env python3
"""Explicitly install PI/OMP read-only context; never change Claude/gate settings."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile


def _resolve_wrapper(home, explicit, no_wrapper):
    if no_wrapper:
        return None
    if explicit:
        path = Path(explicit).expanduser().absolute()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("client-exec wrapper is unavailable")
        return path
    candidate = home / ".config" / "memory-service" / "bin" / "client-exec"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def install(tool, home, python, *, client_exec=None, no_wrapper=False, force=False):
    if tool not in {"pi", "omp"}:
        raise ValueError("only pi/omp can be installed by this command")
    home_path = Path(home).expanduser().absolute()
    python = Path(python).expanduser().resolve()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("Python executable is unavailable")
    wrapper = _resolve_wrapper(home_path, client_exec, no_wrapper)
    root = Path(__file__).resolve().parents[1]
    template = root / "integrations" / "agent-context" / "extension.ts"
    text = template.read_text(encoding="utf-8")
    replacements = {
        "__BATON_TOOL__": tool,
        "__BATON_PYTHON__": str(python),
        "__BATON_SCRIPT__": str(root / "scripts" / "baton_agent_context.py"),
        "__BATON_WRAPPER__": str(wrapper) if wrapper is not None else "",
    }
    for placeholder, value in replacements.items():
        text = text.replace(json.dumps(placeholder), json.dumps(value))
    destination = home_path / f".{tool}" / "agent" / "extensions" / "baton-context.ts"
    for parent in [*reversed(destination.parents), destination]:
        if parent.is_symlink():
            raise ValueError("refusing symlink destination or parent")
    wrapper_str = str(wrapper) if wrapper is not None else None
    if destination.exists():
        if destination.is_file() and destination.read_text(encoding="utf-8") == text:
            return {"status": "up-to-date", "tool": tool, "path": str(destination),
                    "client_exec": wrapper_str}
        if not force:
            raise ValueError("existing extension differs; preserve it and review manually")
        backup = destination.with_name(destination.name + ".bak")
        if backup.exists() or backup.is_symlink():
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = destination.with_name(destination.name + ".bak." + stamp)
        shutil.copy2(destination, backup)
        os.chmod(backup, 0o600)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".baton-context-", dir=str(destination.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, destination)
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise
    return {"status": "installed", "tool": tool, "path": str(destination),
            "client_exec": wrapper_str,
            "model_writeback": False, "activation": "reload or restart agent"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=["pi", "omp"], required=True)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--client-exec", help="explicit client-exec wrapper path")
    parser.add_argument("--no-wrapper", action="store_true", help="skip client-exec wrapper detection")
    parser.add_argument("--force", action="store_true", help="back up and overwrite an existing extension")
    args = parser.parse_args()
    try:
        print(json.dumps(install(
            args.tool, args.home, args.python,
            client_exec=args.client_exec, no_wrapper=args.no_wrapper, force=args.force,
        )))
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Human-run opt-in installer; do not run against live settings from an AI tool.

Preserves every existing setting and hook. Does not modify permission rules.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import tempfile

HOOK_COMMAND = 'python3 -I "$HOME/.claude/skills/baton-fleet/fleet_display_route.py"'


LEGACY_PRETOOL_MATCHER = "Bash|mcp__.*__fleet_ask"
PRETOOL_MATCHER = "Bash|mcp__.*__fleet_ask|mcp__.*__fleet_job_start"


def merge_settings(settings: dict) -> dict:
    result = copy.deepcopy(settings)
    if result.get("disableAllHooks"):
        raise ValueError("Hooks are disabled; this installer will not enable them implicitly")
    hooks = result.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks must be an object")
    additions = {
        "PreToolUse": PRETOOL_MATCHER,
        "SessionStart": "startup|resume|clear|compact",
    }
    for event, matcher in additions.items():
        entries = hooks.setdefault(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"{event} must be an array")
        installed = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if any(isinstance(hook, dict) and hook.get("command") == HOOK_COMMAND for hook in entry.get("hooks", [])):
                if event == "PreToolUse" and entry.get("matcher") == LEGACY_PRETOOL_MATCHER:
                    entry["matcher"] = matcher
                installed = True
        if installed:
            continue
        entries.append({"matcher": matcher, "hooks": [{"type": "command", "command": HOOK_COMMAND, "timeout": 5}]})
    return result


def install(target: Path) -> bool:
    original = target.read_bytes()  # Require an existing file, never invent settings.
    settings = json.loads(original)
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")
    merged = merge_settings(settings)
    if merged == settings:
        return False
    data = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode()
    # Refuse a concurrent change rather than overwriting another editor's settings.
    fd, temporary = tempfile.mkstemp(prefix=".display-hooks-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(temporary, target.stat().st_mode & 0o777)
        if target.read_bytes() != original:
            raise RuntimeError("settings changed during installation; nothing was replaced")
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path.home() / ".claude/settings.json")
    args = parser.parse_args()
    hook = Path.home() / ".claude/skills/baton-fleet/fleet_display_route.py"
    if not hook.is_file():
        parser.error("install the baton-fleet skill and its display hook first")
    try:
        changed = install(args.settings)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"Installation failed: {error}\n")
    print("Display hooks merged; open /hooks or restart Claude Code." if changed else "Display hooks already installed.")


if __name__ == "__main__":
    main()

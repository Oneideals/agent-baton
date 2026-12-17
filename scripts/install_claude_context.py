#!/usr/bin/env python3
"""Preview or apply the read-only Claude SessionStart memory hook.

This helper never runs automatically.  It is intentionally dry-run by default:
the protected ~/.claude/settings.json must be reviewed and applied by its owner.
Existing hooks are preserved; an already-present BATON hook is never replaced.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile

MATCHER = "startup|resume|clear|compact"
TIMEOUT = 8
DEFAULT_SCRIPT = Path(".agent-baton") / "scripts" / "baton_agent_context.py"
DEFAULT_SCRIPT_TOKEN = '"$HOME/.agent-baton/scripts/baton_agent_context.py"'
BATON_HOOK_RE = re.compile(r"baton_agent_context\.py|session-context\.sh")


def _settings_path(home, explicit):
    path = Path(explicit).expanduser() if explicit else home / ".claude" / "settings.json"
    path = path.absolute()
    return path


def _load_settings_raw(path):
    if path.is_symlink():
        raise ValueError("refusing symlink Claude settings path")
    if not path.exists():
        return {}, False, None
    if not path.is_file():
        raise ValueError("Claude settings path is not a regular file")
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("existing Claude settings is not valid JSON; refusing to modify it") from exc
    if not isinstance(data, dict):
        raise ValueError("Claude settings root must be a JSON object")
    if data.get("disableAllHooks"):
        raise ValueError("Claude hooks are disabled (disableAllHooks); refusing to modify settings")
    if "hooks" in data and not isinstance(data["hooks"], dict):
        raise ValueError("Claude settings hooks must be a JSON object")
    hooks = data.get("hooks")
    if isinstance(hooks, dict) and "SessionStart" in hooks and not isinstance(hooks["SessionStart"], list):
        raise ValueError("Claude settings hooks.SessionStart must be a JSON array")
    return data, True, raw


def _load_settings(path):
    data, exists, _raw = _load_settings_raw(path)
    return data, exists


def _baton_hooks(data):
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    entries = hooks.get("SessionStart")
    if not isinstance(entries, list):
        return []
    found = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        hook_list = entry.get("hooks")
        if not isinstance(hook_list, list):
            continue
        for hook in hook_list:
            if not isinstance(hook, dict):
                continue
            command = str(hook.get("command", ""))
            if BATON_HOOK_RE.search(command):
                found.append({
                    "entry_index": index,
                    "matcher": entry.get("matcher"),
                    "type": hook.get("type"),
                    "command": command,
                    "timeout": hook.get("timeout"),
                })
    return found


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


def _resolve_script(home, explicit):
    if explicit:
        path = Path(explicit).expanduser().absolute()
        return path, shlex.quote(str(path))
    override = os.environ.get("AGENT_BATON_HOME", "").strip()
    if override:
        root = Path(override).expanduser().absolute()
        if root != (home / ".agent-baton").absolute():
            path = root / "scripts" / "baton_agent_context.py"
            return path, shlex.quote(str(path))
    return home / DEFAULT_SCRIPT, DEFAULT_SCRIPT_TOKEN


def _build_entry(wrapper, script_token):
    parts = []
    if wrapper is not None:
        parts.append(shlex.quote(str(wrapper)))
    parts.extend(["python3", "-I", script_token, "--tool", "claude", "--format", "claude"])
    return {
        "matcher": MATCHER,
        "hooks": [{"type": "command", "command": " ".join(parts), "timeout": TIMEOUT}],
    }


def _existing_status(existing, entry):
    command = entry["hooks"][0]["command"]
    if (len(existing) == 1 and existing[0].get("command") == command
            and existing[0].get("timeout") == TIMEOUT
            and existing[0].get("matcher") == MATCHER
            and existing[0].get("type") == "command"):
        return "up-to-date"
    return "existing"


def _check_unchanged(path, expected_raw):
    if path.is_symlink():
        raise ValueError("refusing symlink Claude settings path")
    if expected_raw is None:
        if path.exists():
            raise RuntimeError("settings changed during installation; nothing was replaced")
        return
    try:
        current = path.read_bytes()
    except OSError as exc:
        raise RuntimeError("settings changed during installation; nothing was replaced") from exc
    if current != expected_raw:
        raise RuntimeError("settings changed during installation; nothing was replaced")


def plan(home, *, settings=None, client_exec=None, script=None, no_wrapper=False):
    home = Path(home).expanduser().absolute()
    settings_path = _settings_path(home, settings)
    data, exists = _load_settings(settings_path)
    script_path, script_token = _resolve_script(home, script)
    wrapper = _resolve_wrapper(home, client_exec, no_wrapper)
    entry = _build_entry(wrapper, script_token)
    existing = _baton_hooks(data)
    warnings = []
    if not script_path.is_file():
        warnings.append(
            f"context script is missing: {script_path}; run `baton install --user` first"
        )
    if wrapper is None and not no_wrapper:
        warnings.append(
            "memory-service client-exec wrapper was not found; the command has no protected "
            "memory environment (pass --client-exec or --no-wrapper explicitly)"
        )
    if not existing:
        status = "missing"
    else:
        status = _existing_status(existing, entry)
    return {
        "status": status,
        "settings": str(settings_path),
        "settings_exists": exists,
        "entry": entry,
        "existing_baton_hooks": existing,
        "script": str(script_path),
        "client_exec": str(wrapper) if wrapper is not None else None,
        "warnings": warnings,
        "model_writeback": False,
        "activation": "restart Claude or inspect /hooks after applying",
    }


def _atomic_write_settings(path, data, expected_raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, temp_name = tempfile.mkstemp(prefix=".baton-context-settings-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        _check_unchanged(path, expected_raw)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def apply(home, *, settings=None, client_exec=None, script=None, no_wrapper=False):
    result = plan(home, settings=settings, client_exec=client_exec, script=script,
                  no_wrapper=no_wrapper)
    if result["status"] == "up-to-date":
        result["applied"] = False
        return result
    if result["status"] == "existing":
        raise ValueError(
            "existing BATON SessionStart hook differs; preserve it and review manually"
        )
    if not Path(result["script"]).is_file():
        raise ValueError("context script is missing; run `baton install --user` first")
    if result["client_exec"] is None and not no_wrapper:
        raise ValueError(
            "client-exec wrapper is missing; install the memory-service wrapper, pass "
            "--client-exec explicitly, or pass --no-wrapper"
        )
    path = Path(result["settings"])
    data, _exists, original = _load_settings_raw(path)
    existing = _baton_hooks(data)
    if existing:
        if _existing_status(existing, result["entry"]) == "up-to-date":
            result["status"] = "up-to-date"
            result["existing_baton_hooks"] = existing
            result["applied"] = False
            return result
        raise ValueError(
            "existing BATON SessionStart hook differs; preserve it and review manually"
        )
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("Claude settings hooks must be a JSON object")
    entries = hooks.setdefault("SessionStart", [])
    if not isinstance(entries, list):
        raise ValueError("Claude settings hooks.SessionStart must be a JSON array")
    _check_unchanged(path, original)
    backup = None
    if original is not None:
        parent = path.parent
        backup_dir = Path(tempfile.mkdtemp(prefix="baton-context-backup.", dir=str(parent)))
        os.chmod(backup_dir, 0o700)
        backup = backup_dir / "settings.json"
        backup_fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(backup_fd, "wb") as handle:
            handle.write(original)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(backup, 0o600)
    entries.append(result["entry"])
    _atomic_write_settings(path, data, original)
    result["status"] = "applied"
    result["applied"] = True
    result["backup"] = str(backup) if backup is not None else None
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", default=str(Path.home()))
    parser.add_argument("--settings", default=None)
    parser.add_argument("--client-exec", default=None)
    parser.add_argument("--script", default=None)
    parser.add_argument("--no-wrapper", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="preview without writing (default)")
    parser.add_argument("--apply", action="store_true",
                        help="merge and back up settings; user-run only, never automatic")
    args = parser.parse_args()
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    try:
        result = (apply if args.apply else plan)(
            args.home, settings=args.settings, client_exec=args.client_exec,
            script=args.script, no_wrapper=args.no_wrapper,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

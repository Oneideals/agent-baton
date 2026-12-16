#!/usr/bin/env python3
"""Inject protected client memory environment and exec a client command.

The token value is read from a protected 0600 JSON token file at runtime.
It is never printed by the exec mode.  ``--shell-exports`` prints shlex-quoted
``export`` lines intended only for shell ``eval`` during client startup.
"""
from __future__ import annotations

import json
import os
import pathlib
import shlex
import stat
import sys

def _defaults() -> tuple[str, str, str]:
    """Resolve the defaults without hard-coding a machine path.

    Order matters: an explicit environment variable wins, then a checkout found
    next to this file (running from the repo), then the conventional sibling
    layout.  ``deployment/install.py`` copies this file to
    ``~/.config/memory-service/bin/``, where neither the repo nor its sibling is
    reachable, so the sibling search is what makes the installed copy work.
    """
    here = pathlib.Path(__file__).resolve()
    home = pathlib.Path.home()
    token = pathlib.Path(
        os.environ.get("MEMORY_CLIENT_TOKEN_FILE")
        or home / ".config" / "memory-service" / "tokens" / "client.json"
    )

    repo = os.environ.get("MEMORY_SERVICE_ROOT")
    if not repo:
        # Running from a checkout: <repo>/deployment/client_exec.py
        for parent in here.parents:
            if (parent / "clients" / "memory_client.py").is_file():
                repo = str(parent)
                break
    if not repo:
        # Installed copy under ~/.config: search the usual infra layouts.
        # Merged: <infra>/agent-baton/memory-service
        # Standalone: <infra>/memory-service
        infra = home / "Documents" / "Infra"
        for candidate in (infra / "agent-baton" / "memory-service", infra / "memory-service"):
            if (candidate / "clients" / "memory_client.py").is_file():
                repo = str(candidate)
                break
    if not repo:
        repo = str(home / "Documents" / "Infra" / "agent-baton" / "memory-service")

    # The baton CLI comes from the same working checkout as this service.  A
    # separate read-only release tree used to be pinned here; that model was
    # retired because it left the client on an older commit than the service.
    checkout = pathlib.Path(repo)
    baton_root = checkout.parent if checkout.parent.name == "agent-baton" else checkout
    baton = os.environ.get("MEMORY_BATON_BIN") or str(baton_root / "bin" / "baton")
    return str(token), repo, baton


_TOKEN_FILE, _SERVICE_ROOT, _BATON_BIN = _defaults()

DEFAULT_TOKEN_FILE = os.environ.get("MEMORY_CLIENT_TOKEN_FILE", _TOKEN_FILE)
DEFAULT_SERVICE_URL = "http://127.0.0.1:18765"
DEFAULT_GLOBAL_SCOPE = "global"
DEFAULT_SERVICE_ROOT = _SERVICE_ROOT
DEFAULT_BATON_BIN = _BATON_BIN

EXPORT_KEYS = (
    "BATON_MEMORY_BACKEND",
    "BATON_MEMORY_URL",
    "BATON_MEMORY_TENANT",
    "BATON_MEMORY_GLOBAL_SCOPE",
    "BATON_MEMORY_SCOPES",
    "BATON_MEMORY_SERVICE_ROOT",
    "BATON_MEMORY_TOKEN",
    "BATON_BIN",
)


def load_client_token(token_file: str | pathlib.Path | None = None) -> tuple[str, str, list[str] | None]:
    raw = token_file or os.environ.get("MEMORY_CLIENT_TOKEN_FILE") or DEFAULT_TOKEN_FILE
    path = pathlib.Path(raw)
    if not path.is_absolute():
        raise RuntimeError("client token file path must be absolute")
    info = path.stat()
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeError("client token file permissions must be 0600")
    document = json.loads(path.read_text(encoding="utf-8"))
    tokens = document.get("tokens") if isinstance(document, dict) else None
    if not isinstance(tokens, list) or len(tokens) != 1 or not isinstance(tokens[0], dict):
        raise RuntimeError("client token file must contain exactly one token entry")
    entry = tokens[0]
    token = entry.get("token")
    tenant = entry.get("tenant_id")
    scopes = entry.get("scopes")
    if not isinstance(token, str) or len(token) < 16:
        raise RuntimeError("client token is missing or too short")
    if not isinstance(tenant, str) or not tenant:
        raise RuntimeError("client token tenant_id is required")
    if scopes is not None and (
        not isinstance(scopes, list) or not all(isinstance(s, str) and s for s in scopes)
    ):
        raise RuntimeError("client token scopes must be a list of strings or null")
    return token, tenant, scopes


def build_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    token, tenant, scopes = load_client_token()
    env.update(
        {
            "BATON_MEMORY_BACKEND": "service",
            "BATON_MEMORY_URL": os.environ.get("MEMORY_SERVICE_URL", DEFAULT_SERVICE_URL),
            "BATON_MEMORY_TENANT": tenant,
            "BATON_MEMORY_GLOBAL_SCOPE": os.environ.get("MEMORY_GLOBAL_SCOPE", DEFAULT_GLOBAL_SCOPE),
            "BATON_MEMORY_SERVICE_ROOT": os.environ.get("MEMORY_SERVICE_ROOT", DEFAULT_SERVICE_ROOT),
            "BATON_MEMORY_TOKEN": token,
            "BATON_BIN": os.environ.get("MEMORY_BATON_BIN", DEFAULT_BATON_BIN),
        }
    )
    if scopes is None:
        env.pop("BATON_MEMORY_SCOPES", None)
    else:
        env["BATON_MEMORY_SCOPES"] = ",".join(scopes)
    return env


def shell_exports(env: dict[str, str]) -> str:
    lines = []
    for key in EXPORT_KEYS:
        if key in env:
            lines.append(f"export {key}={shlex.quote(str(env[key]))}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        env = build_env()
    except Exception as exc:
        print(f"client-exec: invalid client configuration: {exc}", file=sys.stderr)
        return 78
    if args and args[0] == "--shell-exports":
        print(shell_exports(env))
        return 0
    if not args:
        print("usage: client-exec [--shell-exports] <command> [args...]", file=sys.stderr)
        return 2
    try:
        os.execvpe(args[0], args, env)
    except OSError as exc:
        print(f"client-exec: cannot exec target: {exc}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())

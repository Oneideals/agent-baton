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


def _install_config(here: pathlib.Path) -> dict:
    """Deployment values written next to the installed wrapper, if any.

    ``deployment/install.py`` writes ``~/.config/memory-service/install.json``
    with the checkout and baton paths it resolved at install time.  A copy
    running straight from a checkout has no such file and discovers the paths
    from its own location instead.
    """
    candidates = [here.parent / "install.json"]
    if len(here.parents) > 1:
        candidates.append(here.parents[1] / "install.json")
    for candidate in candidates:
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _looks_like_baton(path: pathlib.Path) -> bool:
    return (path / "lib" / "baton_core.py").is_file() and (path / "bin" / "baton").is_file()


def _baton_root_for(checkout: pathlib.Path) -> pathlib.Path | None:
    """Find the agent-baton checkout that owns ``checkout``, by content.

    Content markers rather than directory names, so renamed clones and git
    worktrees resolve the same way as the conventional layouts:

    * merged:     ``<infra>/agent-baton/memory-service`` (parent is baton)
    * standalone: ``<infra>/memory-service`` beside ``<infra>/agent-baton``
    """
    for candidate in (checkout.parent, checkout, checkout.parent / "agent-baton"):
        if _looks_like_baton(candidate):
            return candidate
    try:
        siblings = sorted(checkout.parent.iterdir())
    except OSError:
        siblings = []
    for sibling in siblings:
        if sibling != checkout and _looks_like_baton(sibling):
            return sibling
    for parent in checkout.parents:
        if _looks_like_baton(parent):
            return parent
        sibling = parent / "agent-baton"
        if _looks_like_baton(sibling):
            return sibling
    return None


def _defaults() -> tuple[str, str, str]:
    """Resolve the defaults without hard-coding a machine path.

    Order matters: an explicit environment variable wins, then a checkout found
    from this file's own location (running from the repo), then the deployment
    config written by install.py, then the baton CLI derived from the checkout.
    ``deployment/install.py`` copies this file to ``~/.config/memory-service/bin/``
    and writes ``~/.config/memory-service/install.json`` beside it, so the
    installed copy does not depend on a home-directory convention.
    """
    here = pathlib.Path(__file__).resolve()
    home = pathlib.Path.home()
    install = _install_config(here)
    token = pathlib.Path(
        os.environ.get("MEMORY_CLIENT_TOKEN_FILE")
        or install.get("token_file")
        or home / ".config" / "memory-service" / "tokens" / "client.json"
    )

    repo = os.environ.get("BATON_MEMORY_SERVICE_ROOT") or os.environ.get("MEMORY_SERVICE_ROOT")
    if not repo:
        # The installed wrapper carries the checkout chosen at install time.
        # Resolve it before walking ancestors, otherwise a stray
        # ~/memory-service checkout shadows the deployment configuration.
        configured = install.get("service_root")
        if isinstance(configured, str) and (pathlib.Path(configured) / "clients" / "memory_client.py").is_file():
            repo = configured
    if not repo:
        # Running from a checkout: <repo>/deployment/client_exec.py or
        # <baton>/memory-service/deployment/client_exec.py.
        for parent in here.parents:
            for candidate in (parent, parent / "memory-service"):
                if (candidate / "clients" / "memory_client.py").is_file():
                    repo = str(candidate)
                    break
            if repo:
                break
    repo = str(repo or "")

    baton = os.environ.get("BATON_BIN") or os.environ.get("MEMORY_BATON_BIN")
    if not baton:
        configured_baton = install.get("baton_bin")
        if isinstance(configured_baton, str) and pathlib.Path(configured_baton).is_file():
            baton = configured_baton
    if not baton and repo:
        baton_root = _baton_root_for(pathlib.Path(repo))
        if baton_root is not None:
            baton = str(baton_root / "bin" / "baton")
    return str(token), repo, str(baton or "")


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
    service_root = (
        os.environ.get("BATON_MEMORY_SERVICE_ROOT")
        or os.environ.get("MEMORY_SERVICE_ROOT")
        or DEFAULT_SERVICE_ROOT
    )
    if not service_root or not (pathlib.Path(service_root) / "clients" / "memory_client.py").is_file():
        raise RuntimeError(
            "memory service checkout not found; set BATON_MEMORY_SERVICE_ROOT or run deployment/install.py"
        )
    baton_bin = (
        os.environ.get("BATON_BIN")
        or os.environ.get("MEMORY_BATON_BIN")
        or DEFAULT_BATON_BIN
    )
    env.update(
        {
            "BATON_MEMORY_BACKEND": "service",
            "BATON_MEMORY_URL": os.environ.get("MEMORY_SERVICE_URL", DEFAULT_SERVICE_URL),
            "BATON_MEMORY_TENANT": tenant,
            "BATON_MEMORY_GLOBAL_SCOPE": os.environ.get("MEMORY_GLOBAL_SCOPE", DEFAULT_GLOBAL_SCOPE),
            "BATON_MEMORY_SERVICE_ROOT": service_root,
            "BATON_MEMORY_TOKEN": token,
            "BATON_BIN": baton_bin,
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
        elif key == "BATON_MEMORY_SCOPES":
            # A token with scopes=null is unrestricted; clear any stale
            # caller restriction left in the shell environment.
            lines.append("unset BATON_MEMORY_SCOPES")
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

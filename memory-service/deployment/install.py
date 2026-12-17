#!/usr/bin/env python3
"""Install the LaunchAgents and the client wrapper from this checkout.

The tracked files use placeholders instead of absolute paths, so the repository
carries no machine-specific location.  This script substitutes the real values
at install time and refuses to write anything it cannot resolve.

    python3 -B deployment/install.py --check      # report what would change
    python3 -B deployment/install.py              # install
    python3 -B deployment/install.py --uninstall  # remove the installed copies

Placeholders:

    __REPO_ROOT__     the memory-service checkout containing this file
    __STATE_ROOT__    the runtime state root (default: <repo>-formal sibling)
    __HOME__          the invoking user's home directory
    __USER__          the invoking user's account name
    __BATON_ROOT__    the agent-baton checkout that owns this service
    __LOG_ROOT__      per-user log directory under ~/.local/state
    __PYTHON__        the Python interpreter for the service tools
    __PATH__          PATH for the service processes (interpreter dir + system)
    __PATH_EXTENDED__ PATH for the auto-update job (user bin dir + interpreter + system)
    __VAULT__         the memory vault path (BATON_MEMORY_VAULT / MEMORY_VAULT)
    __VAULT_MOUNT__   the mount point the vault lives on

The vault values are resolved from the environment, or recovered from the
already installed daily-review plist so re-running install/check on a machine
without the variables set preserves them.  The interpreter defaults to
``python3.13`` when present (Homebrew path first), then the interpreter
running this script; ``MEMORY_PYTHON`` / ``BATON_PYTHON`` override it.

A machine-local ``~/.config/memory-service/install.json`` records the resolved
service root and baton CLI for the installed client wrapper.  Anything else in
a file is left untouched.  A placeholder that cannot be resolved is an error,
not a silent empty string.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
DEPLOYMENT = REPO / "deployment"
LAUNCH_AGENTS = pathlib.Path.home() / "Library" / "LaunchAgents"
CONFIG_ROOT = pathlib.Path.home() / ".config" / "memory-service"
WRAPPER_TARGET = CONFIG_ROOT / "bin" / "client-exec"
CONFIG_TARGET = CONFIG_ROOT / "install.json"

PLIST_GLOB = "*.plist"
PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


def _python_executable() -> str:
    explicit = os.environ.get("MEMORY_PYTHON") or os.environ.get("BATON_PYTHON")
    if explicit:
        return explicit
    candidates = [
        "/opt/homebrew/bin/python3.13",
        shutil.which("python3.13"),
        sys.executable,
    ]
    for candidate in candidates:
        if candidate and pathlib.Path(candidate).is_file():
            return str(candidate)
    return sys.executable


def _service_path(python: str) -> str:
    python_dir = str(pathlib.Path(python).parent)
    return f"{python_dir}:/usr/bin:/bin:/usr/sbin:/sbin"


def _extended_path(python: str, home: pathlib.Path) -> str:
    python_dir = pathlib.Path(python).parent
    entries = [str(home / ".local" / "bin"), str(python_dir)]
    # Homebrew keeps sbin next to bin; the auto-update job expects brew tools.
    homebrew_sbin = python_dir.parent / "sbin"
    if homebrew_sbin.is_dir() and str(homebrew_sbin) not in entries:
        entries.append(str(homebrew_sbin))
    for fixed in ("/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if fixed not in entries:
            entries.append(fixed)
    return ":".join(entries)


def _installed_daily_review_values(home: pathlib.Path) -> dict[str, str]:
    path = home / "Library" / "LaunchAgents" / f"com.{home.name}.baton-daily-review.plist"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    found: dict[str, str] = {}
    for flag, token in (("--vault", "__VAULT__"), ("--require-mount", "__VAULT_MOUNT__")):
        match = re.search(rf"{re.escape(flag)}</string>\s*<string>([^<]+)</string>", text)
        if match:
            found[token] = match.group(1)
    return found


def _derive_vault_mount(vault: str) -> str:
    parts = pathlib.Path(vault).parts
    if len(parts) >= 3 and parts[0] == "/" and parts[1] == "Volumes":
        return f"/{parts[1]}/{parts[2]}"
    return "/"


def _vault_under_mount(vault: str, mount: str) -> bool:
    norm_vault = os.path.normpath(vault)
    norm_mount = os.path.normpath(mount)
    if norm_mount == "/":
        return norm_vault.startswith("/")
    return norm_vault == norm_mount or norm_vault.startswith(norm_mount.rstrip("/") + "/")


def _vault_values(home: pathlib.Path) -> dict[str, str]:
    installed = _installed_daily_review_values(home)
    env_vault = os.environ.get("BATON_MEMORY_VAULT") or os.environ.get("MEMORY_VAULT")
    env_mount = os.environ.get("BATON_MEMORY_VAULT_MOUNT") or os.environ.get("MEMORY_VAULT_MOUNT")
    installed_vault = installed.get("__VAULT__")
    installed_mount = installed.get("__VAULT_MOUNT__")

    vault = env_vault or installed_vault
    if not vault:
        return {}
    if env_mount:
        mount = env_mount
    elif env_vault:
        # A new vault must not inherit the old vault's mount point: the daily
        # review refuses to run when the vault is outside --require-mount.
        if env_vault == installed_vault and installed_mount:
            mount = installed_mount
        else:
            mount = _derive_vault_mount(env_vault)
    else:
        mount = installed_mount or _derive_vault_mount(vault)

    if not _vault_under_mount(vault, mount):
        raise SystemExit(
            f"vault {vault!r} is not under the configured mount {mount!r}; "
            "set BATON_MEMORY_VAULT_MOUNT consistently"
        )
    return {"__VAULT__": vault, "__VAULT_MOUNT__": mount}


def resolve() -> dict[str, str]:
    """Absolute values for every placeholder, derived from this checkout.

    The repository is supported both standalone (<infra>/memory-service) and
    merged (<infra>/agent-baton/memory-service), so the infra root comes from
    tools/paths.py rather than a fixed number of parent hops.
    """
    home = pathlib.Path.home()
    sys.path.insert(0, str(REPO))
    from tools.paths import baton_root, infra_root

    infra = infra_root()
    # The baton CLI comes from the working checkout.  A separate read-only
    # release tree used to be pinned here; that model was retired because it
    # left the client running an older commit than the service.
    baton = baton_root() or infra / "agent-baton"
    python = _python_executable()
    values = {
        "__REPO_ROOT__": str(REPO),
        "__STATE_ROOT__": str(infra / f"{REPO.name}-formal"),
        "__HOME__": str(home),
        "__USER__": home.name,
        "__BATON_ROOT__": str(baton),
        "__LOG_ROOT__": str(home / ".local" / "state"),
        "__PYTHON__": python,
        "__PATH__": _service_path(python),
        "__PATH_EXTENDED__": _extended_path(python, home),
    }
    values.update(_vault_values(home))
    return values


def substitute(text: str, values: dict[str, str]) -> str:
    for token, value in values.items():
        text = text.replace(token, value)
    leftover = sorted(set(PLACEHOLDER_RE.findall(text)))
    if leftover:
        raise SystemExit(f"unresolved placeholder(s): {', '.join(leftover)}")
    return text


def render_config(values: dict[str, str]) -> str:
    """The machine-local values the installed client wrapper reads at runtime."""
    home = pathlib.Path(values["__HOME__"])
    token_file = home / ".config" / "memory-service" / "tokens" / "client.json"
    document = {
        "service_root": values["__REPO_ROOT__"],
        "baton_bin": str(pathlib.Path(values["__BATON_ROOT__"]) / "bin" / "baton"),
        "token_file": str(token_file),
    }
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def planned_installs() -> list[tuple[pathlib.Path, pathlib.Path, int]]:
    """(source, target, mode) for every file this script installs."""
    values = resolve()
    user = values["__USER__"]
    plan: list[tuple[pathlib.Path, pathlib.Path, int]] = []
    for source in sorted(DEPLOYMENT.glob(PLIST_GLOB)):
        # Tracked file names are neutral ("memory-service.plist"); the installed
        # copy uses the conventional reverse-DNS label with the real user.
        installed_name = f"com.{user}.{source.name}"
        plan.append((source, LAUNCH_AGENTS / installed_name, 0o644))
    wrapper = DEPLOYMENT / "client_exec.py"
    if wrapper.is_file():
        # The wrapper resolves its own defaults from its installed location,
        # so it is copied verbatim rather than substituted.
        plan.append((wrapper, WRAPPER_TARGET, 0o700))
    return plan


def render(source: pathlib.Path, values: dict[str, str]) -> str:
    text = source.read_text(encoding="utf-8")
    if source.name == "client_exec.py":
        return text
    return substitute(text, values)


def planned_log_dirs(values: dict[str, str]) -> list[pathlib.Path]:
    """Log/state directories launchd writes into, derived from the plists.

    launchd does not create missing StandardOutPath/StandardErrorPath parents;
    without these directories the services fail at launch or lose their logs.
    Any path under ``__LOG_ROOT__`` (including the daily review state file)
    gets its parent directory created.
    """
    log_root = pathlib.Path(values["__LOG_ROOT__"])
    dirs: set[pathlib.Path] = set()
    for source in sorted(DEPLOYMENT.glob(PLIST_GLOB)):
        rendered = substitute(source.read_text(encoding="utf-8"), values)
        for match in re.finditer(r"<string>([^<]+)</string>", rendered):
            candidate = pathlib.Path(match.group(1).strip())
            if candidate.parent == log_root or log_root in candidate.parents:
                dirs.add(candidate.parent)
    return sorted(dirs)


def check() -> int:
    values = resolve()
    changed = 0
    for source, target, _mode in planned_installs():
        rendered = render(source, values)
        current = target.read_text(encoding="utf-8") if target.is_file() else None
        if current == rendered:
            print(f"same     {target}")
        else:
            print(f"would update {target}")
            changed += 1
    config = render_config(values)
    current = CONFIG_TARGET.read_text(encoding="utf-8") if CONFIG_TARGET.is_file() else None
    if current == config:
        print(f"same     {CONFIG_TARGET}")
    else:
        print(f"would update {CONFIG_TARGET}")
        changed += 1
    for directory in planned_log_dirs(values):
        if directory.is_dir():
            print(f"same     {directory}")
        else:
            print(f"would create {directory}")
            changed += 1
    print(f"\n{changed} file(s) would change")
    return 0


def install() -> int:
    values = resolve()
    LAUNCH_AGENTS.mkdir(parents=True, exist_ok=True)
    for source, target, mode in planned_installs():
        rendered = render(source, values)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
        target.chmod(mode)
        print(f"installed {target}")
    CONFIG_TARGET.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_TARGET.write_text(render_config(values), encoding="utf-8")
    CONFIG_TARGET.chmod(0o600)
    print(f"installed {CONFIG_TARGET}")
    for directory in planned_log_dirs(values):
        if not directory.is_dir():
            directory.mkdir(parents=True, exist_ok=True)
            print(f"created {directory}")
    return 0


def uninstall() -> int:
    removed = 0
    for source, target, _mode in planned_installs():
        if target.is_file():
            target.unlink()
            print(f"removed {target}")
            removed += 1
    if CONFIG_TARGET.is_file():
        CONFIG_TARGET.unlink()
        print(f"removed {CONFIG_TARGET}")
        removed += 1
    print(f"\n{removed} file(s) removed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="report changes without writing")
    group.add_argument("--uninstall", action="store_true", help="remove the installed copies")
    args = parser.parse_args(argv)

    if args.check:
        return check()
    if args.uninstall:
        return uninstall()
    return install()


if __name__ == "__main__":
    raise SystemExit(main())

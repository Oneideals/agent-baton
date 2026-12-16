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

Anything else in a file is left untouched.  A placeholder that cannot be
resolved is an error, not a silent empty string.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[1]
DEPLOYMENT = REPO / "deployment"
LAUNCH_AGENTS = pathlib.Path.home() / "Library" / "LaunchAgents"
WRAPPER_TARGET = pathlib.Path.home() / ".config" / "memory-service" / "bin" / "client-exec"

PLIST_GLOB = "*.plist"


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
    return {
        "__REPO_ROOT__": str(REPO),
        "__STATE_ROOT__": str(infra / f"{REPO.name}-formal"),
        "__HOME__": str(home),
        "__USER__": home.name,
        "__BATON_ROOT__": str(baton),
        "__LOG_ROOT__": str(home / ".local" / "state"),
    }


def substitute(text: str, values: dict[str, str]) -> str:
    for token, value in values.items():
        text = text.replace(token, value)
    leftover = [token for token in values if token in text]
    if leftover:
        raise SystemExit(f"unresolved placeholder(s): {', '.join(sorted(leftover))}")
    return text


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
    return 0


def uninstall() -> int:
    removed = 0
    for source, target, _mode in planned_installs():
        if target.is_file():
            target.unlink()
            print(f"removed {target}")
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

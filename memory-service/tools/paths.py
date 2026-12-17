"""Locate the agent-baton checkout and the external runtime state root.

memory-service is supported in two layouts:

    <infra>/agent-baton/          <- merged monorepo
    <infra>/agent-baton/memory-service/

    <infra>/agent-baton/          <- standalone checkout (development)
    <infra>/memory-service/

Both resolve correctly here, so tests and tools do not need to know which one
they are running in.  Nothing is hard-coded to a machine path.
"""
from __future__ import annotations

import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]


def _looks_like_baton(path: pathlib.Path) -> bool:
    return (path / "lib" / "baton_core.py").is_file() and (path / "bin" / "baton").is_file()


def baton_root() -> pathlib.Path | None:
    """The agent-baton checkout that owns this memory-service tree, if any."""
    # Merged layout: this tree is <baton>/memory-service.
    if _looks_like_baton(REPO.parent):
        return REPO.parent
    # Standalone layout: <infra>/memory-service next to <infra>/agent-baton
    # (or a renamed checkout with the same content markers).
    sibling = REPO.parent / "agent-baton"
    if _looks_like_baton(sibling):
        return sibling
    try:
        children = sorted(REPO.parent.iterdir())
    except OSError:
        children = []
    for child in children:
        if child != REPO and _looks_like_baton(child):
            return child
    for parent in REPO.parents:
        if _looks_like_baton(parent):
            return parent
    return None


def infra_root() -> pathlib.Path:
    """The directory that holds the checkout(s) and the external runtime state."""
    baton = baton_root()
    return baton.parent if baton is not None else REPO.parent


def engine_home() -> pathlib.Path:
    """The external Hindsight runtime: venv, models and pg data."""
    return infra_root() / "memory-service-hindsight-formal"

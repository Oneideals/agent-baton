#!/usr/bin/env python3
"""Read-only baton v2 renderer for launchd.

This job never injects files into repositories and never rewrites tool-native
memory. It validates registered projects, renders the central overview, and
archives old workbench events.
"""
from __future__ import annotations

import os
import pathlib
import sys

# 尊重 AGENT_BATON_HOME(与 CLI 同一契约),launchd plist 里设了这个变量。
ROOT = pathlib.Path(os.environ.get("AGENT_BATON_HOME", "~/.agent-baton")).expanduser()
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store


def main() -> int:
    store = Store(ROOT)
    problems = store.doctor()
    overview = store.write_overview()
    archived = store.archive(retain=500)
    hb = store.prune_all_project_heartbeats(keep_days=7)
    for row in hb:
        if row.get("archived"):
            print(f"heartbeat-archived: {row['project']} ({row['archived']})")
        if row.get("error"):
            print(f"heartbeat-archive warning [{row['project']}]: {row['error']}")
    print(f"baton overview: {overview}")
    print(f"registered projects: {len(store.registered_projects())}")
    print(f"archived workbench events: {archived}")

    # Refresh local baton projections across registered projects
    sync_results = store.sync_all_projects_git()
    for res in sync_results:
        if res.get("committed") or res.get("pushed"):
            print(f"git sync: {res['project']} (commit={res.get('commit')}, pushed={res.get('pushed')})")
        if res.get("push_error"):
            print(f"git sync warning [{res['project']}]: {res['push_error']}")

    for problem in problems:
        print(f"WARNING: {problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())

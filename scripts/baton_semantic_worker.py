#!/usr/bin/env python3
"""Drain opted-in semantic index work once, outside memory writes and Hooks."""
import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store
from baton_semantic import SemanticError, manage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=pathlib.Path,
                        help="explicit BATON state directory; no implicit user-state access")
    parser.add_argument("--once", required=True, action="store_true",
                        help="reconcile authorized projects and pending writes once without scheduling future runs")
    parser.add_argument('--text3-project', type=pathlib.Path,
                        help='only sync this explicitly export-authorized project through paid Magpie')
    args = parser.parse_args(argv)
    store = Store(args.root)
    if args.text3_project is not None:
        from baton_text3 import Project
        try:
            result = Project(store, args.text3_project).sync()
        except (SemanticError, ValueError, OSError):
            print(json.dumps({'provider': 'text3', 'success': False, 'reason': 'sync_failed'}))
            return 1
        print(json.dumps({'provider': 'text3', 'success': True, **result}))
        return 0
    status = manage(store, "status")
    results = []
    if status["enabled"]:
        # TTL expiry, scope migration and lost queue markers do not necessarily
        # enqueue a write. Reconcile authorized identities once under their locks.
        for project in status["projects"]:
            try:
                result = manage(store, "sync", project=pathlib.Path(project), reconcile=True)
                if result is None:
                    continue
                results.append({"project": project, "success": result["success"],
                                "cleanup_pending": result["cleanup_pending"],
                                "queue_cleanup_pending": result.get("queue_cleanup_pending", False),
                                "publication_warning": result.get("publication_warning", False)})
            except (SemanticError, ValueError, OSError):
                results.append({"project": project, "success": False, "reason": "sync_failed"})
    print(json.dumps({"enabled": status["enabled"], "results": results}, ensure_ascii=False))
    return 1 if any(not item["success"] for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())

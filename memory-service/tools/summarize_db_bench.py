#!/usr/bin/env python3
"""Aggregate repeated database benchmark reports into medians and ranges."""
from __future__ import annotations

import argparse
import json
import pathlib
import statistics
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]


def flatten(prefix: str, value: Any) -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        rows: list[tuple[str, Any]] = []
        for key, item in value.items():
            rows.extend(flatten(f"{prefix}.{key}" if prefix else key, item))
        return rows
    return [(prefix, value)]


def evaluate(report: dict) -> list[str]:
    """Derive pass/fail from measured metrics, matching bench_database.py."""
    failures: list[str] = []
    for backend_name, data in report.get("workloads", {}).items():
        if data.get("write", {}).get("errors"):
            failures.append(f"{backend_name}: write errors")
        if data.get("revision_race", {}).get("lost_update"):
            failures.append(f"{backend_name}: lost update")
        idem = data.get("idempotency", {})
        if idem.get("errors") or not idem.get("single_row", True) or not idem.get("stable_receipt", True):
            failures.append(f"{backend_name}: idempotency")
        if data.get("crash", {}).get("lost_acknowledged_write"):
            failures.append(f"{backend_name}: crash")
        if data.get("restart", {}).get("preserved") is False:
            failures.append(f"{backend_name}: restart")
        if data.get("backup", {}).get("restore_ok") is False:
            failures.append(f"{backend_name}: restore")
    return failures


def aggregate(values: list[Any]) -> dict:
    numeric = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    booleans = [value for value in values if isinstance(value, bool)]
    strings = [value for value in values if isinstance(value, str)]
    result: dict[str, Any] = {"samples": len(values)}
    if numeric:
        result.update(
            {
                "min": min(numeric),
                "median": statistics.median(numeric),
                "max": max(numeric),
            }
        )
    if booleans:
        result["all_true"] = all(booleans)
        result["true_count"] = sum(1 for item in booleans if item)
    if strings:
        result["values"] = sorted(set(strings))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", nargs="+", type=pathlib.Path)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "db-comparison-summary.json")
    args = parser.parse_args(argv)

    reports = [json.loads(path.read_text(encoding="utf-8")) for path in args.reports]
    backends = sorted({name for report in reports for name in report.get("workloads", {})})
    failures: list[str] = []
    for path, report in zip(args.reports, reports):
        for failure in evaluate(report):
            failures.append(f"{path.name}: {failure}")
    summary: dict[str, Any] = {
        "schema_version": 1,
        "sample_size": len(reports),
        "reports": [str(path) for path in args.reports],
        "all_ok": not failures,
        "failures": failures,
        "backends": {},
    }
    for backend in backends:
        rows: dict[str, list[Any]] = {}
        for report in reports:
            data = report.get("workloads", {}).get(backend)
            if not data:
                continue
            for path, value in flatten("", data):
                if path == "version":
                    continue
                rows.setdefault(path, []).append(value)
        summary["backends"][backend] = {path: aggregate(values) for path, values in sorted(rows.items())}

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": summary["all_ok"], "sample_size": summary["sample_size"], "backends": backends, "output": str(args.output)}, ensure_ascii=False))
    return 0 if summary["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

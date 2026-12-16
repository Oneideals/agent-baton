#!/usr/bin/env python3
"""Annotate the frozen v3 cases with an explicit temporal query intent.

v3 left the distinction between an instant query and a calendar-date query
implicit in the query suffix (``（UTC 日期）`` / ``（上海日期）``).  That made two
truth families look contradictory at the same instant:

* an instant query at the validity boundary legitimately sees the old revision;
* a date query for the same calendar date must not see a successor that was not
  recorded until 00:30 local time.

v4 makes the distinction machine-readable by adding ``request.time_intent`` to
the ten annotated cases.  Every other case keeps the default ``instant``
semantics.  No corpus text, status, validity interval, source or truth target is
changed.  v3 is never overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "eval" / "v3"
DEFAULT_DEST = ROOT / "eval" / "v4"
DATASET_NAME = "memory-service-m0-blind-v4"
DATE_SUFFIXES = ("（UTC 日期）", "（上海日期）")


def load_cases(source: pathlib.Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for item in manifest["files"]:
        cases.extend(
            json.loads(line)
            for line in (source / item["path"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    return cases


def annotate(case: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow-copied case with the structured intent when needed."""
    request = dict(case["request"])
    if case["type"] == "temporal" and request.get("query", "").endswith(DATE_SUFFIXES):
        request["time_intent"] = "date"
    result = dict(case)
    result["request"] = request
    result["schema_version"] = max(int(result.get("schema_version", 1)), 2)
    return result


def validate(case: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    request = case["request"]
    intent = request.get("time_intent", "instant")
    if intent not in {"instant", "date"}:
        errors.append(f"{case['id']}: invalid time_intent {intent!r}")
    if intent == "date":
        if not request.get("query", "").endswith(DATE_SUFFIXES):
            errors.append(f"{case['id']}: date intent on an unannotated query")
        timezone = request.get("timezone")
        if timezone == "UTC":
            if case["truth"].get("status") != "ok":
                errors.append(f"{case['id']}: UTC date query must answer the recorded successor")
        elif timezone == "Asia/Shanghai":
            if case["truth"].get("status") != "empty":
                errors.append(f"{case['id']}: Shanghai date query must be empty before the successor is recorded")
        else:
            errors.append(f"{case['id']}: date intent has unsupported timezone {timezone!r}")
    return errors


def build(source: pathlib.Path = DEFAULT_SOURCE, dest: pathlib.Path = DEFAULT_DEST, *, write: bool = True) -> dict[str, Any]:
    source_manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    source_bytes = b"".join((source / item["path"]).read_bytes() for item in source_manifest["files"])
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    if source_digest != source_manifest["dataset_sha256"]:
        raise ValueError("source dataset digest does not match its manifest")

    cases = load_cases(source, source_manifest)
    if len(cases) != source_manifest["total_cases"]:
        raise ValueError("source case count does not match its manifest")
    annotated = [annotate(case) for case in cases]
    errors = [error for case in annotated for error in validate(case)]
    date_cases = [case["id"] for case in annotated if case["request"].get("time_intent") == "date"]
    if len(date_cases) != 10:
        errors.append(f"expected 10 date-intent cases, found {len(date_cases)}: {date_cases}")
    if errors:
        raise ValueError("time-intent annotation failed:\n" + "\n".join(errors))

    files = []
    all_bytes = b""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for case in annotated:
        by_type.setdefault(case["type"], []).append(case)
    for source_item in source_manifest["files"]:
        type_name = source_item["type"]
        type_cases = by_type.get(type_name, [])
        payload = "".join(json.dumps(case, ensure_ascii=False, sort_keys=True) + "\n" for case in type_cases).encode("utf-8")
        all_bytes += payload
        files.append(
            {
                "path": source_item["path"],
                "type": type_name,
                "cases": len(type_cases),
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
        if write:
            path = dest / source_item["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

    generator = pathlib.Path(__file__).resolve()
    manifest = {
        "schema_version": 2,
        "name": DATASET_NAME,
        "split": "blind",
        "frozen_at": "2026-12-14T21:00:00+08:00",
        "identity_frozen_at": source_manifest.get("identity_frozen_at"),
        "identity_version": source_manifest.get("identity_version"),
        "temporal_intent_version": 1,
        "supersedes": source_manifest["name"],
        "source_dataset_sha256": source_digest,
        "total_cases": len(annotated),
        "types": {item["type"]: item["cases"] for item in files},
        "files": files,
        "dataset_sha256": hashlib.sha256(all_bytes).hexdigest(),
        "generator": {"path": "tools/annotate_eval_time_intent.py", "sha256": hashlib.sha256(generator.read_bytes()).hexdigest()},
        "scoring": source_manifest["scoring"],
        "rules": [
            "All cases are synthetic; no real BATON memory, transcripts, credentials, logs or weights.",
            "Texts, sources, statuses, validity intervals and truth targets are unchanged from v3.",
            "request.time_intent is 'date' for the ten calendar-date temporal cases; every other case defaults to 'instant'.",
            "An instant query includes the valid_to instant; a date query excludes its 00:00 boundary.",
            "The set is frozen before retrieval-rule optimization and must not be used for tuning.",
            "Hard failures cannot be offset by average scores.",
        ],
        "time_intent_cases": date_cases,
    }
    if write:
        (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=pathlib.Path, default=DEFAULT_SOURCE)
    parser.add_argument("--dest", type=pathlib.Path, default=DEFAULT_DEST)
    parser.add_argument("--check", action="store_true", help="build in memory and compare with the destination")
    args = parser.parse_args(argv)
    try:
        manifest = build(args.source, args.dest, write=not args.check)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.check:
        frozen = json.loads((args.dest / "manifest.json").read_text(encoding="utf-8"))
        if frozen != manifest:
            print("annotated manifest differs from the generator output", file=sys.stderr)
            return 1
        for item in manifest["files"]:
            path = args.dest / item["path"]
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                print(f"annotated file differs: {item['path']}", file=sys.stderr)
                return 1
    print(json.dumps({"ok": True, "name": manifest["name"], "total": manifest["total_cases"], "sha256": manifest["dataset_sha256"], "date_intent": manifest["time_intent_cases"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

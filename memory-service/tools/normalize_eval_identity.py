#!/usr/bin/env python3
"""Normalize the frozen M0 evaluation cases to stable memory identities.

The v2 cases were generated before the Memory/Revision model was fixed.  Some
cases represent successive versions of one business key with different
``memory_id`` values.  M1 requires exactly one memory per
``(tenant_id, scope_id, key)``, so those fixtures cannot be imported directly.

This tool keeps every text, source, status, validity interval and truth target
unchanged.  It groups records by business identity, assigns one stable
``memory_id`` per group and monotonically increasing ``revision`` values, then
remaps truth answers to the normalized pairs.  The result is a new dataset
version; the v2 files are never overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
from collections import OrderedDict
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / "eval"
DEFAULT_DEST = ROOT / "eval" / "v3"
DATASET_NAME = "memory-service-m0-blind-v3"


def parse_time(value: str) -> str:
    """Return a sortable ISO timestamp; callers pass validated ISO strings."""
    return value


def slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return text or "key"


def normalized_memory_id(case_id: str, scope_index: int, key: str) -> str:
    return f"m-{case_id}-s{scope_index}-{slug(key)}"


def _scope_key(scope: dict[str, Any]) -> tuple[str, str, str]:
    return (scope["tenant_id"], scope["scope_id"], scope["scope_type"])


def normalize_case(case: dict[str, Any]) -> dict[str, Any]:
    case_id = case["id"]
    scopes = OrderedDict()
    for item in case["corpus"]:
        scopes.setdefault(_scope_key(item["scope"]), len(scopes))

    groups: "OrderedDict[tuple[str, str, str], list[dict[str, Any]]]" = OrderedDict()
    for item in case["corpus"]:
        identity = (_scope_key(item["scope"])[0], _scope_key(item["scope"])[1], item["key"])
        groups.setdefault(identity, []).append(item)

    old_to_new: dict[tuple[str, int], tuple[str, int]] = {}
    group_revision_map: dict[tuple[str, str, str], dict[int, int]] = {}
    for identity, items in groups.items():
        scope_key = identity[:2]
        scope_index = scopes[(scope_key[0], scope_key[1], items[0]["scope"]["scope_type"])]
        memory_id = normalized_memory_id(case_id, scope_index, identity[2])
        ordered = sorted(
            items,
            key=lambda item: (
                item["revision"],
                parse_time(item.get("valid_from") or item["recorded_at"]),
                parse_time(item["recorded_at"]),
                item["memory_id"],
            ),
        )
        group_revision_map[identity] = {}
        for revision, item in enumerate(ordered, 1):
            old_to_new[(item["memory_id"], item["revision"])] = (memory_id, revision)
            group_revision_map[identity][item["revision"]] = revision

    # Keep the original corpus order.  Identity and revision are what change;
    # insertion order stays a property of the frozen fixture and is used by the
    # position-bias control.
    new_corpus: list[dict[str, Any]] = []
    for item in case["corpus"]:
        identity = (item["scope"]["tenant_id"], item["scope"]["scope_id"], item["key"])
        memory_id, revision = old_to_new[(item["memory_id"], item["revision"])]
        new_item = dict(item)
        new_item["memory_id"] = memory_id
        new_item["revision"] = revision
        old_supersedes = item.get("supersedes")
        if old_supersedes is None:
            new_item["supersedes"] = None
        else:
            # The v2 fixtures use supersedes as the previous revision of the
            # business key, occasionally across different legacy memory ids.
            normalized_supersedes = group_revision_map[identity].get(old_supersedes)
            if normalized_supersedes is None or normalized_supersedes >= revision:
                raise ValueError(
                    f"{case_id}: supersedes {old_supersedes!r} is not a previous revision of {memory_id}@r{revision}"
                )
            new_item["supersedes"] = normalized_supersedes
        new_corpus.append(new_item)

    truth = dict(case["truth"])
    answers = []
    for answer in truth["answers"]:
        old_pair = (answer["memory_id"], answer["revision"])
        if old_pair not in old_to_new:
            raise ValueError(f"{case_id}: truth answer {old_pair} is not in the corpus")
        memory_id, revision = old_to_new[old_pair]
        new_answer = dict(answer)
        new_answer["memory_id"] = memory_id
        new_answer["revision"] = revision
        answers.append(new_answer)
    truth["answers"] = answers

    result = dict(case)
    result["corpus"] = new_corpus
    result["truth"] = truth
    result["schema_version"] = 1
    result["identity_version"] = 3
    result["notes"] = (case.get("notes", "") + " | identity-normalized v3").strip(" |")
    return result


def validate_case(case: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    by_memory: dict[str, list[dict[str, Any]]] = {}
    by_key: dict[tuple[str, str, str], str] = {}
    for item in case["corpus"]:
        by_memory.setdefault(item["memory_id"], []).append(item)
        identity = (item["scope"]["tenant_id"], item["scope"]["scope_id"], item["key"])
        previous = by_key.setdefault(identity, item["memory_id"])
        if previous != item["memory_id"]:
            errors.append(f"{case['id']}: business identity {identity} maps to multiple memory ids")
    for memory_id, items in by_memory.items():
        revisions = sorted(item["revision"] for item in items)
        if revisions != list(range(1, len(items) + 1)):
            errors.append(f"{case['id']}: {memory_id} revisions are not contiguous: {revisions}")
        keys = {(item["scope"]["tenant_id"], item["scope"]["scope_id"], item["key"]) for item in items}
        if len(keys) != 1:
            errors.append(f"{case['id']}: {memory_id} spans multiple business identities")
    lookup = {(item["memory_id"], item["revision"]): item for item in case["corpus"]}
    for answer in case["truth"]["answers"]:
        key = (answer["memory_id"], answer["revision"])
        if key not in lookup:
            errors.append(f"{case['id']}: answer {key} is not in normalized corpus")
            continue
        for phrase in answer.get("required_phrases", []):
            if phrase not in lookup[key]["text"]:
                errors.append(f"{case['id']}: answer {key} lacks required phrase {phrase!r}")
    return errors


def build(source: pathlib.Path = DEFAULT_SOURCE, dest: pathlib.Path = DEFAULT_DEST, *, write: bool = True) -> dict[str, Any]:
    source_manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    source_bytes = b"".join((source / item["path"]).read_bytes() for item in source_manifest["files"])
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    if source_digest != source_manifest["dataset_sha256"]:
        raise ValueError("source dataset digest does not match its manifest")

    cases: list[dict[str, Any]] = []
    for item in source_manifest["files"]:
        cases.extend(
            json.loads(line)
            for line in (source / item["path"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    if len(cases) != source_manifest["total_cases"]:
        raise ValueError("source case count does not match its manifest")

    normalized = [normalize_case(case) for case in cases]
    errors = [error for case in normalized for error in validate_case(case)]
    if errors:
        raise ValueError("identity normalization failed:\n" + "\n".join(errors))

    files = []
    all_bytes = b""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for case in normalized:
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
        "schema_version": 1,
        "name": DATASET_NAME,
        "split": "blind",
        "frozen_at": source_manifest.get("frozen_at"),
        "identity_frozen_at": "2026-12-14",
        "identity_version": 3,
        "supersedes": source_manifest["name"],
        "source_dataset_sha256": source_digest,
        "total_cases": len(normalized),
        "types": {item["type"]: item["cases"] for item in files},
        "files": files,
        "dataset_sha256": hashlib.sha256(all_bytes).hexdigest(),
        "generator": {"path": "tools/normalize_eval_identity.py", "sha256": hashlib.sha256(generator.read_bytes()).hexdigest()},
        "scoring": source_manifest["scoring"],
        "rules": [
            "All cases are synthetic; no real BATON memory, transcripts, credentials, logs or weights.",
            "Texts, sources, statuses, validity intervals and truth targets are unchanged from v2.",
            "Only memory ids and revision numbers are normalized; one business key maps to one memory id.",
            "The set is frozen before retrieval-rule optimization and must not be used for tuning.",
            "Hard failures cannot be offset by average scores.",
        ],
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
            print("normalized manifest differs from the generator output", file=sys.stderr)
            return 1
        for item in manifest["files"]:
            path = args.dest / item["path"]
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                print(f"normalized file differs: {item['path']}", file=sys.stderr)
                return 1
    print(json.dumps({"ok": True, "name": manifest["name"], "total": manifest["total_cases"], "sha256": manifest["dataset_sha256"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

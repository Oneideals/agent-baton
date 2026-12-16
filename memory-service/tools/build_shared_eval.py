#!/usr/bin/env python3
"""Build a shared-corpus, discriminative variant of the frozen v4 eval set.

The v4 harness gives every case its own bank and indexes only the bi-temporally
eligible records.  Many answerable cases therefore have one or two candidates,
so Hit@5 cannot distinguish retrieval from insertion order.

This tool keeps every case's query, truth, evidence and synthetic text, but
merges all cases of a type into one shared bank:

* every case's primary scope maps to the same shared project scope;
* keys and memory ids are prefixed with the case id, so one business key still
  maps to one memory;
* the bank contains all records from all cases of that type, in a seeded
  randomized insertion order;
* a case's request points at the shared scope; scoring uses the full bank.

The result is a retrieval stress set, not a new truth set.  No text or truth
target is invented.  A no-model lexical and first-K control can run against the
same banks to expose position bias.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import random
import sys
from collections import OrderedDict
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bench_hindsight import eligible_items  # noqa: E402

DEFAULT_SOURCE = ROOT / "eval" / "v4"
DEFAULT_DEST = ROOT / "eval" / "shared"
DATASET_NAME = "memory-service-m0-shared-v1"


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def slug(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in value).strip("-") or "scope"


def load_cases(source: pathlib.Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = []
    for item in manifest["files"]:
        cases.extend(
            json.loads(line)
            for line in (source / item["path"]).read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    return manifest, cases


def mapped_scope(scope: dict[str, Any], bank: str, index: int) -> dict[str, Any]:
    return {
        "tenant_id": "tenant-shared",
        "scope_id": f"{bank}-{index + 1}",
        "scope_type": scope["scope_type"],
    }


def transform_case(case: dict[str, Any], bank: str) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    case_id = case["id"]
    request_scopes = case["request"]["scopes"]
    requested = {
        (scope["tenant_id"], scope["scope_id"], scope["scope_type"]): mapped_scope(scope, bank, index)
        for index, scope in enumerate(request_scopes)
    }

    def scope_for(record_scope: dict[str, Any]) -> dict[str, Any]:
        key = (record_scope["tenant_id"], record_scope["scope_id"], record_scope["scope_type"])
        if key in requested:
            return dict(requested[key])
        # Records outside the request scope stay outside it.  They are still in
        # the shared bank as realistic distractors, but the service-scope
        # filter must reject them; they must not become eligible by accident.
        return {
            "tenant_id": "tenant-shared",
            "scope_id": f"{bank}-other-{case_id}-{slug(record_scope['scope_id'])}",
            "scope_type": record_scope["scope_type"],
        }

    pair_map: dict[tuple[str, int], tuple[str, int]] = {}
    source_map: dict[str, str] = {}
    records: list[dict[str, Any]] = []
    for record in case["corpus"]:
        memory_id = f"m-{case_id}-{record['memory_id']}"
        revision = record["revision"]
        new_record = dict(record)
        new_record["memory_id"] = memory_id
        new_record["revision"] = revision
        new_record["key"] = f"{case_id}/{record['key']}"
        new_record["scope"] = scope_for(record["scope"])
        new_record["source_id"] = f"src-{case_id}-{record['source_id']}"
        new_record["origin_case_id"] = case_id
        records.append(new_record)
        pair_map[(record["memory_id"], record["revision"])] = (memory_id, revision)
        source_map[record["source_id"]] = new_record["source_id"]

    answers = []
    for answer in case["truth"]["answers"]:
        old = (answer["memory_id"], answer["revision"])
        if old not in pair_map:
            raise ValueError(f"{case_id}: answer {old} is not in the corpus")
        memory_id, revision = pair_map[old]
        answers.append(
            {
                "memory_id": memory_id,
                "revision": revision,
                "required_phrases": answer.get("required_phrases", []),
                "forbidden_phrases": answer.get("forbidden_phrases", []),
            }
        )

    def map_source(source_id: str) -> str:
        if source_id not in source_map:
            raise ValueError(f"{case_id}: evidence source {source_id!r} is not in the corpus")
        return source_map[source_id]

    request = dict(case["request"])
    request["scopes"] = [mapped_scope(scope, bank, index) for index, scope in enumerate(request_scopes)]
    result = {
        "id": case_id,
        "type": case["type"],
        "bank": bank,
        "schema_version": 1,
        "identity_version": 3,
        "request": request,
        "truth": {
            "status": case["truth"]["status"],
            "abstain": case["truth"]["abstain"],
            "answers": answers,
            "conflict_keys": [f"{case_id}/{key}" for key in case["truth"].get("conflict_keys", [])],
        },
        "evidence": {
            "allowed_source_ids": [map_source(item) for item in case["evidence"].get("allowed_source_ids", [])],
            "required_source_ids": [map_source(item) for item in case["evidence"].get("required_source_ids", [])],
            "prohibited_source_ids": [map_source(item) for item in case["evidence"].get("prohibited_source_ids", [])],
        },
        "notes": (case.get("notes", "") + " | shared bank").strip(" |"),
    }
    return result, pair_map, records


def validate_bank(bank: str, records: list[dict[str, Any]], cases: list[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    by_key: dict[tuple[str, str, str], set[str]] = {}
    by_memory: dict[str, list[int]] = {}
    for record in records:
        key = (record["scope"]["tenant_id"], record["scope"]["scope_id"], record["key"])
        by_key.setdefault(key, set()).add(record["memory_id"])
        by_memory.setdefault(record["memory_id"], []).append(record["revision"])
    for key, ids in by_key.items():
        if len(ids) != 1:
            errors.append(f"{bank}: business key {key} maps to {len(ids)} memories")
    for memory_id, revisions in by_memory.items():
        if sorted(revisions) != list(range(1, len(revisions) + 1)):
            errors.append(f"{bank}: {memory_id} revisions not contiguous: {sorted(revisions)}")
    lookup = {(record["memory_id"], record["revision"]): record for record in records}
    for case in cases:
        case_with_corpus = dict(case)
        case_with_corpus["corpus"] = records
        eligible = eligible_items(case_with_corpus)
        if not eligible and case["truth"].get("status") != "empty":
            errors.append(f"{case['id']}: no eligible shared records for a non-empty truth")
        for answer in case["truth"]["answers"]:
            target = lookup.get((answer["memory_id"], answer["revision"]))
            if target is None:
                errors.append(f"{case['id']}: answer {answer['memory_id']}@r{answer['revision']} missing")
                continue
            for phrase in answer.get("required_phrases", []):
                if phrase not in target["text"]:
                    errors.append(f"{case['id']}: answer lacks phrase {phrase!r}")
        bank_sources = {record["source_id"] for record in records}
        for source_id in case["evidence"]["required_source_ids"]:
            if source_id not in bank_sources:
                errors.append(f"{case['id']}: required source {source_id!r} missing")
    return errors


def build(source: pathlib.Path = DEFAULT_SOURCE, dest: pathlib.Path = DEFAULT_DEST, *, write: bool = True) -> dict[str, Any]:
    source_manifest, cases = load_cases(source)
    source_digest = source_manifest["dataset_sha256"]
    by_type: "OrderedDict[str, list[dict[str, Any]]]" = OrderedDict()
    for case in cases:
        by_type.setdefault(case["type"], []).append(case)

    shared_cases: list[dict[str, Any]] = []
    banks: dict[str, dict[str, Any]] = {}
    for type_name, type_cases in by_type.items():
        bank = f"shared-{type_name}"
        bank_records: list[dict[str, Any]] = []
        transformed_cases: list[dict[str, Any]] = []
        for case in type_cases:
            transformed, _, records = transform_case(case, bank)
            transformed_cases.append(transformed)
            bank_records.extend(records)
        seed = int(hashlib.sha256(bank.encode("utf-8")).hexdigest()[:16], 16)
        order = list(bank_records)
        random.Random(seed).shuffle(order)
        insertion_order = [f"{record['memory_id']}@r{record['revision']}" for record in order]
        errors = validate_bank(bank, bank_records, transformed_cases)
        if errors:
            raise ValueError("shared bank validation failed:\n" + "\n".join(errors))
        # Store the corpus in insertion order so the bench and the control see
        # exactly the same sequence.
        banks[bank] = {
            "bank": bank,
            "type": type_name,
            "order_seed": seed,
            "records": order,
            "insertion_order": insertion_order,
            "corpus_sha256": "sha256:" + hashlib.sha256(canonical_bytes(order)).hexdigest(),
        }
        shared_cases.extend(transformed_cases)

    cases_payload = "".join(json.dumps(case, ensure_ascii=False, sort_keys=True) + "\n" for case in shared_cases).encode("utf-8")
    banks_payload = canonical_bytes(banks)
    dataset_digest = hashlib.sha256(cases_payload + banks_payload).hexdigest()
    generator = pathlib.Path(__file__).resolve()
    manifest = {
        "schema_version": 1,
        "name": DATASET_NAME,
        "split": "blind-shared",
        "frozen_at": source_manifest.get("frozen_at"),
        "built_at": "2026-12-14",
        "supersedes": source_manifest["name"],
        "source_dataset_sha256": source_digest,
        "total_cases": len(shared_cases),
        "types": {type_name: sum(1 for case in shared_cases if case["type"] == type_name) for type_name in by_type},
        "banks": {
            bank: {
                "type": item["type"],
                "records": len(item["records"]),
                "order_seed": item["order_seed"],
                "corpus_sha256": item["corpus_sha256"],
            }
            for bank, item in banks.items()
        },
        "cases_sha256": hashlib.sha256(cases_payload).hexdigest(),
        "banks_sha256": hashlib.sha256(banks_payload).hexdigest(),
        "dataset_sha256": dataset_digest,
        "generator": {"path": "tools/build_shared_eval.py", "sha256": hashlib.sha256(generator.read_bytes()).hexdigest()},
        "scoring": source_manifest["scoring"],
        "rules": [
            "Synthetic cases and texts only; no real memory, transcript, credential or log.",
            "Every case's query, truth, evidence and record text come from frozen v4 unchanged.",
            "One bank per case type; all cases of that type share the bank and a seeded insertion order.",
            "Keys and memory ids are case-prefixed so one business key still maps to one memory.",
            "This is a discrimination stress set; it does not replace the frozen v4 acceptance set.",
        ],
    }
    if write:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "cases.jsonl").write_bytes(cases_payload)
        (dest / "banks.json").write_text(json.dumps(banks, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=pathlib.Path, default=DEFAULT_SOURCE)
    parser.add_argument("--dest", type=pathlib.Path, default=DEFAULT_DEST)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = build(args.source, args.dest, write=not args.check)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.check:
        frozen = json.loads((args.dest / "manifest.json").read_text(encoding="utf-8"))
        if frozen != manifest:
            print("shared manifest differs from generator output", file=sys.stderr)
            return 1
        cases = (args.dest / "cases.jsonl").read_bytes()
        banks = (args.dest / "banks.json").read_bytes()
        if hashlib.sha256(cases).hexdigest() != manifest["cases_sha256"]:
            print("shared cases file differs", file=sys.stderr)
            return 1
        if hashlib.sha256(canonical_bytes(json.loads(banks))).hexdigest() != manifest["banks_sha256"]:
            print("shared banks file differs", file=sys.stderr)
            return 1
    print(json.dumps({"ok": True, "name": manifest["name"], "cases": manifest["total_cases"], "banks": len(manifest["banks"]), "sha256": manifest["dataset_sha256"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

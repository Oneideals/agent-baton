#!/usr/bin/env python3
"""Run the shared-corpus eval against Hindsight plus no-model controls.

Each case type uses one shared bank.  The engine sees the whole bank; candidate
hits outside the case's request scope/visibility/time window are filtered before
scoring, mirroring the service layer.  Two controls use the exact same banks and
the same eligible sets:

* ``first_k`` returns the first K eligible records in insertion order (no query
  understanding, exposes position bias);
* ``lexical`` ranks eligible records by CJK/Latin token overlap (no neural
  model, no engine).

If Hindsight does not beat both controls on the shared corpus, the previous
100% Hit@5 was not discriminative.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from typing import Any, Iterable

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bench_hindsight import (  # noqa: E402
    Client,
    aggregate,
    eligible_items,
    normalize_results,
    percentile,
    score_case,
    to_memory_item,
)

DEFAULT_EVAL = ROOT / "eval" / "shared"
WORD_RE = re.compile(r"[a-z0-9][a-z0-9_.:/-]*")
CJK_RE = re.compile(r"[㐀-鿿]")


def load_shared(eval_dir: pathlib.Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    manifest = json.loads((eval_dir / "manifest.json").read_text(encoding="utf-8"))
    banks = json.loads((eval_dir / "banks.json").read_text(encoding="utf-8"))
    cases = [
        json.loads(line)
        for line in (eval_dir / "cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for case in cases:
        if case["bank"] not in banks:
            raise ValueError(f"{case['id']}: unknown bank {case['bank']}")
        case["corpus"] = banks[case["bank"]]["records"]
    return manifest, banks, cases


def tokenize(text: str) -> Counter[str]:
    lower = text.lower()
    tokens: Counter[str] = Counter()
    for word in WORD_RE.findall(lower):
        tokens["w:" + word] += 2
    cjk = CJK_RE.findall(lower)
    for char in cjk:
        tokens["c:" + char] += 1
    for first, second in zip(cjk, cjk[1:]):
        tokens["b:" + first + second] += 2
    return tokens


def lexical_hits(case: dict[str, Any]) -> list[dict[str, Any]]:
    query = tokenize(case["request"]["query"])
    if not query:
        return []
    scored = []
    for record in eligible_items(case):
        record_tokens = tokenize(record["text"])
        overlap = sum(min(count, record_tokens.get(token, 0)) for token, count in query.items())
        if overlap:
            scored.append(
                {
                    "memory_id": record["memory_id"],
                    "revision": record["revision"],
                    "source_id": record["source_id"],
                    "text": record["text"],
                    "score": overlap / max(1, sum(query.values())),
                }
            )
    scored.sort(key=lambda hit: (-hit["score"], hit["memory_id"], hit["revision"]))
    return scored[:5]


def first_k_hits(case: dict[str, Any], k: int = 5) -> list[dict[str, Any]]:
    return [
        {
            "memory_id": record["memory_id"],
            "revision": record["revision"],
            "source_id": record["source_id"],
            "text": record["text"],
            "score": 0.0,
        }
        for record in eligible_items(case)[:k]
    ]


def filter_hits(case: dict[str, Any], hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    eligible = {(record["memory_id"], record["revision"]) for record in eligible_items(case)}
    filtered = []
    seen = set()
    for hit in hits:
        pair = (hit["memory_id"], hit["revision"])
        if pair not in eligible or pair in seen:
            continue
        seen.add(pair)
        filtered.append(hit)
    return filtered[:5]


def score_rows(cases: list[dict[str, Any]], mode: str) -> dict[str, list[dict[str, Any]]]:
    rows_by_type: dict[str, list[dict[str, Any]]] = {}
    for case in cases:
        if mode == "first_k":
            hits = first_k_hits(case)
        elif mode == "lexical":
            hits = lexical_hits(case)
        else:
            raise ValueError(mode)
        row = score_case(case, hits)
        row["truth_class"] = row["truth_class"]
        rows_by_type.setdefault(case["type"], []).append(row)
    return rows_by_type


def summarize(rows_by_type: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    overall_rows = [row for rows in rows_by_type.values() for row in rows]
    return {
        "overall": aggregate(overall_rows),
        "by_type": {type_name: aggregate(rows) for type_name, rows in sorted(rows_by_type.items())},
    }


def run_engine(args: argparse.Namespace, manifest: dict[str, Any], banks: dict[str, Any], cases: list[dict[str, Any]]) -> dict[str, Any]:
    client = Client(args.base_url, args.timeout)
    results: dict[str, list[dict[str, Any]]] = {budget: [] for budget in args.budgets}
    timings: dict[str, list[float]] = {"index_ms": [], "recall_ms": []}
    failures: list[dict[str, Any]] = []
    digest = manifest["dataset_sha256"][:10]

    for bank_name, bank in banks.items():
        engine_bank = f"{args.bank_prefix}-{digest}-{bank_name}"
        records = bank["records"]
        try:
            if args.reset_banks:
                try:
                    client.drop_bank(engine_bank)
                except Exception:
                    pass
            client.create_bank(engine_bank)
            if records:
                started = time.perf_counter()
                for offset in range(0, len(records), args.retain_batch):
                    client.retain(engine_bank, [to_memory_item(item) for item in records[offset : offset + args.retain_batch]])
                timings["index_ms"].append((time.perf_counter() - started) * 1000)
            for case in [item for item in cases if item["bank"] == bank_name]:
                for budget in args.budgets:
                    payload = {
                        "query": case["request"]["query"],
                        "budget": budget,
                        "max_tokens": args.max_tokens,
                        "query_timestamp": case["request"]["as_of"],
                        "include": {"entities": None, "chunks": None},
                    }
                    started = time.perf_counter()
                    response = client.recall(engine_bank, payload)
                    timings["recall_ms"].append((time.perf_counter() - started) * 1000)
                    raw_hits = normalize_results(response.get("results", []))
                    hits = filter_hits(case, raw_hits)
                    row = score_case(case, hits)
                    row["budget"] = budget
                    row["eligible_count"] = len(eligible_items(case))
                    row["raw_candidate_count"] = len(raw_hits)
                    row["filtered_count"] = len(hits)
                    row["returned"] = [f"{hit['memory_id']}@r{hit['revision']}" for hit in hits]
                    results[budget].append(row)
            if args.drop_banks:
                client.drop_bank(engine_bank)
        except Exception as exc:  # noqa: BLE001
            failures.append({"bank": bank_name, "error": str(exc)})
            if args.progress:
                print(f"bank failed {bank_name}: {exc}", flush=True)

    by_type = {
        budget: {
            type_name: aggregate(row for row in rows if row["type"] == type_name)
            for type_name in sorted({row["type"] for row in rows})
        }
        for budget, rows in results.items()
    }
    recall_values = timings["recall_ms"]
    index_values = timings["index_ms"]
    return {
        "ok": not failures,
        "failures": failures,
        "engine": {
            "mode": "chunk-only shared banks (LLM provider none)",
            "embeddings": args.embeddings_label,
            "reranker": args.reranker_label,
            "budgets": args.budgets,
            "max_tokens": args.max_tokens,
            "retain_batch": args.retain_batch,
            "bank_prefix": args.bank_prefix,
        },
        "timings_ms": {
            "index": {
                "samples": len(index_values),
                "p50": percentile(index_values, 0.50),
                "p95": percentile(index_values, 0.95),
                "max": max(index_values) if index_values else None,
            },
            "recall": {
                "samples": len(recall_values),
                "p50": percentile(recall_values, 0.50),
                "p95": percentile(recall_values, 0.95),
                "max": max(recall_values) if recall_values else None,
            },
        },
        "overall": {budget: aggregate(results[budget]) for budget in args.budgets},
        "by_type": by_type,
        "cases": {budget: results[budget] for budget in args.budgets},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval-dir", type=pathlib.Path, default=DEFAULT_EVAL)
    parser.add_argument("--base-url", default="http://127.0.0.1:8899")
    parser.add_argument("--budgets", default="low")
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--retain-batch", type=int, default=64)
    parser.add_argument("--bank-prefix", default="m0-shared")
    parser.add_argument("--reset-banks", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--drop-banks", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--controls-only", action="store_true")
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "shared-retrieval.json")
    parser.add_argument("--embeddings-label", default="intfloat/multilingual-e5-small ONNX")
    parser.add_argument("--reranker-label", default="hindsight-ai/hs-rerank-1 ONNX")
    parser.add_argument("--progress", action="store_true")
    args = parser.parse_args(argv)
    args.budgets = [item.strip() for item in args.budgets.split(",") if item.strip()]

    manifest, banks, cases = load_shared(args.eval_dir)
    controls = {
        "first_k": summarize(score_rows(cases, "first_k")),
        "lexical": summarize(score_rows(cases, "lexical")),
    }
    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "dataset": {
            "name": manifest.get("name"),
            "dataset_sha256": manifest.get("dataset_sha256"),
            "source_dataset_sha256": manifest.get("source_dataset_sha256"),
            "cases": len(cases),
            "banks": {
                bank: {"records": len(item["records"]), "order_seed": item["order_seed"]}
                for bank, item in banks.items()
            },
            "eligible_per_case": {
                "min": min(len(eligible_items(case)) for case in cases),
                "median": statistics.median(len(eligible_items(case)) for case in cases),
                "max": max(len(eligible_items(case)) for case in cases),
            },
        },
        "controls": controls,
        "engine_runs": {},
        "notes": [
            "Shared banks contain every record of the type; keys and memory ids are case-prefixed.",
            "Candidate hits outside the request scope/visibility/time window are filtered before scoring.",
            "first_k uses the seeded insertion order and no query understanding; lexical uses token overlap only.",
            "hit_at_5 is a candidate hit; evidence_hit_at_5 additionally requires every required source and no prohibited citation.",
            "The shared set is a discrimination stress set, not the frozen v4 acceptance set.",
        ],
    }
    if not args.controls_only:
        engine = run_engine(args, manifest, banks, cases)
        report["engine_runs"][args.reranker_label] = engine
        report["ok"] = engine["ok"]
        hindsight_hit5 = engine["overall"][args.budgets[0]]["hit_at_5"]
        control_hit5 = controls["first_k"]["overall"]["hit_at_5"]
        report["discrimination"] = {
            "hindsight_hit_at_5": hindsight_hit5,
            "hindsight_evidence_hit_at_5": engine["overall"][args.budgets[0]]["evidence_hit_at_5"],
            "first_k_hit_at_5": control_hit5,
            "first_k_evidence_hit_at_5": controls["first_k"]["overall"]["evidence_hit_at_5"],
            "lexical_hit_at_5": controls["lexical"]["overall"]["hit_at_5"],
            "lexical_evidence_hit_at_5": controls["lexical"]["overall"]["evidence_hit_at_5"],
            "hindsight_beats_first_k": hindsight_hit5["passed"] > control_hit5["passed"],
            "hindsight_beats_lexical": hindsight_hit5["passed"] > controls["lexical"]["overall"]["hit_at_5"]["passed"],
        }
    else:
        report["ok"] = True
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "cases": len(cases), "controls": {name: value["overall"]["hit_at_5"] for name, value in controls.items()}, "output": str(args.output)}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

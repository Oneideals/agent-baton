#!/usr/bin/env python3
"""Opt-in synthetic scalar/file-location evidence evaluation; no paid LLM calls.

Offline: check the grammar against all current fixture sources, NOT retrieval.
--live: compare ungated fusion and evidence-gated fusion on the SAME candidates.
No score tuning, production integration, or real memory import.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
import tempfile

from baton_evidence import check
from hindsight_recall_poc import BackendError, DATASET, LocalHindsight, evaluate, make_fixture, metrics

EVIDENCE_DATASET = DATASET.with_name("hindsight_evidence.json")
PATH_DATASET = DATASET.with_name("hindsight_path_evidence.json")


def load_dataset(kind="scalar"):
    if kind not in ("scalar", "paths", "all"):
        raise ValueError("dataset must be scalar, paths or all")
    base = json.loads(DATASET.read_text(encoding="utf-8"))
    selected = ([EVIDENCE_DATASET] if kind == "scalar" else [PATH_DATASET] if kind == "paths"
                else [EVIDENCE_DATASET, PATH_DATASET])
    fixtures = [json.loads(path.read_text(encoding="utf-8")) for path in selected]
    return {"version": 1, "dataset_kind": kind,
            "description": "; ".join(fixture["description"] for fixture in fixtures),
            "memories": [*base["memories"], *[memory for fixture in fixtures for memory in fixture["extra_memories"]]],
            "cases": [case for fixture in fixtures for case in fixture["cases"]]}


def value_metrics(rows):
    """Exact attribute/value AND expected source; empty output is not a positive hit."""
    positives = [row for row in rows if row["relevant"]]
    negatives = [row for row in rows if not row["relevant"]]
    exact, answered, unsupported = 0, 0, 0
    for row in rows:
        result = row.get("evidence_check") or {}
        proofs = result.get("proofs", [])
        output = row.get("fused") or []
        if output:
            answered += 1
        if not row["relevant"]:
            unsupported += bool(output)
            continue
        expected = row["expected_values"]
        values = {attribute: {p["value"] for p in proofs if p["attribute"] == attribute}
                  for attribute in expected}
        units = all(p["unit"] == {"timeout": "seconds", "file_path": "path"}.get(p["attribute"], "integer")
                    for p in proofs)
        sources = {p["memory_key"] for p in proofs}
        exact += bool(output and result.get("status") == "supported" and units
                      and set(output) <= set(row["relevant"]) and sources == set(output)
                      and set(p["attribute"] for p in proofs) == set(expected)
                      and all(values[attr] == {value} for attr, value in expected.items()))
    return {"positive_cases": len(positives), "no_answer_cases": len(negatives),
            "exact_value_cases": exact,
            "exact_value_recall": exact / len(positives) if positives else None,
            "answered_cases": answered,
            "unsupported_answer_cases": unsupported,
            "unsupported_answer_rate": unsupported / len(negatives) if negatives else None,
            "abstained_no_answer_cases": len(negatives) - unsupported}


def canonical_checks(dataset):
    """Full-source grammar/lifecycle check; explicitly not a retrieval metric."""
    with tempfile.TemporaryDirectory(prefix="baton-evidence-fixture-") as directory:
        store, projects = make_fixture(pathlib.Path(directory), dataset)
        rows = []
        for case in dataset["cases"]:
            sources = store.active_memories(project=projects.get(case["project"]))
            result = check(case["query"], sources)
            by_id = {event["id"]: event for event in sources}
            for proof in result["proofs"]:
                assert proof["quote"] == by_id[proof["source_id"]]["summary"][proof["start"]:proof["end"]]
            rows.append({**case, "evidence_check": result,
                         "fused": [by_id[sid]["memory_key"] for sid in result["allowed_ids"]]})
        return {"mode": "all_current_fixture_sources_not_retrieval", "metrics": value_metrics(rows), "cases": rows}


def run(dataset, client=None, limit=5):
    canonical = canonical_checks(dataset)
    experiment = evaluate(dataset, client, limit, require_evidence=True)
    complete = experiment["semantic_evaluation_complete"]
    live_values = value_metrics(experiment["cases"]) if complete else None
    ungated = metrics(experiment["cases"], "ungated", limit) if complete else None
    # Fixed synthetic acceptance bar, not a calibrated production threshold.
    accepted = (live_values["exact_value_recall"] == 1
                and live_values["unsupported_answer_cases"] == 0) if complete else None
    return {"mode": "live" if client else "offline_grammar_only", "synthetic_only": True,
            "dataset_sha256": hashlib.sha256(json.dumps(dataset, sort_keys=True,
                                                        ensure_ascii=False).encode()).hexdigest(),
            "semantic_evaluation_complete": complete, "accepted_on_synthetic_fixture": accepted,
            "production_ready": False,
            "acceptance_bar": {"exact_value_recall": 1, "unsupported_answer_cases": 0},
            "dataset_kind": dataset.get("dataset_kind", "custom"),
            "limitations": ["Bounded scalar/file-location grammar, not general answerability or entity resolution.",
                            "Paths are text claims only; existence, containment and filesystem safety are not checked.",
                            "Algorithms and other concrete details are not covered.",
                            "Authored synthetic regression set, not an unseen production benchmark.",
                            "All-current-source scan is PoC-only and has not been scaled.",
                            "Ungated nonempty retrieval measures unsafe answer candidates, not generated answers."],
            "canonical_source_check": canonical, "live_value_metrics": live_values,
            "ungated_fusion_metrics": ungated, "experiment": experiment}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use loopback no-LLM service; create fresh synthetic banks")
    parser.add_argument("--url", default="http://127.0.0.1:18888")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--dataset", choices=("scalar", "paths", "all"), default="scalar")
    parser.add_argument("--output", type=pathlib.Path, help="Create JSON; refuse overwrite")
    args = parser.parse_args(argv)
    if args.top_k <= 0:
        parser.error("--top-k must be positive")
    try:
        client = LocalHindsight(args.url, args.timeout) if args.live else None
        report = run(load_dataset(args.dataset), client, args.top_k)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as output:
                output.write(text)
        print(text, end="")
        if args.live and not report["semantic_evaluation_complete"]:
            return 1
        return 2 if report["accepted_on_synthetic_fixture"] is False else 0
    except (BackendError, OSError, ValueError) as exc:
        print(f"Evidence PoC failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

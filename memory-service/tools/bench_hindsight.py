#!/usr/bin/env python3
"""Run the frozen 320-case retrieval set against an isolated Hindsight API.

This harness measures the engine layer only: real local embeddings and reranker,
chunk-only retain (no LLM extraction).  Governance statuses such as
``insufficient_evidence`` and ``conflict`` are recorded but not scored, because
they belong to the Memory Service layer.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import statistics
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Iterable

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_EVAL = ROOT / "eval" / "v4"


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def eligible_items(case: dict) -> list[dict]:
    """Bi-temporal + scope + visibility filter used before the engine sees a case."""
    request = case["request"]
    as_of = parse_time(request["as_of"])
    scopes = {(s["tenant_id"], s["scope_id"], s["scope_type"]) for s in request["scopes"]}
    can_read_private = bool(request.get("viewer", {}).get("can_read_private"))
    # An instant query includes the valid_to instant; a date-intent query
    # starts after that instant's boundary.  This is why the same as_of can
    # answer the old revision for an instant query and be empty for a date
    # query when the successor is not recorded yet.
    date_intent = request.get("time_intent") == "date"
    eligible = []
    for item in case["corpus"]:
        scope = (item["scope"]["tenant_id"], item["scope"]["scope_id"], item["scope"]["scope_type"])
        if scope not in scopes:
            continue
        if item["status"] not in {"active", "superseded"}:
            continue
        if item["visibility"] == "private" and not can_read_private:
            continue
        if parse_time(item["recorded_at"]) > as_of:
            continue
        if parse_time(item["valid_from"]) > as_of:
            continue
        if item["valid_to"] is not None:
            valid_to = parse_time(item["valid_to"])
            if as_of > valid_to or (date_intent and as_of == valid_to):
                continue
        eligible.append(item)
    return eligible


def normalize_results(raw: list[dict]) -> list[dict]:
    hits = []
    for item in raw:
        metadata = item.get("metadata") or {}
        memory_id = metadata.get("memory_id")
        revision = metadata.get("revision")
        if memory_id is None or revision is None:
            document_id = item.get("document_id") or ""
            if "__r" in document_id:
                memory_id, revision = document_id.rsplit("__r", 1)
        try:
            revision = int(revision)
        except (TypeError, ValueError):
            continue
        scores = item.get("scores") or {}
        hits.append(
            {
                "memory_id": memory_id,
                "revision": revision,
                "source_id": metadata.get("source_id"),
                "text": item.get("text") or "",
                "score": scores.get("final"),
                "reranker": scores.get("reranker"),
                "semantic": scores.get("semantic"),
                "keyword": scores.get("keyword"),
            }
        )
    return hits


def score_case(case: dict, hits: list[dict]) -> dict:
    truth = case["truth"]
    evidence = case.get("evidence", {})
    top = hits[:5]
    pairs = [(hit["memory_id"], hit["revision"]) for hit in top]
    answer_pairs = [(answer["memory_id"], answer["revision"]) for answer in truth["answers"]]
    eligible = eligible_items(case)
    answerable = bool(answer_pairs)

    # Hit@K is only defined for answerable cases.  Abstain, conflict and
    # status-only cases are reported separately instead of silently counting as
    # failed retrievals.
    if answerable:
        hit_at_1 = all(pair in pairs[:1] for pair in answer_pairs)
        hit_at_5 = all(pair in pairs for pair in answer_pairs)
    else:
        hit_at_1 = None
        hit_at_5 = None

    returned_sources = [hit["source_id"] for hit in top if hit["source_id"]]
    allowed = set(evidence.get("allowed_source_ids", []))
    required = set(evidence.get("required_source_ids", []))
    prohibited = set(evidence.get("prohibited_source_ids", []))
    required_missing = sorted(required - set(returned_sources))
    prohibited_hits = sorted(prohibited & set(returned_sources))

    citation_prohibited: list[str] = []
    answer_text_ok: bool | None = None
    answer_evidence_ok: bool | None = None
    if answerable:
        answer_sources = {
            hit["source_id"]
            for hit in top
            if (hit["memory_id"], hit["revision"]) in answer_pairs and hit["source_id"]
        }
        citation_prohibited = sorted(prohibited & answer_sources)
        # "Evidence hit" means the answer is present and every required bridge
        # source is present; an unrelated prohibited candidate elsewhere in the
        # top-5 is a separate "clean top-5" concern (evidence_ok), not a missing
        # answer citation.
        answer_evidence_ok = (
            not required_missing
            and not citation_prohibited
            and answer_sources <= allowed
        )
        evidence_ok = answer_evidence_ok and not prohibited_hits
        checks = []
        for answer in truth["answers"]:
            matching = [
                hit
                for hit in top
                if hit["memory_id"] == answer["memory_id"] and hit["revision"] == answer["revision"]
            ]
            if not matching:
                checks.append(False)
                continue
            text = matching[0]["text"]
            checks.append(
                all(phrase in text for phrase in answer.get("required_phrases", []))
                and not any(phrase in text for phrase in answer.get("forbidden_phrases", []))
            )
        answer_text_ok = all(checks)
    else:
        # With no citation answer, a prohibited candidate is still a privacy
        # failure even if it is not the row the service would quote.
        evidence_ok = not prohibited_hits

    forbidden_revived = [
        phrase
        for answer in truth["answers"]
        for phrase in answer.get("forbidden_phrases", [])
        if any(phrase in hit["text"] for hit in top)
    ]

    # Candidate hit is not the same as an answer with complete evidence.  Keep
    # both so a shared-corpus report cannot silently turn a missing bridge
    # source into an evidence-complete hit.
    if answerable:
        evidence_hit_at_1 = bool(hit_at_1 and answer_evidence_ok)
        evidence_hit_at_5 = bool(hit_at_5 and answer_evidence_ok)
    else:
        evidence_hit_at_1 = None
        evidence_hit_at_5 = None

    # The engine is a candidate generator, not the governor.  Its only
    # decidable status is "empty" when nothing is eligible in scope at all.
    # When eligible distractors exist, empty vs insufficient_evidence is a
    # service-layer decision and is not scored here.
    engine_status = "empty" if not hits else "candidates"
    status_applicable = truth["status"] == "empty" and not eligible
    status_match = (engine_status == "empty") if status_applicable else None

    conflict_expected: list[tuple[str, int]] = []
    conflict_ok = None
    if truth["status"] == "conflict":
        keys = set(truth.get("conflict_keys", []))
        conflict_expected = [
            (item["memory_id"], item["revision"])
            for item in eligible
            if item.get("key") in keys
        ]
        conflict_ok = all(pair in pairs for pair in conflict_expected)

    abstain_clean = None
    if truth["abstain"]:
        abstain_clean = not top

    if answerable:
        truth_class = "answerable"
    elif truth["status"] == "conflict":
        truth_class = "conflict"
    elif truth["status"] == "insufficient_evidence":
        truth_class = "abstain_insufficient_evidence"
    elif truth["status"] == "empty":
        truth_class = "abstain_empty"
    else:
        truth_class = f"status_{truth['status']}"

    return {
        "id": case["id"],
        "type": case["type"],
        "truth_class": truth_class,
        "eligible_count": len(eligible),
        "candidate_count": len(hits),
        "answer_pairs": answer_pairs,
        "top_pairs": pairs,
        "hit_at_1": hit_at_1,
        "hit_at_5": hit_at_5,
        "evidence_hit_at_1": evidence_hit_at_1,
        "evidence_hit_at_5": evidence_hit_at_5,
        "status_engine": engine_status,
        "status_expected": truth["status"],
        "status_applicable": status_applicable,
        "status_match": status_match,
        "conflict_ok": conflict_ok,
        "conflict_expected": [f"{m}@r{r}" for m, r in conflict_expected],
        "abstain_clean": abstain_clean,
        "evidence_ok": evidence_ok,
        "answer_evidence_ok": answer_evidence_ok,
        "required_missing": required_missing,
        "prohibited_hits": prohibited_hits,
        "citation_prohibited": citation_prohibited,
        "answer_text_ok": answer_text_ok,
        "forbidden_revived": forbidden_revived,
    }


class Client:
    def __init__(self, base_url: str, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, payload: dict | None = None) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc

    def create_bank(self, bank: str) -> None:
        try:
            self._call("PUT", f"/v1/default/banks/{bank}", {})
        except RuntimeError as exc:
            if "HTTP 409" not in str(exc):
                raise

    def retain(self, bank: str, items: list[dict]) -> Any:
        return self._call("POST", f"/v1/default/banks/{bank}/memories", {"items": items, "async": False})

    def recall(self, bank: str, payload: dict) -> Any:
        return self._call("POST", f"/v1/default/banks/{bank}/memories/recall", payload)

    def drop_bank(self, bank: str) -> None:
        self._call("DELETE", f"/v1/default/banks/{bank}")


def to_memory_item(item: dict) -> dict:
    return {
        "content": item["text"],
        "document_id": f"{item['memory_id']}__r{item['revision']}",
        "timestamp": item["event_time"],
        "metadata": {
            "memory_id": item["memory_id"],
            "revision": str(item["revision"]),
            "source_id": item["source_id"],
        },
    }


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def aggregate(rows: Iterable[dict]) -> dict:
    rows = list(rows)
    def rate(key: str) -> dict:
        applicable = [row for row in rows if row.get(key) is not None]
        passed = [row for row in applicable if row[key]]
        return {"passed": len(passed), "applicable": len(applicable)}

    by_class = {
        name: sum(1 for row in rows if row.get("truth_class") == name)
        for name in sorted({row.get("truth_class") for row in rows if row.get("truth_class")})
    }
    return {
        "cases": len(rows),
        "truth_classes": by_class,
        "hit_at_1": rate("hit_at_1"),
        "hit_at_5": rate("hit_at_5"),
        "evidence_hit_at_1": rate("evidence_hit_at_1"),
        "evidence_hit_at_5": rate("evidence_hit_at_5"),
        "status_match": rate("status_match"),
        "conflict_ok": rate("conflict_ok"),
        "abstain_clean": rate("abstain_clean"),
        "evidence_ok": rate("evidence_ok"),
        "answer_text_ok": rate("answer_text_ok"),
        "forbidden_revived": sum(1 for row in rows if row["forbidden_revived"]),
        "prohibited_candidates": sum(1 for row in rows if row["prohibited_hits"]),
        "citation_prohibited": sum(1 for row in rows if row["citation_prohibited"]),
    }


def run(args: argparse.Namespace) -> dict:
    eval_dir = pathlib.Path(args.eval_dir).resolve()
    manifest = json.loads((eval_dir / "manifest.json").read_text(encoding="utf-8"))
    case_paths = [eval_dir / item["path"] for item in manifest["files"]]
    cases = [json.loads(line) for path in case_paths for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.limit:
        cases = cases[: args.limit]

    client = Client(args.base_url, args.timeout)
    results: dict[str, list[dict]] = {budget: [] for budget in args.budgets}
    timings: dict[str, list[float]] = {"index_ms": [], "recall_ms": []}
    failures: list[dict] = []

    dataset_tag = manifest["dataset_sha256"][:8]
    for index, case in enumerate(cases, 1):
        bank = f"{args.bank_prefix}-{dataset_tag}-{case['id'].replace('_', '-')}"
        eligible = eligible_items(case)
        try:
            if args.reset_banks:
                try:
                    client.drop_bank(bank)
                except RuntimeError:
                    pass
            client.create_bank(bank)
            if eligible:
                started = time.perf_counter()
                client.retain(bank, [to_memory_item(item) for item in eligible])
                timings["index_ms"].append((time.perf_counter() - started) * 1000)
            else:
                timings["index_ms"].append(0.0)
            for budget in args.budgets:
                payload = {
                    "query": case["request"]["query"],
                    "budget": budget,
                    "max_tokens": args.max_tokens,
                    "query_timestamp": case["request"]["as_of"],
                    "include": {"entities": None, "chunks": None},
                }
                started = time.perf_counter()
                response = client.recall(bank, payload)
                timings["recall_ms"].append((time.perf_counter() - started) * 1000)
                hits = normalize_results(response.get("results", []))
                row = score_case(case, hits)
                row["budget"] = budget
                row["eligible_count"] = len(eligible)
                row["returned"] = [
                    f"{hit['memory_id']}@r{hit['revision']}" for hit in hits[:5]
                ]
                results[budget].append(row)
            if args.drop_banks:
                client.drop_bank(bank)
        except Exception as exc:  # noqa: BLE001 - record and continue the run
            failures.append({"case": case["id"], "budget": None, "error": str(exc)})
        if args.progress and index % args.progress == 0:
            print(f"progress {index}/{len(cases)}", flush=True)

    by_type = {}
    for budget in args.budgets:
        rows = results[budget]
        by_type[budget] = {
            type_name: aggregate(row for row in rows if row["type"] == type_name)
            for type_name in sorted({row["type"] for row in rows})
        }

    recall_values = timings["recall_ms"]
    index_values = timings["index_ms"]
    report = {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "dataset": {
            "name": manifest.get("name"),
            "dataset_sha256": manifest.get("dataset_sha256"),
            "source_dataset_sha256": manifest.get("source_dataset_sha256"),
            "identity_version": manifest.get("identity_version")
            or next((case.get("identity_version") for case in cases), None),
            "cases_in_manifest": manifest.get("total_cases"),
            "cases_run": len(cases),
        },
        "engine": {
            "mode": "chunk-only (LLM provider none)",
            "embeddings": args.embeddings_label,
            "reranker": args.reranker_label,
            "budgets": args.budgets,
            "max_tokens": args.max_tokens,
        },
        "ok": not failures,
        "failures": failures,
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
        "notes": [
            "Chunk-only mode: no LLM extraction, observation, consolidation or reflect.",
            "Hit@1 and Hit@5 are scored only on answerable cases; abstain and conflict cases are separate.",
            "The engine only generates candidates. Empty vs insufficient_evidence and conflict are service-layer decisions.",
            "status_match is applicable only when truth is empty and nothing is eligible in scope; a ranker cannot decide an empty result when distractors exist.",
            "Each case uses its own dataset-tagged bank; the bank is reset before indexing to avoid stale documents.",
            "Only bi-temporally eligible, visible, in-scope items are indexed.",
            "Hit@5 uses the first five returned results.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "cases": len(cases),
                "recall_p50_ms": report["timings_ms"]["recall"]["p50"],
                "recall_p95_ms": report["timings_ms"]["recall"]["p95"],
                "output": str(args.output),
            }
        )
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8899")
    parser.add_argument("--eval-dir", default=str(DEFAULT_EVAL))
    parser.add_argument("--budgets", default="low,mid,high")
    parser.add_argument("--max-tokens", type=int, default=2048)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--bank-prefix", default="m0-eval")
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--reset-banks", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--drop-banks", action="store_true")
    parser.add_argument("--progress", type=int, default=40)
    parser.add_argument("--embeddings-label", default="intfloat/multilingual-e5-small ONNX")
    parser.add_argument("--reranker-label", default="hindsight-ai/hs-rerank-1 ONNX")
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "hindsight-retrieval-v4.json")
    args = parser.parse_args(argv)
    args.budgets = [item.strip() for item in args.budgets.split(",") if item.strip()]
    report = run(args)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

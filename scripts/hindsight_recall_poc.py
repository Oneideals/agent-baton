#!/usr/bin/env python3
"""Opt-in synthetic Recall experiment; does not change BATON's production paths.

Default: offline BATON baseline. --live: seed fresh, no-LLM banks on loopback,
compare baseline / Hindsight / RRF fusion. No real user memory is loaded.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import math
import pathlib
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store  # noqa: E402
from baton_evidence import check as check_evidence  # noqa: E402
from baton_topic import check as check_topic  # noqa: E402

DATASET = ROOT / "tests" / "fixtures" / "hindsight_recall.json"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class BackendError(RuntimeError):
    """Unavailable or invalid experimental backend; never suppress silently."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BackendError("HTTP redirects are disabled")


class LocalHindsight:
    def __init__(self, url: str, timeout: float = 10):
        parsed = urllib.parse.urlsplit(url)
        try:
            local = ipaddress.ip_address(parsed.hostname or "").is_loopback
            port = parsed.port
        except ValueError:
            local, port = False, None
        if (parsed.scheme != "http" or not local or port is None
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("URL must be plain HTTP on a numeric loopback address with a port")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        self.url, self.timeout = url.rstrip("/"), timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, method: str, path: str, body=None):
        payload = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=payload, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise BackendError("response exceeds size limit")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise BackendError("response must be a JSON object")
            return result
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # Do not include server response bodies or potentially sensitive URLs.
            raise BackendError(f"Hindsight request failed ({type(exc).__name__})") from exc

    @staticmethod
    def bank_path(bank):
        return "/v1/default/banks/" + urllib.parse.quote(bank, safe="")

    def seed(self, bank, events):
        path = self.bank_path(bank)
        self.request("PUT", path, {"name": "BATON synthetic Recall PoC"})
        config = self.request("PATCH", path + "/config", {"updates": {
            "retain_extraction_mode": "chunks", "enable_observations": False,
        }}).get("config", {})
        if (config.get("retain_extraction_mode") != "chunks"
                or config.get("enable_observations") is not False):
            raise BackendError("no-LLM bank configuration was not confirmed")
        items = [{"content": e["summary"], "document_id": "baton-" + e["id"],
                  "metadata": {"baton_source_id": e["id"], "baton_key": e["memory_key"]}}
                 for e in events]
        if items:
            response = self.request("POST", path + "/memories", {"items": items, "async": False})
            if response.get("success") is not True:
                raise BackendError("synchronous retain did not confirm success")

    def recall(self, bank, query):
        response = self.request("POST", self.bank_path(bank) + "/memories/recall",
                                {"query": query, "budget": "low", "max_tokens": 4096})
        results = response.get("results")
        if not isinstance(results, list) or any(not isinstance(r, dict) for r in results):
            raise BackendError("recall results must be a list of objects")
        return results


def rrf(*rankings, k=60):
    """Fuse by source ID, giving duplicate chunks only one vote per ranking."""
    scores, first = {}, {}
    for ranking in rankings:
        seen = set()
        for source_id in ranking:
            if source_id in seen:
                continue
            seen.add(source_id)
            first.setdefault(source_id, len(first))
            scores[source_id] = scores.get(source_id, 0) + 1 / (k + len(seen))
    return sorted(scores, key=lambda source_id: (-scores[source_id], first[source_id]))


def validated_sources(results, allowed):
    """Only current eligible source IDs survive. Backend text is never injected."""
    ids, rejected = [], 0
    for result in results:
        metadata = result.get("metadata")
        source_id = metadata.get("baton_source_id") if isinstance(metadata, dict) else None
        if not isinstance(source_id, str) or source_id not in allowed:
            rejected += 1
        elif source_id not in ids:
            ids.append(source_id)
    return ids, rejected


def literal_lookup_ids(query, baseline):
    """Only explicit Key/ASCII token lookups, never arbitrary natural-language hits."""
    term = query.strip().casefold()
    if not term or not (all(e.get("memory_key", "").casefold() == term for e in baseline)
                        or re.fullmatch(r"[a-z0-9_./:=+-]{2,}", term)):
        return []
    pattern = re.compile(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])")
    return [e["id"] for e in baseline if e.get("memory_key", "").casefold() == term
            or pattern.search((e.get("summary", "") + " " + e.get("memory_key", "")).casefold())]


def rank_candidates(baseline_ids, candidate_scores, limit=5, min_score=None, score_field="reranker",
                    min_margin=None, literal_ids=()):
    """One gate for BOTH rankings: RRF/lexical hits must not bypass abstention."""
    if score_field not in ("reranker", "semantic"):
        raise ValueError("score_field must be reranker or semantic")
    if min_score is not None and (isinstance(min_score, bool) or not isinstance(min_score, (int, float))
                                  or not math.isfinite(min_score) or not 0 <= min_score <= 1):
        raise ValueError("min_score must be finite and between zero and one")
    if min_margin is not None:
        if (isinstance(min_margin, bool) or not isinstance(min_margin, (int, float))
                or not math.isfinite(min_margin) or not 0 <= min_margin <= 1 or min_score is None):
            raise ValueError("margin must be in [0, 1] and requires a score cutoff")
        for values in candidate_scores.values():
            for field in ("semantic", score_field):
                value = values.get(field)
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                        or not math.isfinite(value) or not 0 <= value <= 1):
                    raise BackendError("margin gate requires finite normalized model scores")
        by_semantic = sorted(candidate_scores, key=lambda sid: -candidate_scores[sid]["semantic"])
        primary = []
        if by_semantic:
            best = by_semantic[0]
            runner_up = candidate_scores[by_semantic[1]]["semantic"] if len(by_semantic) > 1 else 0
            gap = candidate_scores[best]["semantic"] - runner_up
            if gap >= min_margin and candidate_scores[best][score_field] >= min_score:
                primary = [best]
        # Explicit literal lookups are independently supported by BATON's current source.
        # Natural-language lexical matches cannot bypass the abstention gate.
        literals = [sid for sid in baseline_ids if sid in literal_ids]
        return primary, rrf(literals, primary)[:limit]
    accepted = []
    for sid, scores in candidate_scores.items():
        if min_score is not None:
            relevance = scores.get(score_field)
            if (isinstance(relevance, bool) or not isinstance(relevance, (int, float))
                    or not math.isfinite(relevance) or not 0 <= relevance <= 1):
                raise BackendError("threshold requires finite normalized relevance scores")
            if relevance < min_score:
                continue
        accepted.append(sid)
    semantic = sorted(accepted, key=lambda sid: -candidate_scores[sid]["final"])
    lexical = baseline_ids if min_score is None else [sid for sid in baseline_ids if sid in accepted]
    return semantic[:limit], rrf(lexical, semantic)[:limit]


def enhanced_recall(store, project, query, client, banks, projects, limit=5,
                    min_score=None, score_field="reranker", min_margin=None, require_evidence=False,
                    require_topic=False):
    baseline = store.recall(query, project=project, top_k=limit)
    eligible = {e["id"]: e for e in store.active_memories(project=project)}
    evidence = check_evidence(query, list(eligible.values())) if require_evidence else None
    topic = check_topic(query, list(eligible.values())) if require_topic else None
    # An intentional preflight abstention is not a backend outage. No semantic
    # request is needed when no CURRENT source can pass the applicable gates.
    permitted = set(eligible)
    for gate in (evidence, topic):
        if gate and gate["applicable"]:
            permitted &= set(gate["allowed_ids"])
    if require_topic and not permitted:
        if evidence and evidence["status"] == "supported":
            evidence["status"] = "filtered_by_retrieval"
            evidence["proofs"] = []
        return {"baseline": baseline, "hindsight": [], "fused": [], "fallback": False,
                "ungated_fused": None, "related": [], "rejected": 0,
                "candidate_scores": {}, "literal_ids": literal_lookup_ids(query, baseline),
                "evidence_check": evidence, "topic_check": topic,
                "evidence_filtered": 0, "threshold_filtered": 0, "abstained": True,
                "backend_skipped": True}
    selected = ["global"] + [name for name, p in projects.items() if p == project]
    scores, rejected = {}, 0
    try:
        for name in selected:
            # Validate against THIS bank, not just the union of allowed scopes.
            scope = None if name == "global" else str(projects[name])
            allowed = {sid for sid, e in eligible.items() if e.get("project") == scope}
            results = client.recall(banks[name], query)
            ids, dropped = validated_sources(results, allowed)
            rejected += dropped
            for result in results:
                metadata = result.get("metadata")
                sid = metadata.get("baton_source_id") if isinstance(metadata, dict) else None
                if not isinstance(sid, str) or sid not in ids:
                    continue
                score_data = result.get("scores")
                score = score_data.get("final") if isinstance(score_data, dict) else None
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    raise BackendError("eligible result lacks a finite final ranking score")
                # Same server/models for all banks. Bank-local ranks are NOT comparable:
                # RRF across banks would promote irrelevant #1s in tiny global banks.
                previous = scores.setdefault(sid, {})
                previous["final"] = max(previous.get("final", -math.inf), score)
                for field in ("reranker", "semantic"):
                    value = score_data.get(field)
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                        value = None
                    prior = previous.get(field)
                    previous[field] = max(prior, value) if prior is not None and value is not None else (
                        prior if value is None else value)
        literals = literal_lookup_ids(query, baseline)
        baseline_ids = [e["id"] for e in baseline]
        candidates = list(dict.fromkeys([*scores, *baseline_ids]))
        # All current scoped sources participate in conflict detection, even if the
        # backend omitted them. Only retrieved candidates can become answers.
        ranked_scores, ranked_baseline, ranked_literals = scores, baseline_ids, literals
        if require_topic or (evidence and evidence["applicable"]):
            allowed = permitted
            ranked_scores = {sid: values for sid, values in scores.items() if sid in allowed}
            ranked_baseline = [sid for sid in baseline_ids if sid in allowed]
            ranked_literals = [sid for sid in literals if sid in allowed]
        semantic, fused = rank_candidates(ranked_baseline, ranked_scores, limit, min_score,
                                         score_field, min_margin, ranked_literals)
        if evidence:
            evidence["proofs"] = [p for p in evidence["proofs"] if p["source_id"] in fused]
            if evidence["status"] == "supported" and not fused:
                evidence["status"] = "filtered_by_retrieval"
    except BackendError as exc:
        # Neither model faults nor lexical fallback may bypass either gate.
        fallback = baseline
        if require_topic or (evidence and evidence["applicable"]):
            fallback = [eligible[e["id"]] for e in baseline if e["id"] in permitted]
        if evidence:
            evidence["proofs"] = [p for p in evidence["proofs"] if p["source_id"] in {e["id"] for e in fallback}]
            if evidence["status"] == "supported" and not fallback:
                evidence["status"] = "filtered_by_retrieval"
        return {"baseline": baseline, "hindsight": None, "fused": fallback,
                "fallback": True, "error": str(exc), "rejected": rejected, "candidate_scores": {},
                "evidence_check": evidence, "topic_check": topic, "backend_skipped": False,
                "abstained": bool(not fallback and (require_topic or (evidence and evidence["applicable"])))}
    return {"baseline": baseline, "hindsight": [eligible[sid] for sid in semantic],
            "fused": [eligible[sid] for sid in fused], "fallback": False,
            "ungated_fused": [eligible[sid] for sid in rrf(baseline_ids, sorted(scores, key=lambda sid: -scores[sid]["final"]))[:limit]],
            "related": [eligible[sid] for sid in sorted(scores, key=lambda sid: -scores[sid]["final"])[:limit]],
            "rejected": rejected, "candidate_scores": scores, "literal_ids": literals,
            "evidence_check": evidence, "topic_check": topic, "backend_skipped": False,
            "topic_filtered": sum(sid not in topic["allowed_ids"] for sid in candidates) if topic else 0,
            "evidence_filtered": sum(sid not in evidence["allowed_ids"] for sid in candidates)
            if evidence and evidence["applicable"] else 0,
            "threshold_filtered": (len(ranked_scores) - len(semantic) if min_margin is not None else
                                   sum(s[score_field] < min_score for s in ranked_scores.values()))
            if min_score is not None else 0,
            "abstained": not fused and bool(require_topic or min_score is not None or (evidence and evidence["applicable"]))}


def make_fixture(directory, dataset):
    """Seed the dataset through the memory service, preserving its intent.

    Memory API v1 keeps one active revision per key/scope, so the dataset's
    legacy spellings map as: a repeated key revises the earlier value (the
    later one wins), and a ``superseded`` entry with no replacement is written
    and then revoked so it is absent from active reads.  ``verified`` and
    ``confidence`` are legacy fields the API rejects and this PoC never reads.
    """
    from baton_memory_port import make_port

    store = Store(directory / "store")
    projects = {}
    for name in sorted({m["project"] for m in dataset["memories"]} - {"global"}):
        path = directory / name
        path.mkdir()
        subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
        projects[name] = path.resolve()
    port = make_port(store)
    keys = [(m["project"], m["key"]) for m in dataset["memories"]]
    for index, memory in enumerate(dataset["memories"]):
        project = projects.get(memory["project"])
        event = store.remember(tool="poc", key=memory["key"], category="lesson", text=memory["text"],
                               project=project, private=memory.get("private", False),
                               expires_at=memory.get("expires_at"))
        retired = memory.get("status") == "superseded" and (memory["project"], memory["key"]) not in keys[index + 1:]
        if retired:
            response = port.client.revoke_memory(
                event["memory_id"],
                {"expected_revision": event["revision"], "reason": "poc fixture: superseded with no replacement"},
                idempotency_key="poc_" + uuid.uuid4().hex,
            )
            port._raise_for_response(response, operation="poc_revoke")
    return store, projects


def metrics(rows, mode, limit):
    if any(row[mode] is None or (mode != "baseline" and row["fallback"]) for row in rows):
        return None  # An outage must not look like a successful semantic evaluation.
    positives = [r for r in rows if r["relevant"]]
    negatives = [r for r in rows if not r["relevant"]]
    hits, reciprocal, precision = [], [], []
    for row in positives:
        expected, predicted = set(row["relevant"]), row[mode]
        hits.append(len(expected & set(predicted)) / len(expected))
        reciprocal.append(next((1 / (i + 1) for i, key in enumerate(predicted)
                                if key in expected), 0))
        precision.append(len(expected & set(predicted)) / limit)
    return {f"recall@{limit}": statistics.mean(hits) if hits else None,
            f"mrr@{limit}": statistics.mean(reciprocal) if reciprocal else None,
            f"precision@{limit}": statistics.mean(precision) if precision else None,
            "positive_cases": len(positives), "no_answer_cases": len(negatives),
            "no_answer_false_positive_rate": (sum(bool(r[mode]) for r in negatives) / len(negatives)
                                               if negatives else None)}


def percentile95(values):
    return sorted(values)[max(0, math.ceil(len(values) * .95) - 1)] if values else None


def evaluate(dataset, client=None, limit=5, min_score=None, score_field="reranker", min_margin=None,
             require_evidence=False, require_topic=False):
    with tempfile.TemporaryDirectory(prefix="baton-recall-fixture-") as temp:
        store, projects = make_fixture(pathlib.Path(temp), dataset)
        banks, bank_configs, server_version = {}, {}, None
        if client is not None:
            server_version = client.request("GET", "/v1/version").get("api_version")
            if not isinstance(server_version, str):
                raise BackendError("server version was not confirmed")
            # Fresh run-owned banks: never overwrite/delete an existing user's bank.
            prefix = "baton-poc-" + uuid.uuid4().hex
            for name in ["global", *projects]:
                banks[name] = prefix + "-" + name
                memories = store.active_memories(project=projects.get(name))
                scope = None if name == "global" else str(projects[name])
                selected = [e for e in memories if e.get("project") == scope]
                client.seed(banks[name], selected)
                bank_configs[name] = {"bank_id": banks[name], "seeded_memories": len(selected)}
        rows, baseline_ms, enhanced_ms = [], [], []
        for case in dataset["cases"]:
            project = projects.get(case["project"])
            started = time.perf_counter()
            baseline = store.recall(case["query"], project=project, top_k=limit)
            baseline_ms.append((time.perf_counter() - started) * 1000)
            result = {"baseline": baseline, "hindsight": None, "fused": None,
                      "fallback": False, "rejected": 0}
            elapsed = None
            if client is not None:
                started = time.perf_counter()
                result = enhanced_recall(store, project, case["query"], client, banks, projects, limit,
                                         min_score, score_field, min_margin, require_evidence, require_topic)
                elapsed = (time.perf_counter() - started) * 1000
                enhanced_ms.append(elapsed)
            active = {e["id"]: e for e in store.active_memories(project=project)}
            rows.append({**case, **{mode: None if result[mode] is None else
                                   [e["memory_key"] for e in result[mode]]
                                   for mode in ("baseline", "hindsight", "fused")},
                         "scores": {active[sid]["memory_key"]: values
                                    for sid, values in result.get("candidate_scores", {}).items()},
                         "literal_ids": [active[sid]["memory_key"] for sid in result.get("literal_ids", [])],
                         "fallback": result["fallback"], "rejected": result["rejected"],
                         "abstained": result.get("abstained", False),
                         "threshold_filtered": result.get("threshold_filtered", 0),
                         "evidence_check": result.get("evidence_check"),
                         "evidence_filtered": result.get("evidence_filtered", 0),
                         "related": [e["memory_key"] for e in result.get("related", [])],
                         "ungated": [e["memory_key"] for e in result["ungated_fused"]]
                         if result.get("ungated_fused") is not None else None,
                         "backend_skipped": result.get("backend_skipped", False),
                         "topic_check": result.get("topic_check"),
                         "error": result.get("error"), "enhanced_ms": elapsed})
        summary = {mode: metrics(rows, mode, limit) for mode in ("baseline", "hindsight", "fused")}
        group_metrics = {group: {mode: metrics([r for r in rows if r["group"] == group], mode, limit)
                                for mode in summary} for group in sorted({r["group"] for r in rows})}
        complete = client is not None and not any(r["fallback"] for r in rows)
        improvement = (summary["fused"][f"recall@{limit}"] > summary["baseline"][f"recall@{limit}"]
                       if complete else None)
        return {"mode": "live" if client else "baseline_only", "synthetic_only": True,
                "dataset_sha256": hashlib.sha256(json.dumps(dataset, sort_keys=True,
                                                             ensure_ascii=False).encode()).hexdigest(),
                "semantic_evaluation_complete": complete, "recall_improved": improvement,
                "limitations": ["Small authored dataset; no held-out production evidence.",
                                "Chunks mode does not evaluate LLM extraction, graph reasoning or Reflect.",
                                "Score cutoffs are not calibrated probabilities or proof of answerability.",
                                "Latency includes HTTP, local source validation and per-scope bank calls."],
                "require_evidence": require_evidence, "require_topic": require_topic,
                "threshold": {"min_score": min_score, "score_field": score_field, "min_margin": min_margin},
                "server_version": server_version, "banks": bank_configs,
                "metrics": summary, "groups": group_metrics,
                "latency_ms": {"baseline_median": statistics.median(baseline_ms),
                               "baseline_p95": percentile95(baseline_ms),
                               "enhanced_median": statistics.median(enhanced_ms) if enhanced_ms else None,
                               "enhanced_p95": percentile95(enhanced_ms)}, "cases": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Use local no-LLM Hindsight; creates synthetic banks")
    parser.add_argument("--url", default="http://127.0.0.1:18888")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--min-score", type=float, help="Opt-in cutoff applied to both semantic and fused results")
    parser.add_argument("--score-field", choices=("reranker", "semantic"), default="reranker")
    parser.add_argument("--min-margin", type=float, help="Require a semantic lead; return one supported candidate")
    parser.add_argument("--require-evidence", action="store_true", help="Require explicit source proof for scalar values and file locations")
    parser.add_argument("--require-topic", action="store_true", help="Require conservative bilingual source topic overlap; not answer proof")
    parser.add_argument("--output", type=pathlib.Path, help="Create JSON report; refuse to overwrite")
    args = parser.parse_args(argv)
    if args.top_k <= 0:
        parser.error("--top-k must be positive")
    try:
        dataset = json.loads(DATASET.read_text(encoding="utf-8"))
        client = LocalHindsight(args.url, args.timeout) if args.live else None
        rank_candidates([], {}, args.top_k, args.min_score, args.score_field, args.min_margin)
        report = evaluate(dataset, client, args.top_k, args.min_score, args.score_field, args.min_margin,
                          args.require_evidence, args.require_topic)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(text)
        print(text, end="")
        return 1 if args.live and not report["semantic_evaluation_complete"] else 0
    except (BackendError, OSError, ValueError) as exc:
        print(f"PoC failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

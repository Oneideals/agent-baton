#!/usr/bin/env python3
"""Calibrate an opt-in abstention gate on synthetic data, then freeze and test.

No paid model calls. Default is offline baseline only. Never selects thresholds
using holdout labels. Both lexical and semantic branches pass the SAME gate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sys

import hindsight_recall_poc as recall

SPLITS = recall.ROOT / "tests" / "fixtures" / "hindsight_abstention.json"


def gated_rows(rows, threshold, score_field, limit=5, min_margin=None):
    gated = []
    for row in rows:
        if row["fallback"]:
            raise recall.BackendError("cannot calibrate on fallback results")
        semantic, fused = recall.rank_candidates(row["baseline"], row["scores"], limit,
                                                threshold, score_field, min_margin, row.get("literal_ids", []))
        gated.append({**row, "hindsight": semantic, "fused": fused, "abstained": not fused})
    return gated


def choose_threshold(calibration_rows, limit=5, min_recall=.75, with_margin=False):
    """Safety first: zero observed calibration false positives, then best recall.

The recall floor prevents treating a trivial reject-everything gate as success.
If no cutoff meets it, return a diagnostic candidate with qualified=False.
"""
    if not 0 < min_recall <= 1:
        raise ValueError("minimum recall must be greater than zero and at most one")
    if not any(r["relevant"] for r in calibration_rows) or not any(not r["relevant"] for r in calibration_rows):
        raise ValueError("calibration needs both answerable and unanswerable cases")
    if with_margin:
        semantic_values = [s.get("semantic") for row in calibration_rows for s in row["scores"].values()]
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or not 0 <= v <= 1 for v in semantic_values):
            raise recall.BackendError("margin calibration requires finite semantic scores")
    candidates = []
    for field in ("reranker", "semantic"):
        values = [s.get(field) for row in calibration_rows for s in row["scores"].values()]
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or not 0 <= v <= 1 for v in values):
            continue  # Cannot calibrate an unavailable/invalid score channel.
        thresholds = sorted({0., 1., *[math.nextafter(v, math.inf) for v in values if v < 1.]})
        margins = [None]
        if with_margin:
            gaps = []
            for row in calibration_rows:
                semantic = sorted([s.get("semantic") for s in row["scores"].values()], reverse=True)
                if semantic:
                    gaps.append(semantic[0] - (semantic[1] if len(semantic) > 1 else 0))
            margins = sorted({0., *[math.nextafter(g, math.inf) for g in gaps if g < 1.]})
        for cutoff in thresholds:
            for margin in margins:
                rows = gated_rows(calibration_rows, cutoff, field, limit, margin)
                metrics = recall.metrics(rows, "fused", limit)
                candidates.append({"min_score": cutoff, "score_field": field, "metrics": metrics,
                                   **({"min_margin": margin} if with_margin else {})})
    safe = [c for c in candidates if c["metrics"]["no_answer_false_positive_rate"] == 0]
    if not safe:
        raise recall.BackendError("no finite score cutoff achieves zero calibration false positives")
    best = max(safe, key=lambda c: (c["metrics"][f"recall@{limit}"],
                                   c["metrics"][f"mrr@{limit}"], -c["min_score"]))
    return {**best, "qualified": best["metrics"][f"recall@{limit}"] >= min_recall,
            "min_recall_required": min_recall, "candidate_count": len(candidates),
            "selection_uses": "calibration_only"}


def _quality(report, limit, min_recall):
    metrics = report["metrics"]["fused"]
    return bool(report["semantic_evaluation_complete"] and metrics
                and metrics["no_answer_false_positive_rate"] == 0
                and metrics[f"recall@{limit}"] >= min_recall)


def run(client=None, limit=5, min_recall=.75, with_margin=False):
    base = json.loads(recall.DATASET.read_text(encoding="utf-8"))
    splits = json.loads(SPLITS.read_text(encoding="utf-8"))
    calibration = recall.evaluate({**base, "cases": splits["calibration"]}, client, limit)
    if client is None:
        return {"mode": "baseline_only", "threshold": None, "accepted": False,
                "calibration": calibration, "reason": "No live model scores; calibration not performed."}
    if not calibration["semantic_evaluation_complete"]:
        raise recall.BackendError("incomplete calibration; refusing to select a threshold")
    choice = choose_threshold(calibration["cases"], limit, min_recall, with_margin)
    # choice is frozen BEFORE running holdout. No holdout-dependent retuning.
    holdout_raw = recall.evaluate({**base, "cases": splits["holdout"]}, client, limit)
    if not holdout_raw["semantic_evaluation_complete"]:
        raise recall.BackendError("incomplete holdout; refusing to report a validation success")
    holdout = {**holdout_raw, "cases": gated_rows(holdout_raw["cases"], choice["min_score"],
                                                choice["score_field"], limit, choice.get("min_margin"))}
    holdout["metrics"] = {mode: recall.metrics(holdout["cases"], mode, limit)
                          for mode in ("baseline", "hindsight", "fused")}
    # Original PoC is regression evidence, not calibration data.
    regression = recall.evaluate(base, client, limit, choice["min_score"], choice["score_field"],
                                 **({"min_margin": choice["min_margin"]} if with_margin else {}))
    verification = None
    if with_margin:
        verify_data = json.loads((recall.ROOT / "tests" / "fixtures" / "hindsight_abstention_verify.json").read_text())
        verification = recall.evaluate({**base, "cases": verify_data["cases"]}, client, limit,
                                       choice["min_score"], choice["score_field"], choice["min_margin"])
    accepted = (choice["qualified"] and _quality(holdout, limit, min_recall)
                and _quality(regression, limit, min_recall)
                and (verification is None or _quality(verification, limit, min_recall)))
    return {"mode": "live", "synthetic_only": True, "accepted": accepted, "threshold": choice,
            "additional_verification": verification,
            "split_sha256": hashlib.sha256(SPLITS.read_bytes()).hexdigest(),
            "calibration": calibration, "holdout_ungated": holdout_raw,
            "holdout_gated_metrics": holdout["metrics"], "holdout_gated_cases": holdout["cases"],
            "original_poc_regression": regression,
            "limitations": ["Synthetic development/holdout only; small-sample zero false positives is not a guarantee.",
                            "Relevance scores are not calibrated probabilities or proof that requested details exist.",
                            "Cutoff is specific to this corpus/model configuration, not a production default.",
                            "Fault fallback is distinct from deliberate abstention; no model extraction or Reflect."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--url", default="http://127.0.0.1:18888")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--min-recall", type=float, default=.75)
    parser.add_argument("--with-margin", action="store_true", help="Also calibrate semantic lead and preserve exact lookups")
    parser.add_argument("--output", type=pathlib.Path)
    args = parser.parse_args(argv)
    if args.top_k <= 0 or not 0 < args.min_recall <= 1:
        parser.error("top-k must be positive; min-recall must be in (0, 1]")
    try:
        report = run(recall.LocalHindsight(args.url, args.timeout) if args.live else None,
                     args.top_k, args.min_recall, args.with_margin)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as out:
                out.write(text)
        print(text, end="")
        return 2 if args.live and not report["accepted"] else 0
    except (recall.BackendError, ValueError, OSError) as exc:
        print(f"Abstention PoC failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

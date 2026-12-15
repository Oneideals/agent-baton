#!/usr/bin/env python3
"""Opt-in synthetic topic-gate regression and frozen authored verification.

No real memories, production changes or paid model calls. Own banks are deleted
in finally. A topic pass means related context, never general answer evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys

# Explicit trusted sibling imports also work under isolated Python (-I).
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import hindsight_recall_poc as recall

VERIFY = recall.ROOT / "tests/fixtures/hindsight_topic_verify.json"


class OwnedClient(recall.LocalHindsight):
    def __init__(self, *args):
        super().__init__(*args)
        self.owned = []

    def seed(self, bank, events):
        # evaluate generates a fresh UUID prefix; register before PUT/retain.
        if not recall.re.fullmatch(r"baton-poc-[0-9a-f]{32}-[a-z][a-z0-9-]*", bank) or bank in self.owned:
            raise recall.BackendError("invalid run-owned bank")
        self.owned.append(bank)
        return super().seed(bank, events)

    def cleanup(self):
        ok = True
        for bank in self.owned:
            try:
                ok = self.request("DELETE", self.bank_path(bank)).get("success") is True and ok
            except recall.BackendError:
                ok = False
        return ok


def run(client=None):
    base = json.loads(recall.DATASET.read_text())
    verification = json.loads(VERIFY.read_text())
    reports = {}
    cleanup = None
    try:
        for name, dataset in [("regression", base), ("verification", {**base, "cases": verification["cases"]})]:
            reports[name] = recall.evaluate(dataset, client, require_evidence=True, require_topic=True)
    finally:
        if client is not None:
            cleanup = client.cleanup()
    complete = bool(client and cleanup and all(r["semantic_evaluation_complete"] for r in reports.values()))
    if not complete:
        for report in reports.values():
            report["semantic_evaluation_complete"] = False
            report["recall_improved"] = None
            for mode in ("fused", "hindsight"):
                report["metrics"][mode] = None
                for group in report["groups"].values():
                    group[mode] = None
    accepted = bool(complete and reports["regression"]["metrics"]["fused"]["recall@5"] >= .60
                    and reports["verification"]["metrics"]["fused"]["recall@5"] >= .75
                    and all(r["metrics"]["fused"]["no_answer_false_positive_rate"] == 0 for r in reports.values())
                    and reports["regression"]["groups"]["literal"]["fused"]["recall@5"] == 1)
    return {"synthetic_only": True, "production_ready": False, "accepted": accepted,
            "policy": "anchor", "verification_sha256": hashlib.sha256(VERIFY.read_bytes()).hexdigest(),
            "cleanup": cleanup, "reports": reports,
            "limitations": ["Authored questions, same source corpus and same author; not blind independent validation.",
                            "Topic anchors and bounded properties are not general answerability proofs.",
                            "Unknown synonyms can cause false abstention; shared topic words can still cause false returns."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--url", default="http://127.0.0.1:18888")
    parser.add_argument("--output", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        report = run(OwnedClient(args.url, 30) if args.live else None)
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x") as out:
                out.write(text)
        print(text, end="")
        return 2 if args.live and not report["accepted"] else 0
    except (recall.BackendError, OSError, ValueError) as exc:
        print(f"Topic PoC failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

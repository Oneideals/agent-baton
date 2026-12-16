"""Invariants for the shared-corpus discrimination set."""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from tools.bench_shared import first_k_hits, lexical_hits, load_shared
from tools.bench_hindsight import score_case
from tools.build_shared_eval import build

ROOT = pathlib.Path(__file__).resolve().parents[1]
SHARED = ROOT / "eval" / "shared"


class SharedDatasetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.manifest, cls.banks, cls.cases = load_shared(SHARED)

    def test_manifest_matches_generator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            generated = build(ROOT / "eval" / "v4", pathlib.Path(tmp), write=True)
            frozen = json.loads((SHARED / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(generated, frozen)
        self.assertEqual(frozen["total_cases"], 320)
        self.assertEqual(len(frozen["banks"]), 10)

    def test_each_type_uses_one_bank(self) -> None:
        by_type = {}
        for case in self.cases:
            by_type.setdefault(case["type"], set()).add(case["bank"])
        for type_name, banks in by_type.items():
            self.assertEqual(len(banks), 1, type_name)
            self.assertEqual(next(iter(banks)), f"shared-{type_name}")

    def test_one_memory_per_business_key(self) -> None:
        for bank_name, bank in self.banks.items():
            seen: dict[tuple[str, str, str], str] = {}
            for record in bank["records"]:
                key = (record["scope"]["tenant_id"], record["scope"]["scope_id"], record["key"])
                previous = seen.setdefault(key, record["memory_id"])
                self.assertEqual(previous, record["memory_id"], (bank_name, key))

    def test_revisions_are_contiguous(self) -> None:
        for bank_name, bank in self.banks.items():
            by_memory: dict[str, list[int]] = {}
            for record in bank["records"]:
                by_memory.setdefault(record["memory_id"], []).append(record["revision"])
            for memory_id, revisions in by_memory.items():
                self.assertEqual(sorted(revisions), list(range(1, len(revisions) + 1)), (bank_name, memory_id))

    def test_every_answer_is_in_the_bank_and_has_its_phrase(self) -> None:
        for case in self.cases:
            lookup = {(record["memory_id"], record["revision"]): record for record in case["corpus"]}
            for answer in case["truth"]["answers"]:
                target = lookup.get((answer["memory_id"], answer["revision"]))
                self.assertIsNotNone(target, (case["id"], answer))
                for phrase in answer.get("required_phrases", []):
                    self.assertIn(phrase, target["text"], case["id"])

    def test_every_case_has_many_candidates(self) -> None:
        counts = []
        for case in self.cases:
            counts.append(len([record for record in case["corpus"] if record["scope"] == case["request"]["scopes"][0] and record["status"] in {"active", "superseded"}]))
        self.assertGreaterEqual(min(counts), 30)
        self.assertFalse(any(count <= 5 for count in counts))

    def test_insertion_order_is_seeded_and_complete(self) -> None:
        for bank_name, bank in self.banks.items():
            order = bank["insertion_order"]
            self.assertEqual(len(order), len(bank["records"]))
            self.assertEqual(len(set(order)), len(order))
            self.assertEqual(bank["order_seed"], int(bank["order_seed"]))

    def test_controls_do_not_reach_the_answerable_ceiling(self) -> None:
        rows = [score_case(case, first_k_hits(case)) for case in self.cases if case["truth"]["answers"]]
        self.assertLess(sum(1 for row in rows if row["hit_at_5"]), len(rows))
        lexical_rows = [score_case(case, lexical_hits(case)) for case in self.cases if case["truth"]["answers"]]
        self.assertLess(sum(1 for row in lexical_rows if row["hit_at_5"]), len(lexical_rows))
        # Hindsight must be measured against both; this test only checks the
        # set is capable of separating them, not the engine result itself.
        self.assertGreater(sum(1 for row in lexical_rows if row["hit_at_5"]), sum(1 for row in rows if row["hit_at_5"]))


class SharedHitFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _, _, cls.cases = load_shared(SHARED)

    def test_filter_hits_drops_out_of_scope_and_duplicate_pairs(self) -> None:
        case = self.cases[0]
        eligible = [
            record
            for record in case["corpus"]
            if record["scope"] == case["request"]["scopes"][0]
        ][:1][0]
        hit = {
            "memory_id": eligible["memory_id"],
            "revision": eligible["revision"],
            "source_id": eligible["source_id"],
            "text": eligible["text"],
        }
        from tools.bench_shared import filter_hits

        filtered = filter_hits(case, [hit, dict(hit), {**hit, "memory_id": "m-out-of-scope"}])
        self.assertEqual(filtered, [hit])


if __name__ == "__main__":
    unittest.main()

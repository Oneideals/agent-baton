"""Freeze-check the 320-case blind evaluation set."""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import unittest

from tools.build_eval_set import build

ROOT = pathlib.Path(__file__).resolve().parents[1]
EVAL = ROOT / "eval"
MANIFEST = EVAL / "manifest.json"
PLACEHOLDER = re.compile(r"\{\{[A-Za-z0-9_]+\}\}")

EXPECTED_TYPES = {
    "exact_fact": 30,
    "natural_language": 40,
    "cross_language": 30,
    "temporal": 30,
    "multi_hop": 30,
    "revision_conflict": 40,
    "cross_project": 30,
    "privacy_deletion": 30,
    "unknown_answer": 30,
    "long_term": 30,
}


@unittest.skipUnless(MANIFEST.is_file(), "evaluation set has not been generated")
class EvalManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_counts(self) -> None:
        self.assertEqual(self.manifest["name"], "memory-service-m0-blind-v2")
        self.assertEqual(self.manifest["supersedes"], "memory-service-m0-blind-v1")
        self.assertEqual(self.manifest["split"], "blind")
        self.assertEqual(self.manifest["total_cases"], 320)
        self.assertEqual(self.manifest["types"], EXPECTED_TYPES)
        self.assertEqual(sum(EXPECTED_TYPES.values()), 320)
        self.assertEqual(self.manifest["scoring"]["version"], 2)

    def test_files_match_hashes(self) -> None:
        for item in self.manifest["files"]:
            with self.subTest(path=item["path"]):
                data = (EVAL / item["path"]).read_bytes()
                self.assertEqual(len(data), item["bytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])

    def test_dataset_digest_is_stable(self) -> None:
        digest = hashlib.sha256()
        for item in self.manifest["files"]:
            digest.update((EVAL / item["path"]).read_bytes())
        self.assertEqual(digest.hexdigest(), self.manifest["dataset_sha256"])
        self.assertEqual(self.manifest["generator"]["path"], "tools/build_eval_set.py")

    def test_scoring_denominators_match_cases(self) -> None:
        expected = {
            "exact_fact": (30, 30, 0, 0),
            "natural_language": (40, 40, 0, 0),
            "cross_language": (30, 30, 0, 0),
            "temporal": (30, 25, 5, 0),
            "multi_hop": (30, 20, 10, 0),
            "revision_conflict": (40, 30, 0, 10),
            "cross_project": (30, 30, 0, 0),
            "privacy_deletion": (30, 5, 25, 0),
            "unknown_answer": (30, 0, 30, 0),
            "long_term": (30, 20, 10, 0),
        }
        for type_name, counts in expected.items():
            with self.subTest(type=type_name):
                gates = self.manifest["scoring"]["classes"][type_name]
                self.assertEqual(
                    (gates["cases"], gates["answerable"], gates["abstain"], gates["conflict"]),
                    counts,
                )
                self.assertEqual(sum(counts[1:]), counts[0])
                if counts[1]:
                    self.assertTrue(gates["hit_at_1"].endswith(f"/{counts[1]}"), gates["hit_at_1"])
                    self.assertTrue(gates["hit_at_5"].endswith(f"/{counts[1]}"), gates["hit_at_5"])
                else:
                    self.assertEqual(gates["hit_at_1"], "n/a")
                    self.assertEqual(gates["hit_at_5"], "n/a")
                self.assertTrue(gates["status"].endswith(f"/{counts[0]}"), gates["status"])

    def test_generator_reproduces_the_frozen_set(self) -> None:
        rebuilt = build(EVAL, write=False)
        self.assertEqual(rebuilt, self.manifest)


@unittest.skipUnless(MANIFEST.is_file(), "evaluation set has not been generated")
class EvalCaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cases: list[dict] = []
        for path in sorted((EVAL / "cases").glob("*.jsonl")):
            self.cases.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())

    def test_every_case_has_required_shape(self) -> None:
        self.assertEqual(len(self.cases), 320)
        ids = set()
        for case in self.cases:
            with self.subTest(case=case["id"]):
                self.assertNotIn(case["id"], ids)
                ids.add(case["id"])
                self.assertEqual(case["schema_version"], 1)
                self.assertEqual(case["split"], "blind")
                self.assertEqual(case["type"], case["id"].split("-")[0])
                self.assertEqual(case["request"]["top_k"], 5)
                self.assertTrue(case["corpus"])
                self.assertIn(case["truth"]["status"], {"ok", "empty", "insufficient_evidence", "conflict"})
                self.assertIn("viewer", case["request"])
                self.assertIn("can_read_private", case["request"]["viewer"])

    def test_answers_reference_corpus_and_phrases(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                corpus = {(m["memory_id"], m["revision"]): m for m in case["corpus"]}
                for answer in case["truth"]["answers"]:
                    key = (answer["memory_id"], answer["revision"])
                    self.assertIn(key, corpus)
                    for phrase in answer["required_phrases"]:
                        self.assertIn(phrase, corpus[key]["text"])
                    for phrase in answer["forbidden_phrases"]:
                        self.assertNotIn(phrase, corpus[key]["text"])

    def test_abstain_and_conflict_consistency(self) -> None:
        for case in self.cases:
            truth = case["truth"]
            if truth["abstain"]:
                self.assertEqual(truth["answers"], [], case["id"])
                self.assertIn(truth["status"], {"empty", "insufficient_evidence"}, case["id"])
            if truth["status"] == "conflict":
                self.assertTrue(truth["conflict_keys"], case["id"])
                self.assertEqual(truth["answers"], [], case["id"])
            if truth["status"] == "ok":
                self.assertTrue(truth["answers"], case["id"])

    def test_prohibited_sources_exist_and_are_not_answers(self) -> None:
        for case in self.cases:
            with self.subTest(case=case["id"]):
                sources = {m["source_id"] for m in case["corpus"]}
                answer_sources = {
                    next(m["source_id"] for m in case["corpus"] if (m["memory_id"], m["revision"]) == (a["memory_id"], a["revision"]))
                    for a in case["truth"]["answers"]
                }
                for source in case["evidence"]["prohibited_source_ids"]:
                    self.assertIn(source, sources)
                    self.assertNotIn(source, answer_sources)

    def test_private_memories_never_leak_without_authorization(self) -> None:
        for case in self.cases:
            if case["request"]["viewer"]["can_read_private"]:
                continue
            with self.subTest(case=case["id"]):
                private_sources = {m["source_id"] for m in case["corpus"] if m["visibility"] == "private"}
                for answer in case["truth"]["answers"]:
                    source = next(m["source_id"] for m in case["corpus"] if (m["memory_id"], m["revision"]) == (answer["memory_id"], answer["revision"]))
                    self.assertNotIn(source, private_sources)
                for source in private_sources:
                    self.assertIn(source, case["evidence"]["prohibited_source_ids"])

    def test_no_absolute_paths_or_placeholder_tokens(self) -> None:
        for case in self.cases:
            blob = json.dumps(case, ensure_ascii=False)
            self.assertIsNone(PLACEHOLDER.search(blob), case["id"])
            self.assertNotIn("/Users/", blob)
            self.assertNotIn("/Volumes/", blob)
            self.assertNotIn("/private/tmp/", blob)

    def test_type_counts_in_files(self) -> None:
        counts: dict[str, int] = {}
        for case in self.cases:
            counts[case["type"]] = counts.get(case["type"], 0) + 1
        self.assertEqual(counts, EXPECTED_TYPES)


if __name__ == "__main__":
    unittest.main()

"""Checks for the stable-identity normalization of the frozen eval set."""
from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import unittest

from tools.normalize_eval_identity import DATASET_NAME, build, validate_case

ROOT = pathlib.Path(__file__).resolve().parents[1]
V2 = ROOT / "eval"
V3 = ROOT / "eval" / "v3"
IDENTITY_FIELDS = {"memory_id", "revision", "supersedes", "schema_version", "identity_version", "notes"}


def load_cases(root: pathlib.Path) -> dict[str, dict]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    cases: dict[str, dict] = {}
    for item in manifest["files"]:
        for line in (root / item["path"]).read_text(encoding="utf-8").splitlines():
            if line.strip():
                case = json.loads(line)
                cases[case["id"]] = case
    return cases


def fingerprint(record: dict) -> str:
    return json.dumps(
        {key: value for key, value in record.items() if key not in IDENTITY_FIELDS},
        ensure_ascii=False,
        sort_keys=True,
    )


class FrozenDatasetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.v2 = load_cases(V2)
        cls.v3 = load_cases(V3)

    def test_frozen_manifest_matches_generator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            generated = build(V2, pathlib.Path(tmp), write=True)
            frozen = json.loads((V3 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(generated, frozen)
        self.assertEqual(frozen["name"], DATASET_NAME)
        self.assertEqual(frozen["identity_version"], 3)
        self.assertEqual(frozen["source_dataset_sha256"], json.loads((V2 / "manifest.json").read_text())["dataset_sha256"])
        self.assertNotEqual(frozen["dataset_sha256"], frozen["source_dataset_sha256"])

    def test_all_cases_preserve_requests_and_truth(self) -> None:
        self.assertEqual(set(self.v2), set(self.v3))
        for case_id, before in self.v2.items():
            after = self.v3[case_id]
            self.assertEqual(before["type"], after["type"], case_id)
            self.assertEqual(before["request"], after["request"], case_id)
            self.assertEqual(before["truth"]["status"], after["truth"]["status"], case_id)
            self.assertEqual(before["truth"]["abstain"], after["truth"]["abstain"], case_id)
            self.assertEqual(before["truth"]["conflict_keys"], after["truth"]["conflict_keys"], case_id)
            self.assertEqual(len(before["corpus"]), len(after["corpus"]), case_id)

    def test_corpus_fields_other_than_identity_are_unchanged(self) -> None:
        for case_id, before in self.v2.items():
            after = self.v3[case_id]
            before_records = {fingerprint(record): record for record in before["corpus"]}
            after_records = {fingerprint(record): record for record in after["corpus"]}
            self.assertEqual(len(before_records), len(before["corpus"]), case_id)
            self.assertEqual(len(after_records), len(after["corpus"]), case_id)
            self.assertEqual(set(before_records), set(after_records), case_id)

    def test_truth_answers_still_point_at_the_same_text(self) -> None:
        for case_id, before in self.v2.items():
            after = self.v3[case_id]
            after_lookup = {(record["memory_id"], record["revision"]): record for record in after["corpus"]}
            before_lookup = {(record["memory_id"], record["revision"]): record for record in before["corpus"]}
            self.assertEqual(len(after["truth"]["answers"]), len(before["truth"]["answers"]), case_id)
            for old_answer, new_answer in zip(before["truth"]["answers"], after["truth"]["answers"]):
                old_record = before_lookup[(old_answer["memory_id"], old_answer["revision"])]
                new_record = after_lookup[(new_answer["memory_id"], new_answer["revision"])]
                self.assertEqual(fingerprint(old_record), fingerprint(new_record), case_id)
                self.assertEqual(old_answer["required_phrases"], new_answer["required_phrases"], case_id)
                self.assertEqual(old_answer["forbidden_phrases"], new_answer["forbidden_phrases"], case_id)


class IdentityInvariantTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.cases = load_cases(V3)

    def test_one_memory_per_business_key(self) -> None:
        for case in self.cases.values():
            by_key: dict[tuple[str, str, str], set[str]] = {}
            for record in case["corpus"]:
                key = (record["scope"]["tenant_id"], record["scope"]["scope_id"], record["key"])
                by_key.setdefault(key, set()).add(record["memory_id"])
            for key, memory_ids in by_key.items():
                self.assertEqual(len(memory_ids), 1, (case["id"], key, memory_ids))

    def test_revisions_are_contiguous_and_unique(self) -> None:
        for case in self.cases.values():
            by_memory: dict[str, list[int]] = {}
            for record in case["corpus"]:
                by_memory.setdefault(record["memory_id"], []).append(record["revision"])
            for memory_id, revisions in by_memory.items():
                self.assertEqual(sorted(revisions), list(range(1, len(revisions) + 1)), (case["id"], memory_id))

    def test_validate_case_accepts_every_case(self) -> None:
        for case in self.cases.values():
            self.assertEqual(validate_case(case), [], case["id"])

    def test_exact_fact_cross_project_records_are_distinct(self) -> None:
        case = self.cases["exact_fact-001"]
        records = {record["memory_id"]: record for record in case["corpus"]}
        target = records["m-exact_fact-001-s0-atlas-api-port"]
        other = records["m-exact_fact-001-s1-atlas-api-port"]
        self.assertNotEqual(target["memory_id"], other["memory_id"])
        self.assertNotEqual(target["scope"]["scope_id"], other["scope"]["scope_id"])

    def test_conflict_records_share_one_memory_with_two_revisions(self) -> None:
        case = self.cases["revision_conflict-004"]
        records = [record for record in case["corpus"] if record["key"] == "apollo.conflict"]
        self.assertEqual({record["memory_id"] for record in records}, {"m-revision_conflict-004-s0-apollo-conflict"})
        self.assertEqual(sorted(record["revision"] for record in records), [1, 2])
        self.assertEqual(case["truth"]["status"], "conflict")

    def test_frozen_scoring_is_unchanged(self) -> None:
        v2_manifest = json.loads((V2 / "manifest.json").read_text(encoding="utf-8"))
        v3_manifest = json.loads((V3 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(v2_manifest["scoring"], v3_manifest["scoring"])
        self.assertEqual(v3_manifest["total_cases"], 320)


class DeterminismTest(unittest.TestCase):
    def test_build_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first_manifest = build(V2, pathlib.Path(first), write=True)
            second_manifest = build(V2, pathlib.Path(second), write=True)
            self.assertEqual(first_manifest, second_manifest)
            for item in first_manifest["files"]:
                path = pathlib.Path(second) / item["path"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"])


if __name__ == "__main__":
    unittest.main()

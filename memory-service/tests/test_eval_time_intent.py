"""Checks for the v4 temporal-intent annotation."""
from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import unittest

from tools.annotate_eval_time_intent import DATASET_NAME, annotate, build
from tools.bench_hindsight import eligible_items

ROOT = pathlib.Path(__file__).resolve().parents[1]
V3 = ROOT / "eval" / "v3"
V4 = ROOT / "eval" / "v4"
DATE_IDS = {
    "temporal-003",
    "temporal-006",
    "temporal-009",
    "temporal-012",
    "temporal-015",
    "temporal-018",
    "temporal-021",
    "temporal-024",
    "temporal-027",
    "temporal-030",
}


def load_cases(root: pathlib.Path) -> dict[str, dict]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    cases: dict[str, dict] = {}
    for item in manifest["files"]:
        for line in (root / item["path"]).read_text(encoding="utf-8").splitlines():
            if line.strip():
                case = json.loads(line)
                cases[case["id"]] = case
    return cases


class FrozenV4Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.v3 = load_cases(V3)
        cls.v4 = load_cases(V4)
        cls.v4_manifest = json.loads((V4 / "manifest.json").read_text(encoding="utf-8"))

    def test_frozen_manifest_matches_generator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            generated = build(V3, pathlib.Path(tmp), write=True)
            frozen = json.loads((V4 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(generated, frozen)
        self.assertEqual(frozen["name"], DATASET_NAME)
        self.assertEqual(frozen["total_cases"], 320)
        self.assertEqual(frozen["source_dataset_sha256"], json.loads((V3 / "manifest.json").read_text())["dataset_sha256"])
        self.assertNotEqual(frozen["dataset_sha256"], frozen["source_dataset_sha256"])

    def test_only_temporal_requests_gain_time_intent(self) -> None:
        self.assertEqual(set(self.v3), set(self.v4))
        for case_id, before in self.v3.items():
            after = self.v4[case_id]
            expected = dict(before["request"])
            if case_id in DATE_IDS:
                expected["time_intent"] = "date"
            self.assertEqual(after["request"], expected, case_id)
            self.assertEqual(before["truth"], after["truth"], case_id)
            self.assertEqual(before["corpus"], after["corpus"], case_id)
            self.assertEqual(before["evidence"], after["evidence"], case_id)

    def test_date_intent_cases_are_exactly_the_ten_annotated_ones(self) -> None:
        found = {case_id for case_id, case in self.v4.items() if case["request"].get("time_intent") == "date"}
        self.assertEqual(found, DATE_IDS)
        self.assertEqual(set(self.v4_manifest["time_intent_cases"]), DATE_IDS)

    def test_scoring_is_unchanged(self) -> None:
        v3_manifest = json.loads((V3 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(v3_manifest["scoring"], self.v4_manifest["scoring"])
        self.assertEqual(self.v4_manifest["types"]["temporal"], 30)

    def test_shanghai_date_cases_are_empty_at_the_boundary(self) -> None:
        for case_id in sorted(DATE_IDS):
            case = self.v4[case_id]
            if case["request"]["timezone"] != "Asia/Shanghai":
                continue
            self.assertEqual(case["truth"]["status"], "empty", case_id)
            self.assertTrue(case["truth"]["abstain"], case_id)
            self.assertEqual(eligible_items(case), [], case_id)

    def test_utc_date_cases_see_the_recorded_successor(self) -> None:
        for case_id in sorted(DATE_IDS):
            case = self.v4[case_id]
            if case["request"]["timezone"] != "UTC":
                continue
            revisions = {(item["memory_id"], item["revision"]) for item in eligible_items(case)}
            self.assertEqual(revisions, {(case["truth"]["answers"][0]["memory_id"], 2)}, case_id)

    def test_instant_boundary_cases_see_the_old_revision(self) -> None:
        case = self.v4["temporal-001"]
        self.assertNotIn("time_intent", case["request"])
        revisions = {(item["memory_id"], item["revision"]) for item in eligible_items(case)}
        self.assertEqual(revisions, {(case["truth"]["answers"][0]["memory_id"], 1)})

    def test_annotation_is_idempotent(self) -> None:
        for case in self.v4.values():
            self.assertEqual(annotate(annotate(case)), annotate(case), case["id"])


class DeterminismTest(unittest.TestCase):
    def test_build_is_deterministic(self) -> None:
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            first_manifest = build(V3, pathlib.Path(first), write=True)
            second_manifest = build(V3, pathlib.Path(second), write=True)
            self.assertEqual(first_manifest, second_manifest)
            for item in first_manifest["files"]:
                path = pathlib.Path(second) / item["path"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), item["sha256"])


if __name__ == "__main__":
    unittest.main()

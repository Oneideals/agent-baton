"""Snapshot manifest integrity and exclusion rules."""
from __future__ import annotations

import hashlib
import json
import pathlib
import unittest

from tools.snapshot_baton import SnapshotError, _excluded, _tree_hash, snapshot

ROOT = pathlib.Path(__file__).resolve().parents[1]
from tools.paths import baton_root

SOURCE = baton_root() or pathlib.Path("/nonexistent")
COPY = ROOT / "tests" / "fixtures" / "baton-dev-copy"
MANIFEST = ROOT / "tests" / "fixtures" / "baton-source-manifest.json"


class ExclusionRuleTest(unittest.TestCase):
    def test_runtime_state_is_excluded(self) -> None:
        for rel in (
            ".agent-baton/events.jsonl",
            ".agent-baton/projects.json",
            "views/daily.html",
            "index.sqlite3",
            ".index.lock",
            "baton.log",
            "PROGRESS.md",
            "projects.json",
            "lib/__pycache__/baton_core.cpython-313.pyc",
            "node_modules/pkg/index.js",
        ):
            with self.subTest(rel=rel):
                self.assertTrue(_excluded(rel))

    def test_source_files_are_kept(self) -> None:
        for rel in ("bin/baton", "lib/baton_core.py", "lib/baton_memory_port.py", "scripts/baton_daily_review.py", "README.md"):
            with self.subTest(rel=rel):
                self.assertFalse(_excluded(rel))


class SnapshotSafetyTest(unittest.TestCase):
    @unittest.skipUnless(SOURCE.is_dir(), "agent-baton source checkout not available")
    def test_refuses_destination_inside_source(self) -> None:
        with self.assertRaises(SnapshotError):
            snapshot(SOURCE, SOURCE / "m0-should-not-exist")

    @unittest.skipUnless(SOURCE.is_dir(), "agent-baton source checkout not available")
    def test_refuses_home_root(self) -> None:
        with self.assertRaises(SnapshotError):
            snapshot(SOURCE, pathlib.Path.home())


@unittest.skipUnless(COPY.is_dir() and MANIFEST.is_file(), "M0 snapshot has not been generated")
class BuiltSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_every_listed_file_exists_with_matching_hash(self) -> None:
        self.assertTrue(self.manifest["files"])
        for row in self.manifest["files"]:
            with self.subTest(path=row["path"]):
                path = COPY / row["path"]
                self.assertTrue(path.is_file(), row["path"])
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), row["sha256"])

    def test_tree_hash_matches_files(self) -> None:
        self.assertEqual(_tree_hash(self.manifest["files"]), self.manifest["tree_sha256"])

    def test_marker_matches_manifest(self) -> None:
        marker = json.loads((COPY / ".snapshot-marker.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["tree_sha256"], self.manifest["tree_sha256"])
        self.assertEqual(marker["git_head"], self.manifest["source"]["git_head"])

    def test_manifest_records_exclusions(self) -> None:
        excluded = self.manifest["source"]["excluded_runtime_examples"]
        self.assertTrue(excluded)
        self.assertTrue(
            any(path in {"index.sqlite3", ".index.lock"} or path.startswith(".archify/") for path in excluded),
            excluded,
        )


if __name__ == "__main__":
    unittest.main()

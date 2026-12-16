"""Verify the pinned local model lock when the model files are present."""
from __future__ import annotations

import hashlib
import json
import pathlib
import unittest

from adapters.hindsight.capabilities import (
    REFERENCE_EMBEDDING_SNAPSHOT,
    REFERENCE_RERANK_SNAPSHOT,
    REFERENCE_VERSION,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCK = ROOT / "locks" / "hindsight-lock.json"
from tools.paths import engine_home

MODELS = engine_home() / "models"


@unittest.skipUnless(LOCK.is_file(), "model lock has not been generated")
class HindsightLockTest(unittest.TestCase):
    def setUp(self) -> None:
        self.lock = json.loads(LOCK.read_text(encoding="utf-8"))

    def test_package_and_revisions_match_reference(self) -> None:
        self.assertEqual(self.lock["package"], {"name": "hindsight-api-slim", "version": REFERENCE_VERSION})
        revisions = {item["role"]: item["revision"] for item in self.lock["models"]}
        self.assertEqual(revisions, {"embedding": REFERENCE_EMBEDDING_SNAPSHOT, "rerank": REFERENCE_RERANK_SNAPSHOT})

    def test_total_size(self) -> None:
        self.assertEqual(self.lock["total_bytes"], sum(item["bytes"] for item in self.lock["files"]))
        self.assertGreater(self.lock["total_bytes"], 600_000_000)

    @unittest.skipUnless(MODELS.is_dir(), "model files are not installed")
    def test_files_match_sizes_and_hashes(self) -> None:
        for item in self.lock["files"]:
            path = MODELS / item["path"]
            with self.subTest(path=item["path"]):
                self.assertTrue(path.is_file())
                data = path.read_bytes()
                self.assertEqual(len(data), item["bytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])


if __name__ == "__main__":
    unittest.main()

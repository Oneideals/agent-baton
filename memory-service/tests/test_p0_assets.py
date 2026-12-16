"""Pin the M0.3 P0 inventory: provenance, licenses and hashes."""
from __future__ import annotations

import hashlib
import json
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
from tools.paths import baton_root

BATON = baton_root() or pathlib.Path("/nonexistent")
REPORT = ROOT / "tests" / "fixtures" / "p0-assets.json"
UPSTREAM = ROOT / "tests" / "fixtures" / "upstream-hindsight"
LOCK = UPSTREAM / "upstream-lock.json"

PINNED_COMMIT = "a37f1f3bc7541195ffbb1492b34d957198475698"


def sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(REPORT.is_file(), "P0 inventory has not been generated")
class P0InventoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.report = json.loads(REPORT.read_text(encoding="utf-8"))

    def test_inventory_passes_every_check(self) -> None:
        self.assertTrue(self.report["ok"], self.report["checks"])
        self.assertTrue(all(self.report["checks"].values()), self.report["checks"])

    def test_upstream_is_pinned_and_mit(self) -> None:
        upstream = self.report["upstream"]
        self.assertEqual(upstream["repo"], "https://github.com/hindsightai/hindsight")
        self.assertEqual(upstream["tag"], "v1.3.2")
        self.assertEqual(upstream["commit"], PINNED_COMMIT)
        self.assertTrue(upstream["commit_matches_pin"])
        self.assertEqual(upstream["license"], "MIT")
        self.assertTrue(upstream["license_text_verified"])
        self.assertEqual(len(upstream["license_sha256"]), 64)

    def test_upstream_sample_counts_and_manifest(self) -> None:
        upstream = self.report["upstream"]
        self.assertEqual(upstream["hindsight_system_tests"]["count"], 162)
        self.assertEqual(upstream["hindsight_system_evals"]["count"], 99)
        self.assertEqual(upstream["total"]["count"], 261)
        self.assertGreater(upstream["total"]["bytes"], 0)
        self.assertEqual(len(upstream["total"]["manifest_sha256"]), 64)

    @unittest.skipUnless(BATON.is_dir(), "agent-baton checkout is not available")
    def test_every_owned_asset_matches_its_hash(self) -> None:
        self.assertEqual(self.report["owned"]["count"], 5)
        for row in self.report["owned"]["files"]:
            with self.subTest(path=row["path"]):
                path = BATON / row["path"]
                self.assertTrue(path.is_file(), row["path"])
                self.assertEqual(sha256(path), row["sha256"])
                self.assertTrue(row["redistributable"])
                self.assertEqual(row["license"], "MIT")

    def test_missing_assets_are_declared(self) -> None:
        paths = {item["path"] for item in self.report["missing"]}
        self.assertIn("original local P0 checkout", paths)
        self.assertIn("private replay reports", paths)
        self.assertIn("model weights and ONNX snapshots", paths)

    def test_no_absolute_paths_or_secrets(self) -> None:
        checks = self.report["reference_checks"]
        self.assertEqual(checks["absolute_path_findings"], [])
        self.assertEqual(checks["secret_findings"], [])
        self.assertEqual(checks["local_links"]["missing"], [])
        self.assertGreater(checks["local_links"]["checked"], 0)


@unittest.skipUnless(LOCK.is_file(), "pinned upstream fetch is not available")
class UpstreamFetchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.lock = json.loads(LOCK.read_text(encoding="utf-8"))

    def test_lock_matches_the_pin(self) -> None:
        self.assertEqual(self.lock["commit"], PINNED_COMMIT)
        self.assertEqual(self.lock["tag"], "v1.3.2")
        self.assertEqual(len(self.lock["files"]), 262)  # 261 samples + LICENSE

    def test_every_fetched_file_matches_its_hash(self) -> None:
        for row in self.lock["files"]:
            with self.subTest(path=row["path"]):
                path = UPSTREAM / row["path"]
                self.assertTrue(path.is_file(), row["path"])
                self.assertEqual(sha256(path), row["sha256"])

    def test_manifest_digest_matches(self) -> None:
        digest = hashlib.sha256()
        for row in sorted(self.lock["files"], key=lambda item: item["path"]):
            digest.update(f"{row['path']}\0{row['sha256']}\0{row['bytes']}\n".encode())
        self.assertEqual(digest.hexdigest(), self.lock["manifest_sha256"])

    def test_no_model_weights_were_fetched(self) -> None:
        suffixes = {pathlib.PurePosixPath(row["path"]).suffix for row in self.lock["files"]}
        self.assertNotIn(".onnx", suffixes)
        self.assertNotIn(".safetensors", suffixes)
        self.assertNotIn(".bin", suffixes)


if __name__ == "__main__":
    unittest.main()

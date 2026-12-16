"""Run the snapshot against a temp HOME/project and demand 13 passing checks."""
from __future__ import annotations

import pathlib
import unittest

from tools.verify_isolation import verify

ROOT = pathlib.Path(__file__).resolve().parents[1]
from tools.paths import baton_root

SOURCE = baton_root() or pathlib.Path("/nonexistent")
COPY = ROOT / "tests" / "fixtures" / "baton-dev-copy"
MANIFEST = ROOT / "tests" / "fixtures" / "baton-source-manifest.json"


@unittest.skipUnless(
    SOURCE.is_dir() and COPY.is_dir() and MANIFEST.is_file(),
    "M0 snapshot and source checkout are required",
)
class IsolationTest(unittest.TestCase):
    def test_snapshot_never_touches_live_state(self) -> None:
        report = verify(SOURCE, copy_dir=COPY, manifest_path=MANIFEST)
        failed = [check for check in report["checks"] if not check["ok"]]
        self.assertEqual(failed, [], failed)
        self.assertEqual(len(report["checks"]), 13)
        self.assertTrue(report["ok"])
        self.assertTrue(report["tree_sha256"])

    def test_all_checks_have_names_and_details(self) -> None:
        report = verify(SOURCE, copy_dir=COPY, manifest_path=MANIFEST)
        names = [check["name"] for check in report["checks"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertIn("snapshot excludes live state", names)
        self.assertIn("default home follows HOME", names)
        self.assertIn("copy has no live repo path", names)


if __name__ == "__main__":
    unittest.main()

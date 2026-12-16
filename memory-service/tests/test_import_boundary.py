"""Prove the dependency boundary checker accepts clean code and catches leaks."""
from __future__ import annotations

import pathlib
import tempfile
import textwrap
import unittest

from tools.check_import_boundary import scan


def write(root: pathlib.Path, rel: str, source: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source).lstrip(), encoding="utf-8")


class BoundaryCheckerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="memory-service-boundary-")
        self.root = pathlib.Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_business_and_adapter_tree(self) -> None:
        write(self.root, "service/api.py", "import json\nfrom contracts import api_v1\n")
        write(self.root, "adapters/hindsight/engine.py", "import hindsight\nimport torch\nimport pgvector\n")
        report = scan(self.root)
        self.assertTrue(report["ok"], report["violations"])
        self.assertEqual(report["files_scanned"], 2)

    def test_upstream_import_in_business_is_rejected(self) -> None:
        write(self.root, "service/api.py", "import hindsight\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["kind"], "forbidden-import")
        self.assertEqual(report["violations"][0]["detail"], "hindsight")

    def test_model_import_in_business_is_rejected(self) -> None:
        write(self.root, "workers/embed.py", "from transformers import AutoModel\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["detail"], "transformers")

    def test_baton_runtime_import_is_rejected(self) -> None:
        write(self.root, "migration/baton/load.py", "import baton_core\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["detail"], "baton_core")

    def test_pgvector_is_rejected_outside_adapters(self) -> None:
        write(self.root, "service/store.py", "import pgvector\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["detail"], "pgvector")

    def test_dynamic_import_is_rejected(self) -> None:
        write(self.root, "service/plugin.py", "import importlib\nimportlib.import_module('torch')\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["detail"], "torch")

    def test_absolute_path_in_business_is_rejected(self) -> None:
        write(self.root, "service/config.py", "MODEL = '/Users/someone/models/e5'\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["kind"], "absolute-path")

    def test_absolute_path_in_adapter_is_also_rejected(self) -> None:
        write(self.root, "adapters/hindsight/config.py", "MODEL = '/Volumes/External/models/e5'\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["kind"], "absolute-path")

    def test_syntax_error_is_a_violation(self) -> None:
        write(self.root, "service/broken.py", "def broken(:\n")
        report = scan(self.root)
        self.assertFalse(report["ok"])
        self.assertEqual(report["violations"][0]["kind"], "syntax-error")

    def test_tests_and_tools_are_not_scanned(self) -> None:
        write(self.root, "tests/test_x.py", "import torch\n")
        write(self.root, "tools/probe.py", "import hindsight\n")
        write(self.root, "docs/example.py", "import transformers\n")
        report = scan(self.root)
        self.assertTrue(report["ok"], report["violations"])
        self.assertEqual(report["files_scanned"], 0)


if __name__ == "__main__":
    unittest.main()

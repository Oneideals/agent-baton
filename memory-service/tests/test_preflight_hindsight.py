"""Preflight checks for the isolated Hindsight install."""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from tools.preflight_hindsight import main, pypi_summary, resolve_under, summarize_snapshot


class ResolveUnderTest(unittest.TestCase):
    def test_child_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            self.assertEqual(resolve_under(root, pathlib.Path("venv")), root.resolve() / "venv")

    def test_root_itself_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                resolve_under(pathlib.Path(temp), pathlib.Path("."))

    def test_sibling_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp) / "root"
            root.mkdir()
            with self.assertRaises(ValueError):
                resolve_under(root, root.parent / "outside")

    def test_parent_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp) / "root"
            root.mkdir()
            with self.assertRaises(ValueError):
                resolve_under(root, pathlib.Path("../outside"))


class SnapshotTest(unittest.TestCase):
    def test_minimal_subset_prefers_onnx_files(self) -> None:
        payload = {
            "siblings": [
                {"rfilename": "onnx/model.onnx", "size": 100},
                {"rfilename": "onnx/model_qint8_avx512_vnni.onnx", "size": 40},
                {"rfilename": "onnx/model_O4.onnx", "size": 80},
                {"rfilename": "onnx/tokenizer.json", "size": 10},
                {"rfilename": "tokenizer.json", "size": 10},
                {"rfilename": "pytorch_model.bin", "size": 200},
                {"rfilename": "README.md", "size": 1},
            ]
        }
        result = summarize_snapshot(payload)
        names = [item["name"] for item in result["minimal_files"]]
        self.assertEqual(names, ["onnx/model.onnx", "onnx/tokenizer.json"])
        self.assertEqual(result["minimal_bytes"], 110)
        self.assertEqual(result["full_bytes"], 441)

    def test_root_tokenizer_used_when_onnx_copy_is_absent(self) -> None:
        payload = {
            "siblings": [
                {"rfilename": "onnx/model.onnx", "size": 100},
                {"rfilename": "tokenizer.json", "size": 10},
                {"rfilename": "config.json", "size": 1},
                {"rfilename": "assets/banner.png", "size": 5},
            ]
        }
        result = summarize_snapshot(payload)
        self.assertEqual(
            [item["name"] for item in result["minimal_files"]],
            ["config.json", "onnx/model.onnx", "tokenizer.json"],
        )
        self.assertEqual(result["minimal_bytes"], 111)


class PypiTest(unittest.TestCase):
    def test_release_presence_and_latest_compare(self) -> None:
        payload = {
            "info": {"version": "1.3.2"},
            "releases": {"1.3.2": [{"size": 10}, {"size": 5}]},
        }
        result = pypi_summary(payload, "hindsight-api-slim", "1.3.2")
        self.assertTrue(result["release_present"])
        self.assertTrue(result["same_as_latest"])
        self.assertEqual(result["release_bytes"], 15)
        self.assertEqual(result["release_files"], 2)

    def test_missing_release(self) -> None:
        result = pypi_summary({"info": {"version": "2.0.0"}, "releases": {}}, "x", "1.3.2")
        self.assertFalse(result["release_present"])
        self.assertFalse(result["same_as_latest"])


class MainOfflineTest(unittest.TestCase):
    def test_offline_preflight_writes_report(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            report = root / "preflight.json"
            code = main(
                [
                    "--root",
                    str(root),
                    "--venv",
                    str(root / "venv"),
                    "--models-dir",
                    str(root / "models"),
                    "--report",
                    str(report),
                    "--offline",
                ]
            )
            self.assertEqual(code, 0)
            data = json.loads(report.read_text(encoding="utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["checks"]["pypi"], {"skipped": "offline"})

    def test_non_empty_target_requires_allow_existing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            venv = root / "venv"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            report = root / "preflight.json"
            args = [
                "--root",
                str(root),
                "--venv",
                str(venv),
                "--models-dir",
                str(root / "models"),
                "--report",
                str(report),
                "--offline",
            ]
            self.assertEqual(main(args), 1)
            self.assertEqual(main([*args, "--allow-existing"]), 0)


if __name__ == "__main__":
    unittest.main()

"""The production tree verifier must fail closed on every kind of drift."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import verify_production_tree as verify  # noqa: E402


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _commit(repo: pathlib.Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=T",
         "commit", "-q", "-m", message)


class VerifierTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = pathlib.Path(self.temp.name)
        self.repo = base / "repo"
        self.tree = base / "tree"
        self.repo.mkdir()
        self.tree.mkdir()
        _git(self.repo, "init", "-q")
        (self.repo / "lib").mkdir()
        (self.repo / "bin").mkdir()
        (self.repo / "lib" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        script = self.repo / "bin" / "tool"
        script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        script.chmod(0o755)
        (self.repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        _commit(self.repo, "base")
        subprocess.run(["git", "-C", str(self.repo), "archive", "--format=tar", "HEAD"],
                       check=True, stdout=subprocess.PIPE)
        tar = subprocess.run(["git", "-C", str(self.repo), "archive", "--format=tar", "HEAD"],
                             check=True, capture_output=True).stdout
        subprocess.run(["tar", "-xf", "-", "-C", str(self.tree)], input=tar, check=True)

    def _run(self, *extra: str) -> tuple[int, str]:
        argv = ["--tree", str(self.tree), *extra]
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = verify.main(argv)
        return code, out.getvalue() + err.getvalue()

    def test_clean_tree_passes(self) -> None:
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 0, output)

    def test_extra_file_fails(self) -> None:
        (self.tree / "STRAY").write_text("x\n", encoding="utf-8")
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("extra file: STRAY", output)

    def test_missing_file_fails(self) -> None:
        (self.tree / "lib" / "core.py").unlink()
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("missing file: lib/core.py", output)

    def test_changed_content_fails(self) -> None:
        (self.tree / "lib" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("content differs: lib/core.py", output)

    def test_mode_change_fails(self) -> None:
        (self.tree / "bin" / "tool").chmod(0o644)
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("mode differs: bin/tool", output)

    def test_bytecode_cache_fails(self) -> None:
        cache = self.tree / "lib" / "__pycache__"
        cache.mkdir()
        (cache / "core.cpython-313.pyc").write_bytes(b"\0")
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("forbidden path present", output)

    def test_symlink_fails(self) -> None:
        (self.tree / "link").symlink_to(self.tree / "lib" / "core.py")
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 2, output)
        self.assertIn("symlink in release tree: link", output)

    def test_bad_commit_is_a_usage_error(self) -> None:
        code, output = self._run("--repo", str(self.repo), "--commit", "nosuchref")
        self.assertEqual(code, 3, output)

    def test_missing_tree_is_a_usage_error(self) -> None:
        import shutil
        shutil.rmtree(self.tree)
        code, output = self._run("--repo", str(self.repo), "--commit", "HEAD")
        self.assertEqual(code, 3, output)

    def test_manifest_round_trip(self) -> None:
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "git_commit": "deadbeef",
            "files": [
                {"path": "lib/core.py", "sha256": verify.hashlib.sha256(
                    (self.tree / "lib" / "core.py").read_bytes()).hexdigest(),
                 "mode": "100644"},
                {"path": "bin/tool", "sha256": verify.hashlib.sha256(
                    (self.tree / "bin" / "tool").read_bytes()).hexdigest(),
                 "mode": "100755"},
            ],
        }), encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 2, output)  # .gitignore is not in the manifest
        self.assertIn("extra file: .gitignore", output)

    def test_manifest_null_sha256_fails_closed(self) -> None:
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "files": [{"path": "lib/core.py", "sha256": None, "mode": "100644"}],
        }), encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 3, output)
        self.assertIn("no valid sha256", output)

    def test_manifest_accepts_snapshot_octal_modes(self) -> None:
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        files = []
        for rel, mode in (("lib/core.py", "0644"), ("bin/tool", "0755"),
                          (".gitignore", "0644")):
            files.append({"path": rel, "sha256": verify.hashlib.sha256(
                (self.tree / rel).read_bytes()).hexdigest(), "mode": mode})
        manifest.write_text(json.dumps({"schema_version": 1, "files": files}),
                            encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 0, output)

    def test_manifest_snapshot_mode_still_checks_exec_bit(self) -> None:
        (self.tree / "bin" / "tool").chmod(0o644)
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        files = []
        for rel, mode in (("lib/core.py", "0644"), ("bin/tool", "0755"),
                          (".gitignore", "0644")):
            files.append({"path": rel, "sha256": verify.hashlib.sha256(
                (self.tree / rel).read_bytes()).hexdigest(), "mode": mode})
        manifest.write_text(json.dumps({"schema_version": 1, "files": files}),
                            encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 2, output)
        self.assertIn("mode differs: bin/tool", output)

    def test_manifest_invalid_mode_fails_closed(self) -> None:
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "files": [{"path": "lib/core.py", "sha256": "0" * 64, "mode": "120000"}],
        }), encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 3, output)
        self.assertIn("invalid mode", output)

    def test_manifest_missing_keys_fail_closed(self) -> None:
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        for entry in ({"path": "lib/core.py"}, {"sha256": "0" * 64}, "not-an-object"):
            manifest.write_text(json.dumps({"schema_version": 1, "files": [entry]}),
                                encoding="utf-8")
            code, output = self._run("--manifest", str(manifest))
            self.assertEqual(code, 3, f"{entry}: {output}")

    def test_manifest_duplicate_path_fails_closed(self) -> None:
        digest = verify.hashlib.sha256((self.tree / "lib" / "core.py").read_bytes()).hexdigest()
        manifest = pathlib.Path(self.temp.name) / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "files": [
                {"path": "lib/core.py", "sha256": digest},
                {"path": "lib/core.py", "sha256": digest},
            ],
        }), encoding="utf-8")
        code, output = self._run("--manifest", str(manifest))
        self.assertEqual(code, 3, output)
        self.assertIn("duplicate manifest path", output)

    def test_verifier_does_not_write(self) -> None:
        before = {p: p.read_bytes() for p in self.tree.rglob("*") if p.is_file()}
        self._run("--repo", str(self.repo), "--commit", "HEAD")
        after = {p: p.read_bytes() for p in self.tree.rglob("*") if p.is_file()}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Verify that a production tree is exactly the pinned git release.

Read-only: it never writes to the tree. Exit codes are fail-closed so a
deploy, a scheduled job or a manual check stops on any difference.

    0  the tree matches the commit or manifest exactly
    2  mismatch (extra, missing, changed content, wrong mode, symlink)
    3  usage or I/O problem (bad commit, missing tree, unreadable manifest)

    python3 -B tools/verify_production_tree.py --tree /path/to/export \
        --repo . --commit HEAD

    python3 -B tools/verify_production_tree.py --tree /path/to/export \
        --manifest /path/to/export.manifest.json

The retired read-only release tree (agent-baton-prod) is no longer pinned;
clients run from the working checkout, so pass whichever tree or commit is
being verified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import stat
import subprocess
import sys

SCHEMA_VERSION = 1
# Files a clean release never contains. The snapshot tree hash in the
# memory-service tooling excludes these too, so a match here means the tree is
# deployable as-is.
FORBIDDEN_PARTS = {"__pycache__", ".pytest_cache", ".git", ".DS_Store"}


class VerifyError(Exception):
    pass


def _git(repo: pathlib.Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise VerifyError(f"git {' '.join(args)} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def resolve_commit(repo: pathlib.Path, rev: str) -> str:
    return _git(repo, "rev-parse", f"{rev}^{{commit}}").strip()


def expected_from_git(repo: pathlib.Path, commit: str) -> dict[str, dict]:
    """Every tracked path at the commit with its git mode and content hash."""
    raw = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    entries: dict[str, dict] = {}
    for item in raw.split("\0"):
        if not item:
            continue
        meta, path = item.split("\t", 1)
        mode, kind, blob = meta.split()
        if kind != "blob":
            raise VerifyError(f"unsupported tree entry {kind}: {path}")
        entries[path] = {"mode": mode, "blob": blob}
    return entries


def file_mode(path: pathlib.Path) -> str:
    return "100755" if stat.S_IMODE(path.stat().st_mode) & 0o111 else "100644"


def blob_sha1(data: bytes) -> str:
    header = f"blob {len(data)}\0".encode()
    return hashlib.sha1(header + data).hexdigest()


def scan_tree(tree: pathlib.Path) -> tuple[dict[str, dict], list[str]]:
    """Return (files, problems) for a materialized tree."""
    files: dict[str, dict] = {}
    problems: list[str] = []
    for path in sorted(tree.rglob("*")):
        rel = path.relative_to(tree).as_posix()
        parts = set(path.parts)
        if parts & FORBIDDEN_PARTS:
            problems.append(f"forbidden path present: {rel}")
            continue
        if path.is_symlink():
            problems.append(f"symlink in release tree: {rel}")
            continue
        if not path.is_file():
            continue
        data = path.read_bytes()
        files[rel] = {
            "mode": file_mode(path),
            "sha256": hashlib.sha256(data).hexdigest(),
            "blob": blob_sha1(data),
            "size": len(data),
        }
    return files, problems


def compare(actual: dict[str, dict], expected: dict[str, dict]) -> list[str]:
    problems: list[str] = []
    extra = sorted(set(actual) - set(expected))
    missing = sorted(set(expected) - set(actual))
    for path in extra:
        problems.append(f"extra file: {path}")
    for path in missing:
        problems.append(f"missing file: {path}")
    for path in sorted(set(actual) & set(expected)):
        want, got = expected[path], actual[path]
        if want.get("sha256"):
            if got["sha256"] != want["sha256"]:
                problems.append(f"content differs: {path}")
        elif want.get("blob"):
            if got["blob"] != want["blob"]:
                problems.append(f"content differs: {path}")
        else:
            problems.append(f"unverifiable expected entry (no sha256 or blob): {path}")
        if want.get("mode") and got["mode"] != want["mode"]:
            problems.append(f"mode differs: {path} ({got['mode']} != {want['mode']})")
    return problems


def normalize_manifest_mode(mode: object) -> str | None:
    """Map a manifest mode onto git's regular-file modes.

    Snapshots from ``snapshot_baton.py`` record octal permissions such as
    ``0644``/``0755`` while git manifests use ``100644``/``100755``. Both
    mean the same executable-bit contract; anything else stays invalid.
    """
    if mode in ("100644", "100755"):
        return str(mode)
    if isinstance(mode, str) and re.fullmatch(r"0?[0-7]{3}", mode):
        return "100755" if int(mode, 8) & 0o111 else "100644"
    return None


def expected_from_manifest(document: dict) -> dict[str, dict]:
    if not isinstance(document, dict):
        raise VerifyError("manifest is not a JSON object")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise VerifyError("unsupported manifest schema_version")
    files = document.get("files")
    if not isinstance(files, list):
        raise VerifyError("manifest has no files list")
    expected: dict[str, dict] = {}
    for index, item in enumerate(files):
        if not isinstance(item, dict):
            raise VerifyError(f"manifest entry {index} is not an object")
        path = item.get("path")
        sha256 = item.get("sha256")
        mode = item.get("mode")
        if not isinstance(path, str) or not path:
            raise VerifyError(f"manifest entry {index} has no path")
        if path in expected:
            raise VerifyError(f"duplicate manifest path: {path}")
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise VerifyError(f"manifest entry {path} has no valid sha256")
        normalized_mode = normalize_manifest_mode(mode) if mode is not None else None
        if mode is not None and normalized_mode is None:
            raise VerifyError(f"manifest entry {path} has invalid mode {mode!r}")
        expected[path] = {"sha256": sha256, "mode": normalized_mode}
    return expected


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", type=pathlib.Path, required=True)
    parser.add_argument("--repo", type=pathlib.Path)
    parser.add_argument("--commit")
    parser.add_argument("--manifest", type=pathlib.Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    tree = args.tree.resolve()
    try:
        if not tree.is_dir():
            raise VerifyError(f"tree is not a directory: {tree}")
        if args.manifest:
            try:
                document = json.loads(args.manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise VerifyError(f"manifest unreadable: {exc}") from exc
            if not isinstance(document, dict):
                raise VerifyError("manifest is not a JSON object")
            expected = expected_from_manifest(document)
            source = {"manifest": str(args.manifest),
                      "commit": document.get("git_commit")}
        elif args.repo and args.commit:
            commit = resolve_commit(args.repo, args.commit)
            expected = expected_from_git(args.repo, commit)
            source = {"repo": str(args.repo), "commit": commit}
        else:
            raise VerifyError("pass --manifest, or --repo together with --commit")

        actual, problems = scan_tree(tree)
        problems.extend(compare(actual, expected))
    except VerifyError as exc:
        payload = {"ok": False, "error": str(exc)}
        print(json.dumps(payload, ensure_ascii=False) if args.json else f"ERROR: {exc}",
              file=sys.stderr)
        return 3

    ok = not problems
    if args.json:
        print(json.dumps({"ok": ok, "tree": str(tree), "files": len(actual),
                          "expected": len(expected), "problems": problems,
                          **source}, ensure_ascii=False, indent=2))
    else:
        if ok:
            print(f"OK: {len(actual)} files match {source}")
        else:
            print(f"MISMATCH: {len(problems)} problem(s) in {tree}", file=sys.stderr)
            for problem in problems[:40]:
                print(f"  {problem}", file=sys.stderr)
            if len(problems) > 40:
                print(f"  ... and {len(problems) - 40} more", file=sys.stderr)
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())

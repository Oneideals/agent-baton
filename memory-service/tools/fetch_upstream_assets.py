#!/usr/bin/env python3
"""Fetch the pinned upstream Hindsight system tests and evals, read-only.

Only the two system test/eval directories and the upstream LICENSE are
extracted.  Model weights, virtualenvs, caches and logs are never fetched.  The
script writes a lock file with per-file SHA-256 so the inventory can be audited
without trusting the network again.

Nothing extracted is imported or executed.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tarfile
import time

PINNED_REPO = "https://github.com/hindsightai/hindsight"
PINNED_TAG = "v1.3.2"
PINNED_COMMIT = "a37f1f3bc7541195ffbb1492b34d957198475698"
EXTRACT_PATHS = ("hindsight-system-tests", "hindsight-system-evals", "LICENSE")
LOCK_NAME = "upstream-lock.json"
DEFAULT_DEST = pathlib.Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "upstream-hindsight"


class FetchError(RuntimeError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run(cmd: list[str], cwd: pathlib.Path | None = None) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if proc.returncode != 0:
        raise FetchError(f"{' '.join(cmd)} failed: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _check_dest(dest: pathlib.Path, force: bool) -> None:
    dest = dest.resolve()
    if dest == pathlib.Path("/").resolve() or dest == pathlib.Path.home().resolve():
        raise FetchError("refusing to use a filesystem or home root as the fetch destination")
    if dest.exists():
        if not dest.is_dir():
            raise FetchError("destination exists and is not a directory")
        entries = [p for p in dest.iterdir() if p.name != LOCK_NAME]
        if entries and not force:
            raise FetchError("destination is not empty; pass --force to refresh a previous fetch")
        if entries and force and not (dest / LOCK_NAME).is_file():
            raise FetchError("refusing to clear an unmarked destination; choose an empty directory")


def fetch(dest: pathlib.Path, *, force: bool = False) -> dict:
    dest = dest.resolve()
    _check_dest(dest, force)
    if dest.exists():
        for child in dest.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    dest.mkdir(parents=True, exist_ok=True)

    run(["git", "init", "-q"], dest)
    run(["git", "remote", "add", "origin", PINNED_REPO], dest)
    run(["git", "fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", PINNED_COMMIT], dest)
    head = run(["git", "rev-parse", "FETCH_HEAD"], dest).strip()
    if head != PINNED_COMMIT:
        raise FetchError(f"fetched commit {head} does not match the pin")
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "FETCH_HEAD", *EXTRACT_PATHS],
        cwd=str(dest),
        capture_output=True,
    )
    if archive.returncode != 0:
        raise FetchError(f"git archive failed: {archive.stderr.decode('utf-8', 'ignore')[:300]}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
        tar.extractall(dest, filter="data")
    shutil.rmtree(dest / ".git")

    files = []
    for path in sorted(dest.rglob("*")):
        if path.is_file() and path.name != LOCK_NAME and not path.is_symlink():
            data = path.read_bytes()
            files.append(
                {
                    "path": path.relative_to(dest).as_posix(),
                    "bytes": len(data),
                    "sha256": sha256_bytes(data),
                }
            )
    if not files:
        raise FetchError("no files were extracted")
    digest = hashlib.sha256()
    for row in files:
        digest.update(f"{row['path']}\0{row['sha256']}\0{row['bytes']}\n".encode())
    lock = {
        "schema_version": 1,
        "repo": PINNED_REPO,
        "tag": PINNED_TAG,
        "commit": PINNED_COMMIT,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "paths": list(EXTRACT_PATHS),
        "files": files,
        "manifest_sha256": digest.hexdigest(),
    }
    (dest / LOCK_NAME).write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return lock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=pathlib.Path, default=DEFAULT_DEST)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        lock = fetch(args.dest, force=args.force)
    except FetchError as exc:
        print(f"fetch error: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "ok": True,
                "dest": str(args.dest),
                "commit": lock["commit"],
                "files": len(lock["files"]),
                "manifest_sha256": lock["manifest_sha256"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

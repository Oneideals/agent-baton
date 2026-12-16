#!/usr/bin/env python3
"""Create an isolated BATON source snapshot for M0 validation.

The snapshot contains source needed to run BATON from a copy, but never the
live runtime state: `.agent-baton/`, indexes, logs, projections, registered
projects, caches or fleet workspaces.  Every file is hashed into a manifest so
later M0 checks can prove which bytes were tested.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Iterable

RUNTIME_DIRS = {".agent-baton", ".git", ".archify", ".pytest_cache", "__pycache__", ".venv", "node_modules", "non-git-fleets", "views"}
RUNTIME_NAMES = {"index.sqlite3", ".index.lock", "baton.log", "PROGRESS.md", "projects.json", ".DS_Store"}
RUNTIME_SUFFIXES = {".pyc", ".pyo"}
MARKER = ".snapshot-marker.json"


class SnapshotError(RuntimeError):
    pass


def _git(root: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise SnapshotError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _git_files(root: pathlib.Path) -> list[str]:
    tracked = _git(root, "ls-files", "-z").split("\0")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    return sorted({p for p in tracked + untracked if p})


def _excluded(rel: str) -> bool:
    parts = pathlib.PurePosixPath(rel).parts
    if any(part in RUNTIME_DIRS for part in parts):
        return True
    name = parts[-1]
    if name in RUNTIME_NAMES or pathlib.PurePosixPath(name).suffix in RUNTIME_SUFFIXES:
        return True
    return False


def _sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_hash(files: Iterable[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for row in sorted(files, key=lambda x: x["path"]):
        digest.update(f"{row['path']}\0{row['sha256']}\0{row['mode']}\n".encode())
    return digest.hexdigest()


def _clean_origin(root: pathlib.Path) -> str:
    try:
        origin = _git(root, "remote", "get-url", "origin").strip()
    except SnapshotError:
        return ""
    if "://" in origin:
        scheme, rest = origin.split("://", 1)
        if "@" in rest.split("/", 1)[0]:
            rest = rest.split("/", 1)[1]
        return f"{scheme}://{rest}"
    return origin


def _check_dest(source: pathlib.Path, dest: pathlib.Path, force: bool) -> None:
    source = source.resolve()
    dest = dest.resolve()
    if dest == source or source in dest.parents:
        raise SnapshotError("destination must be outside the source repository")
    if dest == pathlib.Path("/").resolve() or dest == pathlib.Path.home().resolve():
        raise SnapshotError("refusing to write the snapshot at a filesystem or home root")
    if dest.exists():
        if not dest.is_dir():
            raise SnapshotError("destination exists and is not a directory")
        entries = [p for p in dest.iterdir() if p.name != MARKER]
        if entries:
            marker = dest / MARKER
            if not force:
                raise SnapshotError("destination is not empty; pass --force to replace a previous snapshot")
            if not marker.is_file():
                raise SnapshotError("refusing to clear an unmarked destination; choose an empty directory")


def snapshot(source: pathlib.Path, dest: pathlib.Path, *, force: bool = False) -> dict[str, Any]:
    source = source.resolve()
    dest = dest.resolve()
    if not (source / ".git").exists():
        raise SnapshotError(f"source is not a git worktree: {source}")
    _check_dest(source, dest, force)

    dtype = _git(source, "cat-file", "-t", _git(source, "rev-parse", "HEAD").strip()).strip()
    if dtype != "commit":
        raise SnapshotError("source HEAD is not a commit")
    head = _git(source, "rev-parse", "HEAD").strip()
    all_files = _git_files(source)
    selected: list[str] = []
    excluded: list[str] = []
    symlinks: list[str] = []
    for rel in all_files:
        if _excluded(rel):
            excluded.append(rel)
            continue
        src = source / rel
        if src.is_symlink():
            symlinks.append(rel)
            continue
        if src.is_file():
            selected.append(rel)

    if dest.exists():
        for child in dest.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    dest.mkdir(parents=True, exist_ok=True)

    files: list[dict[str, Any]] = []
    for rel in selected:
        src = source / rel
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
        mode = stat.S_IMODE(src.stat().st_mode)
        os.chmod(out, mode)
        files.append({"path": rel, "sha256": _sha256(out), "size": out.stat().st_size, "mode": f"{mode:04o}"})

    # Verify every copied byte against the source, and that no runtime data leaked.
    for row in files:
        if _sha256(source / row["path"]) != row["sha256"] or _sha256(dest / row["path"]) != row["sha256"]:
            raise SnapshotError(f"copy verification failed: {row['path']}")
    for rel in excluded:
        if (dest / rel).exists():
            raise SnapshotError(f"runtime path leaked into snapshot: {rel}")

    tree = _tree_hash(files)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": {
            "root": str(source),
            "git_head": head,
            "git_origin": _clean_origin(source),
            "worktree_dirty": bool(_git(source, "status", "--short").strip()),
            "tracked_files": len(_git(source, "ls-files").splitlines()),
            "selected_files": len(files),
            "excluded_runtime_paths": len(excluded),
            "excluded_runtime_examples": sorted(excluded)[:20],
            "skipped_symlinks": sorted(symlinks),
        },
        "dest": str(dest),
        "excluded_patterns": {
            "runtime_dirs": sorted(RUNTIME_DIRS),
            "runtime_names": sorted(RUNTIME_NAMES),
            "runtime_suffixes": sorted(RUNTIME_SUFFIXES),
        },
        "files": files,
        "tree_sha256": tree,
    }
    marker = {"schema_version": 1, "tree_sha256": tree, "git_head": head, "generated_at": manifest["generated_at"]}
    (dest / MARKER).write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=pathlib.Path, required=True)
    parser.add_argument("--dest", type=pathlib.Path, required=True)
    parser.add_argument("--manifest", type=pathlib.Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest = snapshot(args.source, args.dest, force=args.force)
    except SnapshotError as exc:
        print(f"snapshot error: {exc}", file=sys.stderr)
        return 2
    manifest_path = args.manifest or args.dest.parent / f"{args.dest.name}.manifest.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "dest": manifest["dest"],
        "manifest": str(manifest_path),
        "files": len(manifest["files"]),
        "excluded_runtime_paths": manifest["source"]["excluded_runtime_paths"],
        "tree_sha256": manifest["tree_sha256"],
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Inventory the P0 Hindsight assets and their redistribution conditions.

P0 assets owned by this repository are MIT-licensed.  Upstream Hindsight is MIT
licensed (Vectorize AI, Inc.) at the pinned commit.  Model weights, virtualenvs,
caches, logs, real memory, transcripts and private replay reports are never
copied into the inventory; they are listed as excluded.

The script only reads bytes.  It never imports or executes upstream code.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import subprocess
import sys
import time

PINNED_REPO = "https://github.com/hindsightai/hindsight"
PINNED_TAG = "v1.3.2"
PINNED_COMMIT = "a37f1f3bc7541195ffbb1492b34d957198475698"
UPSTREAM_LICENSE_MARKER = "MIT License"
UPSTREAM_COPYRIGHT_MARKER = "Vectorize AI, Inc."

OWNED_ASSETS = [
    ("docs/runbooks/hindsight-upgrade.md", "runbook"),
    ("tests/test_hindsight_service.py", "offline-test"),
    ("integrations/hindsight/README.md", "integration-guide"),
    ("integrations/hindsight/requirements.txt", "dependency-pin"),
    ("integrations/hindsight/service.py", "service-shim"),
]

ABSOLUTE_PATH = re.compile(r"/(?:Users|Volumes)/|/private/tmp/|[\\/]site-packages[\\/]")
SECRET_PATTERNS = {
    "aws-access-key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "github-token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    "slack-token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    "openai-style-key": re.compile(r"sk-[A-Za-z0-9]{20,}"),
    "private-key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}
LOCAL_LINK = re.compile(r"\]\(([^)#][^)]*)\)")
TEXT_SUFFIXES = {".md", ".py", ".json", ".txt", ".toml", ".yaml", ".yml"}


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def manifest_digest(rows: list[dict]) -> str:
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda item: item["path"]):
        digest.update(f"{row['path']}\0{row['sha256']}\0{row['bytes']}\n".encode())
    return digest.hexdigest()


def scan_text(text: str) -> list[dict]:
    findings: list[dict] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        if ABSOLUTE_PATH.search(line):
            findings.append({"kind": "absolute-path", "detail": ABSOLUTE_PATH.search(line).group(0), "line": line_number})
        for name, pattern in SECRET_PATTERNS.items():
            if pattern.search(line):
                findings.append({"kind": "secret-pattern", "detail": name, "line": line_number})
    return findings


def local_links(path: pathlib.Path) -> list[pathlib.Path]:
    links: list[pathlib.Path] = []
    if path.suffix not in TEXT_SUFFIXES:
        return links
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return links
    for match in LOCAL_LINK.finditer(text):
        target = match.group(1).strip().split(" ", 1)[0]
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        links.append((path.parent / target).resolve())
    return links


def audit_owned(root: pathlib.Path) -> tuple[list[dict], list[dict], list[str]]:
    rows: list[dict] = []
    findings: list[dict] = []
    missing: list[str] = []
    for rel, role in OWNED_ASSETS:
        path = root / rel
        if not path.is_file():
            missing.append(rel)
            continue
        data = path.read_bytes()
        rows.append(
            {
                "path": rel,
                "role": role,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "license": "MIT",
                "redistributable": True,
            }
        )
        if path.suffix in TEXT_SUFFIXES:
            findings.extend({"path": rel, **item} for item in scan_text(data.decode("utf-8", errors="ignore")))
    return rows, findings, missing


def check_links(root: pathlib.Path) -> dict:
    checked = 0
    missing: list[dict] = []
    for rel, _ in OWNED_ASSETS:
        path = root / rel
        if not path.is_file() or path.suffix != ".md":
            continue
        for target in local_links(path):
            checked += 1
            try:
                target.relative_to(root.resolve())
            except ValueError:
                missing.append({"from": rel, "target": str(target), "reason": "outside repository"})
                continue
            if not target.exists():
                missing.append({"from": rel, "target": str(target.relative_to(root.resolve())), "reason": "missing"})
    return {"checked": checked, "missing": missing}


def audit_upstream(directory: pathlib.Path, license_path: pathlib.Path | None, commit: str) -> dict:
    report: dict = {
        "repo": PINNED_REPO,
        "tag": PINNED_TAG,
        "commit": commit,
        "commit_matches_pin": commit == PINNED_COMMIT,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "license": "unknown",
        "license_sha256": "",
        "license_text_verified": False,
        "files": [],
    }
    if license_path and license_path.is_file():
        text = license_path.read_text(encoding="utf-8", errors="ignore")
        report["license_sha256"] = sha256(license_path)
        report["license"] = "MIT" if UPSTREAM_LICENSE_MARKER in text else "unknown"
        report["license_text_verified"] = UPSTREAM_LICENSE_MARKER in text and UPSTREAM_COPYRIGHT_MARKER in text
    for group in ("hindsight-system-tests", "hindsight-system-evals"):
        group_root = directory / group
        rows = []
        if group_root.is_dir():
            for path in sorted(group_root.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    data = path.read_bytes()
                    rows.append(
                        {
                            "path": path.relative_to(directory).as_posix(),
                            "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    )
        report["files"].extend(rows)
        report[group.replace("-", "_")] = {
            "count": len(rows),
            "bytes": sum(row["bytes"] for row in rows),
            "manifest_sha256": manifest_digest(rows),
        }
    report["total"] = {
        "count": len(report["files"]),
        "bytes": sum(row["bytes"] for row in report["files"]),
        "manifest_sha256": manifest_digest(report["files"]),
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baton-root", type=pathlib.Path, required=True)
    parser.add_argument("--upstream-dir", type=pathlib.Path)
    parser.add_argument("--upstream-license", type=pathlib.Path)
    parser.add_argument("--upstream-commit", default=PINNED_COMMIT)
    parser.add_argument("--output", type=pathlib.Path, required=True)
    args = parser.parse_args(argv)

    root = args.baton_root.resolve()
    owned, findings, missing_owned = audit_owned(root)
    links = check_links(root)
    license_path = root / "LICENSE"
    license_text = license_path.read_text(encoding="utf-8", errors="ignore") if license_path.is_file() else ""

    upstream = None
    if args.upstream_dir:
        upstream = audit_upstream(args.upstream_dir.resolve(), args.upstream_license, args.upstream_commit)

    missing = [
        {"path": rel, "reason": "expected P0 asset not found"} for rel in missing_owned
    ] + [{"path": item["target"], "reason": f"referenced by {item['from']}: {item['reason']}"} for item in links["missing"]]
    missing.extend(
        [
            {"path": "original local P0 checkout", "reason": "not found on this machine; reproduced from the pinned upstream commit instead"},
            {"path": "private replay reports", "reason": "intentionally not in the repository; private evidence only"},
            {"path": "model weights and ONNX snapshots", "reason": "downloaded by the isolated service, never vendored"},
        ]
    )

    absolute = [item for item in findings if item["kind"] == "absolute-path"]
    secrets = [item for item in findings if item["kind"] == "secret-pattern"]
    checks = {
        "baton_license_is_mit": "MIT License" in license_text,
        "owned_assets_complete": not missing_owned,
        "local_links_resolve": not links["missing"],
        "no_absolute_paths": not absolute,
        "no_secret_findings": not secrets,
    }
    if upstream is not None:
        checks["upstream_commit_matches_pin"] = upstream["commit_matches_pin"]
        checks["upstream_license_is_mit"] = upstream["license"] == "MIT"
        checks["upstream_license_text_verified"] = upstream["license_text_verified"]
        checks["upstream_samples_present"] = upstream["total"]["count"] > 0

    report = {
        "schema_version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "baton": {
            "root": str(root),
            "git_head": subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
            "worktree_dirty": bool(subprocess.run(["git", "-C", str(root), "status", "--short"], capture_output=True, text=True).stdout.strip()),
            "license": "MIT" if checks["baton_license_is_mit"] else "unknown",
            "license_sha256": sha256(license_path) if license_path.is_file() else "",
        },
        "owned": {
            "count": len(owned),
            "bytes": sum(row["bytes"] for row in owned),
            "manifest_sha256": manifest_digest(owned),
            "files": owned,
        },
        "upstream": upstream,
        "reference_checks": {
            "local_links": links,
            "absolute_path_findings": absolute,
            "secret_findings": secrets,
        },
        "missing": missing,
        "not_redistributed": [
            "real BATON memory and event logs",
            "agent transcripts and private replay reports",
            "model weights, ONNX files and Hugging Face caches",
            "virtualenvs, database dumps and service logs",
            "credentials, tokens and user home paths",
        ],
        "checks": checks,
        "ok": all(checks.values()),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "ok": report["ok"],
        "owned": report["owned"]["count"],
        "upstream_files": upstream["total"]["count"] if upstream else 0,
        "missing": len(missing),
        "absolute_paths": len(absolute),
        "secrets": len(secrets),
        "report": str(args.output),
    }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Human-run helper: approve pushes for the current repo and current HEAD."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import subprocess
import tempfile
from typing import Optional, Sequence


def approval_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HOME") or pathlib.Path.home()) / ".config/baton/push-approved.json"


def git_output(repo: str, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, timeout=5,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Approve the current repo HEAD for push")
    parser.add_argument("--minutes", type=int, default=30)
    parser.add_argument("--repo", default=None)
    args = parser.parse_args(argv)

    repo = args.repo or os.getcwd()
    try:
        root = git_output(repo, "rev-parse", "--show-toplevel")
        head = git_output(root, "rev-parse", "--verify", "HEAD")
    except Exception as exc:
        print(f"无法解析仓库或 HEAD：{exc}")
        return 1

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    data = {
        "repo": root,
        "head": head,
        "approved_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": (now + dt.timedelta(minutes=args.minutes)).isoformat().replace("+00:00", "Z"),
    }
    target = approval_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".push-approved-", suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        os.chmod(target, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    print(f"已批准推送：{root} HEAD {head[:7]}（{args.minutes} 分钟内有效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

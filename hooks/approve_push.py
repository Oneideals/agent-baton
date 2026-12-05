#!/usr/bin/env python3
"""Human-run helper: approve pushes for the current repo and current HEAD.

Physical-presence guard:
- In an interactive human terminal (`sys.stdin.isatty()`), issues the approval directly.
- In a non-interactive subprocess (e.g. an AI agent without PreToolUse hooks trying
  to mint its own approval), requires clicking "允许" on a macOS system dialog first.
- Automated unit tests may bypass the TTY check ONLY when both `BATON_TEST=1` AND
  `HOME` points outside the real user home directory.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import pwd
import subprocess
import sys
import tempfile
from typing import Optional, Sequence

APPLESCRIPT_APPROVE = """\
on run argv
    set repoPath to item 1 of argv
    set headSha to item 2 of argv
    set mins to item 3 of argv
    set msgText to "正在签发推送预授权（" & mins & " 分钟）：" & return & repoPath & return & "HEAD：" & headSha
    display dialog msgText buttons {"拒绝", "允许"} default button "拒绝" with title "Baton 预授权确认" giving up after 45
end run
"""


def _real_user_home() -> pathlib.Path:
    try:
        return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except Exception:
        return pathlib.Path.home().resolve()


def _effective_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("HOME") or pathlib.Path.home()).resolve()


def _is_isolated_test_env() -> bool:
    if os.environ.get("BATON_TEST") != "1":
        return False
    return _effective_home() != _real_user_home()


def _confirm_non_tty_human(repo: str, head_short: str, minutes: int) -> bool:
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-e", APPLESCRIPT_APPROVE, "--", repo, head_short, str(minutes)],
            capture_output=True, text=True, timeout=50,
        )
    except Exception:
        return False
    out = (res.stdout or "") + (res.stderr or "")
    return res.returncode == 0 and "gave up:true" not in out and "button returned:允许" in out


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

    if args.minutes <= 0 or args.minutes > 240:
        print("授权时长需在 1–240 分钟之间", file=sys.stderr)
        return 1

    repo = args.repo or os.getcwd()
    try:
        root = git_output(repo, "rev-parse", "--show-toplevel")
        head = git_output(root, "rev-parse", "--verify", "HEAD")
    except Exception as exc:
        print(f"无法解析仓库或 HEAD：{exc}", file=sys.stderr)
        return 1

    if not sys.stdin.isatty() and not _is_isolated_test_env():
        if not _confirm_non_tty_human(root, head[:7], args.minutes):
            print("拒绝签发：当前非交互式人类终端，且未通过系统弹窗确认。", file=sys.stderr)
            return 2

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    expires_str = (now + dt.timedelta(minutes=args.minutes)).isoformat().replace("+00:00", "Z")
    entry = {
        "repo": root,
        "head": head,
        "approved_at": now.isoformat().replace("+00:00", "Z"),
        "expires_at": expires_str,
        "source": "tty" if sys.stdin.isatty() else "dialog_or_test",
    }
    target = approval_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    approvals = {}
    try:
        prev = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(prev, dict):
            if isinstance(prev.get("approvals"), dict):
                approvals.update({str(k): v for k, v in prev["approvals"].items() if isinstance(v, dict)})
            prev_repo = prev.get("repo") or prev.get("root") or prev.get("path")
            prev_head = prev.get("head") or prev.get("sha") or prev.get("git_head")
            if isinstance(prev_repo, str) and isinstance(prev_head, str):
                prev_key = str(pathlib.Path(os.path.expanduser(prev_repo)).resolve())
                approvals.setdefault(prev_key, {
                    "repo": prev_repo,
                    "head": prev_head,
                    "approved_at": prev.get("approved_at"),
                    "expires_at": prev.get("expires_at"),
                    "source": prev.get("source"),
                })
    except Exception:
        pass
    norm_key = str(pathlib.Path(os.path.expanduser(root)).resolve())
    approvals[norm_key] = entry
    data = dict(entry, approvals=approvals)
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

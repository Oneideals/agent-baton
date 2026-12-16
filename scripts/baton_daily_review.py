#!/usr/bin/env python3
"""Deterministic Obsidian projection; never call models or write memory events.

The vault must already exist. State and backups live outside it. launchd may
invoke this frequently: the date checkpoint makes completed runs no-ops.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from baton_core import Store, atomic_write

FORMAT_VERSION = 1


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def frontmatter(text: str) -> str:
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)
    return match.group(1) if match else ""


def managed(text: str) -> bool:
    return bool(re.search(r"^generated: true\s*$", frontmatter(text), re.M))


def note(text: str, rel: str, now: dt.datetime, previous: str = "") -> str:
    """Format only the derived page, never its source event or inline code."""
    fm = frontmatter(text)
    body = text.split("---", 2)[2].strip() if fm else text.strip()
    lines = body.splitlines()
    heading = lines.pop(0).removeprefix("# ") if lines else Path(rel).stem
    daily = rel.startswith("每日复盘/")
    title = ("📅 " if daily else "🧠 ") + heading
    date = Path(rel).stem if daily else now.date().isoformat()
    old_created = re.search(r'^created: ["\']?(\d{4}-\d{2}-\d{2})', frontmatter(previous), re.M)
    created = old_created.group(1) if old_created else date
    tag = "BATON/每日复盘" if daily else "BATON/长期记忆"
    q = lambda value: json.dumps(value, ensure_ascii=False)
    header = ["---", f"title: {q(title)}", f"aliases: [{q(heading)}]", "tags:",
              f"  - {tag}", f"category: {'每日复盘' if daily else '长期记忆'}",
              "status: active", f"created: {created}", f"updated: {now.date().isoformat()}",
              "generated: true"]
    if daily:
        header.append(f"date: {date}")
    header.extend(["---", "", f"# {title}", "", "本页是 BATON 事件的确定性展示，不是模型提炼出的新事实。", "",
                   "> [!important] 记忆真相不变", "> 只读取公开事件和显式长期记忆，不调用模型，不执行 `baton remember`。", "",
                   "> [!tip] 按需检索", "> 开始任务时优先使用 `baton recall --project <root>`，无需加载整个库。", "",
                   "> [!warning] 自动生成页面", "> 请在独立笔记中编辑手工内容。本页可重建；旧版本在本机任务状态目录中备份。", "",
                   "## 1. 一分钟速查", "", "| 项目 | 内容 |", "| --- | --- |",
                   f"| 页面 | {heading} |", f"| 日期 | {date} |",
                   "| 来源 | BATON 公开事件／显式长期记忆 |", "| 模型回写 | 关闭 |", "",
                   "## 2. 事件记录" if daily else "## 2. 记忆与索引", ""])
    section = 0
    for line in lines:
        if re.match(r"^#{2,3} ", line):
            section += 1
            heading_text = line.split(" ", 1)[1]
            if line.startswith("### ") or heading_text.startswith("/"):
                heading_text = "`" + heading_text.replace("`", "\\`") + "`"
            line = f"### 2.{section} " + heading_text
        # Keep paths, keys, links and inline-code tokens byte-for-byte intact.
        pieces = re.split(r"(`[^`]*`|\[\[.*?\]\]|\[[^\]]*\]\([^)]*\)|https?://[^\s<>`，。；！？、]+)", line)
        for i in range(1, len(pieces), 2):
            if pieces[i].startswith(("https://", "http://")):
                url = pieces[i].rstrip(".,;:!?)\"]")
                pieces[i] = "[参考链接](" + url + ")" + pieces[i][len(url):]
        for i in range(0, len(pieces), 2):
            pieces[i] = re.sub(r"([一-鿿])([A-Za-z0-9])", r"\1 \2", pieces[i])
            pieces[i] = re.sub(r"([A-Za-z0-9])([一-鿿])", r"\1 \2", pieces[i])
        header.append("".join(pieces))
    header.extend(["", "## 5. 更新记录", "", "| 日期 | 更新内容 |", "| --- | --- |",
                   f"| {now.date().isoformat()} | 从 BATON 公开数据重新生成；模型提炼与回写保持关闭 |", ""])
    return "\n".join(header)


def read_bound(path: Path, identity: dict) -> dict:
    if not path.exists():
        return {}
    if path.is_symlink():
        raise ValueError(f"state must not be a symlink: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or any(data.get(k) != v for k, v in identity.items()):
        raise ValueError(f"state identity mismatch: {path}")
    hashes = data.get("hashes", {})
    if not isinstance(hashes, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{64}", v)
        for k, v in hashes.items()
    ):
        raise ValueError(f"invalid state hashes: {path}")
    return data


def check_target(vault: Path, rel: str) -> Path:
    path = vault / rel
    if Path(rel).is_absolute() or ".." in Path(rel).parts:
        raise ValueError("invalid generated path")
    for part in (path, *path.parents):
        if part == vault:
            break
        if part.is_symlink():
            raise ValueError(f"generated path must not be a symlink: {part}")
    if path.exists() and not path.is_file():
        raise ValueError(f"generated path is not a file: {path}")
    return path


def run(root: Path, vault: Path, state: Path, *, now: dt.datetime | None = None,
        timezone: str = "Asia/Shanghai", hour: int = 22, require_mount: Path | None = None,
        store_factory=Store) -> dict:
    zone = ZoneInfo(timezone)
    now = (now or dt.datetime.now(zone)).astimezone(zone)
    root, vault, state = (p.expanduser().absolute() for p in (root, vault, state))
    if not root.is_dir() or not (root / "projects.json").is_file():
        raise ValueError("existing BATON root and registry required")
    if require_mount is not None:
        mount = require_mount.expanduser().absolute()
        if not os.path.ismount(mount) or not vault.is_relative_to(mount):
            raise ValueError("required vault volume is not mounted")
    if not vault.is_dir() or vault.is_symlink():
        raise ValueError("existing non-symlink vault required; refusing to create a vault")
    root, vault = root.resolve(), vault.resolve()
    if state.resolve().is_relative_to(vault) or state.is_symlink():
        raise ValueError("state must be outside the vault and not a symlink")
    due = now.date() if now.hour >= hour else now.date() - dt.timedelta(days=1)
    identity = {"version": 1, "root": str(root), "vault": str(vault), "timezone": timezone, "hour": hour}
    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = state.with_suffix(".lock")
    if lock.is_symlink():
        raise ValueError("lock must not be a symlink")
    with lock.open("a+") as handle:
        os.chmod(lock, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        checkpoint = read_bound(state, identity)
        journal_path = state.with_suffix(".pending.json")
        journal = read_bound(journal_path, identity)
        tracked = checkpoint.get("hashes", {})
        if checkpoint:
            required = {"AI-Agents-Memory.md", "长期记忆/永久记忆.md", "长期记忆/永久记忆-全量.md"}
            if not required.issubset(tracked) or len(tracked) < 10:
                raise ValueError("incomplete checkpoint: generated page hashes missing")
            if dt.date.fromisoformat(checkpoint["since"]) > dt.date.fromisoformat(checkpoint["through"]):
                raise ValueError("invalid checkpoint date range")
        recovery = journal.get("hashes", {})
        for rel, expected in tracked.items():
            path = check_target(vault, rel)
            if path.exists() and digest(path.read_bytes()) not in (expected, recovery.get(rel)):
                raise ValueError(f"generated page edited outside this job; preserving it: {rel}")
        cursor = dt.date.fromisoformat(checkpoint["through"]) if checkpoint else None
        if cursor and cursor > due:
            raise ValueError("checkpoint is ahead of the current due date")
        format_refresh = bool(checkpoint) and checkpoint.get("format_version") != FORMAT_VERSION
        store = store_factory(root)
        # An unavailable source is not an empty snapshot, even on a same-day
        # no-op. Validate every source this job reads — the service memory
        # snapshot and the BATON business partitions — before any page or
        # checkpoint write, so a corrupt workbench/archive/project log can never
        # be hidden behind an up-to-date checkpoint.
        memory_pages = store.render_memory_index(now.isoformat(), strict=True)
        store.all_events(strict=True)
        if cursor == due and not format_refresh and all(check_target(vault, rel).exists() for rel in tracked):
            return {"status": "up-to-date", "through": str(due), "model_writeback": False}
        if checkpoint:
            start = dt.date.fromisoformat(checkpoint["since"])
        else:
            dates = []
            for path in (vault / "每日复盘").glob("*.md"):
                try:
                    day = dt.date.fromisoformat(path.stem)
                except ValueError:
                    continue
                if day <= due:
                    dates.append(day)
            start = max(dates) if dates else due
        days = []
        day = start
        while day <= due:
            path = check_target(vault, f"每日复盘/{day}.md")
            if cursor is None or format_refresh or day >= cursor or not path.exists():
                days.append(day)
            day += dt.timedelta(days=1)
        pages, event_counts = {}, {}
        for day in days:
            text, count = store.render_daily_review(day, zone, strict=True)
            pages[f"每日复盘/{day}.md"] = text
            event_counts[str(day)] = count
        pages.update({"长期记忆/" + rel: text for rel, text in memory_pages.items()})
        pages["AI-Agents-Memory.md"] = store.render_memory_landing(now.isoformat())
        rendered, previous = {}, {}
        # Validate the entire write set before changing even the first page.
        for rel, text in pages.items():
            path = check_target(vault, rel)
            old = path.read_bytes() if path.exists() else None
            if old is not None and not managed(old.decode("utf-8")):
                raise ValueError(f"refusing to replace a handwritten page: {rel}")
            if old is not None and rel in recovery and rel not in tracked and digest(old) != recovery[rel]:
                raise ValueError(f"interrupted-run page edited outside this job: {rel}")
            previous[rel] = old
            rendered[rel] = note(text, rel, now, old.decode("utf-8") if old else "").encode("utf-8")
        changed = {rel: data for rel, data in rendered.items() if data != previous[rel]}
        backup_base = state.parent / "backups"
        if backup_base.is_symlink():
            raise ValueError("backup directory must not be a symlink")
        backup_base.mkdir(mode=0o700, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix=now.strftime("%Y%m%d-%H%M%S-"), dir=backup_base))
        for rel in changed:
            if previous[rel] is not None:
                dest = backup / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(previous[rel])
                os.chmod(dest, 0o600)
        hashes = dict(tracked, **{rel: digest(data) for rel, data in rendered.items()})
        atomic_write(backup / "manifest.json", json.dumps({"through": str(due), "changed": list(changed)}, ensure_ascii=False) + "\n")
        atomic_write(journal_path, json.dumps(dict(identity, hashes=hashes), ensure_ascii=False) + "\n")
        for rel, data in changed.items():
            if require_mount is not None and not os.path.ismount(require_mount):
                raise ValueError("vault volume disappeared during rendering")
            path = check_target(vault, rel)
            # Detect an editor changing the page during plan generation/backup.
            actual = path.read_bytes() if path.exists() else None
            if actual != previous[rel]:
                raise ValueError(f"page changed during rendering; preserving it: {rel}")
            atomic_write(path, data.decode("utf-8"), mode=0o644)
        result = dict(identity, since=str(start), through=str(due), hashes=hashes,
                      last_success=now.isoformat(), days=len(days), events=event_counts,
                      changed=len(changed), backup=str(backup), model_writeback=False,
                      format_version=FORMAT_VERSION)
        atomic_write(state, json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        journal_path.unlink()
        return {"status": "completed", **result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("AGENT_BATON_HOME", "~/.agent-baton")))
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--hour", type=int, choices=range(24), default=22)
    parser.add_argument("--require-mount", type=Path)
    parser.add_argument('--related-project', type=Path, action='append', default=[],
                        help='include offline memory review groups in JSON only (repeatable)')
    args = parser.parse_args()
    try:
        result = run(args.root, args.vault, args.state, timezone=args.timezone,
                     hour=args.hour, require_mount=args.require_mount)
        if args.related_project:
            from subprocess import TimeoutExpired
            from baton_text3 import Project, SemanticError
            from baton_agent_context import ReadOnlyStore, git_root
            result['related_review'] = []
            for path in args.related_project:
                try:
                    project = git_root(path)
                    if project is None:
                        raise ValueError('not a project')
                    review = Project(ReadOnlyStore(args.root, project), project).review()
                except (OSError, ValueError, SemanticError, TimeoutExpired):
                    review = {'status': 'unavailable', 'groups': []}
                result['related_review'].append(dict(review, project=str(path)))
    except Exception as exc:
        print(json.dumps({"status": "failed", "error": str(exc), "model_writeback": False}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

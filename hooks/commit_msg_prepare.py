#!/usr/bin/env python3
"""Prepare commit message helper invoked by hooks/prepare-commit-msg (Python 3.9+ stdlib only)."""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys
from collections import Counter
from typing import Dict, List, Optional, Tuple


EXEMPT_FIRST_LINE = re.compile(
    r"^(Merge\b|fixup!|squash!|wip(\([^)]+\))?:|checkpoint(\([^)]+\))?:|chore\(baton\):)",
    re.IGNORECASE,
)
HEADER_PREFIX_RE = re.compile(r"^([a-zA-Z]+)(?:\([^\)]+\))?(!)?:\s+\S")
HEADER_NO_SPACE_RE = re.compile(r"^([a-zA-Z]+(?:\([^\)]+\))?!?:)(\S.*)$")
KNOWN_TYPES = frozenset({
    "docs", "test", "tests", "chore", "style", "ci", "build", "refactor", "fix",
    "feat", "perf", "revert",
})
MAX_LISTED_FILES = 25
META_LINE_RE = re.compile(r"^\s*(Agent Tool|Session ID|Baton-Session):", re.IGNORECASE)
AGENT_COAUTHOR_RE = re.compile(
    r"^\s*Co-Authored-By:.*(claude|codex|antigravity|agy|alma|workbuddy|qoder|zcode|hunyuan|deepseek|copilot|gemini|cursor|智能体"
    r"|\bagent\b|\bbot\b|\bassistant\b|noreply@anthropic\.com|noreply@openai\.com)",
    re.IGNORECASE,
)
KNOWN_TRAILER_RE = re.compile(
    r"^(?:Signed-off-by|Co-Authored-By|Baton-Trace|Change-Id|Reviewed-by|Acked-by|Fixes|Closes|Refs):\s+\S",
    re.IGNORECASE,
)
SCISSORS_LINE_RE = re.compile(r"^#\s*-+\s*>8\s*-+\s*$")
GIT_COMMENT_LINE_RE = re.compile(r"^#(?:\s|$)")
FIVE_SECTION_RE = re.compile(r"^\s*## [1-5]\.\s")
BATON_AUTO_BLOCK_HEADER_RE = re.compile(r"^(改动明细|改动文件)（.*）\s*[：:]\s*$")
BATON_SCOPE_SECTION_RE = re.compile(r"^改动范围（", re.MULTILINE)
BATON_META_PREFIXES = ("PROGRESS.md", ".agent-baton", ".agent-baton.md")

SCOPE_SKIP_DIRS = frozenset({"src", "app", "packages", "pkg", "cmd", "internal"})


def _is_baton_meta(path: str) -> bool:
    norm = path.strip().strip("/")
    return any(norm == m or norm.startswith(m + "/") for m in BATON_META_PREFIXES)


def _strip_ai_metadata(lines: List[str]) -> List[str]:
    return [ln for ln in lines if not META_LINE_RE.match(ln) and not AGENT_COAUTHOR_RE.match(ln)]


def _split_scissors(raw_message: str) -> Tuple[List[str], str]:
    """Split raw edit message into `(editable_lines, exact_scissors_tail)`."""
    lines = raw_message.splitlines(keepends=True)
    for idx, ln in enumerate(lines):
        if SCISSORS_LINE_RE.match(ln.rstrip("\r\n")):
            editable = [x.rstrip("\r\n") for x in lines[:idx]]
            return editable, "".join(lines[idx:])
    return [x.rstrip("\r\n") for x in lines], ""


def _run_cached_diff(base_cmd: List[str], base_rev: Optional[str] = None) -> List[Tuple[str, str, int, int, bool]]:
    ns_args = [*base_cmd, "diff", "--cached", "--name-status", "-z"]
    nm_args = [*base_cmd, "diff", "--cached", "--numstat", "-z"]
    if base_rev:
        ns_args.append(base_rev)
        nm_args.append(base_rev)

    ns_res = subprocess.run(ns_args, capture_output=True, text=True, errors="replace", timeout=5)
    if ns_res.returncode != 0 or not ns_res.stdout:
        return []

    raw_ns = ns_res.stdout.split("\0")
    entries: List[Tuple[str, str]] = []
    i = 0
    while i < len(raw_ns):
        st = raw_ns[i]
        if not st:
            i += 1
            continue
        code = st[0].upper()
        if code in ("R", "C") and i + 2 < len(raw_ns):
            path = raw_ns[i + 2]
            i += 3
        elif i + 1 < len(raw_ns):
            path = raw_ns[i + 1]
            i += 2
        else:
            break
        entries.append((code, path))

    numstat: Dict[str, Tuple[int, int, bool]] = {}
    nm_res = subprocess.run(nm_args, capture_output=True, text=True, errors="replace", timeout=5)
    if nm_res.returncode == 0 and nm_res.stdout:
        parts = nm_res.stdout.split("\0")
        j = 0
        while j < len(parts):
            tok = parts[j]
            if not tok:
                j += 1
                continue
            m = re.match(r"^(\d+|-)\t(\d+|-)\t(.*)$", tok)
            if not m:
                j += 1
                continue
            ins_s, del_s, path_tail = m.group(1), m.group(2), m.group(3)
            is_bin = ins_s == "-" or del_s == "-"
            ins = 0 if is_bin else int(ins_s)
            dels = 0 if is_bin else int(del_s)
            if path_tail == "" and j + 2 < len(parts):
                target_path = parts[j + 2]
                j += 3
            else:
                target_path = path_tail
                j += 1
            numstat[target_path] = (ins, dels, is_bin)

    non_meta = [(st, p, *numstat.get(p, (0, 0, False))) for st, p in entries if not _is_baton_meta(p)]
    if non_meta:
        return non_meta
    return [(st, p, *numstat.get(p, (0, 0, False))) for st, p in entries]


def _collect_staged_diff(
    repo_dir: pathlib.Path, commit_source: str = "", commit_sha: str = ""
) -> List[Tuple[str, str, int, int, bool]]:
    """Return `[(status_code, path, ins, dels, is_binary), ...]` compatible with unborn HEAD & amend."""
    base_cmd = ["git", "-C", str(repo_dir), "-c", "core.quotepath=false"]
    is_amend = commit_source == "commit" and commit_sha == "HEAD"
    rows: List[Tuple[str, str, int, int, bool]] = [] if is_amend else _run_cached_diff(base_cmd)
    if is_amend or (not rows and commit_source == "commit"):
        # `git commit --amend` (with or without extra staged files) diffs staged index against HEAD~1 / empty tree
        parent_res = subprocess.run(
            [*base_cmd, "rev-parse", "--verify", "HEAD~1"],
            capture_output=True, text=True, timeout=3,
        )
        if parent_res.returncode == 0 and parent_res.stdout.strip():
            rows = _run_cached_diff(base_cmd, "HEAD~1")
        else:
            head_res = subprocess.run(
                [*base_cmd, "rev-parse", "--verify", "HEAD"],
                capture_output=True, text=True, timeout=3,
            )
            if head_res.returncode == 0:
                rows = _run_cached_diff(base_cmd, "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
    return rows


def _derive_scope(files: List[Tuple[str, str, int, int, bool]]) -> str:
    counts: Counter[str] = Counter()
    for _, path, _, _, _ in files:
        parts = pathlib.PurePosixPath(path).parts
        if len(parts) <= 1:
            counts["core"] += 1
        elif parts[0] in SCOPE_SKIP_DIRS and len(parts) > 2:
            counts[parts[1]] += 1
        else:
            counts[parts[0]] += 1
    if not counts:
        return "core"
    return counts.most_common(1)[0][0]


def _derive_type(subject: str, files: List[Tuple[str, str, int, int, bool]]) -> str:
    paths = [f[1] for f in files]
    if paths:
        if all(p.startswith("tests/") or pathlib.PurePosixPath(p).name.startswith("test_") for p in paths):
            return "test"
        if all(p.endswith(".md") or p.startswith("docs/") for p in paths):
            return "docs"
        if all(p.startswith(".github/") for p in paths):
            return "ci"
        if all(
            p in (".gitignore", ".dockerignore", "pytest.ini", "Makefile")
            or p.endswith((".toml", ".yaml", ".yml"))
            for p in paths
        ):
            return "chore"
    low = subject.lower()
    if any(k in low for k in ("fix", "bug", "repair", "修复", "修正", "解决", "报错", "异常", "补丁")):
        return "fix"
    if any(k in low for k in ("refactor", "cleanup", "重构", "简化", "整理")):
        return "refactor"
    if any(k in low for k in ("perf", "optimi", "性能", "加速", "优化")):
        return "perf"
    if any(k in low for k in ("revert", "回滚", "回退")):
        return "revert"
    if any(k in low for k in ("docs", "readme", "文档")):
        return "docs"
    if any(k in low for k in ("test", "单测", "测试")):
        return "test"
    if any(k in low for k in ("feat", "add", "support", "implement", "新增", "支持", "实现")):
        return "feat"
    if files and all(st == "A" for st, _, _, _, _ in files):
        return "feat"
    return "fix"


def _active_lease_summary(repo_dir: pathlib.Path) -> str:
    """Fast local lookup of the active lease summary without invoking CLI subprocesses."""
    events_path = repo_dir / ".agent-baton" / "events.jsonl"
    if not events_path.is_file():
        return ""
    try:
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    active: Dict[str, str] = {}
    for raw in lines[-200:]:
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except Exception:
            continue
        kind = str(ev.get("kind") or "")
        sid = str(ev.get("session_id") or "")
        if kind == "start" and sid:
            active[sid] = str(ev.get("summary") or "").strip()
        elif kind in ("finish", "abort") and sid:
            active.pop(sid, None)
    if active:
        return list(active.values())[-1]
    return ""


def _strip_auto_file_blocks(lines: List[str]) -> Tuple[List[str], Optional[str]]:
    """Remove prior auto-generated `改动明细`/`改动文件` blocks and return `(clean_lines, prev_kind)`."""
    out: List[str] = []
    prev_kind: Optional[str] = None
    i = 0
    while i < len(lines):
        m = BATON_AUTO_BLOCK_HEADER_RE.match(lines[i].strip())
        if m:
            prev_kind = m.group(1)
            i += 1
            while i < len(lines):
                stripped = lines[i].strip()
                if stripped.startswith("- [") or stripped == "":
                    i += 1
                    continue
                break
            continue
        out.append(lines[i])
        i += 1
    while out and not out[-1].strip():
        out.pop()
    while out and not out[0].strip():
        out.pop(0)
    return out, prev_kind


def _format_staged_file_block(heading_kind: str, files: List[Tuple[str, str, int, int, bool]]) -> List[str]:
    total_ins = sum(f[2] for f in files)
    total_dels = sum(f[3] for f in files)
    out = [f"{heading_kind}（{len(files)} 个文件，+{total_ins} / -{total_dels} 行）："]
    for st, path, ins, dels, is_bin in files[:MAX_LISTED_FILES]:
        diff_str = "(bin)" if is_bin else f"+{ins} / -{dels}"
        out.append(f"- [{st}] `{path}` ({diff_str})")
    if len(files) > MAX_LISTED_FILES:
        out.append(f"- ... 等其余 {len(files) - MAX_LISTED_FILES} 个文件")
    return out


def _has_valid_conventional_prefix(subject: str) -> bool:
    m = HEADER_PREFIX_RE.match(subject)
    return bool(m and m.group(1).lower() in KNOWN_TYPES)


def prepare_message(
    raw_message: str, repo_dir: pathlib.Path, commit_source: str = "", commit_sha: str = ""
) -> str:
    """Enrich commit message with conventional prefix, AI stripping, and staged diff details."""
    editable_lines, scissors_tail = _split_scissors(raw_message)

    # Separate trailing `# ...` git comment block (plus adjacent blank lines right above scissors)
    comment_start = len(editable_lines)
    while comment_start > 0:
        ln = editable_lines[comment_start - 1]
        if GIT_COMMENT_LINE_RE.match(ln) or not ln.strip():
            comment_start -= 1
        else:
            break
    # Keep leading/blank lines cleanly separated; comments only belong in trailing block if any `#` exists
    trailing_comments = editable_lines[comment_start:]
    if not any(GIT_COMMENT_LINE_RE.match(x) for x in trailing_comments):
        content_lines = editable_lines
        trailing_comments = []
    else:
        while trailing_comments and not trailing_comments[0].strip():
            trailing_comments.pop(0)
        content_lines = editable_lines[:comment_start]

    cleaned_content = _strip_ai_metadata(content_lines)
    non_comment = [ln for ln in cleaned_content if not GIT_COMMENT_LINE_RE.match(ln)]

    first_non_empty_idx: Optional[int] = None
    for idx, ln in enumerate(non_comment):
        if ln.strip():
            first_non_empty_idx = idx
            break

    def _assemble(main_lines: List[str], comments: List[str]) -> str:
        parts = list(main_lines)
        if comments:
            if parts and parts[-1].strip():
                parts.append("")
            parts.extend(comments)
        res = "\n".join(parts)
        if parts:
            res += "\n"
        return res + scissors_tail

    if first_non_empty_idx is None:
        return _assemble(cleaned_content, trailing_comments)

    subject = non_comment[first_non_empty_idx].strip()
    if commit_source == "merge" or EXEMPT_FIRST_LINE.match(subject):
        # Trim redundant trailing blanks on cleaned content
        trimmed = list(non_comment)
        while trimmed and not trimmed[-1].strip():
            trimmed.pop()
        return _assemble(trimmed, trailing_comments)

    rest_lines = list(non_comment[first_non_empty_idx + 1 :])
    while rest_lines and not rest_lines[0].strip():
        rest_lines.pop(0)
    while rest_lines and not rest_lines[-1].strip():
        rest_lines.pop()

    # Extract trailing git trailers (`Co-Authored-By`, `Signed-off-by`, `Baton-Trace`, etc.)
    trailers: List[str] = []
    if rest_lines:
        idx = len(rest_lines) - 1
        collected: List[str] = []
        while idx >= 0:
            ln = rest_lines[idx]
            if not ln.strip():
                if collected:
                    break
                idx -= 1
                continue
            if KNOWN_TRAILER_RE.match(ln.strip()):
                collected.append(ln.strip())
                idx -= 1
                continue
            break
        if collected and (idx < 0 or not rest_lines[idx].strip()):
            trailers = list(reversed(collected))
            rest_lines = rest_lines[: idx + 1]
            while rest_lines and not rest_lines[-1].strip():
                rest_lines.pop()

    staged = _collect_staged_diff(repo_dir, commit_source=commit_source, commit_sha=commit_sha)
    if not _has_valid_conventional_prefix(subject):
        m_nospace = HEADER_NO_SPACE_RE.match(subject)
        if m_nospace and m_nospace.group(1).split("(", 1)[0].rstrip("!:").lower() in KNOWN_TYPES:
            subject = f"{m_nospace.group(1)} {m_nospace.group(2)}"
        else:
            inferred_type = _derive_type(subject, staged)
            inferred_scope = _derive_scope(staged)
            subject = f"{inferred_type}({inferred_scope}): {subject}"

    subject_desc = subject.split(":", 1)[1].strip() if _has_valid_conventional_prefix(subject) else subject

    body_without_auto, prev_kind = _strip_auto_file_blocks(rest_lines)
    non_space_chars = sum(len(re.findall(r"\S", ln)) for ln in body_without_auto)
    has_five_sections = any(FIVE_SECTION_RE.match(ln) for ln in body_without_auto)
    body_text_joined = "\n".join(body_without_auto)
    has_baton_scope = bool(BATON_SCOPE_SECTION_RE.search(body_text_joined))

    new_body: List[str] = list(body_without_auto)
    if staged:
        if non_space_chars < 8:
            motivation = _active_lease_summary(repo_dir) or subject_desc or "同步工作区改动"
            new_body = [f"变更动机：{motivation}"]
            new_body.append("")
            new_body.extend(_format_staged_file_block(prev_kind or "改动明细", staged))
        elif not has_five_sections and not has_baton_scope:
            heading_kind = prev_kind or "改动文件"
            if new_body and new_body[-1].strip():
                new_body.append("")
            new_body.extend(_format_staged_file_block(heading_kind, staged))
    elif non_space_chars < 8:
        motivation = _active_lease_summary(repo_dir) or subject_desc or "提交变更"
        if not new_body:
            new_body = [f"变更动机：{motivation}"]

    final_lines: List[str] = [subject]
    if new_body:
        final_lines.append("")
        final_lines.extend(new_body)
    if trailers:
        final_lines.append("")
        final_lines.extend(trailers)

    return _assemble(final_lines, trailing_comments)


def main(argv: Optional[List[str]] = None) -> int:
    if os.environ.get("BATON_SKIP_PREPARE_MSG", "").strip():
        return 0
    if os.environ.get("BATON_TEST", "").strip() and os.environ.get("BATON_FORCE_PREPARE_MSG", "").strip() != "1":
        return 0

    args = sys.argv[1:] if argv is None else argv
    if not args:
        return 0
    msg_path = pathlib.Path(args[0])
    commit_source = args[1] if len(args) > 1 else ""
    commit_sha = args[2] if len(args) > 2 else ""
    if not msg_path.is_file():
        return 0

    try:
        raw_bytes = msg_path.read_bytes()
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return 0
        repo_dir = pathlib.Path(os.getcwd())
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, errors="replace", timeout=2,
        )
        if res.returncode == 0 and res.stdout.strip():
            repo_dir = pathlib.Path(res.stdout.strip())
        updated = prepare_message(raw_text, repo_dir, commit_source=commit_source, commit_sha=commit_sha)
        if updated != raw_text:
            msg_path.write_text(updated, encoding="utf-8")
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

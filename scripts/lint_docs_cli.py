#!/usr/bin/env python3
"""Static consistency linter for Agent Baton docs, CLI flags, scenes, and agent registry.

Checks:
1. Every `baton <subcmd> ... --flag` invocation in README.md, PROTOCOL.md, and
   template/skills/*/SKILL.md references a real subcommand and real flag in bin/baton.
2. `template/agents.json` and every `template/scenes/*.md` parse cleanly with valid schema.
3. Relative Markdown file links in checked docs (root docs, template skills,
   docs/**, memory-service/**) resolve to existing files.
4. No obvious hardcoded API secret tokens exist in template/ or scripts/.
"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import pathlib
import re
import shlex
import sys
from typing import Dict, List, Optional, Set, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_cast as bc  # noqa: E402

DOC_TARGETS = [
    ROOT / "README.md",
    ROOT / "PROTOCOL.md",
    *sorted((ROOT / "template" / "skills").glob("*/SKILL.md")),
    *sorted((ROOT / "docs").rglob("*.md")),
    *sorted(
        path
        for path in (ROOT / "memory-service").rglob("*.md")
        if ".pytest_cache" not in path.parts
    ),
]

SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9]{24,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN (?:RSA|EC|OPENSSH) PRIVATE KEY-----"),
]


def extract_cli_schema(bin_baton: pathlib.Path) -> Tuple[Dict[str, Set[str]], Dict[str, Set[str]]]:
    """Introspect `bin/baton`'s real `build_parser()` to collect exact subcommands and flags."""
    loader = importlib.machinery.SourceFileLoader("baton_cli_introspect", str(bin_baton))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    parser: argparse.ArgumentParser = mod.build_parser()

    def _collect_flags(p: argparse.ArgumentParser) -> Set[str]:
        flags: Set[str] = set()
        for act in p._actions:
            for opt in act.option_strings:
                flags.add(opt)
        return flags

    top_flags: Dict[str, Set[str]] = {}
    fleet_flags: Dict[str, Set[str]] = {}

    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            for name, subp in act.choices.items():
                top_flags[name] = _collect_flags(subp)
                for fact in subp._actions:
                    if isinstance(fact, argparse._SubParsersAction):
                        for fname, fsubp in fact.choices.items():
                            if name == "fleet":
                                fleet_flags[fname] = _collect_flags(fsubp)
                                for nested_act in fsubp._actions:
                                    if isinstance(nested_act, argparse._SubParsersAction):
                                        for gname, gsubp in nested_act.choices.items():
                                            fleet_flags[f"{fname} {gname}"] = (
                                                _collect_flags(fsubp) | _collect_flags(gsubp)
                                            )
                            else:
                                top_flags[f"{name} {fname}"] = _collect_flags(subp) | _collect_flags(fsubp)
    return top_flags, fleet_flags


def _strip_unquoted_comment(line: str) -> str:
    in_s = False
    in_d = False
    esc = False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and not in_s:
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            continue
        if ch == '"' and not in_s:
            in_d = not in_d
            continue
        if ch == "#" and not in_s and not in_d and (i == 0 or line[i - 1].isspace()):
            return line[:i].strip()
    return line.strip()


def _split_shell_segments(line: str) -> List[str]:
    """Split a doc command line on unquoted/un-bracketed `&&`, `||`, `;`, `|`."""
    segments: List[str] = []
    cur: List[str] = []
    in_s = False
    in_d = False
    angle_depth = 0
    esc = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if esc:
            cur.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_s:
            cur.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_s:
            in_d = not in_d
            cur.append(ch)
            i += 1
            continue
        if ch == "<" and not in_s:
            angle_depth += 1
            cur.append(ch)
            i += 1
            continue
        if ch == ">" and not in_s and angle_depth > 0:
            angle_depth -= 1
            cur.append(ch)
            i += 1
            continue
        if not in_s and not in_d and angle_depth == 0:
            if line[i : i + 2] in ("&&", "||"):
                seg = "".join(cur).strip()
                if seg:
                    segments.append(seg)
                cur = []
                i += 2
                continue
            if ch in (";", "|"):
                seg = "".join(cur).strip()
                if seg:
                    segments.append(seg)
                cur = []
                i += 1
                continue
        cur.append(ch)
        i += 1
    seg = "".join(cur).strip()
    if seg:
        segments.append(seg)
    return segments


def _iter_doc_baton_lines(text: str) -> List[Tuple[int, str]]:
    """Extract shell command lines invoking `baton ...` inside fenced code blocks or inline ticks."""
    results: List[Tuple[int, str]] = []
    lines = text.splitlines()
    in_fence = False
    fence_lang = ""
    buf = ""
    buf_line = 0

    for lineno, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                fence_lang = stripped[3:].strip().lower()
            else:
                if buf:
                    results.append((buf_line, buf))
                    buf = ""
                in_fence = False
                fence_lang = ""
            continue
        if in_fence:
            if fence_lang not in ("", "bash", "sh", "shell", "zsh", "console", "text"):
                continue
            code = _strip_unquoted_comment(raw)
            if not code:
                continue
            if buf:
                buf = buf.rstrip("\\").strip() + " " + code
            else:
                buf = code
                buf_line = lineno
            if code.endswith("\\"):
                continue
            results.append((buf_line, buf))
            buf = ""
        else:
            for match in re.finditer(r"`([^`]+)`", raw):
                snippet = match.group(1).strip()
                if re.search(r"(?:^|\s|&&|\|\||;)baton\s+", snippet):
                    results.append((lineno, snippet))
    return results


def _normalize_command_tokens(line: str) -> List[List[str]]:
    """Return tokenized command lists for every `baton ...` segment in `line`."""
    cleaned = line.strip()
    if cleaned.startswith("$ "):
        cleaned = cleaned[2:].strip()
    out: List[List[str]] = []
    for seg in _split_shell_segments(cleaned):
        # Expand `<--flagA | --flagB>` choice placeholders so both flags are validated
        seg_clean = re.sub(r"<(-[^>]*)>", lambda m: " " + m.group(1).replace("|", " ") + " ", seg)
        # Replace optional placeholder brackets like `[--foo <x>]` without dropping flags
        seg_clean = seg_clean.replace("[", " ").replace("]", " ")
        try:
            tokens = shlex.split(seg_clean)
        except ValueError:
            tokens = seg_clean.split()
        while tokens and re.match(r"^[A-Z_][A-Z0-9_]*=", tokens[0]):
            tokens.pop(0)
        if tokens and tokens[0] == "baton":
            out.append(tokens)
    return out


def _display_path(path: pathlib.Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def check_docs_cli(
    doc_paths: List[pathlib.Path],
    top_flags: Dict[str, Set[str]],
    fleet_flags: Dict[str, Set[str]],
) -> List[str]:
    errors: List[str] = []
    for path in doc_paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        rel = _display_path(path)
        for lineno, line in _iter_doc_baton_lines(text):
            for tokens in _normalize_command_tokens(line):
                if len(tokens) < 2 or tokens[0] != "baton":
                    continue
                subcmd = tokens[1]
                if subcmd.startswith("<") or subcmd.startswith("-") or subcmd in ("...", "…"):
                    continue
                if subcmd not in top_flags:
                    errors.append(f"{rel}:{lineno}: unknown subcommand `baton {subcmd}`")
                    continue
                idx = 2
                allowed = top_flags[subcmd]
                cmd_label = f"baton {subcmd}"
                if subcmd == "fleet" and len(tokens) >= 3 and not tokens[2].startswith("-") and not tokens[2].startswith("<"):
                    fsub = tokens[2]
                    if fsub not in fleet_flags:
                        errors.append(f"{rel}:{lineno}: unknown fleet subcommand `baton fleet {fsub}`")
                        continue
                    allowed = fleet_flags[fsub]
                    cmd_label = f"baton fleet {fsub}"
                    idx = 3
                    nested_key = f"{fsub} {tokens[3]}" if len(tokens) >= 4 and not tokens[3].startswith(("-", "<")) else ""
                    if nested_key and nested_key in fleet_flags:
                        allowed = fleet_flags[nested_key]
                        cmd_label = f"baton fleet {nested_key}"
                        idx = 4
                    elif fsub == "job" and len(tokens) >= 4 and not tokens[3].startswith(("-", "<")):
                        errors.append(f"{rel}:{lineno}: unknown fleet job subcommand `baton fleet job {tokens[3]}`")
                        continue
                elif any(key.startswith(subcmd + " ") for key in top_flags) and len(tokens) >= 3:
                    nested = tokens[2]
                    if not nested.startswith(("-", "<")):
                        key = f"{subcmd} {nested}"
                        if key not in top_flags:
                            errors.append(f"{rel}:{lineno}: unknown subcommand `baton {key}`")
                            continue
                        allowed = top_flags[key]
                        cmd_label = f"baton {key}"
                        idx = 3

                for tok in tokens[idx:]:
                    if tok == "--":
                        break
                    if not tok.startswith("-"):
                        continue
                    if tok in ("-", "--...", "...") or "<" in tok or "|" in tok:
                        continue
                    # Handle shorthand pairs like `-f/--force` or `-a/--all`
                    candidates = tok.split("/") if "/-" in tok else [tok]
                    for cand in candidates:
                        flag = cand.split("=", 1)[0]
                        if flag.startswith("-") and flag not in allowed:
                            errors.append(f"{rel}:{lineno}: unknown flag `{flag}` for `{cmd_label}`")
    return errors


def check_markdown_links(doc_paths: List[pathlib.Path]) -> List[str]:
    errors: List[str] = []
    link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
    for path in doc_paths:
        if not path.is_file():
            continue
        rel = _display_path(path)
        in_fence = False
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in link_re.finditer(line):
                target = m.group(1).strip().split("#", 1)[0].strip()
                if not target or re.match(r"^(?:https?|mailto|file):", target):
                    continue
                resolved = (path.parent / target).resolve()
                if not resolved.exists():
                    errors.append(f"{rel}:{lineno}: broken relative link `{target}`")
    return errors


def check_scenes_and_registry() -> List[str]:
    errors: List[str] = []
    try:
        reg = bc.load_agents_registry()
        if not reg:
            errors.append("template/agents.json: registry is empty")
    except Exception as exc:
        errors.append(f"template/agents.json: {exc}")

    scenes_dir = ROOT / "template" / "scenes"
    if not scenes_dir.is_dir():
        errors.append("template/scenes directory missing")
    else:
        md_files = sorted(scenes_dir.glob("*.md"))
        if not md_files:
            errors.append("template/scenes has no scene files")
        for md in md_files:
            try:
                bc.parse_scene_text(md.stem, md.read_text(encoding="utf-8"), source=str(md))
            except Exception as exc:
                errors.append(f"template/scenes/{md.name}: {exc}")
    return errors


def check_secrets() -> List[str]:
    errors: List[str] = []
    scan_roots = [ROOT / "template", ROOT / "scripts", ROOT / "lib"]
    for base in scan_roots:
        if not base.exists():
            continue
        for fp in base.rglob("*"):
            if not fp.is_file() or fp.suffix in (".pyc", ".png", ".svg"):
                continue
            try:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for pat in SECRET_PATTERNS:
                if pat.search(txt):
                    errors.append(f"{fp.relative_to(ROOT)}: potential secret matched `{pat.pattern}`")
    return errors


def run_all_checks(doc_paths: Optional[List[pathlib.Path]] = None) -> List[str]:
    docs = doc_paths if doc_paths is not None else DOC_TARGETS
    top_flags, fleet_flags = extract_cli_schema(ROOT / "bin" / "baton")
    errors: List[str] = []
    errors.extend(check_docs_cli(docs, top_flags, fleet_flags))
    errors.extend(check_markdown_links(docs))
    errors.extend(check_scenes_and_registry())
    errors.extend(check_secrets())
    return errors


def main() -> int:
    errs = run_all_checks()
    if errs:
        for e in errs:
            print(f"[LINT ERROR] {e}", file=sys.stderr)
        print(f"\nFound {len(errs)} lint issue(s).", file=sys.stderr)
        return 1
    print("OK: docs CLI flags, relative links, scenes, agent registry, and secret scan all clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

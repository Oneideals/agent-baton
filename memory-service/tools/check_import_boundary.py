#!/usr/bin/env python3
"""Enforce the memory-service dependency boundary required by the M0 plan.

Business code may not import the upstream Hindsight SDK, model frameworks,
database extensions, BATON runtime modules, or absolute machine paths.  Engine
adapters are the only place allowed to import upstream packages, and even they
must not embed local filesystem paths.
"""
from __future__ import annotations

import argparse
import ast
import json
import pathlib
import sys

BUSINESS_DIRS = ("service", "workers", "clients", "migration", "contracts")
ADAPTER_PREFIX = "adapters/"
UPSTREAM_MODULES = {"hindsight", "hindsight_api", "hindsight_api_slim"}
MODEL_MODULES = {"torch", "transformers", "onnxruntime", "sentence_transformers", "numpy", "pandas", "sklearn", "safetensors", "tokenizers", "faiss"}
DB_EXTENSION_MODULES = {"pgvector"}
BATON_MODULES = {"baton_core", "baton_fleet", "baton_mcp", "baton_memory_port", "baton_transcripts", "baton_memory_migration"}
FORBIDDEN_PATH_FRAGMENTS = ("/Users/", "/Volumes/", "/private/tmp/", "hindsight-api-slim", "site-packages")


def _imports(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name.split(".")[0], node.lineno))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.module.split(".")[0], node.lineno))
        elif isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in {"import_module", "__import__"} and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                found.append((node.args[0].value.split(".")[0], node.lineno))
    return found


def _strings(tree: ast.AST) -> list[tuple[str, int]]:
    return [(node.value, node.lineno) for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def scan(root: pathlib.Path) -> dict:
    root = pathlib.Path(root).resolve()
    violations: list[dict] = []
    files_scanned = 0
    for rel in sorted(root.rglob("*.py")):
        rel_posix = rel.relative_to(root).as_posix()
        if "__pycache__" in rel_posix or rel_posix.startswith(("tests/", "tools/")):
            continue
        business = any(rel_posix == d or rel_posix.startswith(d + "/") for d in BUSINESS_DIRS)
        adapter = rel_posix.startswith(ADAPTER_PREFIX)
        if not (business or adapter):
            continue
        files_scanned += 1
        try:
            tree = ast.parse(rel.read_text(encoding="utf-8"), filename=rel_posix)
        except SyntaxError as exc:
            violations.append({"file": rel_posix, "line": exc.lineno or 0, "kind": "syntax-error", "detail": str(exc)})
            continue
        forbidden = set(BATON_MODULES)
        if not adapter:
            forbidden |= UPSTREAM_MODULES | MODEL_MODULES | DB_EXTENSION_MODULES
        for module, line in _imports(tree):
            if module in forbidden:
                violations.append({"file": rel_posix, "line": line, "kind": "forbidden-import", "detail": module})
        for text, line in _strings(tree):
            for fragment in FORBIDDEN_PATH_FRAGMENTS:
                if fragment in text:
                    violations.append({"file": rel_posix, "line": line, "kind": "absolute-path", "detail": fragment})
                    break
    return {"schema_version": 1, "ok": not violations, "files_scanned": files_scanned, "violations": violations}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = scan(args.root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        for item in report["violations"]:
            print(f"{item['file']}:{item['line']}: {item['kind']}: {item['detail']}")
        print(f"boundary {'clean' if report['ok'] else 'violated'}: {report['files_scanned']} files scanned, {len(report['violations'])} violation(s)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Preflight an isolated Hindsight install without downloading weights.

The check is fail-closed: it verifies target paths, free disk, Python version,
the pinned PyPI release and the pinned model snapshots.  It never installs,
downloads model files or touches a running service.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import platform
import shutil
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.paths import engine_home

ENGINE_HOME = engine_home()

PINNED = {
    "package": "hindsight-api-slim",
    "version": "1.3.2",
    "python_min": (3, 11),
    "models": [
        {
            "repo": "intfloat/multilingual-e5-small",
            "revision": "614241f622f53c4eeff9890bdc4f31cfecc418b3",
            "role": "embedding",
        },
        {
            "repo": "hindsight-ai/hs-rerank-1",
            "revision": "6bc7caf42bfcd5873ed76309cd0785cb1f550f51",
            "role": "rerank",
        },
    ],
}

FetchJson = Callable[[str], Any]


def fetch_json(url: str, timeout: float = 20.0) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "memory-service-m0-preflight/1"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def resolve_under(root: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
    """Resolve target and require it to be a strict child of root."""
    root = root.resolve()
    candidate = target if target.is_absolute() else root / target
    candidate = candidate.resolve()
    if candidate == root:
        raise ValueError(f"target must be inside {root}, not the root itself")
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"target {candidate} escapes {root}") from exc
    return candidate


def existing_ancestor(path: pathlib.Path) -> pathlib.Path:
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    raise ValueError(f"no existing ancestor for {path}")


def disk_check(path: pathlib.Path, min_free_gb: float) -> dict:
    usage = shutil.disk_usage(existing_ancestor(path))
    free_gb = usage.free / 1e9
    return {
        "path": str(path),
        "free_gb": round(free_gb, 2),
        "required_gb": min_free_gb,
        "ok": free_gb >= min_free_gb,
    }


def python_check(min_version: tuple[int, int]) -> dict:
    current = sys.version_info[:3]
    ok = current[:2] >= min_version
    return {
        "current": ".".join(str(part) for part in current),
        "minimum": ".".join(str(part) for part in min_version),
        "ok": ok,
    }


def summarize_snapshot(payload: dict) -> dict:
    """Report full snapshot size and the ONNX-only subset used by local-onnx."""
    files = []
    for sibling in payload.get("siblings", []):
        name = sibling.get("rfilename", "")
        size = int(sibling.get("size") or 0)
        files.append({"name": name, "bytes": size})
    onnx = [
        item
        for item in files
        if item["name"].startswith("onnx/")
        and "qint8" not in item["name"]
        and "_O4" not in item["name"]
        and not item["name"].endswith(".md")
    ]
    root_tokenizer = [item for item in files if item["name"] == "tokenizer.json" and "onnx/tokenizer.json" not in {f["name"] for f in files}]
    root_configs = [
        item
        for item in files
        if item["name"] in {"config.json", "tokenizer_config.json", "special_tokens_map.json", "sentence_bert_config.json", "config_sentence_transformers.json"}
        and f"onnx/{item['name']}" not in {f["name"] for f in files}
    ]
    minimal = {item["name"]: item for item in (*onnx, *root_tokenizer, *root_configs)}
    minimal_files = [minimal[name] for name in sorted(minimal)]
    return {
        "full_bytes": sum(item["bytes"] for item in files),
        "minimal_bytes": sum(item["bytes"] for item in minimal_files),
        "file_count": len(files),
        "minimal_files": minimal_files,
    }


def pypi_summary(payload: dict, package: str, version: str) -> dict:
    releases = payload.get("releases", {})
    files = releases.get(version, [])
    latest = payload.get("info", {}).get("version")
    return {
        "package": package,
        "pinned": version,
        "latest": latest,
        "same_as_latest": latest == version,
        "release_present": bool(files),
        "release_bytes": sum(int(item.get("size") or 0) for item in files),
        "release_files": len(files),
    }


def non_empty(path: pathlib.Path) -> bool:
    return path.exists() and any(path.iterdir())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venv", type=pathlib.Path, default=ENGINE_HOME / "venv")
    parser.add_argument("--models-dir", type=pathlib.Path, default=ENGINE_HOME / "models")
    parser.add_argument("--root", type=pathlib.Path, default=ENGINE_HOME, help="targets must stay under this directory")
    parser.add_argument("--min-free-gb", type=float, default=4.0)
    parser.add_argument("--allow-existing", action="store_true")
    parser.add_argument("--offline", action="store_true", help="skip PyPI and model metadata checks")
    parser.add_argument("--report", type=pathlib.Path, default=ROOT / "eval" / "reports" / "m0-baseline" / "hindsight-preflight.json")
    args = parser.parse_args(argv)

    checks: dict[str, Any] = {}
    ok = True

    try:
        venv = resolve_under(args.root, args.venv)
        models_dir = resolve_under(args.root, args.models_dir)
        checks["paths"] = {
            "venv": str(venv),
            "models_dir": str(models_dir),
            "ok": True,
        }
    except ValueError as exc:
        checks["paths"] = {"ok": False, "error": str(exc)}
        venv = models_dir = None
        ok = False

    if venv is not None:
        existing = non_empty(venv) or non_empty(models_dir)
        checks["targets"] = {
            "venv_exists": venv.exists(),
            "venv_non_empty": non_empty(venv),
            "models_exists": models_dir.exists(),
            "models_non_empty": non_empty(models_dir),
            "ok": args.allow_existing or not existing,
        }
        ok = ok and checks["targets"]["ok"]
        checks["disk"] = disk_check(venv, args.min_free_gb)
        ok = ok and checks["disk"]["ok"]

    checks["python"] = python_check(PINNED["python_min"])
    ok = ok and checks["python"]["ok"]
    checks["docker"] = {"path": shutil.which("docker"), "ok": shutil.which("docker") is not None}
    checks["platform"] = {
        "system": platform.system(),
        "machine": platform.machine(),
        "release": platform.release(),
    }
    checks["pinned"] = PINNED

    if args.offline:
        checks["pypi"] = {"skipped": "offline"}
        checks["models"] = {"skipped": "offline"}
    else:
        fetcher: FetchJson = fetch_json
        try:
            pypi = pypi_summary(
                fetcher(f"https://pypi.org/pypi/{PINNED['package']}/json"),
                PINNED["package"],
                PINNED["version"],
            )
            checks["pypi"] = pypi
            ok = ok and pypi["release_present"]
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
            checks["pypi"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            ok = False

        model_rows = []
        for model in PINNED["models"]:
            url = f"https://huggingface.co/api/models/{model['repo']}/revision/{model['revision']}?blobs=true"
            try:
                row = summarize_snapshot(fetcher(url))
                row.update({"repo": model["repo"], "revision": model["revision"], "role": model["role"], "ok": True})
                ok = ok and row["minimal_bytes"] > 0
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
                row = {
                    "repo": model["repo"],
                    "revision": model["revision"],
                    "role": model["role"],
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                ok = False
            model_rows.append(row)
        checks["models"] = {
            "repos": model_rows,
            "minimal_bytes": sum(row.get("minimal_bytes", 0) for row in model_rows),
            "full_bytes": sum(row.get("full_bytes", 0) for row in model_rows),
        }

    commands = []
    if venv is not None and models_dir is not None:
        commands = [
            f"python3 -m venv {venv}",
            f"{venv}/bin/python -m pip install --upgrade pip",
            f"{venv}/bin/python -m pip install '{PINNED['package']}[embedded-db,local-onnx]=={PINNED['version']}'",
            f"# then download only the minimal_files listed above into {models_dir} with huggingface_hub",
        ]

    report = {
        "schema_version": 1,
        "ok": ok,
        "checks": checks,
        "commands": commands,
        "note": "preflight only; no install, download or service start was performed",
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": ok, "report": str(args.report), "minimal_model_mb": round(checks.get("models", {}).get("minimal_bytes", 0) / 1e6, 1)}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

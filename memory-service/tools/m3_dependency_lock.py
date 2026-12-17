#!/usr/bin/env python3
"""Create the M3 dependency lock for the stdlib-only runtime and the isolated
documented Hindsight deployment.

The Memory Service runtime still imports Python standard-library modules only.
The optional semantic engine runs as a separate process under the engine venv
resolved by ``tools/paths.py`` (``<infra>/memory-service-hindsight-formal/venv``)
with the already-approved M0.5 assets; this tool records ``pip freeze`` and the
SHA-256 of the existing model/package lock without installing or upgrading
anything.

    python3 -I -B tools/m3_dependency_lock.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
import tomllib
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RUNTIME_DIRS = ("service", "clients", "contracts", "adapters", "workers")
from tools.paths import engine_home

ENGINE_HOME = engine_home()
ENGINE_VENV = ENGINE_HOME / "venv"
ENGINE_VENV_REL = os.path.relpath(ENGINE_VENV, ROOT)
ENGINE_LOCK = ROOT / "locks" / "hindsight-lock.json"
SMOKE = (
    "import pathlib, sys, tempfile;"
    "sys.path.insert(0, sys.argv[1]);"
    "from service.api.server import build_server;"
    "from service.api.app import TokenEntry, TokenRegistry;"
    "from adapters.hindsight.http_engine import HindsightHttpEngine;"
    "from workers.projection_worker import ProjectionWorker;"
    "from clients.memory_client import MemoryClient;"
    "print('ok')"
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_lock() -> list[dict]:
    files = []
    for directory in RUNTIME_DIRS:
        base = ROOT / directory
        if not base.exists():
            continue
        paths = set()
        for pattern in ("*.py", "*.sql"):
            paths.update(base.rglob(pattern))
        for path in sorted(paths):
            if "__pycache__" in path.parts:
                continue
            data = path.read_bytes()
            files.append({
                "path": path.relative_to(ROOT).as_posix(),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    return files


def declared_dependencies() -> list[str]:
    document = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return list(document.get("project", {}).get("dependencies", []))


def isolated_venv_smoke(smoke_import: str | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="memory-service-m3-venv-") as tmp:
        venv = pathlib.Path(tmp) / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        python = venv / "bin" / "python"
        if not python.exists():
            python = venv / "Scripts" / "python.exe"
        probe = subprocess.run(
            [
                str(python), "-I", "-B", "-c",
                "import json, importlib.util;"
                "specs = {name: importlib.util.find_spec(name) is not None"
                " for name in ('fastapi', 'uvicorn', 'pydantic', 'hindsight', 'onnxruntime')};"
                "print(json.dumps(specs))",
            ],
            capture_output=True, text=True, check=True,
        )
        third_party = json.loads(probe.stdout.strip())
        smoke = subprocess.run(
            [str(python), "-I", "-B", "-c", smoke_import or SMOKE, str(ROOT)],
            capture_output=True, text=True,
        )
        return {
            "created": True,
            "python": "venv/bin/python" if (venv / "bin" / "python").exists() else "venv/Scripts/python.exe",
            "stdlib_only": not any(third_party.values()),
            "third_party_present": third_party,
            "smoke_import_ok": smoke.returncode == 0 and smoke.stdout.strip() == "ok",
            "smoke_stderr": smoke.stderr.strip()[-500:] if smoke.returncode else "",
        }


def engine_ok(engine: dict) -> bool:
    """The engine lock is only valid when the venv, package freeze and model lock are all present."""
    return (
        bool(engine.get("present"))
        and engine.get("freeze_exit_code") == 0
        and engine.get("package_count", 0) > 0
        and bool(engine.get("model_lock_sha256"))
    )


def engine_lock() -> dict:
    if not ENGINE_VENV.exists():
        return {"present": False, "note": f"{ENGINE_VENV_REL} not found; engine lock not recorded"}
    python = ENGINE_VENV / "bin" / "python"
    freeze = subprocess.run(
        [str(python), "-m", "pip", "freeze", "--disable-pip-version-check"],
        capture_output=True, text=True,
    )
    packages = [line.strip() for line in freeze.stdout.splitlines() if line.strip()]
    version = subprocess.run(
        [str(python), "--version"], capture_output=True, text=True,
    ).stdout.strip()
    lock_doc = {}
    lock_sha = None
    if ENGINE_LOCK.exists():
        lock_sha = sha256_file(ENGINE_LOCK)
        lock_doc = json.loads(ENGINE_LOCK.read_text(encoding="utf-8"))
    return {
        "present": True,
        "isolated_venv": ENGINE_VENV_REL,
        "python": version,
        "package": lock_doc.get("package"),
        "models": lock_doc.get("models", []),
        "model_lock_file": ENGINE_LOCK.relative_to(ROOT).as_posix(),
        "model_lock_sha256": lock_sha,
        "locked_model_files": len(lock_doc.get("files", [])),
        "locked_model_bytes": lock_doc.get("total_bytes"),
        "freeze_exit_code": freeze.returncode,
        "packages": packages,
        "package_count": len(packages),
        "installed_by_m3": False,
        "notes": [
            "The engine venv and ONNX model snapshots were installed during M0.5 and are reused read-only by the isolated m3_eval database.",
            "M3 installs no new packages; semantic features use the official Hindsight 1.3.2 public HTTP API from the stdlib runtime.",
        ],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "locks" / "history" / "m3-hindsight-dependency-lock.json")
    parser.add_argument("--skip-venv", action="store_true")
    args = parser.parse_args(argv)
    dependencies = declared_dependencies()
    venv = {"skipped": True} if args.skip_venv else isolated_venv_smoke()
    files = source_lock()
    engine = engine_lock()
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M3-intelligent-memory",
        "runtime": "python-stdlib-only",
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "requires": ">=3.11",
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "declared_dependencies": dependencies,
        "third_party_packages": [],
        "hash_lock": "sha256 over each runtime source file (see source_files)",
        "source_files": files,
        "source_lock_sha256": hashlib.sha256(
            json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "isolated_venv": venv,
        "isolated_engine": engine,
        "defaults_off": {
            "llm_extraction": True,
            "observations": True,
            "reflect": True,
            "private_semantic_index": True,
            "cross_version_upgrade": True,
        },
        "notes": [
            "M3 runtime imports Python standard library modules only; pyproject dependencies == [].",
            "The Hindsight adapter communicates over loopback HTTP only; the runtime never imports hindsight or model packages.",
            "LLM extraction, observation derivation, Reflect, private semantic indexing and cross-version upgrades remain disabled unless separately accepted.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ok = (
        dependencies == []
        and (venv.get("skipped") or (venv.get("stdlib_only") and venv.get("smoke_import_ok")))
        and engine_ok(engine)
    )
    print(json.dumps({
        "ok": ok, "source_files": len(files), "engine_packages": engine.get("package_count"),
        "output": str(args.output),
    }))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

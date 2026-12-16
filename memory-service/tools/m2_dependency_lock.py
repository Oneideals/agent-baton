#!/usr/bin/env python3
"""Create a reproducible stdlib-only runtime dependency lock for M2.

The M2 runtime deliberately imports Python standard-library modules only (no
FastAPI/Uvicorn/Pydantic, no third-party packages).  This tool records the
interpreter/platform, the declared dependency set, hashes of every runtime
source file and runs a smoke import inside a fresh isolated virtual environment
created with ``--without-pip`` so no package can be pulled from the network.

    python3 -I -B tools/m2_dependency_lock.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import platform
import subprocess
import sys
import tempfile
import tomllib
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
RUNTIME_DIRS = ("service", "clients", "contracts", "adapters")
SMOKE = (
    "import pathlib, sys, tempfile;"
    "sys.path.insert(0, sys.argv[1]);"
    "from service.api.server import build_server;"
    "from service.api.app import TokenEntry, TokenRegistry;"
    "from clients.memory_client import MemoryClient;"
    "print('ok')"
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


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


def isolated_venv_smoke() -> dict:
    with tempfile.TemporaryDirectory(prefix="memory-service-m2-venv-") as tmp:
        venv = pathlib.Path(tmp) / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        python = venv / "bin" / "python"
        if not python.exists():
            python = venv / "Scripts" / "python.exe"
        probe = subprocess.run(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import json, sys, importlib.util;"
                "specs = {name: importlib.util.find_spec(name) is not None"
                " for name in ('fastapi', 'uvicorn', 'pydantic', 'hindsight', 'onnxruntime')};"
                "print(json.dumps(specs))",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        third_party = json.loads(probe.stdout.strip())
        smoke = subprocess.run(
            [str(python), "-I", "-B", "-c", SMOKE, str(ROOT)],
            capture_output=True,
            text=True,
        )
        return {
            "created": True,
            "python": "venv/bin/python" if (venv / "bin" / "python").exists() else "venv/Scripts/python.exe",
            "stdlib_only": not any(third_party.values()),
            "third_party_present": third_party,
            "smoke_import_ok": smoke.returncode == 0 and smoke.stdout.strip() == "ok",
            "smoke_stderr": smoke.stderr.strip()[-500:] if smoke.returncode else "",
        }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "locks" / "history" / "m2-dependency-lock.json")
    parser.add_argument("--skip-venv", action="store_true")
    args = parser.parse_args(argv)
    dependencies = declared_dependencies()
    venv = {"skipped": True} if args.skip_venv else isolated_venv_smoke()
    files = source_lock()
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M2-independent-service",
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
        "notes": [
            "M2 runtime imports Python standard library modules only; pyproject dependencies == [].",
            "FastAPI/Uvicorn/Pydantic were only global smoke observations in M0; adding them or any third-party package requires explicit user authorization and a hash-pinned wheel lock.",
            "The isolated venv is created with --without-pip so the smoke check cannot install anything from the network.",
        ],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ok = (
        dependencies == []
        and (venv.get("skipped") or (venv.get("stdlib_only") and venv.get("smoke_import_ok")))
    )
    print(json.dumps({"ok": ok, "source_files": len(files), "output": str(args.output)}))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

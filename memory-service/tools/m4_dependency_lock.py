#!/usr/bin/env python3
"""Create the M4 dependency lock.

M4 (upgrade and recovery) adds no third-party runtime dependency, package or
model.  This tool reuses the M3 lock helpers to record the stdlib-only runtime
source SHA-256 set, isolated venv smoke and the read-only isolated engine
inventory, plus M4-specific default-off flags.

    python3 -I -B tools/m4_dependency_lock.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import platform
import sys
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.m3_dependency_lock import (  # noqa: E402
    declared_dependencies,
    engine_lock,
    engine_ok,
    isolated_venv_smoke,
    source_lock,
)

M4_SMOKE = (
    "import pathlib, sys, tempfile;"
    "sys.path.insert(0, sys.argv[1]);"
    "from service.api.server import build_server;"
    "from service.api.app import TokenEntry, TokenRegistry;"
    "from adapters.hindsight.http_engine import HindsightHttpEngine;"
    "from workers.projection_worker import ProjectionWorker;"
    "from clients.memory_client import MemoryClient;"
    "from service.domain.upgrade import UpgradeController, make_release_manifest;"
    "from service.domain.recovery import RecoveryManager, export_increments, apply_increments;"
    "print('ok')"
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "locks" / "history" / "m4-hindsight-dependency-lock.json")
    parser.add_argument("--skip-venv", action="store_true")
    args = parser.parse_args(argv)
    dependencies = declared_dependencies()
    venv = {"skipped": True} if args.skip_venv else isolated_venv_smoke(M4_SMOKE)
    files = source_lock()
    engine = engine_lock()
    source_digest = hashlib.sha256(
        json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    report = {
        "schema_version": 1,
        "generated_at": now(),
        "milestone": "M4-upgrade-recovery",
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
        "source_lock_sha256": source_digest,
        "isolated_venv": venv,
        "isolated_engine": engine,
        "schema_version_governance_db": 4,
        "defaults_off": {
            "llm_extraction": True,
            "observations": True,
            "reflect": True,
            "private_semantic_index": True,
            "cross_version_upgrade": True,
        },
        "upgrade_gates": {
            "cross_version_requires_manifest_validation_cross_version_approved": True,
            "candidate_requires_storage_and_endpoint_isolation": True,
            "switch_requires_compatible_probe_and_caught_up_watermark": True,
            "restore_requires_verified_marker_and_superset_ledger": True,
            "real_cross_version_tested": False,
        },
        "notes": [
            "M4 adds no third-party packages; runtime imports Python standard library modules only and pyproject dependencies == [].",
            "M4 adds schema v4 tables/columns for multi-target projection, release manifests, routing epochs, watermarks, upgrade runs/leases and recovery; migrations are transactional and idempotent.",
            "The isolated Hindsight venv and ONNX models are the approved M0.5 assets, read-only and untouched by M4.",
            "LLM extraction, observations, Reflect, private semantic indexing and cross-version upgrades remain disabled unless separately accepted; real cross-version promotion requires an explicitly approved manifest.",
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
        "ok": ok, "source_files": len(files), "source_lock_sha256": source_digest,
        "engine_packages": engine.get("package_count"), "output": str(args.output),
    }))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

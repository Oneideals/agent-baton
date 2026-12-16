#!/usr/bin/env python3
"""Prove that the M0 BATON source snapshot runs without touching live state.

Every check uses a temporary HOME and a synthetic Git project.  The production
`~/.agent-baton` and the live repository are never passed to the CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from tools.snapshot_baton import snapshot

from tools.paths import baton_root

DEFAULT_SOURCE = baton_root() or pathlib.Path("/nonexistent")


def _init_project(project: pathlib.Path) -> None:
    project.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(project), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "config", "user.email", "m0@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(project), "config", "user.name", "M0"], check=True)
    (project / "README.md").write_text("# synthetic project\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(project), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(project), "commit", "--no-verify", "-qm", "chore: synthetic project"], check=True)


def _run(cmd: list[str], cwd: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True)


def verify(source: pathlib.Path, *, copy_dir: pathlib.Path | None = None, manifest_path: pathlib.Path | None = None) -> dict:
    source = source.resolve()
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    with tempfile.TemporaryDirectory(prefix="memory-service-m0-") as tmp_name:
        tmp = pathlib.Path(tmp_name)
        if copy_dir is None:
            copy_dir = tmp / "baton-copy"
            manifest = snapshot(source, copy_dir)
        else:
            copy_dir = copy_dir.resolve()
            candidates = [manifest_path] if manifest_path else []
            candidates += [copy_dir.parent / f"{copy_dir.name}.manifest.json", copy_dir.parent / "baton-source-manifest.json", copy_dir / ".snapshot-marker.json"]
            found = next((p for p in candidates if p and p.is_file()), None)
            manifest = json.loads(found.read_text(encoding="utf-8")) if found else {}
        check("snapshot exists", (copy_dir / "bin" / "baton").is_file(), str(copy_dir))
        check("snapshot has files", bool(manifest.get("files")), f"{len(manifest.get('files', []))} files")
        copied = {row["path"] for row in manifest.get("files", [])}
        leaked = [p for p in copied if p == ".agent-baton" or p.startswith(".agent-baton/") or p in {"index.sqlite3", "baton.log", "projects.json", "PROGRESS.md"} or p.startswith("views/")]
        check("snapshot excludes live state", not leaked, ", ".join(leaked[:5]))

        project = tmp / "project"
        _init_project(project)
        home = tmp / "baton-home"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp / "user-home"),
            "AGENT_BATON_HOME": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "TZ": "UTC",
        }
        baton = str(copy_dir / "bin" / "baton")

        status = _run([baton, "status", str(project)], tmp, env)
        check("status runs", status.returncode == 0, status.stderr.strip()[:200])
        first = status.stdout.splitlines()[0] if status.stdout else ""
        check("status inspects temp project", first == f"project: {project.resolve()}", first)

        remembered = _run([baton, "remember", "--tool", "test", "--project", str(project), "--key", "m0-smoke", "--category", "lesson", "--text", "synthetic isolation probe", "--verified"], tmp, env)
        check("remember runs", remembered.returncode == 0, remembered.stderr.strip()[:200])
        check("remember returns id", bool(remembered.stdout.strip()), remembered.stdout.strip()[:80])

        recalled = _run([baton, "recall", "--project", str(project)], tmp, env)
        check("recall finds memory", recalled.returncode == 0 and "m0-smoke" in recalled.stdout, recalled.stdout.strip()[:200])
        events = project / ".agent-baton" / "events.jsonl"
        check("memory landed in synthetic project", events.is_file() and "synthetic isolation probe" in events.read_text(encoding="utf-8"))
        check("temp baton home created", (home / "projects.json").is_file(), str(home))

        # The default home must follow HOME rather than the developer's real home.
        default_tmp = tmp / "default-home"
        env_default = dict(env)
        env_default.pop("AGENT_BATON_HOME")
        env_default["HOME"] = str(default_tmp)
        default_run = _run([baton, "status"], tmp, env_default)
        check("default home follows HOME", default_run.returncode == 0 and (default_tmp / ".agent-baton" / "projects.json").is_file(), default_run.stderr.strip()[:200])

        probe = subprocess.run([sys.executable, "-I", "-B", "-c", "import sys;sys.path.insert(0, %r);import baton_core;print(baton_core.__file__)" % str(copy_dir / "lib")], capture_output=True, text=True)
        check("copy loads its own lib", probe.returncode == 0 and str(copy_dir / "lib") in probe.stdout, probe.stdout.strip()[:200])

        # The copy must not hardcode the live repository; otherwise a test could
        # silently read the developer's working tree even with temp env vars.
        live = str(source)
        hardcoded = []
        for sub in ("bin", "lib", "hooks", "scripts"):
            for path in (copy_dir / sub).rglob("*"):
                if path.is_file() and path.suffix in {".py", ".sh"}:
                    try:
                        if live in path.read_text(encoding="utf-8", errors="ignore"):
                            hardcoded.append(str(path.relative_to(copy_dir)))
                    except OSError:
                        continue
        check("copy has no live repo path", not hardcoded, ", ".join(hardcoded[:5]))

    return {
        "schema_version": 1,
        "ok": all(item["ok"] for item in checks),
        "source": str(source),
        "tree_sha256": manifest.get("tree_sha256", ""),
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=pathlib.Path, default=DEFAULT_SOURCE)
    parser.add_argument("--copy", type=pathlib.Path, help="use an existing snapshot instead of copying again")
    parser.add_argument("--manifest", type=pathlib.Path, help="manifest for --copy (defaults to a sibling manifest)")
    parser.add_argument("--report", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1] / "eval" / "acceptance" / "isolation-report.json")
    args = parser.parse_args(argv)
    report = verify(args.source, copy_dir=args.copy, manifest_path=args.manifest)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "checks": len(report["checks"]), "report": str(args.report)}, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

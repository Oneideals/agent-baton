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
import secrets
import select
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


def _start_temp_service(copy_dir: pathlib.Path, memory_home: pathlib.Path, tmp: pathlib.Path, env: dict[str, str]):
    """Start the snapshot copy's Memory API on loopback with a temp 0600 token file.

    Returns ``(process, base_url, token, log_handle, error)``; the service runs
    entirely from the snapshot and writes only under ``memory_home``/``tmp``.
    """
    service_root = copy_dir / "memory-service"
    if not (service_root / "service" / "api" / "server.py").is_file():
        return None, "", "", None, "snapshot has no memory-service (legacy M0 fixture)"
    token = secrets.token_urlsafe(32)
    token_path = tmp / "memory-service-tokens.json"
    token_path.write_text(
        json.dumps({"tokens": [{
            "token": token, "tenant_id": "local", "can_read_private": True,
            "actor": "m0-isolation-probe",
        }]}),
        encoding="utf-8",
    )
    os.chmod(token_path, 0o600)
    log_path = tmp / "memory-service.log"
    log_handle = log_path.open("w", encoding="utf-8")
    bootstrap = (
        "import sys\n"
        f"sys.path.insert(0, {str(service_root)!r})\n"
        "from service.api.server import main\n"
        "raise SystemExit(main(sys.argv[1:]))\n"
    )
    cmd = [
        sys.executable, "-I", "-B", "-c", bootstrap,
        "--home", str(memory_home), "--token-file", str(token_path),
        "--host", "127.0.0.1", "--port", "0",
    ]
    server_env = {
        "PATH": env.get("PATH", "/usr/bin:/bin"),
        "HOME": env.get("HOME", str(tmp)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "TZ": "UTC",
    }
    proc = subprocess.Popen(
        cmd, cwd=str(tmp), env=server_env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=log_handle, text=True,
    )
    ready, _, _ = select.select([proc.stdout], [], [], 10.0)
    line = proc.stdout.readline().strip() if ready else ""
    if ready and line:
        try:
            base_url = str(json.loads(line)["listening"])
        except (ValueError, KeyError, TypeError):
            base_url = ""
        if base_url:
            return proc, base_url, token, log_handle, ""
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    log_handle.close()
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace").strip()[-300:]
    except OSError:
        log_text = ""
    return None, "", "", None, f"memory service failed to start: {log_text or line or 'no listening line'}"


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

        memory_home = tmp / "memory-home"
        proc, base_url, token, log_handle, service_error = _start_temp_service(copy_dir, memory_home, tmp, env)
        baton_env = dict(env)
        if base_url:
            baton_env.update({
                "BATON_MEMORY_BACKEND": "service",
                "BATON_MEMORY_URL": base_url,
                "BATON_MEMORY_TOKEN": token,
                "BATON_MEMORY_TENANT": "local",
                "BATON_MEMORY_RETRIES": "0",
                "BATON_MEMORY_TIMEOUT_MS": "5000",
            })
        try:
            remembered = _run([baton, "remember", "--tool", "test", "--project", str(project), "--key", "m0-smoke", "--category", "lesson", "--text", "synthetic isolation probe"], tmp, baton_env)
            check("remember runs", remembered.returncode == 0, (remembered.stderr.strip() or service_error)[:200])
            check("remember returns id", bool(remembered.stdout.strip()), remembered.stdout.strip()[:80])

            recalled = _run([baton, "recall", "--project", str(project)], tmp, baton_env)
            check("recall finds memory", recalled.returncode == 0 and "m0-smoke" in recalled.stdout, recalled.stdout.strip()[:200])
            events = project / ".agent-baton" / "events.jsonl"
            legacy_leak = events.is_file() and "synthetic isolation probe" in events.read_text(encoding="utf-8")
            why = _run([baton, "why", "m0-smoke", "--project", str(project), "--json"], tmp, baton_env)
            check(
                "memory stored in temp service home",
                (memory_home / "governance.sqlite3").is_file() and not legacy_leak
                and why.returncode == 0 and "synthetic isolation probe" in why.stdout,
                (why.stderr.strip() or ("legacy project event log received memory" if legacy_leak else ""))[:200],
            )
        finally:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            if log_handle is not None:
                log_handle.close()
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

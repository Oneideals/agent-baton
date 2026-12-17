#!/usr/bin/env python3
"""Keep the isolated Hindsight engine current without starting or restarting it.

Checks PyPI and the upstream repository for a release newer than the pinned
one, decides whether the adapter contract still holds, and then either swaps
the isolated venv in place or reports through Alma that a human is needed.

The tool never starts, stops or restarts Hindsight, the worker or the running
service.  When the Hindsight API is listening on loopback it refuses the
in-place venv swap and notifies a human to stop the engine and service first.
Otherwise it only replaces the engine venv resolved by ``tools/paths.py``
(``<infra>/memory-service-hindsight-formal/venv``) and the pinned version
constants; it never touches the governance database, tokens or memory text,
and never enables a feature flag.

    python3 -I -B tools/hindsight_auto_update.py            # check, notify
    python3 -I -B tools/hindsight_auto_update.py --apply    # upgrade when clean
    python3 -I -B tools/hindsight_auto_update.py --dry-run  # assess only

Every decision is fail-closed: an unknown version scheme, an unresolvable tag,
a missing adapter route or a failed probe all mean "a human decides", and the
reason is reported verbatim instead of being smoothed over.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any, Callable

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.paths import engine_home

ENGINE_HOME = engine_home()
VENV = ENGINE_HOME / "venv"
MODELS = ENGINE_HOME / "models"
PACKAGE = "hindsight-api-slim"
UPSTREAM_REPO = "hindsightai/hindsight"
ADAPTER = ROOT / "adapters" / "hindsight" / "http_engine.py"
CAPABILITIES = ROOT / "adapters" / "hindsight" / "capabilities.py"
MODEL_LOCK = ROOT / "locks" / "hindsight-lock.json"
SOURCE_LOCK = ROOT / "locks" / "source-lock.json"
PIN_TEST = ROOT / "tests" / "test_empty_engine.py"
STATE_DIR = pathlib.Path.home() / ".local" / "state" / "memory-service" / "hindsight-auto-update"
STATE_FILE = STATE_DIR / "state.json"
REPORT = STATE_DIR / "hindsight-auto-update.json"
BACKUP_DIR = STATE_DIR / "backup"
SWAP_MARKER = ENGINE_HOME / "hindsight-venv.swap-in-progress"
NOTIFIER = pathlib.Path.home() / ".config" / "alma" / "bin" / "alma-notify"
HINDSIGHT_HOST = "127.0.0.1"
HINDSIGHT_PORT = 8899
MIN_FREE_BYTES = 4 * 1024**3

FetchJson = Callable[[str], Any]


# -- small helpers -----------------------------------------------------------
def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hindsight_running(*, host: str = HINDSIGHT_HOST, port: int = HINDSIGHT_PORT,
                      timeout: float = 0.3) -> bool:
    """Whether a Hindsight API is already listening on its loopback port.

    A live process can have modules loaded from the venv that an in-place swap
    renames aside; deferring keeps the running engine and the version pins
    consistent.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: pathlib.Path) -> str:
    return sha256_bytes(path.read_bytes())


def fetch_json(url: str, timeout: float = 20.0) -> Any:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "memory-service-hindsight-auto-update/1",
            "Accept": "application/vnd.github+json, application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def semver(text: str) -> tuple[int, int, int] | None:
    match = SEMVER.match(text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def parse_specifier(spec: str) -> list[tuple[str, tuple[int, int, int]]]:
    """Parse a PEP 440 style ``requires_python`` into comparable clauses.

    Only the operators this project's dependencies actually use are accepted;
    anything else raises, and the caller treats that as "cannot judge".
    """
    clauses: list[tuple[str, tuple[int, int, int]]] = []
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        match = re.match(r"^(>=|<=|==|!=|>|<)\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?$", part)
        if not match:
            raise ValueError(f"unsupported python specifier: {part}")
        op = match.group(1)
        version = tuple(int(g) if g else 0 for g in match.group(2, 3, 4))
        clauses.append((op, version))  # type: ignore[arg-type]
    if not clauses:
        raise ValueError("empty python specifier")
    return clauses


def satisfies(version: tuple[int, int, int], clauses: list[tuple[str, tuple[int, int, int]]]) -> bool:
    for op, target in clauses:
        if op == ">=" and not version >= target:
            return False
        if op == ">" and not version > target:
            return False
        if op == "<=" and not version <= target:
            return False
        if op == "<" and not version < target:
            return False
        if op == "==" and not version == target:
            return False
        if op == "!=" and not version != target:
            return False
    return True


# -- reading the two contracts ----------------------------------------------
def _joined_string(node: ast.AST) -> str | None:
    """Render a string literal / f-string with every substitution as ``{*}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{*}")
        return "".join(parts)
    return None


def _normalize(path: str) -> str:
    """Collapse every path parameter so templates compare across sources."""
    return re.sub(r"\{[^}]*\}", "{*}", path.rstrip("/"))


def adapter_routes() -> set[str]:
    """Route templates the Memory Service adapter actually calls.

    Read from the adapter source rather than a hand-kept list, so the check
    cannot drift away from the code it is meant to protect.
    """
    tree = ast.parse(ADAPTER.read_text(encoding="utf-8"), filename=str(ADAPTER))
    routes: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) and not isinstance(node, ast.JoinedStr):
            continue
        text = _joined_string(node)
        if text and (text.startswith("/v1/default/banks") or text == "/version"):
            routes.add(_normalize(text))
    return routes


def wheel_version(archive: zipfile.ZipFile) -> str | None:
    for name in archive.namelist():
        if name.endswith("hindsight_api/__init__.py"):
            match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', archive.read(name).decode("utf-8"))
            return match.group(1) if match else None
    return None


def wheel_routes(archive: zipfile.ZipFile) -> set[str]:
    """Every ``@app.<method>`` path in the candidate's HTTP module."""
    source = None
    for name in archive.namelist():
        if name.endswith("hindsight_api/api/http.py"):
            source = archive.read(name).decode("utf-8")
            break
    if source is None:
        return set()
    tree = ast.parse(source)
    routes: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not decorator.args:
                continue
            func = decorator.func
            if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "app"):
                continue
            path = _joined_string(decorator.args[0])
            if path:
                routes.add(_normalize(path))
    return routes


# -- the assessment ---------------------------------------------------------
def _gate(ok: bool, name: str, detail: str) -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


def assess(*, fetch: FetchJson | None = None, pinned: str | None = None,
           venv_python: tuple[int, int, int] | None = None) -> dict:
    """Decide whether the newest release can replace the pinned one in place."""
    fetch = fetch or fetch_json
    gates: list[dict] = []

    if pinned is None:
        pinned = current_pin()["version"]
    pinned_version = semver(pinned)
    gates.append(_gate(pinned_version is not None, "pinned_version_parsed",
                       f"pinned {pinned!r}" if pinned_version else f"pinned {pinned!r} is not X.Y.Z"))

    try:
        payload = fetch(f"https://pypi.org/pypi/{PACKAGE}/json")
        latest = str(payload.get("info", {}).get("version") or "")
    except Exception as exc:  # network, JSON, HTTP
        return _report(gates + [_gate(False, "pypi_reachable", f"{type(exc).__name__}: {exc}")],
                       pinned=pinned, latest=None, upgradable=False)
    latest_version = semver(latest)
    gates.append(_gate(latest_version is not None, "latest_version_parsed",
                       f"latest {latest!r}" if latest_version else f"latest {latest!r} is not X.Y.Z"))
    if pinned_version is None or latest_version is None:
        return _report(gates, pinned=pinned, latest=latest, upgradable=False)

    gates.append(_gate(latest_version > pinned_version, "newer_than_pinned",
                       f"pinned {pinned} -> latest {latest}"))
    if latest_version <= pinned_version:
        return _report(gates, pinned=pinned, latest=latest, upgradable=False)

    # A major bump changes the upstream contract by definition; only a human
    # may accept that, so it is reported rather than applied.
    gates.append(_gate(latest_version[0] == pinned_version[0], "same_major",
                       f"{pinned_version[0]} -> {latest_version[0]}"))

    files = payload.get("releases", {}).get(latest, [])
    wheels = [f for f in files if f.get("packagetype") == "bdist_wheel" and not f.get("yanked")]
    gates.append(_gate(bool(wheels), "release_has_wheel",
                       f"{len(wheels)} wheel file(s) for {latest}"))
    requires_python = payload.get("info", {}).get("requires_python") or ""
    if venv_python is None:
        venv_python = _venv_python_version()
    try:
        clauses = parse_specifier(requires_python) if requires_python else []
        python_ok = venv_python is not None and (not clauses or satisfies(venv_python, clauses))
        detail = f"requires_python {requires_python or '(none)'}; venv {venv_python}"
    except ValueError as exc:
        python_ok = False
        detail = str(exc)
    gates.append(_gate(python_ok, "python_compatible", detail))

    routes_ok = False
    api_version = None
    if wheels:
        wheel_path = _download(wheels[0]["url"], wheels[0]["filename"])
        try:
            with zipfile.ZipFile(wheel_path) as archive:
                api_version = wheel_version(archive)
                available = wheel_routes(archive)
            missing = sorted(adapter_routes() - available)
            routes_ok = bool(available) and not missing
            gates.append(_gate(routes_ok, "adapter_routes_present",
                               "missing: " + ", ".join(missing) if missing
                               else f"{len(available)} routes, every adapter route present"))
            gates.append(_gate(api_version == latest, "wheel_version_matches_release",
                               f"__version__ {api_version!r} vs release {latest!r}"))
        finally:
            wheel_path.unlink(missing_ok=True)
    else:
        gates.append(_gate(False, "adapter_routes_present", "no wheel to inspect"))

    commit, commit_detail = _resolve_commit(latest)
    gates.append(_gate(bool(commit), "upstream_tag_resolves", commit_detail))

    # Re-pinning recomputes the source lock, which would otherwise absorb an
    # unrelated edit made after the last lock was written.  Refuse to upgrade
    # over a tree that already disagrees with its own lock.
    drifted = local_drift()
    gates.append(_gate(not drifted, "working_tree_matches_source_lock",
                       "drifted: " + ", ".join(drifted[:8]) if drifted
                       else "source lock matches the working tree"))

    upgradable = all(gate["ok"] for gate in gates)
    return _report(gates, pinned=pinned, latest=latest, upgradable=upgradable,
                   commit=commit, api_version=api_version)


def local_drift() -> list[str]:
    """Runtime, migration and pyproject inputs that no longer match ``locks/source-lock.json``.

    Missing or malformed locks fail closed: returning an empty drift list means
    a readable lock matches the working tree, not that the lock was optional.
    """
    lock_name = str(SOURCE_LOCK.relative_to(ROOT))
    try:
        source = json.loads(SOURCE_LOCK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [f"{lock_name} (missing or unreadable)"]
    runtime = _source_files(("service", "clients", "contracts", "adapters", "workers"))
    migration = _source_files(("migration",))
    drifted = set(_drift(source.get("runtime_source_files") or [], runtime))
    drifted |= set(_drift(source.get("migration_source_files") or [], migration))
    expected_pyproject = source.get("pyproject_sha256")
    pyproject = ROOT / "pyproject.toml"
    # A lock without a pyproject hash is incomplete: treating the absent field
    # as "nothing to compare" would let a drifted pyproject pass silently.
    if (not isinstance(expected_pyproject, str) or not expected_pyproject
            or not pyproject.is_file()
            or sha256_file(pyproject) != expected_pyproject):
        drifted.add("pyproject.toml")
    return sorted(drifted)


def _report(gates: list[dict], *, pinned: str | None, latest: str | None,
            upgradable: bool, commit: str | None = None,
            api_version: str | None = None) -> dict:
    pinned_version = semver(pinned) if pinned else None
    latest_version = semver(latest) if latest else None
    update_available = bool(pinned_version and latest_version and latest_version > pinned_version)
    # "Not newer than pinned" is not a blocker when there is nothing to
    # upgrade; listing it would read as a fault on a fully current install.
    blocking = [gate["name"] for gate in gates
                if not gate["ok"] and (update_available or gate["name"] != "newer_than_pinned")]
    return {
        "checked_at": now(),
        "package": PACKAGE,
        "pinned": pinned,
        "latest": latest,
        "upstream_commit": commit,
        "api_version": api_version,
        "update_available": update_available,
        "upgradable": bool(upgradable),
        "blocking_gates": blocking,
        "gates": gates,
    }


def _venv_python_version() -> tuple[int, int, int] | None:
    python = VENV / "bin" / "python"
    if not python.exists():
        return None
    try:
        out = subprocess.run([str(python), "-c", "import sys;print('%d.%d.%d' % sys.version_info[:3])"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return semver(out.stdout.strip())


def _resolve_commit(tag: str) -> tuple[str | None, str]:
    """Dereference ``vX.Y.Z`` to the commit the release was cut from."""
    if not shutil.which("gh"):
        return None, "gh CLI is not installed; cannot resolve the upstream commit"
    ref = f"tags/v{tag}"
    try:
        out = subprocess.run(
            ["gh", "api", f"repos/{UPSTREAM_REPO}/git/ref/{ref}", "--jq", ".object.type + \" \" + .object.sha"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if out.returncode != 0:
        return None, f"tag {ref} not found: {out.stderr.strip()[:200]}"
    kind, _, sha = out.stdout.strip().partition(" ")
    if kind == "tag":
        # An annotated tag points at a tag object; dereference one more step.
        try:
            inner = subprocess.run(
                ["gh", "api", f"repos/{UPSTREAM_REPO}/git/tags/{sha}", "--jq", ".object.type + \" \" + .object.sha"],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if inner.returncode != 0:
            return None, f"annotated tag {sha} could not be dereferenced: {inner.stderr.strip()[:200]}"
        kind, _, sha = inner.stdout.strip().partition(" ")
    if kind != "commit" or not re.match(r"^[0-9a-f]{40}$", sha):
        return None, f"tag resolved to {kind!r} {sha!r}, not a commit"
    return sha, f"tag v{tag} -> commit {sha}"


def _download(url: str, filename: str) -> pathlib.Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    target = STATE_DIR / filename
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "memory-service-hindsight-auto-update/1"}),
        timeout=120,
    ) as response:
        target.write_bytes(response.read())
    return target


# -- reading and rewriting the pins ----------------------------------------
def current_pin() -> dict:
    """The pin this tree actually ships, read from the adapter constants."""
    text = CAPABILITIES.read_text(encoding="utf-8")
    version = re.search(r'^REFERENCE_VERSION\s*=\s*"([^"]+)"', text, re.M)
    commit = re.search(r'^REFERENCE_COMMIT\s*=\s*"([^"]+)"', text, re.M)
    return {
        "version": version.group(1) if version else "",
        "commit": commit.group(1) if commit else "",
    }


def _replace_once(path: pathlib.Path, pattern: str, replacement: str, *, what: str) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, text, count=1, flags=re.M)
    if count != 1:
        raise RuntimeError(f"could not update {what} in {path.name}: pattern matched {count} times")
    path.write_text(updated, encoding="utf-8")


def _file_entry(path: pathlib.Path) -> dict:
    data = path.read_bytes()
    return {"path": path.relative_to(ROOT).as_posix(), "bytes": len(data),
            "sha256": sha256_bytes(data)}


def _source_files(directories: tuple[str, ...]) -> list[dict]:
    entries: list[dict] = []
    for directory in directories:
        base = ROOT / directory
        if not base.exists():
            continue
        paths: set[pathlib.Path] = set()
        for pattern in ("*.py", "*.sql"):
            paths.update(base.rglob(pattern))
        for path in sorted(paths):
            if "__pycache__" in path.parts:
                continue
            entries.append(_file_entry(path))
    return entries


def _digest(entries: list[dict]) -> str:
    canonical = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(canonical)


def repin(version: str, commit: str) -> dict:
    """Move every version artifact to the release that was just installed.

    Returns the changed files and any pre-existing drift the recomputed lock
    absorbs, so an upgrade can never quietly bless an unrelated edit.
    """
    changed: list[str] = []
    # Snapshot drift before touching anything: a file this run rewrites would
    # otherwise be reported as pre-existing drift of its own making.
    source = json.loads(SOURCE_LOCK.read_text(encoding="utf-8"))
    drifted = sorted(set(_drift(source.get("runtime_source_files") or [],
                                _source_files(("service", "clients", "contracts", "adapters", "workers"))))
                     | set(_drift(source.get("migration_source_files") or [],
                                  _source_files(("migration",)))))
    _replace_once(CAPABILITIES, r'^REFERENCE_VERSION\s*=\s*"[^"]+"',
                  f'REFERENCE_VERSION = "{version}"', what="REFERENCE_VERSION")
    _replace_once(CAPABILITIES, r'^REFERENCE_COMMIT\s*=\s*"[^"]+"',
                  f'REFERENCE_COMMIT = "{commit}"', what="REFERENCE_COMMIT")
    changed.append(str(CAPABILITIES.relative_to(ROOT)))

    # The pin test deliberately hard-codes the validated release.  A tool may
    # only move it together with a validation record, which is the report this
    # run writes; the change is listed so the record is complete.
    _replace_once(PIN_TEST, r'self\.assertEqual\(REFERENCE_VERSION, "[^"]+"\)',
                  f'self.assertEqual(REFERENCE_VERSION, "{version}")', what="pinned version literal")
    _replace_once(PIN_TEST, r'self\.assertEqual\(REFERENCE_COMMIT, "[^"]+"\)',
                  f'self.assertEqual(REFERENCE_COMMIT, "{commit}")', what="pinned commit literal")
    changed.append(str(PIN_TEST.relative_to(ROOT)))

    lock = json.loads(MODEL_LOCK.read_text(encoding="utf-8"))
    lock["package"] = {"name": PACKAGE, "version": version}
    MODEL_LOCK.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    changed.append(str(MODEL_LOCK.relative_to(ROOT)))

    runtime = _source_files(("service", "clients", "contracts", "adapters", "workers"))
    migration = _source_files(("migration",))
    source["generated_at"] = now()
    source["runtime_source_files"] = runtime
    source["runtime_source_lock_sha256"] = _digest(runtime)
    source["migration_source_files"] = migration
    source["migration_source_lock_sha256"] = _digest(migration)
    source["pyproject_sha256"] = sha256_file(ROOT / "pyproject.toml")
    source["git"] = _git_metadata()
    notes = source.setdefault("notes", [])
    note = (f"{now()}: 由 tools/hindsight_auto_update.py 自动升级到 Hindsight {version} 后重算；"
            "此前授权记录中引用的锁哈希因此指向已取代的工作树。")
    if note not in notes:
        notes.append(note)
    SOURCE_LOCK.write_text(json.dumps(source, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                           encoding="utf-8")
    changed.append(str(SOURCE_LOCK.relative_to(ROOT)))
    return {"changed": changed, "drifted": sorted(drifted)}


def _drift(previous: list[dict], current: list[dict]) -> list[str]:
    """Files whose recorded hash differs from what is on disk right now."""
    was = {entry["path"]: entry.get("sha256") for entry in previous}
    now_hashes = {entry["path"]: entry.get("sha256") for entry in current}
    drift = []
    for path in sorted(set(was) | set(now_hashes)):
        if was.get(path) != now_hashes.get(path):
            drift.append(path)
    return drift


def refresh_source_lock(*, dry_run: bool = False) -> dict:
    """Re-freeze ``locks/source-lock.json`` against the current working tree.

    Deliberately separate from an upgrade: absorbing an edit made after the
    last authorization into the lock is a decision a person makes, not a side
    effect of installing a package.
    """
    source = json.loads(SOURCE_LOCK.read_text(encoding="utf-8"))
    runtime = _source_files(("service", "clients", "contracts", "adapters", "workers"))
    migration = _source_files(("migration",))
    drifted = sorted(set(_drift(source.get("runtime_source_files") or [], runtime))
                     | set(_drift(source.get("migration_source_files") or [], migration)))
    result = {"drifted": drifted, "written": False, "path": str(SOURCE_LOCK.relative_to(ROOT))}
    if dry_run:
        return result
    source["generated_at"] = now()
    source["runtime_source_files"] = runtime
    source["runtime_source_lock_sha256"] = _digest(runtime)
    source["migration_source_files"] = migration
    source["migration_source_lock_sha256"] = _digest(migration)
    source["pyproject_sha256"] = sha256_file(ROOT / "pyproject.toml")
    source["git"] = _git_metadata()
    note = (f"{now()}: 按用户指示用 tools/hindsight_auto_update.py --refresh-lock 重新冻结当前工作树；"
            "此前授权记录中引用的锁哈希因此指向已取代的工作树。")
    notes = source.setdefault("notes", [])
    if note not in notes:
        notes.append(note)
    SOURCE_LOCK.write_text(json.dumps(source, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                           encoding="utf-8")
    result["written"] = True
    return result


# -- applying the upgrade ---------------------------------------------------
def _run(cmd: list[str], *, timeout: float, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(cwd) if cwd else None)


def _git_metadata() -> dict:
    """Bind the source lock to the checked-out commit when a git tree is present."""
    try:
        head = _run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], timeout=30)
    except Exception:
        head = None
    commit = head.stdout.strip() if head is not None and head.returncode == 0 else ""
    if not commit:
        return {"available": False, "commit": None,
                "note": "not a git work tree; lock records working-tree file hashes"}
    return {"available": True, "commit": commit,
            "note": "HEAD commit at lock refresh; hashes reflect the working tree"}


def _previous_venvs() -> list[pathlib.Path]:
    """Previous venvs ordered oldest to newest by recorded version.

    Directory names carry release versions, so lexicographic order puts
    ``1.10.0`` before ``1.9.0`` and would prune the newest backup. Unknown
    names sort first so a well-formed backup is always preferred for keeping.
    """
    def key(path: pathlib.Path) -> tuple[bool, tuple[int, int, int], str]:
        version = semver(path.name.removeprefix("hindsight-venv-prev-"))
        return (version is not None, version or (0, 0, 0), path.name)

    return sorted((p for p in ENGINE_HOME.glob("hindsight-venv-prev-*") if p.is_dir()),
                  key=key)


def _write_swap_marker(version: str, previous: pathlib.Path) -> None:
    payload = {"version": version, "previous": previous.name, "started_at": now()}
    SWAP_MARKER.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_swap_marker() -> dict:
    try:
        payload = json.loads(SWAP_MARKER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def recover_interrupted_swap() -> str | None:
    """Undo a swap that died between the rename and the reinstall.

    The marker names the exact previous directory written before the rename,
    so recovery can tell the two crash points apart even when older backups
    are still on disk: if that directory exists the rename happened and
    whatever sits at the venv path is a partial clone; if it does not, the
    rename never ran and the healthy venv must not be touched.
    """
    if not SWAP_MARKER.exists():
        return None
    marker = _read_swap_marker()
    previous_name = marker.get("previous")
    if isinstance(previous_name, str) and previous_name:
        candidate = ENGINE_HOME / previous_name
        if candidate.parent != ENGINE_HOME or not candidate.is_dir():
            # Crash before ``VENV.rename(previous)``: the live venv is still
            # the working install, so only the stale marker is cleared.
            SWAP_MARKER.unlink(missing_ok=True)
            return "cleared swap marker; kept existing venv"
        if VENV.exists():
            shutil.rmtree(VENV, ignore_errors=True)
        candidate.rename(VENV)
        SWAP_MARKER.unlink(missing_ok=True)
        return f"restored {VENV.name} from {candidate.name}"

    # Legacy text markers did not name the previous directory. Only a single
    # backup makes recovery unambiguous; with several, leave both for a human.
    previous = _previous_venvs()
    if len(previous) != 1:
        return None
    if VENV.exists():
        shutil.rmtree(VENV, ignore_errors=True)
    previous[-1].rename(VENV)
    SWAP_MARKER.unlink(missing_ok=True)
    return f"restored {VENV.name} from {previous[-1].name}"


def _free_bytes(path: pathlib.Path) -> int:
    probe = path
    while not probe.exists():
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _clone(src: pathlib.Path, dst: pathlib.Path) -> None:
    """Copy a venv cheaply; APFS clonefile keeps the 1.4G install instant."""
    result = _run(["cp", "-c", "-R", str(src), str(dst)], timeout=900)
    if result.returncode != 0:
        shutil.copytree(src, dst, symlinks=True)


def install_into_venv(version: str) -> dict:
    """Swap the venv for a copy of itself carrying the new release.

    The working venv is renamed aside first and rebuilt at its own final path,
    so every console-script shebang pip writes is correct and rollback is a
    rename rather than a reinstall.
    """
    if not VENV.is_dir():
        raise RuntimeError(f"{VENV} is not an installed venv")
    if _free_bytes(VENV) < MIN_FREE_BYTES:
        raise RuntimeError(f"not enough free disk space under {VENV}")
    pinned = current_pin()["version"] or "unknown"
    previous = ENGINE_HOME / f"hindsight-venv-prev-{pinned}"
    if previous.exists():
        shutil.rmtree(previous)
    _write_swap_marker(version, previous)
    VENV.rename(previous)
    try:
        _clone(previous, VENV)
        result = _run(
            [str(VENV / "bin" / "python"), "-m", "pip", "install",
             "--disable-pip-version-check", "--no-input", "--upgrade",
             "--upgrade-strategy", "only-if-needed", f"{PACKAGE}=={version}"],
            timeout=3600,
        )
        if result.returncode != 0:
            raise RuntimeError(f"pip install failed: {(result.stderr or result.stdout).strip()[-600:]}")
    except Exception:
        if VENV.exists():
            shutil.rmtree(VENV, ignore_errors=True)
        previous.rename(VENV)
        SWAP_MARKER.unlink(missing_ok=True)
        raise
    SWAP_MARKER.unlink(missing_ok=True)
    return {"previous": previous.name, "installed": version}


def probe_venv(version: str) -> dict:
    script = (
        "import sys, hindsight_api\n"
        "from hindsight_api.api.http import create_app\n"
        "print(hindsight_api.__version__)\n"
    )
    result = _run([str(VENV / "bin" / "python"), "-I", "-c", script], timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"installed package does not import: {(result.stderr or '').strip()[-600:]}")
    reported = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    if reported != version:
        raise RuntimeError(f"installed package reports {reported!r}, expected {version!r}")
    return {"imported": True, "version": reported}


def rollback_venv(previous_name: str) -> None:
    previous = ENGINE_HOME / previous_name
    if VENV.exists():
        shutil.rmtree(VENV, ignore_errors=True)
    if previous.exists():
        previous.rename(VENV)


def run_tests() -> dict:
    # Use stdlib unittest: the daily job runs with system python and must not
    # depend on pytest being installed.
    result = _run([sys.executable, "-I", "-B", "-m", "unittest", "discover",
                   "-s", "tests", "-t", ".", "-v"], timeout=1800, cwd=ROOT)
    combined = (result.stdout or "") + "\n" + (result.stderr or "")
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    summary = [line for line in lines
               if re.search(r"^Ran \d+ tests|^OK(\s|$)|^FAILED", line)]
    tail = summary[-2:] if summary else lines[-2:]
    return {"ok": result.returncode == 0, "returncode": result.returncode, "tail": tail}


def backup_files(paths: list[pathlib.Path]) -> dict[str, pathlib.Path]:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    saved: dict[str, pathlib.Path] = {}
    for path in paths:
        target = BACKUP_DIR / path.relative_to(ROOT).as_posix().replace("/", "__")
        target.write_bytes(path.read_bytes())
        saved[str(path)] = target
    return saved


def restore_files(saved: dict[str, pathlib.Path]) -> list[str]:
    restored: list[str] = []
    for original, copy in saved.items():
        path = pathlib.Path(original)
        path.write_bytes(copy.read_bytes())
        restored.append(str(path.relative_to(ROOT)))
    return restored


def prune_previous(keep: int = 1) -> list[str]:
    removed: list[str] = []
    previous = _previous_venvs()
    for path in previous[:-keep] if keep else previous:
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path.name)
    return removed


# -- state and notification -------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                          encoding="utf-8")


def notify(title: str, body: str, *, quiet: bool = True) -> dict:
    if not NOTIFIER.is_file():
        return {"sent": False, "reason": f"{NOTIFIER} is missing"}
    cmd = [str(NOTIFIER), title, body]
    if quiet:
        cmd.append("--quiet")
    try:
        result = _run(cmd, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"sent": False, "reason": f"{type(exc).__name__}: {exc}"}
    return {"sent": result.returncode == 0, "returncode": result.returncode,
            "detail": (result.stderr or "").strip()[:300]}


def audit_note(report: dict, changes: list[str]) -> pathlib.Path | None:
    """A human-readable record beside the source lock it rewrote."""
    if not changes:
        return None
    target = ROOT / "runbooks" / "changelog" / f"HINDSIGHT-AUTO-UPDATE-{datetime.now():%Y%m%d-%H%M%S}.md"
    lines = [
        f"# Hindsight 自动升级记录 {datetime.now():%F %T}",
        "",
        f"- 版本：`{report.get('pinned')}` → `{report.get('latest')}`",
        f"- 上游提交：`{report.get('upstream_commit')}`",
        f"- 触发：`tools/hindsight_auto_update.py --apply`",
        "",
        "## 变更文件",
        "",
    ]
    lines.extend(f"- `{path}`" for path in changes)
    lines += [
        "",
        "## 说明",
        "",
        "本次升级只替换隔离引擎 venv 与版本 pin；本工具不启停引擎与 Worker，"
        "治理库、令牌与记忆正文均未改动。此前 M6 授权记录中引用的源码锁哈希"
        "指向的是升级前的工作树。",
        "",
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines), encoding="utf-8")
    return target


# -- entry point ------------------------------------------------------------
def apply_upgrade(report: dict, *, notify_on: bool = True) -> dict:
    version = report["latest"]
    commit = report["upstream_commit"]
    pinned = report["pinned"]
    outcome: dict = {"applied": False, "version": version}

    backup_targets = [CAPABILITIES, PIN_TEST, MODEL_LOCK, SOURCE_LOCK]
    saved = backup_files(backup_targets)
    previous_name = None
    try:
        swap = install_into_venv(version)
        previous_name = swap["previous"]
        outcome["probe"] = probe_venv(version)
        pinned_files = repin(version, commit)
        outcome["files"] = pinned_files["changed"]
        outcome["pre_existing_drift"] = pinned_files["drifted"]
        outcome["tests"] = run_tests()
        if not outcome["tests"]["ok"]:
            raise RuntimeError("test suite failed after re-pin: "
                               + " / ".join(outcome["tests"]["tail"]))
    except Exception as exc:
        outcome["error"] = f"{type(exc).__name__}: {exc}"
        if previous_name:
            rollback_venv(previous_name)
        outcome["restored_files"] = restore_files(saved)
        outcome["applied"] = False
        if notify_on:
            outcome["notify"] = notify(
                "Hindsight 升级失败已回滚",
                f"目标版本 {version}（原 {pinned}）。\n{outcome['error']}\n"
                "venv 与版本 pin 已恢复到升级前状态，引擎状态未改动。",
            )
        return outcome

    outcome["applied"] = True
    outcome["pruned"] = prune_previous(keep=1)
    note = audit_note(report, outcome["files"])
    if note:
        outcome["audit_note"] = str(note.relative_to(ROOT))
    if notify_on:
        outcome["notify"] = notify(
            "Hindsight 已自动升级",
            f"{pinned} → {version}（上游 {commit[:12]}）。\n"
            "隔离 venv 已替换，版本 pin 与两份锁已重算，memory-service 测试全绿。\n"
            f"记录：{outcome.get('audit_note', '(无)')}\n引擎与 Worker 未由本工具启动或重启。",
        )
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="upgrade when the assessment is clean")
    parser.add_argument("--dry-run", action="store_true", help="assess only; never write or notify")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--offline", action="store_true", help="skip network; report the pinned state")
    parser.add_argument("--refresh-lock", action="store_true",
                        help="re-freeze locks/source-lock.json against the working tree and exit")
    parser.add_argument("--report", type=pathlib.Path, default=REPORT)
    args = parser.parse_args(argv)

    if args.refresh_lock:
        result = refresh_source_lock(dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    recovered = recover_interrupted_swap()
    if recovered:
        print(f"recovered: {recovered}")

    if args.offline:
        report = {"checked_at": now(), "package": PACKAGE, "pinned": current_pin()["version"],
                  "latest": None, "update_available": False, "upgradable": False,
                  "skipped": "offline", "gates": []}
    else:
        report = assess()
        if report.get("upgradable") and hindsight_running():
            report["gates"] = list(report.get("gates") or []) + [
                _gate(False, "hindsight_stopped",
                      f"Hindsight API is listening on {HINDSIGHT_HOST}:{HINDSIGHT_PORT}; "
                      "stop the engine and memory-service before an in-place venv swap"),
            ]
            report["blocking_gates"] = list(report.get("blocking_gates") or []) + ["hindsight_stopped"]
            report["upgradable"] = False

    result: dict[str, Any] = {"report": report}
    should_apply = args.apply and not args.dry_run and report.get("upgradable")
    if should_apply:
        result["apply"] = apply_upgrade(report, notify_on=not args.no_notify)
    elif not args.dry_run and not args.no_notify and not args.offline:
        state = load_state()
        if report.get("update_available") and not report.get("upgradable"):
            if state.get("notified_version") != report["latest"]:
                body = (f"检测到 {report['pinned']} → {report['latest']}，但无法直接升级。\n"
                        "未通过的门槛：" + ", ".join(report["blocking_gates"]) + "\n"
                        "详情见 ~/.local/state/memory-service/hindsight-auto-update/hindsight-auto-update.json")
                result["notify"] = notify("Hindsight 有新版本，需要人工处理", body)
                state["notified_version"] = report["latest"]
        state["last_check"] = report["checked_at"]
        save_state(state)

    if not args.dry_run:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                               encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

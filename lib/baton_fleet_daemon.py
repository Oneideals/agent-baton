"""Optional host-level watchdog daemon for warm-round-v1 fleet runs.

The per-run sentinel remains the leader and owns the run-level flock/epoch
protocol.  This module adds an optional host-level process (``baton fleet
daemon``) that periodically discovers active supervised runs, verifies that a
coordinator is still attached (or that the run is poll-observed), and starts
the normal per-run sentinel when it is missing.  It never bypasses the run
lock, epoch fencing, or tombstones, and it never touches legacy/unsupported or
unowned runs.

The daemon is deliberately optional: lazy ensure in active CLI commands keeps
working when no daemon is installed, and the daemon and per-run sentinels
coexist safely.
"""
from __future__ import annotations

import json
import os
import pathlib
import plistlib
import shlex
import signal
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

import baton_fleet_state as fs
from baton_fleet_notify import coordinator_identity_check

CLI_PATH = pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton"
DAEMON_SCHEMA = 1
DEFAULT_INTERVAL_SECONDS = 10.0
HOST_SUSPEND_THRESHOLD_SECONDS = 10.0
SERVICE_LABEL = "dev.agent-baton.fleet-daemon"
SERVICE_NAME = "baton-fleet-daemon"


# ---------------------------------------------------------------------------
# Paths / discovery
# ---------------------------------------------------------------------------

def agent_baton_root(store_root: Optional[Any] = None) -> pathlib.Path:
    if store_root is not None:
        return pathlib.Path(store_root).expanduser().resolve()
    raw = os.environ.get("AGENT_BATON_HOME") or "~/.agent-baton"
    return pathlib.Path(raw).expanduser().resolve()


def daemon_paths(store_root: Optional[Any] = None) -> Dict[str, pathlib.Path]:
    root = agent_baton_root(store_root)
    return {
        "root": root,
        "lock": root / "fleet-daemon.lock",
        "state": root / "fleet-daemon.json",
        "log": root / "fleet-daemon.log",
    }


def discover_fleet_dirs(
    store_root: Optional[Any] = None,
    extra_dirs: Sequence[Any] = (),
) -> List[pathlib.Path]:
    """Return every existing fleet directory this host daemon may scan.

    Sources: explicit ``--fleets-dir`` paths, git projects registered in
    ``projects.json`` (``<project>/.agent-baton/fleets``), and the private
    non-git fleet root (``<store>/non-git-fleets/*``).
    """
    root = agent_baton_root(store_root)
    found: List[pathlib.Path] = []
    seen: set[str] = set()

    def _add(path: pathlib.Path) -> None:
        try:
            resolved = path.expanduser().resolve()
        except OSError:
            return
        if resolved.is_dir():
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                found.append(resolved)

    for extra in extra_dirs or ():
        if extra:
            _add(pathlib.Path(extra))

    registry = root / "projects.json"
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if isinstance(data, dict):
        for project_s in data:
            try:
                project = pathlib.Path(project_s).expanduser().resolve()
            except OSError:
                continue
            _add(project / ".agent-baton" / "fleets")

    non_git_root = root / "non-git-fleets"
    try:
        children = sorted(non_git_root.iterdir()) if non_git_root.is_dir() else []
    except OSError:
        children = []
    for child in children:
        _add(child)

    return sorted(found, key=lambda p: str(p))


# ---------------------------------------------------------------------------
# Host-side eligibility checks
# ---------------------------------------------------------------------------

def host_owned(paths: fs.RunPaths, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Host-level ownership check used by the daemon.

    Unlike the interactive CLI (which additionally requires the caller's
    ``HC_TERMINAL_ID`` to match), the daemon may only start a supervisor when
    the stored controller binding is attached, fresh, points at a live agent
    terminal with the same session fingerprint, or when the run is poll
    observed and has no coordinator lease.
    """
    if fs.is_poll_manifest(manifest):
        return {"ok": True, "reason": "poll_backend"}
    controller = fs.read_controller(paths)
    if not isinstance(controller, dict):
        return {"ok": False, "reason": "missing_controller_lease"}
    state = fs.controller_state(controller)
    if state != "attached":
        return {"ok": False, "reason": f"controller_state:{state}"}
    if not fs.controller_lease_fresh(controller):
        return {"ok": False, "reason": "controller_lease_expired"}
    terminal = str(controller.get("coordinator_terminal") or "")
    if not terminal:
        return {"ok": False, "reason": "missing_controller_terminal"}
    parent = str(manifest.get("parent_terminal") or "")
    if not controller.get("adopted_from") and parent and terminal != parent:
        return {"ok": False, "reason": "controller_terminal_mismatch"}
    import baton_fleet_steward as bst
    probe = bst.hc_get_terminal(terminal)
    if not probe.get("ok"):
        reason = "terminal_missing" if probe.get("missing") else f"terminal_probe_failed:{probe.get('error') or 'error'}"
        return {"ok": False, "reason": reason}
    info = probe.get("info") if isinstance(probe.get("info"), dict) else {}
    ident = coordinator_identity_check(info, expected_terminal=terminal)
    if not ident.get("ok"):
        return {"ok": False, "reason": str(ident.get("reason") or "agent_session_unconfirmed")}
    stored_session = str(controller.get("session_id") or "")
    if stored_session and str(ident.get("session_fingerprint") or "") != stored_session:
        return {"ok": False, "reason": "coordinator_session_mismatch"}
    return {
        "ok": True, "reason": "attached",
        "terminal": terminal,
        "session_fingerprint": str(ident.get("session_fingerprint") or ""),
        "lease_id": str((controller.get("lease") or {}).get("id") or ""),
    }


def has_live_warm_worker(manifest: Dict[str, Any]) -> bool:
    """Best-effort direct probe for a live warm worker (never via a coordinator)."""
    workers = manifest.get("workers") or []
    if not workers:
        return False
    if fs.is_poll_manifest(manifest):
        try:
            import baton_fleet_observe as observe
            rt = observe.resolve_backend(None, {"backend": manifest.get("backend") or "tmux"})
        except Exception:
            return False
        for worker in workers:
            if not isinstance(worker, dict) or worker.get("status") == "stopped" or not worker.get("terminal"):
                continue
            try:
                probe = observe.probe_worker(rt, worker, baseline=None, lines=1)
            except Exception:
                continue
            if not probe.get("probe_error") and probe.get("state") == "live":
                return True
        return False
    import baton_fleet_steward as bst
    for worker in workers:
        if not isinstance(worker, dict) or worker.get("status") == "stopped":
            continue
        addr = str(worker.get("terminal") or "")
        if not addr:
            continue
        try:
            probe = bst.hc_get_terminal(addr)
        except Exception:
            continue
        if not probe.get("ok"):
            continue
        info = probe.get("info") if isinstance(probe.get("info"), dict) else {}
        if str(info.get("state") or "") == "live":
            return True
    return False


def _candidate_precheck(paths: fs.RunPaths, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Cheap checks before doing external probes / taking the run lock."""
    if not fs.is_protocol_v2(manifest):
        return {"eligible": False, "reason": "legacy_protocol"}
    sup = manifest.get("supervision") if isinstance(manifest.get("supervision"), dict) else {}
    mode = str(sup.get("mode") or "")
    if mode != "stewarded":
        return {"eligible": False, "reason": f"supervision_{mode or 'missing'}"}
    if manifest.get("status") not in ("running", "settled"):
        return {"eligible": False, "reason": "not_supervisable"}
    if not manifest.get("workers"):
        return {"eligible": False, "reason": "not_supervisable"}
    if all(isinstance(w, dict) and w.get("status") == "stopped" for w in manifest.get("workers") or []):
        return {"eligible": False, "reason": "not_supervisable"}
    if fs.is_tombstoned(paths):
        return {"eligible": False, "reason": "tombstoned"}
    ctl = fs.read_control(paths)
    if not isinstance(ctl, dict):
        return {"eligible": False, "reason": "control_missing"}
    cstate = str(ctl.get("state") or "")
    if cstate != "open":
        # Never create a fresh control/epoch for a run whose lifecycle state
        # is unknown; only the existing open control may be supervised.
        return {"eligible": False, "reason": f"control_{cstate or 'unknown'}"}
    return {"eligible": True, "reason": None}


def _ensure_one(paths: fs.RunPaths, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure one run's supervisor under the run lock, re-validating everything."""
    import baton_fleet_steward as bst
    pre = _candidate_precheck(paths, manifest)
    if not pre.get("eligible"):
        return {"action": "skip", "reason": pre["reason"], "ok": False, "started": False}
    if bst.sentinel_alive(paths):
        return {"action": "skip", "reason": "sentinel_alive", "ok": True, "started": False,
                "already_running": True}
    owned = host_owned(paths, manifest)
    if not owned.get("ok"):
        return {"action": "skip", "reason": owned.get("reason"), "ok": False, "started": False}
    if not has_live_warm_worker(manifest):
        return {"action": "skip", "reason": "no_live_worker", "ok": False, "started": False}

    project = pathlib.Path(str(manifest.get("project") or "")) if manifest.get("project") else pathlib.Path(".")
    with fs.run_lock(paths):
        latest = fs.read_json(paths.manifest, None)
        if not isinstance(latest, dict):
            return {"action": "skip", "reason": "manifest_missing", "ok": False, "started": False}
        pre2 = _candidate_precheck(paths, latest)
        if not pre2.get("eligible"):
            return {"action": "skip", "reason": pre2["reason"], "ok": False, "started": False}
        if bst.sentinel_alive(paths):
            return {"action": "skip", "reason": "sentinel_alive", "ok": True, "started": False,
                    "already_running": True}
        # Re-check ownership under the run lock so a concurrent adopt/clean
        # cannot race us into starting a supervisor for an unowned run.
        owned2 = host_owned(paths, latest)
        if not owned2.get("ok"):
            return {"action": "skip", "reason": owned2.get("reason"), "ok": False, "started": False}
        res = bst.ensure_supervisor(paths, project, latest, owned=True, supervisable=True)
        started = bool(res.get("started"))
        return {
            "action": "ensure" if started or res.get("already_running") else "skip",
            "reason": res.get("reason") if not started else None,
            "ok": bool(res.get("ok")),
            "started": started,
            "already_running": bool(res.get("already_running")),
            "epoch": res.get("epoch"),
            "sentinel_pid": res.get("sentinel_pid"),
            "child_pid": res.get("child_pid"),
        }


# ---------------------------------------------------------------------------
# One scan / daemon loop
# ---------------------------------------------------------------------------

def scan_once(
    store_root: Optional[Any] = None,
    extra_dirs: Sequence[Any] = (),
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Scan all discovered fleet dirs once and ensure missing supervisors."""
    dirs = discover_fleet_dirs(store_root, extra_dirs)
    summary: Dict[str, Any] = {
        "ok": True,
        "scanned_at": fs.now_utc(),
        "fleet_dirs": [str(p) for p in dirs],
        "manifests": 0,
        "candidates": [],
        "ensured": [],
        "skipped": [],
        "errors": [],
    }
    for fleet_dir in dirs:
        try:
            manifest_paths = sorted(fleet_dir.glob("*/manifest.json"))
        except OSError as exc:
            summary["errors"].append({"fleet_dir": str(fleet_dir), "error": str(exc)})
            continue
        for mpath in manifest_paths:
            summary["manifests"] += 1
            try:
                manifest = fs.read_json(mpath, None)
                if not isinstance(manifest, dict):
                    continue
                run_id = str(manifest.get("run_id") or mpath.parent.name)
                if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
                    continue
                paths = fs.RunPaths(fleet_dir, run_id)
                pre = _candidate_precheck(paths, manifest)
                if not pre.get("eligible"):
                    # Inactive/legacy/unsupported runs are expected noise; do
                    # not dump every old run into the daemon state.
                    continue
                summary["candidates"].append({
                    "run_id": run_id,
                    "fleet_dir": str(fleet_dir),
                    "project": manifest.get("project"),
                })
                result = _ensure_one(paths, manifest)
                entry = {"run_id": run_id, "fleet_dir": str(fleet_dir), **result}
                if result.get("action") == "ensure":
                    summary["ensured"].append(entry)
                else:
                    summary["skipped"].append(entry)
            except Exception as exc:
                summary["errors"].append({
                    "manifest": str(mpath),
                    "error": f"{type(exc).__name__}: {exc}",
                })
    return summary


def detect_clock_jump(prev_wall: float, prev_mono: float, now_wall: float, now_mono: float,
                      *, threshold: float = HOST_SUSPEND_THRESHOLD_SECONDS) -> bool:
    """Return True when wall time advanced much more than monotonic time.

    That delta indicates the host slept/suspended rather than a process hang.
    """
    return (float(now_wall) - float(prev_wall)) - (float(now_mono) - float(prev_mono)) >= float(threshold)


def read_daemon_state(store_root: Optional[Any] = None) -> Dict[str, Any]:
    paths = daemon_paths(store_root)
    doc = fs.read_json(paths["state"], None)
    return doc if isinstance(doc, dict) else {}


def daemon_status(store_root: Optional[Any] = None) -> Dict[str, Any]:
    """Read-only daemon liveness/status view."""
    paths = daemon_paths(store_root)
    doc = read_daemon_state(store_root)
    pid = int(doc.get("pid") or 0)
    lstart = doc.get("lstart")
    boot_ok = not doc.get("host_boot_id") or str(doc.get("host_boot_id")) == fs.host_boot_id()
    alive = bool(
        doc.get("running")
        and pid > 0
        and boot_ok
        and fs.pid_matches(pid, lstart)
    )
    return {
        "running": alive,
        "pid": pid if alive else None,
        "state": doc,
        "lock_path": str(paths["lock"]),
        "state_path": str(paths["state"]),
        "log_path": str(paths["log"]),
    }


class FleetDaemon:
    """Long-running host watchdog; holds ``fleet-daemon.lock`` for its lifetime."""

    def __init__(
        self,
        store_root: Optional[Any] = None,
        extra_dirs: Sequence[Any] = (),
        *,
        interval: float = DEFAULT_INTERVAL_SECONDS,
    ) -> None:
        self.store_root = agent_baton_root(store_root)
        self.paths = daemon_paths(self.store_root)
        self.extra_dirs = list(extra_dirs or ())
        self.interval = max(0.05, float(interval))
        self.stop_requested = False
        self.started_at = fs.now_utc()
        self.last_scan: Optional[Dict[str, Any]] = None
        self.scans = 0
        self.host_resume_count = 0
        self.host_restart_count = 0
        self.last_host_resume_at: Optional[str] = None
        self.boot_id = fs.host_boot_id()
        self.last_wall: Optional[float] = None
        self.last_mono: Optional[float] = None

    def _signal(self, signum: int, frame: Any) -> None:
        self.stop_requested = True

    def _write_state(self, *, running: bool, **extra: Any) -> None:
        doc: Dict[str, Any] = {
            "schema": DAEMON_SCHEMA,
            "pid": os.getpid(),
            "lstart": fs.pid_start(os.getpid()),
            "host_boot_id": self.boot_id,
            "running": bool(running),
            "started_at": self.started_at,
            "updated_at": fs.now_utc(),
            "interval_seconds": self.interval,
            "scans": self.scans,
            "host_resume_count": self.host_resume_count,
            "host_restart_count": self.host_restart_count,
            "last_host_resume_at": self.last_host_resume_at,
            "last_scan": self.last_scan,
            "fleet_dirs": [str(p) for p in discover_fleet_dirs(self.store_root, self.extra_dirs)],
        }
        if not running:
            doc["stopped_at"] = fs.now_utc()
        doc.update(extra)
        doc["heartbeat_at"] = fs.now_utc()
        try:
            self.paths["root"].mkdir(parents=True, exist_ok=True)
            fs.atomic_write_json(self.paths["state"], doc, create_parent=True)
        except OSError:
            pass

    def _observe_host(self) -> None:
        now_wall = time.time()
        now_mono = time.monotonic()
        if self.last_wall is not None and self.last_mono is not None:
            if detect_clock_jump(self.last_wall, self.last_mono, now_wall, now_mono):
                self.host_resume_count += 1
                self.last_host_resume_at = fs.now_utc()
        self.last_wall = now_wall
        self.last_mono = now_mono
        bid = fs.host_boot_id()
        if self.boot_id and bid and bid != self.boot_id:
            self.host_restart_count += 1
        self.boot_id = bid

    def run(self, *, once: bool = False) -> Dict[str, Any]:
        if once:
            with fs.file_lock(self.paths["lock"], blocking=False) as lock_fh:
                if lock_fh is None:
                    return {"ok": True, "already_running": True, "once": True,
                            "scans": self.scans}
                return self._run_loop(once=True)
        with fs.file_lock(self.paths["lock"], blocking=False) as lock_fh:
            if lock_fh is None:
                return {"ok": True, "already_running": True, "once": False}
            return self._run_loop(once=False)

    def _run_loop(self, *, once: bool) -> Dict[str, Any]:
        self.paths["root"].mkdir(parents=True, exist_ok=True)
        previous_handlers: Dict[int, Any] = {}
        if not once:
            try:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers[signum] = signal.getsignal(signum)
                    signal.signal(signum, self._signal)
            except ValueError:
                # Signal handlers can only be installed from the main thread.
                previous_handlers.clear()
        self._write_state(running=True)
        try:
            while not self.stop_requested:
                self._observe_host()
                try:
                    summary = scan_once(self.store_root, self.extra_dirs)
                except Exception as exc:
                    summary = {
                        "ok": False,
                        "scanned_at": fs.now_utc(),
                        "fleet_dirs": [],
                        "manifests": 0,
                        "candidates": [],
                        "ensured": [],
                        "skipped": [],
                        "errors": [{"error": f"{type(exc).__name__}: {exc}"}],
                    }
                self.scans += 1
                self.last_scan = summary
                self._write_state(running=True)
                if once:
                    break
                deadline = time.monotonic() + self.interval
                while not self.stop_requested and time.monotonic() < deadline:
                    time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
        finally:
            self._write_state(running=False)
            for signum, handler in previous_handlers.items():
                try:
                    signal.signal(signum, handler)
                except (ValueError, OSError):
                    pass
        return {
            "ok": True,
            "scans": self.scans,
            "last_scan": self.last_scan,
            "interval_seconds": self.interval,
            "host_resume_count": self.host_resume_count,
            "host_restart_count": self.host_restart_count,
            "state_path": str(self.paths["state"]),
        }


def run_daemon(
    store_root: Optional[Any] = None,
    extra_dirs: Sequence[Any] = (),
    *,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    once: bool = False,
) -> Dict[str, Any]:
    return FleetDaemon(store_root, extra_dirs, interval=interval).run(once=once)


# ---------------------------------------------------------------------------
# Service definitions (launchd LaunchAgent / systemd --user)
# ---------------------------------------------------------------------------

def _service_env(store_root: pathlib.Path) -> Dict[str, str]:
    env = {"AGENT_BATON_HOME": str(store_root)}
    if os.environ.get("PATH"):
        env["PATH"] = os.environ["PATH"]
    if os.environ.get("BATON_HC_BIN"):
        env["BATON_HC_BIN"] = os.environ["BATON_HC_BIN"]
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    return env


def _systemd_quote(value: str) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def service_unit(
    kind: str,
    *,
    store_root: Optional[Any] = None,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    python_executable: Optional[str] = None,
    cli_path: Optional[Any] = None,
) -> str:
    root = agent_baton_root(store_root)
    python = python_executable or sys.executable
    cli = str(cli_path or CLI_PATH)
    interval_text = str(max(0.05, float(interval)))
    argv = [python, "-B", cli, "fleet", "daemon", "--interval", interval_text]
    env = _service_env(root)
    log_path = root / "fleet-daemon.log"
    if kind == "launchd":
        doc = {
            "Label": SERVICE_LABEL,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            "ProcessType": "Background",
            "WorkingDirectory": str(root),
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": env,
        }
        return plistlib.dumps(doc, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")
    if kind == "systemd":
        exec_line = " ".join(shlex.quote(a) for a in argv)
        lines = [
            "[Unit]",
            "Description=Agent Baton fleet warm-round host daemon (optional)",
            "After=default.target",
            "",
            "[Service]",
            "Type=simple",
            f"ExecStart={exec_line}",
            "Restart=on-failure",
            "RestartSec=10",
            f"WorkingDirectory={_systemd_quote(str(root))}",
        ]
        for key, value in env.items():
            lines.append(f"Environment={_systemd_quote(f'{key}={value}')}")
        lines.extend([
            f"StandardOutput=append:{log_path}",
            f"StandardError=append:{log_path}",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ])
        return "\n".join(lines)
    raise ValueError(f"unsupported service kind: {kind!r} (expected launchd or systemd)")


def write_service_unit(
    kind: str,
    output: Any,
    *,
    store_root: Optional[Any] = None,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    force: bool = False,
    python_executable: Optional[str] = None,
    cli_path: Optional[Any] = None,
) -> pathlib.Path:
    target = pathlib.Path(output).expanduser()
    if target.exists() and not force:
        raise FileExistsError(f"service file already exists: {target} (pass --force to overwrite)")
    text = service_unit(
        kind, store_root=store_root, interval=interval,
        python_executable=python_executable, cli_path=cli_path,
    )
    fs.atomic_write_text(target, text, mode=0o600, create_parent=True)
    return target

"""Integration test harness for warm-round-v1 fleet runs using fleet_hc_double."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Iterable, List, Optional

ROOT = pathlib.Path(__file__).resolve().parents[1]
HC_DOUBLE = pathlib.Path(__file__).resolve().parent / "fleet_hc_double.py"
if str(ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(ROOT / "lib"))

import baton_core  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402


def _atomic_write(path: pathlib.Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def wait_until(predicate: Callable[[], Any], *, timeout: float = 8.0, interval: float = 0.03) -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except Exception:
            last = None
        if last:
            return last
        time.sleep(interval)
    return last


class FleetHarness:
    """Owns a temp workspace, fake hc state, and env overrides."""

    def __init__(self, *, prefix: str = "baton-fleet-it-") -> None:
        self._td = tempfile.TemporaryDirectory(prefix=prefix)
        self.root = pathlib.Path(self._td.name).resolve()
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.store_dir = self.root / "store"
        self.state_path = self.root / "hc_state.json"
        self.lock_path = self.root / "hc_state.json.lock"
        self.coord = "coord"
        self.env = {
            "BATON_HC_BIN": str(HC_DOUBLE),
            "FLEET_HC_DOUBLE_STATE": str(self.state_path),
            "FLEET_HC_DOUBLE_EVENTS_POLL": "0.02",
            "HC_TERMINAL_ID": self.coord,
            "BATON_HC_TEMPLATES_DIR": str(self.root / "templates"),
            "HOME": str(self.root / "home"),
            "BATON_TEST": "1",
            "BATON_FLEET_QUIET_SECONDS": "0.08",
            "BATON_FLEET_CLOSE_POLL_SECONDS": "0.01",
            "BATON_FLEET_STEWARD_POLL_SECONDS": "0.03",
            "BATON_FLEET_DELIVERY_UNKNOWN_GRACE_SECONDS": "0.2",
            "BATON_FLEET_BLOCKED_STABLE_SECONDS": "0.05",
            "BATON_FLEET_SCREEN_POLL_SECONDS": "0.02",
            "BATON_FLEET_HANDSHAKE_TIMEOUT": "3",
            "BATON_FLEET_TIER2_COALESCE_SECONDS": "0.05",
            "BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS": "0.05",
            "BATON_FLEET_CLOSE_GRACE_SECONDS": "0.15",
        }
        self.store = baton_core.Store(self.store_dir)
        self.manager = bf.FleetManager(self.store)
        self._saved_env: Dict[str, Optional[str]] = {}
        self._paths_to_stop: List[fs.RunPaths] = []
        self._active = False
        self._write_state(self._initial_state())

    # ---- lifecycle -----------------------------------------------------
    def start(self) -> "FleetHarness":
        if self._active:
            return self
        for k, v in self.env.items():
            self._saved_env[k] = os.environ.get(k)
            os.environ[k] = v
        self._active = True
        return self

    def close(self) -> None:
        for paths in self._paths_to_stop:
            try:
                bst.stop_supervisor(paths, timeout=2.0)
            except Exception:
                pass
        self._paths_to_stop.clear()
        if self._active:
            for k, v in self._saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            self._saved_env.clear()
            self._active = False
        self._td.cleanup()

    def __enter__(self) -> "FleetHarness":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def set_env(self, **kwargs: str) -> None:
        for k, v in kwargs.items():
            if self._active:
                self._saved_env.setdefault(k, os.environ.get(k))
                os.environ[k] = v
            else:
                self.env[k] = v

    # ---- fake hc state -------------------------------------------------
    def _initial_state(self) -> Dict[str, Any]:
        return {
            "seq": 0,
            "terminals": {
                self.coord: {
                    "address": self.coord, "name": self.coord, "state": "live",
                    "status": {"state": "idle"}, "reported": True, "turn": 0,
                    "foreground": {"argv": ["claude"], "cwd": str(self.project), "name": "claude", "pid": 999},
                    "labels": {}, "keep": True,
                }
            },
            "events": [],
            "calls": [],
            "send_log": [],
        }

    def _write_state(self, state: Dict[str, Any]) -> None:
        _atomic_write(self.state_path, state)

    def _locked_state(self):
        harness = self

        class _Ctx:
            def __enter__(self):
                self.fh = open(harness.lock_path, "a+")
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
                try:
                    self.state = json.loads(harness.state_path.read_text(encoding="utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    self.state = harness._initial_state()
                return self.state

            def __exit__(self, *exc):
                try:
                    _atomic_write(harness.state_path, self.state)
                finally:
                    try:
                        fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
                    finally:
                        self.fh.close()

        return _Ctx()

    def read_state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return self._initial_state()

    def update_state(self, fn: Callable[[Dict[str, Any]], Any]) -> Any:
        with self._locked_state() as state:
            return fn(state)

    def add_terminal(self, name: str, **fields: Any) -> Dict[str, Any]:
        with self._locked_state() as state:
            term = {
                "address": name, "name": name, "state": "live",
                "status": {"state": "idle"}, "reported": True, "turn": 0,
                "foreground": {"argv": ["claude"], "cwd": str(self.project), "name": "claude", "pid": 4242},
                "labels": {}, "keep": True,
            }
            term.update(fields)
            state.setdefault("terminals", {})[name] = term
            return term

    def set_terminal(self, name: str, **fields: Any) -> Dict[str, Any]:
        with self._locked_state() as state:
            term = state.setdefault("terminals", {}).setdefault(name, {"address": name, "name": name})
            for k, v in fields.items():
                if v is ...:
                    term.pop(k, None)
                else:
                    term[k] = v
            return term

    def drop_terminal(self, name: str) -> None:
        with self._locked_state() as state:
            (state.get("terminals") or {}).pop(name, None)

    def append_event(self, terminal: str, etype: str, data: Dict[str, Any]) -> int:
        with self._locked_state() as state:
            seq = int(state.get("seq") or 0) + 1
            state["seq"] = seq
            msg = {
                "jsonrpc": "2.0", "method": "event", "seq": seq,
                "params": {"seq": seq, "type": etype, "terminal": terminal, "data": data},
            }
            state.setdefault("events", []).append(msg)
            return seq

    def set_working(self, terminal: str, *, turn: Optional[int] = None, event: bool = True) -> int:
        with self._locked_state() as state:
            term = state["terminals"][terminal]
            term["status"] = {"state": "working"}
            if turn is not None:
                term["turn"] = int(turn)
            seq = 0
            if event:
                seq = int(state.get("seq") or 0) + 1
                state["seq"] = seq
                state.setdefault("events", []).append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "status", "terminal": terminal,
                               "data": {"status": {"state": "working"}, "reported": True, "status_ms": int(time.time() * 1000)}},
                })
            return seq

    def set_idle(self, terminal: str, *, turn: Optional[int] = None, event: bool = True,
                 status: Optional[Dict[str, Any]] = None) -> int:
        with self._locked_state() as state:
            term = state["terminals"][terminal]
            st = status or {"state": "idle"}
            term["status"] = st
            if turn is not None:
                term["turn"] = int(turn)
            seq = 0
            if event:
                seq = int(state.get("seq") or 0) + 1
                state["seq"] = seq
                state.setdefault("events", []).append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "status", "terminal": terminal,
                               "data": {"status": st, "reported": bool(term.get("reported", True)),
                                        "status_ms": int(time.time() * 1000)}},
                })
            return seq

    def finish_terminal(self, name: str, *, reason: str = "exited", exit_code: int = 0,
                        signal: Any = None, remove: bool = False, event: bool = True) -> int:
        with self._locked_state() as state:
            term = state.get("terminals", {}).get(name)
            seq = 0
            if event:
                seq = int(state.get("seq") or 0) + 1
                state["seq"] = seq
                state.setdefault("events", []).append({
                    "jsonrpc": "2.0", "method": "event", "seq": seq,
                    "params": {"seq": seq, "type": "finished", "terminal": name,
                               "data": {"reason": reason, "exit_code": exit_code, "signal": signal,
                                        "finished_ms": int(time.time() * 1000)}},
                })
            if term is not None:
                term["state"] = "finished"
                term["reason"] = reason
                term["exit_code"] = exit_code
                term["signal"] = signal
                term["finished_ms"] = int(time.time() * 1000)
                if remove:
                    term["removed"] = True
                    state["terminals"].pop(name, None)
            return seq

    def send_log(self) -> List[Dict[str, Any]]:
        return list(self.read_state().get("send_log") or [])

    def enables(self, project: Optional[pathlib.Path] = None) -> bf.FleetManager:
        return self.manager

    # ---- fleet helpers -------------------------------------------------
    def dispatch(self, *, worker_specs: Iterable[str] = ("w1:claude:ro:integration task",), goal: str = "integration task",
                 **kwargs: Any) -> Dict[str, Any]:
        kwargs.setdefault("bg", True)
        kwargs.setdefault("backend", "hc")
        manifest = self.manager.dispatch(self.project, goal=goal, worker_specs=list(worker_specs), **kwargs)
        self.track_run(manifest)
        return manifest

    def track_run(self, manifest: Dict[str, Any]) -> fs.RunPaths:
        is_git = bool(manifest.get("is_git"))
        paths = self.manager._run_paths(self.project, str(manifest["run_id"]), is_git)
        self._paths_to_stop.append(paths)
        return paths

    def paths_for(self, run_id: str) -> fs.RunPaths:
        return self.manager._run_paths(self.project, run_id, False)

    def manifest(self, run_id: Optional[str] = None) -> Dict[str, Any]:
        return self.manager.load_manifest(self.project, run_id, is_git=False)

    def wait_marker(self, predicate: Callable[[], Any], timeout: float = 8.0) -> Any:
        return wait_until(predicate, timeout=timeout)

    wait_until = wait_marker

    def read_json(self, path: pathlib.Path, default: Any = None) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return default

    def rounds(self, paths: fs.RunPaths) -> List[Dict[str, Any]]:
        return fs.SidecarStore(paths).list_rounds()

    def state(self, paths: fs.RunPaths) -> Dict[str, Any]:
        return fs.SidecarStore(paths).load_state()

    def queue(self, paths: fs.RunPaths) -> Dict[str, Any]:
        return fs.SidecarStore(paths).load_queue()

    def inbox(self, paths: fs.RunPaths) -> Dict[str, Any]:
        return fs.SidecarStore(paths).load_inbox()

    def settlement(self, paths: fs.RunPaths) -> Dict[str, Any]:
        return fs.SidecarStore(paths).load_settlement()


@contextlib.contextmanager
def harness(**kwargs: Any):
    h = FleetHarness(**kwargs)
    h.start()
    try:
        yield h
    finally:
        h.close()

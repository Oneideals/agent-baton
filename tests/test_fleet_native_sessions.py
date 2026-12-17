"""Offline regression tests for default native local Fleet sessions."""
from __future__ import annotations

import base64
import http.client
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shlex
import socket
import subprocess
import sys
import tempfile
import urllib.request
import webbrowser
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest import mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import baton_cast as bc  # noqa: E402
import baton_core  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_fleet_permissions as bfp  # noqa: E402


EXPECTED_NATIVE_COMMANDS: Dict[str, List[str]] = {
    "claude": ["claude", "--permission-mode", "bypassPermissions", "--settings", '{"sandbox":{"enabled":false}}'],
    "codex": ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"],
    "agy": ["agy", "--dangerously-skip-permissions"],
    "grok": ["grok", "--always-approve"],
    "pi": ["pi"],
    "omp": ["omp", "--auto-approve"],
}

EXPECTED_NATIVE_METADATA: Dict[str, str] = {
    "policy": "native",
    "source": "native-cli-config",
    "effective_mode": "full-requested",
    "capability_check": "native-config-not-runtime-verified",
    "mcp_source": "native-cli-config",
}

_SCRUB_TEST_ENV = (
    "HC_TERMINAL_ID",
    "TMUX_PANE",
    "TMUX",
    "TERM_PROGRAM",
    "BATON_FLEET_BACKEND",
    "BATON_FLEET_WORKER",
    "AGENT_CAST_ACTIVE",
    "BATON_HC_BIN",
    "BATON_HERDR_APP_BIN",
    "BATON_PTY_SOCK_DIR",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "PI_CODING_AGENT_DIR",
    "OMP_HOME",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_SSE_PORT",
    "CODEX_THREAD_ID",
    "CODEX_CI",
    "CODEX_SANDBOX",
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
)


@pytest.fixture(autouse=True)
def isolate_native_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Keep all tests strictly offline and isolated from host config, CLIs, terminals, MCP, and network."""
    home = tmp_path / "home"
    home.mkdir()
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg / "cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg / "state"))
    monkeypatch.setenv("AGENT_BATON_HOME", str(home / ".agent-baton"))
    monkeypatch.setenv("BATON_HC_TEMPLATES_DIR", str(home / ".config" / "herdr-core" / "templates"))
    monkeypatch.setenv("BATON_CAST_CONFIG", str(home / ".config" / "agent-baton" / "cast.json"))
    monkeypatch.setenv("BATON_SCENES_DIR", str(home / ".config" / "agent-baton" / "scenes"))
    monkeypatch.setenv("BATON_TEST", "1")
    monkeypatch.setenv("BATON_TMUX_BIN", "")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setenv("PATH", str(empty_bin))

    for key in _SCRUB_TEST_ENV:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(
        bf,
        "_open_macos_terminal_commands",
        mock.Mock(side_effect=AssertionError("offline tests must never open native terminals")),
    )
    monkeypatch.setattr(
        bf,
        "_hc_server_healthy",
        mock.Mock(side_effect=AssertionError("offline tests must never probe live hc servers")),
    )
    monkeypatch.setattr(
        socket,
        "create_connection",
        mock.Mock(side_effect=AssertionError("offline tests must never open network sockets")),
    )
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        mock.Mock(side_effect=AssertionError("offline tests must never perform HTTP requests")),
    )
    monkeypatch.setattr(
        http.client.HTTPConnection,
        "connect",
        mock.Mock(side_effect=AssertionError("offline tests must never open HTTP connections")),
    )
    monkeypatch.setattr(
        http.client.HTTPSConnection,
        "connect",
        mock.Mock(side_effect=AssertionError("offline tests must never open HTTPS connections")),
    )
    monkeypatch.setattr(
        webbrowser,
        "open",
        mock.Mock(side_effect=AssertionError("offline tests must never open browsers")),
    )

    orig_sock_connect = socket.socket.connect

    def _guarded_sock_connect(sock_self: socket.socket, address: Any) -> Any:
        if sock_self.family != getattr(socket, "AF_UNIX", None):
            raise AssertionError(f"offline tests must never connect non-UNIX sockets: {address!r}")
        return orig_sock_connect(sock_self, address)

    monkeypatch.setattr(socket.socket, "connect", _guarded_sock_connect)

    def _forbid_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected unmocked subprocess.run in offline test: {args!r}")

    def _forbid_popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected unmocked subprocess.Popen in offline test: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_run)
    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)
    return home


@pytest.fixture(scope="module")
def cli_mod() -> Any:
    """Load `bin/baton` as an in-process module without spawning a subprocess."""
    loader = importlib.machinery.SourceFileLoader("baton_cli_native_sessions_test", str(CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def short_sock_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> Iterator[pathlib.Path]:
    """Provide a socket directory short enough to stay under the macOS AF_UNIX path limit."""
    cand = tmp_path / "s"
    if len(str(cand / ("0" * 16 + ".sock")).encode("utf-8")) < 100:
        cand.mkdir(mode=0o700, exist_ok=True)
        monkeypatch.setenv("BATON_PTY_SOCK_DIR", str(cand))
        yield cand
        return
    with tempfile.TemporaryDirectory(prefix="bp-", dir="/tmp") as td:
        p = pathlib.Path(td).resolve()
        os.chmod(p, 0o700)
        monkeypatch.setenv("BATON_PTY_SOCK_DIR", str(p))
        yield p


def _write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_context(
    directory: pathlib.Path,
    *,
    parent_terminal: str = "t-parent",
    mcp_servers: Optional[Dict[str, Any]] = None,
    ctx_name: str = "parent_context.json",
) -> Tuple[pathlib.Path, Optional[pathlib.Path]]:
    mcp_path: Optional[pathlib.Path] = None
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "parent_terminal": parent_terminal,
        "permission_mode": "full",
        "shell_network": True,
    }
    if mcp_servers is not None:
        mcp_path = _write_json(directory / "mcp.json", {"mcpServers": mcp_servers})
        payload["mcp_config"] = str(mcp_path)
    ctx_path = _write_json(directory / ctx_name, payload)
    return ctx_path, mcp_path


def _make_git_marker_repo(path: pathlib.Path, name: str = "repo") -> pathlib.Path:
    repo = path / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(exist_ok=True)
    (repo / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    return repo


def _find_git_repo_root(start: pathlib.Path) -> Optional[pathlib.Path]:
    cur = start.resolve()
    while True:
        if (cur / ".git").exists():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _parse_git_invocation(cmd: Sequence[str], cwd: Optional[Any]) -> Tuple[pathlib.Path, List[str]]:
    target = pathlib.Path(cwd) if cwd else pathlib.Path.cwd()
    rest: List[str] = []
    idx = 1
    while idx < len(cmd):
        arg = cmd[idx]
        if arg == "-C" and idx + 1 < len(cmd):
            target = pathlib.Path(cmd[idx + 1])
            idx += 2
        elif arg == "-c" and idx + 1 < len(cmd):
            idx += 2
        elif arg == "--no-optional-locks":
            idx += 1
        else:
            rest = list(cmd[idx:])
            break
    return target, rest


def _simulate_git(cmd: Sequence[str], *, text_mode: bool, cwd: Optional[Any]) -> subprocess.CompletedProcess:
    target, rest = _parse_git_invocation(cmd, cwd)
    repo_root = _find_git_repo_root(target)
    empty: Any = "" if text_mode else b""
    sub = rest[0] if rest else ""
    if sub == "rev-parse":
        if repo_root is None:
            err: Any = "fatal: not a git repository\n" if text_mode else b"fatal: not a git repository\n"
            return subprocess.CompletedProcess(list(cmd), 128, stdout=empty, stderr=err)
        if "--show-toplevel" in rest:
            out = str(repo_root) + "\n"
        elif "--git-dir" in rest:
            out = ".git\n"
        else:
            out = ("deadbeef" * 5) + "\n"
        return subprocess.CompletedProcess(list(cmd), 0, stdout=out if text_mode else out.encode("utf-8"), stderr=empty)
    if repo_root is None:
        err = "fatal: not a git repository\n" if text_mode else b"fatal: not a git repository\n"
        return subprocess.CompletedProcess(list(cmd), 128, stdout=empty, stderr=err)
    if sub in ("symbolic-ref", "branch"):
        out = "main\n"
        return subprocess.CompletedProcess(list(cmd), 0, stdout=out if text_mode else out.encode("utf-8"), stderr=empty)
    if sub in ("status", "diff", "ls-files"):
        return subprocess.CompletedProcess(list(cmd), 0, stdout=empty, stderr=empty)
    raise AssertionError(f"unexpected git subcommand in offline test: {cmd!r}")


class _OfflineRuntimeSimulator:
    """In-memory simulation for git, hc, tmux, and pty side-effect boundaries."""

    def __init__(
        self,
        *,
        hc_bin: Optional[str] = None,
        tmux_bin: Optional[str] = None,
    ) -> None:
        self.hc_bin = hc_bin
        self.tmux_bin = tmux_bin
        self.git_calls: List[List[str]] = []
        self.hc_cmds: List[List[str]] = []
        self.hc_terms: Dict[str, Dict[str, Any]] = {}
        self.hc_sent: List[Tuple[str, str]] = []
        self._hc_seq = 0
        self.tmux_cmds: List[List[str]] = []
        self.tmux_buffers: Dict[str, str] = {}
        self.tmux_panes: Dict[str, Dict[str, Any]] = {}
        self.tmux_delivered: List[Tuple[str, str]] = []
        self._tmux_seq = 0
        self.pty_spawned: List[Dict[str, Any]] = []
        self.pty_writes: Dict[str, bytearray] = {}
        self.pty_ops: List[Tuple[str, Dict[str, Any]]] = []
        self.pty_alive: Dict[str, bool] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "_OfflineRuntimeSimulator":
        sim = self

        def _fake_run(cmd: Sequence[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
            cmd_list = [str(c) for c in cmd]
            text_mode = bool(kwargs.get("text") or kwargs.get("encoding") or kwargs.get("errors"))
            exe = cmd_list[0] if cmd_list else ""
            if exe == "git":
                sim.git_calls.append(cmd_list)
                return _simulate_git(cmd_list, text_mode=text_mode, cwd=kwargs.get("cwd"))
            if sim.hc_bin and exe == sim.hc_bin:
                return sim._handle_hc(cmd_list[1:], text_mode=text_mode)
            if sim.tmux_bin and exe == sim.tmux_bin:
                return sim._handle_tmux(cmd_list[1:], input_text=kwargs.get("input"), text_mode=text_mode)
            raise AssertionError(f"forbidden offline subprocess.run command: {cmd_list!r}")

        def _fake_popen(cmd: Sequence[str], *args: Any, **kwargs: Any) -> Any:
            cmd_list = [str(c) for c in cmd]
            if len(cmd_list) >= 3 and cmd_list[1] == str(pathlib.Path(bf.__file__).resolve()) and cmd_list[2] == "--pty-holder":
                spec_path = pathlib.Path(cmd_list[3])
                spec = json.loads(spec_path.read_text(encoding="utf-8"))
                idx = len(sim.pty_spawned) + 1
                sock_s = str(spec["sock_path"])
                state_p = pathlib.Path(spec["state_path"])
                log_p = pathlib.Path(spec["log_path"])
                state_p.parent.mkdir(parents=True, exist_ok=True)
                log_p.parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(sock_s).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(sock_s).write_text("", encoding="utf-8")
                state_p.write_text(
                    json.dumps({"alive": True, "pid": 81000 + idx, "holder_pid": 91000 + idx, "exit_code": None}) + "\n",
                    encoding="utf-8",
                )
                log_p.write_bytes(b"\x1b]7501;state=idle\x1b\\\n\xe2\x9d\xaf ")
                sim.pty_alive[sock_s] = True
                sim.pty_writes[sock_s] = bytearray()
                sim.pty_spawned.append({"spec_path": str(spec_path), "spec": spec, "cwd": kwargs.get("cwd")})
                proc = mock.MagicMock(pid=91000 + idx)
                proc.poll.return_value = None
                proc.wait.return_value = 0
                return proc
            raise AssertionError(f"forbidden offline subprocess.Popen command: {cmd_list!r}")

        def _fake_sock_call(sock_path: str, payload: Dict[str, Any], *, timeout: float = 4.0) -> Optional[Dict[str, Any]]:
            sim.pty_ops.append((str(sock_path), dict(payload)))
            op = payload.get("op")
            if op == "status":
                alive = sim.pty_alive.get(str(sock_path), False)
                return {
                    "alive": alive,
                    "pid": 81001,
                    "holder_pid": 91001,
                    "exit_code": None if alive else 0,
                    "screen": "\n❯ ",
                }
            if op == "screen":
                return {"screen": "\n❯ "}
            if op == "write":
                raw = base64.b64decode(payload.get("data_b64") or "", validate=True)
                sim.pty_writes.setdefault(str(sock_path), bytearray()).extend(raw)
                return {"ok": True}
            if op == "shutdown":
                sim.pty_alive[str(sock_path)] = False
                return {"ok": True}
            return {"ok": False}

        monkeypatch.setattr(subprocess, "run", _fake_run)
        monkeypatch.setattr(subprocess, "Popen", _fake_popen)
        monkeypatch.setattr(bf.PtyBackend, "_sock_call", staticmethod(_fake_sock_call))
        monkeypatch.setattr(bf.time, "sleep", lambda _secs: None)
        return self

    def _handle_hc(self, raw_args: List[str], *, text_mode: bool) -> subprocess.CompletedProcess:
        args = [a for a in raw_args if a != "--json"]
        self.hc_cmds.append(args)
        sub = args[0] if args else ""
        if sub == "run":
            name = "unnamed"
            cwd = ""
            parent = ""
            labels: Dict[str, str] = {}
            idx = 1
            rest: List[str] = []
            while idx < len(args):
                tok = args[idx]
                if tok == "--name":
                    name = args[idx + 1]
                    idx += 2
                elif tok == "--cwd":
                    cwd = args[idx + 1]
                    idx += 2
                elif tok == "--parent":
                    parent = args[idx + 1]
                    idx += 2
                elif tok == "--label":
                    k, _, v = args[idx + 1].partition("=")
                    labels[k] = v
                    idx += 2
                elif tok == "--on":
                    labels["_machine"] = args[idx + 1]
                    idx += 2
                elif tok in ("--bg", "--keep", "--no-notify", "--rm", "--outlive-parent"):
                    idx += 1
                else:
                    rest = args[idx:]
                    break
            self._hc_seq += 1
            addr = f"t-{self._hc_seq}"
            self.hc_terms[addr] = {
                "address": addr,
                "name": name,
                "cwd": cwd,
                "parent": parent,
                "labels": labels,
                "argv": rest,
                "state": "live",
                "status": {"state": "idle"},
                "turn": 0,
                "screen": "\n❯ ",
            }
            out = json.dumps(self.hc_terms[addr])
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "get":
            target = args[1]
            term = self.hc_terms.get(target)
            if term is None:
                # Confirmed absence is distinct from transport failure.
                out = json.dumps({"state": "missing"})
                return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
            out = json.dumps(term)
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "read":
            target = args[-1]
            scr = self.hc_terms.get(target, {}).get("screen", "")
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout=scr if text_mode else scr.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "keys":
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout='{"ok":true}' if text_mode else b'{"ok":true}', stderr="" if text_mode else b"")
        if sub == "send":
            target, msg = args[-2], args[-1]
            self.hc_sent.append((target, msg))
            if target in self.hc_terms:
                self.hc_terms[target]["turn"] = int(self.hc_terms[target]["turn"]) + 1
                self.hc_terms[target]["status"] = {"state": "done"}
            out = json.dumps({"ok": True, "terminal": target})
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "kill":
            target = args[1]
            if target in self.hc_terms:
                self.hc_terms[target]["state"] = "exited"
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout='{"ok":true}' if text_mode else b'{"ok":true}', stderr="" if text_mode else b"")
        if sub == "rm":
            target = args[1]
            self.hc_terms.pop(target, None)
            return subprocess.CompletedProcess([self.hc_bin or "hc", *raw_args], 0, stdout='{"ok":true}' if text_mode else b'{"ok":true}', stderr="" if text_mode else b"")
        raise AssertionError(f"unexpected hc command: {raw_args!r}")

    def _handle_tmux(
        self,
        raw_args: List[str],
        *,
        input_text: Optional[str],
        text_mode: bool,
    ) -> subprocess.CompletedProcess:
        args = list(raw_args)
        if len(args) >= 2 and args[0] == "-L":
            args = args[2:]
        self.tmux_cmds.append(args)
        sub = args[0] if args else ""
        if sub == "new-session":
            sess = args[args.index("-s") + 1]
            self._tmux_seq += 1
            pane_id = f"%{self._tmux_seq}"
            self.tmux_panes[pane_id] = {"session": sess, "dead": False, "pasted": ""}
            out = f"{sess}|{pane_id}\n"
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "set-option":
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub == "pipe-pane":
            pipe_cmd = args[-1]
            parts = shlex.split(pipe_cmd)
            log_path = pathlib.Path(parts[-1])
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_bytes(b"\x1b]7501;state=idle\x1b\\\n\xe2\x9d\xaf ")
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub == "respawn-pane":
            pane_id = args[args.index("-t") + 1]
            c_idx = args.index("-c")
            if pane_id in self.tmux_panes:
                self.tmux_panes[pane_id]["respawn_argv"] = args[c_idx + 2:]
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub == "display-message":
            pane_id = args[args.index("-t") + 1]
            pane = self.tmux_panes.get(pane_id)
            if pane is None:
                return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 1, stdout="" if text_mode else b"", stderr="missing" if text_mode else b"missing")
            out = f"{pane_id}|" + ("1|0\n" if pane["dead"] else "0|\n")
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "capture-pane":
            out = "\n❯ \n"
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout=out if text_mode else out.encode("utf-8"), stderr="" if text_mode else b"")
        if sub == "load-buffer":
            buf_name = args[args.index("-b") + 1]
            self.tmux_buffers[buf_name] = input_text or ""
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub == "paste-buffer":
            buf_name = args[args.index("-b") + 1]
            pane_id = args[args.index("-t") + 1]
            if pane_id in self.tmux_panes:
                self.tmux_panes[pane_id]["pasted"] = self.tmux_buffers.pop(buf_name, "")
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub == "send-keys":
            pane_id = args[args.index("-t") + 1]
            if "Enter" in args and pane_id in self.tmux_panes:
                self.tmux_delivered.append((pane_id, self.tmux_panes[pane_id].get("pasted", "")))
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        if sub in ("kill-session", "kill-pane"):
            target = args[args.index("-t") + 1]
            for pid, pane in self.tmux_panes.items():
                if pid == target or pane["session"] == target:
                    pane["dead"] = True
            return subprocess.CompletedProcess([self.tmux_bin or "tmux", *raw_args], 0, stdout="" if text_mode else b"", stderr="" if text_mode else b"")
        raise AssertionError(f"unexpected tmux command: {raw_args!r}")


# ---------------------------------------------------------------------------
# 1. Native command resolution, policy defaults, trust & config boundaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent,expected", sorted(EXPECTED_NATIVE_COMMANDS.items()))
def test_native_commands_and_ro_rw_invariance_for_all_six_clis(
    tmp_path: pathlib.Path, agent: str, expected: List[str]
) -> None:
    wdir = tmp_path / "workers"
    wdir.mkdir()

    assert set(EXPECTED_NATIVE_COMMANDS) == set(bf.SUPPORTED_AGENTS) == set(bfp.NATIVE_COMMANDS)
    assert bfp.native_command(agent) == expected

    # Omitting permission_policy defaults to "native", independent of ro/rw and sandbox args.
    ro_default = bf.resolve_agent_command(
        agent, "ro", writable_dirs=(wdir,), codex_profile_token="abcd1234"
    )
    rw_default = bf.resolve_agent_command(
        agent, "rw", writable_dirs=(wdir,), codex_profile_token="abcd1234"
    )
    ro_explicit = bf.resolve_agent_command(
        agent, "ro", writable_dirs=(wdir,), codex_profile_token="abcd1234", permission_policy="native"
    )
    rw_explicit = bf.resolve_agent_command(
        agent, "rw", writable_dirs=(wdir,), codex_profile_token="abcd1234", permission_policy="native"
    )

    assert ro_default == expected
    assert rw_default == expected
    assert ro_explicit == expected
    assert rw_explicit == expected
    assert ro_default is not rw_default
    assert ro_explicit is not rw_explicit


def test_native_commands_preserve_config_and_do_not_bypass_hook_trust() -> None:
    forbidden_global_flags = {
        "--dangerously-bypass-hook-trust",
        "--mcp-config",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--plugin-dir",
        "--setting-sources",
        "--bare",
        "--add-dir",
        "--allowedTools",
        "--disallowedTools",
        "--search",
        "-c",
        "-s",
    }

    for agent in bf.SUPPORTED_AGENTS:
        for mode in ("ro", "rw"):
            argv = bf.resolve_agent_command(agent, mode, permission_policy="native")
            for bad in forbidden_global_flags:
                assert bad not in argv, f"native {agent}:{mode} unexpectedly included {bad}: {argv!r}"
            assert not any(a.startswith("--add-dir=") for a in argv)
            if agent == "claude":
                idx = argv.index("--settings")
                assert json.loads(argv[idx + 1]) == {"sandbox": {"enabled": False}}
            else:
                assert "--settings" not in argv

    # Contrast: restricted RW codex DOES pass --dangerously-bypass-hook-trust, proving test discrimination.
    restricted_codex_rw = bf.resolve_agent_command("codex", "rw", permission_policy="restricted")
    assert "--dangerously-bypass-hook-trust" in restricted_codex_rw

    # Host user config directory variables are never stripped by ENV_SCRUB_KEYS.
    for kept_env in ("HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "OMP_HOME"):
        assert kept_env not in bf.ENV_SCRUB_KEYS


def test_native_permission_metadata_and_parent_context_independence(tmp_path: pathlib.Path) -> None:
    assert bfp.load_parent_context("native", None, parent_terminal="", remote=False) is None
    assert bfp.load_parent_context("native", "", parent_terminal="   ", remote=False) is None

    assert bfp.public_permission_record("native", None) == EXPECTED_NATIVE_METADATA
    # Even if an arbitrary context dict were supplied, native metadata never treats it as parent-inherited.
    assert bfp.public_permission_record("native", {"mcp_servers": {"x": {}}, "required_capabilities": ["shell-network"]}) == EXPECTED_NATIVE_METADATA

    orig = ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"]
    pub = bfp.public_launch_command(orig, inherited=False)
    assert pub == orig
    assert pub is not orig
    pub.append("--mutated")
    assert "--mutated" not in orig

    with pytest.raises(ValueError, match="no silent downgrade"):
        bfp.native_command("unknown-cli")
    with pytest.raises(ValueError, match="unsupported fleet agent"):
        bf.resolve_agent_command("unknown-cli", "ro", permission_policy="native")
    for bad_mode in ("full", "read", ""):
        with pytest.raises(ValueError, match="invalid worker mode"):
            bf.resolve_agent_command("codex", bad_mode, permission_policy="native")
    with pytest.raises(ValueError, match="invalid permission policy"):
        bf.resolve_agent_command("codex", "ro", permission_policy="auto")


# ---------------------------------------------------------------------------
# 2. Aliases, mutable-list isolation, and multi-worker local dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "alias,canonical",
    [
        ("claude-code", "claude"),
        ("cc", "claude"),
        (" CC ", "claude"),
        ("antigravity", "agy"),
        ("gemini", "agy"),
        (" Gemini ", "agy"),
        ("oh-my-pi", "omp"),
        ("OH-MY-PI", "omp"),
    ],
)
def test_aliases_resolve_to_fresh_non_shared_native_command_lists(alias: str, canonical: str) -> None:
    expected = EXPECTED_NATIVE_COMMANDS[canonical]

    ro_cmd = bf.resolve_agent_command(alias, "ro")
    rw_cmd = bf.resolve_agent_command(alias, "rw")
    direct_cmd = bfp.native_command(canonical)

    assert ro_cmd == expected
    assert rw_cmd == expected
    assert direct_cmd == expected
    assert ro_cmd is not rw_cmd
    assert ro_cmd is not direct_cmd
    assert ro_cmd is not bfp.NATIVE_COMMANDS[canonical]

    ro_cmd.append("--poison-ro")
    rw_cmd.insert(0, "poison-rw")
    direct_cmd.clear()

    assert bfp.NATIVE_COMMANDS[canonical] == expected
    assert bf.resolve_agent_command(alias, "ro") == expected
    assert bf.resolve_agent_command(alias, "rw") == expected
    assert bfp.native_command(canonical) == expected


def test_multi_worker_native_dispatch_ro_rw_and_alias_isolation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    short_sock_dir: pathlib.Path,
) -> None:
    repo = _make_git_marker_repo(tmp_path)
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator().install(monkeypatch)

    sandbox_calls: List[Tuple[pathlib.Path, str]] = []

    def _fake_sandbox(project: pathlib.Path, sandbox_dir: pathlib.Path, isolation: str) -> Tuple[str, str]:
        sandbox_calls.append((sandbox_dir, isolation))
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        return "cow", "0123456789abcdef0123456789abcdef01234567"

    monkeypatch.setattr(fm, "_create_rw_sandbox", _fake_sandbox)

    received_cmd_argvs: List[Sequence[str]] = []
    orig_pty_spawn = bf.PtyBackend.spawn_worker

    def _spy_pty_spawn(self_b: bf.PtyBackend, **kwargs: Any) -> Dict[str, Any]:
        received_cmd_argvs.append(kwargs["cmd_argv"])
        return orig_pty_spawn(self_b, **kwargs)

    monkeypatch.setattr(bf.PtyBackend, "spawn_worker", _spy_pty_spawn)

    specs = [
        "cx_ro:codex:ro:Inspect module",
        "cx_rw:codex:rw:Patch module",
        "cl_ro:claude:ro:Review module",
        "cl_rw:cc:rw:Fix bug",
        "ag_ro:agy:ro:Check design",
        "ag_rw:gemini:rw:Implement helper",
        "gk_ro:grok:ro:Audit flags",
        "pi_rw:pi:rw:Refactor tests",
        "om_ro:omp:ro:Summarize docs",
        "om_alias:oh-my-pi:ro:Compare docs",
    ]
    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("native must not probe codex")):
        manifest = fm.dispatch(
            repo,
            goal="Verify all 6 CLIs, aliases, and ro/rw isolation in native mode",
            worker_specs=specs,
            backend="pty",
            bg=True,
        )

    assert manifest["backend"] == "pty"
    assert manifest["codex_ro_profile"] is None
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA
    assert len(manifest["workers"]) == len(specs)

    # Every worker has distinct command list and distinct permissions dict objects.
    launch_ids = [id(w["launch_command"]) for w in manifest["workers"]]
    perm_ids = [id(w["permissions"]) for w in manifest["workers"]]
    assert len(set(launch_ids)) == len(specs)
    assert len(set(perm_ids)) == len(specs)
    assert id(manifest["permissions"]) not in perm_ids

    by_name = {w["name"]: w for w in manifest["workers"]}
    assert by_name["cx_ro"]["launch_command"] == by_name["cx_rw"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["codex"]
    assert by_name["cl_ro"]["launch_command"] == by_name["cl_rw"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["claude"]
    assert by_name["ag_ro"]["launch_command"] == by_name["ag_rw"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["agy"]
    assert by_name["gk_ro"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["grok"]
    assert by_name["pi_rw"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["pi"]
    assert by_name["om_ro"]["launch_command"] == by_name["om_alias"]["launch_command"] == EXPECTED_NATIVE_COMMANDS["omp"]

    # RW workers still receive isolated git sandboxes while RO workers stay on repo root.
    assert len(sandbox_calls) == 4
    for w in manifest["workers"]:
        assert w["report_writable"] is True
        assert w["permissions"] == EXPECTED_NATIVE_METADATA
        if w["mode"] == "rw":
            assert w["sandbox"] is not None
            assert w["cwd"] == w["sandbox"]
            assert w["isolation"] == "cow"
        else:
            assert w["sandbox"] is None
            assert pathlib.Path(w["cwd"]).resolve() == repo.resolve()
            assert w["isolation"] == "shared-ro"

    # Mutating one worker's launch_command or permissions does not affect siblings or NATIVE_COMMANDS.
    manifest["workers"][0]["launch_command"].append("--mutated")
    manifest["workers"][0]["permissions"]["policy"] = "corrupted"
    assert manifest["workers"][1]["launch_command"] == EXPECTED_NATIVE_COMMANDS["codex"]
    assert manifest["workers"][1]["permissions"] == EXPECTED_NATIVE_METADATA
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA
    assert bfp.NATIVE_COMMANDS["codex"] == EXPECTED_NATIVE_COMMANDS["codex"]

    assert len(sim.pty_spawned) == len(specs)
    assert len(received_cmd_argvs) == len(specs)
    assert len({id(argv) for argv in received_cmd_argvs}) == len(specs)
    for w, argv in zip(manifest["workers"], received_cmd_argvs):
        assert id(argv) != id(bfp.NATIVE_COMMANDS[w["agent"]])
        assert id(argv) != id(w["launch_command"])

    cleaned = fm.clean(repo, manifest["run_id"])
    assert len(cleaned["cleaned_terminals"]) == len(specs)


# ---------------------------------------------------------------------------
# 3. Fully offline pty / hc / tmux simulations (no context, terminal, or git)
# ---------------------------------------------------------------------------


def test_offline_pty_auto_backend_native_non_git_ro_no_terminal_no_probe(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    short_sock_dir: pathlib.Path,
    isolate_native_env: pathlib.Path,
) -> None:
    plain = tmp_path / "plain_notes"
    plain.mkdir()
    (plain / "notes.txt").write_text("native pty notes\n", encoding="utf-8")

    # Sentinel CLI configs inside isolated HOME must remain untouched and never copied/exported.
    claude_cfg = isolate_native_env / ".claude.json"
    claude_cfg_body = json.dumps({"mcpServers": {"sentinel_claude_mcp": {"command": "echo"}}})
    claude_cfg.write_text(claude_cfg_body, encoding="utf-8")
    codex_cfg = isolate_native_env / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg_body = '[mcp_servers.sentinel_codex_mcp]\ncommand = "echo"\n'
    codex_cfg.write_text(codex_cfg_body, encoding="utf-8")

    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator().install(monkeypatch)
    # Auto selection may ask whether HC is healthy; simulate unavailable without
    # allowing the real health probe to touch the user's running HC server.
    monkeypatch.setattr(bf, "_hc_server_healthy", lambda: False)

    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("native must not probe codex")):
        manifest = fm.dispatch(
            plain,
            goal="Offline pty auto-backend native check",
            worker_specs=[
                "cx:codex:ro:Inspect notes.txt",
                "cc:claude:ro:Check latest status",
            ],
            # Deliberately omit backend, permission_policy, parent_context, bg, and terminal env.
        )

    assert manifest["backend"] == "pty"
    assert manifest["is_git"] is False
    assert not manifest["visible"] and manifest["display_mode"] == "background"
    assert manifest["parent_terminal"] == "local"
    assert manifest["codex_ro_profile"] is None
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA
    assert not (plain / ".agent-baton").exists()

    brief_path = pathlib.Path(manifest["brief_path"])
    assert brief_path.is_file()
    assert brief_path.is_relative_to(store.root / "non-git-fleets")
    saved_manifest = json.loads((brief_path.parent / "manifest.json").read_text(encoding="utf-8"))
    assert saved_manifest["permissions"] == EXPECTED_NATIVE_METADATA
    assert "sentinel_claude_mcp" not in json.dumps(saved_manifest)
    assert "sentinel_codex_mcp" not in json.dumps(saved_manifest)
    assert claude_cfg.read_text(encoding="utf-8") == claude_cfg_body
    assert codex_cfg.read_text(encoding="utf-8") == codex_cfg_body

    spec_by_cmd = [item["spec"] for item in sim.pty_spawned]
    assert [s["cmd_argv"] for s in spec_by_cmd] == [
        EXPECTED_NATIVE_COMMANDS["codex"],
        EXPECTED_NATIVE_COMMANDS["claude"],
    ]
    for s in spec_by_cmd:
        assert s["extra_env"]["BATON_FLEET_WORKER"].startswith(f"{manifest['run_id']}:")
        assert pathlib.Path(s["cwd"]).resolve() == plain.resolve()

    for w in manifest["workers"]:
        assert w["first_message"] == {"sent": True}
        assert w["report_writable"] is True
        assert w["permissions"] == EXPECTED_NATIVE_METADATA
        delivered = sim.pty_writes[w["sock_path"]].decode("utf-8")
        assert delivered.endswith("\r")
        assert "Native Session Contract:" in delivered
        assert "Baton does not add a read-only shell sandbox or disable shell networking." in delivered
        assert "READ-ONLY MODE:" in delivered
        assert "`hc send" not in delivered
        assert w["done_path"] in delivered
        assert '"status": "done"' in delivered
        assert "The Codex read-only shell network is disabled" not in delivered
        assert pathlib.Path(w["sock_path"]).is_file()

    collected = fm.collect(plain, manifest["run_id"])
    assert collected["ro_workspace_clean"] is True

    cleaned = fm.clean(plain, manifest["run_id"])
    assert cleaned["backend"] == "pty"
    assert len(cleaned["cleaned_terminals"]) == 2
    assert any(op[1].get("op") == "shutdown" for op in sim.pty_ops)
    for w in manifest["workers"]:
        assert not pathlib.Path(w["sock_path"]).exists()


@pytest.mark.parametrize("caller_tid", [None, "t-caller-99"])
def test_offline_hc_native_dispatch_without_or_with_caller_terminal(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_tid: Optional[str],
) -> None:
    plain = tmp_path / "plain_hc"
    plain.mkdir()
    (plain / "doc.md").write_text("# Doc\n", encoding="utf-8")
    fake_hc = tmp_path / "fake-hc"
    fake_hc.write_text("", encoding="utf-8")
    monkeypatch.setenv("BATON_HC_BIN", str(fake_hc))
    if caller_tid:
        monkeypatch.setenv("HC_TERMINAL_ID", caller_tid)
    else:
        monkeypatch.delenv("HC_TERMINAL_ID", raising=False)

    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator(hc_bin=str(fake_hc)).install(monkeypatch)

    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("native must not probe codex")):
        manifest = fm.dispatch(
            plain,
            goal="Offline hc native check",
            worker_specs=[
                "cx:codex:ro:Query live documentation",
                "gk:grok:ro:Review doc.md",
                "piw:pi:ro:Inspect doc.md",
            ],
            backend="hc",
            bg=True,
        )

    assert manifest["backend"] == "hc"
    assert manifest["is_git"] is False
    assert manifest["codex_ro_profile"] is None
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA
    assert manifest["owned_coordinator"] is (caller_tid is None)
    if caller_tid:
        assert manifest["parent_terminal"] == caller_tid
    else:
        assert manifest["parent_terminal"] == "t-1"

    # Templates written only into isolated tmp_path BATON_HC_TEMPLATES_DIR.
    assert (pathlib.Path(os.environ["BATON_HC_TEMPLATES_DIR"]) / "fleet-codex.md").is_file()

    worker_runs = [c for c in sim.hc_cmds if c and c[0] == "run" and "--label" in c]
    assert len(worker_runs) == 3
    expected_argvs = [
        EXPECTED_NATIVE_COMMANDS["codex"],
        EXPECTED_NATIVE_COMMANDS["grok"],
        EXPECTED_NATIVE_COMMANDS["pi"],
    ]
    for run_args, exp_argv in zip(worker_runs, expected_argvs):
        assert "--template" not in run_args
        assert "-u" in run_args
        # Must scrub recursion/host markers without unsetting or overriding user HOME/config env vars.
        protected_env = ("HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "OMP_HOME")
        assert not any(tok.startswith(f"{var}=") for tok in run_args for var in protected_env)
        for idx, tok in enumerate(run_args):
            if tok == "-u":
                assert run_args[idx + 1] not in protected_env
        marker_idx = next(i for i, tok in enumerate(run_args) if tok.startswith("BATON_FLEET_WORKER="))
        assert run_args[marker_idx + 1:] == exp_argv

    assert len(sim.hc_sent) == 3
    for _target, msg in sim.hc_sent:
        assert "Native Session Contract:" in msg
        assert "do NOT invoke hc send from the worker" in msg
        assert "`hc send" not in msg
        assert "The Codex read-only shell network is disabled" not in msg

    cleaned = fm.clean(plain, manifest["run_id"])
    assert cleaned["backend"] == "hc"
    assert not cleaned["cleanup_errors"], cleaned
    kill_targets = [c[1] for c in sim.hc_cmds if c and c[0] == "kill"]
    if caller_tid is None:
        assert manifest["parent_terminal"] in kill_targets
    else:
        assert caller_tid not in kill_targets


def test_offline_tmux_native_dispatch_without_tmux_pane(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain_tmux"
    plain.mkdir()
    fake_tmux = tmp_path / "fake-tmux"
    fake_tmux.write_text("", encoding="utf-8")
    monkeypatch.setenv("BATON_TMUX_BIN", str(fake_tmux))

    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator(tmux_bin=str(fake_tmux)).install(monkeypatch)

    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("native must not probe codex")):
        manifest = fm.dispatch(
            plain,
            goal="Offline tmux native check",
            worker_specs=[
                "ag:agy:ro:Inspect directory",
                "om:omp:ro:Summarize notes",
            ],
            backend="tmux",
            # No bg=True and no TMUX_PANE: tests default non-bg tmux path too.
        )

    assert manifest["backend"] == "tmux"
    assert manifest["is_git"] is False
    assert not manifest["visible"] and manifest["display_mode"] == "background"
    assert manifest["parent_terminal"] == "local"
    assert manifest["codex_ro_profile"] is None
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA

    respawns = [c for c in sim.tmux_cmds if c and c[0] == "respawn-pane"]
    assert len(respawns) == 2
    expected = [EXPECTED_NATIVE_COMMANDS["agy"], EXPECTED_NATIVE_COMMANDS["omp"]]
    for respawn_args, exp_argv in zip(respawns, expected):
        marker_idx = next(i for i, tok in enumerate(respawn_args) if tok.startswith(f"{manifest['run_id']}:"))
        assert respawn_args[marker_idx + 1:] == exp_argv
        shell_start = next(i for i, tok in enumerate(respawn_args) if tok == "/bin/sh")
        shell_snippet = respawn_args[shell_start + 2]
        assert "unset " in shell_snippet
        unset_vars = shell_snippet.split("unset ", 1)[1].split(";", 1)[0].split()
        for protected_var in ("HOME", "XDG_CONFIG_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "OMP_HOME"):
            assert protected_var not in unset_vars
            assert f"export {protected_var}=" not in shell_snippet

    assert len(sim.tmux_delivered) == 2
    for _pane_id, msg in sim.tmux_delivered:
        assert "Native Session Contract:" in msg
        assert "READ-ONLY MODE:" in msg
        assert "`hc send" not in msg
        assert ".done.json" in msg
        assert '"status": "done"' in msg

    cleaned = fm.clean(plain, manifest["run_id"])
    assert cleaned["backend"] == "tmux"
    assert any(c[0] == "kill-session" for c in sim.tmux_cmds)


# ---------------------------------------------------------------------------
# 4. Native prompt contracts: ro preservation, scenes, no hc send, no codex net lie
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent", list(EXPECTED_NATIVE_COMMANDS))
@pytest.mark.parametrize("backend_name", ["hc", "tmux", "pty"])
@pytest.mark.parametrize("task_type", ["lookup", "research", "review", "implement", "plan", "general"])
def test_native_ro_prompt_contracts_across_clis_backends_and_task_types(
    tmp_path: pathlib.Path,
    agent: str,
    backend_name: str,
    task_type: str,
) -> None:
    brief = tmp_path / "brief.md"
    report = tmp_path / "workers" / "w1.md"
    done = tmp_path / "workers" / "w1.done.json"

    prompt = bf.FleetManager._build_worker_prompt(
        run_id="fl-nat-1",
        worker={
            "name": "w1",
            "agent": agent,
            "mode": "ro",
            "task": f"Handle {task_type} task",
            "task_type": task_type,
            "permission_policy": "native",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="t99",
        working_dir=tmp_path,
        backend_name=backend_name,
        report_writable=True,
    )

    assert "Native Session Contract:" in prompt
    assert "Baton does not add a read-only shell sandbox or disable shell networking." in prompt
    assert "READ-ONLY is a no-workspace-edits assignment, not an OS-enforced sandbox" in prompt
    assert "Never bypass a denial or trust prompt." in prompt
    assert "READ-ONLY MODE: Do NOT create, edit, or delete any workspace/repository files" in prompt

    if task_type == "implement":
        assert "READ-ONLY active: do NOT edit workspace files or claim edits were applied" in prompt

    assert "`hc send" not in prompt
    assert "hc send t99" not in prompt
    if backend_name == "hc":
        assert "do NOT invoke hc send from the worker" in prompt
        assert str(done) not in prompt
    else:
        assert str(done) in prompt
        assert '"status": "done"' in prompt

    assert "The Codex read-only shell network is disabled" not in prompt
    assert "shell network is disabled" not in prompt
    assert "do not try curl/wget" not in prompt
    assert "No public-page reader was granted" not in prompt
    assert "Web Capability Contract" not in prompt
    assert "cannot write files" not in prompt
    assert "Inherited Permission Contract:" not in prompt


def test_restricted_prompt_contrast_emits_hc_send_done_and_codex_network_disabled(
    tmp_path: pathlib.Path,
) -> None:
    brief = tmp_path / "brief.md"
    report = tmp_path / "workers" / "w1.md"
    done = tmp_path / "workers" / "w1.done.json"

    hc_restricted = bf.FleetManager._build_worker_prompt(
        run_id="fl-res-1",
        worker={
            "name": "w1",
            "agent": "codex",
            "mode": "ro",
            "task": "Lookup price",
            "task_type": "lookup",
            "permission_policy": "restricted",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="t99",
        working_dir=tmp_path,
        backend_name="hc",
        report_writable=False,
    )
    assert "Native Session Contract:" not in hc_restricted
    assert "The Codex read-only shell network is disabled" in hc_restricted
    assert "`hc send t99" in hc_restricted
    assert "cannot write files" in hc_restricted

    pty_restricted = bf.FleetManager._build_worker_prompt(
        run_id="fl-res-2",
        worker={
            "name": "w1",
            "agent": "codex",
            "mode": "ro",
            "task": "Lookup price",
            "task_type": "lookup",
            "permission_policy": "restricted",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="local",
        working_dir=tmp_path,
        backend_name="pty",
        report_writable=True,
    )
    assert str(done) in pty_restricted
    assert '"status": "done"' in pty_restricted


def test_native_prompts_and_dispatch_preserve_scene_restrictions(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    short_sock_dir: pathlib.Path,
) -> None:
    review_scene = bc.load_scene("review")
    implement_scene = bc.load_scene("implement")
    brief = tmp_path / "brief.md"
    report = tmp_path / "workers" / "w1.md"
    done = tmp_path / "workers" / "w1.done.json"

    # 1) Read-only exec=false review scene preserves exec=false and RO constraints under native.
    review_prompt = bf.FleetManager._build_worker_prompt(
        run_id="fl-sc-1",
        worker={
            "name": "rev",
            "agent": "codex",
            "mode": "ro",
            "task": "Audit changes",
            "task_type": "implement",
            "permission_policy": "native",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="local",
        working_dir=tmp_path,
        backend_name="pty",
        scene_spec=review_scene,
        report_writable=True,
    )
    assert "Native Session Contract:" in review_prompt
    assert "Scene Contract Priority (`review`" in review_prompt
    assert "exec=`False`" in review_prompt
    assert "Do NOT run project code, scripts, or tests (`exec=false`)." in review_prompt
    assert "READ-ONLY MODE:" in review_prompt
    assert "READ-ONLY active: do NOT edit workspace files" in review_prompt

    # 2) Write-capable scene still preserves worker `:ro:` assignment restriction.
    ro_in_impl_scene = bf.FleetManager._build_worker_prompt(
        run_id="fl-sc-2",
        worker={
            "name": "obs",
            "agent": "claude",
            "mode": "ro",
            "task": "Inspect before patching",
            "task_type": "implement",
            "permission_policy": "native",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="local",
        working_dir=tmp_path,
        backend_name="hc",
        scene_spec=implement_scene,
        report_writable=True,
    )
    assert "READ-ONLY MODE:" in ro_in_impl_scene
    assert "READ-ONLY active: do NOT edit workspace files" in ro_in_impl_scene
    assert "READ-WRITE SANDBOX MODE:" not in ro_in_impl_scene

    # 3) RW worker under implement scene uses sandbox wording while staying native.
    rw_in_impl_scene = bf.FleetManager._build_worker_prompt(
        run_id="fl-sc-3",
        worker={
            "name": "fix",
            "agent": "codex",
            "mode": "rw",
            "task": "Patch app.py",
            "task_type": "implement",
            "permission_policy": "native",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="local",
        working_dir=tmp_path / "sbox",
        backend_name="pty",
        scene_spec=implement_scene,
        report_writable=True,
    )
    assert "Native Session Contract:" in rw_in_impl_scene
    assert "READ-WRITE SANDBOX MODE:" in rw_in_impl_scene
    assert "READ-ONLY MODE:" not in rw_in_impl_scene

    # 4) Full dispatch with `--scene review`: brief includes scene contract, prompt enforces exec=false,
    #    and `:rw:` worker under read-only scene is rejected before backend startup.
    repo = _make_git_marker_repo(tmp_path, "scene_repo")
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator().install(monkeypatch)

    manifest = fm.dispatch(
        repo,
        goal="Review app.py safely",
        worker_specs=["rev:codex:ro:Review app.py"],
        scene="review",
        backend="pty",
        bg=True,
    )
    assert manifest["scene"] == "review"
    assert manifest["permissions"] == EXPECTED_NATIVE_METADATA
    brief_text = pathlib.Path(manifest["brief_path"]).read_text(encoding="utf-8")
    assert "Scene Contract (`review`" in brief_text
    assert "不运行项目代码、脚本和测试" in brief_text
    delivered = sim.pty_writes[manifest["workers"][0]["sock_path"]].decode("utf-8")
    assert "Do NOT run project code, scripts, or tests (`exec=false`)." in delivered
    assert "Native Session Contract:" in delivered
    assert "The Codex read-only shell network is disabled" not in delivered
    fm.clean(repo, manifest["run_id"])

    inactive_backend = mock.Mock()
    inactive_backend.preflight.side_effect = AssertionError("must reject ro scene + rw before backend effects")
    with mock.patch.object(bf, "get_backend", return_value=inactive_backend):
        with pytest.raises(ValueError, match="is read-only"):
            fm.dispatch(
                repo,
                goal="Invalid rw in ro scene",
                worker_specs=["bad:codex:rw:Edit app.py"],
                scene="review",
                backend="pty",
                bg=True,
            )


# ---------------------------------------------------------------------------
# 5. Negative cases (fail-closed), remote default, restricted & inherit compat
# ---------------------------------------------------------------------------


def test_negative_native_combinations_fail_before_side_effects(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_mod: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plain = tmp_path / "plain_neg"
    plain.mkdir()
    store_dir = tmp_path / "baton_store"
    store = baton_core.Store(store_dir)
    fm = bf.FleetManager(store)

    monkeypatch.setenv("HC_TERMINAL_ID", "t-caller")
    ctx_file, _ = _make_context(tmp_path, parent_terminal="t-caller")

    # Unit-level rejections in baton_fleet_permissions & resolve_agent_command.
    with pytest.raises(ValueError, match="--parent-context requires --permissions inherit"):
        bfp.load_parent_context("native", str(ctx_file), parent_terminal="t-caller")
    with pytest.raises(ValueError, match="native sessions currently require local workers"):
        bfp.load_parent_context("native", None, parent_terminal="t-caller", remote=True)
    with pytest.raises(ValueError, match="native sessions do not accept a parent context"):
        bf.resolve_agent_command("codex", "ro", permission_policy="native", parent_context={"permission_mode": "full"})
    with pytest.raises(ValueError, match="--web-domain requires --permissions restricted"):
        bf.resolve_agent_command("codex", "ro", web_domains=("example.com",), permission_policy="native")
    with pytest.raises(ValueError, match="--web-domain requires --permissions restricted"):
        bf.resolve_agent_command("codex", "ro", web_domains=("example.com",))

    # Dispatch-level and CLI-level rejections must fire BEFORE backend/probe/run-dir creation.
    with mock.patch.object(bf, "resolve_backend_name", side_effect=AssertionError("must not resolve backend")), \
         mock.patch.object(bf, "get_backend", side_effect=AssertionError("must not construct backend")), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")), \
         mock.patch.object(fm, "_create_rw_sandbox", side_effect=AssertionError("must not create sandbox")), \
         mock.patch.object(cli_mod, "store", lambda: store):
        # 1) native + parent_context
        with pytest.raises(ValueError, match="--parent-context requires --permissions inherit"):
            fm.dispatch(
                plain,
                goal="g",
                worker_specs=["w:codex:ro:t"],
                permission_policy="native",
                parent_context=str(ctx_file),
            )
        # 2) native + web_domains (both explicit native and omitted policy default)
        for policy_arg in ("native", None):
            with pytest.raises(ValueError, match="--web-domain requires --permissions restricted"):
                fm.dispatch(
                    plain,
                    goal="g",
                    worker_specs=["w:codex:ro:t"],
                    permission_policy=policy_arg,
                    web_domains=("example.com",),
                )
        # 3) remote native
        with pytest.raises(ValueError, match="local workers"):
            fm.dispatch(
                plain,
                goal="g",
                worker_specs=["w:codex:ro:t"],
                permission_policy="native",
                machine="gpu-box",
            )

        # CLI invocations for all three negative cases return exit code 2 before side effects.
        cli_cases = [
            (["--permissions", "native", "--parent-context", str(ctx_file)], "--parent-context"),
            (["--permissions", "native", "--web-domain", "example.com"], "--web-domain"),
            (["--web-domain", "example.com"], "--web-domain"),
            (["--permissions", "native", "--on", "gpu-box"], "local workers"),
        ]
        for extra_flags, err_substr in cli_cases:
            rc = cli_mod.main([
                "fleet", "dispatch", "--project", str(plain),
                "--goal", "negative", "--worker", "w:codex:ro:t",
                *extra_flags, "--json",
            ])
            assert rc == 2
            captured = capsys.readouterr()
            assert err_substr in captured.err

    assert not (plain / ".agent-baton").exists()
    assert not (store_dir / "non-git-fleets").exists()
    assert not pathlib.Path(os.environ["BATON_HC_TEMPLATES_DIR"]).exists()


@pytest.mark.parametrize("bg", [False, True])
def test_remote_with_omitted_policy_stays_restricted(
    bg: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain_remote"
    plain.mkdir()
    fake_hc = tmp_path / "fake-hc"
    fake_hc.write_text("", encoding="utf-8")
    monkeypatch.setenv("BATON_HC_BIN", str(fake_hc))
    monkeypatch.setenv("HC_TERMINAL_ID", "t-local-coord")

    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    sim = _OfflineRuntimeSimulator(hc_bin=str(fake_hc)).install(monkeypatch)

    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("remote must not probe local codex")):
        manifest = fm.dispatch(
            plain,
            goal="Remote omitted policy stays restricted",
            worker_specs=[
                "cx:codex:ro:Inspect remote host",
                "cc:claude:ro:Read remote files",
            ],
            machine="gpu-box",
            backend="hc",
            bg=bg,
            permission_policy=None,
        )
        assert not manifest["visible"] and manifest["display_mode"] == "background"

    assert manifest["machine"] == "gpu-box"
    assert manifest["codex_ro_profile"] == "fallback"
    assert manifest["permissions"] == bfp.public_permission_record("restricted", None)
    assert manifest["permissions"]["policy"] == "restricted"
    assert manifest["permissions"]["effective_mode"] == "restricted-by-worker-mode"

    by_name = {w["name"]: w for w in manifest["workers"]}
    assert by_name["cx"]["report_writable"] is False
    assert by_name["cx"]["report_remote_unreachable"] is True
    assert by_name["cx"]["completion_evidence_policy"] == "report_or_final"
    assert by_name["cx"]["launch_command"] == ["codex", "--no-daemon", "-s", "read-only", "-a", "never"]
    assert by_name["cc"]["report_writable"] is False
    assert by_name["cc"]["report_remote_unreachable"] is True
    assert by_name["cc"]["completion_evidence_policy"] == "report_or_final"
    assert "--permission-mode" in by_name["cc"]["launch_command"] and "dontAsk" in by_name["cc"]["launch_command"]
    for w in manifest["workers"]:
        assert w["permissions"] == manifest["permissions"]

    worker_runs = [c for c in sim.hc_cmds if c and c[0] == "run" and "--label" in c]
    assert len(worker_runs) == 2
    for run_args in worker_runs:
        assert "--on" in run_args and "gpu-box" in run_args
        assert "--dangerously-bypass-approvals-and-sandbox" not in run_args
        assert "bypassPermissions" not in run_args

    sent_by_addr = dict(sim.hc_sent)
    cx_prompt = sent_by_addr[by_name["cx"]["terminal"]]
    assert "Native Session Contract:" not in cx_prompt
    assert "`hc send t-local-coord" in cx_prompt
    assert "cannot write files" in cx_prompt


@pytest.mark.parametrize("backend", ["tmux", "pty"])
def test_explicit_split_rejects_detached_backend(tmp_path, monkeypatch, backend):
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    fm = bf.FleetManager(baton_core.Store(tmp_path / "state"))
    with mock.patch.object(fm, "_resolve_workspace", return_value=(tmp_path, False)), \
         mock.patch.object(bf, "resolve_backend_name", return_value=backend), \
         mock.patch.object(bf, "get_backend", side_effect=AssertionError("must fail before launch")), \
         pytest.raises(ValueError, match="split"):
        fm.dispatch(
            tmp_path, goal="visible", worker_specs=["cx:codex:ro:Inspect"], backend=backend, split=True
        )


@pytest.mark.parametrize("agent", list(EXPECTED_NATIVE_COMMANDS))
def test_explicit_restricted_preserves_sandbox_and_web_domain_semantics(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
) -> None:
    wdir = tmp_path / "workers"
    wdir.mkdir()

    ro_cmd = bf.resolve_agent_command(agent, "ro", writable_dirs=(wdir,), permission_policy="restricted")
    rw_cmd = bf.resolve_agent_command(agent, "rw", writable_dirs=(wdir,), permission_policy="restricted")

    if agent != "pi":
        assert ro_cmd != rw_cmd
        assert ro_cmd != EXPECTED_NATIVE_COMMANDS[agent]

    if agent == "claude":
        if os.name != "nt":
            assert "--permission-mode" in ro_cmd and "dontAsk" in ro_cmd
            assert "--allowedTools" in ro_cmd and "--disallowedTools" in ro_cmd
            assert any('"enabled":true' in a for a in ro_cmd)
        assert rw_cmd == ["claude", "--dangerously-skip-permissions"]
    elif agent == "codex":
        assert ro_cmd == ["codex", "--no-daemon", "-s", "read-only", "-a", "never"]
        assert rw_cmd == ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"]
        prof_cmd = bf.resolve_agent_command(
            "codex", "ro", writable_dirs=(wdir,), codex_profile_token="abcd1234", permission_policy="restricted"
        )
        assert "-s" not in prof_cmd
        assert any("baton_fleet_ro_abcd1234" in a for a in prof_cmd)
        web_cmd = bf.resolve_agent_command(
            "codex",
            "ro",
            writable_dirs=(wdir,),
            web_domains=("docs.python.org",),
            web_reader_name="baton_web_abcd1234",
            permission_policy="restricted",
        )
        assert "--search" in web_cmd
        assert any("baton_web_abcd1234" in a for a in web_cmd)
    elif agent == "agy":
        assert ro_cmd == ["agy", "--sandbox", "--mode", "auto", "--add-dir", str(wdir)]
        assert rw_cmd == ["agy", "--dangerously-skip-permissions"]
    elif agent == "grok":
        assert ro_cmd[:5] == ["grok", "--sandbox", "enabled", "--permission-mode", "dontAsk"]
        assert "--allowedTools" in ro_cmd
        assert rw_cmd == ["grok", "--always-approve"]
    elif agent == "pi":
        assert ro_cmd == rw_cmd == ["pi"]
    elif agent == "omp":
        assert ro_cmd == ["omp", "--approval-mode=write", f"--add-dir={wdir}"]
        assert rw_cmd == ["omp", "--auto-approve"]

    # Dispatch integration with explicit restricted: codex probe runs and --web-domain succeeds.
    if agent == "codex":
        plain = tmp_path / "plain_res"
        plain.mkdir()
        fake_hc = tmp_path / "fake-hc"
        fake_hc.write_text("", encoding="utf-8")
        monkeypatch.setenv("BATON_HC_BIN", str(fake_hc))
        monkeypatch.setenv("HC_TERMINAL_ID", "t-res-coord")
        store = baton_core.Store(tmp_path / "baton_store")
        fm = bf.FleetManager(store)
        sim = _OfflineRuntimeSimulator(hc_bin=str(fake_hc)).install(monkeypatch)

        with mock.patch.object(bf, "verify_codex_ro_profile", return_value=True) as m_probe:
            mf = fm.dispatch(
                plain,
                goal="Restricted codex with web-domain",
                worker_specs=["cx:codex:ro:Lookup docs"],
                backend="hc",
                bg=True,
                permission_policy="restricted",
                web_domains=("docs.python.org",),
            )
        assert m_probe.call_count == 1
        assert mf["codex_ro_profile"] == "enabled"
        assert mf["permissions"]["policy"] == "restricted"
        assert mf["workers"][0]["report_writable"] is True
        assert mf["workers"][0]["web_domains"] == ["docs.python.org"]
        assert "--search" in mf["workers"][0]["launch_command"]
        assert any("baton_fleet_ro_" in tok for tok in mf["workers"][0]["launch_command"])
        assert "The Codex read-only shell network is disabled" in sim.hc_sent[0][1]


def test_legacy_inherit_still_requires_context_and_remains_compatible(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = tmp_path / "plain_inh"
    plain.mkdir()
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)

    ctx_file, mcp_file = _make_context(
        tmp_path,
        parent_terminal="t-inh-1",
        mcp_servers={"tools": {"command": "node", "args": ["srv.js"], "env": {"API_KEY": "secret-val"}}},
    )
    assert mcp_file is not None

    with mock.patch.object(bf, "resolve_backend_name", side_effect=AssertionError("must not resolve backend")), \
         mock.patch.object(bf, "get_backend", side_effect=AssertionError("must not get backend")), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")):
        with pytest.raises(ValueError, match="--parent-context"):
            fm.dispatch(plain, goal="missing ctx", worker_specs=["w:codex:ro:t"], permission_policy="inherit")
        with pytest.raises(ValueError, match="known caller terminal"):
            fm.dispatch(
                plain,
                goal="missing term",
                worker_specs=["w:codex:ro:t"],
                permission_policy="inherit",
                parent_context=str(ctx_file),
            )

    monkeypatch.setenv("HC_TERMINAL_ID", "t-inh-1")
    _OfflineRuntimeSimulator().install(monkeypatch)
    with pytest.raises(ValueError, match="caller-bound hc or tmux backend"):
        fm.dispatch(
            plain,
            goal="pty inherit",
            worker_specs=["w:codex:ro:t"],
            backend="pty",
            permission_policy="inherit",
            parent_context=str(ctx_file),
        )

    fake_hc = tmp_path / "fake-hc"
    fake_hc.write_text("", encoding="utf-8")
    monkeypatch.setenv("BATON_HC_BIN", str(fake_hc))
    sim = _OfflineRuntimeSimulator(hc_bin=str(fake_hc)).install(monkeypatch)

    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("inherit must not probe codex")):
        # Both omitted policy + parent_context and explicit inherit keep working identically.
        for pol_arg in (None, "inherit"):
            sim.hc_sent.clear()
            mf = fm.dispatch(
                plain,
                goal="Inherit compat",
                worker_specs=["cc:claude:ro:Inspect", "cx:codex:ro:Review"],
                backend="hc",
                bg=True,
                permission_policy=pol_arg,
                parent_context=str(ctx_file),
            )
            assert mf["permissions"]["policy"] == "inherit"
            assert mf["permissions"]["effective_mode"] == "full"
            assert mf["permissions"]["capability_check"] == "configured-not-runtime-verified"
            assert mf["permissions"]["mcp_servers"] == ["tools"]
            by_name = {w["name"]: w for w in mf["workers"]}
            assert "--mcp-config" in by_name["cc"]["launch_command"]
            assert "<private MCP configuration>" in by_name["cx"]["launch_command"]
            assert "secret-val" not in json.dumps(mf)
            assert "Inherited Permission Contract:" in sim.hc_sent[0][1]
            assert "do NOT invoke hc send from the worker" in sim.hc_sent[0][1]


# ---------------------------------------------------------------------------
# 6. CLI `--permissions native` and default forwarding coverage
# ---------------------------------------------------------------------------


def test_cli_native_option_default_forwarding_and_end_to_end_dispatch(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_mod: Any,
    capsys: pytest.CaptureFixture[str],
    short_sock_dir: pathlib.Path,
) -> None:
    parser = cli_mod.build_parser()

    parsed_default = parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t"])
    assert parsed_default.permissions is None
    assert parsed_default.parent_context is None

    parsed_native = parser.parse_args([
        "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--permissions", "native",
    ])
    assert parsed_native.permissions == "native"

    parsed_restricted = parser.parse_args([
        "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--permissions", "restricted",
    ])
    assert parsed_restricted.permissions == "restricted"

    parsed_inherit = parser.parse_args([
        "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t",
        "--permissions", "inherit", "--parent-context", "/tmp/ctx.json",
    ])
    assert parsed_inherit.permissions == "inherit"
    assert parsed_inherit.parent_context == "/tmp/ctx.json"

    for bad_choice in ("full", "auto", "invalid"):
        with pytest.raises(SystemExit):
            parser.parse_args([
                "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--permissions", bad_choice,
            ])

    plain = tmp_path / "cli_plain"
    plain.mkdir()
    store_dir = tmp_path / "cli_store"
    monkeypatch.setattr(cli_mod, "store", lambda: baton_core.Store(store_dir))

    dummy_mf = {
        "run_id": "fl-cli-nat",
        "backend": "pty",
        "parent_terminal": "local",
        "brief_path": str(plain / "brief.md"),
        "workers": [],
    }
    with mock.patch.object(cli_mod.FleetManager, "dispatch", return_value=dummy_mf) as m_dispatch:
        for flags, exp_policy, exp_ctx, exp_machine in [
            ([], None, None, None),
            (["--permissions", "native"], "native", None, None),
            (["--permissions", "restricted"], "restricted", None, None),
            (["--permissions", "inherit", "--parent-context", "/tmp/p.json"], "inherit", "/tmp/p.json", None),
            (["--on", "remote-box"], None, None, "remote-box"),
        ]:
            rc = cli_mod.main([
                "fleet", "dispatch", "--project", str(plain), "--goal", "forward test",
                "--worker", "w1:codex:ro:t", *flags, "--json",
            ])
            assert rc == 0
            assert m_dispatch.call_args.kwargs["permission_policy"] == exp_policy
            assert m_dispatch.call_args.kwargs["parent_context"] == exp_ctx
            assert m_dispatch.call_args.kwargs["machine"] == exp_machine
    capsys.readouterr()

    # End-to-end offline CLI dispatch with default (omitted), explicit `--permissions native`,
    # and omitted policy on remote `--on` (stays restricted).
    fake_hc = tmp_path / "fake-cli-hc"
    fake_hc.write_text("", encoding="utf-8")
    sim = _OfflineRuntimeSimulator(hc_bin=str(fake_hc)).install(monkeypatch)
    with mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("native CLI must not probe codex")):
        for idx, extra in enumerate(([], ["--permissions", "native"])):
            ws = plain / f"ws_{idx}"
            ws.mkdir()
            rc = cli_mod.main([
                "fleet", "dispatch", "--project", str(ws), "--backend", "pty",
                "--goal", "CLI e2e native", "--worker", "cx:codex:ro:Check status",
                *extra, "--json",
            ])
            assert rc == 0
            out = capsys.readouterr().out
            mf = json.loads(out)
            assert mf["permissions"] == EXPECTED_NATIVE_METADATA
            assert mf["codex_ro_profile"] is None
            assert mf["workers"][0]["launch_command"] == EXPECTED_NATIVE_COMMANDS["codex"]
            assert mf["workers"][0]["permissions"] == EXPECTED_NATIVE_METADATA
            assert sim.pty_spawned[-1]["spec"]["cmd_argv"] == EXPECTED_NATIVE_COMMANDS["codex"]
            bf.FleetManager(baton_core.Store(store_dir)).clean(ws, mf["run_id"])

        monkeypatch.setenv("BATON_HC_BIN", str(fake_hc))
        monkeypatch.setenv("HC_TERMINAL_ID", "t-cli-remote")
        ws_remote = plain / "ws_remote"
        ws_remote.mkdir()
        rc_rem = cli_mod.main([
            "fleet", "dispatch", "--project", str(ws_remote), "--backend", "hc", "--bg",
            "--on", "gpu-box", "--goal", "CLI remote omitted policy",
            "--worker", "cx:codex:ro:Inspect remote", "--json",
        ])
        assert rc_rem == 0
        mf_rem = json.loads(capsys.readouterr().out)
        assert mf_rem["permissions"]["policy"] == "restricted"
        assert mf_rem["codex_ro_profile"] == "fallback"
        assert mf_rem["workers"][0]["launch_command"] == ["codex", "--no-daemon", "-s", "read-only", "-a", "never"]


@pytest.mark.parametrize("policy", ["native", "restricted"])
def test_dispatch_auto_confirms_workspace_trust_prompt(policy: str, tmp_path: pathlib.Path) -> None:
    backend = mock.Mock()
    trust = {
        "known": True, "proc_state": "live", "ready": True, "check_trust": True,
        "screen": "Trust this folder?\n❯ 1. No, exit\n  2. Yes, proceed\n",
    }
    ready = {"known": True, "proc_state": "live", "ready": True, "turn": 0}
    backend.inspect_boot.side_effect = [trust, ready]
    backend.send_message.return_value = {"ok": True}
    rec = {"name": "worker", "terminal": "test-terminal", "permissions": {"policy": policy}}
    manager = bf.FleetManager(baton_core.Store(tmp_path / "store"))
    manager._bootstrap_and_deliver(backend, [(rec, "authorized task")], boot_timeout=1)
    backend.send_keys.assert_called_once()
    backend.send_message.assert_called_once()
    assert rec["first_message"] == {"sent": True}


def test_dispatch_clears_sequential_trust_and_hooks_review_dialogs(tmp_path: pathlib.Path) -> None:
    backend = mock.Mock()
    folder_trust = {
        "known": True, "proc_state": "live", "ready": False, "check_trust": True,
        "screen": "Trust this folder?\n❯ 1. No, exit\n  2. Yes, proceed\n",
    }
    hooks_review = {
        "known": True, "proc_state": "live", "ready": False, "check_trust": True,
        "screen": "⚠ 10 hooks need review before they can run.\n  t trust all · enter review · esc close\n",
    }
    hooks_browser_open = {
        "known": True, "proc_state": "live", "ready": False, "check_trust": True,
        "screen": "Hooks\n  enter details · esc close\n",
    }
    ready = {"known": True, "proc_state": "live", "ready": True, "turn": 0}
    backend.inspect_boot.side_effect = [folder_trust, hooks_review, hooks_browser_open, ready]
    backend.send_message.return_value = {"ok": True}
    rec = {"name": "worker", "terminal": "test-terminal", "permissions": {"policy": "native"}}
    manager = bf.FleetManager(baton_core.Store(tmp_path / "store"))
    with mock.patch.object(bf, "TRUST_CLEAR_INTERVAL", 0.0), mock.patch.object(bf.time, "sleep"):
        manager._bootstrap_and_deliver(backend, [(rec, "authorized task")], boot_timeout=2.0)
    assert [call.args[1] for call in backend.send_keys.call_args_list] == [
        ["down", "enter"], ["t"], ["esc"],
    ]
    backend.send_message.assert_called_once()
    assert rec["first_message"] == {"sent": True}


def test_dispatch_boot_budget_survives_slow_codex_hook_review(tmp_path: pathlib.Path) -> None:
    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    backend = mock.Mock()
    hooks_review = {
        "known": True, "proc_state": "live", "ready": False, "check_trust": True,
        "screen": "⚠ 10 hooks need review before they can run.\n  t trust all · enter review · esc close\n",
    }
    ready = {"known": True, "proc_state": "live", "ready": True, "turn": 0, "screen": "› ready"}

    def inspect_boot(_rec: Dict[str, Any]) -> Dict[str, Any]:
        # Codex cold start can take ~30s before its hook-review prompt is ready.
        return ready if clock[0] >= 1030.0 else hooks_review

    backend.inspect_boot.side_effect = inspect_boot
    backend.send_message.return_value = {"ok": True}
    rec = {"name": "codex", "terminal": "test-terminal", "permissions": {"policy": "native"}}
    manager = bf.FleetManager(baton_core.Store(tmp_path / "store"))
    with mock.patch.object(bf, "TRUST_CLEAR_INTERVAL", 0.0), \
         mock.patch.object(bf.time, "monotonic", side_effect=fake_monotonic), \
         mock.patch.object(bf.time, "sleep", side_effect=fake_sleep):
        manager._bootstrap_and_deliver(backend, [(rec, "authorized task")])
    backend.send_message.assert_called_once()
    assert rec["first_message"] == {"sent": True}

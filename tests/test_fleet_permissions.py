"""Exhaustive offline unit & mocked-integration tests for Fleet permission inheritance."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tomllib
from typing import Any, Dict, List, Optional, Sequence, Tuple
from unittest import mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
LIB = ROOT / "lib"
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

import baton_core  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_fleet_permissions as bfp  # noqa: E402


_SCRUB_TEST_ENV = (
    "HC_TERMINAL_ID",
    "TMUX_PANE",
    "TMUX",
    "BATON_FLEET_BACKEND",
    "BATON_FLEET_WORKER",
    "AGENT_CAST_ACTIVE",
    "BATON_HC_BIN",
    "BATON_TMUX_BIN",
    "BATON_HERDR_APP_BIN",
    "BATON_HC_TEMPLATES_DIR",
)


@pytest.fixture(autouse=True)
def isolate_fleet_env(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Keep every test offline and isolated from real HOME, baton store, git configs, and terminals."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_BATON_HOME", str(home / ".agent-baton"))
    monkeypatch.setenv("BATON_HC_TEMPLATES_DIR", str(home / ".config" / "herdr-core" / "templates"))
    monkeypatch.setenv("BATON_TEST", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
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
    return home


@pytest.fixture(scope="module")
def cli_mod() -> Any:
    """Load `bin/baton` as a module without spawning a subprocess."""
    loader = importlib.machinery.SourceFileLoader("baton_cli_permissions_test", str(CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _make_context(
    directory: pathlib.Path,
    *,
    parent_terminal: str = "t-parent",
    mcp_servers: Optional[Dict[str, Any]] = None,
    required_capabilities: Optional[List[str]] = None,
    required_mcp_servers: Optional[List[str]] = None,
    relative_mcp: bool = False,
    ctx_name: str = "parent_context.json",
    mcp_name: str = "mcp.json",
    extra: Optional[Dict[str, Any]] = None,
) -> Tuple[pathlib.Path, Optional[pathlib.Path]]:
    mcp_path: Optional[pathlib.Path] = None
    ctx_payload: Dict[str, Any] = {
        "schema_version": 1,
        "parent_terminal": parent_terminal,
        "permission_mode": "full",
        "shell_network": True,
    }
    if required_capabilities is not None:
        ctx_payload["required_capabilities"] = required_capabilities
    if required_mcp_servers is not None:
        ctx_payload["required_mcp_servers"] = required_mcp_servers
    if mcp_servers is not None:
        mcp_path = _write_json(directory / mcp_name, {"mcpServers": mcp_servers})
        ctx_payload["mcp_config"] = mcp_name if relative_mcp else str(mcp_path)
    if extra:
        ctx_payload.update(extra)
    ctx_path = _write_json(directory / ctx_name, ctx_payload)
    return ctx_path, mcp_path


class _FakeBackend:
    """Offline FleetBackend double recording preflight, spawn, prompt, and cleanup calls."""

    def __init__(self, name: str = "hc") -> None:
        self.name = name
        self.preflight_calls = 0
        self.prepare_ui_calls: List[Dict[str, Any]] = []
        self.prepare_parent_calls: List[Tuple[pathlib.Path, str]] = []
        self.spawn_calls: List[Dict[str, Any]] = []
        self.arrange_ui_calls: List[Tuple[int, str]] = []
        self.send_calls: List[Tuple[str, str, str, bool, int]] = []
        self.terminate_calls: List[str] = []
        self.terminate_parent_calls: List[Dict[str, Any]] = []
        self._seq = 0

    def preflight(self) -> None:
        self.preflight_calls += 1

    def prepare_ui(
        self,
        project: pathlib.Path,
        short_tok: str,
        *,
        machine: Optional[str],
        visible: bool,
    ) -> Dict[str, Any]:
        self.prepare_ui_calls.append({"project": project, "machine": machine, "visible": visible})
        return {"active": False}

    def prepare_parent(self, project: pathlib.Path, run_id: str, short_tok: str, ts_slug: str) -> Tuple[str, bool]:
        self.prepare_parent_calls.append((project, run_id))
        if self.name == "hc":
            return (os.environ.get("HC_TERMINAL_ID") or "coord-1").strip(), False
        return (os.environ.get("TMUX_PANE") or "local").strip(), False

    def spawn_worker(
        self,
        *,
        run_id: str,
        worker: Dict[str, Any],
        work_cwd: pathlib.Path,
        cmd_argv: Sequence[str],
        short_tok: str,
        parent_addr: str,
        owned_coord: bool,
        machine: Optional[str],
        split: bool,
        rdir: pathlib.Path,
        workers_dir: pathlib.Path,
        report_path: pathlib.Path,
        done_path: pathlib.Path,
        project: Optional[pathlib.Path] = None,
        ui_ctx: Optional[Dict[str, Any]] = None,
        worker_index: int = 0,
    ) -> Dict[str, Any]:
        self._seq += 1
        term = f"t-{self._seq}" if self.name == "hc" else f"%{self._seq}"
        self.spawn_calls.append({
            "run_id": run_id,
            "worker": dict(worker),
            "work_cwd": work_cwd,
            "cmd_argv": list(cmd_argv),
            "parent_addr": parent_addr,
            "machine": machine,
            "split": split,
            "report_path": report_path,
            "done_path": done_path,
            "terminal": term,
        })
        attach = f"hc attach {term}" if self.name == "hc" else f"tmux select-pane -t {term}"
        return {"terminal": term, "attach_cmd": attach}

    def arrange_ui(self, ui_ctx: Optional[Dict[str, Any]], launched: Sequence[Dict[str, Any]], short_tok: str) -> int:
        self.arrange_ui_calls.append((len(launched), short_tok))
        return 0

    def inspect_boot(self, worker: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "known": True,
            "proc_state": "live",
            "exit_code": None,
            "ready": True,
            "turn": 0,
            "check_trust": False,
            "screen": "",
        }

    def inspect_worker(self, worker: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "state": "live",
            "live_status": "done",
            "turn": 1,
            "working": False,
            "settled": True,
            "report_exists": pathlib.Path(worker["report_path"]).is_file(),
            "delivery_failed": False,
        }

    def read_screen(self, worker: Dict[str, Any], lines: int = 30) -> str:
        return ""

    def send_keys(self, worker: Dict[str, Any], keys: Sequence[str]) -> None:
        return None

    def send_message(self, worker: Dict[str, Any], message: str, *, wait_turn: bool = False, timeout: int = 180) -> Dict[str, Any]:
        self.send_calls.append((worker["name"], worker["terminal"], message, wait_turn, timeout))
        return {
            "ok": True,
            "delivered": True,
            "settled": False,
            "timed_out": False,
            "result": {"ok": True, "terminal": worker["terminal"]},
        }

    def wait_step(self, manifest: Dict[str, Any], mode: str, remaining: int) -> Any:
        return {}

    def attach_worker(self, worker: Dict[str, Any]) -> int:
        return 0

    def terminate_worker(self, worker: Dict[str, Any]) -> None:
        self.terminate_calls.append(worker["terminal"])

    def terminate_parent(self, manifest: Dict[str, Any]) -> None:
        self.terminate_parent_calls.append(dict(manifest))


# ---------------------------------------------------------------------------
# 1. load_parent_context: policy defaults/errors, caller identity, remote, network
# ---------------------------------------------------------------------------


def test_load_parent_context_policy_defaults_and_errors(tmp_path: pathlib.Path) -> None:
    ctx_path, _ = _make_context(tmp_path, parent_terminal="t1")

    # Restricted policy returns None even if caller terminal is unknown or remote=True.
    assert bfp.load_parent_context("restricted", None, parent_terminal="") is None
    assert bfp.load_parent_context("restricted", "", parent_terminal="", remote=True) is None

    # Passing --parent-context under --permissions restricted is rejected explicitly.
    with pytest.raises(ValueError, match="--parent-context requires --permissions inherit"):
        bfp.load_parent_context("restricted", str(ctx_path), parent_terminal="t1")

    for bad_policy in ("full", "allow", "auto", "", None):
        with pytest.raises(ValueError, match="invalid permission policy"):
            bfp.load_parent_context(bad_policy, None, parent_terminal="t1")  # type: ignore[arg-type]

    for missing_path in (None, ""):
        with pytest.raises(ValueError, match="--permissions inherit requires an explicit --parent-context"):
            bfp.load_parent_context("inherit", missing_path, parent_terminal="t1")

    loaded = bfp.load_parent_context("inherit", str(ctx_path), parent_terminal="t1")
    assert loaded == {
        "parent_terminal": "t1",
        "permission_mode": "full",
        "shell_network": True,
        "required_capabilities": [],
        "required_mcp_servers": [],
        "mcp_config_path": None,
        "mcp_servers": {},
    }


def test_load_parent_context_missing_unknown_and_mismatched_caller(tmp_path: pathlib.Path) -> None:
    missing_file = tmp_path / "does_not_exist.json"
    with pytest.raises(FileNotFoundError):
        bfp.load_parent_context("inherit", str(missing_file), parent_terminal="t1")

    ctx_path, _ = _make_context(tmp_path, parent_terminal="t-actual")

    # Unknown caller terminal rejected before reading or trusting the file.
    with pytest.raises(ValueError, match="known caller terminal"):
        bfp.load_parent_context("inherit", str(ctx_path), parent_terminal="")

    # Mismatched caller terminal rejected.
    with pytest.raises(ValueError, match="does not match the caller terminal"):
        bfp.load_parent_context("inherit", str(ctx_path), parent_terminal="t-other")

    # Missing or blank parent_terminal in context file rejected.
    for bad_ctx_term in (None, "", "   ", 123):
        bad_file = _write_json(
            tmp_path / "bad_term.json",
            {
                "schema_version": 1,
                "parent_terminal": bad_ctx_term,
                "permission_mode": "full",
                "shell_network": True,
            },
        )
        with pytest.raises(ValueError, match="does not match the caller terminal"):
            bfp.load_parent_context("inherit", str(bad_file), parent_terminal="t-actual")


def test_load_parent_context_remote_and_network_authorization(tmp_path: pathlib.Path) -> None:
    ctx_path, _ = _make_context(tmp_path, parent_terminal="t1")

    with pytest.raises(ValueError, match="requires local workers"):
        bfp.load_parent_context("inherit", str(ctx_path), parent_terminal="t1", remote=True)

    for mode in ("restricted", "ro", "auto", None, 1, True):
        bad_mode = _write_json(
            tmp_path / "bad_mode.json",
            {
                "schema_version": 1,
                "parent_terminal": "t1",
                "permission_mode": mode,
                "shell_network": True,
            },
        )
        with pytest.raises(ValueError, match="explicitly authorized full parent contexts"):
            bfp.load_parent_context("inherit", str(bad_mode), parent_terminal="t1")

    # Full mode strictly requires shell_network is True (rejects missing, False, 1, "true", etc.).
    missing_net = _write_json(
        tmp_path / "no_net.json",
        {"schema_version": 1, "parent_terminal": "t1", "permission_mode": "full"},
    )
    with pytest.raises(ValueError, match="shell_network=true"):
        bfp.load_parent_context("inherit", str(missing_net), parent_terminal="t1")

    for bad_net in (False, None, 1, 0, "true", ["true"], {"enabled": True}):
        bad_net_file = _write_json(
            tmp_path / "bad_net.json",
            {
                "schema_version": 1,
                "parent_terminal": "t1",
                "permission_mode": "full",
                "shell_network": bad_net,
            },
        )
        with pytest.raises(ValueError, match="shell_network=true"):
            bfp.load_parent_context("inherit", str(bad_net_file), parent_terminal="t1")


# ---------------------------------------------------------------------------
# 2. load_parent_context: JSON types, 1 MiB bounds, capabilities, MCP validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_root", ["[]", '"just a string"', "42", "true", "null"])
def test_load_parent_context_rejects_non_object_json_roots(tmp_path: pathlib.Path, bad_root: str) -> None:
    ctx_file = tmp_path / "non_obj.json"
    ctx_file.write_text(bad_root, encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        bfp.load_parent_context("inherit", str(ctx_file), parent_terminal="t1")

    valid_mcp_bad = tmp_path / "mcp_non_obj.json"
    valid_mcp_bad.write_text(bad_root, encoding="utf-8")
    parent = _write_json(
        tmp_path / "parent.json",
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "mcp_config": str(valid_mcp_bad),
        },
    )
    with pytest.raises(ValueError, match="JSON object"):
        bfp.load_parent_context("inherit", str(parent), parent_terminal="t1")


def test_load_parent_context_json_types_malformed_and_size_bounds(tmp_path: pathlib.Path) -> None:
    # Malformed JSON in parent context and mcp_config.
    broken = tmp_path / "broken.json"
    broken.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        bfp.load_parent_context("inherit", str(broken), parent_terminal="t1")

    broken_mcp = tmp_path / "broken_mcp.json"
    broken_mcp.write_text("{broken", encoding="utf-8")
    parent_broken_mcp = _write_json(
        tmp_path / "parent_broken_mcp.json",
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "mcp_config": str(broken_mcp),
        },
    )
    with pytest.raises(json.JSONDecodeError):
        bfp.load_parent_context("inherit", str(parent_broken_mcp), parent_terminal="t1")

    # Size > 1 MiB rejected for both parent context and mcp_config; exact 1 MiB allowed.
    base = json.dumps(
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "pad": "",
        }
    )
    exact_pad = bfp.MAX_CONTEXT_BYTES - len(base.encode("utf-8"))
    exact_file = tmp_path / "exact_1mib.json"
    exact_file.write_text(base.replace('"pad": ""', f'"pad": "{"a" * exact_pad}"'), encoding="utf-8")
    assert exact_file.stat().st_size == bfp.MAX_CONTEXT_BYTES
    assert bfp.load_parent_context("inherit", str(exact_file), parent_terminal="t1")["shell_network"] is True

    over_file = tmp_path / "over_1mib.json"
    over_file.write_text(base.replace('"pad": ""', f'"pad": "{"a" * (exact_pad + 1)}"'), encoding="utf-8")
    assert over_file.stat().st_size == bfp.MAX_CONTEXT_BYTES + 1
    with pytest.raises(ValueError, match="exceeds 1 MiB"):
        bfp.load_parent_context("inherit", str(over_file), parent_terminal="t1")

    big_mcp = tmp_path / "over_mcp.json"
    big_mcp.write_bytes(b"{" + b" " * bfp.MAX_CONTEXT_BYTES + b"}")
    parent_big_mcp = _write_json(
        tmp_path / "p_big_mcp.json",
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "mcp_config": str(big_mcp),
        },
    )
    with pytest.raises(ValueError, match="exceeds 1 MiB"):
        bfp.load_parent_context("inherit", str(parent_big_mcp), parent_terminal="t1")

    # schema_version rejects missing, wrong numbers, strings, containers, and booleans (`True == 1` trap).
    for bad_ver in (None, 0, 2, "1", True, [1], {"v": 1}):
        bad_ver_file = _write_json(
            tmp_path / "bad_ver.json",
            {
                "schema_version": bad_ver,
                "parent_terminal": "t1",
                "permission_mode": "full",
                "shell_network": True,
            },
        )
        with pytest.raises(ValueError, match="schema_version must be 1"):
            bfp.load_parent_context("inherit", str(bad_ver_file), parent_terminal="t1")

    # required_capabilities / required_mcp_servers JSON type checks.
    for field in ("required_capabilities", "required_mcp_servers"):
        for bad_val in ("shell-network", 123, None, {"a": 1}, [""], ["   "], [1], [True]):
            bad_list_file = _write_json(
                tmp_path / "bad_list.json",
                {
                    "schema_version": 1,
                    "parent_terminal": "t1",
                    "permission_mode": "full",
                    "shell_network": True,
                    field: bad_val,
                },
            )
            with pytest.raises(ValueError, match=f"{field} must be a list of non-empty strings"):
                bfp.load_parent_context("inherit", str(bad_list_file), parent_terminal="t1")

    # mcp_config JSON type checks (None is allowed; empty string or non-string rejected).
    for bad_mcp_path in ("", 123, True, ["mcp.json"], {"path": "mcp.json"}):
        bad_mcp_field = _write_json(
            tmp_path / "bad_mcp_field.json",
            {
                "schema_version": 1,
                "parent_terminal": "t1",
                "permission_mode": "full",
                "shell_network": True,
                "mcp_config": bad_mcp_path,
            },
        )
        with pytest.raises(ValueError, match="mcp_config must be a file path"):
            bfp.load_parent_context("inherit", str(bad_mcp_field), parent_terminal="t1")


def test_load_parent_context_capabilities_and_mcp_validation(tmp_path: pathlib.Path) -> None:
    # Unsupported capabilities fail; valid duplicates preserve order and deduplicate.
    for bad_caps in (["browser-cdp"], ["shell-network", "arbitrary-exec"], ["report-write", "sudo"]):
        ctx_bad_cap, _ = _make_context(tmp_path, parent_terminal="t1", required_capabilities=bad_caps)
        with pytest.raises(ValueError, match="unsupported required capabilities"):
            bfp.load_parent_context("inherit", str(ctx_bad_cap), parent_terminal="t1")

    # Relative mcp_config resolves against parent context file's directory & ~/ tilde expands against HOME.
    sub_dir = tmp_path / "sub"
    ctx_rel, mcp_rel = _make_context(
        sub_dir,
        parent_terminal="t1",
        required_capabilities=["report-write", "shell-network", "report-write"],
        required_mcp_servers=["alpha_1", "beta-2", "alpha_1"],
        mcp_servers={
            "alpha_1": {"command": "npx", "args": ["-y", "srv"]},
            "beta-2": {"url": "https://mcp.example.com/sse"},
        },
        relative_mcp=True,
    )
    assert mcp_rel is not None
    loaded = bfp.load_parent_context("inherit", str(ctx_rel), parent_terminal="t1")
    assert loaded["required_capabilities"] == ["report-write", "shell-network"]
    assert loaded["required_mcp_servers"] == ["alpha_1", "beta-2"]
    assert loaded["mcp_config_path"] == str(mcp_rel.resolve())
    assert set(loaded["mcp_servers"]) == {"alpha_1", "beta-2"}

    # Both parent context path and mcp_config expand `~/` against isolated HOME.
    home_dir = pathlib.Path(os.environ["HOME"])
    tilde_mcp = _write_json(home_dir / "configs" / "tilde_mcp.json", {"mcpServers": {"home_srv": {"command": "echo"}}})
    _write_json(
        home_dir / "configs" / "tilde_ctx.json",
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "mcp_config": "~/configs/tilde_mcp.json",
            "required_mcp_servers": ["home_srv"],
        },
    )
    loaded_tilde = bfp.load_parent_context("inherit", "~/configs/tilde_ctx.json", parent_terminal="t1")
    assert loaded_tilde is not None
    assert loaded_tilde["mcp_config_path"] == str(tilde_mcp.resolve())

    # Missing mcpServers key or non-dict mcpServers rejected.
    for bad_cfg in ({}, {"mcpServers": None}, {"mcpServers": []}, {"mcpServers": "srv"}):
        bad_mcp = _write_json(tmp_path / "bad_servers_obj.json", bad_cfg)
        ctx_cfg = _write_json(
            tmp_path / "ctx_cfg.json",
            {
                "schema_version": 1,
                "parent_terminal": "t1",
                "permission_mode": "full",
                "shell_network": True,
                "mcp_config": str(bad_mcp),
            },
        )
        with pytest.raises(ValueError, match="mcpServers object"):
            bfp.load_parent_context("inherit", str(ctx_cfg), parent_terminal="t1")

    # Missing mcp_config target file raises FileNotFoundError.
    ctx_missing_mcp = _write_json(
        tmp_path / "ctx_missing_mcp.json",
        {
            "schema_version": 1,
            "parent_terminal": "t1",
            "permission_mode": "full",
            "shell_network": True,
            "mcp_config": "absent_mcp.json",
        },
    )
    with pytest.raises(FileNotFoundError):
        bfp.load_parent_context("inherit", str(ctx_missing_mcp), parent_terminal="t1")

    # Invalid MCP server names & non-dict server objects rejected.
    for bad_name in ("", "bad.dot", "bad space", "a/b", "a:b", 'q"uote', "[tbl]", "x" * 101):
        ctx_bad_name, _ = _make_context(
            tmp_path, parent_terminal="t1", mcp_servers={bad_name: {"command": "echo"}}
        )
        with pytest.raises(ValueError, match="MCP server names"):
            bfp.load_parent_context("inherit", str(ctx_bad_name), parent_terminal="t1")

    for bad_srv_val in (None, "cmd", ["cmd"], 42):
        ctx_bad_srv, _ = _make_context(
            tmp_path, parent_terminal="t1", mcp_servers={"valid_name": bad_srv_val}
        )
        with pytest.raises(ValueError, match="must be an object"):
            bfp.load_parent_context("inherit", str(ctx_bad_srv), parent_terminal="t1")

    # Max-length valid name (100 chars) works.
    ctx_max_name, _ = _make_context(
        tmp_path, parent_terminal="t1", mcp_servers={"A" * 100: {"command": "echo"}}
    )
    assert ("A" * 100) in bfp.load_parent_context("inherit", str(ctx_max_name), parent_terminal="t1")["mcp_servers"]

    # Required MCP servers absent (both with no mcp_config and with partial mcp_config).
    ctx_req_no_mcp, _ = _make_context(
        tmp_path, parent_terminal="t1", required_mcp_servers=["needed_srv"]
    )
    with pytest.raises(ValueError, match="required MCP servers missing"):
        bfp.load_parent_context("inherit", str(ctx_req_no_mcp), parent_terminal="t1")

    ctx_req_missing, _ = _make_context(
        tmp_path,
        parent_terminal="t1",
        mcp_servers={"present": {"command": "echo"}},
        required_mcp_servers=["present", "absent_srv"],
    )
    with pytest.raises(ValueError, match="absent_srv"):
        bfp.load_parent_context("inherit", str(ctx_req_missing), parent_terminal="t1")


# ---------------------------------------------------------------------------
# 3. inherited_command & resolve_agent_command: native commands, legacy, Codex TOML
# ---------------------------------------------------------------------------


def test_native_inherited_commands_independent_of_ro_rw_and_aliases(tmp_path: pathlib.Path) -> None:
    ctx_no_mcp_file, _ = _make_context(tmp_path, parent_terminal="t1")
    ctx_no_mcp = bfp.load_parent_context("inherit", str(ctx_no_mcp_file), parent_terminal="t1")
    assert ctx_no_mcp is not None

    ctx_mcp_file, mcp_file = _make_context(
        tmp_path,
        parent_terminal="t1",
        mcp_servers={"srv": {"command": "node", "args": ["srv.js"]}},
        ctx_name="ctx_mcp.json",
    )
    ctx_mcp = bfp.load_parent_context("inherit", str(ctx_mcp_file), parent_terminal="t1")
    assert ctx_mcp is not None and mcp_file is not None

    wdir = tmp_path / "workers"
    expected_no_mcp = {
        "claude": ["claude", "--permission-mode", "bypassPermissions", "--settings", '{"sandbox":{"enabled":false}}'],
        "codex": ["codex", "--no-daemon", "-s", "danger-full-access", "-a", "never", "--search"],
        "agy": ["agy", "--dangerously-skip-permissions"],
    }
    for agent, exp in expected_no_mcp.items():
        ro_cmd = bf.resolve_agent_command(
            agent,
            "ro",
            writable_dirs=(wdir,),
            codex_profile_token="abcd1234",
            permission_policy="inherit",
            parent_context=ctx_no_mcp,
        )
        rw_cmd = bf.resolve_agent_command(
            agent,
            "rw",
            writable_dirs=(wdir,),
            codex_profile_token="abcd1234",
            permission_policy="inherit",
            parent_context=ctx_no_mcp,
        )
        assert ro_cmd == exp
        assert rw_cmd == exp

    # Aliases resolve cleanly before inherited command lookup.
    assert bf.resolve_agent_command("cc", "ro", permission_policy="inherit", parent_context=ctx_no_mcp) == expected_no_mcp["claude"]
    assert bf.resolve_agent_command("claude-code", "rw", permission_policy="inherit", parent_context=ctx_no_mcp) == expected_no_mcp["claude"]
    assert bf.resolve_agent_command("antigravity", "ro", permission_policy="inherit", parent_context=ctx_no_mcp) == expected_no_mcp["agy"]
    assert bf.resolve_agent_command("gemini", "rw", permission_policy="inherit", parent_context=ctx_no_mcp) == expected_no_mcp["agy"]

    # Claude forwards mcp_config by reference when mcp_servers is non-empty, identically for ro and rw.
    claude_mcp_ro = bf.resolve_agent_command("claude", "ro", permission_policy="inherit", parent_context=ctx_mcp)
    claude_mcp_rw = bf.resolve_agent_command("claude", "rw", permission_policy="inherit", parent_context=ctx_mcp)
    assert claude_mcp_ro == claude_mcp_rw == expected_no_mcp["claude"] + ["--mcp-config", str(mcp_file.resolve())]

    # Error guards on resolve_agent_command.
    with pytest.raises(ValueError, match="validated parent context"):
        bf.resolve_agent_command("claude", "ro", permission_policy="inherit", parent_context=None)
    with pytest.raises(ValueError, match="--web-domain"):
        bf.resolve_agent_command(
            "codex", "ro", web_domains=("example.com",), permission_policy="inherit", parent_context=ctx_no_mcp
        )
    with pytest.raises(ValueError, match="invalid permission policy"):
        bf.resolve_agent_command("codex", "ro", permission_policy="full")


def test_restricted_legacy_commands_unchanged(tmp_path: pathlib.Path) -> None:
    wdir = tmp_path / "workers"
    wdir.mkdir()

    # Legacy restricted claude RO vs RW.
    cc_ro = bf.resolve_agent_command("claude", "ro", writable_dirs=(wdir,), permission_policy="restricted")
    if os.name != "nt":
        assert "--permission-mode" in cc_ro and "dontAsk" in cc_ro
        assert "--allowedTools" in cc_ro
        assert any("sandbox" in arg and '"enabled":true' in arg for arg in cc_ro)
    assert "--dangerously-skip-permissions" in bf.resolve_agent_command("claude", "rw", permission_policy="restricted")

    # Legacy restricted codex (plain read-only, verified RO profile, web_domains, and RW).
    cx_ro_plain = bf.resolve_agent_command("codex", "ro", writable_dirs=(wdir,), permission_policy="restricted")
    assert cx_ro_plain == ["codex", "--no-daemon", "-s", "read-only", "-a", "never"]
    cx_ro_prof = bf.resolve_agent_command("codex", "ro", writable_dirs=(wdir,), codex_profile_token="1234abcd", permission_policy="restricted")
    assert "-s" not in cx_ro_prof and any("baton_fleet_ro_1234abcd" in a for a in cx_ro_prof)
    cx_ro_web = bf.resolve_agent_command(
        "codex", "ro", writable_dirs=(wdir,), web_domains=("www.example.com",), web_reader_name="baton_web_abcd1234"
    , permission_policy="restricted")
    assert "--search" in cx_ro_web and any("baton_web_abcd1234" in a for a in cx_ro_web)
    assert bf.resolve_agent_command("codex", "rw", permission_policy="restricted") == [
        "codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"
    ]

    # Legacy restricted agy, grok, pi, omp still work.
    agy_ro = bf.resolve_agent_command("agy", "ro", writable_dirs=(wdir,), permission_policy="restricted")
    assert agy_ro == ["agy", "--sandbox", "--mode", "auto", "--add-dir", str(wdir)]
    assert bf.resolve_agent_command("agy", "rw", permission_policy="restricted") == ["agy", "--dangerously-skip-permissions"]
    assert "--permission-mode" in bf.resolve_agent_command("grok", "ro", writable_dirs=(wdir,), permission_policy="restricted")
    assert bf.resolve_agent_command("grok", "rw", permission_policy="restricted") == ["grok", "--always-approve"]
    assert bf.resolve_agent_command("pi", "ro", permission_policy="restricted") == ["pi"]
    assert bf.resolve_agent_command("omp", "ro", writable_dirs=(wdir,), permission_policy="restricted") == ["omp", "--approval-mode=write", f"--add-dir={wdir}"]
    assert bf.resolve_agent_command("omp", "rw", permission_policy="restricted") == ["omp", "--auto-approve"]


def test_inherited_unsupported_cli_and_agy_mcp_denials(tmp_path: pathlib.Path) -> None:
    ctx_empty_file, _ = _make_context(tmp_path, parent_terminal="t1", mcp_servers={})
    ctx_empty = bfp.load_parent_context("inherit", str(ctx_empty_file), parent_terminal="t1")
    assert ctx_empty is not None

    ctx_mcp_file, _ = _make_context(
        tmp_path,
        parent_terminal="t1",
        mcp_servers={"github": {"command": "npx", "args": ["-y", "mcp-github"]}},
        ctx_name="ctx_with_mcp.json",
    )
    ctx_mcp = bfp.load_parent_context("inherit", str(ctx_mcp_file), parent_terminal="t1")
    assert ctx_mcp is not None

    # Unsupported CLIs fail loudly without silent downgrade in both inherited_command & resolve_agent_command.
    for unsupported in ("grok", "pi", "omp", "unknown-cli"):
        with pytest.raises(ValueError, match="no silent downgrade"):
            bfp.inherited_command(unsupported, ctx_empty)
    for agent_spec in ("grok", "pi", "omp", "oh-my-pi"):
        for mode in ("ro", "rw"):
            with pytest.raises(ValueError, match="no silent downgrade"):
                bf.resolve_agent_command(agent_spec, mode, permission_policy="inherit", parent_context=ctx_empty)

    # Antigravity allows empty mcpServers (`{}`) but refuses any non-empty MCP set.
    assert bfp.inherited_command("agy", ctx_empty) == ["agy", "--dangerously-skip-permissions"]
    for agy_alias in ("agy", "antigravity", "gemini"):
        with pytest.raises(ValueError, match="no verified session-local MCP config adapter"):
            bf.resolve_agent_command(agy_alias, "ro", permission_policy="inherit", parent_context=ctx_mcp)


def test_codex_stdio_and_http_toml_mapping_with_quoted_keys(tmp_path: pathlib.Path) -> None:
    abs_cwd = str((tmp_path / "srv_cwd").resolve())
    ctx_file, _ = _make_context(
        tmp_path,
        parent_terminal="t1",
        mcp_servers={
            "stdio_implicit": {
                "command": "/usr/local/bin/mcp-stdio",
                "args": ["--flag", "val with space", 'q"uote'],
                "cwd": abs_cwd,
                "env": {
                    "PLAIN_KEY": "secret-1",
                    "DOT.KEY": "dot-val",
                    'QUOTE"KEY': 'val\\with"escapes',
                    "SPACE KEY": "space-val",
                },
            },
            "stdio_explicit": {
                "type": "stdio",
                "command": "python3",
            },
            "http_implicit": {
                "url": "https://api.example.com/mcp",
                "headers": {
                    "Authorization": "Bearer secret-tok",
                    "X-Custom.Header": "custom-1",
                    'X-"Quoted"': "quoted-hdr",
                },
            },
            "http_explicit": {
                "type": "http",
                "url": "http://127.0.0.1:9000/mcp",
            },
        },
    )
    ctx = bfp.load_parent_context("inherit", str(ctx_file), parent_terminal="t1")
    assert ctx is not None

    argv = bfp.inherited_command("codex", ctx)
    assert argv[:7] == ["codex", "--no-daemon", "-s", "danger-full-access", "-a", "never", "--search"]
    rest = argv[7:]
    assert rest[0::2] == ["-c"] * (len(rest) // 2)

    parsed = tomllib.loads("\n".join(rest[1::2]) + "\n")
    servers = parsed["mcp_servers"]

    assert servers["stdio_implicit"] == {
        "command": "/usr/local/bin/mcp-stdio",
        "args": ["--flag", "val with space", 'q"uote'],
        "cwd": abs_cwd,
        "env": {
            "PLAIN_KEY": "secret-1",
            "DOT.KEY": "dot-val",
            'QUOTE"KEY': 'val\\with"escapes',
            "SPACE KEY": "space-val",
        },
    }
    assert servers["stdio_explicit"] == {"command": "python3", "args": []}
    assert servers["http_implicit"] == {
        "url": "https://api.example.com/mcp",
        "http_headers": {
            "Authorization": "Bearer secret-tok",
            "X-Custom.Header": "custom-1",
            'X-"Quoted"': "quoted-hdr",
        },
    }
    assert servers["http_explicit"] == {"url": "http://127.0.0.1:9000/mcp"}


@pytest.mark.parametrize(
    ("server_def", "err_match"),
    [
        ({"type": "sse", "url": "https://x.com/sse"}, "supports stdio or streamable HTTP"),
        ({"type": "websocket", "url": "wss://x.com/ws"}, "supports stdio or streamable HTTP"),
        ({"type": "grpc", "url": "https://x.com"}, "supports stdio or streamable HTTP"),
        ({"type": "", "command": "echo"}, "supports stdio or streamable HTTP"),
        ({"type": None, "command": "echo"}, "supports stdio or streamable HTTP"),
        ({"command": "node", "disabled": True}, "unsupported configuration fields"),
        ({"command": "node", "timeout": 30}, "unsupported configuration fields"),
        ({"command": "node", "url": "https://x.com"}, "unsupported configuration fields"),
        ({"type": "http", "command": "node"}, "unsupported configuration fields"),
        ({"url": "https://x.com", "bearer_token_env_var": "TOK"}, "unsupported configuration fields"),
        ({"url": "https://x.com", "oauth": {"clientId": "a"}}, "unsupported configuration fields"),
        ({"url": "https://x.com", "env": {"A": "B"}}, "unsupported configuration fields"),
        ({"type": "stdio"}, "command is required"),
        ({"command": ""}, "command is required"),
        ({"command": 123}, "command is required"),
        ({"command": "node", "args": "--bad"}, "args must be strings"),
        ({"command": "node", "args": ["ok", 42]}, "args must be strings"),
        ({"command": "node", "cwd": "relative/path"}, "cwd must be absolute"),
        ({"command": "node", "cwd": 123}, "cwd must be absolute"),
        ({"command": "node", "env": "K=V"}, "env must map strings to strings"),
        ({"command": "node", "env": {"K": 123}}, "env must map strings to strings"),
        ({}, "HTTP URL is required"),
        ({"url": "ftp://example.com/mcp"}, "HTTP URL is required"),
        ({"url": "ws://example.com/mcp"}, "HTTP URL is required"),
        ({"url": "/local/socket"}, "HTTP URL is required"),
        ({"url": 123}, "HTTP URL is required"),
        ({"url": "https://x.com", "headers": ["Authorization"]}, "headers must map strings to strings"),
        ({"url": "https://x.com", "headers": {"Authorization": 999}}, "headers must map strings to strings"),
    ],
)
def test_codex_rejects_unrepresentable_fields_transports_and_bad_values(
    tmp_path: pathlib.Path, server_def: Dict[str, Any], err_match: str
) -> None:
    ctx_file, _ = _make_context(tmp_path, parent_terminal="t1", mcp_servers={"bad_srv": server_def})
    ctx = bfp.load_parent_context("inherit", str(ctx_file), parent_terminal="t1")
    assert ctx is not None
    with pytest.raises(ValueError, match=err_match):
        bfp.inherited_command("codex", ctx)


# ---------------------------------------------------------------------------
# 4. Redaction & worker prompts
# ---------------------------------------------------------------------------


def test_public_permission_record_and_launch_command_redaction(tmp_path: pathlib.Path) -> None:
    assert bfp.public_permission_record("restricted", None) == {
        "policy": "restricted",
        "source": "legacy-mode-policy",
        "effective_mode": "restricted-by-worker-mode",
        "capability_check": "not-requested",
        "mcp_servers": [],
        "required_mcp_servers": [],
        "required_capabilities": [],
    }

    ctx_file, _ = _make_context(
        tmp_path,
        parent_terminal="t-secret-pane",
        required_capabilities=["shell-network", "report-write"],
        required_mcp_servers=["zebra"],
        mcp_servers={
            "zebra": {"url": "https://secret-host.invalid/mcp", "headers": {"Authorization": "Bearer secret-tok"}},
            "alpha": {"command": "npx", "env": {"API_SECRET": "super-secret-val"}},
        },
    )
    ctx = bfp.load_parent_context("inherit", str(ctx_file), parent_terminal="t-secret-pane")
    assert ctx is not None

    rec = bfp.public_permission_record("inherit", ctx)
    assert rec == {
        "policy": "inherit",
        "source": "explicit-parent-context",
        "effective_mode": "full",
        "capability_check": "configured-not-runtime-verified",
        "mcp_servers": ["alpha", "zebra"],
        "required_mcp_servers": ["zebra"],
        "required_capabilities": ["shell-network", "report-write"],
    }
    serialized_rec = json.dumps(rec)
    for leaked in ("secret-host.invalid", "secret-tok", "super-secret-val", "mcp.json", "t-secret-pane"):
        assert leaked not in serialized_rec

    full_codex = bfp.inherited_command("codex", ctx)
    original_snapshot = list(full_codex)
    # Include a non-MCP `-c` setting to verify only `mcp_servers.*` overrides are redacted.
    mixed_argv = full_codex + ["-c", 'model_reasoning_effort="high"']
    redacted = bfp.public_launch_command(mixed_argv, inherited=True)

    assert full_codex == original_snapshot
    assert redacted[:7] == ["codex", "--no-daemon", "-s", "danger-full-access", "-a", "never", "--search"]
    assert redacted[-2:] == ["-c", 'model_reasoning_effort="high"']
    joined_redacted = " ".join(redacted)
    assert "<private MCP configuration>" in joined_redacted
    for secret in ("super-secret-val", "secret-tok", "secret-host.invalid", "API_SECRET", "Authorization"):
        assert secret not in joined_redacted

    # Restricted mode keeps launch commands unredacted (e.g., baton_web_* reader flags).
    restricted_argv = ["codex", "-c", 'mcp_servers.baton_web_abcd.command="python3"']
    assert bfp.public_launch_command(restricted_argv, inherited=False) == restricted_argv


@pytest.mark.parametrize("agent", ["claude", "codex", "agy"])
@pytest.mark.parametrize("backend_name", ["hc", "tmux"])
@pytest.mark.parametrize("task_type", ["lookup", "review", "implement"])
def test_inherited_worker_prompt_truthful_non_hard_ro_and_lacks_hc_send_command(
    tmp_path: pathlib.Path, agent: str, backend_name: str, task_type: str
) -> None:
    brief = tmp_path / "brief.md"
    report = tmp_path / "workers" / "w1.md"
    done = tmp_path / "workers" / "w1.done.json"

    prompt = bf.FleetManager._build_worker_prompt(
        run_id="fl-inh-1",
        worker={
            "name": "w1",
            "agent": agent,
            "mode": "ro",
            "task": "Inspect status",
            "task_type": task_type,
            "permission_policy": "inherit",
        },
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="t99",
        working_dir=tmp_path,
        backend_name=backend_name,
        report_writable=True,
    )

    assert "Inherited Permission Contract:" in prompt
    assert "does not add a read-only shell sandbox or disable shell networking" in prompt
    assert "READ-ONLY is an assignment constraint, not an OS-enforced sandbox in this profile" in prompt
    assert "MCP configuration is forwarded where supported, not proof of connectivity" in prompt
    assert "READ-ONLY MODE:" in prompt

    # Must not emit restricted-sandbox falsehoods or restricted web-domain instructions.
    assert "shell network is disabled" not in prompt
    assert "do not try curl/wget" not in prompt
    assert "No public-page reader was granted" not in prompt
    assert "cannot write files" not in prompt

    # Inheritance suppresses hc callbacks, not the local tmux completion protocol.
    assert "`hc send" not in prompt
    assert "hc send t99" not in prompt
    if backend_name == "hc":
        assert "do NOT invoke hc send from the worker" in prompt
    assert (str(done) in prompt) == (backend_name == "tmux")

    # Contrast: legacy restricted `hc` prompt DOES emit the `hc send <parent>` command.
    legacy_prompt = bf.FleetManager._build_worker_prompt(
        run_id="fl-leg-1",
        worker={"name": "w1", "agent": agent, "mode": "ro", "task": "Inspect status", "task_type": task_type},
        brief_path=brief,
        report_path=report,
        done_path=done,
        parent_addr="t99",
        working_dir=tmp_path,
        backend_name="hc",
        report_writable=True,
    )
    assert "Inherited Permission Contract:" not in legacy_prompt
    assert "`hc send t99" in legacy_prompt


# ---------------------------------------------------------------------------
# 5. CLI parser forwarding & fail-closed ordering before backends/terminals/models
# ---------------------------------------------------------------------------


def test_cli_parser_and_main_forward_permissions_flags(
    tmp_path: pathlib.Path, cli_mod: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = cli_mod.build_parser()

    parsed_default = parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t"])
    assert parsed_default.permissions is None
    assert parsed_default.parent_context is None

    parsed_inherit = parser.parse_args([
        "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t",
        "--permissions", "inherit", "--parent-context", "/tmp/ctx.json",
    ])
    assert parsed_inherit.permissions == "inherit"
    assert parsed_inherit.parent_context == "/tmp/ctx.json"

    parsed_restricted = parser.parse_args([
        "fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--permissions", "restricted",
    ])
    assert parsed_restricted.permissions == "restricted"

    with pytest.raises(SystemExit):
        parser.parse_args(["fleet", "dispatch", "--goal", "g", "--worker", "w1:codex:ro:t", "--permissions", "full"])

    proj = tmp_path / "proj"
    proj.mkdir()
    store_dir = tmp_path / "store"
    dummy_mf = {
        "run_id": "fl-cli",
        "backend": "hc",
        "parent_terminal": "t1",
        "brief_path": str(proj / "brief.md"),
        "workers": [],
    }
    monkeypatch.setattr(cli_mod, "store", lambda: baton_core.Store(store_dir))

    with mock.patch.object(cli_mod.FleetManager, "dispatch", return_value=dummy_mf) as m_dispatch:
        rc = cli_mod.main([
            "fleet", "dispatch", "--project", str(proj), "--goal", "cli forward",
            "--worker", "w1:codex:ro:t", "--permissions", "inherit",
            "--parent-context", "/tmp/pctx.json", "--json",
        ])
        assert rc == 0
        assert m_dispatch.call_args.kwargs["permission_policy"] == "inherit"
        assert m_dispatch.call_args.kwargs["parent_context"] == "/tmp/pctx.json"

        rc_def = cli_mod.main([
            "fleet", "dispatch", "--project", str(proj), "--goal", "cli default",
            "--worker", "w1:codex:ro:t", "--json",
        ])
        assert rc_def == 0
        assert m_dispatch.call_args.kwargs["permission_policy"] is None
        assert m_dispatch.call_args.kwargs["parent_context"] is None
    capsys.readouterr()

    # Real dispatch no-context failure through CLI fails cleanly with rc=2 before touching terminals/models.
    with mock.patch.object(bf, "resolve_backend_name", side_effect=AssertionError("must not resolve backend")), \
         mock.patch.object(bf, "get_backend", side_effect=AssertionError("must not construct backend")), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")), \
         mock.patch.object(subprocess, "run", side_effect=AssertionError("must not spawn subprocess")):
        rc_fail = cli_mod.main([
            "fleet", "dispatch", "--project", str(proj), "--goal", "missing ctx",
            "--worker", "w1:codex:ro:t", "--permissions", "inherit", "--json",
        ])
    err = capsys.readouterr().err
    assert rc_fail == 2
    assert "--parent-context" in err
    assert not (proj / ".agent-baton").exists()
    assert not (store_dir / "non-git-fleets").exists()


def test_dispatch_no_context_fails_before_backends_terminals_or_models(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain_ws"
    plain.mkdir()
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)

    ctx_file, _ = _make_context(tmp_path, parent_terminal="t-right")

    with mock.patch.object(bf, "resolve_backend_name", side_effect=AssertionError("must not resolve backend")), \
         mock.patch.object(bf, "get_backend", side_effect=AssertionError("must not get backend")), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")), \
         mock.patch.object(subprocess, "run", side_effect=AssertionError("must not run terminals or models")):
        # 1) Missing --parent-context under --permissions inherit.
        with pytest.raises(ValueError, match="--parent-context"):
            fm.dispatch(plain, goal="g", worker_specs=["w:codex:ro:t"], permission_policy="inherit")

        # 2) --parent-context combined with --permissions restricted.
        with pytest.raises(ValueError, match="--permissions inherit"):
            fm.dispatch(
                plain, goal="g", worker_specs=["w:codex:ro:t"],
                permission_policy="restricted", parent_context=str(ctx_file),
            )

        # 3) Unknown caller terminal (neither HC_TERMINAL_ID nor TMUX_PANE set; whitespace-only rejected).
        monkeypatch.setenv("HC_TERMINAL_ID", "   ")
        with pytest.raises(ValueError, match="known caller terminal"):
            fm.dispatch(plain, goal="g", worker_specs=["w:codex:ro:t"], parent_context=str(ctx_file))

        # 4) Mismatched caller terminal (and HC_TERMINAL_ID takes precedence over TMUX_PANE).
        monkeypatch.setenv("HC_TERMINAL_ID", "t-wrong")
        monkeypatch.setenv("TMUX_PANE", "t-right")
        with pytest.raises(ValueError, match="does not match"):
            fm.dispatch(plain, goal="g", worker_specs=["w:codex:ro:t"], parent_context=str(ctx_file))

        # 5) Missing context file on disk.
        monkeypatch.setenv("HC_TERMINAL_ID", "t-right")
        with pytest.raises(FileNotFoundError):
            fm.dispatch(plain, goal="g", worker_specs=["w:codex:ro:t"], parent_context=str(tmp_path / "missing.json"))

        # 6) Remote --on machine denied under inherit.
        with pytest.raises(ValueError, match="local workers"):
            fm.dispatch(
                plain, goal="g", worker_specs=["w:codex:ro:t"],
                parent_context=str(ctx_file), machine="remote-host",
            )

        # 7) Combining --web-domain with inherit denied early.
        with pytest.raises(ValueError, match="--permissions restricted"):
            fm.dispatch(
                plain, goal="g", worker_specs=["w:codex:ro:t"],
                parent_context=str(ctx_file), web_domains=("example.com",),
            )

    assert not (plain / ".agent-baton").exists()
    assert not (store.root / "non-git-fleets").exists()


def test_dispatch_unsupported_adapters_and_backend_rejected_before_preflight_spawn_or_run_dir(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "plain_ws"
    plain.mkdir()
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)

    monkeypatch.setenv("HC_TERMINAL_ID", "t-caller")
    ctx_no_mcp, _ = _make_context(tmp_path, parent_terminal="t-caller", ctx_name="ctx_no_mcp.json")
    ctx_with_mcp, _ = _make_context(
        tmp_path,
        parent_terminal="t-caller",
        mcp_servers={"srv": {"command": "node", "args": ["srv.js"]}},
        ctx_name="ctx_with_mcp.json",
    )
    ctx_bad_codex, _ = _make_context(
        tmp_path,
        parent_terminal="t-caller",
        mcp_servers={"legacy_sse": {"type": "sse", "url": "https://x.com/sse"}},
        ctx_name="ctx_bad_codex.json",
    )

    fake_backend = _FakeBackend("hc")
    with mock.patch.object(bf, "find_hc_bin", return_value="/mock/hc"), \
         mock.patch.object(bf, "get_backend", return_value=fake_backend), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")):
        # Unsupported `pty` backend rejected before get_backend/preflight/spawn/run-dir.
        with pytest.raises(ValueError, match="caller-bound hc or tmux backend"):
            fm.dispatch(
                plain, goal="g", worker_specs=["c:claude:ro:check"],
                backend="pty", permission_policy="inherit", parent_context=str(ctx_no_mcp),
            )

        # Unsupported RO adapters (`grok`, `pi`, `omp`), mixed valid+unsupported batch, agy+MCP, codex+SSE.
        cases = [
            (["g:grok:ro:check"], ctx_no_mcp, "no silent downgrade"),
            (["p:pi:ro:check"], ctx_no_mcp, "no silent downgrade"),
            (["o:omp:ro:check"], ctx_no_mcp, "no silent downgrade"),
            (["ok:claude:ro:check", "bad:grok:ro:check"], ctx_no_mcp, "no silent downgrade"),
            (["a:agy:ro:check"], ctx_with_mcp, "no verified session-local MCP config adapter"),
            (["c:codex:ro:check"], ctx_bad_codex, "supports stdio or streamable HTTP"),
        ]
        for specs, ctx_path, match in cases:
            with pytest.raises(ValueError, match=match):
                fm.dispatch(
                    plain, goal="g", worker_specs=specs,
                    backend="hc", permission_policy="inherit", parent_context=str(ctx_path),
                )

        # Unsupported RW adapter (`pi:rw`) also rejected before preflight/spawn/run-dir on a git repo.
        with mock.patch.object(fm, "_resolve_workspace", return_value=(plain, True)):
            with pytest.raises(ValueError, match="no silent downgrade"):
                fm.dispatch(
                    plain, goal="g", worker_specs=["p:pi:rw:patch"],
                    backend="hc", permission_policy="inherit", parent_context=str(ctx_no_mcp),
                )

    assert fake_backend.preflight_calls == 0
    assert fake_backend.prepare_parent_calls == []
    assert fake_backend.spawn_calls == []
    assert fake_backend.send_calls == []
    assert not (plain / ".agent-baton").exists()
    assert not (store.root / "non-git-fleets").exists()


# ---------------------------------------------------------------------------
# 6. Mocked dispatch integration on non-git RO inherited workers
# ---------------------------------------------------------------------------


def test_mocked_dispatch_non_git_ro_inherited_workers_hc_with_mcp(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "non_git_notes"
    plain.mkdir()
    (plain / "notes.txt").write_text("important notes\n", encoding="utf-8")

    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)
    monkeypatch.setenv("HC_TERMINAL_ID", "t-coord-99")

    ctx_file, mcp_file = _make_context(
        tmp_path,
        parent_terminal="t-coord-99",
        required_capabilities=["shell-network", "report-write"],
        required_mcp_servers=["local_tools", "remote_api"],
        mcp_servers={
            "local_tools": {
                "command": "npx",
                "args": ["-y", "local-mcp"],
                "env": {
                    "API_TOKEN": "tok-super-secret-env",
                    "DOT.ENV": "dot-env-secret",
                },
            },
            "remote_api": {
                "url": "https://private-mcp.internal/v1",
                "headers": {
                    "Authorization": "Bearer bearer-super-secret",
                    "X-Dot.Header": "hdr-secret",
                },
            },
        },
        relative_mcp=True,
    )
    assert mcp_file is not None

    fake_hc = _FakeBackend("hc")
    with mock.patch.object(bf, "find_hc_bin", return_value="/mock/hc"), \
         mock.patch.object(bf, "get_backend", return_value=fake_hc), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("inherited mode must not run Codex sandbox probe")):
        manifest = fm.dispatch(
            plain,
            goal="Inspect notes with inherited parent permissions",
            worker_specs=[
                "cc:claude:ro:Inspect notes.txt",
                "cx:codex:ro:Review notes.txt",
            ],
            backend="hc",
            bg=True,  # This mock checks permissions, not visible UI placement.
            parent_context=str(ctx_file),
        )

    assert manifest["is_git"] is False
    assert manifest["backend"] == "hc"
    assert manifest["parent_terminal"] == "t-coord-99"
    assert manifest["owned_coordinator"] is False
    assert manifest["codex_ro_profile"] is None
    assert not (plain / ".agent-baton").exists()

    brief_path = pathlib.Path(manifest["brief_path"])
    assert brief_path.is_file()
    assert brief_path.is_relative_to(store.root / "non-git-fleets")
    run_dir = brief_path.parent
    manifest_path = run_dir / "manifest.json"
    assert manifest_path.is_file()

    # Permission manifest assertions (top-level & per-worker).
    expected_perm = {
        "policy": "inherit",
        "source": "explicit-parent-context",
        "effective_mode": "full",
        "capability_check": "configured-not-runtime-verified",
        "mcp_servers": ["local_tools", "remote_api"],
        "required_mcp_servers": ["local_tools", "remote_api"],
        "required_capabilities": ["shell-network", "report-write"],
    }
    assert manifest["permissions"] == expected_perm

    by_name = {w["name"]: w for w in manifest["workers"]}
    assert set(by_name) == {"cc", "cx"}
    for w in manifest["workers"]:
        assert w["mode"] == "ro"
        assert w["report_writable"] is True
        assert w["permissions"] == expected_perm
        assert w["first_message"] == {"sent": True}

    # Verify spawn_worker received FULL unredacted native inherited commands.
    spawn_by_name = {c["worker"]["name"]: c for c in fake_hc.spawn_calls}
    assert spawn_by_name["cc"]["cmd_argv"] == [
        "claude",
        "--permission-mode",
        "bypassPermissions",
        "--settings",
        '{"sandbox":{"enabled":false}}',
        "--mcp-config",
        str(mcp_file.resolve()),
    ]
    cx_argv = spawn_by_name["cx"]["cmd_argv"]
    assert cx_argv[:7] == ["codex", "--no-daemon", "-s", "danger-full-access", "-a", "never", "--search"]
    cx_overrides = cx_argv[7:]
    assert cx_overrides[0::2] == ["-c"] * (len(cx_overrides) // 2)
    parsed_cx_toml = tomllib.loads("\n".join(cx_overrides[1::2]) + "\n")
    assert parsed_cx_toml["mcp_servers"]["local_tools"]["env"] == {
        "API_TOKEN": "tok-super-secret-env",
        "DOT.ENV": "dot-env-secret",
    }
    assert parsed_cx_toml["mcp_servers"]["remote_api"] == {
        "url": "https://private-mcp.internal/v1",
        "http_headers": {
            "Authorization": "Bearer bearer-super-secret",
            "X-Dot.Header": "hdr-secret",
        },
    }

    # Verify public manifest & disk manifest.json redact Codex `-c mcp_servers.*` and leak zero secrets.
    assert by_name["cc"]["launch_command"] == spawn_by_name["cc"]["cmd_argv"]
    cx_pub_cmd = by_name["cx"]["launch_command"]
    assert cx_pub_cmd[:7] == cx_argv[:7]
    assert "<private MCP configuration>" in cx_pub_cmd
    raw_manifest_text = manifest_path.read_text(encoding="utf-8")
    for secret in (
        "tok-super-secret-env",
        "dot-env-secret",
        "bearer-super-secret",
        "hdr-secret",
        "private-mcp.internal",
        "API_TOKEN",
        "X-Dot.Header",
    ):
        assert secret not in raw_manifest_text
        assert secret not in json.dumps(manifest)

    # Verify delivered prompts are truthful about non-hard-RO and lack `hc send <parent>` commands.
    sent_by_name = {name: msg for name, _term, msg, _wt, _to in fake_hc.send_calls}
    for name in ("cc", "cx"):
        prompt = sent_by_name[name]
        assert "Inherited Permission Contract:" in prompt
        assert "not an OS-enforced sandbox" in prompt
        assert "READ-ONLY MODE:" in prompt
        assert "`hc send" not in prompt
        assert "hc send t-coord-99" not in prompt
        assert "do NOT invoke hc send from the worker" in prompt
        assert "cannot write files" not in prompt

    # Non-git dispatch logs event in global workbench, never creating `<plain>/.agent-baton`.
    events = store.read_jsonl(store.workbench_path)
    assert any(ev.get("kind") == "fleet_dispatch" and ev.get("fleet_run_id") == manifest["run_id"] and ev.get("non_git") is True for ev in events)


def test_mocked_dispatch_non_git_ro_inherited_agy_without_mcp_on_tmux(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = tmp_path / "non_git_agy"
    plain.mkdir()
    store = baton_core.Store(tmp_path / "baton_store")
    fm = bf.FleetManager(store)

    monkeypatch.setenv("TMUX_PANE", "%42")
    ctx_file, _ = _make_context(
        tmp_path,
        parent_terminal="%42",
        mcp_servers={},
        required_capabilities=["shell-network"],
    )

    fake_tmux = _FakeBackend("tmux")
    with mock.patch.object(bf, "find_tmux_bin", return_value="/mock/tmux"), \
         mock.patch.object(bf, "get_backend", return_value=fake_tmux), \
         mock.patch.object(bf, "verify_codex_ro_profile", side_effect=AssertionError("must not probe codex")):
        manifest = fm.dispatch(
            plain,
            goal="Verify agy inheritance over tmux",
            worker_specs=["ag:agy:ro:Inspect plain workspace"],
            backend="tmux",
            permission_policy=None,  # defaults to "inherit" when parent_context is supplied
            parent_context=str(ctx_file),
        )

    assert manifest["backend"] == "tmux"
    assert manifest["is_git"] is False
    assert manifest["parent_terminal"] == "%42"
    assert manifest["codex_ro_profile"] is None
    assert manifest["permissions"]["effective_mode"] == "full"
    assert manifest["permissions"]["mcp_servers"] == []

    worker = manifest["workers"][0]
    assert worker["report_writable"] is True
    assert worker["launch_command"] == ["agy", "--dangerously-skip-permissions"]
    assert fake_tmux.spawn_calls[0]["cmd_argv"] == ["agy", "--dangerously-skip-permissions"]

    _, _, prompt, _, _ = fake_tmux.send_calls[0]
    assert "Inherited Permission Contract:" in prompt
    assert "not an OS-enforced sandbox" in prompt
    assert "`hc send" not in prompt
    assert ".done.json" in prompt

"""Native local Fleet sessions, plus opt-in restricted and legacy inherit modes.

Native sessions load their own CLI configuration without a parent-context file.
Only legacy inherit forwards explicit compatible MCP configuration. Neither
configured execution modes nor metadata are runtime capability proofs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence

POLICIES = ("native", "restricted", "inherit")
# Local sessions use each CLI's own config, credentials, MCP, skills and plugins.
# Only request the user-authorized execution mode; never export another CLI's
# configuration or add hook-trust bypass flags. Dispatch's delivery layer answers
# startup trust dialogs separately. Return copies to avoid mutation.
NATIVE_COMMANDS = {
    "claude": ["claude", "--permission-mode", "bypassPermissions", "--settings", '{"sandbox":{"enabled":false}}'],
    "codex": ["codex", "--no-daemon", "--dangerously-bypass-approvals-and-sandbox"],
    "agy": ["agy", "--dangerously-skip-permissions"],
    "grok": ["grok", "--always-approve"],
    "pi": ["pi"],
    "omp": ["omp", "--auto-approve"],
}
SUPPORTED_INHERIT_AGENTS = ("claude", "codex", "agy")
MAX_CONTEXT_BYTES = 1024 * 1024
CAPABILITIES = ("shell-network", "report-write")


def _read_object(path: Path) -> Dict[str, Any]:
    if path.stat().st_size > MAX_CONTEXT_BYTES:
        raise ValueError("parent/MCP context exceeds 1 MiB")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("parent/MCP context must be a JSON object")
    return data


def _strings(value: Any, field: str) -> List[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ValueError(f"{field} must be a list of non-empty strings")
    return list(dict.fromkeys(value))


def load_parent_context(
    policy: str, path: Optional[str], *, parent_terminal: str, remote: bool = False,
) -> Optional[Dict[str, Any]]:
    if policy not in POLICIES:
        raise ValueError(f"invalid permission policy {policy!r}")
    if policy == "native":
        if path:
            raise ValueError("--parent-context requires --permissions inherit; native sessions load their own config")
        if remote:
            raise ValueError("native sessions currently require local workers; use --permissions restricted for --on")
        return None
    if policy == "restricted":
        if path:
            raise ValueError("--parent-context requires --permissions inherit")
        return None
    if remote:
        raise ValueError("permission inheritance currently requires local workers")
    if not path:
        raise ValueError("--permissions inherit requires an explicit --parent-context; parent permissions must not be guessed")
    if not parent_terminal:
        raise ValueError("permission inheritance requires a known caller terminal (HC_TERMINAL_ID or TMUX_PANE)")
    source = Path(path).expanduser().resolve()
    data = _read_object(source)
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("parent context schema_version must be 1")
    if data.get("parent_terminal") != parent_terminal:
        raise ValueError("parent context does not match the caller terminal")
    if data.get("permission_mode") != "full":
        raise ValueError("only explicitly authorized full parent contexts are supported; use restricted for other modes")
    if data.get("shell_network") is not True:
        raise ValueError("full inheritance requires explicitly authorized shell_network=true")
    required = _strings(data.get("required_capabilities", []), "required_capabilities")
    unknown = set(required) - set(CAPABILITIES)
    if unknown:
        raise ValueError(f"unsupported required capabilities: {', '.join(sorted(unknown))}")
    mcp_path = data.get("mcp_config")
    if mcp_path is not None and (not isinstance(mcp_path, str) or not mcp_path):
        raise ValueError("mcp_config must be a file path")
    mcp_source = None
    servers: Dict[str, Any] = {}
    if mcp_path:
        mcp_source = Path(mcp_path).expanduser()
        if not mcp_source.is_absolute():
            mcp_source = source.parent / mcp_source
        mcp_source = mcp_source.resolve()
        config = _read_object(mcp_source)
        servers = config.get("mcpServers")
        if not isinstance(servers, dict):
            raise ValueError("mcp_config must contain an mcpServers object")
        for name, server in servers.items():
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
                raise ValueError("MCP server names must contain only letters, digits, underscores or hyphens")
            if not isinstance(server, dict):
                raise ValueError(f"MCP server {name!r} must be an object")
    required_servers = _strings(data.get("required_mcp_servers", []), "required_mcp_servers")
    missing = set(required_servers) - set(servers)
    if missing:
        raise ValueError(f"required MCP servers missing from explicit config: {', '.join(sorted(missing))}")
    return {
        "parent_terminal": parent_terminal,
        "permission_mode": "full",
        "shell_network": True,
        "required_capabilities": required,
        "required_mcp_servers": required_servers,
        "mcp_config_path": str(mcp_source) if mcp_source else None,
        "mcp_servers": servers,
    }


def _toml(value: Any) -> str:
    # JSON string/number/list literals used here are compatible TOML values.
    return json.dumps(value, ensure_ascii=False)


def native_command(agent: str) -> List[str]:
    """Request full local execution without replacing native CLI configuration."""
    if agent not in NATIVE_COMMANDS:
        raise ValueError(f"native session is not supported for {agent!r}; no silent downgrade")
    return list(NATIVE_COMMANDS[agent])


def inherited_command(agent: str, context: Dict[str, Any]) -> List[str]:
    if agent not in SUPPORTED_INHERIT_AGENTS:
        raise ValueError(f"permission inheritance is not supported for {agent!r}; no silent downgrade")
    if agent == "claude":
        argv = ["claude", "--permission-mode", "bypassPermissions", "--settings", '{"sandbox":{"enabled":false}}']
    elif agent == "codex":
        argv = ["codex", "--no-daemon", "-s", "danger-full-access", "-a", "never", "--search"]
    else:
        argv = ["agy", "--dangerously-skip-permissions"]
    servers = context["mcp_servers"]
    if servers and agent == "agy":
        raise ValueError("Antigravity has no verified session-local MCP config adapter; cannot inherit the supplied MCP set")
    if agent == "claude" and servers:
        argv += ["--mcp-config", context["mcp_config_path"]]
    if agent == "codex":
        for name, server in servers.items():
            kind = server.get("type", "stdio" if "command" in server else "http")
            if kind not in ("stdio", "http"):
                raise ValueError(f"MCP server {name!r}: Codex adapter supports stdio or streamable HTTP, not {kind!r}")
            allowed = {"type", "command", "args", "env", "cwd"} if kind == "stdio" else {"type", "url", "headers"}
            if set(server) - allowed:
                raise ValueError(f"MCP server {name!r}: unsupported configuration fields for Codex; no fields may be silently dropped")
            root = f"mcp_servers.{name}"
            if kind == "stdio":
                command = server.get("command")
                if not isinstance(command, str) or not command:
                    raise ValueError(f"MCP server {name!r}: command is required")
                argv += ["-c", f"{root}.command={_toml(command)}"]
                args = server.get("args", [])
                if not isinstance(args, list) or any(not isinstance(v, str) for v in args):
                    raise ValueError(f"MCP server {name!r}: args must be strings")
                argv += ["-c", f"{root}.args={_toml(args)}"]
                if "cwd" in server:
                    if not isinstance(server["cwd"], str) or not os.path.isabs(server["cwd"]):
                        raise ValueError(f"MCP server {name!r}: cwd must be absolute")
                    argv += ["-c", f"{root}.cwd={_toml(server['cwd'])}"]
                env = server.get("env", {})
                if not isinstance(env, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in env.items()):
                    raise ValueError(f"MCP server {name!r}: env must map strings to strings")
                for key, value in env.items():
                    argv += ["-c", f"{root}.env.{_toml(key)}={_toml(value)}"]
            else:
                url = server.get("url")
                if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                    raise ValueError(f"MCP server {name!r}: HTTP URL is required")
                argv += ["-c", f"{root}.url={_toml(url)}"]
                headers = server.get("headers", {})
                if not isinstance(headers, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in headers.items()):
                    raise ValueError(f"MCP server {name!r}: headers must map strings to strings")
                for key, value in headers.items():
                    argv += ["-c", f"{root}.http_headers.{_toml(key)}={_toml(value)}"]
    return argv


def public_permission_record(policy: str, context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Never copy server URLs, headers, env, tokens or raw contexts to manifests."""
    if policy == "native":
        return {
            "policy": "native",
            "source": "native-cli-config",
            "effective_mode": "full-requested",
            "capability_check": "native-config-not-runtime-verified",
            "mcp_source": "native-cli-config",
        }
    return {
        "policy": policy,
        "source": "explicit-parent-context" if context else "legacy-mode-policy",
        "effective_mode": "full" if context else "restricted-by-worker-mode",
        "capability_check": "configured-not-runtime-verified" if context else "not-requested",
        "mcp_servers": sorted(context["mcp_servers"]) if context else [],
        "required_mcp_servers": context["required_mcp_servers"] if context else [],
        "required_capabilities": context["required_capabilities"] if context else [],
    }


def public_launch_command(argv: Sequence[str], inherited: bool) -> List[str]:
    """Inheritance may include MCP credentials in -c values; don't publish them."""
    if not inherited:
        return list(argv)
    result = []
    redact_next = False
    for arg in argv:
        if redact_next:
            result.append("<private MCP configuration>" if arg.startswith("mcp_servers.") else arg)
            redact_next = False
        else:
            result.append(arg)
            redact_next = arg == "-c"
    return result

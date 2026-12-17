#!/usr/bin/env python3
"""Shared runtime helpers for Codex lifecycle hooks."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

ALIASES = {
    "claude-code": "claude",
    "cc": "claude",
    "agy": "antigravity",
    "gemini": "antigravity",
    "oh-my-pi": "omp",
    "alam": "alma",
}

WRITE_TOOLS = {
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "replace",
    "delete_file",
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "create_file",
    "patch",
}

_PATCH_RE = re.compile(
    r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$|^\*\*\*\s+Move to:\s*(.+)$",
    re.M,
)


def canon_tool(name: Any) -> str:
    s = str(name or "").strip().casefold()
    return ALIASES.get(s, s)


def read_payload() -> Dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def payload_event(default: str = "unknown") -> str:
    return os.environ.get("BATON_HOOK_EVENT", default)


def session_id_from_payload(payload: Dict[str, Any]) -> str:
    for key in ("session_id", "sessionId", "conversation_id", "conversationId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def print_context(message: str, event_name: Optional[str] = None, *, also_stderr: bool = False) -> None:
    ev = event_name or payload_event()
    print(
        json.dumps(
            {"hookSpecificOutput": {"hookEventName": ev, "additionalContext": message}},
            ensure_ascii=False,
        )
    )
    if also_stderr and message:
        print(message, file=sys.stderr)


def print_universal_output(system_message: Optional[str] = None) -> None:
    """Emit Codex-compliant universal hook JSON (`continue` + optional `systemMessage`).

    Codex parses Stop / PreCompact / PostCompact stdout strictly with
    `#[serde(deny_unknown_fields)]`, rejecting plain text or `hookSpecificOutput`.
    """
    out: Dict[str, Any] = {"continue": True}
    if system_message:
        out["systemMessage"] = system_message
    print(json.dumps(out, ensure_ascii=False))


def find_baton_cli(hook_dir: pathlib.Path) -> str:
    candidates = [
        os.environ.get("BATON_BIN", ""),
        str(hook_dir / "../../bin/baton"),
        str(hook_dir / "../../../bin/baton"),
        os.path.expanduser("~/.local/bin/baton"),
        os.path.expanduser("~/.agent-baton/bin/baton"),
        shutil.which("baton") or "",
    ]
    for cand in candidates:
        if cand and os.path.exists(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


def extract_patch_paths(txt: str) -> List[str]:
    return [
        (m.group(1) or m.group(2)).strip()
        for m in _PATCH_RE.finditer(txt)
        if (m.group(1) or m.group(2) or "").strip()
    ]


def extract_cwd(payload: Dict[str, Any]) -> str:
    for key in ("cwd", "working_directory", "workingDirectory", "workdir", "project_dir", "projectDir"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for ckey in ("parameters", "tool_input", "toolInput", "input", "arguments", "args", "params"):
        sub = payload.get(ckey)
        if isinstance(sub, dict):
            for key in ("cwd", "working_directory", "workingDirectory", "workdir", "project_dir", "projectDir"):
                val = sub.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def extract_touched_paths(payload: Dict[str, Any]) -> List[str]:
    params: Any = {}
    for ckey in ("parameters", "tool_input", "toolInput", "input", "arguments", "args", "params"):
        cand = payload.get(ckey)
        if cand:
            params = cand
            break
    paths: List[str] = []
    if isinstance(params, str):
        try:
            parsed = json.loads(params)
            if isinstance(parsed, dict):
                params = parsed
            else:
                paths.extend(extract_patch_paths(params))
        except Exception:
            paths.extend(extract_patch_paths(params))
    if isinstance(params, dict):
        for key in ("path", "file_path", "file", "target", "target_file", "targetFile", "filepath", "filename", "notebook_path"):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        for pkey in ("patch", "diff", "input"):
            pval = params.get(pkey)
            if isinstance(pval, str) and "*** " in pval:
                paths.extend(extract_patch_paths(pval))
    return list(dict.fromkeys(x for x in paths if x))


def _is_meta_path(path: str) -> bool:
    p = path.rstrip("/")
    return p == "PROGRESS.md" or p == ".agent-baton" or p.startswith(".agent-baton/")


def _dir_for_git_hint(cwd: str) -> str:
    p = pathlib.Path(cwd or ".").expanduser()
    while not p.exists() and p != p.parent:
        p = p.parent
    return str(p if p.is_dir() else p.parent)


def _git_turn_state(root: str) -> Tuple[str, str, str]:
    try:
        gd_res = subprocess.run(
            ["git", "-C", root, "rev-parse", "--git-dir"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        if gd_res.returncode != 0 or not gd_res.stdout.strip():
            return "", "", ""
        gd = pathlib.Path(gd_res.stdout.strip())
        if not gd.is_absolute():
            gd = pathlib.Path(root) / gd
        head_res = subprocess.run(
            ["git", "-C", root, "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        has_head = head_res.returncode == 0
        expected_base = head_res.stdout.strip() if has_head else "UNBORN"
        br_res = subprocess.run(
            ["git", "-C", root, "branch", "--show-current"],
            capture_output=True, text=True, errors="replace", timeout=1.5,
        )
        branch = br_res.stdout.strip()
        if not branch and not has_head:
            sym = subprocess.run(
                ["git", "-C", root, "symbolic-ref", "--short", "HEAD"],
                capture_output=True, text=True, errors="replace", timeout=1.5,
            )
            branch = sym.stdout.strip()
        if not branch:
            branch = "DETACHED" if has_head else "main"
        return str(gd), branch, expected_base
    except Exception:
        return "", "", ""


def _turn_lock_matches(git_dir: str, branch: str, expected_base: str) -> bool:
    if not git_dir or not branch or not expected_base:
        return False
    lp = pathlib.Path(git_dir) / "baton-pre-turn.lock"
    if not lp.is_file():
        return False
    try:
        data = json.loads(lp.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("branch") == branch and data.get("base") == expected_base
    except Exception:
        return False


def _write_clean_turn_lock(git_dir: str, branch: str, expected_base: str) -> None:
    if not git_dir or not branch or not expected_base:
        return
    lp = pathlib.Path(git_dir) / "baton-pre-turn.lock"
    try:
        lp.write_text(
            json.dumps({"branch": branch, "base": expected_base, "kind": "clean"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.chmod(lp, 0o600)
        subprocess.run(
            ["git", "--git-dir", git_dir, "update-ref", "-d", f"refs/baton/pre-turn/{branch.strip('/') or 'main'}"],
            capture_output=True, text=True, errors="replace", timeout=1.0,
        )
    except Exception:
        pass


def _clear_turn_lock(root: str) -> None:
    if not root:
        return
    git_dir, _, _ = _git_turn_state(root)
    if not git_dir:
        return
    try:
        (pathlib.Path(git_dir) / "baton-pre-turn.lock").unlink(missing_ok=True)
    except OSError:
        pass


def _capture_turn_lock(root: str):
    if not root:
        return None
    git_dir, _, _ = _git_turn_state(root)
    if not git_dir:
        return None
    lp = pathlib.Path(git_dir) / "baton-pre-turn.lock"
    try:
        if lp.is_file():
            return lp, lp.read_bytes()
    except OSError:
        pass
    return None


def _restore_turn_lock(saved) -> None:
    if not saved:
        return
    lp, data = saved
    try:
        lp.write_bytes(data)
        os.chmod(lp, 0o600)
    except OSError:
        pass


def git_repo_state(cwd: str, *, timeout: float = 2.0) -> Tuple[str, str, str, int]:
    try:
        start_dir = _dir_for_git_hint(cwd)
        rv = subprocess.run(
            ["git", "-C", start_dir, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=timeout,
        )
        if rv.returncode != 0 or not rv.stdout.strip():
            return ("", "", "", 0)
        root = rv.stdout.strip()
        head = subprocess.run(
            ["git", "-C", root, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=timeout,
        ).stdout.strip()
        branch = subprocess.run(
            ["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=timeout,
        ).stdout.strip()
        st_out = subprocess.run(
            ["git", "-C", root, "-c", "core.quotepath=false", "status", "--porcelain"],
            capture_output=True, text=True, timeout=timeout,
        ).stdout
        dirty = sum(
            1 for ln in st_out.splitlines()
            if len(ln) > 3 and not _is_meta_path(ln[3:].split(" -> ")[-1])
        )
        return (root, branch, head, dirty)
    except Exception:
        return ("", "", "", 0)


def write_last_anchor(
    root: str,
    payload: Dict[str, Any],
    event_name: str,
    branch: str,
    head: str,
    dirty_count: int,
    auto_cp: Optional[Dict[str, Any]] = None,
) -> None:
    anchor_dir = pathlib.Path(root) / ".agent-baton"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(anchor_dir, 0o700)
    except OSError:
        pass
    anchor: Dict[str, Any] = {
        "tool": os.environ.get("BATON_TOOL") or payload.get("tool") or "codex",
        "event": event_name,
        "ts": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "session_id": session_id_from_payload(payload),
        "branch": branch,
        "git_head": head,
        "head": head,
        "dirty_count": dirty_count,
    }
    if auto_cp:
        anchor["auto_checkpoint"] = auto_cp.get("ref") or auto_cp.get("commit")
        anchor["auto_checkpoint_sha"] = auto_cp.get("commit")
    target = anchor_dir / "last-anchor.json"
    fd, tmp = tempfile.mkstemp(prefix=".last-anchor-", suffix=".tmp", dir=str(anchor_dir))
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(anchor, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _check_pre_tool_lease(
    cli: str,
    project_dir: str,
    touched_list: List[str],
    cur_tool: str,
    cur_session: str,
) -> str:
    if not cli:
        return "NONE"
    project = pathlib.Path(project_dir).expanduser().resolve()
    result = subprocess.run(
        [cli, "status", str(project), "--json"],
        capture_output=True, text=True, env=dict(os.environ), timeout=5,
    )
    if result.returncode != 0:
        return "NONE"
    data = json.loads(result.stdout or "{}")
    leases = data.get("active_leases") or []
    if not leases:
        return "NONE"

    root = pathlib.Path(data.get("project") or str(project)).resolve()
    outside = object()

    def resolve_rel(raw_path: str) -> Any:
        tp = pathlib.Path(raw_path).expanduser()
        tp_res = tp.resolve() if tp.is_absolute() else (project / tp).resolve()
        try:
            rel = str(tp_res.relative_to(root))
            return pathlib.PurePosixPath(rel.casefold())
        except ValueError:
            return outside

    if touched_list:
        resolved = [resolve_rel(t) for t in touched_list]
        rel_paths: List[Any] = [rp for rp in resolved if rp is not outside]
        if not rel_paths:
            return "OUTSIDE"
    else:
        rel_paths = [None]

    def overlaps_one(lfiles: List[str], rel_p: Any) -> bool:
        if not lfiles or rel_p is None:
            return True
        for lf in lfiles:
            lp = pathlib.PurePosixPath(str(lf).casefold())
            if rel_p == lp or rel_p in lp.parents or lp in rel_p.parents:
                return True
        return False

    same_tool_leases = [l for l in leases if canon_tool(l.get("tool")) == cur_tool]

    def is_other_owner(lease: Dict[str, Any]) -> bool:
        lt = canon_tool(lease.get("tool"))
        ls = str(lease.get("session_id") or "").strip()
        if lt != cur_tool:
            return True
        if cur_session:
            return bool(ls and ls != cur_session)
        # Caller omitted session_id: only assume ownership when at most one lease exists for cur_tool.
        if ls and len(same_tool_leases) > 1:
            return True
        return False

    for rel_p in rel_paths:
        for lease in leases:
            if is_other_owner(lease) and overlaps_one(lease.get("files") or [], rel_p):
                return f"CONFLICT:{lease.get('tool', '')}:{lease.get('session_id', '')}"

    if all(any(not is_other_owner(l) and overlaps_one(l.get("files") or [], rp) for l in leases) for rp in rel_paths):
        return "ACTIVE"
    return "NONE"


def _load_push_gate(hook_dir: pathlib.Path):
    """Load the sibling agent-layer push gate without touching sys.path."""
    module_path = hook_dir.parent / "agent_push_gate.py"
    if not module_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("baton_agent_push_gate", module_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _push_gate_check(hook_dir: pathlib.Path, payload: Dict[str, Any], *, host: Optional[str] = None) -> Tuple[bool, str, str]:
    """Return (handled, allowed, reason) for shell commands and protected writes."""
    fallback_cwd = extract_cwd(payload) or os.environ.get("BATON_PROJECT") or os.getcwd()
    try:
        gate = _load_push_gate(hook_dir)
        if gate is None:
            # Fail-closed when the sibling gate module is missing and payload looks like a command/write.
            raw_s = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)
            if re.search(r"\b(?:push|send-pack|sync-git|push-gate\.json)\b", raw_s, re.I):
                return True, False, "baton: 缺失 agent_push_gate.py，已按 fail-closed 策略阻止疑似推送或门禁篡改操作"
            return False, True, ""
        if hasattr(gate, "check_payload"):
            try:
                allowed, reason = gate.check_payload(payload, fallback_cwd=fallback_cwd, host=host)
            except TypeError:
                allowed, reason = gate.check_payload(payload, fallback_cwd=fallback_cwd)
        else:
            cmd = gate.extract_command(payload) if hasattr(gate, "extract_command") else ""
            if not cmd:
                return False, True, ""
            allowed, reason = gate.check(cmd, fallback_cwd)
        return True, bool(allowed), str(reason or "")
    except Exception:
        # A broken gate must not silently disable a security control.
        return True, False, "baton: 推送门禁加载或执行失败，已按保守策略阻止推送"

def run_pre_tool_use(hook_dir: pathlib.Path) -> int:
    payload = read_payload()
    cur_tool = canon_tool(os.environ.get("BATON_TOOL") or "codex")
    handled, gate_allowed, gate_reason = _push_gate_check(hook_dir, payload, host=cur_tool)
    if handled and not gate_allowed:
        print_context(gate_reason, "PreToolUse", also_stderr=True)
        return 2
    tool = str(payload.get("tool") or payload.get("tool_name") or payload.get("toolName") or "").strip().lower()
    if tool not in WRITE_TOOLS:
        return 0
    project_dir = extract_cwd(payload) or os.environ.get("BATON_PROJECT") or os.getcwd()
    cur_session = session_id_from_payload(payload)
    touched_list = extract_touched_paths(payload)
    cli = find_baton_cli(hook_dir)
    if not handled and cli and os.environ.get("BATON_AUTO_CHECKPOINT") != "0":
        hint_target = str(touched_list[0] if touched_list else project_dir)
        if not os.path.isabs(hint_target):
            hint_target = os.path.normpath(os.path.join(project_dir, hint_target))
        root, _, _, dirty_count = git_repo_state(hint_target, timeout=1.5)
        if root:
            git_dir, branch, expected_base = _git_turn_state(root)
            if not _turn_lock_matches(git_dir, branch, expected_base):
                if dirty_count > 0:
                    _maybe_auto_checkpoint(cli, root, "PreToolUse", payload, dirty_count, timeout=2.0, phase="pre-turn")
                else:
                    _write_clean_turn_lock(git_dir, branch, expected_base)
    try:
        state = _check_pre_tool_lease(cli, project_dir, touched_list, cur_tool, cur_session)
    except Exception:
        state = "NONE"

    strict = os.environ.get("BATON_STRICT_LEASE", "0") == "1"
    if state == "OUTSIDE":
        return 0
    if state == "ACTIVE":
        print_context("baton: write tool invoked; verify lease covers touched files.", "PreToolUse")
        return 0
    if state.startswith("CONFLICT:"):
        owner = state[len("CONFLICT:"):]
        msg = f"baton: lease conflict — active lease held by {owner}"
        if strict:
            print_context(f"{msg}\nbaton: blocked by strict lease policy (cross-tool conflict)", "PreToolUse", also_stderr=True)
            return 2
        print_context(msg, "PreToolUse")
        return 0
    msg = "baton: no active lease for write tool"
    if strict:
        print_context(f"{msg}\nbaton: blocked by strict lease policy", "PreToolUse", also_stderr=True)
        return 2
    print_context(msg, "PreToolUse")
    return 0


def run_post_tool_use(hook_dir: pathlib.Path) -> int:
    payload = read_payload()
    tool = str(payload.get("tool") or payload.get("tool_name") or payload.get("toolName") or "").strip().lower()
    if tool and tool not in WRITE_TOOLS:
        return 0
    touched = extract_touched_paths(payload)
    if not touched:
        return 0
    cli = find_baton_cli(hook_dir)
    if not cli:
        return 0
    cur_tool = canon_tool(os.environ.get("BATON_TOOL") or "codex")
    cur_session = session_id_from_payload(payload)
    proj = extract_cwd(payload) or os.environ.get("BATON_PROJECT") or "."

    for file_p in touched:
        wb_cmd = [cli, "workbench", "--tool", cur_tool, f"--file={file_p}", "--summary", f"{cur_tool} touched file: {file_p}"]
        if cur_session:
            wb_cmd.extend(["--session", cur_session])
        try:
            res = subprocess.run(wb_cmd, capture_output=True, text=True, timeout=5)
            if res.stdout.strip():
                print(res.stdout.strip())
        except Exception:
            pass

        ld_cmd = [
            cli, "lease-drift", "--project", proj, "--tool", cur_tool,
            f"--file={file_p}", "--summary", f"PostToolUse touched file: {file_p}",
        ]
        if cur_session:
            ld_cmd.extend(["--session", cur_session])
        try:
            drift = subprocess.run(ld_cmd, capture_output=True, text=True, timeout=5)
            if "lease drift" in drift.stdout:
                print(f"baton: lease drift detected for {file_p}")
        except Exception:
            pass
    return 0


def _maybe_auto_checkpoint(
    cli: Optional[str],
    root: str,
    ev_name: str,
    payload: Dict[str, Any],
    dirty_count: int,
    *,
    timeout: float = 8.0,
    phase: str = "post-turn",
) -> Optional[Dict[str, Any]]:
    if not cli or not root or dirty_count <= 0 or os.environ.get("BATON_AUTO_CHECKPOINT") == "0":
        return None
    cur_tool = canon_tool(os.environ.get("BATON_TOOL") or "codex")
    cur_session = session_id_from_payload(payload)
    cmd = [
        cli, "checkpoint", "--project", root, "--tool", cur_tool,
        "--mode", "ref", "--auto", "--phase", phase, "--summary", f"auto {phase} checkpoint on {ev_name}", "--json",
    ]
    if cur_session:
        cmd.extend(["--session", cur_session])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            if isinstance(data, dict) and data.get("committed"):
                return data
    except Exception:
        pass
    return None


def run_anchor_hook(hook_dir: pathlib.Path, default_event: str) -> int:
    payload = read_payload()
    ev_name = str(payload.get("hook_event_name") or payload.get("event") or default_event)
    cwd = extract_cwd(payload) or os.environ.get("BATON_PROJECT") or os.getcwd()
    is_session_end = default_event == "session_end"
    git_timeout = 0.8 if is_session_end else 2.0
    cp_timeout = 1.5 if is_session_end else 8.0

    root, branch, head, dirty_count = git_repo_state(str(cwd), timeout=git_timeout)
    cli = find_baton_cli(hook_dir)
    if is_session_end and root:
        # Codex clamps SessionEnd to <= 3s: persist last-anchor first so teardown never loses it.
        try:
            write_last_anchor(root, payload, ev_name, branch, head, dirty_count)
        except Exception:
            pass
    # PreCompact happens mid-turn: the post-turn checkpoint must not clear the
    # active pre-turn lock, or the next write would replace the turn baseline.
    keep_lock = default_event == "pre_compact"
    saved_lock = _capture_turn_lock(root) if (keep_lock and root) else None
    auto_cp = _maybe_auto_checkpoint(cli, root, ev_name, payload, dirty_count, timeout=cp_timeout)
    if saved_lock is not None:
        _restore_turn_lock(saved_lock)
    if root and default_event in ("stop", "session_end"):
        _clear_turn_lock(root)
    if root and (not is_session_end or auto_cp):
        try:
            write_last_anchor(root, payload, ev_name, branch, head, dirty_count, auto_cp=auto_cp)
        except Exception:
            pass
    if default_event == "pre_compact":
        msg = f"baton: {ev_name} context captured; run baton status and baton checkpoints before continuing."
        if auto_cp:
            msg = f"baton: auto ref-checkpoint saved {auto_cp.get('ref')} ({auto_cp.get('commit')})\n" + msg
        print_universal_output(msg)
        return 0

    if is_session_end:
        if auto_cp:
            print_universal_output(f"baton: auto ref-checkpoint saved {auto_cp.get('ref')} ({auto_cp.get('commit')}).")
        else:
            print_universal_output()
        return 0

    warnings: List[str] = []
    if cli and root:
        try:
            st = json.loads(subprocess.run([cli, "status", root, "--json"], capture_output=True, text=True, timeout=8).stdout or "{}")
            leases = st.get("active_leases") or []
            if leases:
                warnings.append(f"baton: WARNING {len(leases)} active lease(s) still open; run baton finish or baton handoff before ending.")
        except Exception:
            pass
    if auto_cp:
        warnings.append(f"baton: auto ref-checkpoint saved {auto_cp.get('ref')} ({auto_cp.get('commit')}).")
    if dirty_count > 0:
        warnings.append(f"baton: WARNING {dirty_count} uncheckpointed modified file(s); run baton checkpoint before stopping.")
    print_universal_output("\n".join(warnings) if warnings else None)
    return 0


def run_post_compact(hook_dir: pathlib.Path) -> int:
    payload = read_payload()
    ev_name = str(payload.get("hook_event_name") or payload.get("event") or "post_compact")
    cwd = extract_cwd(payload) or os.environ.get("BATON_PROJECT") or os.getcwd()
    root, _, _, _ = git_repo_state(str(cwd))
    root = root or str(cwd)
    parts = [f"baton: {ev_name} context captured; run baton status and baton checkpoints before continuing."]
    anchor_file = pathlib.Path(root) / ".agent-baton" / "last-anchor.json"
    if anchor_file.exists():
        try:
            anc = json.loads(anchor_file.read_text(encoding="utf-8"))
            parts.append(
                f"last-anchor: tool={anc.get('tool', '?')} session={anc.get('session_id', '?')} "
                f"head={anc.get('git_head', '?')} dirty={anc.get('dirty_count', '?')}"
            )
        except Exception:
            pass
    cli = find_baton_cli(hook_dir)
    if cli and root:
        try:
            st = json.loads(subprocess.run([cli, "status", root, "--json"], capture_output=True, text=True, timeout=8).stdout or "{}")
            leases = st.get("active_leases") or []
            handoffs = st.get("pending_handoffs") or []
            if leases:
                parts.append("active-leases: " + ", ".join(f"{l.get('tool', '?')}:{l.get('session_id', '?')}" for l in leases[:3]))
            if handoffs:
                parts.append("pending-handoffs: " + ", ".join(f"{h.get('handoff_id', '?')}({h.get('summary', '')})" for h in handoffs[:3]))
        except Exception:
            pass
    print_universal_output("\n".join(parts))
    return 0


def main(argv: List[str]) -> int:
    if len(argv) < 2:
        return 0
    mode = argv[1]
    hook_dir = pathlib.Path(__file__).resolve().parent
    if mode == "pre_tool_use":
        return run_pre_tool_use(hook_dir)
    if mode == "post_tool_use":
        return run_post_tool_use(hook_dir)
    if mode == "post_compact":
        return run_post_compact(hook_dir)
    if mode in ("pre_compact", "stop", "session_end"):
        return run_anchor_hook(hook_dir, mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

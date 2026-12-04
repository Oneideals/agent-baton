"""Multi-CLI fleet orchestration & context linking over herdr-core (`hc`) + Agent Baton.

Design principles:
1. Real interactive PTYs in the background (`hc run --bg`), zero unwanted windows/tabs,
   yet attachable (`hc attach`) and steerable (`hc send`) at any moment.
2. Context linking via a shared, token-lean `brief.md` (goal + file:line pointers +
   project memories from `baton recall` + git baseline) and deterministic literal
   parent terminal IDs (avoiding the `$HC_TERMINAL_ID` self-send trap in templates).
3. Zero-collision parallel writes via macOS APFS CoW clones (`cp -cR`, preserving
   `.env`, `node_modules`, and uncommitted baseline edits in <100ms) with `git worktree`
   fallback, plus safe backup-first patch application (`baton fleet apply`).
4. Context-bloat protection: workers write full findings to `workers/<name>.md` and
   return bounded summaries (`<= 1200` chars) to the coordinator.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from baton_core import Store, atomic_write, now_utc

SUPPORTED_AGENTS: Dict[str, Dict[str, str]] = {
    "claude": {
        "template": "fleet-claude",
        "command": "claude --dangerously-skip-permissions",
        "description": "Fleet worker running Claude Code interactively with OSC 7501 status.",
    },
    "codex": {
        "template": "fleet-codex",
        "command": "codex --no-daemon --dangerously-bypass-approvals-and-sandbox --dangerously-bypass-hook-trust",
        "description": "Fleet worker running Codex CLI (--no-daemon required inside hc).",
    },
    "agy": {
        "template": "fleet-agy",
        "command": "agy --dangerously-skip-permissions",
        "description": "Fleet worker running Antigravity CLI interactively.",
    },
    "grok": {
        "template": "fleet-grok",
        "command": "grok --always-approve",
        "description": "Fleet worker running Grok CLI interactively.",
    },
    "pi": {
        "template": "fleet-pi",
        "command": "pi",
        "description": "Fleet worker running Pi coding agent interactively.",
    },
    "omp": {
        "template": "fleet-omp",
        "command": "omp --auto-approve",
        "description": "Fleet worker running Oh My Pi (omp) interactively.",
    },
}

AGENT_ALIASES: Dict[str, str] = {
    "claude-code": "claude",
    "cc": "claude",
    "antigravity": "agy",
    "gemini": "agy",
    "oh-my-pi": "omp",
}

SKIP_CLONE_ENTRIES = {".agent-baton", ".alma-snapshots", ".worktrees"}
SUMMARY_CHAR_CAP = 1200
SAFE_NAME_RE = re.compile(r"[^a-z0-9_-]+")


def resolve_agent_name(raw: str) -> str:
    key = (raw or "").strip().lower()
    key = AGENT_ALIASES.get(key, key)
    if key not in SUPPORTED_AGENTS:
        valid = ", ".join(sorted(SUPPORTED_AGENTS))
        raise ValueError(f"unsupported fleet agent {raw!r}; expected one of: {valid}")
    return key


def sanitize_slug(raw: str, max_len: int = 18) -> str:
    cleaned = SAFE_NAME_RE.sub("-", (raw or "").strip().lower()).strip("-_")
    return (cleaned or "w")[:max_len]


def parse_worker_spec(spec: str, index: int) -> Dict[str, str]:
    """Parse `<cli>:<ro|rw>:<task>` or `<name>:<cli>:<ro|rw>:<task>`."""
    text = (spec or "").strip()
    if not text:
        raise ValueError("empty --worker specification")
    parts4 = text.split(":", 3)
    if len(parts4) == 4:
        cand_cli = parts4[1].strip().lower()
        cand_mode = parts4[2].strip().lower()
        if (cand_cli in SUPPORTED_AGENTS or cand_cli in AGENT_ALIASES) and cand_mode in ("ro", "rw"):
            name = sanitize_slug(parts4[0], max_len=16)
            agent = resolve_agent_name(cand_cli)
            task = parts4[3].strip()
            if not task:
                raise ValueError(f"worker {name!r} has an empty task")
            return {"name": name, "agent": agent, "mode": cand_mode, "task": task}

    parts3 = text.split(":", 2)
    if len(parts3) == 3:
        cand_cli, cand_mode, task = parts3[0].strip(), parts3[1].strip().lower(), parts3[2].strip()
        if cand_mode not in ("ro", "rw"):
            raise ValueError(f"invalid worker mode {cand_mode!r} in {spec!r}; expected 'ro' or 'rw'")
        agent = resolve_agent_name(cand_cli)
        if not task:
            raise ValueError(f"worker #{index} ({agent}) has an empty task")
        name = sanitize_slug(f"w{index}-{agent}", max_len=16)
        return {"name": name, "agent": agent, "mode": cand_mode, "task": task}

    raise ValueError(
        f"invalid --worker format {spec!r}; expected '<cli>:<ro|rw>:<task>' or '<name>:<cli>:<ro|rw>:<task>'"
    )


def find_hc_bin() -> str:
    override = os.environ.get("BATON_HC_BIN")
    if override:
        return override
    found = shutil.which("hc")
    if found:
        return found
    fallback = pathlib.Path.home() / ".local" / "bin" / "hc"
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError("cannot find `hc` (herdr-core CLI) in PATH or ~/.local/bin/hc")


def hc_templates_dir() -> pathlib.Path:
    override = os.environ.get("BATON_HC_TEMPLATES_DIR")
    if override:
        return pathlib.Path(override).expanduser()
    return pathlib.Path.home() / ".config" / "herdr-core" / "templates"


def ensure_hc_templates(templates_dir: Optional[pathlib.Path] = None) -> List[str]:
    """Ensure the 6 `fleet-*` templates exist and fix any self-sending `$HC_TERMINAL_ID` bug."""
    tdir = templates_dir or hc_templates_dir()
    tdir.mkdir(parents=True, exist_ok=True)
    touched: List[str] = []

    # 1. Repair pre-existing built-in role templates if they contain the self-send bug
    buggy_tail = '`hc send $HC_TERMINAL_ID "<your report>"`'
    fixed_tail = (
        '`PARENT_ID=$(hc get "$HC_TERMINAL_ID" --json | python3 -c '
        '\'import json,sys; print(json.load(sys.stdin).get("parent") or "")\'); '
        '[ -n "$PARENT_ID" ] && hc send "$PARENT_ID" "<your report>"`'
    )
    for md_file in sorted(tdir.glob("*.md")):
        if md_file.name.startswith("fleet-"):
            continue
        try:
            txt = md_file.read_text(encoding="utf-8")
        except OSError:
            continue
        if buggy_tail in txt:
            atomic_write(md_file, txt.replace(buggy_tail, fixed_tail), mode=0o644)
            touched.append(f"repaired:{md_file.name}")

    # 2. Materialize clean, minimal fleet-<agent>.md templates
    for agent_key, meta in SUPPORTED_AGENTS.items():
        tname = meta["template"]
        tpath = tdir / f"{tname}.md"
        body = "\n".join([
            "---",
            f"name: {tname}",
            f"description: {meta['description']}",
            f"command: {meta['command']}",
            "---",
            "",
            f"You are a focused `{agent_key}` worker in a coordinated multi-agent Baton Fleet run.",
            "",
            "Hard rules:",
            "- Read the shared `brief.md` file referenced in your prompt first to understand global context and constraints.",
            "- Respect your assigned access mode (`READ-ONLY` vs `READ-WRITE`). Never run `git push`, `git reset --hard`, or spawn nested fleets.",
            "- Write your complete technical findings, root-cause evidence (`file:line`), and verification output to your assigned report file.",
            "- Keep your final terminal callback concise (<= 200 words) and send it to the exact literal parent terminal address given in your task.",
            "",
        ])
        existing = tpath.read_text(encoding="utf-8") if tpath.exists() else None
        if existing != body:
            atomic_write(tpath, body, mode=0o644)
            touched.append(f"installed:{tpath.name}")

    return touched


class FleetManager:
    def __init__(self, store: Store) -> None:
        self.store = store

    def _fleets_dir(self, project: pathlib.Path) -> pathlib.Path:
        return project / ".agent-baton" / "fleets"

    def _run_dir(self, project: pathlib.Path, run_id: str) -> pathlib.Path:
        if not run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
            raise ValueError(f"invalid fleet run_id: {run_id!r}")
        fdir = self._fleets_dir(project).resolve()
        rdir = (fdir / run_id).resolve()
        if not rdir.is_relative_to(fdir):
            raise ValueError(f"invalid fleet run_id: {run_id!r}")
        return rdir

    def resolve_run_id(self, project: pathlib.Path, run_id: Optional[str] = None) -> str:
        if run_id:
            return run_id.strip()
        latest_file = self._fleets_dir(project) / "latest"
        if latest_file.is_file():
            val = latest_file.read_text(encoding="utf-8").strip()
            if val:
                return val
        raise FileNotFoundError("no fleet run found for this project (pass <run-id> or run `baton fleet dispatch` first)")

    def load_manifest(self, project: pathlib.Path, run_id: Optional[str] = None) -> Dict[str, Any]:
        rid = self.resolve_run_id(project, run_id)
        mpath = self._run_dir(project, rid) / "manifest.json"
        if not mpath.is_file():
            raise FileNotFoundError(f"fleet manifest not found for {rid}: {mpath}")
        return json.loads(mpath.read_text(encoding="utf-8"))

    def save_manifest(self, project: pathlib.Path, manifest: Dict[str, Any]) -> pathlib.Path:
        rdir = self._run_dir(project, manifest["run_id"])
        rdir.mkdir(parents=True, exist_ok=True)
        return atomic_write(rdir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", mode=0o600)

    def _hc_json(self, args: Sequence[str], timeout: int = 30, check: bool = True) -> Any:
        hc = find_hc_bin()
        if args and "--json" not in args:
            cmd = [hc, args[0], "--json", *args[1:]]
        else:
            cmd = [hc, *args]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if check and res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"hc {' '.join(args[:2])} failed (rc={res.returncode}): {detail}")
        out = (res.stdout or "").strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out, "returncode": res.returncode}

    def _hc_text(self, args: Sequence[str], timeout: int = 15) -> str:
        hc = find_hc_bin()
        res = subprocess.run([hc, *args], capture_output=True, text=True, timeout=timeout)
        return (res.stdout or "").strip()

    @staticmethod
    def _git(project: pathlib.Path, *args: str, env: Optional[Dict[str, str]] = None, timeout: int = 30) -> subprocess.CompletedProcess:
        run_env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        if env:
            run_env.update(env)
        return subprocess.run(
            ["git", "-C", str(project), *args],
            capture_output=True,
            text=True,
            env=run_env,
            timeout=timeout,
        )

    def _porcelain_snapshot(self, project: pathlib.Path) -> List[str]:
        res = self._git(project, "status", "--porcelain=v1", "-uall")
        if res.returncode != 0:
            return []
        lines = []
        for raw in res.stdout.splitlines():
            if not raw.strip():
                continue
            path_part = raw[3:].strip()
            if (path_part.startswith(".agent-baton") or path_part == "PROGRESS.md" or
                "__pycache__/" in path_part or path_part.endswith((".pyc", ".pyo", ".DS_Store")) or
                path_part.startswith((".pytest_cache/", ".mypy_cache/", ".ruff_cache/"))):
                continue
            lines.append(raw)
        return lines

    def _create_rw_sandbox(
        self,
        project: pathlib.Path,
        sandbox_dir: pathlib.Path,
        isolation: str,
    ) -> Tuple[str, str]:
        """Create an isolated writable checkout and return `(actual_isolation, baseline_sha)`."""
        head_check = self._git(project, "rev-parse", "--verify", "HEAD")
        if head_check.returncode != 0:
            raise ValueError("RW sandbox requires at least one commit in the repository (HEAD is unborn)")

        dot_git = project / ".git"
        is_linked_worktree = dot_git.is_file()
        sandbox_dir.parent.mkdir(parents=True, exist_ok=True)
        chosen = isolation

        # CRITICAL: If `project` is itself a linked git worktree, `.git` is a pointer file
        # (`gitdir: .../.git/worktrees/<name>`). Raw `cp -cR` of that `.git` file would make
        # the sandbox share and corrupt the host worktree's HEAD and index! In that case we
        # MUST allocate an independent git worktree first, then CoW-copy working files over it.
        if is_linked_worktree:
            wt_res = self._git(project, "worktree", "add", "--detach", str(sandbox_dir), "HEAD", timeout=60)
            if wt_res.returncode != 0:
                raise RuntimeError(f"git worktree add failed for linked worktree: {wt_res.stderr.strip()}")
            chosen = "worktree"
            overlay_entries = [
                project / name
                for name in os.listdir(project)
                if name not in SKIP_CLONE_ENTRIES and name != ".git"
            ]
            if overlay_entries:
                cp_res = subprocess.run(
                    ["/bin/cp", "-cR", *[str(e) for e in overlay_entries], str(sandbox_dir) + "/"],
                    capture_output=True, text=True, timeout=60,
                )
                if cp_res.returncode != 0:
                    for item in overlay_entries:
                        dst_item = sandbox_dir / item.name
                        if item.is_dir() and not item.is_symlink():
                            shutil.copytree(item, dst_item, symlinks=True, dirs_exist_ok=True)
                        else:
                            shutil.copy2(item, dst_item, follow_symlinks=False)
        else:
            if chosen in ("auto", "cow"):
                entries = [
                    project / name
                    for name in os.listdir(project)
                    if name not in SKIP_CLONE_ENTRIES
                ]
                sandbox_dir.mkdir(parents=True, exist_ok=True)
                if entries:
                    cp_res = subprocess.run(
                        ["/bin/cp", "-cR", *[str(e) for e in entries], str(sandbox_dir) + "/"],
                        capture_output=True, text=True, timeout=60,
                    )
                    if cp_res.returncode == 0:
                        chosen = "cow"
                    elif isolation == "cow":
                        shutil.rmtree(sandbox_dir, ignore_errors=True)
                        raise RuntimeError(f"APFS CoW clone (`cp -cR`) failed: {cp_res.stderr.strip()}")
                    else:
                        shutil.rmtree(sandbox_dir, ignore_errors=True)
                        chosen = "worktree"
                else:
                    chosen = "cow"

            if chosen == "worktree":
                wt_res = self._git(project, "worktree", "add", "--detach", str(sandbox_dir), "HEAD", timeout=60)
                if wt_res.returncode != 0:
                    raise RuntimeError(f"git worktree add failed: {wt_res.stderr.strip()}")
                # Overlay dirty/untracked working tree files (excluding .git and baton metadata)
                for name in os.listdir(project):
                    if name in SKIP_CLONE_ENTRIES or name == ".git":
                        continue
                    src_item = project / name
                    dst_item = sandbox_dir / name
                    if src_item.is_dir() and not src_item.is_symlink():
                        shutil.copytree(src_item, dst_item, symlinks=True, dirs_exist_ok=True)
                    else:
                        shutil.copy2(src_item, dst_item, follow_symlinks=False)

        # Record a deterministic local baseline commit inside the sandbox (filtering sensitive files first)
        # so pre-dispatch dirty edits are cleanly separated from the worker's own delta!
        iso_env = dict(
            os.environ,
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="baton-fleet",
            GIT_AUTHOR_EMAIL="fleet@local",
            GIT_COMMITTER_NAME="baton-fleet",
            GIT_COMMITTER_EMAIL="fleet@local",
        )
        self._git(sandbox_dir, "add", "-A", env=iso_env)
        self.store.filter_staged_sensitive_files(sandbox_dir, iso_env, timeout=15)
        self._git(sandbox_dir, "commit", "--allow-empty", "-qm", "wip(fleet-base): pre-dispatch baseline", env=iso_env)
        head_res = self._git(sandbox_dir, "rev-parse", "--verify", "HEAD", env=iso_env)
        if head_res.returncode != 0:
            raise RuntimeError(f"failed to resolve sandbox HEAD: {head_res.stderr.strip()}")
        return chosen, head_res.stdout.strip()

    def _build_brief_markdown(
        self,
        project: pathlib.Path,
        run_id: str,
        goal: str,
        context_files: Sequence[str],
        notes: Sequence[str],
        workers: Sequence[Dict[str, Any]],
    ) -> str:
        facts = self.store.git_facts(project)
        memories = self.store.recall(project=project, limit=5)

        lines = [
            f"# Baton Fleet Context Brief — `{run_id}`",
            "",
            f"- **Project Root**: `{project}`",
            f"- **Git Branch / HEAD**: `{facts.get('branch') or 'HEAD'}` @ `{(facts.get('head') or '')[:10]}` (`{facts.get('state', 'unknown')}`)",
            f"- **Created At**: `{now_utc()}`",
            "",
            "## 1. Overall Goal",
            "",
            goal.strip(),
            "",
        ]

        if context_files:
            lines.extend(["## 2. Key File & Line References (Read on demand — do not guess)", ""])
            for cf in context_files:
                lines.append(f"- `{cf}`")
            lines.append("")

        if notes:
            lines.extend(["## 3. Explicit Constraints & Notes", ""])
            for n in notes:
                lines.append(f"- {n}")
            lines.append("")

        if memories:
            lines.extend(["## 4. Active Project Memories (`baton recall`)", ""])
            for m in memories:
                m_key = m.get("memory_key") or m.get("key") or ""
                m_txt = m.get("summary") or m.get("text") or ""
                lines.append(f"- **[{m.get('category', 'note')}]** `{m_key}`: {m_txt}")
            lines.append("")

        lines.extend(["## 5. Sibling Workers in This Fleet Run", ""])
        for w in workers:
            lines.append(f"- `{w['name']}` (`{w['agent']}`, `{w['mode'].upper()}`): {w['task']}")
        lines.append("")
        return "\n".join(lines) + "\n"

    @staticmethod
    def _build_worker_prompt(
        *,
        run_id: str,
        worker: Dict[str, Any],
        brief_path: pathlib.Path,
        report_path: pathlib.Path,
        parent_addr: str,
        working_dir: pathlib.Path,
    ) -> str:
        mode_rule = (
            "READ-ONLY MODE: Do NOT create, edit, or delete any repository files (except writing your assigned report file below)."
            if worker["mode"] == "ro"
            else f"READ-WRITE SANDBOX MODE: You are inside an isolated sandbox `{working_dir}`. Implement the requested change, run the relevant tests to verify, and leave edits cleanly in this sandbox (do NOT git push)."
        )
        return (
            f"[Baton Fleet Run {run_id} | Worker: {worker['name']} ({worker['agent']})]\n"
            f"1. First read the shared context brief: `{brief_path}`\n"
            f"2. Mode constraint: {mode_rule}\n"
            f"3. Your specific assignment:\n{worker['task']}\n\n"
            f"4. Deliverable contract (MANDATORY):\n"
            f"   a) Write your full detailed report (findings, `file:line` evidence, commands/tests run, risks) to:\n"
            f"      `{report_path}`\n"
            f"   b) When finished (or if blocked on an unresolvable ambiguity), notify the coordinator terminal `{parent_addr}` with a <=180-word summary:\n"
            f"      `hc send {shlex.quote(parent_addr)} \"[fleet:{run_id}:{worker['name']}] <1-paragraph verdict + report path>\"`\n"
        )

    @staticmethod
    def _detect_folder_trust_keys(screen: str) -> Optional[List[str]]:
        """Detect initial folder-trust prompt across Claude/Codex/Grok/AGY and return keys to accept."""
        if not screen:
            return None
        lower = screen.lower()
        if not any(tok in lower for tok in (
            "trust this folder",
            "trust the contents of this directory",
            "trust the files in this folder",
            "trust this directory",
        )):
            return None
        # Grok Build uses `y` / `n` hotkeys without an arrow cursor: `Yes, proceed   y`
        if re.search(r"yes,\s*proceed\s+y\b", lower):
            return ["y"]
        # Determine cursor row vs Yes/Trust row so we move `up` or `down` accurately
        lines = screen.splitlines()
        no_cursor_idx: Optional[int] = None
        yes_row_idx: Optional[int] = None
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if re.search(r"\b(?:yes,\s*proceed|trust\s+and\s+continue|yes,\s*trust)\b", stripped, re.I):
                if yes_row_idx is None:
                    yes_row_idx = idx
            if stripped[:1] in ("›", "❯", ">") and re.search(r"\bno\b", stripped, re.I):
                no_cursor_idx = idx
        if no_cursor_idx is not None:
            if yes_row_idx is not None and yes_row_idx < no_cursor_idx:
                return ["up", "enter"]
            return ["down", "enter"]
        return ["enter"]

    def _bootstrap_and_deliver(self, items: Sequence[Tuple[Dict[str, Any], str]], boot_timeout: float = 25.0) -> None:
        """Concurrently clear controlled sandbox folder-trust prompts and deliver initial prompts once ready."""
        if not items:
            return
        pending = {rec["terminal"]: (rec, prompt) for rec, prompt in items}
        trust_cleared: set[str] = set()
        deadline = time.monotonic() + boot_timeout

        while pending and time.monotonic() < deadline:
            for addr in list(pending.keys()):
                rec, prompt = pending[addr]
                info = self._hc_json(["get", addr], timeout=8, check=False)
                if not isinstance(info, dict) or ("address" not in info and "state" not in info):
                    continue
                proc_state = str(info.get("state") or "")
                if proc_state in ("exited", "dead"):
                    rec["first_message"] = {
                        "sent": False,
                        "reason": f"worker {rec['name']} ({addr}) exited prematurely during startup (exit_code={info.get('exit_code')})",
                    }
                    del pending[addr]
                    continue
                raw_st = info.get("status")
                st_name = (raw_st.get("state") if isinstance(raw_st, dict) else raw_st) or ""
                msg_hint = (raw_st.get("msg") if isinstance(raw_st, dict) else "") or ""

                # 1) Ready to accept prompt (`idle`, or test harness `done`)
                if st_name in ("idle", "done"):
                    cur_turn = int(info.get("turn") or 0)
                    sres = self._hc_json(["send", addr, prompt], timeout=20, check=False)
                    if isinstance(sres, dict) and sres.get("returncode", 0) == 0 and "raw" not in sres:
                        rec["boot_turn"] = cur_turn
                        rec["first_message"] = {"sent": True}
                        del pending[addr]
                        continue

                # 2) Check screen for folder-trust dialog (either `blocked` or pre-OSC-7501 `None` like Codex)
                if addr not in trust_cleared and (st_name in ("blocked", "") or "trust" in str(msg_hint).lower()):
                    screen = self._hc_text(["read", "--lines", "30", addr], timeout=8)
                    keys = self._detect_folder_trust_keys(screen)
                    if keys:
                        self._hc_json(["keys", addr, *keys], timeout=8, check=False)
                        trust_cleared.add(addr)
                        continue
            if pending:
                time.sleep(0.45)

        for addr, (rec, _) in pending.items():
            rec["first_message"] = {
                "sent": False,
                "reason": f"worker {rec['name']} ({addr}) did not become idle within {boot_timeout:.0f}s",
            }

    def dispatch(
        self,
        project: pathlib.Path,
        *,
        goal: str,
        worker_specs: Sequence[str],
        context_files: Sequence[str] = (),
        notes: Sequence[str] = (),
        isolation: str = "auto",
        machine: Optional[str] = None,
        split: bool = False,
        tool: str = "fleet",
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        if not worker_specs:
            raise ValueError("at least one --worker is required")
        if isolation not in ("auto", "cow", "worktree"):
            raise ValueError(f"invalid isolation mode {isolation!r}; expected auto, cow, or worktree")

        # Fail-fast validation BEFORE allocating any terminals or sandboxes!
        find_hc_bin()
        ensure_hc_templates()
        parsed_workers: List[Dict[str, Any]] = []
        seen_names: set[str] = set()
        for idx, raw_spec in enumerate(worker_specs, 1):
            w = parse_worker_spec(raw_spec, idx)
            if w["mode"] == "rw" and machine:
                raise ValueError(f"worker {w['name']!r}: remote `--on {machine}` only supports ':ro:' workers; local sandbox cloning cannot span machines")
            base_name = w["name"]
            if base_name in seen_names:
                w["name"] = f"{base_name[:13]}-{idx}"
            seen_names.add(w["name"])
            parsed_workers.append(w)

        short_tok = secrets.token_hex(2)
        ts_slug = dt.datetime.now(dt.timezone.utc).strftime("%m%d%H%M%S")
        run_id = f"fl-{ts_slug}-{short_tok}"
        rdir = self._run_dir(project, run_id)
        workers_dir = rdir / "workers"
        sandboxes_dir = rdir / "sandboxes"
        workers_dir.mkdir(parents=True, exist_ok=True)

        caller_tid = (os.environ.get("HC_TERMINAL_ID") or "").strip()
        owned_coord = False
        parent_addr = ""
        launched: List[Dict[str, Any]] = []
        created_sandboxes: List[Tuple[pathlib.Path, str]] = []

        try:
            if caller_tid:
                parent_addr = caller_tid
            else:
                coord_name = sanitize_slug(f"flc-{short_tok}-{ts_slug[-4:]}", max_len=28)
                coord_info = self._hc_json([
                    "run", "--bg", "--no-notify", "--name", coord_name,
                    "--cwd", str(project), "/bin/sh", "-c", "sleep 14400",
                ])
                parent_addr = str(coord_info.get("address") or coord_name)
                owned_coord = True

            brief_md = self._build_brief_markdown(project, run_id, goal, context_files, notes, parsed_workers)
            brief_path = atomic_write(rdir / "brief.md", brief_md, mode=0o644)
            pre_porcelain = self._porcelain_snapshot(project)

            pending_deliveries: List[Tuple[Dict[str, Any], str]] = []
            for w in parsed_workers:
                w_name = w["name"]
                report_path = workers_dir / f"{w_name}.md"
                sandbox_path: Optional[pathlib.Path] = None
                actual_iso = "shared-ro"
                baseline_sha: Optional[str] = None

                if w["mode"] == "rw":
                    sandbox_path = sandboxes_dir / w_name
                    actual_iso, baseline_sha = self._create_rw_sandbox(project, sandbox_path, isolation=isolation)
                    created_sandboxes.append((sandbox_path, actual_iso))
                    work_cwd = sandbox_path
                else:
                    work_cwd = project

                hc_term_name = sanitize_slug(f"bf-{short_tok}-{w_name}", max_len=30)
                cmd_argv = shlex.split(SUPPORTED_AGENTS[w["agent"]]["command"])
                prompt = self._build_worker_prompt(
                    run_id=run_id,
                    worker=w,
                    brief_path=brief_path,
                    report_path=report_path,
                    parent_addr=parent_addr,
                    working_dir=work_cwd,
                )

                run_cmd = [
                    "run", "--bg", "--parent", parent_addr,
                    "--name", hc_term_name,
                    "--label", f"baton_fleet={run_id}",
                    "--label", f"baton_worker={w_name}",
                    "--label", f"baton_mode={w['mode']}",
                    "--cwd", str(work_cwd),
                ]
                if owned_coord:
                    run_cmd.append("--no-notify")
                if machine:
                    run_cmd.extend(["--on", machine])
                run_cmd.extend(cmd_argv)

                info = self._hc_json(run_cmd, timeout=20)
                term_addr = str(info.get("address") or hc_term_name)

                if split and shutil.which("herdr-app"):
                    subprocess.run(
                        ["herdr-app", "do", "pane.split", json.dumps({"direction": "right", "terminal": term_addr})],
                        capture_output=True, text=True, timeout=5,
                    )

                rec: Dict[str, Any] = {
                    "name": w_name,
                    "agent": w["agent"],
                    "mode": w["mode"],
                    "task": w["task"],
                    "hc_name": hc_term_name,
                    "terminal": term_addr,
                    "cwd": str(work_cwd),
                    "sandbox": str(sandbox_path) if sandbox_path else None,
                    "isolation": actual_iso,
                    "baseline_sha": baseline_sha,
                    "report_path": str(report_path),
                    "boot_turn": 0,
                    "first_message": {"sent": False, "reason": "booting"},
                }
                launched.append(rec)
                pending_deliveries.append((rec, prompt))

            self._bootstrap_and_deliver(pending_deliveries)
        except Exception:
            # Atomic rollback on mid-dispatch failure: leave zero orphan PTYs or sandboxes!
            for rec in launched:
                self._hc_json(["kill", rec["terminal"]], timeout=8, check=False)
                self._hc_json(["rm", rec["terminal"]], timeout=8, check=False)
            if owned_coord and parent_addr:
                self._hc_json(["kill", parent_addr], timeout=8, check=False)
                self._hc_json(["rm", parent_addr], timeout=8, check=False)
            for sbox, iso_kind in created_sandboxes:
                if iso_kind == "worktree":
                    self._git(project, "worktree", "remove", "--force", str(sbox), timeout=15)
                elif sbox.exists():
                    shutil.rmtree(sbox, ignore_errors=True)
            shutil.rmtree(rdir, ignore_errors=True)
            raise

        manifest: Dict[str, Any] = {
            "run_id": run_id,
            "project": str(project),
            "goal": goal.strip(),
            "created_at": now_utc(),
            "status": "running",
            "parent_terminal": parent_addr,
            "owned_coordinator": owned_coord,
            "machine": machine,
            "brief_path": str(brief_path),
            "pre_porcelain": pre_porcelain,
            "context_files": list(context_files),
            "notes": list(notes),
            "workers": launched,
        }
        self.save_manifest(project, manifest)
        atomic_write(self._fleets_dir(project) / "latest", run_id + "\n", mode=0o644)

        self.store.append_project_event(project, {
            "kind": "fleet_dispatch",
            "tool": tool,
            "summary": f"Dispatched fleet {run_id} ({len(launched)} workers: {', '.join(w['name'] + ':' + w['agent'] for w in launched)}): {goal.strip()[:120]}",
            "fleet_run_id": run_id,
        })
        return manifest

    def wait(
        self,
        project: pathlib.Path,
        run_id: Optional[str] = None,
        *,
        any_worker: bool = False,
        timeout: int = 300,
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        manifest = self.load_manifest(project, run_id)
        parent_addr = manifest["parent_terminal"]
        mode = "any" if any_worker else "all"

        deadline = time.monotonic() + max(1, timeout)
        wait_res: Any = {}
        while True:
            rem = int(max(1, round(deadline - time.monotonic())))
            wait_res = self._hc_json(
                ["wait", "--children", mode, parent_addr, "--timeout", str(rem)],
                timeout=rem + 15,
                check=False,
            )
            workers_state = self._inspect_workers_live(manifest)
            any_blocked = [w for w in workers_state if w["live_status"] in ("blocked", "error") or w.get("delivery_failed")]
            # A worker is truly settled when it is no longer working AND either wrote its report,
            # reported `done`/`exited`, or was never delivered.
            all_settled = all(w["settled"] for w in workers_state)
            if any_worker or all_settled or any_blocked or time.monotonic() >= deadline:
                break
            # Continue waiting if any sibling is still actively working or hasn't advanced past boot_turn yet!
            if not any(w["working"] or not w["settled"] for w in workers_state):
                break
            time.sleep(0.3)

        if all_settled and manifest.get("status") == "running":
            manifest["status"] = "settled"
            self.save_manifest(project, manifest)

        return {
            "run_id": manifest["run_id"],
            "mode": mode,
            "hc_wait": wait_res,
            "all_settled": all_settled,
            "blocked_or_attention": [
                {
                    "name": w["name"],
                    "terminal": w["terminal"],
                    "status": w["live_status"],
                    "delivery_failed": w.get("delivery_failed", False),
                    "screen_tail": w.get("screen_tail", ""),
                }
                for w in any_blocked
            ],
            "workers": workers_state,
        }

    def _inspect_workers_live(self, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for w in manifest.get("workers", []):
            addr = w["terminal"]
            info = self._hc_json(["get", addr], timeout=10, check=False)
            if not isinstance(info, dict) or ("address" not in info and "state" not in info):
                live_status = "missing"
                state = "missing"
                cur_turn = 0
                first_msg = w.get("first_message")
            else:
                state = str(info.get("state") or "unknown")
                cur_turn = int(info.get("turn") or 0)
                raw_st = info.get("status")
                if isinstance(raw_st, dict):
                    live_status = str(raw_st.get("state") or raw_st.get("status") or ("exited" if state != "live" else "unknown"))
                elif isinstance(raw_st, str) and raw_st:
                    live_status = raw_st
                else:
                    live_status = "exited" if state != "live" else "idle"
                first_msg = info.get("first_message") or w.get("first_message")

            boot_turn = int(w.get("boot_turn") or 0)
            delivery_failed = isinstance(first_msg, dict) and first_msg.get("sent") is False
            working = state == "live" and live_status == "working"
            report_exists = pathlib.Path(w["report_path"]).is_file()
            # Guard against initial-boot `idle` (turn == boot_turn, report not yet written) being mistaken for completion!
            settled = (not working) and (
                report_exists
                or delivery_failed
                or live_status in ("done", "exited", "missing")
                or (live_status == "idle" and cur_turn > boot_turn)
            )

            entry: Dict[str, Any] = {
                "name": w["name"],
                "agent": w["agent"],
                "mode": w["mode"],
                "terminal": addr,
                "hc_state": state,
                "live_status": live_status,
                "turn": cur_turn,
                "working": working,
                "settled": settled,
                "report_exists": report_exists,
                "report_path": w["report_path"],
                "delivery_failed": delivery_failed,
            }
            if live_status in ("blocked", "error") or delivery_failed:
                screen = self._hc_text(["read", "--lines", "15", addr], timeout=10)
                entry["screen_tail"] = "\n".join(screen.splitlines()[-15:])
            out.append(entry)
        return out

    def _sandbox_diff(self, sandbox: pathlib.Path, baseline_sha: str, stat_only: bool = True) -> str:
        if not sandbox.is_dir():
            return ""
        # Use a throwaway index copy so staging untracked files with `-N` never mutates
        # the worker's live index if it is still open!
        real_idx = sandbox / ".git" / "index"
        if not real_idx.is_file():
            # Worktree `.git` is a gitdir pointer file
            gd = self._git(sandbox, "rev-parse", "--git-dir")
            if gd.returncode == 0:
                p = pathlib.Path(gd.stdout.strip())
                real_idx = p / "index" if p.is_absolute() else (sandbox / p / "index")
        fd, tmp_name = tempfile.mkstemp(prefix="baton-fleet-idx-")
        os.close(fd)
        tmp_path = pathlib.Path(tmp_name)
        try:
            if real_idx.is_file():
                shutil.copyfile(real_idx, tmp_path)
            else:
                tmp_path.unlink(missing_ok=True)
            env = dict(os.environ, GIT_INDEX_FILE=str(tmp_path), BATON_TEST="1")
            exclude_specs = [
                ":(exclude)__pycache__", ":(exclude)**/__pycache__",
                ":(exclude)*.pyc", ":(exclude)*.pyo", ":(exclude).DS_Store",
                ":(exclude).pytest_cache", ":(exclude).mypy_cache", ":(exclude).ruff_cache",
                ":(exclude).agent-baton", ":(exclude)PROGRESS.md",
            ]
            self._git(sandbox, "add", "-N", "--", ".", *exclude_specs, env=env)
            self.store.filter_staged_sensitive_files(sandbox, env, timeout=15)
            base_args = ["-c", "core.quotepath=false", "diff", "--stat", baseline_sha, "--", ".", *exclude_specs] if stat_only else ["-c", "core.quotepath=false", "diff", "--binary", baseline_sha, "--", ".", *exclude_specs]
            res = self._git(sandbox, *base_args, env=env, timeout=30)
            return res.stdout if not stat_only else res.stdout.strip()
        finally:
            tmp_path.unlink(missing_ok=True)

    def _sandbox_touched_paths(self, sandbox: pathlib.Path, baseline_sha: str) -> List[str]:
        """Return exact NUL-delimited list of added, modified, deleted, and renamed paths in sandbox."""
        if not sandbox.is_dir():
            return []
        real_idx = sandbox / ".git" / "index"
        if not real_idx.is_file():
            gd = self._git(sandbox, "rev-parse", "--git-dir")
            if gd.returncode == 0:
                p = pathlib.Path(gd.stdout.strip())
                real_idx = p / "index" if p.is_absolute() else (sandbox / p / "index")
        fd, tmp_name = tempfile.mkstemp(prefix="baton-fleet-idx-")
        os.close(fd)
        tmp_path = pathlib.Path(tmp_name)
        try:
            if real_idx.is_file():
                shutil.copyfile(real_idx, tmp_path)
            else:
                tmp_path.unlink(missing_ok=True)
            env = dict(os.environ, GIT_INDEX_FILE=str(tmp_path), BATON_TEST="1")
            exclude_specs = [
                ":(exclude)__pycache__", ":(exclude)**/__pycache__",
                ":(exclude)*.pyc", ":(exclude)*.pyo", ":(exclude).DS_Store",
                ":(exclude).pytest_cache", ":(exclude).mypy_cache", ":(exclude).ruff_cache",
                ":(exclude).agent-baton", ":(exclude)PROGRESS.md",
            ]
            self._git(sandbox, "add", "-N", "--", ".", *exclude_specs, env=env)
            self.store.filter_staged_sensitive_files(sandbox, env, timeout=15)
            res = self._git(sandbox, "-c", "core.quotepath=false", "diff", "--name-only", "-z", baseline_sha, "--", ".", *exclude_specs, env=env, timeout=30)
            paths: List[str] = []
            for item in res.stdout.split("\0"):
                if item and item not in paths:
                    paths.append(item)
            return paths
        finally:
            tmp_path.unlink(missing_ok=True)
    def collect(
        self,
        project: pathlib.Path,
        run_id: Optional[str] = None,
        *,
        full_worker: Optional[str] = None,
        diff_worker: Optional[str] = None,
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        manifest = self.load_manifest(project, run_id)
        live_map = {w["name"]: w for w in self._inspect_workers_live(manifest)}

        post_porcelain = self._porcelain_snapshot(project)
        ro_unexpected_edits = sorted(set(post_porcelain) - set(manifest.get("pre_porcelain") or []))

        collected_workers: List[Dict[str, Any]] = []
        for w in manifest.get("workers", []):
            name = w["name"]
            live = live_map.get(name, {})
            rpath = pathlib.Path(w["report_path"])
            raw_report = ""
            source = "report_file"
            if rpath.is_file():
                raw_report = rpath.read_text(encoding="utf-8", errors="replace").strip()
            else:
                # Fallback: grab last 60 lines of terminal screen so partial progress is never lost
                source = "terminal_screen_fallback"
                raw_report = self._hc_text(["read", "--lines", "60", w["terminal"]], timeout=10).strip()

            want_full = (full_worker in ("*", "all", name))
            if want_full or len(raw_report) <= SUMMARY_CHAR_CAP:
                excerpt = raw_report
                truncated = False
            else:
                excerpt = raw_report[:SUMMARY_CHAR_CAP].rstrip() + f"\n... [truncated {len(raw_report) - SUMMARY_CHAR_CAP} chars; full report at {rpath}]"
                truncated = True

            diff_stat = ""
            full_patch = None
            if w["mode"] == "rw" and w.get("sandbox") and w.get("baseline_sha"):
                sbox = pathlib.Path(w["sandbox"])
                diff_stat = self._sandbox_diff(sbox, w["baseline_sha"], stat_only=True)
                if diff_worker in ("*", "all", name):
                    full_patch = self._sandbox_diff(sbox, w["baseline_sha"], stat_only=False)

            collected_workers.append({
                "name": name,
                "agent": w["agent"],
                "mode": w["mode"],
                "task": w["task"],
                "terminal": w["terminal"],
                "status": live.get("live_status", "unknown"),
                "working": live.get("working", False),
                "source": source,
                "report_path": str(rpath),
                "truncated": truncated,
                "summary": excerpt,
                "diff_stat": diff_stat,
                "patch": full_patch,
            })

        return {
            "run_id": manifest["run_id"],
            "goal": manifest["goal"],
            "brief_path": manifest["brief_path"],
            "ro_workspace_clean": len(ro_unexpected_edits) == 0,
            "ro_unexpected_edits": ro_unexpected_edits,
            "workers": collected_workers,
        }

    def send_to_worker(
        self,
        project: pathlib.Path,
        worker_name: str,
        message: str,
        *,
        run_id: Optional[str] = None,
        wait_turn: bool = False,
        timeout: int = 180,
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        manifest = self.load_manifest(project, run_id)
        target = next((w for w in manifest.get("workers", []) if w["name"] == worker_name), None)
        if target is None:
            known = ", ".join(w["name"] for w in manifest.get("workers", []))
            raise ValueError(f"unknown worker {worker_name!r} in {manifest['run_id']}; available: {known}")

        args = ["send"]
        if wait_turn:
            args.extend(["--wait", "--timeout", str(timeout)])
        args.extend([target["terminal"], message])
        res = self._hc_json(args, timeout=(timeout + 15 if wait_turn else 30))
        return {
            "run_id": manifest["run_id"],
            "worker": worker_name,
            "terminal": target["terminal"],
            "result": res,
        }

    def apply_worker(
        self,
        project: pathlib.Path,
        worker_name: str,
        *,
        run_id: Optional[str] = None,
        tool: str = "fleet",
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        manifest = self.load_manifest(project, run_id)
        target = next((w for w in manifest.get("workers", []) if w["name"] == worker_name), None)
        if target is None:
            known = ", ".join(w["name"] for w in manifest.get("workers", []))
            raise ValueError(f"unknown worker {worker_name!r} in {manifest['run_id']}; available: {known}")
        if target["mode"] != "rw" or not target.get("sandbox") or not target.get("baseline_sha"):
            raise ValueError(f"worker {worker_name!r} is read-only (`ro`) and has no sandbox patch to apply")

        sandbox = pathlib.Path(target["sandbox"])
        if not sandbox.is_dir():
            raise FileNotFoundError(f"sandbox directory for {worker_name!r} no longer exists: {sandbox}")

        patch_text = self._sandbox_diff(sandbox, target["baseline_sha"], stat_only=False)
        if not patch_text.strip():
            return {
                "run_id": manifest["run_id"],
                "worker": worker_name,
                "applied": False,
                "message": "sandbox has no changes relative to baseline",
            }

        rdir = self._run_dir(project, manifest["run_id"])
        patch_file = atomic_write(rdir / f"apply-{worker_name}.patch", patch_text, mode=0o600)

        touched_paths = self._sandbox_touched_paths(sandbox, target["baseline_sha"])
        backup_dir = rdir / f"pre-apply-backup-{worker_name}"
        backed_up: List[str] = []
        for rel in touched_paths:
            src_f = (project / rel).resolve()
            if src_f.is_relative_to(project) and (src_f.is_file() or src_f.is_symlink()):
                dst_f = backup_dir / rel
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f, follow_symlinks=False)
                backed_up.append(rel)

        # Pre-flight `--check` before mutating the working tree so conflicts never leave half-applied edits!
        use_3way = True
        chk3 = self._git(project, "apply", "--check", "--3way", "--whitespace=nowarn", str(patch_file), timeout=30)
        if chk3.returncode != 0:
            chk_plain = self._git(project, "apply", "--check", "--whitespace=nowarn", str(patch_file), timeout=30)
            if chk_plain.returncode == 0:
                use_3way = False
            else:
                raise RuntimeError(
                    f"git apply check failed for worker {worker_name!r}: {(chk3.stderr or chk_plain.stderr).strip()} "
                    f"(main worktree untouched; patch saved at {patch_file})"
                )

        apply_args = ["apply", "--whitespace=nowarn"] + (["--3way"] if use_3way else []) + [str(patch_file)]
        apply_res = self._git(project, *apply_args, timeout=30)
        if apply_res.returncode != 0:
            raise RuntimeError(
                f"git apply failed for worker {worker_name!r}: {apply_res.stderr.strip()} "
                f"(patch saved at {patch_file}; backups at {backup_dir})"
            )
        manifest["applied_worker"] = worker_name
        manifest["applied_at"] = now_utc()
        self.save_manifest(project, manifest)

        self.store.append_project_event(project, {
            "kind": "fleet_apply",
            "tool": tool,
            "summary": f"Applied fleet {manifest['run_id']} worker {worker_name} ({target['agent']}) patch ({len(touched_paths)} files)",
            "fleet_run_id": manifest["run_id"],
            "files": touched_paths,
        })
        return {
            "run_id": manifest["run_id"],
            "worker": worker_name,
            "agent": target["agent"],
            "applied": True,
            "files": touched_paths,
            "patch_file": str(patch_file),
            "backup_dir": str(backup_dir) if backed_up else None,
        }

    def clean(
        self,
        project: pathlib.Path,
        run_id: Optional[str] = None,
        *,
        purge_reports: bool = False,
    ) -> Dict[str, Any]:
        project = self.store.project_root(project)
        manifest = self.load_manifest(project, run_id)
        rid = manifest["run_id"]
        rdir = self._run_dir(project, rid)

        cleaned_terminals: List[str] = []
        for w in manifest.get("workers", []):
            addr = w["terminal"]
            self._hc_json(["kill", addr], timeout=10, check=False)
            self._hc_json(["rm", addr], timeout=10, check=False)
            cleaned_terminals.append(addr)

            sbox_s = w.get("sandbox")
            if sbox_s:
                sbox = pathlib.Path(sbox_s)
                if w.get("isolation") == "worktree":
                    self._git(project, "worktree", "remove", "--force", str(sbox), timeout=20)
                elif sbox.exists():
                    shutil.rmtree(sbox, ignore_errors=True)

        if manifest.get("owned_coordinator") and manifest.get("parent_terminal"):
            c_addr = manifest["parent_terminal"]
            self._hc_json(["kill", c_addr], timeout=10, check=False)
            self._hc_json(["rm", c_addr], timeout=10, check=False)
            cleaned_terminals.append(c_addr)

        sandboxes_root = rdir / "sandboxes"
        if sandboxes_root.exists():
            shutil.rmtree(sandboxes_root, ignore_errors=True)

        manifest["status"] = "cleaned"
        manifest["cleaned_at"] = now_utc()
        self.save_manifest(project, manifest)

        if purge_reports and rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
            latest_file = self._fleets_dir(project) / "latest"
            if latest_file.is_file() and latest_file.read_text(encoding="utf-8").strip() == rid:
                remaining = sorted(self._fleets_dir(project).glob("*/manifest.json"), reverse=True)
                if remaining:
                    next_id = remaining[0].parent.name
                    atomic_write(latest_file, next_id + "\n", mode=0o644)
                else:
                    latest_file.unlink(missing_ok=True)
        return {
            "run_id": rid,
            "cleaned_terminals": cleaned_terminals,
            "reports_preserved": not purge_reports,
            "run_dir": str(rdir) if not purge_reports else None,
        }

    def list_runs(self, project: pathlib.Path, limit: int = 15) -> List[Dict[str, Any]]:
        project = self.store.project_root(project)
        fdir = self._fleets_dir(project)
        if not fdir.is_dir():
            return []
        runs: List[Dict[str, Any]] = []
        for mpath in sorted(fdir.glob("*/manifest.json"), reverse=True):
            try:
                m = json.loads(mpath.read_text(encoding="utf-8"))
                runs.append({
                    "run_id": m.get("run_id"),
                    "status": m.get("status"),
                    "created_at": m.get("created_at"),
                    "goal": m.get("goal"),
                    "workers": [f"{w['name']}({w['agent']}:{w['mode']})" for w in m.get("workers", [])],
                    "applied_worker": m.get("applied_worker"),
                })
            except Exception:
                continue
            if len(runs) >= limit:
                break
        return runs

"""Targeted regression tests for Codex round-2 review findings (items 1-9)."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
SKILL_DIR = ROOT / "template" / "skills" / "baton-fleet"
sys.path.insert(0, str(ROOT / "lib"))

import baton_cast as bc  # noqa: E402
import baton_core as hc  # noqa: E402
import baton_fleet as bf  # noqa: E402
import baton_jobs as bj  # noqa: E402
import baton_mcp as bm  # noqa: E402
import baton_runtime as br  # noqa: E402


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SKILL_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


stop_gate = _load_script("stop_review_gate")


def _clean_env(home: pathlib.Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    for k in ("BATON_FLEET_WORKER", "AGENT_CAST_ACTIVE", "HC_TERMINAL_ID", "TMUX"):
        env.pop(k, None)
    env.update({
        "HOME": str(home),
        "AGENT_BATON_HOME": str(home / ".agent-baton"),
        "BATON_CAST_CONFIG": str(home / "cast.json"),
        "BATON_SCENES_DIR": str(home / "scenes"),
        "BATON_JOBS_DIR": str(home / "jobs"),
        "BATON_CAST_RETRY_COOLDOWN": "0",
        "BATON_TEST": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    })
    env.update(extra)
    return env


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.t"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], env=env, check=True)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.py"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], env=env, check=True)


class AcknowledgeDeliveryBindingTests(unittest.TestCase):
    """Item 1: acknowledge must bind evidence to this delivery and work on real backends."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-ack-r2-")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.store = hc.Store(self.root / "store")
        self.manager = bf.FleetManager(self.store)

    def _seed_worker(self, run_id: str, backend_name: str, *, extra_worker: dict | None = None) -> tuple[dict, pathlib.Path]:
        rdir = self.manager._run_dir(self.project, run_id, is_git=False)
        (rdir / "workers").mkdir(parents=True, exist_ok=True)
        (rdir / "logs").mkdir(parents=True, exist_ok=True)
        w = {
            "name": "w1",
            "agent": "codex",
            "mode": "ro",
            "task": "inspect",
            "terminal": "%1" if backend_name == "tmux" else "t1",
            "tmux_pane": "%1",
            "round": 1,
            "boot_turn": 0,
            "boot_log_size": 0,
            "report_path": str(rdir / "workers" / "w1.md"),
            "done_path": str(rdir / "workers" / "w1.done.json"),
            "log_path": str(rdir / "logs" / "w1.raw"),
            "sock_path": str(rdir / "w1.sock"),
            "state_path": str(rdir / "w1.state.json"),
            "first_message": {"sent": True},
        }
        if extra_worker:
            w.update(extra_worker)
        manifest = {
            "run_id": run_id,
            "backend": backend_name,
            "project": str(self.project),
            "is_git": False,
            "goal": "round 2 ack binding",
            "created_at": bf.now_utc(),
            "status": "running",
            "parent_terminal": "local",
            "owned_coordinator": False,
            "brief_path": str(rdir / "brief.md"),
            "scene": "review",
            "scene_max_rounds": 2,
            "workers": [w],
        }
        self.manager.save_manifest(self.project, manifest, is_git=False)
        bf.atomic_write(self.manager._fleets_dir(self.project, is_git=False) / "latest", run_id + "\n", mode=0o644)
        return manifest, rdir

    def _write_osc(self, log_path: pathlib.Path, *, state: str, turn: int) -> None:
        bf._OSC_FILE_CACHE.clear()
        chunks = [b"prompt\n"]
        for idx in range(turn):
            st = state if idx == turn - 1 else "done"
            chunks.append(f"\x1b]7501;state=working\x07\x1b]7501;state={st}\x07\n".encode("utf-8"))
        log_path.write_bytes(b"".join(chunks))

    def test_acknowledge_rejects_stale_report_and_lingering_round1_done_across_real_backends(self) -> None:
        for backend_name in ("hc", "tmux", "pty"):
            with self.subTest(backend=backend_name):
                run_id = f"fl-stale-{backend_name}"
                manifest, _ = self._seed_worker(run_id, backend_name)
                w = manifest["workers"][0]
                rpath = pathlib.Path(w["report_path"])
                rpath.write_text("round 1 report\n", encoding="utf-8")
                old_ns = rpath.stat().st_mtime_ns - 10_000_000
                os.utime(rpath, ns=(old_ns, old_ns))
                log_path = pathlib.Path(w["log_path"])
                self._write_osc(log_path, state="done", turn=1)
                sock_path = pathlib.Path(w["sock_path"])
                sock_path.touch()

                if backend_name == "hc":
                    rt = bf.HcBackend()
                    def hc_call(args, **_kw):
                        if args[0] == "get":
                            return {"address": "t1", "state": "live", "turn": 1, "status": {"state": "done"}}
                        if args[0] == "send":
                            raise subprocess.TimeoutExpired(["hc", "send"], 30)
                        return {}
                    ctx = mock.patch.object(rt, "_hc_json", side_effect=hc_call)
                elif backend_name == "tmux":
                    rt = bf.TmuxBackend()
                    def tmux_call(args, **_kw):
                        if args[0] == "send-keys":
                            raise subprocess.TimeoutExpired(["tmux", "send-keys"], 8)
                        return subprocess.CompletedProcess(["tmux"], 0, "", "")
                    ctx = mock.patch.multiple(
                        rt,
                        _tmux=mock.Mock(side_effect=tmux_call),
                        _pane_status=mock.Mock(return_value=("live", None)),
                        read_screen=mock.Mock(return_value="done\n"),
                    )
                else:
                    rt = bf.PtyBackend()
                    def sock_call(_sp, payload, **_kw):
                        if payload.get("op") == "write" and payload.get("bracketed") is False:
                            return None  # Enter ACK lost
                        return {"ok": True}
                    ctx = mock.patch.multiple(
                        rt,
                        _sock_call=mock.Mock(side_effect=sock_call),
                        _proc_status=mock.Mock(return_value=("live", None, None)),
                        read_screen=mock.Mock(return_value="done\n"),
                    )

                with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, False)), \
                     mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt), \
                     mock.patch.object(bf.time, "sleep"), ctx:
                    send_res = self.manager.send_to_worker(self.project, "w1", "round 2", run_id=run_id)
                    self.assertIsNone(send_res["delivered"])
                    # Stale round-1 report + lingering round-1 turn=1/done must NOT pass acknowledge
                    with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                        self.manager.acknowledge_worker(self.project, "w1", run_id=run_id)
                    saved = self.manager.load_manifest(self.project, run_id, is_git=False)["workers"][0]
                    self.assertTrue(saved["last_delivery_unknown"])
                    self.assertEqual(saved["round"], 1)
                    self.assertEqual(saved["pending_round"], 2)

        # Initial dispatch (round=1, boot_turn=0): idle at turn=0 or crashed (exit_code=1) must NOT pass acknowledge
        manifest_init, _ = self._seed_worker("fl-init-unk", "hc", extra_worker={"last_delivery_unknown": True, "pending_round": 1})
        rt_init = bf.HcBackend()
        with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, False)), \
             mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt_init):
            with mock.patch.object(rt_init, "_hc_json", return_value={"address": "t1", "state": "live", "turn": 0, "status": {"state": "idle"}}):
                with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                    self.manager.acknowledge_worker(self.project, "w1", run_id="fl-init-unk")
            with mock.patch.object(rt_init, "_hc_json", return_value={"address": "t1", "state": "exited", "exit_code": 1, "turn": 0}):
                with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                    self.manager.acknowledge_worker(self.project, "w1", run_id="fl-init-unk")

    def test_acknowledge_succeeds_with_real_backend_turn_progress_or_fresh_report(self) -> None:
        for backend_name in ("hc", "tmux", "pty"):
            with self.subTest(backend=backend_name):
                run_id = f"fl-prog-{backend_name}"
                manifest, _ = self._seed_worker(run_id, backend_name)
                w = manifest["workers"][0]
                rpath = pathlib.Path(w["report_path"])
                rpath.write_text("round 1 report\n", encoding="utf-8")
                old_ns = rpath.stat().st_mtime_ns - 10_000_000
                os.utime(rpath, ns=(old_ns, old_ns))
                log_path = pathlib.Path(w["log_path"])
                self._write_osc(log_path, state="done", turn=1)
                sock_path = pathlib.Path(w["sock_path"])
                sock_path.touch()

                turn_state = {"turn": 1, "status": "done"}
                if backend_name == "hc":
                    rt = bf.HcBackend()
                    def hc_call(args, **_kw):
                        if args[0] == "get":
                            return {"address": "t1", "state": "live", "turn": turn_state["turn"], "status": {"state": turn_state["status"]}}
                        if args[0] == "send":
                            raise subprocess.TimeoutExpired(["hc", "send"], 30)
                        return {}
                    ctx = mock.patch.object(rt, "_hc_json", side_effect=hc_call)
                elif backend_name == "tmux":
                    rt = bf.TmuxBackend()
                    def tmux_call(args, **_kw):
                        if args[0] == "send-keys":
                            raise subprocess.TimeoutExpired(["tmux", "send-keys"], 8)
                        return subprocess.CompletedProcess(["tmux"], 0, "", "")
                    ctx = mock.patch.multiple(
                        rt,
                        _tmux=mock.Mock(side_effect=tmux_call),
                        _pane_status=mock.Mock(return_value=("live", None)),
                        read_screen=mock.Mock(return_value="idle\n"),
                    )
                else:
                    rt = bf.PtyBackend()
                    def sock_call(_sp, payload, **_kw):
                        if payload.get("op") == "write" and payload.get("bracketed") is False:
                            return None
                        return {"ok": True}
                    ctx = mock.patch.multiple(
                        rt,
                        _sock_call=mock.Mock(side_effect=sock_call),
                        _proc_status=mock.Mock(return_value=("live", None, None)),
                        read_screen=mock.Mock(return_value="idle\n"),
                    )

                with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, False)), \
                     mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt), \
                     mock.patch.object(bf.time, "sleep"), ctx:
                    self.manager.send_to_worker(self.project, "w1", "round 2", run_id=run_id)
                    # Worker advances turn 1 -> 2 (even without writing a new report file)
                    turn_state.update(turn=2, status="idle")
                    self._write_osc(log_path, state="idle", turn=2)
                    ack = self.manager.acknowledge_worker(self.project, "w1", run_id=run_id, reason="turn 2 observed")
                    self.assertTrue(ack["acknowledged"])
                    self.assertEqual(ack["round"], 2)
                    self.assertIn("settled:idle", ack["evidence"])
                    self.assertIn("turn_advanced:1->2", ack["evidence"])
                    saved = self.manager.load_manifest(self.project, run_id, is_git=False)["workers"][0]
                    self.assertFalse(saved["last_delivery_unknown"])
                    self.assertEqual(saved["round"], 2)
                    # Round cap (scene_max_rounds=2) now recognizes round 2 was consumed
                    with self.assertRaisesRegex(ValueError, "at most 2 rounds"):
                        self.manager.send_to_worker(self.project, "w1", "round 3", run_id=run_id)

        # Also verify fresh post-delivery report clears unknown ACK even while worker is still working
        manifest_r, _ = self._seed_worker("fl-fresh-rpt", "hc")
        rpath_r = pathlib.Path(manifest_r["workers"][0]["report_path"])
        rpath_r.write_text("old round 1\n", encoding="utf-8")
        old_ns = rpath_r.stat().st_mtime_ns - 10_000_000
        os.utime(rpath_r, ns=(old_ns, old_ns))
        rt_hc = bf.HcBackend()
        def hc_working(args, **_kw):
            if args[0] == "get":
                return {"address": "t1", "state": "live", "turn": 1, "status": {"state": "working"}}
            if args[0] == "send":
                raise subprocess.TimeoutExpired(["hc", "send"], 30)
            return {}
        with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, False)), \
             mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt_hc), \
             mock.patch.object(rt_hc, "_hc_json", side_effect=hc_working):
            self.manager.send_to_worker(self.project, "w1", "round 2", run_id="fl-fresh-rpt")
            with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                self.manager.acknowledge_worker(self.project, "w1", run_id="fl-fresh-rpt")
            rpath_r.write_text("fresh round 2\n", encoding="utf-8")
            new_ns = old_ns + 50_000_000
            os.utime(rpath_r, ns=(new_ns, new_ns))
            ack_r = self.manager.acknowledge_worker(self.project, "w1", run_id="fl-fresh-rpt")
            self.assertEqual(ack_r["evidence"], ["report_exists"])
            self.assertEqual(ack_r["round"], 2)

        # Also verify done.json sentinel: stale done.json rejected, fresh done.json accepted on PtyBackend
        manifest_d, _ = self._seed_worker("fl-done-sentinel", "pty")
        dw = manifest_d["workers"][0]
        dpath = pathlib.Path(dw["done_path"])
        dpath.write_text('{"status": "done", "summary": "round 1"}\n', encoding="utf-8")
        old_d_ns = dpath.stat().st_mtime_ns - 10_000_000
        os.utime(dpath, ns=(old_d_ns, old_d_ns))
        rt_pty = bf.PtyBackend()
        def pty_sock_call(_sp, payload, **_kw):
            if payload.get("op") == "write" and payload.get("bracketed") is False:
                return None
            return {"ok": True}
        with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, False)), \
             mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt_pty), \
             mock.patch.object(rt_pty, "_sock_call", side_effect=pty_sock_call), \
             mock.patch.object(rt_pty, "_proc_status", return_value=("live", None, None)), \
             mock.patch.object(rt_pty, "read_screen", return_value="working\n"), \
             mock.patch.object(bf.time, "sleep"):
            pathlib.Path(dw["sock_path"]).touch()
            self.manager.send_to_worker(self.project, "w1", "round 2", run_id="fl-done-sentinel")
            with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                self.manager.acknowledge_worker(self.project, "w1", run_id="fl-done-sentinel")
            dpath.write_text('{"status": "done", "summary": "round 2"}\n', encoding="utf-8")
            new_d_ns = old_d_ns + 50_000_000
            os.utime(dpath, ns=(new_d_ns, new_d_ns))
            ack_d = self.manager.acknowledge_worker(self.project, "w1", run_id="fl-done-sentinel")
            self.assertIn("done_sentinel", ack_d["evidence"])
            self.assertEqual(ack_d["round"], 2)


class HookTrustTailDetectionTests(unittest.TestCase):
    """Item 2: hook-trust and hotkey trust detection must confirm dialog is at screen tail."""

    def test_hook_trust_hotkey_and_numbered_menu_ignored_when_live_prompt_follows_or_scrolled(self) -> None:
        # Both keywords present, followed by an active prompt -> must NOT trigger key injection
        for prompt_line in ("❯ ", "› ", "> ready for a task", "codex> ", "? for shortcuts"):
            with self.subTest(prompt=prompt_line):
                hotkey_echo = (
                    "We reviewed the message:\n"
                    "⚠ 10 hooks need review before they can run.\n"
                    "t trust all · enter review · esc close\n"
                    f"{prompt_line}"
                )
                self.assertIsNone(bf.detect_folder_trust_keys(hotkey_echo))
                menu_echo = (
                    "Hooks need review\n"
                    "› 1. Review hooks\n"
                    "  2. Trust all and continue\n"
                    "  3. Continue without trusting\n"
                    f"{prompt_line}"
                )
                self.assertIsNone(bf.detect_folder_trust_keys(menu_echo))
                grok_echo = f"Do you trust the content?\n  Yes, proceed   y\n  No, quit   n\n{prompt_line}"
                self.assertIsNone(bf.detect_folder_trust_keys(grok_echo))

        # Scrolled above the 25-line tail -> must return None even without a ready prompt
        scrolled = (
            "⚠ 10 hooks need review before they can run.\n"
            "t trust all · enter review · esc close\n"
            + "\n".join(f"log line {i}" for i in range(26))
        )
        self.assertIsNone(bf.detect_folder_trust_keys(scrolled))

        # Real active dialogs at tail still return the expected keys (including cursor_idx=None case)
        active_menu_no_cursor = (
            "Hooks need review\n"
            "  1. Review hooks\n"
            "  2. Trust all and continue\n"
            "  3. Continue without trusting\n"
            "  enter confirm · esc skip\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(active_menu_no_cursor), ["down", "enter"])

        # Codex 0.178 restricted-folder dialog (untrusted project) defaults to Open restricted.
        codex_restricted = (
            "  Folder access\n  /workspace/project\n\n"
            "  Config, hooks, and exec policies from untrusted folders stay\n"
            "  disabled. Trusted project folders can still contribute settings.\n\n"
            "› 1. Open restricted\n  2. Back to Agent Command Center\n\n"
            "  enter continue · esc back\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(codex_restricted), ["enter"])

        # Existing-task variant must not resume the old task by default.
        codex_existing = (
            "  Folder access\n"
            "  This existing task may retain settings and history.\n\n"
            "› 1. Open existing task\n  2. Keep current directory\n\n"
            "  enter continue · esc back\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(codex_existing), ["down", "enter"])

        # AGY exact wording and Claude 2.1.x wording.
        agy = (
            "Accessing workspace: /tmp/x — Do you trust the contents of this project?\n"
            "> Yes, I trust this folder\n  No, exit\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(agy), ["enter"])
        claude = (
            "Quick safety check: is this a project you created or one you trust?\n"
            "❯ 1. Yes, trust this repository\n  2. No, exit\n"
        )
        self.assertEqual(bf.detect_folder_trust_keys(claude), ["enter"])

        # Native/inherit worker echoing hook-trust wording before live prompt is NOT aborted by _bootstrap_and_deliver
        tmp = tempfile.TemporaryDirectory(prefix="baton-trust-boot-")
        self.addCleanup(tmp.cleanup)
        fm = bf.FleetManager(hc.Store(pathlib.Path(tmp.name) / "store"))
        worker = {"name": "w", "terminal": "t1", "permissions": {"policy": "native"}}
        rt = mock.Mock()
        rt.inspect_boot.return_value = {
            "known": True,
            "proc_state": "live",
            "ready": True,
            "check_trust": True,
            "turn": 0,
            "screen": "⚠ 2 hooks need review\nt trust all · enter review\n❯ ",
        }
        rt.send_message.return_value = {"ok": True, "delivered": True}
        fm._bootstrap_and_deliver(rt, [(worker, "run task")], boot_timeout=2.0)
        rt.send_keys.assert_not_called()
        rt.send_message.assert_called_once()
        self.assertTrue(worker["first_message"]["sent"])


class BackgroundJobFreezeTests(unittest.TestCase):
    """Item 3: background jobs freeze relative @taskfile and --output-schema at submission cwd."""

    def test_job_start_and_ask_background_freeze_relative_at_file_and_schema_across_cwds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-job-freeze-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            submit_dir = home / "submit_cwd"
            submit_dir.mkdir()
            _init_git_repo(repo)
            (home / "scenes").mkdir()

            captured_prompt = home / "captured_prompt.txt"
            fake_codex = home / "fake-cli-codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, pathlib, sys\n"
                "prompt = sys.stdin.read()\n"
                "args = sys.argv[1:]\n"
                f"pathlib.Path({str(captured_prompt)!r}).write_text(prompt, encoding='utf-8')\n"
                "out_file = args[args.index('-o') + 1]\n"
                "pathlib.Path(out_file).write_text(json.dumps({'submit_ok': True}), encoding='utf-8')\n"
                "sys.stderr.write('session id: s-freeze\\nsandbox: read-only\\n')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)

            env = _clean_env(home)
            reg = subprocess.run(
                [str(CLI), "fleet", "member", "cli-bot", "codex", "--transport", "cli", "--", str(fake_codex)],
                cwd=submit_dir, env=env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(reg.returncode, 0)

            # Put DIFFERENT prompt.txt and schema.json in submit_dir vs repo
            # Also begin submit_dir prompt with '@' to prove no double @file dereferencing occurs.
            (submit_dir / "prompt.txt").write_text("@literal_header\nSUBMIT_PROMPT_MARKER\n", encoding="utf-8")
            (repo / "prompt.txt").write_text("WRONG_REPO_PROMPT_MARKER\n", encoding="utf-8")
            (submit_dir / "schema.json").write_text(json.dumps({
                "type": "object", "additionalProperties": False,
                "required": ["submit_ok"], "properties": {"submit_ok": {"type": "boolean"}},
            }), encoding="utf-8")
            (repo / "schema.json").write_text(json.dumps({
                "type": "object", "additionalProperties": False,
                "required": ["repo_only"], "properties": {"repo_only": {"type": "boolean"}},
            }), encoding="utf-8")

            # Missing @file fails immediately at submission time
            missing = subprocess.run(
                [str(CLI), "fleet", "job", "start", "@missing.txt", "--project", str(repo), "--to", "cli-bot", "--json"],
                cwd=submit_dir, env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(missing.returncode, 0)

            for sub_idx, cmd in enumerate((
                [str(CLI), "fleet", "job", "start", "@prompt.txt", "--project", str(repo),
                 "--output-schema", "schema.json", "--to", "cli-bot", "--json"],
                [str(CLI), "fleet", "ask", "@prompt.txt", "--project", str(repo),
                 "--output-schema", "schema.json", "--to", "cli-bot", "--background", "--json"],
            )):
                with self.subTest(cmd=cmd[2]):
                    # Ensure submit_dir files are restored for subtest 1, then deleted right after submission
                    (submit_dir / "prompt.txt").write_text("@literal_header\nSUBMIT_PROMPT_MARKER\n", encoding="utf-8")
                    (submit_dir / "schema.json").write_text(json.dumps({
                        "type": "object", "additionalProperties": False,
                        "required": ["submit_ok"], "properties": {"submit_ok": {"type": "boolean"}},
                    }), encoding="utf-8")
                    start = subprocess.run(cmd, cwd=submit_dir, env=env, capture_output=True, text=True)
                    self.assertEqual(start.returncode, 0, start.stdout + start.stderr)
                    meta = json.loads(start.stdout)
                    jid = meta["id"]
                    req_on_disk = json.loads(pathlib.Path(meta["request_path"]).read_text(encoding="utf-8"))
                    self.assertEqual(req_on_disk["task"], "@literal_header\nSUBMIT_PROMPT_MARKER\n")
                    self.assertTrue(req_on_disk["task_resolved"])
                    self.assertIsInstance(req_on_disk["output_schema"], dict)
                    self.assertEqual(req_on_disk["output_schema"]["required"], ["submit_ok"])

                    # Mutate submit_dir files post-submission; worker must use frozen snapshot
                    (submit_dir / "prompt.txt").unlink()
                    (submit_dir / "schema.json").unlink()

                    deadline = time.time() + 15.0
                    status = {}
                    while time.time() < deadline:
                        st_proc = subprocess.run(
                            [str(CLI), "fleet", "job", "status", jid, "--json"],
                            cwd=submit_dir, env=env, capture_output=True, text=True, check=True,
                        )
                        status = json.loads(st_proc.stdout)
                        if status.get("status") in ("completed", "failed", "cancelled"):
                            break
                        time.sleep(0.1)
                    self.assertEqual(status.get("status"), "completed", status)
                    self.assertEqual(status.get("structured_output"), {"submit_ok": True})
                    prompt_seen = captured_prompt.read_text(encoding="utf-8")
                    self.assertIn("SUBMIT_PROMPT_MARKER", prompt_seen)
                    self.assertNotIn("WRONG_REPO_PROMPT_MARKER", prompt_seen)


class McpFleetAskParameterTests(unittest.TestCase):
    """Item 4: MCP fleet_ask removes members/timeout from schema and rejects them explicitly."""

    def test_mcp_fleet_ask_schema_omits_members_timeout_and_rejects_them(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-mcp-ask-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            _init_git_repo(repo)
            (home / "scenes").mkdir()
            store = hc.Store(home / ".agent-baton")

            tools_resp = bm.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, store)
            fleet_ask = next(t for t in tools_resp["result"]["tools"] if t["name"] == "fleet_ask")
            props = fleet_ask["inputSchema"]["properties"]
            self.assertNotIn("members", props)
            self.assertNotIn("timeout", props)

            with mock.patch.object(bm.baton_cast, "run_ask", side_effect=AssertionError("must reject before run_ask")):
                for bad_args in (
                    {"project": str(repo), "task": "hi", "members": ["codex", "claude"]},
                    {"project": str(repo), "task": "hi", "members": ["codex"]},
                    {"project": str(repo), "task": "hi", "timeout": 5},
                ):
                    with self.subTest(bad_args=bad_args):
                        resp = bm.handle_request({
                            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {"name": "fleet_ask", "arguments": bad_args},
                        }, store)
                        self.assertTrue(resp["result"]["isError"], resp)
                        err_text = resp["result"]["content"][0]["text"]
                        expected_key = "members" if "members" in bad_args else "timeout"
                        self.assertIn(expected_key, err_text)

            # Real handler invocation with valid single 'member' works end-to-end
            fake_codex = home / "fake-cli-codex"
            fake_codex.write_text(
                "#!/usr/bin/env python3\n"
                "import pathlib, sys\n"
                "_ = sys.stdin.read()\n"
                "args = sys.argv[1:]\n"
                "pathlib.Path(args[args.index('-o') + 1]).write_text('MCP_ASK_OK', encoding='utf-8')\n"
                "sys.stderr.write('session id: s-mcp\\nsandbox: read-only\\n')\n",
                encoding="utf-8",
            )
            fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IXUSR)
            with mock.patch.dict(os.environ, _clean_env(home), clear=True):
                bc.add_member("cli-bot", "codex", [str(fake_codex)], transport="cli")
                ok_resp = bm.handle_request({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "fleet_ask", "arguments": {
                        "project": str(repo), "task": "ping", "member": "cli-bot", "transport": "cli",
                    }},
                }, store)
                self.assertFalse(ok_resp["result"].get("isError"), ok_resp)
                payload = json.loads(ok_resp["result"]["content"][0]["text"])
                self.assertEqual(payload["answer"], "MCP_ASK_OK")


class StopReviewGateFailClosedTests(unittest.TestCase):
    """Item 5: stop_review_gate.py --config, corrupt/unreadable config, and invalid timeout fail closed."""

    def test_stop_gate_custom_config_corrupt_config_and_invalid_timeout_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-stop-r2-") as td:
            home = pathlib.Path(td).resolve()
            script = SKILL_DIR / "stop_review_gate.py"
            fake_baton = home / "fake-baton"
            fake_baton.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'answer': 'BLOCK: custom config used'}))\n",
                encoding="utf-8",
            )
            fake_baton.chmod(0o755)
            base_env = dict(os.environ, HOME=str(home))
            base_env.pop("BATON_STOP_REVIEW_CONFIG", None)
            stop_payload = json.dumps({"hook_event_name": "Stop", "cwd": str(home), "last_assistant_message": "done"})

            # 1. --config is honored on both --enable and Stop execution (without BATON_STOP_REVIEW_CONFIG)
            custom_cfg = home / "custom-stop.json"
            en = subprocess.run(
                [sys.executable, str(script), "--config", str(custom_cfg), "--enable", "--member", "codex", "--timeout", "10"],
                env=base_env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(en.stdout)["enabled"])
            cfg_obj = json.loads(custom_cfg.read_text(encoding="utf-8"))
            cfg_obj["baton_bin"] = str(fake_baton)
            custom_cfg.write_text(json.dumps(cfg_obj), encoding="utf-8")

            stop_custom = subprocess.run(
                [sys.executable, str(script), "--config", str(custom_cfg)],
                input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(stop_custom.stdout)["decision"], "block")
            self.assertIn("custom config used", json.loads(stop_custom.stdout)["reason"])

            # 2. Missing config file remains disabled (silent exit 0)
            missing_cfg = home / "does-not-exist.json"
            stop_missing = subprocess.run(
                [sys.executable, str(script), "--config", str(missing_cfg)],
                input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(stop_missing.stdout.strip(), "")

            # 3. Corrupt JSON, non-object JSON, broken symlink fail closed with block JSON
            for label, content in (("corrupt", "{bad json"), ("list", "[]"), ("bool", "true")):
                with self.subTest(bad_cfg=label):
                    bad_path = home / f"bad-{label}.json"
                    bad_path.write_text(content, encoding="utf-8")
                    res = subprocess.run(
                        [sys.executable, str(script), "--config", str(bad_path)],
                        input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(json.loads(res.stdout)["decision"], "block")

            broken_link = home / "broken.json"
            broken_link.symlink_to(home / "nonexistent-target.json")
            res_link = subprocess.run(
                [sys.executable, str(script), "--config", str(broken_link)],
                input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
            )
            self.assertEqual(json.loads(res_link.stdout)["decision"], "block")

            if os.geteuid() != 0:
                unreadable = home / "unreadable.json"
                unreadable.write_text('{"enabled": true}\n', encoding="utf-8")
                unreadable.chmod(0o000)
                try:
                    res_unr = subprocess.run(
                        [sys.executable, str(script), "--config", str(unreadable)],
                        input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(json.loads(res_unr.stdout)["decision"], "block")
                finally:
                    unreadable.chmod(0o600)

            # 4. Invalid timeout_seconds fails closed via both CLI and run_gate()
            for bad_timeout in ("not-a-number", -5, 0, True):
                with self.subTest(bad_timeout=bad_timeout):
                    t_cfg = home / f"bad-timeout-{type(bad_timeout).__name__}.json"
                    t_cfg.write_text(json.dumps({
                        "enabled": True, "baton_bin": str(fake_baton), "timeout_seconds": bad_timeout,
                    }), encoding="utf-8")
                    res_t = subprocess.run(
                        [sys.executable, str(script), "--config", str(t_cfg)],
                        input=stop_payload, env=base_env, capture_output=True, text=True, check=True,
                    )
                    self.assertEqual(json.loads(res_t.stdout)["decision"], "block")

                    buf = io.StringIO()
                    old_out = sys.stdout
                    try:
                        sys.stdout = buf
                        stop_gate.run_gate(home, {"enabled": True, "baton_bin": str(fake_baton), "timeout_seconds": bad_timeout}, "msg")
                    finally:
                        sys.stdout = old_out
                    self.assertEqual(json.loads(buf.getvalue())["decision"], "block")

            # 5. --status on corrupt config fails non-zero rather than pretending disabled, and --enable --timeout 0 is rejected
            bad_status = subprocess.run(
                [sys.executable, str(script), "--config", str(home / "bad-corrupt.json"), "--status"],
                env=base_env, capture_output=True, text=True,
            )
            self.assertNotEqual(bad_status.returncode, 0)
            bad_enable = subprocess.run(
                [sys.executable, str(script), "--config", str(custom_cfg), "--enable", "--timeout", "0"],
                env=base_env, capture_output=True, text=True,
            )
            self.assertNotEqual(bad_enable.returncode, 0)


class UsageNormalizationAndResumeTests(unittest.TestCase):
    """Item 6: normalize_usage Claude cache_read_input_tokens + Codex resume last vs total."""

    def test_claude_cache_read_input_tokens_and_call_claude_usage(self) -> None:
        usage = br.normalize_usage({
            "input_tokens": 10,
            "cache_creation_input_tokens": 20,
            "cache_read_input_tokens": 300,
            "output_tokens": 40,
        }, source="claude_json")
        self.assertEqual(usage["input_tokens"], 10)
        self.assertEqual(usage["cache_creation_tokens"], 20)
        self.assertEqual(usage["cache_read_tokens"], 300)
        self.assertEqual(usage["output_tokens"], 40)
        self.assertEqual(usage["total_tokens"], 370)

        with tempfile.TemporaryDirectory(prefix="baton-claude-usage-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            _init_git_repo(repo)
            (home / "scenes").mkdir()
            fake_claude = home / "fake-claude"
            fake_claude.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "_ = sys.stdin.read()\n"
                "print(json.dumps({\n"
                "    'type': 'result', 'is_error': False, 'result': 'CLAUDE_CACHE_OK', 'session_id': 'cs-1',\n"
                "    'usage': {'input_tokens': 10, 'cache_creation_input_tokens': 20, 'cache_read_input_tokens': 300, 'output_tokens': 40}\n"
                "}))\n",
                encoding="utf-8",
            )
            fake_claude.chmod(fake_claude.stat().st_mode | stat.S_IXUSR)
            with mock.patch.dict(os.environ, _clean_env(home)):
                bc.add_member("claude-test", "claude", [str(fake_claude)])
                res = bc.run_ask(repo, "check", to="claude-test", allow_nested=True)
            self.assertEqual(res["usage"]["cache_read_tokens"], 300)
            self.assertEqual(res["usage"]["cache_creation_tokens"], 20)
            self.assertEqual(res["usage"]["total_tokens"], 370)

    def test_codex_resume_uses_turn_last_usage_and_preserves_thread_total_usage(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-codex-resume-u-") as td:
            root = pathlib.Path(td).resolve()
            srv = root / "app-srv"
            srv.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "def send(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()\n"
                "for raw in sys.stdin:\n"
                "    m = json.loads(raw); mid, meth = m.get('id'), m.get('method')\n"
                "    if meth == 'initialize': send({'id': mid, 'result': {}})\n"
                "    elif meth == 'thread/resume': send({'id': mid, 'result': {'thread': {'id': 'thr-resumed'}, 'sandbox': 'read-only'}})\n"
                "    elif meth == 'turn/start':\n"
                "        send({'id': mid, 'result': {'turn': {'id': 'turn-2', 'status': 'inProgress'}}})\n"
                "        send({'method': 'thread/tokenUsage/updated', 'params': {'threadId': 'thr-resumed', 'turnId': 'turn-2', 'tokenUsage': {\n"
                "            'total': {'inputTokens': 500, 'cachedInputTokens': 120, 'outputTokens': 100, 'totalTokens': 600},\n"
                "            'last': {'inputTokens': 50, 'cachedInputTokens': 15, 'outputTokens': 10, 'totalTokens': 60},\n"
                "            'modelContextWindow': 200000}}})\n"
                "        send({'method': 'item/completed', 'params': {'threadId': 'thr-resumed', 'item': {'type': 'agentMessage', 'phase': 'final_answer', 'text': 'RESUMED_OK'}}})\n"
                "        send({'method': 'turn/completed', 'params': {'threadId': 'thr-resumed', 'turn': {'id': 'turn-2', 'status': 'completed'}}})\n",
                encoding="utf-8",
            )
            srv.chmod(0o755)
            with br.CodexAppServerSession([str(srv)], cwd=root, env=os.environ, log=io.StringIO(), deadline=time.time() + 10) as sess:
                res = sess.run_turn("follow up", sandbox="read-only", resume_thread="thr-resumed")
            self.assertEqual(res["usage"]["input_tokens"], 50)
            self.assertEqual(res["usage"]["cache_read_tokens"], 15)
            self.assertEqual(res["usage"]["output_tokens"], 10)
            self.assertEqual(res["usage"]["total_tokens"], 60)
            self.assertEqual(res["usage"]["thread_total_usage"]["total_tokens"], 600)
            self.assertEqual(res["usage"]["thread_total_usage"]["input_tokens"], 500)
            self.assertEqual(res["usage"]["model_context_window"], 200000)


class CodexTurnInterruptTests(unittest.TestCase):
    """Item 7: Codex app-server timeout and cancel send JSON-RPC turn/interrupt before teardown."""

    def _write_interrupt_server(self, root: pathlib.Path, req_log: pathlib.Path) -> pathlib.Path:
        srv = root / "app-srv-int"
        srv.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            f"log_p = pathlib.Path({str(req_log)!r})\n"
            "def send(o): sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()\n"
            "for raw in sys.stdin:\n"
            "    raw = raw.strip()\n"
            "    if not raw: continue\n"
            "    m = json.loads(raw)\n"
            "    with open(log_p, 'a', encoding='utf-8') as fh:\n"
            "        fh.write(json.dumps(m) + '\\n')\n"
            "    mid, meth = m.get('id'), m.get('method')\n"
            "    params = m.get('params') or {}\n"
            "    if meth == 'initialize': send({'id': mid, 'result': {}})\n"
            "    elif meth == 'thread/start': send({'id': mid, 'result': {'thread': {'id': 'thr-int-1'}, 'sandbox': 'read-only'}})\n"
            "    elif meth == 'turn/start':\n"
            "        turn = {'id': 'turn-int-1', 'status': 'inProgress'}\n"
            "        send({'id': mid, 'result': {'turn': turn}})\n"
            "        send({'method': 'turn/started', 'params': {'threadId': 'thr-int-1', 'turn': turn}})\n"
            "    elif meth == 'turn/interrupt':\n"
            "        send({'id': mid, 'result': {}})\n"
            "        send({'method': 'turn/completed', 'params': {'threadId': params.get('threadId'), 'turn': {'id': params.get('turnId'), 'status': 'interrupted'}}})\n",
            encoding="utf-8",
        )
        srv.chmod(0o755)
        return srv

    def test_timeout_and_cancel_send_turn_interrupt_with_thread_and_turn_ids(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-int-") as td:
            root = pathlib.Path(td).resolve()
            req_log = root / "requests.jsonl"
            srv = self._write_interrupt_server(root, req_log)

            # 1) Timeout triggers turn/interrupt before raising timeout error and closing session
            with self.assertRaises(br.CodexAppServerError) as ctx:
                with br.CodexAppServerSession([str(srv)], cwd=root, env=os.environ, log=io.StringIO(), deadline=time.time() + 0.4) as sess:
                    sess.run_turn("hang forever", sandbox="read-only", interrupt_grace=1.5)
            self.assertEqual(ctx.exception.failure["error_class"], "timeout")
            reqs = [json.loads(ln) for ln in req_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            interrupts = [r for r in reqs if r.get("method") == "turn/interrupt"]
            self.assertEqual(len(interrupts), 1)
            self.assertEqual(interrupts[0]["params"], {"threadId": "thr-int-1", "turnId": "turn-int-1"})

            # 2) Explicit cancel_event sends turn/interrupt and returns cancelled turn status
            req_log.unlink()
            cancel_ev = threading.Event()
            threading.Timer(0.25, cancel_ev.set).start()
            with br.CodexAppServerSession([str(srv)], cwd=root, env=os.environ, log=io.StringIO(), deadline=time.time() + 10.0) as sess:
                res = sess.run_turn("wait for cancel", sandbox="read-only", cancel_event=cancel_ev, interrupt_grace=1.5)
            self.assertEqual(res["status"], "cancelled")
            self.assertEqual(res["failure"]["error_class"], "cancelled")
            reqs2 = [json.loads(ln) for ln in req_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            interrupts2 = [r for r in reqs2 if r.get("method") == "turn/interrupt"]
            self.assertEqual(len(interrupts2), 1)
            self.assertEqual(interrupts2[0]["params"], {"threadId": "thr-int-1", "turnId": "turn-int-1"})


class JobTraceAndForegroundStateTests(unittest.TestCase):
    """Items 8 & 9: running job trace emits live events, and foreground ask job shows running."""

    def _setup_slow_cli(self, home: pathlib.Path, started_flag: pathlib.Path, release_flag: pathlib.Path) -> pathlib.Path:
        cli_bin = home / "slow-cli-codex"
        cli_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import pathlib, sys, time\n"
            "_ = sys.stdin.read()\n"
            f"pathlib.Path({str(started_flag)!r}).write_text('started', encoding='utf-8')\n"
            f"deadline = time.time() + 15.0\n"
            f"while not pathlib.Path({str(release_flag)!r}).exists() and time.time() < deadline:\n"
            "    time.sleep(0.05)\n"
            "args = sys.argv[1:]\n"
            "pathlib.Path(args[args.index('-o') + 1]).write_text('SLOW_CLI_DONE', encoding='utf-8')\n"
            "sys.stderr.write('session id: s-slow\\nsandbox: read-only\\n')\n",
            encoding="utf-8",
        )
        cli_bin.chmod(cli_bin.stat().st_mode | stat.S_IXUSR)
        return cli_bin

    def test_background_job_trace_has_live_events_while_running_and_merges_completion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-bg-trace-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            _init_git_repo(repo)
            (home / "scenes").mkdir()
            started_flag = home / "bg.started"
            release_flag = home / "bg.release"
            slow_cli = self._setup_slow_cli(home, started_flag, release_flag)
            env = _clean_env(home)

            subprocess.run(
                [str(CLI), "fleet", "member", "slow-bot", "codex", "--transport", "cli", "--", str(slow_cli)],
                cwd=repo, env=env, capture_output=True, text=True, check=True,
            )
            start = subprocess.run(
                [str(CLI), "fleet", "job", "start", "trace while running", "--to", "slow-bot", "--json"],
                cwd=repo, env=env, capture_output=True, text=True, check=True,
            )
            jid = json.loads(start.stdout)["id"]

            deadline = time.time() + 10.0
            while not started_flag.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "background worker did not reach CLI execution in time")

            try:
                st = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "status", jid, "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                self.assertEqual(st["status"], "running", st)

                live_trace = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "trace", jid, "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                self.assertEqual(live_trace["status"], "running")
                live_types = [ev.get("type") for ev in live_trace["events"]]
                self.assertTrue(live_types, live_trace)
                self.assertIn("ask_started", live_types)
                self.assertIn("attempt_started", live_types)
            finally:
                release_flag.write_text("go", encoding="utf-8")

            done_deadline = time.time() + 10.0
            final_st = {}
            while time.time() < done_deadline:
                final_st = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "status", jid, "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                if final_st["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            self.assertEqual(final_st.get("status"), "completed", final_st)
            final_trace = json.loads(subprocess.run(
                [str(CLI), "fleet", "job", "trace", jid, "--json"],
                cwd=repo, env=env, capture_output=True, text=True, check=True,
            ).stdout)
            final_types = [ev.get("type") for ev in final_trace["events"]]
            self.assertIn("ask_started", final_types)
            self.assertIn("run_complete", final_types)
            self.assertIn("job_finished", final_types)
            serialized = [json.dumps(ev, sort_keys=True) for ev in final_trace["events"]]
            self.assertEqual(len(serialized), len(set(serialized)))

    def test_foreground_fleet_ask_job_shows_running_not_queued_while_executing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="baton-fg-run-") as td:
            home = pathlib.Path(td).resolve()
            repo = home / "repo"
            _init_git_repo(repo)
            (home / "scenes").mkdir()
            started_flag = home / "fg.started"
            release_flag = home / "fg.release"
            slow_cli = self._setup_slow_cli(home, started_flag, release_flag)
            env = _clean_env(home)

            subprocess.run(
                [str(CLI), "fleet", "member", "slow-bot", "codex", "--transport", "cli", "--", str(slow_cli)],
                cwd=repo, env=env, capture_output=True, text=True, check=True,
            )
            fg_proc = subprocess.Popen(
                [str(CLI), "fleet", "ask", "foreground check", "--to", "slow-bot", "--json"],
                cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.time() + 10.0
                while not started_flag.exists() and time.time() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started_flag.exists(), "foreground ask did not reach CLI execution in time")

                rows = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "list", "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                self.assertEqual(len(rows), 1, rows)
                fg_row = rows[0]
                self.assertTrue(fg_row["foreground"])
                self.assertEqual(fg_row["status"], "running", fg_row)
                self.assertEqual(fg_row["phase"], "running", fg_row)

                st = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "status", fg_row["id"], "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                self.assertEqual(st["status"], "running")

                trace = json.loads(subprocess.run(
                    [str(CLI), "fleet", "job", "trace", fg_row["id"], "--json"],
                    cwd=repo, env=env, capture_output=True, text=True, check=True,
                ).stdout)
                self.assertTrue(trace["events"])
                self.assertIn("job_running", [e.get("type") for e in trace["events"]])
            finally:
                release_flag.write_text("go", encoding="utf-8")

            out, err = fg_proc.communicate(timeout=15)
            self.assertEqual(fg_proc.returncode, 0, out + err)
            res = json.loads(out)
            self.assertEqual(res["answer"], "SLOW_CLI_DONE")
            done_st = json.loads(subprocess.run(
                [str(CLI), "fleet", "job", "status", res["job_id"], "--json"],
                cwd=repo, env=env, capture_output=True, text=True, check=True,
            ).stdout)
            self.assertEqual(done_st["status"], "completed")


if __name__ == "__main__":
    unittest.main()

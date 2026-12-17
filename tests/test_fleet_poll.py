"""Integration tests for local tmux/pty poll-observed stewarded runs (P2-A)."""
from __future__ import annotations

import json
import copy
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet as bf  # noqa: E402
import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
from fleet_test_support import FleetHarness, wait_until  # noqa: E402


def make_stub_cli(path: pathlib.Path, name: str, *, use_osc: bool, write_done: bool,
                  slow_round2: float = 0.0) -> None:
    script = f"""#!/usr/bin/env python3
import hashlib, json, os, pathlib, re, select, sys, time

USE_OSC = {use_osc!r}
WRITE_DONE = {write_done!r}
SLOW_ROUND2 = {slow_round2!r}
NAME = {name!r}
round_num = 0
done_path_s = ""

def emit_osc(st):
    if USE_OSC:
        sys.stdout.write(f"\\x1b]7501;state={{st}}:app={{NAME}}\\x1b\\\\")
        sys.stdout.flush()

def prompt():
    emit_osc("idle")
    sys.stdout.write("\\n❯ ")
    sys.stdout.flush()

prompt()

while True:
    lines = []
    while True:
        ln = sys.stdin.readline()
        if not ln:
            sys.exit(0)
        lines.append(ln)
        text = "".join(lines)
        if (re.search(r"<!-- baton-round: \\d+ [0-9a-f]+ -->", text)
                and re.search(r"<!-- baton-round-end: \\d+ [0-9a-f]+ -->", text)):
            while select.select([sys.stdin], [], [], 0.15)[0]:
                extra = sys.stdin.readline()
                if not extra:
                    break
                lines.append(extra)
            break
    prompt_text = "".join(lines)
    round_num += 1
    emit_osc("working")
    m_rep = re.search(r"(?:result report to:|result report at:)\\s*`([^`]+)`", prompt_text)
    m_done = re.search(r"([/A-Za-z0-9_.-]+\\.done\\.json)", prompt_text)
    if m_done:
        done_path_s = m_done.group(1)
    rpath = pathlib.Path(m_rep.group(1)) if m_rep else None
    dpath = pathlib.Path(done_path_s) if done_path_s else None
    if dpath is None and rpath is not None:
        dpath = rpath.with_suffix(".done.json")
    if round_num > 1:
        time.sleep(SLOW_ROUND2 if SLOW_ROUND2 > 0 else 0.08)
    if rpath:
        rpath.parent.mkdir(parents=True, exist_ok=True)
        head = re.search(r"<!-- baton-round: \\d+ [0-9a-f]+ -->", prompt_text)
        tail = re.search(r"<!-- baton-round-end: \\d+ [0-9a-f]+ -->", prompt_text)
        parts = []
        if head:
            parts.append(head.group(0))
        parts.append(f"### poll report {{NAME}} round {{round_num}}")
        parts.append("prompt-sha " + hashlib.sha256(prompt_text.encode("utf-8")).hexdigest())
        if tail:
            parts.append(tail.group(0))
        rpath.write_text("\\n".join(parts) + "\\n", encoding="utf-8")
    if WRITE_DONE and dpath:
        dpath.parent.mkdir(parents=True, exist_ok=True)
        dpath.write_text(json.dumps({{"status": "done", "summary": f"{{NAME}} round {{round_num}} ok"}}), encoding="utf-8")
    prompt()
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def round_of(h, rp, worker="w1", n=1):
    return next((r for r in h.rounds(rp) if r.get("worker") == worker and int(r.get("round") or 0) == n), None)


def wait_round(h, rp, worker="w1", n=1, states=None, *, timeout=12.0):
    def _pred():
        r = round_of(h, rp, worker, n)
        if not r:
            return None
        if states is not None and r.get("state") not in states:
            return None
        return r
    return wait_until(_pred, timeout=timeout)


class PollIntegrationTests(unittest.TestCase):
    def make_harness(self, stubs, *, tmux=False):
        h = FleetHarness(prefix="baton-poll-it-")
        self.addCleanup(h.close)
        stub_bin = h.root / "stub_bin"
        stub_bin.mkdir()
        for name, cfg in stubs.items():
            make_stub_cli(stub_bin / name, name, **cfg)
        sock_dir = pathlib.Path(tempfile.mkdtemp(prefix="bp-", dir="/tmp"))
        self.addCleanup(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
        py_dir = str(pathlib.Path(sys.executable).resolve().parent)
        env = {
            "PATH": f"{stub_bin}:{py_dir}:/usr/bin:/bin",
            "BATON_PTY_SOCK_DIR": str(sock_dir),
            "BATON_TMUX_BIN": "",
            "BATON_FLEET_STEWARD_POLL_SECONDS": "0.02",
            "BATON_FLEET_QUIET_SECONDS": "0.06",
            "BATON_FLEET_SCREEN_POLL_SECONDS": "0.02",
        }
        if tmux:
            tmux_bin = shutil.which("tmux")
            if not tmux_bin:
                self.skipTest("tmux is not installed")
            tsock = f"baton-poll-{os.getpid()}-{int(time.time() * 1000) % 1000000}"
            env["BATON_TMUX_BIN"] = tmux_bin
            env["BATON_TMUX_SOCKET"] = tsock
            def _kill_tmux():
                import subprocess
                try:
                    subprocess.run([tmux_bin, "-L", tsock, "kill-server"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                except Exception:
                    pass
            self.addCleanup(_kill_tmux)
        h.set_env(**env)
        h.start()
        return h

    def dispatch_poll(self, h, worker_spec, **kwargs):
        kwargs.setdefault("backend", "pty")
        kwargs.setdefault("require_supervision", True)
        kwargs.setdefault("goal", "poll observation task")
        kwargs.setdefault("bg", True)
        mf = h.dispatch(worker_specs=(worker_spec,), **kwargs)
        self.addCleanup(self._safe_clean, h, mf["run_id"])
        return mf

    @staticmethod
    def _safe_clean(h, run_id):
        try:
            h.manager.clean(h.project, run_id, purge_reports=True)
        except Exception:
            pass

    def test_poll_pty_screen_done_sentinel_round_followup_and_clean(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = self.dispatch_poll(h, "w1:pi:ro:poll task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        sup = mf.get("supervision") or {}
        self.assertEqual(mf.get("backend"), "pty")
        self.assertEqual(mf.get("round_protocol"), fs.ROUND_PROTOCOL)
        self.assertEqual(sup.get("mode"), "stewarded")
        self.assertEqual(sup.get("reason"), "local_poll_backend")
        caps = sup.get("capabilities") or {}
        self.assertEqual(caps.get("observation_mode"), "poll")
        self.assertEqual(caps.get("poll_backend"), "pty")
        self.assertFalse(caps.get("auto_ack"))
        self.assertFalse(caps.get("auto_ack_capable"))
        self.assertTrue(caps.get("reported_status"))
        self.assertTrue(caps.get("screen"))
        self.assertTrue(caps.get("prompt_ready"))
        self.assertEqual(sup.get("observation_mode"), "poll")
        self.assertEqual(sup.get("backend"), "pty")
        self.assertIsNone(fs.read_controller(rp))
        ctl = fs.read_control(rp)
        self.assertEqual(ctl.get("backend"), "pty")
        self.assertEqual(ctl.get("observation_mode"), "poll")
        self.assertEqual(ctl.get("state"), "open")

        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertEqual(rnd1.get("outcome"), "settled")
        self.assertIn("done_sentinel_observed", rnd1.get("start_evidence") or [])
        self.assertTrue(rnd1.get("natural_completion_observed"))
        self.assertFalse(rnd1.get("auto_acked"))
        self.assertFalse(rnd1.get("delivery_acknowledged"))
        obs1 = rnd1.get("last_observation") or {}
        self.assertEqual(obs1.get("observation_mode"), "poll")
        self.assertEqual(obs1.get("done_status"), "done")

        st = h.manager.status(h.project, rid)
        ctl_view = st.get("controller") or {}
        self.assertTrue(ctl_view.get("poll_mode"))
        self.assertEqual(ctl_view.get("observation_mode"), "poll")
        self.assertEqual(ctl_view.get("state"), "attached")
        self.assertTrue(ctl_view.get("lease_fresh"))
        self.assertFalse(st.get("orphan"))
        self.assertFalse(st.get("orphan_worker_count"))
        self.assertFalse(((st.get("supervision") or {}).get("capabilities") or {}).get("auto_ack"))

        eps = [e for e in (h.inbox(rp).get("episodes") or []) if int(e.get("round") or 0) == 1]
        settled_eps = [e for e in eps if e.get("kind") == "settled"]
        self.assertTrue(settled_eps, eps)
        self.assertTrue(all(not e.get("wake") for e in settled_eps))
        self.assertTrue(all(e.get("tier") == 1 for e in settled_eps))

        # Adopt is hc-only and must reject poll runs before touching any caller identity.
        with self.assertRaises(ValueError) as cm:
            h.manager.adopt(h.project, rid)
        self.assertIn("local hc", str(cm.exception))

        # Follow-up round is queued and delivered by the steward's poll send path.
        sent = h.manager.send_to_worker(h.project, "w1", "round two follow-up", run_id=rid)
        self.assertTrue(sent.get("accepted"), sent)
        self.assertEqual(sent.get("backend"), "pty")
        rnd2 = wait_round(h, rp, "w1", 2, states=fs.TERMINAL_ROUND_STATES, timeout=15.0)
        self.assertIsNotNone(rnd2, "round 2 did not settle")
        self.assertEqual(rnd2.get("state"), "settled")
        self.assertEqual(rnd2.get("outcome"), "settled")
        self.assertFalse(rnd2.get("auto_acked"))
        self.assertIn("done_sentinel_observed", rnd2.get("start_evidence") or [])
        report2 = pathlib.Path(rnd2["report"]["path"]).read_text(encoding="utf-8")
        self.assertIn("round 2", report2)
        base2 = rnd2.get("baseline") or {}
        self.assertIn("done_mtime_ns", base2)
        self.assertIsNotNone(base2.get("done_mtime_ns"))

        cleaned = h.manager.clean(h.project, rid)
        self.assertEqual(cleaned.get("backend"), "pty")
        self.assertEqual(cleaned.get("cleanup_errors"), [])
        self.assertIn(mf["workers"][0]["terminal"], cleaned.get("cleaned_terminals") or [])

    def test_poll_pty_osc_only_adapter_settles_without_done_sentinel(self):
        h = self.make_harness({"codex": {"use_osc": True, "write_done": False}})
        mf = self.dispatch_poll(h, "w1:codex:ro:osc poll task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        sup = mf.get("supervision") or {}
        self.assertEqual(sup.get("reason"), "local_poll_backend")
        self.assertEqual((sup.get("capabilities") or {}).get("poll_backend"), "pty")
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES, timeout=15.0)
        self.assertIsNotNone(rnd1, "OSC-only poll round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertEqual(rnd1.get("outcome"), "settled")
        self.assertFalse(rnd1.get("auto_acked"))
        self.assertIsNone((rnd1.get("last_observation") or {}).get("done_status"))
        self.assertTrue((rnd1.get("last_observation") or {}).get("osc_reported"))
        self.assertTrue((h.manager.status(h.project, rid).get("controller") or {}).get("poll_mode"))

        sent = h.manager.send_to_worker(h.project, "w1", "second osc round", run_id=rid)
        self.assertTrue(sent.get("accepted"), sent)
        rnd2 = wait_round(h, rp, "w1", 2, states=fs.TERMINAL_ROUND_STATES, timeout=15.0)
        self.assertIsNotNone(rnd2, "OSC-only poll round 2 did not settle")
        self.assertEqual(rnd2.get("state"), "settled")
        self.assertIn("round 2", pathlib.Path(rnd2["report"]["path"]).read_text(encoding="utf-8"))
        cleaned = h.manager.clean(h.project, rid)
        self.assertEqual(cleaned.get("cleanup_errors"), [])

    def test_poll_tmux_osc_adapter_settles_round_followup_and_clean(self):
        h = self.make_harness({"codex": {"use_osc": True, "write_done": False}}, tmux=True)
        mf = self.dispatch_poll(h, "w1:codex:ro:tmux poll task", backend="tmux")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        sup = mf.get("supervision") or {}
        self.assertEqual(mf.get("backend"), "tmux")
        self.assertEqual(sup.get("mode"), "stewarded")
        self.assertEqual(sup.get("reason"), "local_poll_backend")
        self.assertEqual((sup.get("capabilities") or {}).get("poll_backend"), "tmux")
        self.assertEqual(sup.get("observation_mode"), "poll")
        self.assertIsNone(fs.read_controller(rp))
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES, timeout=20.0)
        self.assertIsNotNone(rnd1, "tmux poll round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertFalse(rnd1.get("auto_acked"))
        obs1 = rnd1.get("last_observation") or {}
        self.assertEqual(obs1.get("observation_mode"), "poll")
        self.assertTrue(obs1.get("osc_reported"))
        self.assertEqual(obs1.get("observation_source"), "osc7501")
        st = h.manager.status(h.project, rid)
        ctl_view = st.get("controller") or {}
        self.assertTrue(ctl_view.get("poll_mode"))
        self.assertEqual(ctl_view.get("backend"), "tmux")
        self.assertEqual(ctl_view.get("state"), "attached")
        self.assertFalse(st.get("orphan"))
        sent = h.manager.send_to_worker(h.project, "w1", "tmux follow-up", run_id=rid)
        self.assertTrue(sent.get("accepted"), sent)
        rnd2 = wait_round(h, rp, "w1", 2, states=fs.TERMINAL_ROUND_STATES, timeout=20.0)
        self.assertIsNotNone(rnd2, "tmux poll round 2 did not settle")
        self.assertEqual(rnd2.get("state"), "settled")
        self.assertIn("round 2", pathlib.Path(rnd2["report"]["path"]).read_text(encoding="utf-8"))
        cleaned = h.manager.clean(h.project, rid)
        self.assertEqual(cleaned.get("backend"), "tmux")
        self.assertEqual(cleaned.get("cleanup_errors"), [])
        self.assertIn(mf["workers"][0]["terminal"], cleaned.get("cleaned_terminals") or [])

    def test_poll_collect_show_use_active_round_baseline_not_stale_done(self):
        h = self.make_harness({
            "codex": {"use_osc": True, "write_done": True, "slow_round2": 2.5},
        })
        mf = self.dispatch_poll(h, "w1:codex:ro:poll active round view")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES, timeout=20.0)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        done_path = pathlib.Path(mf["workers"][0]["done_path"])
        self.assertTrue(done_path.is_file(), "round 1 should leave a done sentinel")

        sent = h.manager.send_to_worker(h.project, "w1", "slow follow-up", run_id=rid)
        self.assertTrue(sent.get("accepted"), sent)

        def _active_working():
            r = round_of(h, rp, "w1", 2)
            if not r or r.get("state") in fs.TERMINAL_ROUND_STATES:
                return None
            try:
                collected = h.manager.collect(h.project, rid)
            except Exception:
                return None
            w = collected["workers"][0]
            if w.get("active_round") != 2:
                return None
            if w.get("status") == "working" and w.get("working") is True:
                return w
            return None

        worker = wait_until(_active_working, timeout=1.8, interval=0.03)
        self.assertIsNotNone(worker, "round 2 never reported working via collect")
        self.assertEqual(worker.get("status"), "working")
        self.assertTrue(worker.get("working"))

        shown = h.manager.show_worker(h.project, "w1", run_id=rid)
        self.assertEqual(shown.get("status"), "working")
        self.assertTrue(shown.get("working"))
        self.assertEqual(shown.get("active_round"), 2)

        rnd2 = wait_round(h, rp, "w1", 2, states=fs.TERMINAL_ROUND_STATES, timeout=20.0)
        self.assertIsNotNone(rnd2, "round 2 did not settle")
        self.assertEqual(rnd2.get("state"), "settled")
        self.assertEqual(h.manager.clean(h.project, rid).get("cleanup_errors"), [])

    def test_poll_dispatch_keyboard_interrupt_cleans_up_spawned_worker(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        spawned = []
        orig_spawn = bf.PtyBackend.spawn_worker

        def _wrapped_spawn(backend_self, **kwargs):
            meta = orig_spawn(backend_self, **kwargs)
            spawned.append(meta)
            return meta

        captured = {}

        def _interrupt(*args, **kwargs):
            paths = kwargs.get("paths")
            captured["ctl"] = fs.read_control(paths) if paths is not None else None
            raise KeyboardInterrupt("simulated dispatch interrupt")

        with mock.patch.object(bf.PtyBackend, "spawn_worker", _wrapped_spawn), \
                mock.patch.object(bf.FleetManager, "_init_v2_sidecar", _interrupt):
            with self.assertRaises(KeyboardInterrupt):
                h.dispatch(
                    worker_specs=("w1:pi:ro:interrupted poll dispatch",),
                    backend="pty", require_supervision=True,
                    goal="interrupted poll dispatch", bg=True,
                )
        self.assertEqual(len(spawned), 1)
        ctl = captured.get("ctl")
        self.assertIsInstance(ctl, dict)
        self.assertEqual(ctl.get("state"), "provisional")
        recorded = ctl.get("spawned_workers") or []
        self.assertEqual([e.get("name") for e in recorded], ["w1"])
        self.assertTrue(recorded[0].get("sock_path"))
        meta = spawned[0]
        self.assertFalse(pathlib.Path(meta["sock_path"]).exists())
        self.assertFalse(bf.PtyBackend._pid_is_alive(meta["pty_pid"]))
        self.assertFalse(bf.PtyBackend._pid_is_alive(meta["holder_pid"]))
        fdir = h.manager._fleets_dir(h.project, is_git=False)
        self.assertEqual(list(fdir.glob(".fl-*.control.json")), [])
        self.assertEqual(list(fdir.glob("fl-*")), [])

    def test_sentinel_provisional_cleanup_terminates_spawned_pty_workers(self):
        h = FleetHarness(prefix="baton-poll-prov-")
        self.addCleanup(h.close)
        sock_dir = pathlib.Path(tempfile.mkdtemp(prefix="bp-prov-", dir="/tmp"))
        self.addCleanup(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
        h.set_env(BATON_PTY_SOCK_DIR=str(sock_dir))
        h.start()
        fdir = h.root / "fleets"
        fdir.mkdir(parents=True)
        run_id = "fl-prov-1a2b"
        rdir = fdir / run_id
        workers_dir = rdir / "workers"
        workers_dir.mkdir(parents=True)
        paths = fs.RunPaths(fdir, run_id)
        epoch = 11
        fs.create_provisional_control(
            paths, owner_pid=999999, owner_lstart=None, boot_id=None,
            workers=["w1", "w2"], epoch=epoch, backend="pty",
            observation_mode="poll",
        )
        rt = bf.PtyBackend()
        metas = {}
        for name in ("w1", "w2"):
            meta = rt.spawn_worker(
                run_id=run_id, worker={"name": name, "agent": "pi", "mode": "ro"},
                work_cwd=h.project,
                cmd_argv=[sys.executable, "-u", "-c",
                          "import time; print('ready', flush=True); time.sleep(60)"],
                short_tok="1a2b", parent_addr="", owned_coord=False, machine=None,
                split=False, rdir=rdir, workers_dir=workers_dir,
                report_path=workers_dir / f"{name}.md",
                done_path=workers_dir / f"{name}.done.json",
                project=h.project, ui_ctx={}, worker_index=0,
            )
            metas[name] = meta
            if name == "w1":
                self.assertTrue(fs.record_control_spawn(
                    paths, expected_epoch=epoch,
                    worker={
                        "name": name, "backend": "pty", "terminal": meta["terminal"],
                        "sock_path": meta["sock_path"], "state_path": meta["state_path"],
                        "holder_pid": meta["holder_pid"], "pty_pid": meta["pty_pid"],
                        "log_path": meta["log_path"], "done_path": meta["done_path"],
                    },
                ))
        ctl = fs.read_control(paths)
        self.assertEqual(len(ctl.get("spawned_workers") or []), 1)
        sentinel = bst.Sentinel(paths, h.project, epoch, dispatch_pid=999999, dispatch_lstart="")
        sentinel._cleanup_orphan_provisional(ctl)
        closing = fs.read_control(paths) or {}
        self.assertEqual(closing.get("state"), "closing")
        self.assertEqual(closing.get("reason"), "dispatch_owner_lost")
        for name, meta in metas.items():
            proc = rt._spawned_procs.get(meta["sock_path"])
            if proc is not None:
                proc.wait(timeout=3.0)
            self.assertFalse(pathlib.Path(meta["sock_path"]).exists(), f"{name} socket still present")
            self.assertFalse(bf.PtyBackend._pid_is_alive(meta["pty_pid"]), f"{name} child still alive")
            self.assertFalse(bf.PtyBackend._pid_is_alive(meta["holder_pid"]), f"{name} holder still alive")
        self.assertFalse(rdir.exists(), "unpublished poll run dir should be removed")

    def test_prepare_probes_sidecar_state_projection_not_raw_manifest_flag(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = self.dispatch_poll(h, "w1:pi:ro:state projection task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        bst.stop_supervisor(rp, timeout=2.0)
        with fs.run_lock(rp):
            manifest = fs.read_json(rp.manifest, None)
            state = fs.SidecarStore(rp).load_state()
        epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
        st = bst.Steward(rp, h.project, epoch)
        active = copy.deepcopy(rnd1)
        active.update({
            "round": 2, "state": "delivered",
            "baseline": dict(active.get("baseline") or {}, done_mtime_ns=None, log_size=0),
        })
        # Stale raw manifest flag (True) must not hide a fresh sentinel when
        # sidecar state says the unknown delivery was already resolved.
        manifest_a = copy.deepcopy(manifest)
        manifest_a["workers"][0]["last_delivery_unknown"] = True
        state_a = copy.deepcopy(state)
        state_a["workers"]["w1"]["last_delivery_unknown"] = False
        prep_a = st._prepare(manifest_a, [active], state=state_a)
        self.assertEqual(prep_a["w1"].get("done_status"), "done")
        # Conversely a follow-up delivery_unknown that exists only in sidecar
        # state must suppress the done sentinel even if raw manifest is False.
        manifest_b = copy.deepcopy(manifest)
        manifest_b["workers"][0]["last_delivery_unknown"] = False
        state_b = copy.deepcopy(state)
        state_b["workers"]["w1"]["last_delivery_unknown"] = True
        prep_b = st._prepare(manifest_b, [active], state=state_b)
        self.assertIsNone(prep_b["w1"].get("done_status"))

    def test_acknowledge_clears_stale_manifest_flag_and_unblocks_gate(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = self.dispatch_poll(h, "w1:pi:ro:ack stale flag task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        bst.stop_supervisor(rp, timeout=2.0)
        epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
        # Raw manifest projection left true while sidecar cleared: gate must
        # trust sidecar and an already-settled ACK must clear the projection.
        with fs.run_lock(rp):
            store = fs.SidecarStore(rp)
            manifest = fs.read_json(rp.manifest, None)
            manifest["workers"][0]["last_delivery_unknown"] = True
            state = store.load_state()
            state["workers"]["w1"]["last_delivery_unknown"] = False
            store.commit_locked(
                manifest, state=state,
                expected_epoch=(fs.read_control(rp) or {}).get("epoch"),
            )
        loaded = h.manifest(rid)
        loaded_state = h.state(rp)
        reason, settled = h.manager._v2_gate_locked(
            loaded, loaded_state, h.queue(rp), h.rounds(rp), "w1", loaded["workers"][0],
        )
        self.assertIsNone(reason)
        self.assertIsNotNone(settled)
        out = h.manager.acknowledge_worker(h.project, "w1", reason="already inspected")
        self.assertTrue(out.get("already_acknowledged"))
        self.assertFalse(h.manifest(rid)["workers"][0].get("last_delivery_unknown"))
        # Main delivery_unknown ACK path clears both sidecar and raw manifest.
        with fs.run_lock(rp):
            store = fs.SidecarStore(rp)
            manifest = fs.read_json(rp.manifest, None)
            state = store.load_state()
            sw = store.state_worker(state, "w1")
            r2 = fs.new_round_doc(
                run_id=rid, worker="w1", round_num=2, delivery_id="r2unknown0001",
                prompt_sha256="0" * 64, baseline=dict(rnd1.get("baseline") or {}),
                report_path=str(rnd1["report"]["path"]),
                report_writable=bool(rnd1["report"].get("writable", True)),
                binding=str(rnd1.get("binding") or "report_token"),
                token_policy=str(rnd1.get("token_policy") or "preferred"),
                final_evidence=str(rnd1.get("final_evidence") or "auto"),
                round_state="delivery_unknown",
            )
            r2["delivery_unknown"] = True
            r2["start_evidence"] = ["working_observed"]
            r2["delivery_attempt_epoch"] = time.time()
            manifest["workers"][0]["last_delivery_unknown"] = True
            sw["last_delivery_unknown"] = True
            sw["phase"] = "delivery_unknown"
            sw["delivery_phase"] = "unknown"
            sw["pending_round"] = 2
            sw["delivery_id"] = "r2unknown0001"
            store.commit_locked(
                manifest, state=state, rounds=[r2],
                expected_epoch=(fs.read_control(rp) or {}).get("epoch"),
            )
        out2 = h.manager.acknowledge_worker(h.project, "w1", reason="saw round 2 output")
        self.assertTrue(out2.get("delivery_acknowledged"))
        self.assertFalse(h.manifest(rid)["workers"][0].get("last_delivery_unknown"))
        self.assertFalse(h.state(rp)["workers"]["w1"].get("last_delivery_unknown"))
        r2_after = next(r for r in h.rounds(rp) if r.get("worker") == "w1" and int(r.get("round") or 0) == 2)
        self.assertEqual(r2_after.get("state"), "delivered")
        self.assertTrue(r2_after.get("delivery_acknowledged"))

    def test_followup_poll_send_refreshes_done_sentinel_baseline(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = self.dispatch_poll(h, "w1:pi:ro:baseline refresh task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        bst.stop_supervisor(rp, timeout=2.0)
        manifest = h.manifest(rid)
        worker = manifest["workers"][0]
        done_path = pathlib.Path(worker["done_path"])
        self.assertTrue(done_path.is_file(), "round 1 sentinel missing")
        expected_mtime = done_path.stat().st_mtime_ns
        epoch = int((fs.read_control(rp) or {}).get("epoch") or 0)
        # Simulate a follow-up reservation whose stored baseline predates the
        # late sentinel from round 1 (done_mtime_ns=None -> looks fresh).
        stale_baseline = dict(rnd1.get("baseline") or {})
        stale_baseline.update({"done_mtime_ns": None, "log_size": 0})
        r2 = fs.new_round_doc(
            run_id=rid, worker="w1", round_num=2, delivery_id="r2send000001",
            prompt_sha256="1" * 64, baseline=stale_baseline,
            report_path=str(rnd1["report"]["path"]),
            report_writable=bool(rnd1["report"].get("writable", True)),
            binding=str(rnd1.get("binding") or "report_token"),
            token_policy=str(rnd1.get("token_policy") or "preferred"),
            final_evidence=str(rnd1.get("final_evidence") or "auto"),
            round_state="reserved",
        )
        with fs.run_lock(rp):
            fs.SidecarStore(rp).commit_locked(
                None, rounds=[r2],
                expected_epoch=(fs.read_control(rp) or {}).get("epoch"),
            )
        captured = {}
        def _fake_send_attempt(w, prompt, *, backend=None, if_idle=True, baseline=None, timeout=20):
            captured["baseline"] = copy.deepcopy(baseline)
            return {"outcome": "delivered", "returncode": None, "parsed": {"ok": True}}
        st = bst.Steward(rp, h.project, epoch)
        state = h.state(rp)
        job = {
            "worker": "w1", "terminal": worker["terminal"],
            "round_doc": copy.deepcopy(r2), "prompt": "followup",
            "queue_item": {"queue_id": "q-followup", "message": "followup", "state": "queued"},
            "prev_sw": copy.deepcopy(state["workers"]["w1"]),
            "delivery_id": "r2send000001", "round_num": 2,
            "worker_spec": copy.deepcopy(worker),
            "poll": True, "poll_backend": "pty",
        }
        with mock.patch.object(bst.observe, "send_attempt", _fake_send_attempt):
            st._execute_send_job(job)
        self.assertEqual((captured.get("baseline") or {}).get("done_mtime_ns"), expected_mtime)
        stored = next(r for r in h.rounds(rp) if r.get("worker") == "w1" and int(r.get("round") or 0) == 2)
        self.assertEqual((stored.get("baseline") or {}).get("done_mtime_ns"), expected_mtime)
        self.assertEqual(stored.get("state"), "delivered")

    def test_steer_send_uses_active_round_baseline_and_sidecar_worker_view(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = self.dispatch_poll(h, "w1:pi:ro:steer baseline task")
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        bst.stop_supervisor(rp, timeout=2.0)
        manifest = h.manifest(rid)
        worker = manifest["workers"][0]
        done_path = pathlib.Path(worker["done_path"])
        expected_mtime = done_path.stat().st_mtime_ns
        active_baseline = dict(rnd1.get("baseline") or {})
        active_baseline.update({"done_mtime_ns": expected_mtime, "log_size": 0})
        r2 = fs.new_round_doc(
            run_id=rid, worker="w1", round_num=2, delivery_id="r2active00001",
            prompt_sha256="2" * 64, baseline=active_baseline,
            report_path=str(rnd1["report"]["path"]),
            report_writable=bool(rnd1["report"].get("writable", True)),
            binding=str(rnd1.get("binding") or "report_token"),
            token_policy=str(rnd1.get("token_policy") or "preferred"),
            final_evidence=str(rnd1.get("final_evidence") or "auto"),
            round_state="delivered",
        )
        r2["delivery_confirmed_by"] = "backend_ack"
        r2["delivered_at"] = fs.now_utc()
        with fs.run_lock(rp):
            store = fs.SidecarStore(rp)
            manifest_now = fs.read_json(rp.manifest, None)
            # Stale raw manifest flag; sidecar is authoritative and false.
            manifest_now["workers"][0]["last_delivery_unknown"] = True
            state = store.load_state()
            state["workers"]["w1"]["last_delivery_unknown"] = False
            store.commit_locked(
                manifest_now, state=state, rounds=[r2],
                expected_epoch=(fs.read_control(rp) or {}).get("epoch"),
            )
        captured = {}
        def _fake_attempt(self, terminal, prompt, *, if_idle=True, worker=None,
                          poll=False, baseline=None, backend=None):
            captured.update({
                "if_idle": if_idle, "worker": copy.deepcopy(worker),
                "poll": poll, "baseline": copy.deepcopy(baseline),
                "backend": backend,
            })
            return {"outcome": "delivered", "returncode": None, "parsed": {"ok": True}}
        with mock.patch.object(bst.Steward, "_send_round_attempt", _fake_attempt):
            res = h.manager.send_to_worker(h.project, "w1", "steer now", steer=True)
        self.assertTrue(res.get("steer"))
        self.assertTrue(captured.get("poll"))
        self.assertEqual((captured.get("baseline") or {}).get("done_mtime_ns"), expected_mtime)
        self.assertEqual(captured.get("baseline"), active_baseline)
        self.assertFalse((captured.get("worker") or {}).get("last_delivery_unknown"))
        self.assertFalse(captured.get("if_idle"))

    def test_poll_require_supervision_handshake_failure_fails_closed(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        h.set_env(BATON_FLEET_HANDSHAKE_TIMEOUT="0.01")
        with self.assertRaises(RuntimeError) as cm:
            h.dispatch(worker_specs=("w1:pi:ro:handshake fail",), backend="pty",
                       require_supervision=True, goal="poll handshake failure", bg=True)
        self.assertIn("poll observation handshake", str(cm.exception))
        self.assertIn("require-supervision", str(cm.exception))
        # No provisional/control sidecar was left open after rollback.
        fdir = h.manager._fleets_dir(h.project, is_git=False)
        for ctl in fdir.glob("*/control.json"):
            self.fail(f"stale poll control left behind: {ctl}")

    def test_legacy_pty_dispatch_without_opt_in_is_not_poll_supervised(self):
        h = self.make_harness({"pi": {"use_osc": False, "write_done": True}})
        mf = h.dispatch(worker_specs=("w1:pi:ro:legacy task",), backend="pty", bg=True)
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        sup = mf.get("supervision") or {}
        self.assertEqual(sup.get("mode"), "unsupported")
        self.assertEqual(sup.get("reason"), "backend_pty")
        self.assertFalse(fs.is_poll_manifest(mf))
        self.assertIsNone(fs.read_control(rp))
        # Legacy (non-opt-in) tmux/pty dispatch is not converted to a v2 warm round.
        self.assertIsNone(mf.get("round_protocol"))
        self.assertEqual(h.rounds(rp), [])
        cleaned = h.manager.clean(h.project, rid)
        self.assertEqual(cleaned.get("cleanup_errors"), [])


if __name__ == "__main__":
    unittest.main()

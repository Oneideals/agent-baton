"""Contract tests for fleet worker delivery ack/wait separation and single-worker stop."""
from __future__ import annotations

import concurrent.futures
import contextlib
import threading
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet as bf  # noqa: E402


class _FakeRuntime:
    """Fail-closed runtime double; never fabricates success without explicit config."""

    def __init__(self, name: str = "hc") -> None:
        self.name = name
        self.send_calls: list[tuple[str, str, bool, int]] = []
        self.inspected: list[str] = []
        self.terminated: list[str] = []
        self.parent_terminated = False
        self.send_handler = self.inspect_handler = self.terminate_handler = None
        self.screen_text = ""

    def send_message(self, worker, message, *, wait_turn=False, timeout=180):
        self.send_calls.append((worker["name"], message, wait_turn, timeout))
        if self.send_handler is not None:
            return self.send_handler(worker, message, wait_turn=wait_turn, timeout=timeout)
        return {"ok": False, "delivered": False, "settled": False, "timed_out": False, "result": {"error": "unconfigured"}}

    def inspect_worker(self, worker):
        self.inspected.append(worker["name"])
        if self.inspect_handler is not None:
            return self.inspect_handler(worker)
        raise AssertionError(f"unexpected inspect_worker call for {worker['name']}")

    def read_screen(self, worker, lines=30):
        return self.screen_text

    def terminate_worker(self, worker):
        self.terminated.append(worker["name"])
        if self.terminate_handler is not None:
            self.terminate_handler(worker)

    def terminate_parent(self, manifest):
        self.parent_terminated = True


class _DeliveryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-fleet-delivery-")
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name).resolve()
        self.project = self.root / "workspace"
        self.project.mkdir()
        self.store = bf.Store(self.root / "store")
        self.manager = bf.FleetManager(self.store)

    def _seed_run(self, *, run_id="fl-deliv-01", backend="hc", is_git=False, scene=None, scene_max_rounds=None, worker_specs=None):
        rdir = self.manager._run_dir(self.project, run_id, is_git=is_git)
        (rdir / "workers").mkdir(parents=True, exist_ok=True)
        (rdir / "logs").mkdir(parents=True, exist_ok=True)
        workers = []
        for spec in (worker_specs or [{"name": "w1", "agent": "codex", "mode": "ro", "terminal": "t1"}]):
            name = spec["name"]
            w = {
                "name": name, "agent": spec.get("agent", "codex"), "mode": spec.get("mode", "ro"),
                "task": spec.get("task", "inspect"), "terminal": spec.get("terminal", f"term-{name}"),
                "round": spec.get("round", 1), "boot_turn": spec.get("boot_turn", 0), "boot_log_size": spec.get("boot_log_size", 0),
                "report_path": str(rdir / "workers" / f"{name}.md"), "done_path": str(rdir / "workers" / f"{name}.done.json"),
                "log_path": str(rdir / "logs" / f"{name}.raw"), "first_message": {"sent": True},
            }
            w.update({k: spec[k] for k in ("status", "stopped_at", "stop_reason", "sandbox", "baseline_sha", "isolation", "sock_path", "tmux_pane") if k in spec})
            workers.append(w)
        manifest = {
            "run_id": run_id, "backend": backend, "project": str(self.project), "is_git": is_git,
            "goal": "delivery contract test", "created_at": bf.now_utc(), "status": "running",
            "parent_terminal": "local", "owned_coordinator": False, "brief_path": str(rdir / "brief.md"),
            "scene": scene, "scene_max_rounds": scene_max_rounds, "workers": workers,
        }
        self.manager.save_manifest(self.project, manifest, is_git=is_git)
        bf.atomic_write(self.manager._fleets_dir(self.project, is_git=is_git) / "latest", run_id + "\n", mode=0o644)
        return manifest, rdir

    def _w(self, run_id: str, idx: int = 0, *, is_git: bool = False) -> dict:
        return self.manager.load_manifest(self.project, run_id, is_git=is_git)["workers"][idx]

    @contextlib.contextmanager
    def _patch_manager(self, rt, *, is_git: bool = False):
        with mock.patch.object(self.manager, "_resolve_workspace", return_value=(self.project, is_git)), \
             mock.patch.object(self.manager, "_backend_for_manifest", return_value=rt):
            yield

    def _assert_delivery(self, res: dict, *, ok: bool, delivered, settled: bool, timed_out: bool | None = None) -> None:
        self.assertTrue({"ok", "delivered", "settled", "timed_out", "result"} <= res.keys())
        self.assertIs(res["ok"], ok)
        self.assertIs(res["delivered"], delivered)
        self.assertIs(res["settled"], settled)
        if timed_out is not None:
            self.assertIs(res["timed_out"], timed_out)


class BackendDeliveryContractTests(_DeliveryTestBase):
    def test_hc_send_separates_ack_from_wait_and_maps_failures(self) -> None:
        hc = bf.HcBackend()
        log_file = self.root / "hc.raw"
        log_file.write_bytes(b"x" * 42)
        worker = {"name": "w1", "terminal": "t1", "log_path": str(log_file), "boot_turn": 0}
        seen_cmds: list[list[str]] = []

        def run_hc(send_fn, *, wait_turn=False):
            seen_cmds.clear()
            def fake_run(cmd, **_kw):
                seen_cmds.append(list(cmd))
                if "get" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"address": "t1", "state": "live", "turn": 3}), "")
                return send_fn(cmd)
            with mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), mock.patch("baton_fleet.subprocess.run", side_effect=fake_run):
                return hc.send_message(worker, "hello", wait_turn=wait_turn, timeout=25)

        self._assert_delivery(run_hc(lambda c: subprocess.CompletedProcess(c, 0, json.dumps({"ok": True, "terminal": "t1"}), "")), ok=True, delivered=True, settled=False, timed_out=False)
        self.assertEqual((worker["boot_turn"], worker["boot_log_size"]), (3, 42))
        self.assertNotIn("--wait", [c for c in seen_cmds if "send" in c][-1])
        waited = {"ok": True, "delivered": True, "settled": True, "timed_out": False, "result": {"settled": True}}
        with mock.patch.object(bf, "_wait_for_delivered_turn", return_value=waited) as m_wait:
            self.assertEqual(run_hc(lambda c: subprocess.CompletedProcess(c, 0, json.dumps({"ok": True}), ""), wait_turn=True), waited)
        m_wait.assert_called_once()
        self.assertNotIn("--wait", [c for c in seen_cmds if "send" in c][-1])
        self._assert_delivery(run_hc(lambda c: subprocess.CompletedProcess(c, 0, json.dumps({"ok": False, "error": "rejected"}), "")), ok=False, delivered=False, settled=False, timed_out=False)
        self._assert_delivery(run_hc(lambda c: subprocess.CompletedProcess(c, 1, "", "gone")), ok=False, delivered=False, settled=False, timed_out=False)
        send_calls = [0]
        def raise_to(c):
            send_calls[0] += 1
            raise subprocess.TimeoutExpired(c, 30)
        self._assert_delivery(run_hc(raise_to), ok=False, delivered=None, settled=False)
        self.assertEqual(send_calls[0], 1)

    def test_tmux_send_ack_paste_failure_and_enter_timeout_no_retry(self) -> None:
        tmux = bf.TmuxBackend()
        log_file = self.root / "tmux.raw"
        log_file.write_bytes(b"ab" * 20)
        worker = {"name": "w1", "terminal": "%1", "tmux_pane": "%1", "log_path": str(log_file)}
        with mock.patch.object(tmux, "_tmux", return_value=subprocess.CompletedProcess(["tmux"], 0, "", "")), mock.patch.object(bf.time, "sleep"):
            self._assert_delivery(tmux.send_message(worker, "hello", wait_turn=False), ok=True, delivered=True, settled=False, timed_out=False)
        self.assertEqual(worker["boot_log_size"], 40)

        for fail_op, exp_delivered in (("paste-buffer", None), ("send-keys", None)):
            ops: list[str] = []
            def fake_tmux(args, *, input_text=None, timeout=15, check=True, _fail=fail_op, _ops=ops):
                _ops.append(args[0])
                if args[0] == _fail:
                    raise (RuntimeError("paste fail") if _fail == "paste-buffer" else subprocess.TimeoutExpired(["tmux", *args], timeout))
                return subprocess.CompletedProcess(args, 0, "", "")
            with mock.patch.object(tmux, "_tmux", side_effect=fake_tmux), mock.patch.object(bf.time, "sleep"):
                out = tmux.send_message(worker, "hello", wait_turn=False)
            self._assert_delivery(out, ok=False, delivered=exp_delivered, settled=False)
            self.assertTrue(("delete-buffer" in ops and "send-keys" not in ops) if fail_op == "paste-buffer" else ops.count("send-keys") == 1)

    def test_pty_send_ack_write_failure_and_missing_enter_ack_no_retry(self) -> None:
        pty_rt = bf.PtyBackend()
        sock_file, log_file = self.root / "worker.sock", self.root / "pty.raw"
        sock_file.write_text("", encoding="utf-8")
        log_file.write_bytes(b"z" * 17)
        worker = {"name": "w1", "terminal": "pty-1", "sock_path": str(sock_file), "log_path": str(log_file)}
        self._assert_delivery(pty_rt.send_message({"name": "w1", "terminal": "pty-1", "sock_path": str(self.root / "absent.sock")}, "hi"), ok=False, delivered=False, settled=False, timed_out=False)
        with mock.patch.object(pty_rt, "_sock_call", return_value={"ok": False, "error": "pty write failed"}) as m_sock:
            self._assert_delivery(pty_rt.send_message(worker, "payload"), ok=False, delivered=False, settled=False, timed_out=False)
        self.assertEqual(m_sock.call_count, 1)
        with mock.patch.object(pty_rt, "_sock_call", side_effect=[{"ok": True}, None, {"ok": True}]) as m_sock, mock.patch.object(bf.time, "sleep"):
            self._assert_delivery(pty_rt.send_message(worker, "payload"), ok=False, delivered=None, settled=False)
        self.assertEqual(m_sock.call_count, 2)
        with mock.patch.object(pty_rt, "_sock_call", side_effect=[{"ok": True}, {"ok": True}]), mock.patch.object(bf.time, "sleep"):
            self._assert_delivery(pty_rt.send_message(worker, "payload", wait_turn=False), ok=True, delivered=True, settled=False, timed_out=False)
        self.assertEqual(worker["boot_log_size"], 17)

    def test_wait_for_delivered_turn_and_baseline_readable_after_restart(self) -> None:
        manifest, _ = self._seed_run(run_id="fl-restart-01")
        w = manifest["workers"][0]
        pathlib.Path(w["log_path"]).write_bytes(b"0123456789" * 34 + b"54321")
        bf._record_turn_baseline(w, bf._snapshot_turn_baseline(w, osc_turn=2))
        self.manager.save_manifest(self.project, manifest, is_git=False)

        reloaded = bf.FleetManager(bf.Store(self.store.root)).load_manifest(self.project, "fl-restart-01", is_git=False)["workers"][0]
        self.assertEqual((reloaded["boot_log_size"], reloaded["boot_turn"]), (345, 2))
        rt = _FakeRuntime("hc")
        with mock.patch.object(bf, "_wait_pty_turn", return_value={"ok": False, "result": {"timeout": True, "terminal": "t1"}}) as m_wait:
            to_res = bf._wait_for_delivered_turn(rt, reloaded, msg_len=77, timeout=9)
        self.assertEqual((m_wait.call_args.kwargs["pre_log_size"], m_wait.call_args.kwargs["pre_turn"], m_wait.call_args.kwargs["msg_len"], m_wait.call_args.kwargs["timeout"]), (345, 2, 77, 9))
        self._assert_delivery(to_res, ok=False, delivered=True, settled=False, timed_out=True)
        for patch_kw, ok_v, settled_v, to_v in (
            ({"side_effect": RuntimeError("poll failed")}, False, False, False),
            ({"side_effect": TimeoutError("hard timeout")}, False, False, True),
            ({"return_value": {"ok": True, "result": {"state": "live", "live_status": "done", "settled": True}}}, True, True, False),
        ):
            with mock.patch.object(bf, "_wait_pty_turn", **patch_kw):
                self._assert_delivery(bf._wait_for_delivered_turn(rt, reloaded, msg_len=10, timeout=5), ok=ok_v, delivered=True, settled=settled_v, timed_out=to_v)


class ManagerSendDeliveryTests(_DeliveryTestBase):
    def test_send_persists_before_wait_timeout_consumes_round_and_marks_stale_report(self) -> None:
        manifest, _ = self._seed_run(run_id="fl-prewait-01", backend="tmux", scene="review", scene_max_rounds=2,
                                     worker_specs=[{"name": "w1", "terminal": "%1", "tmux_pane": "%1"}])
        w = manifest["workers"][0]
        rpath = pathlib.Path(w["report_path"])
        rpath.write_text("round 1 findings\n", encoding="utf-8")
        old_ns = rpath.stat().st_mtime_ns
        pathlib.Path(w["log_path"]).write_bytes(b"L" * 250)
        tmux_rt, observed = bf.TmuxBackend(), {}

        def fake_wait(backend, target, *, msg_len, timeout):
            dw = bf.FleetManager(self.store).load_manifest(self.project, "fl-prewait-01", is_git=False)["workers"][0]
            observed.update(round=dw.get("round"), first_message=dw.get("first_message"), last_delivered_at=dw.get("last_delivered_at"),
                            boot_log_size=dw.get("boot_log_size"), boot_report_mtime_ns=dw.get("boot_report_mtime_ns"), msg_len=msg_len, timeout=timeout)
            return {"ok": False, "delivered": True, "settled": False, "timed_out": True, "result": {"timeout": True, "terminal": "%1"}}

        with self._patch_manager(tmux_rt), mock.patch.object(tmux_rt, "_tmux", return_value=subprocess.CompletedProcess(["tmux"], 0, "", "")), \
             mock.patch.object(tmux_rt, "send_message", wraps=tmux_rt.send_message) as m_send, mock.patch.object(bf.time, "sleep"), \
             mock.patch.object(bf, "_wait_for_delivered_turn", side_effect=fake_wait):
            res = self.manager.send_to_worker(self.project, "w1", "check issue #1", run_id="fl-prewait-01", wait_turn=True, timeout=12)
        m_send.assert_called_once()
        self.assertIs(m_send.call_args.kwargs["wait_turn"], False)
        sent_payload = m_send.call_args.kwargs.get("message") or m_send.call_args.args[1]
        self.assertEqual((observed["round"], observed["first_message"], observed["boot_log_size"], observed["boot_report_mtime_ns"]), (2, {"sent": True}, 250, old_ns))
        self.assertTrue(observed["last_delivered_at"] and observed["msg_len"] == len(sent_payload) > len("check issue #1") and observed["timeout"] == 12)
        self._assert_delivery(res, ok=False, delivered=True, settled=False, timed_out=True)
        self.assertEqual((res["round"], self._w("fl-prewait-01")["round"], self._w("fl-prewait-01")["last_wait_timeout"]), (2, 2, True))
        with self._patch_manager(tmux_rt), mock.patch.object(tmux_rt, "send_message") as m_send2:
            with self.assertRaisesRegex(ValueError, "(?i)(?:at most 2 rounds|max_rounds)"):
                self.manager.send_to_worker(self.project, "w1", "round 3", run_id="fl-prewait-01")
        m_send2.assert_not_called()
        rt_collect = _FakeRuntime("tmux")
        rt_collect.inspect_handler = lambda _w: {"state": "live", "live_status": "working", "turn": 0, "working": True, "settled": False, "report_exists": True, "delivery_failed": False}
        with self._patch_manager(rt_collect):
            stale = self.manager.collect(self.project, "fl-prewait-01")["workers"][0]
            self.assertTrue(stale["report_exists"] and stale["stale_report"] and not stale["report_fresh"] and "[STALE" in stale["summary"])
            rpath.write_text("round 2 updated findings\n", encoding="utf-8")
            os.utime(rpath, ns=(old_ns + 1_000_000_000, old_ns + 1_000_000_000))
            fresh = self.manager.collect(self.project, "fl-prewait-01")["workers"][0]
            self.assertTrue(fresh["report_fresh"] and not fresh["stale_report"] and "[STALE" not in fresh["summary"])

    def test_send_wait_completion_does_not_overwrite_concurrent_stop(self) -> None:
        self._seed_run(run_id="fl-stop-during-wait")
        rt = _FakeRuntime("hc")
        rt.send_handler = lambda w, m, **kw: {
            "ok": True, "delivered": True, "settled": False, "timed_out": False,
            "result": {"terminal": w["terminal"]},
        }
        def stopped_during_wait(backend, target, **kw):
            latest = self.manager.load_manifest(self.project, "fl-stop-during-wait", is_git=False)
            latest["workers"][0].update(status="stopped", stopped_at=bf.now_utc(), stop_reason="manual halt")
            latest["status"] = "settled"
            self.manager.save_manifest(self.project, latest, is_git=False)
            return {"ok": False, "delivered": True, "settled": False, "timed_out": False,
                    "result": {"stopped": True}}
        with self._patch_manager(rt), mock.patch.object(bf, "_wait_for_delivered_turn", side_effect=stopped_during_wait):
            result = self.manager.send_to_worker(self.project, "w1", "steer", run_id="fl-stop-during-wait", wait_turn=True)
            with self.assertRaisesRegex(ValueError, "stopped"):
                self.manager.send_to_worker(self.project, "w1", "retry", run_id="fl-stop-during-wait", force=True)
        self.assertTrue(result["delivered"])
        self.assertFalse(result["ok"])
        self.assertEqual(self._w("fl-stop-during-wait")["status"], "stopped")
        self.assertEqual(self._w("fl-stop-during-wait")["round"], 2)
        self.assertEqual(self.manager.load_manifest(self.project, "fl-stop-during-wait", is_git=False)["status"], "settled")
        self.assertEqual(len(rt.send_calls), 1)

    def test_send_wait_error_preserves_delivered_without_resend(self) -> None:
        self._seed_run(run_id="fl-werr-01")
        rt = _FakeRuntime("hc")
        rt.send_handler = lambda w, m, **_kw: {"ok": True, "delivered": True, "settled": False, "timed_out": False, "result": {"terminal": w["terminal"]}}
        wait_err = {"ok": False, "delivered": True, "settled": False, "timed_out": False, "result": {"error": "socket dropped", "wait_error": True}}
        with self._patch_manager(rt), mock.patch.object(bf, "_wait_for_delivered_turn", return_value=wait_err):
            res = self.manager.send_to_worker(self.project, "w1", "steer", run_id="fl-werr-01", wait_turn=True, timeout=10)
        self.assertEqual((len(rt.send_calls), res["round"], self._w("fl-werr-01")["round"]), (1, 2, 2))
        self._assert_delivery(res, ok=False, delivered=True, settled=False, timed_out=False)
        self.assertIsNot(self._w("fl-werr-01").get("last_wait_timeout"), True)

    def test_send_definite_failure_unknown_delivery_and_invalid_timeout(self) -> None:
        self._seed_run(run_id="fl-err-01")
        rt = _FakeRuntime("hc")
        with self._patch_manager(rt):
            for bad_t, wt in ((0, True), (-5, False)):
                with self.assertRaises(ValueError):
                    self.manager.send_to_worker(self.project, "w1", "hi", run_id="fl-err-01", wait_turn=wt, timeout=bad_t)
        self.assertEqual(rt.send_calls, [])
        rt.send_handler = lambda _w, _m, **_kw: {"ok": False, "delivered": False, "settled": False, "timed_out": False, "result": {"returncode": 1}}
        with self._patch_manager(rt), mock.patch.object(bf, "_wait_for_delivered_turn") as m_wait:
            with self.assertRaises(RuntimeError):
                self.manager.send_to_worker(self.project, "w1", "hi", run_id="fl-err-01", wait_turn=True)
        m_wait.assert_not_called()
        self.assertEqual(self._w("fl-err-01")["round"], 1)
        self.assertIsNot(self._w("fl-err-01").get("last_delivery_unknown"), True)
        rt.send_calls.clear()
        rt.send_handler = lambda _w, _m, **_kw: {"ok": False, "delivered": None, "settled": False, "timed_out": False, "result": {"timeout": True}}
        err_buf, unk_res, unk_exc = io.StringIO(), None, ""
        with self._patch_manager(rt), mock.patch.object(bf, "_wait_for_delivered_turn") as m_wait, contextlib.redirect_stderr(err_buf):
            try:
                unk_res = self.manager.send_to_worker(self.project, "w1", "hi", run_id="fl-err-01", wait_turn=True)
            except RuntimeError as exc:
                unk_exc = str(exc)
        m_wait.assert_not_called()
        self.assertEqual(len(rt.send_calls), 1)
        if unk_res is not None:
            self._assert_delivery(unk_res, ok=False, delivered=None, settled=False)
        disk_unk = self._w("fl-err-01")
        self.assertEqual((disk_unk["round"], disk_unk["last_delivery_unknown"]), (1, True))
        combined = f"{unk_exc}\n{err_buf.getvalue()}\n{json.dumps(unk_res or {})}".lower()
        self.assertTrue("unknown" in combined and
                        ("do not automatically resend" in combined or "do not resend automatically" in combined))

    def test_cli_send_wait_timeout_emits_json_and_warning_with_exit_2(self) -> None:
        self._seed_run(run_id="fl-cli-01", worker_specs=[{"name": "w1", "terminal": "t1"}, {"name": "w2", "terminal": "t2"}])
        loader = importlib.machinery.SourceFileLoader("baton_cli_delivery_test", str(CLI))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        cli_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(cli_mod)
        rt = _FakeRuntime("hc")
        rt.send_handler = lambda w, m, **_kw: {"ok": True, "delivered": True, "settled": False, "timed_out": False, "result": {"terminal": w["terminal"]}}
        wait_to = lambda _rt, w, **_kw: {"ok": False, "delivered": True, "settled": False, "timed_out": True, "result": {"timeout": True, "terminal": w["terminal"]}}
        def run_cli(*argv):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                return cli_mod.main(list(argv)), out.getvalue(), err.getvalue()
        with mock.patch.object(cli_mod, "store", return_value=self.store), \
             mock.patch.object(cli_mod.FleetManager, "_resolve_workspace", return_value=(self.project, False)), \
             mock.patch.object(cli_mod.FleetManager, "_backend_for_manifest", return_value=rt), \
             mock.patch.object(bf, "_wait_for_delivered_turn", side_effect=wait_to):
            rc_j, out_j, _ = run_cli("fleet", "send", "--project", str(self.project), "w1", "steer", "--wait", "--json")
            self.assertEqual(rc_j, 2)
            payload = json.loads(out_j)
            self._assert_delivery(payload, ok=False, delivered=True, settled=False, timed_out=True)
            self.assertEqual(payload["round"], 2)
            rc_t, out_t, err_t = run_cli("fleet", "send", "--project", str(self.project), "w2", "steer", "--wait")
            self.assertEqual(rc_t, 2)
            txt = f"{out_t}\n{err_t}".lower()
            self.assertTrue("already delivered" in txt and "do not resend" in txt)


class StopWorkerContractTests(_DeliveryTestBase):
    def test_stop_worker_terminates_target_preserves_artifacts_and_is_idempotent(self) -> None:
        sbox = self.root / "sbox-w1"
        sbox.mkdir()
        (sbox / "work.txt").write_text("keep sandbox\n", encoding="utf-8")
        manifest, rdir = self._seed_run(run_id="fl-stop-01", worker_specs=[
            {"name": "w1", "mode": "rw", "terminal": "t1", "sandbox": str(sbox)},
            {"name": "w2", "agent": "agy", "mode": "ro", "terminal": "t2"},
        ])
        rep = pathlib.Path(manifest["workers"][0]["report_path"])
        rep.write_text("original report\n", encoding="utf-8")
        rt = _FakeRuntime("hc")
        rt.screen_text = "captured screen tail\n"
        rt.inspect_handler = lambda w: {
            "state": "exited" if w["name"] in rt.terminated else "live",
            "live_status": "exited" if w["name"] in rt.terminated else "working",
            "turn": 1, "working": w["name"] not in rt.terminated,
            "settled": w["name"] in rt.terminated, "report_exists": True, "delivery_failed": False,
        }

        with self._patch_manager(rt):
            res1 = self.manager.stop_worker(self.project, "w1", run_id="fl-stop-01", reason="manual halt")
            res2 = self.manager.stop_worker(self.project, "w1", run_id="fl-stop-01", reason="second call")
            self.assertEqual(rt.terminated, ["w1"])
            self.assertNotEqual(self._w("fl-stop-01", 1).get("status"), "stopped")
            res_def = self.manager.stop_worker(self.project, "w2", run_id="fl-stop-01")
        self.assertEqual((res1["stopped"], res1["already_stopped"], res2["stopped"], res2["already_stopped"], res_def["stopped"]), (True, False, True, True, True))
        self.assertFalse(rt.parent_terminated)
        self.assertEqual(rep.read_text(encoding="utf-8"), "original report\n")
        self.assertTrue((sbox / "work.txt").is_file())
        w1, w2 = self._w("fl-stop-01", 0), self._w("fl-stop-01", 1)
        self.assertEqual((w1["status"], w1["stop_reason"], w2["status"], w2["stop_reason"]), ("stopped", "manual halt", "stopped", "user requested"))
        self.assertTrue(w1["stopped_at"])
        if w1.get("stop_screen_path"):
            sp = pathlib.Path(w1["stop_screen_path"])
            self.assertTrue(sp.parent == rdir / "workers" and sp != rep and "captured screen tail" in sp.read_text(encoding="utf-8"))

    def test_stop_already_exited_worker_never_signals_stored_identity(self) -> None:
        self._seed_run(run_id="fl-already-exited")
        rt = _FakeRuntime("pty")
        rt.inspect_handler = lambda w: {
            "state": "exited", "live_status": "exited", "turn": 1,
            "working": False, "settled": True, "report_exists": False, "delivery_failed": False,
        }
        with self._patch_manager(rt):
            result = self.manager.stop_worker(self.project, "w1", run_id="fl-already-exited")
        self.assertTrue(result["stopped"])
        self.assertEqual(rt.terminated, [])
        self.assertEqual(self._w("fl-already-exited")["status"], "stopped")

    def test_stop_confirmed_missing_preserves_artifacts_without_signalling(self) -> None:
        for backend in ("hc", "tmux", "pty"):
            with self.subTest(backend=backend):
                rid = "fl-stop-missing-" + backend
                box = self.root / backend
                box.mkdir()
                (box / "work.txt").write_text("preserved work\n")
                manifest, _ = self._seed_run(run_id=rid, backend=backend, worker_specs=[{
                    "name": "w1", "terminal": "t1", "sandbox": str(box), "isolation": "cow"}])
                report = pathlib.Path(manifest["workers"][0]["report_path"])
                report.write_text("preserved report\n")
                rt = _FakeRuntime(backend)
                rt.inspect_handler = lambda _: {"state": "missing", "working": False}
                with self._patch_manager(rt):
                    result = self.manager.stop_worker(self.project, "w1", run_id=rid)
                    again = self.manager.stop_worker(self.project, "w1", run_id=rid)
                self.assertTrue(result["stopped"] and again["already_stopped"])
                self.assertEqual(rt.terminated, [])
                self.assertFalse(rt.parent_terminated)
                self.assertEqual(self._w(rid)["status"], "stopped")
                self.assertEqual(report.read_text(), "preserved report\n")
                self.assertEqual((box / "work.txt").read_text(), "preserved work\n")

    def test_stopped_run_wait_and_collect_use_preserved_terminal_snapshot(self) -> None:
        self._seed_run(run_id="fl-stop-no-report")
        rt = _FakeRuntime("hc")
        rt.screen_text = "partial findings from cancelled worker"
        rt.inspect_handler = lambda w: {
            "state": "exited" if rt.terminated else "live",
            "working": not bool(rt.terminated),
        }
        with self._patch_manager(rt):
            self.manager.stop_worker(self.project, "w1", run_id="fl-stop-no-report")
            inspected = list(rt.inspected)
            waited = self.manager.wait(self.project, "fl-stop-no-report", timeout=1)
            collected = self.manager.collect(self.project, "fl-stop-no-report")["workers"][0]
        self.assertEqual(rt.inspected, inspected)
        self.assertTrue(waited["all_settled"])
        self.assertEqual(waited["stopped_workers"], ["w1"])
        self.assertEqual(collected["status"], "stopped")
        self.assertEqual(collected["source"], "stopped_terminal_snapshot")
        self.assertEqual(collected["summary"], rt.screen_text)
        self.assertFalse(collected["report_exists"])
        self.assertFalse(collected["report_fresh"])

    def test_stop_worker_unknown_and_failures_do_not_persist_stopped(self) -> None:
        self._seed_run(run_id="fl-stop-fail")
        rt = _FakeRuntime("hc")
        with self._patch_manager(rt):
            with self.assertRaises(ValueError):
                self.manager.stop_worker(self.project, "missing", run_id="fl-stop-fail")
            rt.inspect_handler = lambda _w: {"state": "live", "live_status": "working", "turn": 1, "working": True, "settled": False, "report_exists": False, "delivery_failed": False}
            rt.terminate_handler = lambda _w: (_ for _ in ()).throw(RuntimeError("kill boom"))
            with self.assertRaisesRegex(RuntimeError, "kill boom"):
                self.manager.stop_worker(self.project, "w1", run_id="fl-stop-fail")
            rt.terminate_handler = None
            rt.inspect_handler = lambda _w: {"state": "live", "live_status": "working", "turn": 1, "working": True, "settled": False, "report_exists": False, "delivery_failed": False}
            live_res = None
            try:
                live_res = self.manager.stop_worker(self.project, "w1", run_id="fl-stop-fail")
            except RuntimeError:
                pass
            if live_res is not None:
                self.assertIs(live_res.get("stopped"), False)
        disk_w = self._w("fl-stop-fail")
        self.assertNotEqual(disk_w.get("status"), "stopped")
        self.assertFalse("stopped_at" in disk_w or "stop_reason" in disk_w)

    def test_inspect_send_apply_and_clean_with_stopped_worker(self) -> None:
        sbox = self.root / "sbox-stopped"
        sbox.mkdir()
        (sbox / "app.py").write_text("x = 1\n", encoding="utf-8")
        manifest, _ = self._seed_run(run_id="fl-stopped-01", is_git=True, worker_specs=[
            {"name": "w1", "mode": "rw", "terminal": "t1", "status": "stopped", "stopped_at": "2026-12-12T00:00:00Z",
             "stop_reason": "user requested", "sandbox": str(sbox), "baseline_sha": "deadbeef", "isolation": "cow"},
            {"name": "w2", "agent": "agy", "mode": "ro", "terminal": "t2"},
        ])
        rt = _FakeRuntime("hc")
        rt.inspect_handler = lambda _w: {"state": "live", "live_status": "working", "turn": 1, "working": True, "settled": False, "report_exists": False, "delivery_failed": False}
        live = self.manager._inspect_workers_live(manifest, backend=rt)
        self.assertEqual((rt.inspected, live[0]["live_status"], live[0]["working"], live[0]["settled"], live[1]["live_status"]), (["w2"], "stopped", False, True, "working"))

        rt.inspected.clear()
        with self._patch_manager(rt, is_git=True):
            with self.assertRaisesRegex((ValueError, RuntimeError), "(?i)stopped"):
                self.manager.send_to_worker(self.project, "w1", "wake up", run_id="fl-stopped-01", force=True)
            with self.assertRaisesRegex((ValueError, RuntimeError), "(?i)stopped"):
                self.manager.apply_worker(self.project, "w1", run_id="fl-stopped-01")
            self.assertEqual((rt.send_calls, rt.inspected), ([], []))
            self.assertEqual((self._w("fl-stopped-01", is_git=True)["status"], self._w("fl-stopped-01", is_git=True)["round"]), ("stopped", 1))
            rt.inspect_handler = lambda w: {"state": "missing" if w.get("status") == "stopped" or w["name"] in rt.terminated else "live"}
            cleaned = self.manager.clean(self.project, "fl-stopped-01")
        self.assertEqual(cleaned["cleaned_terminals"], ["t1", "t2"])
        self.assertFalse(sbox.exists())
        self.assertEqual(self.manager.load_manifest(self.project, "fl-stopped-01", is_git=True)["status"], "cleaned")


class HcTerminationContractTests(_DeliveryTestBase):
    def test_cleanup_retries_confirmed_missing_after_lost_rm_ack(self) -> None:
        for lost_target in ("t1", "parent"):
            with self.subTest(lost_target=lost_target):
                rid = "fl-clean-lost-" + lost_target
                box = self.root / lost_target
                box.mkdir()
                (box / "work.txt").write_text("preserved work\n")
                manifest, run = self._seed_run(run_id=rid, worker_specs=[{
                    "name": "w1", "terminal": "t1", "sandbox": str(box), "isolation": "cow"}])
                manifest.update(owned_coordinator=True, parent_terminal="parent")
                self.manager.save_manifest(self.project, manifest, is_git=False)
                terms = {"t1": "live", "parent": "live"}
                calls = []

                def fake_run(cmd, **_kw):
                    op, addr = cmd[1], cmd[3]
                    calls.append((op, addr))
                    if op == "get":
                        reply = {"address": addr, "state": terms[addr]} if addr in terms else {"state": "missing"}
                    elif addr not in terms:
                        return subprocess.CompletedProcess(cmd, 1, "", "terminal missing")
                    elif op == "kill":
                        terms[addr] = "exited"
                        reply = {"ok": True}
                    elif op == "rm":
                        del terms[addr]
                        if addr == lost_target:
                            raise subprocess.TimeoutExpired(cmd, 10)
                        reply = {"ok": True}
                    else:
                        self.fail(f"unexpected hc command: {cmd}")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(reply), "")

                rt = bf.HcBackend()
                with self._patch_manager(rt), mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), \
                     mock.patch("baton_fleet.subprocess.run", side_effect=fake_run):
                    first = self.manager.clean(self.project, rid, purge_reports=True)
                    self.assertTrue(first["cleanup_errors"])
                    self.assertTrue(first["reports_preserved"] and run.is_dir() and box.is_dir())
                    self.assertEqual((box / "work.txt").read_text(), "preserved work\n")
                    self.assertEqual(self.manager.load_manifest(self.project, rid, is_git=False)["status"], "cleanup_failed")
                    retried = self.manager.clean(self.project, rid)
                    self.assertFalse(retried["cleanup_errors"], retried)
                    cleaned = self.manager.load_manifest(self.project, rid, is_git=False)
                    self.assertEqual(cleaned["status"], "cleaned")
                    self.assertTrue(cleaned["parent_cleaned"] and cleaned["workers"][0]["terminal_cleaned"])
                    again = self.manager.clean(self.project, rid)
                self.assertFalse(again["cleanup_errors"])
                self.assertFalse(box.exists())
                self.assertTrue(run.is_dir())
                self.assertEqual(retried["cleaned_terminals"], ["t1", "parent"])
                for addr in ("t1", "parent"):
                    self.assertEqual(calls.count(("kill", addr)), 1, calls)
                    self.assertEqual(calls.count(("rm", addr)), 1, calls)

    def test_hc_communication_errors_cannot_confirm_stop_or_cleanup(self) -> None:
        replies = [
            subprocess.CompletedProcess([], 1, json.dumps({"error": "connection refused"}), ""),
            subprocess.CompletedProcess([], 1, "", "connection failed"),
            subprocess.CompletedProcess([], 0, "not json", ""),
            subprocess.CompletedProcess([], 0, "{}", ""),
            subprocess.CompletedProcess([], 0, "[]", ""),
            subprocess.CompletedProcess([], 1, json.dumps({"address": "t1", "state": "live"}), "connection failed"),
            subprocess.TimeoutExpired(["hc", "get", "t1"], 10),
            OSError("hc server unavailable"),
        ]
        for idx, reply in enumerate(replies):
            with self.subTest(reply=reply):
                rid = f"fl-clean-unconfirmed-{idx}"
                box = self.root / str(idx)
                box.mkdir()
                _, run = self._seed_run(run_id=rid, worker_specs=[{
                    "name": "w1", "terminal": "t1", "sandbox": str(box), "isolation": "cow"}])
                rt = bf.HcBackend()
                calls = []

                def fake_run(cmd, **_kw):
                    calls.append(cmd[1])
                    if cmd[1] == "get":
                        if isinstance(reply, Exception):
                            raise reply
                        return subprocess.CompletedProcess(cmd, reply.returncode, reply.stdout, reply.stderr)
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")

                with self._patch_manager(rt), mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), \
                     mock.patch("baton_fleet.subprocess.run", side_effect=fake_run):
                    with self.assertRaises((RuntimeError, subprocess.TimeoutExpired, OSError)):
                        self.manager.stop_worker(self.project, "w1", run_id=rid)
                    self.assertNotEqual(self._w(rid).get("status"), "stopped")
                    result = self.manager.clean(self.project, rid, purge_reports=True)
                self.assertTrue(result["cleanup_errors"], result)
                self.assertTrue(result["reports_preserved"] and box.is_dir() and run.is_dir())
                self.assertFalse(self._w(rid).get("terminal_cleaned"))
                self.assertNotIn("kill", calls)
                self.assertNotIn("rm", calls)

    def test_hc_owned_parent_communication_error_preserves_sandbox(self) -> None:
        box = self.root / "parent-unconfirmed"
        box.mkdir()
        manifest, run = self._seed_run(worker_specs=[{"name": "w1", "terminal": "t1", "sandbox": str(box), "isolation": "cow"}])
        manifest.update(owned_coordinator=True, parent_terminal="parent")
        self.manager.save_manifest(self.project, manifest, is_git=False)
        rt = bf.HcBackend()
        calls = []

        def fake_run(cmd, **_kw):
            op, addr = cmd[1], cmd[3]
            calls.append((op, addr))
            self.assertEqual(op, "get")
            if addr == "parent":
                return subprocess.CompletedProcess(cmd, 1, "", "connection failed")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"state": "missing"}), "")

        with self._patch_manager(rt), mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), \
             mock.patch("baton_fleet.subprocess.run", side_effect=fake_run):
            result = self.manager.clean(self.project, purge_reports=True)
        self.assertTrue(result["cleanup_errors"], result)
        self.assertTrue(result["reports_preserved"] and box.is_dir() and run.is_dir())
        saved = self.manager.load_manifest(self.project, is_git=False)
        self.assertTrue(saved["workers"][0]["terminal_cleaned"])
        self.assertFalse(saved.get("parent_cleaned"))
        self.assertIn(("get", "parent"), calls)


class HcTerminalStateVocabularyTests(_DeliveryTestBase):
    """`hc` says "finished"; BATON's shared vocabulary is "live"/"exited"/"missing" (OBS-T9-7)."""

    _FINISHED = {
        "address": "t1", "name": "w1", "state": "finished", "reason": "exited",
        "exit_code": 0, "signal": None, "turn": 3, "status": None,
        "finished_ms": 1, "keep": True, "pid": 4242, "rm": False,
    }

    def _hc_run(self, payload, *, rc=0, stderr=""):
        def fake_run(cmd, **_kw):
            body = payload if isinstance(payload, str) else json.dumps(payload)
            return subprocess.CompletedProcess(cmd, rc, body if rc == 0 else "", stderr)
        return mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), \
            mock.patch("baton_fleet.subprocess.run", side_effect=fake_run)

    def test_terminal_info_accepts_finished_and_reports_exited(self) -> None:
        rt = bf.HcBackend()
        patch_bin, patch_run = self._hc_run(self._FINISHED)
        with patch_bin, patch_run:
            info = rt._terminal_info("t1")
        self.assertEqual(info["state"], "exited")
        # Reason/exit evidence must survive normalization for downstream reporting.
        self.assertEqual((info["reason"], info["exit_code"], info["turn"]), ("exited", 0, 3))

    def test_inspect_worker_reports_finished_terminal_as_settled(self) -> None:
        rt = bf.HcBackend()
        worker = {"name": "w1", "terminal": "t1", "report_path": str(self.root / "absent.md")}
        patch_bin, patch_run = self._hc_run(self._FINISHED)
        with patch_bin, patch_run:
            insp = rt.inspect_worker(worker)
        self.assertEqual(insp["state"], "exited")
        self.assertEqual(insp["live_status"], "exited")
        self.assertFalse(insp["working"])
        self.assertTrue(insp["settled"])

    def test_collect_succeeds_for_finished_hc_terminal(self) -> None:
        manifest, rdir = self._seed_run(run_id="fl-finished-collect")
        pathlib.Path(manifest["workers"][0]["report_path"]).write_text("review result\n", encoding="utf-8")
        rt = bf.HcBackend()
        patch_bin, patch_run = self._hc_run(self._FINISHED)
        with self._patch_manager(rt), patch_bin, patch_run:
            res = self.manager.collect(self.project, "fl-finished-collect")
        w = res["workers"][0]
        self.assertEqual(w["status"], "exited")
        self.assertFalse(w["working"])
        self.assertEqual(w["source"], "report_file")
        self.assertIn("review result", w["summary"])

    def test_missing_terminal_is_explicit_and_never_authorizes_removal(self) -> None:
        rt = bf.HcBackend()
        not_found = '{"error":{"kind":"not_found","message":"no terminal \\"t1\\""}}'
        patch_bin, patch_run = self._hc_run(None, rc=3, stderr=not_found)
        with patch_bin, patch_run:
            self.assertEqual(rt._terminal_info("t1"), {"address": "t1", "state": "missing"})
            self.assertEqual(rt.inspect_worker({
                "name": "w1", "terminal": "t1", "report_path": str(self.root / "absent.md"),
            })["live_status"], "missing")
            # A removed terminal has no screen, but boot must still be "known"
            # so dispatch can record the premature exit instead of timing out.
            boot = rt.inspect_boot({"terminal": "t1"})
            self.assertEqual((boot["known"], boot["proc_state"]), (True, "missing"))

    def test_unconfirmable_get_still_fails_closed(self) -> None:
        rt = bf.HcBackend()
        for payload, rc, stderr in (
            ("not json", 0, ""),
            ({"error": "connection refused"}, 1, ""),
            ({}, 0, ""),
            ("[]", 0, ""),
            ({"address": "t1", "state": "live"}, 1, "connection failed"),
            ({"address": "t1", "state": "quantum"}, 0, ""),
        ):
            with self.subTest(payload=payload, rc=rc):
                patch_bin, patch_run = self._hc_run(payload, rc=rc, stderr=stderr)
                with patch_bin, patch_run, self.assertRaises(RuntimeError):
                    rt._terminal_info("t1")

    def test_terminate_finished_terminal_kills_then_removes(self) -> None:
        rt = bf.HcBackend()
        state = {"t1": "finished"}
        calls = []

        def fake_run(cmd, **_kw):
            op, addr = cmd[1], cmd[3]
            calls.append(op)
            if op == "get":
                return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(self._FINISHED, address=addr)), "")
            if op == "kill":
                state[addr] = "finished"
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            if op == "rm":
                del state[addr]
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"ok": True}), "")
            self.fail(f"unexpected hc command: {cmd}")

        with mock.patch("baton_fleet.find_hc_bin", return_value="/fake/hc"), \
             mock.patch("baton_fleet.subprocess.run", side_effect=fake_run):
            rt.terminate_worker({"terminal": "t1"})
        # kill+rm are idempotent on a finished terminal, so the normal path runs
        # instead of the old unreachable "missing" early return.
        self.assertEqual(calls, ["get", "kill", "rm"])
        self.assertNotIn("t1", state)


class FleetTransactionTests(_DeliveryTestBase):
    def setUp(self):
        super().setUp()
        self.rt = _FakeRuntime()
        self.rt.inspect_handler = lambda w: {
            "state": "exited", "live_status": "exited", "working": False, "settled": True,
            "delivery_failed": False, "report_exists": False, "turn": 1,
        }
        self.rt.wait_step = lambda *_: {}

    def test_tmux_status_identifies_exact_pane_and_rejects_unconfirmed_results(self):
        rt = bf.TmuxBackend()
        worker = {"terminal": "audit", "tmux_pane": "%3"}
        cases = (
            ("||\n", ("missing", None)),
            ("|||\n", ("missing", None)),
            ("%3|0|\n", ("live", None)),
            ("%3|0||\n", ("live", None)),
            ("%3|1|2\n", ("exited", 2)),
            ("%3|1|2|\n", ("exited", 2)),
            ("%3|1||TERM\n", ("exited", -15)),
            ("%3|1||kill\n", ("exited", -9)),
            ("%3|1||\n", ("exited", None)),
        )
        for output, expected in cases:
            with self.subTest(output=output), mock.patch.object(rt, "_tmux", return_value=subprocess.CompletedProcess([], 0, output, "")):
                self.assertEqual(rt._pane_status(worker), expected)
        # tmux reports a vanished socket with a parenthesized errno suffix.
        enoent = subprocess.CompletedProcess(
            [], 1, "",
            "error connecting to /private/tmp/tmux-501/bt (No such file or directory)",
        )
        with mock.patch.object(rt, "_tmux", return_value=enoent):
            self.assertEqual(rt._pane_status(worker), ("missing", None))
        for reply in (subprocess.CompletedProcess([], 0, "%4|0|", ""), subprocess.CompletedProcess([], 1, "", "connection failed")):
            with self.subTest(reply=reply), mock.patch.object(rt, "_tmux", return_value=reply), self.assertRaises(RuntimeError):
                rt._pane_status(worker)

    def test_wait_does_not_overwrite_stop(self):
        self._seed_run()
        self.rt.wait_step = lambda *_: self.manager.stop_worker(self.project, "w1")
        with self._patch_manager(self.rt):
            result = self.manager.wait(self.project, timeout=1)
        self.assertEqual(result["stopped_workers"], ["w1"])
        self.assertEqual(self._w("fl-deliv-01")["status"], "stopped")

    def test_wait_cannot_resurrect_purged_run(self):
        _, run = self._seed_run()
        self.rt.wait_step = lambda *_: self.manager.clean(self.project, purge_reports=True)
        with self._patch_manager(self.rt), self.assertRaises(FileNotFoundError):
            self.manager.wait(self.project, timeout=1)
        self.assertFalse(run.exists())

    def test_apply_revalidates_stop_round_and_leases(self):
        for case in ("stop", "round", "lease"):
            with self.subTest(case=case), self._patch_manager(self.rt, is_git=True):
                rid = "fl-check-" + case
                sbox = self.root / case
                sbox.mkdir()
                _, run = self._seed_run(run_id=rid, is_git=True, worker_specs=[{
                    "name": "w1", "mode": "rw", "sandbox": str(sbox), "baseline_sha": "abc"}])
                (self.project / "file.txt").write_text("old\n")
                patch = "diff --git a/file.txt b/file.txt\n--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+new\n"
                git = self.manager._git

                def preflight(proj, *args, **kw):
                    result = git(proj, *args, **kw)
                    if "--check" in args:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if case == "stop":
                            self.manager.stop_worker(self.project, "w1")
                        elif case == "round":
                            self.rt.send_handler = lambda *_a, **_kw: {"ok": True, "delivered": True}
                            self.manager.send_to_worker(self.project, "w1", "next")
                        else:
                            self.store.start(proj, "codex", "editing", ["file.txt"], session_id="other")
                    return result

                git(self.project, "init", "-q")
                with mock.patch.object(self.manager, "_sandbox_diff", return_value=patch), \
                     mock.patch.object(self.manager, "_git", side_effect=preflight), \
                     self.assertRaisesRegex(RuntimeError, "stopped|changed|lease"):
                    self.manager.apply_worker(self.project, "w1")
                self.assertEqual((self.project / "file.txt").read_text(), "old\n")
                self.assertFalse((run / "pre-apply-backup-w1").exists())

    def test_clean_failure_preserves_sandbox_and_allows_retry(self):
        box = self.root / "box"
        box.mkdir()
        _, run = self._seed_run(worker_specs=[{"name": "w1", "sandbox": str(box)}, {"name": "w2"}])
        def fail(w):
            if w["name"] == "w1":
                raise RuntimeError("still live")
        self.rt.terminate_handler = fail
        with self._patch_manager(self.rt):
            result = self.manager.clean(self.project, purge_reports=True)
            self.assertTrue(result["cleanup_errors"])
            self.assertTrue(result["reports_preserved"] and box.is_dir() and run.exists())
            self.assertEqual(self.manager.load_manifest(self.project, is_git=False)["status"], "cleanup_failed")
            self.rt.terminate_handler = None
            self.assertFalse(self.manager.clean(self.project, purge_reports=True)["cleanup_errors"])
            self.assertEqual(self.rt.terminated.count("w2"), 1)
            self.assertFalse(run.exists() or box.exists())

    def test_cli_clean_still_live_returns_failure_and_keeps_run(self):
        _, run = self._seed_run()
        loader = importlib.machinery.SourceFileLoader("baton_cli_cleanup_test", str(CLI))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(cli)
        self.rt.inspect_handler = lambda _: {"state": "live", "working": True}
        out = io.StringIO()
        with mock.patch.object(cli, "store", return_value=self.store), \
             mock.patch.object(cli.FleetManager, "_resolve_workspace", return_value=(self.project, False)), \
             mock.patch.object(cli.FleetManager, "_backend_for_manifest", return_value=self.rt), contextlib.redirect_stdout(out):
            rc = cli.main(["fleet", "clean", "--project", str(self.project), "--purge", "--json"])
        self.assertEqual(rc, 1)
        self.assertTrue(json.loads(out.getvalue())["cleanup_errors"])
        self.assertTrue(run.is_dir())

    def test_dispatch_rollback_failure_can_be_cleaned_by_id(self):
        self.manager._git(self.project, "init", "-q")
        self.rt.preflight = lambda: None
        self.rt.prepare_parent = lambda *_: ("local", False)
        self.rt.spawn_worker = mock.Mock(side_effect=[{"terminal": "t1"}, RuntimeError("second launch failed")])
        self.rt.inspect_handler = lambda _: {"state": "live", "working": True}
        def create(project, path, **kw):
            path.mkdir(parents=True)
            return "cow", "abc"
        with self._patch_manager(self.rt, is_git=True), mock.patch.object(bf, "get_backend", return_value=self.rt), \
             mock.patch.object(bf, "resolve_backend_name", return_value="hc"), \
             mock.patch.object(bf, "resolve_agent_command", return_value=["fake"]), \
             mock.patch.object(self.manager, "_create_rw_sandbox", side_effect=create):
            with self.assertRaisesRegex(RuntimeError, "rollback incomplete"):
                self.manager.dispatch(self.project, goal="dispatch", bg=True, worker_specs=["a:pi:rw:first", "b:pi:rw:second"])
            path, = self.manager._fleets_dir(self.project, is_git=True).glob("*/manifest.json")
            manifest = json.loads(path.read_text())
            self.assertEqual(manifest["status"], "cleanup_failed")
            boxes = [pathlib.Path(p) for p, kind in manifest["rollback_sandboxes"]]
            self.assertEqual(len(boxes), 2)
            self.assertTrue(all(box.is_dir() for box in boxes))
            self.rt.inspect_handler = lambda _: {"state": "missing"}
            self.assertFalse(self.manager.clean(self.project, manifest["run_id"])["cleanup_errors"])
            self.assertFalse(any(box.exists() for box in boxes))

    def test_rollback_preserves_worktree_when_git_removal_fails(self):
        self.manager._git(self.project, "init", "-q")
        self.rt.preflight = lambda: None
        self.rt.prepare_parent = lambda *_: ("parent", True)
        self.rt.spawn_worker = mock.Mock(side_effect=RuntimeError("spawn failed"))
        def create(project, path, **kw):
            path.mkdir(parents=True)
            return "worktree", "abc"
        with self._patch_manager(self.rt, is_git=True), mock.patch.object(bf, "get_backend", return_value=self.rt), \
             mock.patch.object(bf, "resolve_backend_name", return_value="hc"), \
             mock.patch.object(bf, "resolve_agent_command", return_value=["fake"]), \
             mock.patch.object(self.manager, "_create_rw_sandbox", side_effect=create):
            with self.assertRaisesRegex(RuntimeError, "rollback incomplete"):
                self.manager.dispatch(self.project, goal="dispatch", bg=True, worker_specs=["a:pi:rw:first"])
            path, = self.manager._fleets_dir(self.project, is_git=True).glob("*/manifest.json")
            manifest = json.loads(path.read_text())
            self.assertTrue(manifest["parent_cleaned"])
            self.assertTrue((path.parent / "sandboxes" / "a").is_dir())
            self.assertEqual(manifest["status"], "cleanup_failed")

    def test_stopped_retained_pane_clean_rechecks_state(self):
        self._seed_run(worker_specs=[{"name": "w1", "status": "stopped"}])
        self.rt.name = "tmux"
        with self._patch_manager(self.rt):
            self.rt.inspect_handler = lambda _: {"state": "live"}
            self.assertTrue(self.manager.clean(self.project)["cleanup_errors"])
            self.assertFalse(self.rt.terminated)
            self.rt.inspect_handler = lambda _: {"state": "exited"}
            self.assertFalse(self.manager.clean(self.project)["cleanup_errors"])
            self.assertEqual(self.rt.terminated, ["w1"])

    def test_interrupted_send_requires_explicit_retry(self):
        self._seed_run()
        self.rt.send_handler = mock.Mock(side_effect=[KeyboardInterrupt(), {"ok": True, "delivered": True}])
        with self._patch_manager(self.rt):
            with self.assertRaises(KeyboardInterrupt):
                self.manager.send_to_worker(self.project, "w1", "next")
            with self.assertRaisesRegex(ValueError, "unknown"):
                self.manager.send_to_worker(self.project, "w1", "retry")
            result = self.manager.send_to_worker(self.project, "w1", "retry", force=True)
            self.assertEqual(result["round"], 2)
            self.assertFalse(self._w("fl-deliv-01")["last_delivery_unknown"])
            self.assertEqual(len(self.rt.send_calls), 2)

    def test_conflicting_or_remote_split_fails_before_launch(self):
        for kwargs in ({"bg": True}, {"machine": "remote"}):
            with self.subTest(kwargs=kwargs), self._patch_manager(self.rt), \
                 mock.patch.object(bf, "resolve_backend_name", return_value="hc"), \
                 mock.patch.object(bf, "get_backend", side_effect=AssertionError("must fail before launch")), \
                 self.assertRaisesRegex(ValueError, "--split"):
                self.manager.dispatch(self.project, goal="test", split=True, worker_specs=["a:pi:ro:first"], **kwargs)

    def test_concurrent_submissions_share_round_cap(self):
        self._seed_run(scene_max_rounds=2)
        entered, release = threading.Event(), threading.Event()
        def send(*_a, **_kw):
            entered.set()
            self.assertTrue(release.wait(3))
            return {"ok": True, "delivered": True}
        self.rt.send_handler = send
        with self._patch_manager(self.rt), concurrent.futures.ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.manager.send_to_worker, self.project, "w1", "first")
            self.assertTrue(entered.wait(3))
            second = pool.submit(self.manager.send_to_worker, self.project, "w1", "second")
            try:
                self.assertIs(self._w("fl-deliv-01").get("last_delivery_unknown"), True)
            finally:
                release.set()
            self.assertEqual(first.result()["round"], 2)
            with self.assertRaisesRegex(ValueError, "at most"):
                second.result()
        self.assertEqual(len(self.rt.send_calls), 1)

    def test_unknown_ack_blocks_old_evidence_apply_and_blind_retry(self):
        manifest, _ = self._seed_run()
        worker = manifest["workers"][0]
        pathlib.Path(worker["done_path"]).write_text('{"status":"done"}')
        pathlib.Path(worker["report_path"]).write_text("old")
        self.rt.send_handler = lambda *_a, **_kw: {"ok": False, "delivered": None}
        with self._patch_manager(self.rt):
            self.manager.send_to_worker(self.project, "w1", "next")
            current = self._w(manifest["run_id"])
            self.assertIsNone(bf._read_done_sentinel(current))
            self.assertFalse(self.manager.wait(self.project, timeout=1)["all_settled"])
            self.assertTrue(self.manager.collect(self.project)["workers"][0]["stale_report"])
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                self.manager._check_worker_apply_ready(current, self.rt)
            with self.assertRaisesRegex(ValueError, "unknown"):
                self.manager.send_to_worker(self.project, "w1", "retry")
        self.assertEqual(len(self.rt.send_calls), 1)

    def test_bad_sentinel_does_not_mean_done(self):
        marker = self.root / "done.json"
        for text in ('', '{"sta', '[]', '{}', '{"status":"working"}'):
            with self.subTest(text=text):
                marker.write_text(text)
                self.assertIsNone(bf._read_done_sentinel({"done_path": str(marker)}))

    def test_lost_paste_ack_not_retried(self):
        rt = bf.PtyBackend()
        sock = self.root / "worker.sock"
        sock.touch()
        worker = {"name": "w", "terminal": "t", "sock_path": str(sock)}
        with mock.patch.object(rt, "inspect_boot", return_value={"known": True, "ready": True}), \
             mock.patch.object(rt, "_sock_call", return_value=None) as write, mock.patch.object(bf.time, "sleep"):
            self.manager._bootstrap_and_deliver(rt, [(worker, "task")], boot_timeout=1)
        self.assertEqual(write.call_count, 1)
        self.assertTrue(worker["first_message"]["delivery_unknown"])
        tmux = bf.TmuxBackend()
        def paste(args, **kw):
            if args[0] == "paste-buffer":
                raise subprocess.TimeoutExpired(args, 10)
        with mock.patch.object(tmux, "_tmux", side_effect=paste):
            self.assertIsNone(tmux.send_message({"terminal": "%1", "tmux_pane": "%1"}, "hi")["delivered"])

    def test_dispatch_clears_trust_for_inherited_policy(self):
        worker = {"name": "w", "terminal": "t", "permissions": {"policy": "inherit"}}
        rt = mock.Mock()
        rt.inspect_boot.return_value = {"known": True, "ready": True, "screen": "trust?", "check_trust": True}
        rt.send_message.return_value = {"ok": True}
        with mock.patch.object(bf, "detect_folder_trust_keys", return_value=["Enter"]):
            self.manager._bootstrap_and_deliver(rt, [(worker, "task")], boot_timeout=1)
        rt.send_keys.assert_called_once_with(worker, ["Enter"])
        rt.send_message.assert_called_once()
        self.assertTrue(worker["first_message"]["sent"])


if __name__ == "__main__":
    unittest.main()


class AcknowledgeDeliveryTests(_DeliveryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.rt = _FakeRuntime()

    def _mark_unknown(self, run_id: str) -> None:
        with self.manager._run_transaction(self.project, run_id, False) as manifest:
            manifest["workers"][0]["last_delivery_unknown"] = True
            manifest["workers"][0]["first_message"] = {"sent": False, "delivery_unknown": True}
            self.manager.save_manifest(self.project, manifest, is_git=False)

    def test_acknowledge_requires_observable_evidence(self) -> None:
        self._seed_run()
        self._mark_unknown("fl-deliv-01")
        self.rt.inspect_handler = lambda w: {"live_status": "working", "settled": False, "working": True}
        with self._patch_manager(self.rt):
            with self.assertRaisesRegex(RuntimeError, "no observable completion evidence"):
                self.manager.acknowledge_worker(self.project, "w1")
        self.assertTrue(self._w("fl-deliv-01")["last_delivery_unknown"])

    def test_acknowledge_clears_after_report_or_settled_worker(self) -> None:
        manifest, _ = self._seed_run()
        pathlib.Path(manifest["workers"][0]["report_path"]).write_text("result\n")
        self._mark_unknown("fl-deliv-01")
        self.rt.inspect_handler = lambda w: {"live_status": "working", "settled": False, "working": True}
        with self._patch_manager(self.rt):
            res = self.manager.acknowledge_worker(self.project, "w1", reason="report inspected")
        self.assertTrue(res["acknowledged"])
        self.assertEqual(res["evidence"], ["report_exists"])
        worker = self._w("fl-deliv-01")
        self.assertFalse(worker["last_delivery_unknown"])
        self.assertEqual(worker["delivery_acknowledged_evidence"], ["report_exists"])
        self.assertTrue(worker["first_message"]["sent"])

        # A settled live worker is also evidence even without a report file.
        self._seed_run(run_id="fl-deliv-02")
        self._mark_unknown("fl-deliv-02")
        self.rt.inspect_handler = lambda w: {"live_status": "idle", "settled": True, "working": False}
        with self._patch_manager(self.rt):
            res2 = self.manager.acknowledge_worker(self.project, "w1", run_id="fl-deliv-02")
        self.assertEqual(res2["evidence"], ["settled:idle"])
        self.assertFalse(self._w("fl-deliv-02")["last_delivery_unknown"])

    def test_acknowledge_rejects_stopped_cleaned_and_already_known(self) -> None:
        manifest, _ = self._seed_run()
        with self._patch_manager(self.rt):
            res = self.manager.acknowledge_worker(self.project, "w1")
            self.assertTrue(res["already_acknowledged"])
            with self.manager._run_transaction(self.project, "fl-deliv-01", False) as current:
                current["workers"][0]["status"] = "stopped"
                self.manager.save_manifest(self.project, current, is_git=False)
            with self.assertRaisesRegex(ValueError, "stopped"):
                self.manager.acknowledge_worker(self.project, "w1")

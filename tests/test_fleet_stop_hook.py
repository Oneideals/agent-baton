"""Tests for the optional worker Stop-hook accelerator (Phase 2 P2-C).

The accelerator is strictly a low-latency hint: it may wake the Steward early
and bypass one screen-read throttle, but it is never settlement evidence.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
import baton_fleet_stop_hook as sh  # noqa: E402
from fleet_test_support import FleetHarness, wait_until  # noqa: E402

HOOK_SCRIPT = ROOT / "lib" / "baton_fleet_stop_hook.py"


def run_hook(*args, stdin=None, env=None, timeout=10):
    full_env = dict(os.environ)
    full_env.pop(sh.STOP_SIGNAL_ENV, None)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-I", str(HOOK_SCRIPT), *args],
        input=stdin,
        text=True,
        capture_output=True,
        env=full_env,
        timeout=timeout,
    )


def read_records(path: pathlib.Path):
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


class StopHookScriptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-stop-hook-unit-")
        self.dir = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def test_hook_cli_writes_safe_bounded_record_and_exits_zero(self):
        sig = self.dir / "signals" / "w1.stop-signal.jsonl"
        payload = {
            "hook_event_name": "Stop",
            "session_id": "sess-123",
            "cwd": "/work/project",
            "transcript_path": "/tmp/transcript.jsonl",
            "last_assistant_message": "SUPER SECRET MESSAGE CONTENT",
            "prompt": "SUPER SECRET PROMPT",
        }
        res = run_hook("--signal", str(sig), stdin=json.dumps(payload))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "")
        self.assertTrue(sig.is_file())
        self.assertEqual(stat.S_IMODE(sig.stat().st_mode), 0o600)
        raw = sig.read_text(encoding="utf-8")
        self.assertNotIn("SUPER SECRET", raw)
        recs = read_records(sig)
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["schema"], sh.STOP_SIGNAL_SCHEMA)
        self.assertEqual(rec["event"], "stop")
        self.assertGreater(rec["at"], 0)
        self.assertEqual(rec["hook_event_name"], "Stop")
        self.assertEqual(rec["session_id"], "sess-123")
        self.assertEqual(rec["cwd"], "/work/project")
        self.assertEqual(rec["transcript_path"], "/tmp/transcript.jsonl")
        self.assertNotIn("last_assistant_message", rec)
        self.assertNotIn("prompt", rec)

    def test_hook_cli_event_filter_env_fallback_rotation_and_fail_open(self):
        # Non-Stop event must not emit a signal record.
        sig = self.dir / "w1.stop-signal.jsonl"
        res = run_hook("--signal", str(sig), stdin=json.dumps({"hook_event_name": "PreToolUse"}))
        self.assertEqual(res.returncode, 0)
        self.assertFalse(sig.exists())
        # Stop event matching is case-insensitive for non-Claude manual hooks.
        res = run_hook("--signal", str(sig), stdin=json.dumps({"hook_event_name": "stop"}))
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(read_records(sig)), 1)
        sig.unlink()
        # Env fallback + malformed stdin still records one tiny error-free stop hint.
        res = run_hook(stdin="not-json", env={sh.STOP_SIGNAL_ENV: str(sig)})
        self.assertEqual(res.returncode, 0)
        self.assertTrue(sig.exists())
        recs = read_records(sig)
        self.assertEqual(len(recs), 1)
        # Oversize file is rotated before append.
        sig.write_bytes(b"x" * (sh.MAX_SIGNAL_BYTES + 10))
        res = run_hook("--signal", str(sig), stdin=json.dumps({"hook_event_name": "Stop"}))
        self.assertEqual(res.returncode, 0)
        self.assertLess(sig.stat().st_size, 4096)
        recs = read_records(sig)
        self.assertEqual(len(recs), 1)
        self.assertGreater(recs[0]["at"], 0)
        # No signal target is a silent no-op; unwritable paths never raise.
        res = run_hook(stdin=json.dumps({"hook_event_name": "Stop"}))
        self.assertEqual(res.returncode, 0)
        blocker = self.dir / "not-a-dir"
        blocker.write_text("x", encoding="utf-8")
        res = run_hook("--signal", str(blocker / "signal.jsonl"), stdin=json.dumps({"hook_event_name": "Stop"}))
        self.assertEqual(res.returncode, 0)
        self.assertFalse((blocker / "signal.jsonl").exists())

    def test_read_baseline_and_fresh_signal_semantics(self):
        sig = self.dir / "w1.stop-signal.jsonl"
        worker = {"name": "w1", "stop_signal_path": str(sig)}
        self.assertEqual(sh.baseline_fields({}), {})
        empty_base = sh.baseline_fields(worker)
        self.assertEqual(empty_base["stop_signal_last_at"], 0.0)
        self.assertEqual(empty_base["stop_signal_size"], 0)
        self.assertEqual(empty_base["stop_signal_mtime_ns"], 0)

        self.assertTrue(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=100.0))
        with sig.open("ab") as fh:
            fh.write(b"corrupt-line\n")
        self.assertTrue(sh.write_signal(sig, {"session_id": "new"}, now=200.0))
        base = sh.baseline_fields(worker)
        self.assertEqual(base["stop_signal_last_at"], 200.0)
        self.assertGreater(base["stop_signal_size"], 0)
        self.assertEqual(sh.read_latest_signal(sig)["at"], 200.0)
        self.assertIsNone(sh.read_latest_signal(sig, since_epoch=200.0))
        self.assertEqual(sh.read_latest_signal(sig, since_epoch=150.0)["at"], 200.0)

        # Newest corrupt line is skipped while scanning backwards for a valid record.
        with sig.open("ab") as fh:
            fh.write(b"{\"event\":\"stop\",\"at\":\"not-a-number\"}\n")
        self.assertEqual(sh.read_latest_signal(sig)["at"], 200.0)

        rnd = {"baseline": {"stop_signal_last_at": 200.0}, "delivery_attempt_epoch": 50.0}
        self.assertIsNone(sh.fresh_signal(worker, rnd))
        self.assertTrue(sh.write_signal(sig, now=250.0))
        fresh = sh.fresh_signal(worker, rnd)
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh["at"], 250.0)
        rnd["stop_signal_seen_at"] = 250.0
        self.assertIsNone(sh.fresh_signal(worker, rnd))

        # Rounds without an accelerator baseline fall back to the delivery attempt epoch.
        legacy = {"baseline": {}, "delivery_attempt_epoch": 260.0}
        self.assertIsNone(sh.fresh_signal(worker, legacy))
        self.assertTrue(sh.write_signal(sig, now=270.0))
        self.assertEqual(sh.fresh_signal(worker, legacy)["at"], 270.0)

        blocker = self.dir / "file"
        blocker.write_text("x", encoding="utf-8")
        self.assertFalse(sh.write_signal(blocker / "x.jsonl", now=1.0))
        self.assertIsNone(sh.read_latest_signal(self.dir / "missing.jsonl"))

    def test_write_signal_rejects_symlinks_fifos_locks_and_enforces_mode(self):
        import fcntl
        target = self.dir / "target.json"
        target.write_text("ORIGINAL", encoding="utf-8")
        sig = self.dir / "symlink.stop-signal.jsonl"
        os.symlink(target, sig)
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=100.0))
        self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL")
        sig.unlink()
        # Dangling symlink must not create its target.
        missing = self.dir / "missing-target.json"
        os.symlink(missing, sig)
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=100.0))
        self.assertFalse(missing.exists())
        sig.unlink()
        # FIFO must fail immediately rather than blocking the Stop hook.
        os.mkfifo(sig)
        t0 = time.monotonic()
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=100.0))
        self.assertLess(time.monotonic() - t0, 0.5)
        sig.unlink()
        # Pre-existing loose permissions are tightened on append.
        sig.write_text("", encoding="utf-8")
        sig.chmod(0o644)
        self.assertTrue(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=100.0))
        self.assertEqual(stat.S_IMODE(sig.stat().st_mode), 0o600)
        # A held lock makes the optional hint skip quickly, never hang.
        fh = open(sig, "r+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            t0 = time.monotonic()
            self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=200.0))
            self.assertLess(time.monotonic() - t0, 0.5)
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
        self.assertTrue(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=300.0))
        self.assertEqual(sh.read_latest_signal(sig)["at"], 300.0)

    def test_write_signal_invalid_numeric_and_surrogate_never_raise(self):
        sig = self.dir / "invalid.stop-signal.jsonl"
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=10**400))
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=float("nan")))
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop"}, now=-1.0))
        self.assertFalse(sh.write_signal(sig, {"hook_event_name": "Stop", "session_id": "\ud800"}, now=100.0))
        self.assertFalse(sig.exists())

    def test_inherited_stop_signal_env_is_scrubbed(self):
        import baton_fleet as bf
        self.assertIn(sh.STOP_SIGNAL_ENV, bf.ENV_SCRUB_KEYS)

    def test_out_of_order_records_and_corrupt_round_numbers_fail_closed(self):
        sig = self.dir / "ooo.stop-signal.jsonl"
        with sig.open("wb") as fh:
            fh.write(b'{"event":"stop","at":200}\n{"event":"stop","at":100}\n')
        self.assertEqual(sh.read_latest_signal(sig)["at"], 200.0)
        self.assertEqual(sh.read_latest_signal(sig, since_epoch=150.0)["at"], 200.0)
        self.assertEqual(sh.read_latest_signal(sig, since_epoch=100.0)["at"], 200.0)
        self.assertIsNone(sh.read_latest_signal(sig, since_epoch=200.0))
        worker = {"name": "w1", "stop_signal_path": str(sig)}
        self.assertEqual(sh.baseline_fields(worker)["stop_signal_last_at"], 200.0)
        # A stale low-at record appended later must not mask the newer record.
        with sig.open("ab") as fh:
            fh.write(b'{"event":"stop","at":50}\n')
        rnd = {"baseline": {"stop_signal_last_at": 120.0}, "delivery_attempt_epoch": 0.0}
        self.assertEqual(sh.fresh_signal(worker, rnd)["at"], 200.0)
        # Corrupt persisted numeric state (huge int, NaN) must not raise and
        # must fail closed rather than accept a stale record.
        for bad in (10**400, float("nan"), float("inf"), "not-a-number"):
            rnd_bad = {"baseline": {"stop_signal_last_at": bad}, "delivery_attempt_epoch": 0.0}
            self.assertIsNone(sh.fresh_signal(worker, rnd_bad))
            rnd_seen = {"baseline": {"stop_signal_last_at": 0.0}, "stop_signal_seen_at": bad}
            self.assertIsNone(sh.fresh_signal(worker, rnd_seen))
        rnd_legacy = {"baseline": {}, "delivery_attempt_epoch": 10**400}
        self.assertIsNone(sh.fresh_signal(worker, rnd_legacy))

    def test_tail_read_finds_newest_valid_record_in_large_file(self):
        sig = self.dir / "big.stop-signal.jsonl"
        with sig.open("wb") as fh:
            fh.write(b"z" * (sh.TAIL_READ_BYTES + 250_000))
            fh.write(b"\n")
        self.assertTrue(sh.write_signal(sig, {"session_id": "tail"}, now=999.0))
        rec = sh.read_latest_signal(sig)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["at"], 999.0)
        self.assertEqual(rec["session_id"], "tail")


class StopHookInjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-stop-inject-unit-")
        self.dir = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def test_inject_merges_settings_preserves_user_hooks_and_is_idempotent(self):
        sig = self.dir / "signal dir" / "w1.stop-signal.jsonl"
        existing_stop = {"matcher": "custom", "hooks": [{"type": "command", "command": "echo existing"}]}
        existing = {
            "sandbox": {"enabled": False},
            "mcp": {"x": 1},
            "hooks": {
                "Stop": [existing_stop],
                "PreToolUse": [{"matcher": "Bash", "hooks": []}],
            },
        }
        argv = [
            "claude", "--permission-mode", "bypassPermissions",
            "--settings", json.dumps(existing),
        ]
        out, info = sh.inject_claude_hook(argv, signal_path=sig)
        self.assertTrue(info["injected"])
        self.assertEqual(info["reason"], None)
        idx = out.index("--settings")
        settings = json.loads(out[idx + 1])
        self.assertEqual(settings["sandbox"], {"enabled": False})
        self.assertEqual(settings["mcp"], {"x": 1})
        self.assertEqual(len(settings["hooks"]["Stop"]), 2)
        self.assertEqual(settings["hooks"]["Stop"][0], existing_stop)
        self.assertEqual(settings["hooks"]["PreToolUse"], existing["hooks"]["PreToolUse"])
        new_entry = settings["hooks"]["Stop"][1]
        self.assertEqual(new_entry["matcher"], "")
        hook = new_entry["hooks"][0]
        self.assertEqual(hook["type"], "command")
        self.assertEqual(hook["timeout"], 5)
        self.assertIn(str(HOOK_SCRIPT), hook["command"])
        self.assertIn(str(sig), hook["command"])
        # Idempotent: injecting the same signal/command again adds nothing.
        out2, info2 = sh.inject_claude_hook(out, signal_path=sig)
        self.assertTrue(info2["injected"])
        settings2 = json.loads(out2[out2.index("--settings") + 1])
        self.assertEqual(len(settings2["hooks"]["Stop"]), 2)
        self.assertEqual(out, out2)
        # The generated shell command runs under /bin/sh even with spaces in paths.
        res = subprocess.run(
            ["/bin/sh", "-c", hook["command"]],
            input=json.dumps({"hook_event_name": "Stop"}),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(read_records(sig)[-1]["hook_event_name"], "Stop")

    def test_inject_equals_form_absent_settings_and_fail_open_cases(self):
        sig = self.dir / "w1.stop-signal.jsonl"
        inline = json.dumps({"sandbox": {"enabled": False}})
        out, info = sh.inject_claude_hook(
            ["claude", f"--settings={inline}"], signal_path=sig,
        )
        self.assertTrue(info["injected"])
        settings = json.loads(out[1].split("=", 1)[1])
        self.assertEqual(settings["sandbox"], {"enabled": False})
        self.assertEqual(len(settings["hooks"]["Stop"]), 1)

        out, info = sh.inject_claude_hook(["claude", "--permission-mode", "bypassPermissions"], signal_path=sig)
        self.assertTrue(info["injected"])
        self.assertEqual(out[:2], ["claude", "--permission-mode"])
        settings = json.loads(out[out.index("--settings") + 1])
        self.assertEqual(len(settings["hooks"]["Stop"]), 1)

        # Non-Claude, non-JSON, file-path settings, disabled hooks and malformed
        # hook containers are left untouched with an explanatory reason.
        cases = [
            (["codex", "--dangerously-bypass-approvals-and-sandbox"], "agent_not_supported"),
            (["claude", "--settings", "{bad-json"], "settings_not_json"),
            (["claude", "--settings", "[1,2]"], "settings_not_object"),
            (["claude", "--settings", json.dumps({"disableAllHooks": True})], "hooks_disabled_in_settings"),
            (["claude", "--settings", json.dumps({"hooks": []})], "invalid_existing_hooks"),
            (["claude", "--settings", json.dumps({"hooks": {"Stop": "bad"}})], "invalid_existing_stop_hooks"),
        ]
        for argv, reason in cases:
            with self.subTest(reason=reason, argv=argv):
                out, info = sh.inject_claude_hook(argv, signal_path=sig)
                self.assertFalse(info["injected"])
                self.assertEqual(info["reason"], reason)
                self.assertEqual(out, argv)

        settings_file = self.dir / "user-settings.json"
        settings_file.write_text('{"hooks": {"Stop": []}}', encoding="utf-8")
        before = settings_file.read_text(encoding="utf-8")
        out, info = sh.inject_claude_hook(
            ["claude", "--settings", str(settings_file)], signal_path=sig,
        )
        self.assertFalse(info["injected"])
        self.assertEqual(info["reason"], "settings_not_json")
        self.assertEqual(out, ["claude", "--settings", str(settings_file)])
        self.assertEqual(settings_file.read_text(encoding="utf-8"), before)


class StewardAcceleratorUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-stop-steward-unit-")
        self.dir = pathlib.Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)

    def _steward(self):
        paths = fs.RunPaths(self.dir / "fleets", "run-unit")
        paths.run_dir.mkdir(parents=True, exist_ok=True)
        return bst.Steward(paths, self.dir, 1)

    def test_wait_tick_wakes_early_on_signal_change_and_respects_stop(self):
        sig = self.dir / "w1.stop-signal.jsonl"
        st = self._steward()
        st._watch_signals = [str(sig)]
        prior = st._signal_snapshot()

        def later():
            time.sleep(0.06)
            sh.write_signal(sig, {"session_id": "wake"}, now=time.time())

        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            th = threading.Thread(target=later, daemon=True)
            t0 = time.monotonic()
            th.start()
            st._wait_tick(2.0, prior)
            elapsed = time.monotonic() - t0
            th.join(timeout=2)
        self.assertLess(elapsed, 0.8)
        self.assertGreaterEqual(elapsed, 0.03)

        # A prior snapshot captured before a signal already written wakes on the
        # first check instead of sleeping the full poll interval.
        prior2 = st._signal_snapshot()
        sh.write_signal(sig, {"session_id": "already-new"}, now=time.time())
        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            t0 = time.monotonic()
            st._wait_tick(2.0, prior2)
            elapsed2 = time.monotonic() - t0
        self.assertLess(elapsed2, 0.3)

        # No watched signal paths preserves the plain sleep path.
        st._watch_signals = []
        t0 = time.monotonic()
        st._wait_tick(0.1)
        self.assertGreaterEqual(time.monotonic() - t0, 0.08)

        st.stop_requested = True
        t0 = time.monotonic()
        st._wait_tick(1.0)
        self.assertLess(time.monotonic() - t0, 0.05)

    def test_prepare_forces_one_screen_read_only_for_fresh_signal(self):
        st = self._steward()
        report = self.dir / "w1.md"
        sig = self.dir / "w1.stop-signal.jsonl"
        now = time.time()
        sh.write_signal(sig, {"session_id": "s1"}, now=now)
        worker = {
            "name": "w1", "terminal": "term-w1", "agent": "claude",
            "report_path": str(report), "report_writable": True,
            "stop_signal_path": str(sig),
        }
        manifest = {
            "fleet_schema": fs.FLEET_SCHEMA,
            "round_protocol": fs.ROUND_PROTOCOL,
            "backend": "hc", "final_evidence": "auto", "token_policy": "preferred",
            "workers": [worker],
        }
        rnd = fs.new_round_doc(
            run_id="run-unit", worker="w1", round_num=1, delivery_id="did-1",
            prompt_sha256="x" * 64,
            baseline={
                "report_exists": False, "report_size": None,
                "report_mtime_ns": None, "report_sha256": None, "turn": 0,
                "stop_signal_last_at": 0.0, "stop_signal_size": 0,
                "stop_signal_mtime_ns": 0,
            },
            report_path=str(report), report_writable=True,
            binding="report_token", token_policy="preferred",
            final_evidence="auto", round_state="reserved",
        )
        fake_get = {"ok": True, "info": {
            "state": "live", "status": {"state": "working"}, "reported": True, "turn": 1,
        }}
        st.screen_cache["w1"] = {
            "text": "cached screen", "mono": time.monotonic(),
            "stable_count": 1, "since": time.monotonic(),
        }
        with mock.patch.dict(os.environ, {"BATON_FLEET_SCREEN_POLL_SECONDS": "60"}), \
                mock.patch.object(bst, "hc_get_terminal", return_value=fake_get), \
                mock.patch.object(bst, "hc_read_text", return_value="fresh screen") as read_mock:
            prep = st._prepare(manifest, [rnd], state={})
        self.assertEqual(read_mock.call_count, 1)
        self.assertEqual(prep["w1"]["stop_signal"]["at"], now)
        self.assertEqual(prep["w1"]["screen"], "fresh screen")

        # Stale/seen signal: same recent cache suppresses the screen read.
        rnd["baseline"]["stop_signal_last_at"] = now
        st.screen_cache["w1"] = {
            "text": "cached screen", "mono": time.monotonic(),
            "stable_count": 1, "since": time.monotonic(),
        }
        with mock.patch.dict(os.environ, {"BATON_FLEET_SCREEN_POLL_SECONDS": "60"}), \
                mock.patch.object(bst, "hc_get_terminal", return_value=fake_get), \
                mock.patch.object(bst, "hc_read_text", return_value="fresh screen") as read_mock:
            prep2 = st._prepare(manifest, [rnd], state={})
        self.assertEqual(read_mock.call_count, 0)
        self.assertIsNone(prep2["w1"]["stop_signal"])


    def test_prepare_forces_post_stop_followup_sample_once(self):
        st = self._steward()
        report = self.dir / "w1.md"
        sig = self.dir / "w1.stop-signal.jsonl"
        now = time.time()
        sh.write_signal(sig, {"session_id": "s1"}, now=now)
        worker = {
            "name": "w1", "terminal": "term-w1", "agent": "claude",
            "report_path": str(report), "report_writable": True,
            "stop_signal_path": str(sig),
        }
        manifest = {
            "fleet_schema": fs.FLEET_SCHEMA,
            "round_protocol": fs.ROUND_PROTOCOL,
            "backend": "hc", "final_evidence": "auto", "token_policy": "preferred",
            "workers": [worker],
        }
        rnd = fs.new_round_doc(
            run_id="run-unit", worker="w1", round_num=1, delivery_id="did-1",
            prompt_sha256="x" * 64,
            baseline={
                "report_exists": False, "report_size": None,
                "report_mtime_ns": None, "report_sha256": None, "turn": 0,
                "stop_signal_last_at": 0.0, "stop_signal_size": 0,
                "stop_signal_mtime_ns": 0,
            },
            report_path=str(report), report_writable=True,
            binding="report_token", token_policy="preferred",
            final_evidence="auto", round_state="delivered",
        )
        fake_get = {"ok": True, "info": {
            "state": "live", "status": {"state": "working"}, "reported": True, "turn": 1,
        }}
        # Simulate the follow-up pending flag set after consuming the Stop
        # hint; the next prepare must take one fresh forced sample even though
        # the signal is now at the floor and the cache is very recent.
        rnd["baseline"]["stop_signal_last_at"] = now
        rnd["stop_signal_seen_at"] = now
        rnd["stop_signal_followup_pending"] = True
        st.screen_cache["w1"] = {
            "text": "first fresh screen", "mono": time.monotonic(),
            "stable_count": 1, "since": time.monotonic(),
        }
        with mock.patch.dict(os.environ, {"BATON_FLEET_SCREEN_POLL_SECONDS": "60"}), \
                mock.patch.object(bst, "hc_get_terminal", return_value=fake_get), \
                mock.patch.object(bst, "hc_read_text", return_value="second fresh screen") as read_mock:
            prep = st._prepare(manifest, [rnd], state={})
        self.assertEqual(read_mock.call_count, 1)
        self.assertTrue(prep["w1"].get("stop_signal_followup"))
        self.assertEqual(prep["w1"]["screen"], "second fresh screen")
        # Once cleared by _step, the throttle applies again.
        rnd.pop("stop_signal_followup_pending", None)
        with mock.patch.dict(os.environ, {"BATON_FLEET_SCREEN_POLL_SECONDS": "60"}), \
                mock.patch.object(bst, "hc_get_terminal", return_value=fake_get), \
                mock.patch.object(bst, "hc_read_text", return_value="third screen") as read_mock:
            prep2 = st._prepare(manifest, [rnd], state={})
        self.assertEqual(read_mock.call_count, 0)
        self.assertFalse(prep2["w1"].get("stop_signal_followup"))


def make_stub_cli(path: pathlib.Path, name: str, *, signal_mode: str = "hook") -> None:
    script = f"""#!/usr/bin/env python3
import hashlib, json, os, pathlib, re, select, subprocess, sys, time

NAME = {name!r}
SIGNAL_MODE = {signal_mode!r}
HOOK_SCRIPT = {str(HOOK_SCRIPT)!r}
round_num = 0
done_path_s = ""

def emit_signal():
    sig = os.environ.get("BATON_FLEET_STOP_SIGNAL")
    if not sig:
        return
    if SIGNAL_MODE == "hook":
        payload = json.dumps({{"hook_event_name": "Stop", "session_id": "stub-session",
                              "cwd": os.getcwd(),
                              "last_assistant_message": "SECRET-STUB-MESSAGE"}})
        subprocess.run([sys.executable, "-I", HOOK_SCRIPT, "--signal", sig],
                       input=payload, text=True, timeout=5)
    elif SIGNAL_MODE == "garbage":
        pathlib.Path(sig).write_bytes(b"not json\\n{{\\"event\\":\\"stop\\",\\"at\\":\\"bad\\"}}\\n")

def prompt():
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
    emit_signal()
    m_rep = re.search(r"(?:result report to:|result report at:)\\s*`([^`]+)`", prompt_text)
    m_done = re.search(r"([/A-Za-z0-9_.-]+\\.done\\.json)", prompt_text)
    if m_done:
        done_path_s = m_done.group(1)
    rpath = pathlib.Path(m_rep.group(1)) if m_rep else None
    dpath = pathlib.Path(done_path_s) if done_path_s else None
    if dpath is None and rpath is not None:
        dpath = rpath.with_suffix(".done.json")
    if rpath:
        rpath.parent.mkdir(parents=True, exist_ok=True)
        head = re.search(r"<!-- baton-round: \\d+ [0-9a-f]+ -->", prompt_text)
        tail = re.search(r"<!-- baton-round-end: \\d+ [0-9a-f]+ -->", prompt_text)
        parts = []
        if head:
            parts.append(head.group(0))
        parts.append(f"### stop-hook report {{NAME}} round {{round_num}}")
        parts.append("prompt-sha " + hashlib.sha256(prompt_text.encode("utf-8")).hexdigest())
        if tail:
            parts.append(tail.group(0))
        rpath.write_text("\\n".join(parts) + "\\n", encoding="utf-8")
    if dpath:
        dpath.parent.mkdir(parents=True, exist_ok=True)
        dpath.write_text(json.dumps({{"status": "done", "summary": f"{{NAME}} round {{round_num}} ok"}}), encoding="utf-8")
    prompt()
"""
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def round_of(h, rp, worker="w1", n=1):
    return next(
        (r for r in h.rounds(rp)
         if r.get("worker") == worker and int(r.get("round") or 0) == n),
        None,
    )


def wait_round(h, rp, worker="w1", n=1, states=None, *, timeout=15.0):
    def _pred():
        r = round_of(h, rp, worker, n)
        if not r:
            return None
        if states is not None and r.get("state") not in states:
            return None
        return r
    return wait_until(_pred, timeout=timeout)


class StopHookIntegrationTests(unittest.TestCase):
    def make_harness(self, stub_name="claude", *, signal_mode="hook"):
        h = FleetHarness(prefix="baton-stop-it-")
        self.addCleanup(h.close)
        stub_bin = h.root / "stub_bin"
        stub_bin.mkdir()
        make_stub_cli(stub_bin / stub_name, stub_name, signal_mode=signal_mode)
        sock_dir = pathlib.Path(tempfile.mkdtemp(prefix="bs-", dir="/tmp"))
        self.addCleanup(lambda: shutil.rmtree(sock_dir, ignore_errors=True))
        py_dir = str(pathlib.Path(sys.executable).resolve().parent)
        h.set_env(
            PATH=f"{stub_bin}:{py_dir}:/usr/bin:/bin",
            BATON_PTY_SOCK_DIR=str(sock_dir),
            BATON_TMUX_BIN="",
            BATON_FLEET_STEWARD_POLL_SECONDS="0.02",
            BATON_FLEET_QUIET_SECONDS="0.06",
            BATON_FLEET_SCREEN_POLL_SECONDS="0.02",
        )
        h.start()
        return h

    def dispatch_poll(self, h, worker_spec, **kwargs):
        kwargs.setdefault("backend", "pty")
        kwargs.setdefault("require_supervision", True)
        kwargs.setdefault("goal", "stop hook accelerator task")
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

    def test_pty_poll_accelerator_dispatch_consumes_signal_and_tracks_followup_baseline(self):
        h = self.make_harness("claude", signal_mode="hook")
        mf = self.dispatch_poll(
            h, "w1:claude:ro:stop hook task", stop_hook_accelerator=True,
        )
        rid = mf["run_id"]
        rp = h.paths_for(rid)
        acc = (mf.get("accelerator") or {}).get("stop_hook") or {}
        self.assertTrue(acc.get("requested"))
        self.assertTrue(acc.get("enabled"))
        self.assertEqual(acc.get("mode"), "best_effort")
        self.assertFalse(acc.get("required_for_correctness"))
        self.assertTrue(acc.get("consumed_by_steward"))
        self.assertEqual(acc.get("env_var"), sh.STOP_SIGNAL_ENV)
        self.assertTrue(str(acc.get("script") or "").endswith("baton_fleet_stop_hook.py"))
        wrec = (acc.get("workers") or {}).get("w1") or {}
        self.assertEqual(wrec.get("agent"), "claude")
        self.assertTrue(wrec.get("injected"))
        self.assertEqual(wrec.get("reason"), "injected")
        self.assertFalse(wrec.get("manual_hook_required"))
        signal_path = pathlib.Path(wrec["signal_path"])
        worker0 = mf["workers"][0]
        self.assertEqual(worker0.get("stop_signal_path"), str(signal_path))
        # The session-local Claude --settings carries the injected Stop hook.
        launch = worker0.get("launch_command") or []
        self.assertIn("--settings", launch)
        settings = json.loads(launch[launch.index("--settings") + 1])
        stop_hooks = settings["hooks"]["Stop"]
        self.assertEqual(len(stop_hooks), 1)
        cmd = stop_hooks[0]["hooks"][0]["command"]
        self.assertIn("baton_fleet_stop_hook.py", cmd)
        self.assertIn(str(signal_path), cmd)
        self.assertEqual(settings["sandbox"], {"enabled": False})
        # The PTY spec receives the per-worker signal path in its environment.
        pty_spec = json.loads((rp.run_dir / "pty" / "w1" / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual((pty_spec.get("extra_env") or {}).get(sh.STOP_SIGNAL_ENV), str(signal_path))

        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertEqual(rnd1.get("outcome"), "settled")
        base1 = rnd1.get("baseline") or {}
        self.assertIn("stop_signal_last_at", base1)
        self.assertEqual(base1.get("stop_signal_last_at"), 0.0)
        self.assertIn("stop_signal_size", base1)
        self.assertIn("stop_signal_mtime_ns", base1)
        self.assertGreater(float(rnd1.get("stop_signal_seen_at") or 0.0), 0.0)
        self.assertTrue(rnd1.get("stop_signal_seen_at_utc"))
        # Signal is bookkeeping only: never start evidence or observation payload.
        self.assertNotIn("stop_signal", rnd1.get("start_evidence") or [])
        obs1 = rnd1.get("last_observation") or {}
        for key in obs1:
            self.assertNotIn("stop_signal", key)
        self.assertIn("done_sentinel_observed", rnd1.get("start_evidence") or [])
        recs = read_records(signal_path)
        self.assertEqual(len(recs), 1)
        self.assertNotIn("SECRET-STUB-MESSAGE", signal_path.read_text(encoding="utf-8"))
        first_at = float(recs[0]["at"])
        self.assertEqual(float(rnd1["stop_signal_seen_at"]), first_at)

        sent = h.manager.send_to_worker(h.project, "w1", "round two follow-up", run_id=rid)
        self.assertTrue(sent.get("accepted"), sent)
        rnd2 = wait_round(h, rp, "w1", 2, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd2, "round 2 did not settle")
        self.assertEqual(rnd2.get("state"), "settled")
        base2 = rnd2.get("baseline") or {}
        self.assertGreaterEqual(float(base2.get("stop_signal_last_at") or 0.0), first_at)
        self.assertGreater(float(rnd2.get("stop_signal_seen_at") or 0.0), first_at)
        self.assertEqual(len(read_records(signal_path)), 2)
        self.assertNotIn("stop_signal", rnd2.get("start_evidence") or [])

    def test_pty_poll_corrupt_hint_is_ignored_and_never_required_for_settlement(self):
        h = self.make_harness("claude", signal_mode="garbage")
        mf = self.dispatch_poll(
            h, "w1:claude:ro:stop hook corrupt hint", stop_hook_accelerator=True,
        )
        rp = h.paths_for(mf["run_id"])
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "corrupt hint must not prevent settlement")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertEqual(rnd1.get("outcome"), "settled")
        self.assertFalse(rnd1.get("stop_signal_seen_at"))
        signal_path = pathlib.Path(mf["workers"][0]["stop_signal_path"])
        self.assertTrue(signal_path.exists())
        self.assertEqual(sh.read_latest_signal(signal_path), None)
        self.assertIn("done_sentinel_observed", rnd1.get("start_evidence") or [])

    def test_pty_poll_non_claude_worker_gets_env_signal_path_for_manual_hook(self):
        h = self.make_harness("pi", signal_mode="hook")
        mf = self.dispatch_poll(
            h, "w1:pi:ro:manual stop hook task", stop_hook_accelerator=True,
        )
        rp = h.paths_for(mf["run_id"])
        acc = (mf.get("accelerator") or {}).get("stop_hook") or {}
        self.assertTrue(acc.get("enabled"))
        wrec = (acc.get("workers") or {}).get("w1") or {}
        self.assertEqual(wrec.get("agent"), "pi")
        self.assertFalse(wrec.get("injected"))
        self.assertEqual(wrec.get("reason"), "agent_not_supported")
        self.assertTrue(wrec.get("manual_hook_required"))
        signal_path = pathlib.Path(wrec["signal_path"])
        pty_spec = json.loads((rp.run_dir / "pty" / "w1" / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual((pty_spec.get("extra_env") or {}).get(sh.STOP_SIGNAL_ENV), str(signal_path))
        launch = mf["workers"][0].get("launch_command") or []
        self.assertNotIn("--settings", launch)
        rnd1 = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
        self.assertIsNotNone(rnd1, "round 1 did not settle")
        self.assertEqual(rnd1.get("state"), "settled")
        self.assertGreater(float(rnd1.get("stop_signal_seen_at") or 0.0), 0.0)
        self.assertTrue(read_records(signal_path))

    def test_hc_warm_run_accelerator_manifest_env_baseline_and_consumption(self):
        with FleetHarness(prefix="baton-stop-hc-") as h:
            mf = h.dispatch(
                worker_specs=("w1:claude:ro:hc stop hook task",),
                stop_hook_accelerator=True,
            )
            rid = mf["run_id"]
            rp = h.paths_for(rid)
            acc = (mf.get("accelerator") or {}).get("stop_hook") or {}
            self.assertTrue(acc.get("enabled"))
            self.assertTrue(acc.get("consumed_by_steward"))
            wrec = (acc.get("workers") or {}).get("w1") or {}
            self.assertTrue(wrec.get("injected"))
            signal_path = pathlib.Path(wrec["signal_path"])
            # HC run argv carries the env var and injected session-local hook.
            run_calls = [
                c for c in (h.read_state().get("calls") or [])
                if c.get("argv") and c["argv"][0] == "run"
            ]
            self.assertTrue(run_calls)
            argv = run_calls[-1]["argv"]
            self.assertIn(f"{sh.STOP_SIGNAL_ENV}={signal_path}", argv)
            self.assertIn("--settings", argv)
            settings = json.loads(argv[argv.index("--settings") + 1])
            self.assertIn("Stop", settings.get("hooks") or {})

            worker = mf["workers"][0]
            term = worker["terminal"]
            rnd = wait_until(lambda: round_of(h, rp, "w1", 1), timeout=8)
            base = rnd.get("baseline") or {}
            self.assertIn("stop_signal_last_at", base)
            self.assertIn("stop_signal_size", base)
            self.assertIn("stop_signal_mtime_ns", base)
            h.set_working(term, turn=1)
            wait_until(lambda: (round_of(h, rp, "w1", 1) or {}).get("start_evidence"), timeout=6)
            report = pathlib.Path(rnd["report"]["path"])
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                f"<!-- baton-round: 1 {rnd['delivery_id']} -->\n"
                "hc stop hook result\n"
                f"<!-- baton-round-end: 1 {rnd['delivery_id']} -->\n",
                encoding="utf-8",
            )
            time.sleep(0.05)
            sh.write_signal(signal_path, {"hook_event_name": "Stop"}, now=time.time())
            time.sleep(0.05)
            h.set_idle(term)
            got = wait_round(h, rp, "w1", 1, states=fs.TERMINAL_ROUND_STATES)
            self.assertIsNotNone(got, "hc round did not settle")
            self.assertEqual(got.get("state"), "settled")
            self.assertGreater(float(got.get("stop_signal_seen_at") or 0.0), 0.0)
            self.assertNotIn("stop_signal", got.get("start_evidence") or [])
            self.assertTrue(all("stop_signal" not in k for k in (got.get("last_observation") or {})))

    def test_accelerator_requested_without_stewarded_supervision_is_explicitly_disabled(self):
        h = self.make_harness("claude", signal_mode="hook")
        # Legacy pty dispatch (no --require-supervision) has no steward consumer.
        mf = h.dispatch(
            backend="pty", goal="stop hook legacy task", bg=True,
            stop_hook_accelerator=True,
            worker_specs=("w1:claude:ro:stop hook legacy task",),
        )
        self.addCleanup(self._safe_clean, h, mf["run_id"])
        acc = (mf.get("accelerator") or {}).get("stop_hook") or {}
        self.assertTrue(acc.get("requested"))
        self.assertFalse(acc.get("enabled"))
        self.assertFalse(acc.get("consumed_by_steward"))
        self.assertTrue(str(acc.get("reason") or "").startswith("supervision_"))
        self.assertEqual(acc.get("workers"), {})
        self.assertNotIn("stop_signal_path", mf["workers"][0])
        pty_spec = json.loads(
            (h.paths_for(mf["run_id"]).run_dir / "pty" / "w1" / "spec.json").read_text(encoding="utf-8")
        )
        self.assertNotIn(sh.STOP_SIGNAL_ENV, pty_spec.get("extra_env") or {})


if __name__ == "__main__":
    unittest.main()

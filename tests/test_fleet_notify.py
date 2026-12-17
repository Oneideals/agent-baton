"""Unit tests for Tier-1/Tier-2 notification planning and coordinator validation."""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet_notify as fn  # noqa: E402
import baton_fleet_state as fs  # noqa: E402


class CoordinatorIdentityTests(unittest.TestCase):
    def test_agent_foreground_accepted(self):
        info = {
            "state": "live", "address": "t1", "name": "main",
            "foreground": {"argv": ["/usr/local/bin/claude", "--x"], "pid": 10},
            "status": {"app": "claude", "state": "idle"},
        }
        res = fn.coordinator_identity_check(info, expected_terminal="t1")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["foreground"], "claude")

    def test_wrapper_shell_without_status_rejected(self):
        info = {
            "state": "live", "address": "t1", "name": "main",
            "foreground": {"argv": ["/bin/zsh", "-lic", "claude"], "pid": 10},
        }
        res = fn.coordinator_identity_check(info, expected_terminal="t1")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "wrapper_shell_not_agent")

    def test_dummy_sleep_rejected_even_with_status(self):
        info = {
            "state": "live", "address": "t1", "name": "main",
            "foreground": {"argv": ["sleep", "14400"], "pid": 10},
            "status": {"app": "claude", "state": "idle"},
        }
        self.assertFalse(fn.coordinator_identity_check(info, expected_terminal="t1")["ok"])

    def test_owned_dummy_coordinator_rejected(self):
        info = {
            "state": "live", "address": "t1", "name": "flc-1234",
            "foreground": {"argv": ["/usr/local/bin/claude"], "pid": 10},
            "status": {"app": "claude"},
        }
        res = fn.coordinator_identity_check(info, expected_terminal="t1")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "owned_dummy_coordinator")

    def test_argv_fallback_agent_accepted_and_shell_rejected(self):
        base = {"state": "live", "address": "t1", "name": "main"}
        self.assertTrue(fn.coordinator_identity_check(
            {**base, "argv": ["/opt/bin/codex"]}, expected_terminal="t1")["ok"])
        self.assertFalse(fn.coordinator_identity_check(
            {**base, "argv": ["/bin/bash"]}, expected_terminal="t1")["ok"])

    def test_terminal_mismatch_and_dead_rejected(self):
        info = {"state": "live", "address": "other", "name": "x",
                "foreground": {"argv": ["claude"]}, "status": {"app": "claude"}}
        self.assertEqual(fn.coordinator_identity_check(info, expected_terminal="t1")["reason"],
                         "terminal_mismatch")
        info["state"] = "finished"
        self.assertFalse(fn.coordinator_identity_check(info)["ok"])

    def test_arbitrary_foreground_without_status_rejected(self):
        info = {"state": "live", "address": "t1", "name": "x",
                "foreground": {"argv": ["less", "file.txt"]}}
        self.assertFalse(fn.coordinator_identity_check(info)["ok"])


class Tier2PlanTests(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.get(k) for k in (
            "BATON_TEST", "BATON_FLEET_TIER2_COALESCE_SECONDS",
            "BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS",
        )}
        os.environ["BATON_TEST"] = "1"
        os.environ["BATON_FLEET_TIER2_COALESCE_SECONDS"] = "0"
        os.environ["BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS"] = "0"

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def manifest(self, policy="attention"):
        return {"run_id": "fl-run", "notify_policy": policy, "parent_terminal": "t1"}

    def inbox(self):
        return {"episodes": [], "attempts": [], "episode_index": {},
                "settled_wake_sent": False}

    def ev(self, kind="report_missing", **kw):
        base = {"kind": kind, "worker": "w1", "round": 1, "delivery_id": "d1",
                "wake": True, "detail": "x"}
        base.update(kw)
        return base

    def test_none_policy_never_plans(self):
        inbox = self.inbox()
        planned = fn.plan_tier2_wakes(inbox, self.manifest("none"), now=100.0,
                                      pending_events=[self.ev()])
        self.assertEqual(planned, [])
        self.assertEqual(inbox.get("attempts"), [])

    def test_attention_whitelist_plans_one_attempt(self):
        inbox = self.inbox()
        planned = fn.plan_tier2_wakes(inbox, self.manifest(), now=100.0,
                                      pending_events=[self.ev()])
        self.assertEqual(len(planned), 1)
        att = planned[0]
        self.assertEqual(att["status"], "pending_send")
        self.assertEqual(att["kind"], "report_missing")
        self.assertEqual(att["message"], fn.TIER2_MESSAGE)
        self.assertFalse(inbox["episodes"][0]["notified"])

    def test_non_whitelisted_kind_is_tier1_inbox_only(self):
        inbox = self.inbox()
        planned = fn.plan_tier2_wakes(
            inbox, self.manifest(), now=100.0,
            pending_events=[self.ev(kind="auto_ack_skipped", wake=True)],
        )
        self.assertEqual(planned, [])
        self.assertEqual(len(inbox["episodes"]), 1)
        self.assertEqual(inbox["episodes"][0]["tier"], 1)
        self.assertFalse(inbox["episodes"][0]["wake_requested"])

    def test_multiple_events_same_step_coalesce_to_one_attempt(self):
        inbox = self.inbox()
        events = [
            self.ev(kind="report_missing", worker="w1"),
            self.ev(kind="report_stale", worker="w2"),
            self.ev(kind="pane_closed_mid_round", worker="w3"),
        ]
        now = 100.0
        os.environ["BATON_FLEET_TIER2_COALESCE_SECONDS"] = "5"
        os.environ["BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS"] = "60"
        planned = fn.plan_tier2_wakes(inbox, self.manifest(), now=now, pending_events=events)
        self.assertEqual(len(planned), 1)
        self.assertAlmostEqual(planned[0]["not_before_epoch"], now + 5.0)
        self.assertEqual(sum(1 for e in inbox["episodes"] if e["wake_requested"]), 3)
        # Deferred episodes are retried later when the min interval elapses.
        planned2 = fn.plan_tier2_wakes(inbox, self.manifest(), now=now + 61.0, pending_events=[])
        self.assertEqual(len(planned2), 1)

    def test_same_episode_key_coalesces_within_window(self):
        inbox = self.inbox()
        os.environ["BATON_FLEET_TIER2_COALESCE_SECONDS"] = "5"
        os.environ["BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS"] = "60"
        fn.record_episode(inbox, run_id="fl-run", worker="w1", round_num=1,
                          kind="blocked", detail="a", tier=2, wake=True, now=100.0)
        ep = fn.record_episode(inbox, run_id="fl-run", worker="w1", round_num=1,
                               kind="blocked", detail="b", tier=2, wake=True, now=102.0)
        self.assertEqual(len(inbox["episodes"]), 1)
        self.assertEqual(ep["count"], 2)
        self.assertEqual(ep["detail"], "b")

    def test_run_cap_three_attempts(self):
        inbox = self.inbox()
        for i in range(4):
            planned = fn.plan_tier2_wakes(
                inbox, self.manifest(), now=100.0 + i * 10.0,
                pending_events=[self.ev(kind="report_missing", worker=f"w{i}")],
            )
            if i < 3:
                self.assertEqual(len(planned), 1, i)
                # simulate consumed attempt
                planned[0]["status"] = "sent_ack"
            else:
                self.assertEqual(planned, [])
        self.assertEqual(fn.count_tier2_attempts(inbox), 3)
        suppressed = [e for e in inbox["episodes"] if e.get("wake_suppressed")]
        self.assertTrue(suppressed)
        self.assertEqual(suppressed[-1]["wake_suppressed"], "run_cap_reached")

    def test_settled_policy_wakes_once(self):
        inbox = self.inbox()
        ev = self.ev(kind="run_settled", worker=None, round=None, wake=True)
        p1 = fn.plan_tier2_wakes(inbox, self.manifest("settled"), now=100.0, pending_events=[ev])
        self.assertEqual(len(p1), 1)
        # even if caller re-emits the event, no second wake
        p2 = fn.plan_tier2_wakes(inbox, self.manifest("settled"), now=200.0, pending_events=[ev])
        self.assertEqual(p2, [])

    def test_settled_policy_ignores_non_settled_events(self):
        inbox = self.inbox()
        p = fn.plan_tier2_wakes(inbox, self.manifest("settled"), now=100.0,
                                pending_events=[self.ev(kind="report_missing")])
        self.assertEqual(p, [])

    def test_format_contains_readonly_warning(self):
        manifest = self.manifest()
        att = {"worker": "w1", "round": 2, "kind": "report_missing", "detail": "d"}
        text = fn.format_tier2_detail(manifest, att)
        self.assertIn(fn.TIER2_MESSAGE, text)
        self.assertIn("系统只读告警", text)
        self.assertIn("不要自动 resend/verify/apply/commit/stop/clean", text)


class Tier2SendTests(unittest.TestCase):
    def test_timeout_floor_75_and_ack_parsing(self):
        captured = {}

        def runner(cmd, **kw):
            captured["cmd"] = cmd
            captured["kw"] = kw
            return subprocess.CompletedProcess(cmd, 0, stdout='{"status":"idle","turn":2,"started":true,"wait":false}', stderr="")

        res = fn.send_tier2_via_hc(
            {"run_id": "r", "parent_terminal": "t1"},
            {"worker": "w1", "round": 1, "kind": "blocked", "detail": "x"},
            hc_bin="hc", timeout=10, runner=runner,
        )
        self.assertEqual(res["status"], "sent_ack")
        self.assertGreaterEqual(captured["kw"]["timeout"], 75)
        self.assertIn("hc", captured["cmd"])

    def test_timeout_is_unknown_not_retryable(self):
        def runner(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

        res = fn.send_tier2_via_hc(
            {"run_id": "r", "parent_terminal": "t1"},
            {"kind": "blocked", "detail": "x"}, hc_bin="hc", runner=runner,
        )
        self.assertEqual(res["status"], "sent_unknown")
        self.assertTrue(res["unknown"])

    def test_status_mismatch_fails(self):
        def runner(cmd, **kw):
            return subprocess.CompletedProcess(cmd, 10, stdout="", stderr='{"kind":"status_mismatch"}')

        res = fn.send_tier2_via_hc(
            {"run_id": "r", "parent_terminal": "t1"},
            {"kind": "blocked", "detail": "x"}, hc_bin="hc", runner=runner,
        )
        self.assertEqual(res["status"], "dispatch_failed")
        self.assertEqual(res["returncode"], 10)

    def test_explicit_terminal_is_strict_and_never_falls_back_to_parent(self):
        captured = []

        def runner(cmd, **kw):
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"status":"idle","turn":2}', stderr="")

        res = fn.send_tier2_via_hc(
            {"run_id": "r", "parent_terminal": "parent-t"},
            {"kind": "blocked", "detail": "x"}, hc_bin="hc", runner=runner,
            terminal="controller-t",
        )
        self.assertEqual(res["status"], "sent_ack")
        self.assertEqual(captured[-1][3], "controller-t")
        # empty explicit terminal is an error, not a fallback to parent
        res = fn.send_tier2_via_hc(
            {"run_id": "r", "parent_terminal": "parent-t"},
            {"kind": "blocked", "detail": "x"}, hc_bin="hc", runner=runner,
            terminal="",
        )
        self.assertEqual(res["status"], "dispatch_failed")
        self.assertEqual(res.get("error"), "missing_terminal")
        self.assertEqual(len(captured), 1)


class ValidateCoordinatorTests(unittest.TestCase):
    def test_requires_live_lease_and_agent(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-test")
            paths.run_dir.mkdir(parents=True)
            manifest = {"run_id": "fl-test", "owned_coordinator": False, "parent_terminal": "t1"}
            info = {
                "state": "live", "address": "t1", "name": "main",
                "foreground": {"argv": ["claude"]}, "status": {"app": "claude"},
            }
            # missing lease
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "missing_controller_lease")
            fs.write_controller(paths, coordinator_terminal="t1")
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info)
            self.assertTrue(res["ok"], res)
            # owned coordinator never allowed
            bad = dict(manifest, owned_coordinator=True)
            res = fn.validate_coordinator_for_tier2(paths, bad, lambda addr: info)
            self.assertFalse(res["ok"])
            # wrapper shell fails
            wrapper = dict(info, foreground={"argv": ["zsh"]})
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: wrapper)
            self.assertFalse(res["ok"])
            # expired lease fails
            ctl = fs.read_controller(paths)
            ctl["lease"]["expires_epoch"] = 0.0
            ctl["lease"]["expires_at"] = "2000-01-01T00:00:00Z"
            fs.atomic_write_json(paths.controller, ctl, create_parent=False)
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info, now=10**9)
            self.assertFalse(res["ok"])
            self.assertIn("lease", res["reason"])

    def _agent_info(self, terminal="t1", **overrides):
        info = {
            "state": "live", "address": terminal, "name": "main",
            "foreground": {"argv": ["claude"], "pid": 55, "cwd": "/w"},
            "status": {"app": "claude", "state": "idle"},
        }
        info.update(overrides)
        return info

    def test_rejects_non_attached_state_adopted_terminal_and_session_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-test")
            paths.run_dir.mkdir(parents=True)
            manifest = {"run_id": "fl-test", "owned_coordinator": False, "parent_terminal": "t1"}
            info = self._agent_info("t1")
            fp = fs.coordinator_session_fingerprint(info)
            fs.write_controller(paths, coordinator_terminal="t1", session_id=fp)
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["terminal"], "t1")
            self.assertEqual(res["session_fingerprint"], fp)
            self.assertEqual(res["controller_state"], "attached")
            # non-attached state suppresses Tier-2
            for state in ("coordinator_agent_session_ended", "coordinator_lost"):
                fs.write_controller(paths, coordinator_terminal="t1", session_id=fp, state=state)
                res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info)
                self.assertFalse(res["ok"], state)
                self.assertEqual(res["reason"], f"controller_state:{state}")
                self.assertEqual(res["controller_state"], state)
            # wrapped shell (same terminal, agent exited) fails identity
            fs.write_controller(paths, coordinator_terminal="t1", session_id=fp)
            shell = self._agent_info("t1", foreground={"argv": ["/bin/zsh"], "pid": 56, "cwd": "/w"})
            shell.pop("status", None)
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: shell)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "wrapper_shell_not_agent")
            # changed session fingerprint fails even though terminal still looks like an agent
            changed = self._agent_info("t1", foreground={"argv": ["claude"], "pid": 99, "cwd": "/w"})
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: changed)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "coordinator_session_mismatch")
            # adopted controller: terminal differs from parent and adopted_from is set
            fs.write_controller(paths, coordinator_terminal="t2", session_id=fp)
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "controller_terminal_mismatch")
            fs.write_controller(paths, coordinator_terminal="t2", session_id=fp,
                                adopted_from="t1", adopted_at="2026-01-01T00:00:00Z")
            info_t2 = self._agent_info("t2")
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info_t2)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "coordinator_session_mismatch")
            fp2 = fs.coordinator_session_fingerprint(info_t2)
            fs.write_controller(paths, coordinator_terminal="t2", session_id=fp2,
                                adopted_from="t1", adopted_at="2026-01-01T00:00:00Z")
            res = fn.validate_coordinator_for_tier2(paths, manifest, lambda addr: info_t2)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["terminal"], "t2")

    def test_plan_tier2_suppressed_when_coordinator_unattached(self):
        os.environ["BATON_TEST"] = "1"
        os.environ["BATON_FLEET_TIER2_COALESCE_SECONDS"] = "0"
        os.environ["BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS"] = "0"
        try:
            manifest = {"run_id": "fl-run", "notify_policy": "attention", "parent_terminal": "t1"}
            inbox = {"episodes": [], "attempts": [], "episode_index": {},
                     "settled_wake_sent": False}
            # seed an open wake-requested episode as if planned just before loss
            fn.record_episode(inbox, run_id="fl-run", worker="w1", round_num=1,
                              kind="blocked", detail="old", tier=2, wake=True, now=99.0)
            evs = [
                {"kind": "report_missing", "worker": "w1", "round": 1, "delivery_id": "d1",
                 "wake": True, "detail": "x"},
                {"kind": "coordinator_lost", "worker": None, "round": None, "wake": False,
                 "detail": "lost"},
            ]
            planned = fn.plan_tier2_wakes(inbox, manifest, now=100.0,
                                          pending_events=evs, coordinator_unattached=True)
            self.assertEqual(planned, [])
            self.assertEqual(inbox.get("attempts"), [])
            old = [e for e in inbox["episodes"] if e.get("kind") == "blocked"][0]
            self.assertEqual(old.get("wake_suppressed"), "coordinator_unattached")
            new = [e for e in inbox["episodes"] if e.get("kind") == "report_missing"][0]
            self.assertEqual(new.get("tier"), 1)
            self.assertFalse(new.get("wake_requested"))
            lost = [e for e in inbox["episodes"] if e.get("kind") == "coordinator_lost"][0]
            self.assertEqual(lost.get("tier"), 1)
            # a settled wake is recorded as Tier-1 and never woken
            m2 = {"run_id": "fl-run", "notify_policy": "settled", "parent_terminal": "t1"}
            inbox2 = {"episodes": [], "attempts": [], "episode_index": {},
                      "settled_wake_sent": False}
            p2 = fn.plan_tier2_wakes(
                inbox2, m2, now=100.0,
                pending_events=[{"kind": "run_settled", "worker": None, "round": None,
                                 "wake": True, "detail": "done"}],
                coordinator_unattached=True,
            )
            self.assertEqual(p2, [])
            self.assertEqual(inbox2.get("settled_wake_suppressed"), "coordinator_unattached")
            self.assertFalse(inbox2.get("settled_wake_episode"))
            ep = inbox2["episodes"][0]
            self.assertEqual((ep.get("kind"), ep.get("tier")), ("run_settled", 1))
            self.assertEqual(ep.get("wake_suppressed"), "coordinator_unattached")
            # subsequent settlement planning does not wake after adopt
            inbox2.pop("settled_wake_suppressed")
            # without the suppression flag, coordinator_unattached still downgrades
            p3 = fn.plan_tier2_wakes(
                inbox2, m2, now=101.0,
                pending_events=[{"kind": "run_settled", "wake": True, "detail": "done"}],
                coordinator_unattached=False,
            )
            self.assertEqual(len(p3), 1)
        finally:
            os.environ.pop("BATON_FLEET_TIER2_COALESCE_SECONDS", None)
            os.environ.pop("BATON_FLEET_TIER2_MIN_INTERVAL_SECONDS", None)


if __name__ == "__main__":
    unittest.main()

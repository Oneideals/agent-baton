"""Unit tests for fleet state helpers, queue operations, settlement, control and lease."""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet_state as fs  # noqa: E402


class ProtocolAndCapabilityTests(unittest.TestCase):
    def test_v2_requires_explicit_gate(self):
        self.assertFalse(fs.is_protocol_v2({}))
        m = {"fleet_schema": 2, "round_protocol": "warm-round-v1"}
        self.assertTrue(fs.is_protocol_v2(m))
        self.assertFalse(fs.legacy_manifest(m))
        # Presence of new fields alone is never v2.
        self.assertFalse(fs.is_protocol_v2({"fleet_schema": 1, "notify_policy": "attention"}))
        self.assertTrue(fs.is_protocol_v2(dict(m)))

    def test_capability_matrix_known_and_unknown_adapters(self):
        for agent in ("claude", "codex", "agy", "grok", "omp"):
            cap = fs.capabilities_for(agent)
            self.assertTrue(cap["reported_status"], agent)
            self.assertEqual(cap["auto_ack"], "on", agent)
        for agent in ("pi", "opencode", "alma", "openbot", "brand-new-cli"):
            cap = fs.capabilities_for(agent)
            self.assertFalse(cap["reported_status"], agent)
            self.assertEqual(cap["auto_ack"], "off", agent)
            self.assertFalse(cap["auto_ack_capable"], agent)
        cap = fs.capabilities_for("claude", report_writable=False)
        self.assertEqual(cap["auto_ack"], "off")
        self.assertTrue(cap["reported_status"])
        cap = fs.capabilities_for("pi", observed_reported=True)
        self.assertEqual(cap["auto_ack"], "on")

    def test_supervision_eligibility_matrix(self):
        base = {"backend": "hc"}
        res = fs.resolve_supervision_eligibility(base)
        self.assertTrue(res["eligible"])
        self.assertEqual(res["mode"], "candidate")
        for backend in ("tmux", "pty"):
            res = fs.resolve_supervision_eligibility({"backend": backend})
            self.assertTrue(res["eligible"])
            self.assertEqual((res["mode"], res["reason"]), ("candidate", "local_poll_backend"))
            self.assertEqual(res.get("observation_mode"), "poll")
            self.assertFalse(res["capabilities"]["auto_ack"])
            self.assertFalse(res["capabilities"]["auto_ack_capable"])
            self.assertTrue(res["capabilities"]["reported_status"])
        res = fs.resolve_supervision_eligibility({"backend": "tmux", "machine": "other-host"})
        self.assertEqual(res["reason"], "remote_machine")
        self.assertFalse(res["eligible"])
        res = fs.resolve_supervision_eligibility({"backend": "pty", "owned_coordinator": True})
        self.assertEqual(res["reason"], "owned_coordinator")
        self.assertFalse(res["eligible"])
        res = fs.resolve_supervision_eligibility({"backend": "hc", "machine": "other-host"})
        self.assertTrue(res["eligible"])
        self.assertEqual((res["mode"], res["reason"]), ("candidate", "remote_hc_coordinator"))
        self.assertFalse(res["capabilities"]["report_writable"])
        self.assertTrue(res["capabilities"]["report_remote_unreachable"])
        self.assertFalse(res["capabilities"]["transcript_final"])
        self.assertEqual(res["capabilities"]["screen_final"], "explicit")
        self.assertFalse(res["capabilities"]["auto_ack"])
        self.assertFalse(res["capabilities"]["auto_ack_capable"])
        res = fs.resolve_supervision_eligibility({"backend": "hc", "owned_coordinator": True})
        self.assertEqual(res["reason"], "owned_coordinator")

    def test_make_supervision_modes(self):
        s = fs.make_supervision("stewarded", "verified")
        self.assertFalse(s["degraded"])
        self.assertTrue(s["capabilities"]["auto_ack"])
        s = fs.make_supervision("degraded", "handshake_failed", degraded_reason="handshake_timeout")
        self.assertTrue(s["degraded"])
        self.assertEqual(s["degraded_reason"], "handshake_timeout")
        s = fs.make_supervision("unsupported", "backend_tmux", capabilities=fs.event_capabilities(False, False))
        self.assertFalse(s["degraded"])
        self.assertFalse(s["capabilities"]["events"])
        poll = fs.poll_capabilities("tmux")
        self.assertEqual(poll["observation_mode"], "poll")
        self.assertTrue(poll["reported_status"])
        self.assertTrue(poll["prompt_ready"])
        self.assertFalse(poll["auto_ack"])
        self.assertFalse(poll["auto_ack_capable"])
        self.assertEqual(fs.observation_mode_of({"backend": "tmux"}), "poll")
        self.assertTrue(fs.is_poll_control({"backend": "pty"}))
        self.assertTrue(fs.is_poll_manifest({"backend": "tmux", "supervision": {"mode": "stewarded", "reason": "local_poll_backend", "observation_mode": "poll"}}))
        self.assertFalse(fs.is_poll_manifest({"backend": "tmux", "machine": "other"}))


class ValidationTests(unittest.TestCase):
    def test_close_grace_validation(self):
        self.assertEqual(fs.validate_close_grace_seconds("3"), 3)
        self.assertEqual(fs.validate_close_grace_seconds(15), 15)
        for bad in (2, 16, "x", None):
            with self.assertRaises(ValueError):
                fs.validate_close_grace_seconds(bad)
        self.assertEqual(fs.default_close_grace(), {"enabled": True, "seconds": 8})
        self.assertEqual(fs.default_close_grace(False), {"enabled": False, "seconds": 0})

    def test_policy_validation(self):
        self.assertEqual(fs.validate_notify_policy(None), "attention")
        for v in ("attention", "none", "settled"):
            self.assertEqual(fs.validate_notify_policy(v), v)
        with self.assertRaises(ValueError):
            fs.validate_notify_policy("always")
        self.assertEqual(fs.validate_token_policy(None), "preferred")
        for v in ("preferred", "strict", "off"):
            self.assertEqual(fs.validate_token_policy(v), v)
        with self.assertRaises(ValueError):
            fs.validate_token_policy("warn")
        self.assertEqual(fs.validate_final_evidence(None), "auto")
        for v in ("auto", "screen", "strict"):
            self.assertEqual(fs.validate_final_evidence(v), v)
        with self.assertRaises(ValueError):
            fs.validate_final_evidence("transcript")

    def test_id_formats(self):
        qid = fs.new_queue_id()
        self.assertTrue(qid.startswith("q-"))
        self.assertEqual(len(qid), 18)
        did = fs.new_delivery_id()
        self.assertEqual(len(did), 24)
        int(did, 16)
        self.assertTrue(fs.new_lease_id().startswith("lease-"))


class QueueTests(unittest.TestCase):
    def test_fifo_and_epoch_increment(self):
        q = {}
        a = fs.enqueue_item(q, "w1", "first")
        b = fs.enqueue_item(q, "w1", "second", followup=True)
        self.assertEqual(q["workers"]["w1"]["epoch"], 2)
        self.assertEqual(fs.queue_pending_count(q, "w1"), 2)
        popped = fs.pop_queue_item(q, "w1")
        self.assertEqual(popped["queue_id"], a["queue_id"])
        self.assertEqual(fs.pop_queue_item(q, "w1")["queue_id"], b["queue_id"])
        self.assertIsNone(fs.pop_queue_item(q, "w1"))
        # workers isolated
        fs.enqueue_item(q, "w2", "other")
        self.assertEqual(fs.queue_pending_count(q, "w2"), 1)
        self.assertEqual(fs.queue_pending_count(q), 1)

    def test_cancel_and_clear(self):
        q = {}
        a = fs.enqueue_item(q, "w1", "a")
        b = fs.enqueue_item(q, "w1", "b")
        c = fs.enqueue_item(q, "w1", "c")
        cancelled = fs.cancel_queue_item(q, "w1", b["queue_id"])
        self.assertEqual(cancelled["queue_id"], b["queue_id"])
        self.assertIsNone(fs.cancel_queue_item(q, "w1", "nope"))
        remaining = [it["queue_id"] for it in q["workers"]["w1"]["items"]]
        self.assertEqual(remaining, [a["queue_id"], c["queue_id"]])
        cleared = fs.clear_queue(q, "w1")
        self.assertEqual([it["queue_id"] for it in cleared], [a["queue_id"], c["queue_id"]])
        self.assertEqual(fs.queue_pending_count(q, "w1"), 0)
        self.assertEqual(fs.clear_queue(q, "missing"), [])

    def test_session_closed_marks_pending_items(self):
        q = {}
        fs.enqueue_item(q, "w1", "a")
        fs.enqueue_item(q, "w1", "b")
        closed = fs.mark_queue_items_session_closed(q, "w1")
        self.assertEqual(len(closed), 2)
        self.assertTrue(all(it["state"] == "session_closed" and it.get("closed_at") for it in closed))
        self.assertEqual(q["workers"]["w1"]["items"], [])

    def test_pause_state(self):
        q = {}
        fs.enqueue_item(q, "w1", "a")
        self.assertIsNone(fs.queue_is_paused(q, "w1"))
        self.assertTrue(fs.set_queue_paused(q, "w1", "paused_verify", "lease expired"))
        self.assertEqual(fs.queue_is_paused(q, "w1"), "paused_verify")
        self.assertEqual(q["workers"]["w1"]["paused_detail"], "lease expired")
        self.assertFalse(fs.set_queue_paused(q, "w1", "paused_verify"))
        self.assertTrue(fs.set_queue_paused(q, "w1", None))
        self.assertIsNone(q["workers"]["w1"]["paused_reason"])
        self.assertNotIn("paused_detail", q["workers"]["w1"])
        self.assertFalse(fs.set_queue_paused(q, "missing", "x"))


class RoundAndSettlementTests(unittest.TestCase):
    def _round(self, worker, num, state="settled", outcome="settled", grade="report", did=None):
        r = fs.new_round_doc(
            run_id="fl-1", worker=worker, round_num=num, delivery_id=did or f"d{num}" + "0" * 22,
            prompt_sha256="p", baseline={}, report_path="r.md", report_writable=True,
            binding="report_token", token_policy="preferred", final_evidence="auto",
            round_state=state,
        )
        r["outcome"] = outcome
        r["evidence_grade"] = grade
        return r

    def test_new_round_doc_schema(self):
        r = self._round("w1", 1)
        self.assertEqual(r["schema"], fs.SIDECAR_SCHEMA)
        self.assertEqual(r["state"], "settled")
        self.assertEqual(r["binding"], "report_token")
        self.assertEqual(r["evidence_grade"], "report")
        self.assertFalse(r["auto_acked"])
        self.assertEqual(r["quiet"], {"samples": []})
        self.assertEqual(r["report"]["path"], "r.md")
        self.assertTrue(r["report_writable"])
        self.assertFalse(r["report_absent"])

    def test_terminal_state_helper(self):
        for st in ("settled", "settled_on_close", "needs_confirmation", "failed",
                   "session_closed", "cancelled", "attention", "unconfirmed"):
            self.assertTrue(fs.is_terminal_round({"state": st}), st)
        for st in ("reserved", "delivered", "running", "pending_delivery",
                   "delivery_unknown", "close_candidate"):
            self.assertFalse(fs.is_terminal_round({"state": st}), st)
        self.assertFalse(fs.is_terminal_round(None))

    def test_settlement_all_settled_requires_terminal_and_empty_queue(self):
        manifest = {"run_id": "fl-1", "workers": [
            {"name": "w1"}, {"name": "w2"},
        ]}
        rounds = [self._round("w1", 1), self._round("w2", 1, state="attention", outcome="report_missing", grade="none")]
        queue = {}
        s = fs.rebuild_settlement(manifest, rounds, queue)
        self.assertTrue(s["all_settled"])
        self.assertEqual(s["workers"]["w1"]["settled_round"], 1)
        self.assertEqual(s["workers"]["w2"]["attention_rounds"], [1])
        # queue pending blocks all_settled
        fs.enqueue_item(queue, "w2", "next")
        s = fs.rebuild_settlement(manifest, rounds, queue)
        self.assertFalse(s["all_settled"])
        self.assertEqual(s["workers"]["w2"]["pending_queue"], 1)
        # active unsettled round blocks all_settled
        queue2 = {}
        rounds2 = [self._round("w1", 1), self._round("w2", 1, state="running")]
        s = fs.rebuild_settlement(manifest, rounds2, queue2)
        self.assertFalse(s["all_settled"])
        self.assertEqual(s["workers"]["w2"]["active_round"], 1)
        self.assertEqual(s["workers"]["w2"]["active_state"], "running")
        # stopped worker counts as settled
        manifest_stopped = {"run_id": "fl-1", "workers": [{"name": "w1", "status": "stopped"}]}
        s = fs.rebuild_settlement(manifest_stopped, [self._round("w1", 1, state="running")], {})
        self.assertTrue(s["all_settled"])
        self.assertTrue(s["workers"]["w1"]["all_settled"])

    def test_settlement_ignores_nonterminal_for_settled_round(self):
        manifest = {"run_id": "fl-1", "workers": [{"name": "w1"}]}
        rounds = [self._round("w1", 1), self._round("w1", 2, state="attention", outcome="report_stale", grade="none")]
        s = fs.rebuild_settlement(manifest, rounds, {})
        self.assertEqual(s["workers"]["w1"]["settled_round"], 1)
        self.assertEqual(s["workers"]["w1"]["latest_round"], 2)
        self.assertEqual(s["workers"]["w1"]["attention_rounds"], [2])
        self.assertEqual(s["workers"]["w1"]["last_outcome"], "report_stale")

    def test_settlement_outlive_paused_queue_exemption(self):
        base = {"run_id": "fl-1", "workers": [{"name": "w1"}],
                "warm_lifetime": "outlive_parent"}
        rounds = [self._round("w1", 1)]
        queue = {}
        fs.enqueue_item(queue, "w1", "follow up after coordinator loss")
        fs.set_queue_paused(queue, "w1", "paused_coordinator_lost")
        s = fs.rebuild_settlement(base, rounds, queue)
        self.assertTrue(s["all_settled"])
        self.assertTrue(s["workers"]["w1"]["all_settled"])
        # raw pending count is still reported for visibility
        self.assertEqual(s["workers"]["w1"]["pending_queue"], 1)
        # default follow_coordinator runs keep the strict pending block
        strict = fs.rebuild_settlement({"run_id": "fl-1", "workers": [{"name": "w1"}]},
                                       rounds, queue)
        self.assertFalse(strict["all_settled"])
        # paused for a different reason still blocks
        q2 = {}
        fs.enqueue_item(q2, "w1", "other pause")
        fs.set_queue_paused(q2, "w1", "paused_other")
        s2 = fs.rebuild_settlement(base, rounds, q2)
        self.assertFalse(s2["all_settled"])
        # active round still blocks even with the exemption
        q3 = {}
        fs.enqueue_item(q3, "w1", "paused")
        fs.set_queue_paused(q3, "w1", "paused_coordinator_lost")
        s3 = fs.rebuild_settlement(base, [self._round("w1", 1, state="running")], q3)
        self.assertFalse(s3["all_settled"])
        self.assertEqual(s3["workers"]["w1"]["active_round"], 1)


class RunPathsAndControllerTests(unittest.TestCase):
    def test_paths_outside_run_dir(self):
        paths = fs.RunPaths(pathlib.Path("/tmp/fleets"), "fl-x")
        self.assertEqual(paths.run_dir, pathlib.Path("/tmp/fleets/fl-x"))
        self.assertEqual(paths.controller, pathlib.Path("/tmp/fleets/.fl-x.controller.json"))
        self.assertEqual(paths.steward_lock, pathlib.Path("/tmp/fleets/.fl-x.steward.lock"))
        self.assertTrue(str(paths.round_file("w 1", 2, "abc")).endswith("w_1.r2.abc.json"))

    def test_controller_write_read_refresh_and_lease(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td), "fl-x")
            self.assertIsNone(fs.read_controller(paths))
            self.assertFalse(fs.controller_lease_fresh(None))
            doc = fs.write_controller(paths, coordinator_terminal="t1", session_id="s1", ttl_seconds=10)
            loaded = fs.read_controller(paths)
            self.assertEqual(loaded["coordinator_terminal"], "t1")
            self.assertEqual(loaded["lease"]["id"], doc["lease"]["id"])
            self.assertTrue(fs.controller_lease_fresh(loaded))
            self.assertFalse(fs.controller_lease_fresh(loaded, now=doc["lease"]["expires_epoch"] + 1))
            # different terminal cannot refresh the lease
            other = fs.refresh_controller_lease(paths, terminal="t2")
            self.assertEqual(other["coordinator_terminal"], "t1")
            before = fs.read_controller(paths)["lease"]["expires_epoch"]
            refreshed = fs.refresh_controller_lease(paths, terminal="t1", ttl_seconds=100)
            self.assertEqual(refreshed["lease"]["id"], doc["lease"]["id"])
            self.assertGreater(refreshed["lease"]["expires_epoch"], before)
            # corrupt lease -> not fresh
            self.assertFalse(fs.controller_lease_fresh({"lease": {}}))
            self.assertFalse(fs.controller_lease_fresh({"lease": {"expires_at": "not-a-date"}}))

    def test_controller_state_and_adopt_history_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td), "fl-a")
            self.assertEqual(fs.controller_state(None), "")
            self.assertEqual(fs.controller_state({"coordinator_terminal": "t1"}), "attached")
            history = [{"adopted_at": "2026-01-01T00:00:00Z", "adopted_from": "t1",
                        "force": False, "previous_state": "coordinator_lost"}]
            doc = fs.write_controller(
                paths, coordinator_terminal="t2", session_id="s2",
                adopted_from="t1", state="attached",
                adopted_at="2026-01-01T00:00:00Z", adopt_history=history,
            )
            loaded = fs.read_controller(paths)
            self.assertEqual(loaded["state"], "attached")
            self.assertEqual(loaded["adopted_from"], "t1")
            self.assertEqual(loaded["adopted_at"], "2026-01-01T00:00:00Z")
            self.assertEqual(loaded["adopt_history"], history)
            self.assertEqual(fs.controller_state(loaded), "attached")
            self.assertEqual(doc["lease"]["id"], loaded["lease"]["id"])
            # non-attached controller state round-trips
            lost = fs.write_controller(paths, coordinator_terminal="t2",
                                       session_id="s2", state="coordinator_lost")
            self.assertEqual(fs.controller_state(fs.read_controller(paths)), "coordinator_lost")
            self.assertNotIn("adopt_history", lost)
            ended = fs.write_controller(paths, coordinator_terminal="t2",
                                        session_id="s2", state="coordinator_agent_session_ended")
            self.assertEqual(fs.controller_state(fs.read_controller(paths)),
                             "coordinator_agent_session_ended")

    def test_coordinator_session_fingerprint_stability_and_change(self):
        base = {
            "address": "t1", "state": "live", "name": "main",
            "foreground": {"argv": ["claude", "--flag"], "pid": 123, "cwd": "/w"},
            "status": {"app": "claude", "state": "working", "turn": 4},
            "last_activity": "2026-01-01T00:00:00Z",
        }
        fp = fs.coordinator_session_fingerprint(base)
        self.assertTrue(fp.startswith("sess-"))
        self.assertEqual(len(fp), 5 + 16)
        # volatile fields are ignored
        changed_volatile = dict(base, status={"app": "claude", "state": "idle", "turn": 5},
                                last_activity="2026-02-02T00:00:00Z", labels={"x": "y"})
        self.assertEqual(fs.coordinator_session_fingerprint(changed_volatile), fp)
        # pid / argv / cwd / terminal changes produce a different fingerprint
        for key, val in (
            ("pid", 124),
            ("argv", ["claude", "--other"]),
            ("cwd", "/elsewhere"),
        ):
            fg = dict(base["foreground"], **{key: val})
            self.assertNotEqual(fs.coordinator_session_fingerprint(dict(base, foreground=fg)), fp)
        self.assertNotEqual(fs.coordinator_session_fingerprint(dict(base, address="t2")), fp)
        # wrapper shell fallback differs from agent session
        shell = dict(base, foreground={"argv": ["/bin/zsh"], "pid": 123, "cwd": "/w"})
        self.assertNotEqual(fs.coordinator_session_fingerprint(shell), fp)
        # top-level argv fallback when no foreground dict
        argv_doc = {"address": "t1", "argv": ["/opt/bin/codex"]}
        argv_fp = fs.coordinator_session_fingerprint(argv_doc)
        self.assertTrue(argv_fp.startswith("sess-"))
        self.assertNotEqual(fs.coordinator_session_fingerprint({"address": "t1", "argv": ["/bin/bash"]}),
                            argv_fp)
        self.assertEqual(fs.coordinator_session_fingerprint(None), "")
        self.assertEqual(fs.coordinator_session_fingerprint("bad"), "")

    def test_control_lifecycle_and_epoch_guard(self):
        with tempfile.TemporaryDirectory() as td:
            paths = fs.RunPaths(pathlib.Path(td), "fl-x")
            self.assertEqual(fs.control_state(paths), "open")  # sidecar-less fallback
            ctl = fs.create_provisional_control(paths, owner_pid=1, owner_lstart=None,
                                                boot_id=None, workers=["w1"], epoch=7)
            self.assertEqual(ctl["state"], "provisional")
            self.assertEqual(fs.control_state(paths), "provisional")
            opened = fs.transition_control(paths, expected_epoch=7, state="open")
            self.assertEqual(opened["state"], "open")
            with self.assertRaises(fs.SidecarClosedError):
                fs.transition_control(paths, expected_epoch=8, state="closing")
            with self.assertRaises(ValueError):
                fs.transition_control(paths, expected_epoch=7, state="bogus")
            closed = fs.transition_control(paths, expected_epoch=7, state="closed")
            self.assertEqual(closed["state"], "closed")
            fs.write_tombstone(paths, reason="cleaned", epoch=7, worker_terminals=["t1"])
            self.assertTrue(fs.is_tombstoned(paths))
            fs.clear_stale_control_files(paths)
            self.assertFalse(fs.is_tombstoned(paths))
            self.assertIsNone(fs.read_control(paths))


class SidecarStoreCommitTests(unittest.TestCase):
    def _setup(self, td):
        paths = fs.RunPaths(pathlib.Path(td), "fl-c")
        paths.run_dir.mkdir(parents=True)
        paths.rounds_dir.mkdir()
        paths.manifest.write_text(json.dumps({"run_id": "fl-c", "workers": [{"name": "w1"}]}), "utf-8")
        fs.create_provisional_control(paths, owner_pid=1, owner_lstart=None, boot_id=None, workers=["w1"], epoch=3)
        return paths, fs.SidecarStore(paths)

    def test_commit_order_and_epoch_and_closed_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            paths, store = self._setup(td)
            rnd = {"schema": 1, "run_id": "fl-c", "worker": "w1", "round": 1, "delivery_id": "d1", "state": "delivered"}
            state = {"revision": 0, "workers": {"w1": {"round": 1}}}
            store.commit_locked(None, state=state, audit_events=[{"event": "test"}], expected_epoch=3)
            loaded = store.load_state()
            self.assertEqual(loaded["revision"], 1)
            self.assertIn('"event": "test"', paths.audit.read_text("utf-8"))
            store.commit_locked(None, rounds=[rnd], expected_epoch=3)
            self.assertEqual(store.list_rounds("w1")[0]["delivery_id"], "d1")
            with self.assertRaises(fs.SidecarClosedError):
                store.commit_locked(None, state=state, expected_epoch=4)
            fs.transition_control(paths, expected_epoch=3, state="closing")
            with self.assertRaises(fs.SidecarClosedError):
                store.commit_locked(None, state=state)
            # open + tombstoned also refuses
            fs.transition_control(paths, expected_epoch=3, state="open")
            fs.write_tombstone(paths, reason="cleaned", epoch=3)
            with self.assertRaises(fs.SidecarClosedError):
                store.commit_locked(None, state=state)

    def test_manifest_missing_refusal_and_active_round_helpers(self):
        with tempfile.TemporaryDirectory() as td:
            paths, store = self._setup(td)
            paths.manifest.unlink()
            with self.assertRaises(fs.SidecarClosedError):
                store.commit_locked({"x": 1})
            paths.manifest.write_text(json.dumps({"run_id": "fl-c", "workers": [{"name": "w1"}]}), "utf-8")
            # active_round_for returns newest nonterminal, else fallback
            for rnd in (
                {"worker": "w1", "round": 1, "delivery_id": "d1", "state": "settled"},
                {"worker": "w1", "round": 2, "delivery_id": "d2", "state": "running"},
            ):
                store.commit_locked(None, rounds=[rnd])
            active = store.active_round_for("w1")
            self.assertEqual(active["round"], 2)
            latest = store.latest_settled_round("w1")
            self.assertEqual(latest["round"], 1)
            merged = store.merged_workers({"workers": [{"name": "w1", "agent": "claude"}]})
            self.assertEqual(merged[0]["active_round"]["round"], 2)
            self.assertEqual(merged[0]["last_settled_round"]["round"], 1)
            self.assertEqual(merged[0]["queue"]["pending"], 0)


if __name__ == "__main__":
    unittest.main()

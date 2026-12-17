"""Unit tests for evidence reading, stability trackers, transcript lookup, and archives."""
from __future__ import annotations

import hashlib
import importlib
import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet_evidence as fe  # noqa: E402
import baton_fleet_state as fs  # noqa: E402


def sample(path: pathlib.Path, text: str, ts: float, *, rewrite: bool = True):
    if rewrite:
        path.write_text(text, encoding="utf-8")
    s = fe.sample_report(path)
    s["ts"] = ts
    return s


class ReportReadTests(unittest.TestCase):
    def test_read_report_detects_missing_empty_and_content(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "report.md"
            missing = fe.read_report(p)
            self.assertFalse(missing["exists"])
            self.assertFalse(missing["non_empty"])
            p.write_text("", encoding="utf-8")
            empty = fe.read_report(p)
            self.assertTrue(empty["exists"])
            self.assertFalse(empty["non_empty"])
            p.write_text("hello 世界\n", encoding="utf-8")
            full = fe.read_report(p)
            self.assertTrue(full["exists"])
            self.assertTrue(full["non_empty"])
            self.assertEqual(full["sha256"], hashlib.sha256(p.read_bytes()).hexdigest())
            self.assertEqual(full["text"], "hello 世界\n")

    def test_sample_report_complete_fields(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "report.md"
            s = sample(p, "abc", 10.0)
            self.assertTrue(s["exists"])
            self.assertEqual(s["size"], 3)
            self.assertIsNotNone(s["mtime_ns"])
            self.assertEqual(len(s["sha256"]), 64)


class QuietTrackerTests(unittest.TestCase):
    def test_two_identical_complete_samples_become_stable(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "r.md"
            t = fe.update_quiet_tracker(None, fe.sample_report(p) | {"exists": False}, now=0.0)
            self.assertFalse(t["stable"])
            t = fe.update_quiet_tracker(t, sample(p, "content", 1.0), now=1.0, quiet_seconds=2.0)
            self.assertFalse(t["stable"])
            t = fe.update_quiet_tracker(t, sample(p, "content", 3.0, rewrite=False), now=3.0, quiet_seconds=2.0)
            self.assertTrue(t["stable"])
            self.assertGreaterEqual(t["stable_seconds"], 2.0)

    def test_fast_poll_samples_extend_trailing_run_across_window(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "r.md"
            t = None
            # 0.02s poll cadence with a 0.05s quiet window: after 3 identical
            # samples the run spans 0.04s (not yet), after 4 it spans 0.06s.
            for i, now in enumerate((0.0, 0.02, 0.04, 0.06)):
                s = sample(p, "steady", now, rewrite=(i == 0))
                t = fe.update_quiet_tracker(t, s, now=now, quiet_seconds=0.05, max_samples=3)
                if i < 3:
                    self.assertFalse(t["stable"], now)
                else:
                    self.assertTrue(t["stable"], now)
                    self.assertAlmostEqual(t["stable_seconds"], 0.06, places=6)
                    self.assertEqual(t["stable_since"], 0.0)
            # A content change resets the run even if the old sample fell out
            # of the retained window.
            t = fe.update_quiet_tracker(t, sample(p, "changed", 0.08), now=0.08, quiet_seconds=0.05)
            self.assertFalse(t["stable"])
            self.assertEqual(t["stable_seconds"], 0.0)
            t = fe.update_quiet_tracker(t, sample(p, "changed", 0.10, rewrite=False), now=0.10, quiet_seconds=0.05)
            self.assertFalse(t["stable"])
            t = fe.update_quiet_tracker(t, sample(p, "changed", 0.13, rewrite=False), now=0.13, quiet_seconds=0.05)
            self.assertTrue(t["stable"])
            self.assertEqual(t["stable_since"], 0.08)

    def test_changed_or_removed_report_clears_stability(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "r.md"
            t = fe.update_quiet_tracker(None, sample(p, "v1", 1.0), now=1.0)
            t = fe.update_quiet_tracker(t, sample(p, "v1", 3.5, rewrite=False), now=3.5)
            self.assertTrue(t["stable"])
            # Changed content: stable must reset (never reuse older pair).
            t = fe.update_quiet_tracker(t, sample(p, "v2", 4.0), now=4.0)
            self.assertFalse(t["stable"])
            t = fe.update_quiet_tracker(t, sample(p, "v2", 6.5, rewrite=False), now=6.5)
            self.assertTrue(t["stable"])
            p.unlink()
            t = fe.update_quiet_tracker(t, fe.sample_report(p), now=7.0)
            self.assertFalse(t["stable"])
            self.assertEqual(t.get("absent_stable_seconds", 0.0), 0.0)
            t = fe.update_quiet_tracker(t, fe.sample_report(p), now=9.0)
            self.assertGreaterEqual(t.get("absent_stable_seconds", 0.0), 2.0)

    def test_absent_stability_resets_when_file_reappears(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "r.md"
            t = fe.update_quiet_tracker(None, fe.sample_report(p), now=0.0)
            self.assertEqual(t["absent_stable_seconds"], 0.0)
            t = fe.update_quiet_tracker(t, fe.sample_report(p), now=3.0)
            self.assertGreaterEqual(t["absent_stable_seconds"], 2.5)
            t = fe.update_quiet_tracker(t, sample(p, "new", 1.0), now=4.0)
            self.assertEqual(t["absent_stable_seconds"], 0.0)

    def test_abs_stable_seconds_helper(self):
        samples = [
            {"exists": False, "size": None, "sha256": None, "ts": 10.0},
            {"exists": False, "size": None, "sha256": None, "ts": 12.0},
        ]
        self.assertEqual(fe.abs_stable_seconds(samples, now=13.0), 3.0)


class CloseStabilityTests(unittest.TestCase):
    def _s(self, ts, sha="a", size=10, mtime=1, exists=True):
        return {"exists": exists, "size": size, "mtime_ns": mtime, "sha256": sha, "ts": ts}

    def test_requires_two_complete_identical_samples_two_seconds_apart(self):
        res = fe.close_samples_stable([self._s(0.0), self._s(2.0)], quiet_seconds=2.0)
        self.assertTrue(res["stable"])
        res = fe.close_samples_stable([self._s(0.0), self._s(1.9)], quiet_seconds=2.0)
        self.assertFalse(res["stable"])
        res = fe.close_samples_stable([self._s(0.0), self._s(2.0, sha="b")], quiet_seconds=2.0)
        self.assertFalse(res["stable"])
        res = fe.close_samples_stable([self._s(0.0, mtime=None), self._s(2.0)], quiet_seconds=2.0)
        self.assertFalse(res["stable"])
        self.assertEqual(res["complete_samples"], 1)
        res = fe.close_samples_stable([self._s(0.0), self._s(2.0, exists=False)], quiet_seconds=2.0)
        self.assertFalse(res["stable"])

    def test_uses_latest_pair_only(self):
        # Earlier pair stable, latest sample changed => not stable.
        samples = [self._s(0.0), self._s(2.0), self._s(4.0, sha="b")]
        res = fe.close_samples_stable(samples, quiet_seconds=2.0)
        self.assertFalse(res["stable"])

    def test_stable_when_trailing_identical_run_spans_quiet_window(self):
        # Multiple identical samples whose furthest pair spans the window
        # (not just the latest adjacent pair).
        samples = [self._s(0.0), self._s(1.0), self._s(2.0)]
        res = fe.close_samples_stable(samples, quiet_seconds=2.0)
        self.assertTrue(res["stable"])
        self.assertGreaterEqual(res["stable_seconds"], 2.0)


class ScreenEvidenceTests(unittest.TestCase):
    def test_parse_hc_read_result(self):
        r = fe.parse_hc_read_result({"text": "x", "complete": True, "how": "json", "why": None})
        self.assertTrue(r["complete"])
        self.assertFalse(r["blocked"])
        r = fe.parse_hc_read_result({"text": "", "complete": False, "how": "json", "why": "blocked"})
        self.assertTrue(r["blocked"])
        r = fe.parse_hc_read_result({"text": "", "complete": False, "how": "json", "why": "error"})
        self.assertTrue(r["error"])
        r = fe.parse_hc_read_result("not json")
        self.assertTrue(r["error"])

    def test_parse_hc_read_result_preserves_errors_across_double_parse(self):
        # hc_read_json falls back to a synthetic error dict on timeout/non-JSON;
        # _prepare parses that result again.  The explicit error flag must survive.
        fallback = {
            "text": "", "complete": False, "how": "unknown",
            "why": "command_failed", "blocked": False, "error": True,
        }
        once = fe.parse_hc_read_result(fallback)
        twice = fe.parse_hc_read_result(once)
        self.assertTrue(once["error"])
        self.assertTrue(twice["error"])
        self.assertEqual(twice["why"], "command_failed")
        self.assertFalse(twice["blocked"])
        # Error JSON emitted by hc (kind/error only, no why field).
        not_found = fe.parse_hc_read_result({"kind": "not_found", "error": "not_found"})
        self.assertTrue(not_found["error"])
        self.assertEqual(not_found["why"], "not_found")
        self.assertFalse(not_found["blocked"])
        again = fe.parse_hc_read_result(not_found)
        self.assertTrue(again["error"])
        self.assertEqual(again["why"], "not_found")

    def test_screen_final_requires_last_two_identical_complete(self):
        base = {"text": "FINAL\nresult", "complete": True, "blocked": False, "error": False,
                "how": "json", "ts": 1.0}
        res = fe.screen_final_evidence([{**base}], lines=300, quiet_seconds=2.0)
        self.assertFalse(res["valid"])
        res = fe.screen_final_evidence([{**base}, {**base, "ts": 3.1}], lines=300, quiet_seconds=2.0)
        self.assertTrue(res["valid"])
        self.assertEqual(res["lines"], 300)
        self.assertTrue(res["degraded"])
        # Later blocked sample invalidates even if earlier pair was stable.
        blocked = {**base, "ts": 5.0, "complete": False, "blocked": True}
        res = fe.screen_final_evidence([{**base}, {**base, "ts": 3.1}, blocked], quiet_seconds=2.0)
        self.assertFalse(res["valid"])
        changed = {**base, "ts": 3.1, "text": "FINAL\nother"}
        res = fe.screen_final_evidence([{**base}, changed], quiet_seconds=2.0)
        self.assertFalse(res["valid"])

    def test_screen_normalization_clamp_and_read_result_fields(self):
        raw = "\x1b[32mFLEET FINAL RESULT\x1b[0m\r\nsummary\x1b]0;title\x07   \rline"
        norm = fe.normalize_screen_text(raw)
        self.assertEqual(norm, "FLEET FINAL RESULT\nsummary\nline")
        self.assertEqual(fe.clamp_screen_lines(None), fe.DEFAULT_SCREEN_FINAL_LINES)
        self.assertEqual(fe.clamp_screen_lines("bad"), fe.DEFAULT_SCREEN_FINAL_LINES)
        self.assertEqual(fe.clamp_screen_lines(0), 1)
        self.assertEqual(fe.clamp_screen_lines(99999), fe.MAX_SCREEN_FINAL_LINES)
        r = fe.parse_hc_read_result({
            "text": "\x1b[31mresult\x1b[0m\r\n", "complete": True,
            "how": "stitched", "why": None, "truncated": True,
        })
        self.assertTrue(r["complete"])
        self.assertEqual(r["how"], "stitched")
        self.assertEqual(r["text"], "result")
        self.assertTrue(r["non_empty"])
        self.assertTrue(r["truncated"])
        r = fe.parse_hc_read_result({"text": "\x1b[0m \r\n", "complete": True, "how": "screen", "why": None})
        self.assertFalse(r["non_empty"])


class TranscriptFinalTests(unittest.TestCase):
    def _install_fake(self, sessions, transcripts):
        fake = types.ModuleType("baton_transcripts")
        fake.ADAPTERS = {"claude": object()}
        fake.canonical_tool_name = lambda agent: "claude"
        fake.discover_sessions = lambda project_root, tools=None, all_projects=False, limit=30: sessions
        fake.load_transcript = lambda tool, sid, project_root: transcripts.get(sid)
        fake.normalize_timestamp = lambda ts: ts

        def redact(text):
            return text.replace("SECRET", "[redacted]")
        fake.redact_unbounded = redact
        return fake

    def _desc(self, sid, cwd, source="/tmp/s.jsonl"):
        return types.SimpleNamespace(tool="claude", session_id=sid, cwd=str(cwd),
                                     source_path=source, title="t")

    def _transcript(self, sid, turns, source="/tmp/s.jsonl"):
        return types.SimpleNamespace(session_id=sid, source_path=source,
                                     turns=[types.SimpleNamespace(**t) for t in turns])

    def test_unique_current_round_transcript_is_selected_and_redacted(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            turns = [
                {"role": "user", "text": "fl-run-1", "ts": "2026-12-17T00:00:00Z", "is_compaction": False},
                {"role": "assistant", "text": "FINAL SECRET fl-run-1", "ts": "2026-12-17T00:00:05Z",
                 "is_compaction": False},
            ]
            fake = self._install_fake([self._desc("s1", proj)],
                                      {"s1": self._transcript("s1", turns)})
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    run_id="fl-run-1", delivery_baseline_epoch=1000.0,
                )
            self.assertTrue(res["valid"], res)
            self.assertEqual(res["text"], "FINAL [redacted] fl-run-1")
            self.assertTrue(res["redacted"])
            self.assertEqual(res["session_id"], "s1")
            self.assertEqual(res["message_epoch"], fe._turn_epoch("2026-12-17T00:00:05Z"))

    def test_old_transcript_message_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            turns = [
                {"role": "assistant", "text": "fl-run-1 old", "ts": "2026-12-17T00:00:00Z",
                 "is_compaction": False},
            ]
            fake = self._install_fake([self._desc("s1", proj)],
                                      {"s1": self._transcript("s1", turns)})
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    delivery_baseline_epoch=1.0e12,
                )
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "transcript_candidate_not_found")

    def test_ambiguous_sessions_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            turns = [
                {"role": "assistant", "text": "fl-run-1 done", "ts": "2026-12-17T00:00:05Z",
                 "is_compaction": False},
            ]
            sessions = [self._desc("s1", proj, "/tmp/s1.jsonl"), self._desc("s2", proj, "/tmp/s2.jsonl")]
            trs = {"s1": self._transcript("s1", turns, "/tmp/s1.jsonl"),
                   "s2": self._transcript("s2", turns, "/tmp/s2.jsonl")}
            fake = self._install_fake(sessions, trs)
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    delivery_baseline_epoch=1000.0,
                )
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "transcript_ambiguous_candidates")

    def test_tool_call_turn_is_not_treated_as_final_message(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            turns = [
                {"role": "user", "text": "fl-run-1 task", "ts": "2026-12-17T00:00:00Z",
                 "is_compaction": False},
                {"role": "assistant", "text": "working on fl-run-1", "ts": "2026-12-17T00:00:05Z",
                 "is_compaction": False, "tool_calls": [object()]},
            ]
            fake = self._install_fake([self._desc("s1", proj)],
                                      {"s1": self._transcript("s1", turns)})
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    run_id="fl-run-1", delivery_baseline_epoch=1000.0,
                )
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "transcript_candidate_not_found")

    def test_mid_turn_narration_does_not_shadow_earlier_final_answer(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            turns = [
                {"role": "user", "text": "fl-run-1 task", "ts": "2026-12-17T00:00:00Z",
                 "is_compaction": False},
                {"role": "assistant", "text": "FINAL fl-run-1 answer", "ts": "2026-12-17T00:00:05Z",
                 "is_compaction": False, "tool_calls": []},
                {"role": "assistant", "text": "mid-turn narration fl-run-1", "ts": "2026-12-17T00:00:08Z",
                 "is_compaction": False, "tool_calls": [object()]},
            ]
            fake = self._install_fake([self._desc("s1", proj)],
                                      {"s1": self._transcript("s1", turns)})
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    run_id="fl-run-1", delivery_baseline_epoch=1000.0,
                )
            self.assertTrue(res["valid"], res)
            self.assertEqual(res["text"], "FINAL fl-run-1 answer")

    def test_unknown_agent_transcript_is_unavailable_and_conservative(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            proj.mkdir()
            res = fe.find_transcript_final(
                proj, {"name": "w1", "agent": "unknowncli", "cwd": str(proj)},
                {"run_id": "fl-run-1", "worker": "w1"},
                run_id="fl-run-1", delivery_baseline_epoch=1000.0,
            )
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "adapter_unavailable")
            caps = fs.capabilities_for("unknowncli")
            self.assertFalse(caps["reported_status"])
            self.assertIsNone(caps["transcript"])
            self.assertFalse(caps["auto_ack_capable"])

    def test_pi_adapter_real_fixture_selects_final_and_skips_tool_turn(self):
        import datetime as _dt
        import os
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            proj = root / "proj"
            proj.mkdir()
            pi_home = root / "pi_home"
            sdir = pi_home / "sessions" / "2026" / "12" / "17"
            sdir.mkdir(parents=True)
            now = _dt.datetime.now(_dt.timezone.utc).isoformat()
            sid = "sess-pi-1"
            fp = sdir / f"2026-12-17_{sid}.jsonl"
            final_text = (
                "FLEET FINAL RESULT\n<!-- baton-round: 1 abc -->\n"
                "pi final for fl-run-1\n<!-- baton-round-end: 1 abc -->"
            )
            lines = [
                {"type": "session", "id": sid, "cwd": str(proj), "timestamp": now},
                {"type": "message", "id": "m1", "parentId": None, "timestamp": now,
                 "message": {"role": "user", "content": [{"type": "text", "text": "run fl-run-1 task"}]}},
                {"type": "message", "id": "m2", "parentId": "m1", "timestamp": now,
                 "message": {"role": "assistant", "content": [
                     {"type": "text", "text": "mid-turn narration fl-run-1"},
                     {"type": "toolCall", "id": "call1", "name": "bash", "arguments": {"command": "ls"}}]}},
                {"type": "message", "id": "m3", "parentId": "m2", "timestamp": now,
                 "message": {"role": "toolResult", "toolCallId": "call1",
                             "content": [{"type": "text", "text": "ok"}]}},
                {"type": "message", "id": "m4", "parentId": "m3", "timestamp": now,
                 "message": {"role": "assistant", "content": [{"type": "text", "text": final_text}]}},
            ]
            fp.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PI_HOME": str(pi_home)}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "pi", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    run_id="fl-run-1", delivery_baseline_epoch=0.0,
                )
            self.assertTrue(res["valid"], res)
            self.assertEqual(res["tool"], "pi")
            self.assertEqual(res["session_id"], sid)
            self.assertEqual(res["text"], final_text)
            self.assertNotIn("mid-turn narration", res["text"])
            self.assertTrue(res["marker_match"])

    def test_pi_adapter_tool_call_only_tail_is_not_final(self):
        import datetime as _dt
        import os
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td).resolve()
            proj = root / "proj"
            proj.mkdir()
            pi_home = root / "pi_home"
            sdir = pi_home / "sessions" / "2026" / "12" / "17"
            sdir.mkdir(parents=True)
            now = _dt.datetime.now(_dt.timezone.utc).isoformat()
            sid = "sess-pi-2"
            fp = sdir / f"2026-12-17_{sid}.jsonl"
            lines = [
                {"type": "session", "id": sid, "cwd": str(proj), "timestamp": now},
                {"type": "message", "id": "m1", "parentId": None, "timestamp": now,
                 "message": {"role": "user", "content": [{"type": "text", "text": "run fl-run-2 task"}]}},
                {"type": "message", "id": "m2", "parentId": "m1", "timestamp": now,
                 "message": {"role": "assistant", "content": [
                     {"type": "text", "text": "fl-run-2 still working"},
                     {"type": "toolCall", "id": "call1", "name": "bash", "arguments": {"command": "make"}}]}},
            ]
            fp.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"PI_HOME": str(pi_home)}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "pi", "cwd": str(proj)},
                    {"run_id": "fl-run-2", "worker": "w1"},
                    run_id="fl-run-2", delivery_baseline_epoch=0.0,
                )
            self.assertFalse(res["valid"])
            self.assertEqual(res["reason"], "transcript_candidate_not_found")

    def test_cwd_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            proj = pathlib.Path(td) / "proj"
            other = pathlib.Path(td) / "other"
            proj.mkdir()
            other.mkdir()
            turns = [{"role": "assistant", "text": "fl-run-1 done", "ts": "2026-12-17T00:00:05Z",
                      "is_compaction": False}]
            fake = self._install_fake([self._desc("s1", other)],
                                      {"s1": self._transcript("s1", turns)})
            with mock.patch.dict(sys.modules, {"baton_transcripts": fake}):
                res = fe.find_transcript_final(
                    proj, {"name": "w1", "agent": "claude", "cwd": str(proj)},
                    {"run_id": "fl-run-1", "worker": "w1"},
                    delivery_baseline_epoch=1000.0,
                )
            self.assertFalse(res["valid"])


class ArchiveAndSnapshotTests(unittest.TestCase):
    def _paths(self, td):
        paths = fs.RunPaths(pathlib.Path(td) / "fleets", "fl-arch")
        paths.rounds_dir.mkdir(parents=True)
        return paths

    def test_archive_final_message_header_and_cap(self):
        with tempfile.TemporaryDirectory() as td:
            paths = self._paths(td)
            text = "A" * (70 * 1024)
            prov = fe.archive_final_message(
                paths, worker="w1", round_num=2, delivery_id="d" * 24,
                evidence={
                    "text": text, "source_path": "/tmp/s.jsonl", "session_id": "s1",
                    "message_ts": "2026-12-17T00:00:05Z", "how": "transcript_final",
                    "complete": True, "lines": None, "sha256": "f" * 64,
                    "bytes": len(text), "redacted": True, "truncated": False,
                },
            )
            self.assertTrue(prov["truncated"])
            self.assertLessEqual(prov["bytes"], 64 * 1024)
            out = paths.round_file("w1", 2, "d" * 24, ".final-message.md").read_text("utf-8")
            self.assertIn("kind: fleet-final-message", out)
            self.assertIn('source_path: "/tmp/s.jsonl"', out)
            self.assertIn("redacted: true", out)
            self.assertIn("truncated: true", out)
            body = out.split("\n---\n", 1)[1]
            self.assertEqual(body.rstrip("\n").encode("utf-8"), b"A" * prov["bytes"])

    def test_archive_report_and_screen_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            paths = self._paths(td)
            prov = fe.archive_report(paths, worker="w1", round_num=1, delivery_id="e" * 24,
                                     text="report body\n")
            self.assertFalse(prov["truncated"])
            out = paths.round_file("w1", 1, "e" * 24, ".report.md").read_text("utf-8")
            self.assertEqual(out, "report body\n")
            p = fe.snapshot_screen_text(paths, worker="w1", round_num=1, delivery_id="e" * 24,
                                        text="screen text")
            raw = p.read_text("utf-8")
            header, body = raw.split("\n---\n", 1)
            self.assertIn("kind: fleet-screen-final", header)
            self.assertIn("redacted: false", header)
            self.assertIn("truncated: false", header)
            self.assertEqual(body, "screen text\n")

    def test_archive_screen_redacts_before_cap_and_records_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            paths = self._paths(td)
            did = "f" * 24
            raw = "Authorization: Bearer fake-token-not-a-secret\n" + ("B" * (70 * 1024))
            prov = fe.archive_screen(
                paths, worker="w1", round_num=1, delivery_id=did, text=raw,
                lines=300, captured_at="2026-12-17T00:00:05Z",
            )
            self.assertTrue(prov["available"])
            self.assertTrue(prov["redacted"])
            self.assertTrue(prov["truncated"])
            self.assertLessEqual(prov["bytes"], 64 * 1024)
            self.assertEqual(prov["kind"], "fleet-screen-final")
            self.assertEqual(prov["path"], f"rounds/w1.r1.{did}.screen.txt")
            out = paths.round_file("w1", 1, did, ".screen.txt").read_text("utf-8")
            header, body = out.split("\n---\n", 1)
            self.assertNotIn("fake-token-not-a-secret", out)
            self.assertIn("Authorization: Bearer [REDACTED]", body)
            self.assertIn("redacted: true", header)
            self.assertIn("truncated: true", header)
            self.assertIn("kind: fleet-screen-final", header)
            self.assertIn("lines: 300", header)
            self.assertIn('captured_at: "2026-12-17T00:00:05Z"', header)
            self.assertEqual(len(body.rstrip("\n").encode("utf-8")), prov["bytes"])

    def test_compare_workspace_snapshot(self):
        before = {"entries": {"a": "1", "b": "2"}, "is_git": True, "head": "h1", "branch": "main"}
        after = {"entries": {"a": "1", "b": "2"}, "is_git": True, "head": "h1", "branch": "main"}
        self.assertTrue(fe.compare_workspace_snapshot(before, after)["clean"])
        changed = {"entries": {"a": "1", "b": "3", "c": "4"}, "is_git": True, "head": "h2", "branch": "main"}
        res = fe.compare_workspace_snapshot(before, changed)
        self.assertFalse(res["clean"])
        self.assertEqual(res["ro_unexpected_edits"], ["c"])
        self.assertEqual(res["ro_further_modified"], ["b"])
        self.assertIsNotNone(res["ro_head_changed"])
        reverted = {"entries": {"a": "1"}, "is_git": True, "head": "h1", "branch": "main"}
        self.assertEqual(fe.compare_workspace_snapshot(before, reverted)["ro_reverted_or_deleted"], ["b"])

    def test_evidence_grade_label(self):
        for g in ("report", "transcript_final", "screen_final", "none"):
            self.assertEqual(fe.evidence_grade_label(g), g)
        self.assertEqual(fe.evidence_grade_label("bogus"), "none")


if __name__ == "__main__":
    unittest.main()

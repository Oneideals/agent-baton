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
            self.assertEqual(p.read_text("utf-8"), "screen text")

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

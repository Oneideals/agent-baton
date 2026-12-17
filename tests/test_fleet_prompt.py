"""Unit tests for warm-round-v1 prompt fragments."""
from __future__ import annotations

import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

import baton_fleet_prompt as fp  # noqa: E402


class PromptMarkerTests(unittest.TestCase):
    def test_markers_and_metadata(self):
        self.assertEqual(fp.round_metadata_line(3, "abc"), "[Baton round metadata] round=3 delivery_id=abc")
        self.assertEqual(fp.head_marker(3, "abc"), "<!-- baton-round: 3 abc -->")
        self.assertEqual(fp.tail_marker(3, "abc"), "<!-- baton-round-end: 3 abc -->")

    def test_writable_block_requires_head_in_first_three_nonempty_lines(self):
        block = fp.round_delivery_block(round_num=2, delivery_id="d" * 24,
                                        report_path=pathlib.Path("/r/report.md"), report_writable=True)
        self.assertIn("first 3 non-empty lines", block)
        self.assertIn(fp.head_marker(2, "d" * 24), block)
        self.assertIn(fp.tail_marker(2, "d" * 24), block)
        self.assertIn("/r/report.md", block)
        self.assertIn(fp.round_metadata_line(2, "d" * 24), block)
        self.assertNotIn("FLEET FINAL RESULT", block)

    def test_unwritable_block_requires_stable_final_marker(self):
        block = fp.round_delivery_block(round_num=2, delivery_id="e" * 24,
                                        report_path=pathlib.Path("/r/report.md"), report_writable=False)
        self.assertIn("FLEET FINAL RESULT", block)
        self.assertIn("conclusion first, plain text", block)
        self.assertIn(fp.head_marker(2, "e" * 24), block)
        self.assertIn(fp.tail_marker(2, "e" * 24), block)
        self.assertIn("Do not attempt a report write", block)

    def test_completion_step_forbids_worker_hc_send(self):
        step = fp.completion_step_v2()
        self.assertIn("do NOT invoke hc send", step)
        self.assertNotIn("hc send parent", step)
        self.assertEqual(step, fp.completion_step_v2(binding="transcript_binding", report_writable=False))

    def test_followup_round_prompt_writable_and_unwritable(self):
        worker = {"name": "w1", "agent": "claude", "mode": "ro", "cwd": "/tmp/work"}
        prompt = fp.followup_round_prompt(
            run_id="fl-1", worker=worker, round_num=2, delivery_id="f" * 24,
            message="please review", report_path=pathlib.Path("/tmp/work/report.md"),
            report_writable=True, binding="report_token",
        )
        self.assertIn("[Baton Fleet Run fl-1 | Worker: w1 (claude) | Mode: RO | Round: 2]", prompt)
        self.assertIn("Assignment (follow-up round 2):\nplease review", prompt)
        self.assertIn("warm-round-v1", prompt)
        self.assertIn("READ-ONLY MODE", prompt)
        self.assertIn("Overwrite the result report at: `/tmp/work/report.md`", prompt)
        self.assertIn(fp.head_marker(2, "f" * 24), prompt)
        self.assertIn("do NOT invoke hc send", prompt)
        self.assertNotIn("FLEET FINAL RESULT", prompt)
        prompt = fp.followup_round_prompt(
            run_id="fl-1", worker={**worker, "mode": "rw"}, round_num=3, delivery_id="g" * 24,
            message="implement", report_path=pathlib.Path("/tmp/work/report.md"),
            report_writable=False, binding="transcript_binding",
        )
        self.assertIn("READ-WRITE SANDBOX MODE", prompt)
        self.assertIn("stay inside `/tmp/work`; do NOT git push", prompt)
        self.assertIn("Report file writes are unavailable", prompt)
        self.assertIn("FLEET FINAL RESULT", prompt)


if __name__ == "__main__":
    unittest.main()

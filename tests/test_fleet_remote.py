"""Integration tests for remote `--on` warm-round-v1 P2-E behavior (fake hc)."""
from __future__ import annotations

import json
import pathlib
import sys
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import baton_fleet_state as fs  # noqa: E402
import baton_fleet_steward as bst  # noqa: E402
from fleet_test_support import HC_DOUBLE, harness, wait_until  # noqa: E402

MACHINE = "gpu-box"
REMOTE_SPECS = ("w1:claude:ro:remote task",)


def round_of(h, rp, worker="w1", n=1):
    return next((r for r in h.rounds(rp) if r.get("worker") == worker and int(r.get("round") or 0) == n), None)


def wait_round(h, rp, worker="w1", n=1, states=None, *, timeout=8.0):
    def _pred():
        r = round_of(h, rp, worker, n)
        if not r:
            return None
        if states is not None and r.get("state") not in states:
            return None
        return r
    return wait_until(_pred, timeout=timeout)


def start_remote(h, *, specs=REMOTE_SPECS, machine=MACHINE, **kwargs):
    mf = h.dispatch(worker_specs=specs, machine=machine, **kwargs)
    rp = h.paths_for(mf["run_id"])
    w0 = mf["workers"][0]
    worker = w0["name"]
    term = w0["terminal"]
    rnd = wait_until(lambda: round_of(h, rp, worker, 1), timeout=8)
    return mf, rp, worker, term, rnd


def wait_start(h, rp, worker, term, n=1):
    h.set_working(term, turn=n)
    return wait_until(lambda: (round_of(h, rp, worker, n) or {}).get("start_evidence"), timeout=6)


def episodes(h, rp):
    return list((h.inbox(rp) or {}).get("episodes") or [])


def audit_text(rp):
    try:
        return rp.audit.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def coord_sends(h):
    return [s for s in h.send_log() if s.get("addr") == h.coord]


def screen_reads(h):
    """Argv of `hc read --json` calls (the screen_final capture path)."""
    return [
        list(c.get("argv") or [])
        for c in (h.read_state().get("calls") or [])
        if c.get("argv") and c["argv"][0] == "read" and "--json" in c["argv"]
    ]


def failing_events_hc(tmpdir):
    wrapper = pathlib.Path(tmpdir) / "hc_events_fail.py"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'events':\n"
        "    print('events unsupported', file=sys.stderr); sys.exit(1)\n"
        f"os.execv({str(HC_DOUBLE)!r}, [{str(HC_DOUBLE)!r}] + sys.argv[1:])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def slow_json_read_hc(tmpdir, *, delay=1.0):
    wrapper = pathlib.Path(tmpdir) / "hc_read_slow.py"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'read' and '--json' in sys.argv:\n"
        f"    time.sleep({float(delay)!r})\n"
        f"os.execv({str(HC_DOUBLE)!r}, [{str(HC_DOUBLE)!r}] + sys.argv[1:])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


class RemoteDispatchPolicyTests(unittest.TestCase):
    def test_remote_dispatch_sets_policy_binding_and_validates_labels(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h)
            manifest = h.manifest(mf["run_id"])
            self.assertEqual(manifest.get("machine"), MACHINE)
            sup = manifest.get("supervision") or {}
            self.assertEqual(sup.get("mode"), "stewarded")
            self.assertEqual(sup.get("reason"), "remote_hc_coordinator")
            caps = sup.get("capabilities") or {}
            self.assertTrue(caps.get("remote_machine"))
            self.assertTrue(caps.get("report_remote_unreachable"))
            self.assertFalse(caps.get("report_writable"))
            self.assertFalse(caps.get("transcript_final"))
            self.assertEqual(caps.get("screen_final"), "explicit")
            self.assertFalse(caps.get("auto_ack_capable"))
            self.assertTrue(str(term).startswith(f"{MACHINE}/"))
            # worker record / round document / sidecar state all carry remote flags
            wrec = next(w for w in manifest["workers"] if w["name"] == worker)
            self.assertFalse(wrec.get("report_writable"))
            self.assertTrue(wrec.get("report_remote_unreachable"))
            self.assertEqual(wrec.get("completion_evidence_policy"), "report_or_final")
            self.assertEqual(wrec.get("binding"), "final_message_token")
            self.assertFalse(rnd.get("report_writable"))
            self.assertTrue(rnd.get("report_remote_unreachable"))
            self.assertTrue(rnd.get("report_absent"))
            self.assertEqual(rnd.get("completion_evidence_policy"), "report_or_final")
            self.assertEqual(rnd.get("binding"), "final_message_token")
            self.assertEqual(rnd.get("final_evidence"), "auto")
            sw = h.state(rp)["workers"][worker]
            self.assertTrue(sw.get("report_remote_unreachable"))
            self.assertEqual(sw.get("completion_evidence_policy"), "report_or_final")
            # prompt tells the worker it cannot write a report and how to format the final message
            sends = h.send_log()
            self.assertTrue(sends)
            first_msg = str(sends[0].get("message") or "")
            self.assertIn("FLEET FINAL RESULT", first_msg)
            self.assertIn("This workspace cannot write a report file", first_msg)
            self.assertIn("Do not attempt a report write, disable sandboxes, or bypass permissions", first_msg)
            # status view reports effective (unwritable) semantics
            st = h.manager.status(h.project, mf["run_id"])
            wview = next(w for w in st["workers"] if w["name"] == worker)
            self.assertFalse(wview.get("report_writable"))
            self.assertTrue(wview.get("report_remote_unreachable"))
            self.assertEqual(wview.get("completion_evidence_policy"), "report_or_final")

    def test_validate_remote_workers_rejects_labels_missing_terminal_and_events(self):
        with harness() as h:
            run_id = "fl-20261217000000-rem001"
            h.add_terminal("gpu-box/w1", labels={
                "baton_fleet": run_id, "baton_worker": "w1", "baton_mode": "ro",
            })
            h.add_terminal("gpu-box/bad", labels={
                "baton_fleet": run_id, "baton_worker": "other", "baton_mode": "ro",
            })
            ok = bst.validate_remote_workers(
                run_id, [{"name": "w1", "terminal": "gpu-box/w1", "mode": "ro"}], timeout=1.0
            )
            self.assertTrue(ok.get("ok"), ok)
            self.assertEqual(ok.get("terminals"), ["gpu-box/w1"])
            bad = bst.validate_remote_workers(
                run_id, [{"name": "w1", "terminal": "gpu-box/bad", "mode": "ro"}], timeout=1.0
            )
            self.assertFalse(bad.get("ok"))
            self.assertEqual(bad.get("reason"), "remote_label_mismatch")
            self.assertIn("baton_worker", bad.get("missing_labels") or [])
            missing = bst.validate_remote_workers(
                run_id, [{"name": "w1", "terminal": "gpu-box/nope", "mode": "ro"}], timeout=1.0
            )
            self.assertFalse(missing.get("ok"))
            self.assertEqual(missing.get("reason"), "remote_terminal_missing")
            with mock.patch.object(bst, "events_snapshot",
                                   return_value={"ok": False, "reason": "no_snapshot"}):
                noev = bst.validate_remote_workers(
                    run_id, [{"name": "w1", "terminal": "gpu-box/w1", "mode": "ro"}], timeout=1.0
                )
            self.assertFalse(noev.get("ok"))
            self.assertEqual(noev.get("reason"), "remote_events_unavailable")
            with mock.patch.object(bst, "events_snapshot",
                                   return_value={"ok": True, "seq": 1, "terminals": []}):
                absent = bst.validate_remote_workers(
                    run_id, [{"name": "w1", "terminal": "gpu-box/w1", "mode": "ro"}], timeout=1.0
                )
            self.assertFalse(absent.get("ok"))
            self.assertEqual(absent.get("reason"), "remote_events_missing_worker")
            with mock.patch.object(
                bst, "events_snapshot",
                return_value={
                    "ok": True, "seq": 2,
                    "terminals": [{
                        "address": "gpu-box/w1",
                        "labels": {
                            "baton_fleet": run_id, "baton_worker": "other",
                            "baton_mode": "ro",
                        },
                    }],
                },
            ):
                mismatch = bst.validate_remote_workers(
                    run_id, [{"name": "w1", "terminal": "gpu-box/w1", "mode": "ro"}], timeout=1.0
                )
            self.assertFalse(mismatch.get("ok"))
            self.assertEqual(mismatch.get("reason"), "remote_events_label_mismatch")
            self.assertEqual(mismatch.get("worker"), "w1")
            self.assertEqual(mismatch.get("terminal"), "gpu-box/w1")
            self.assertIn("baton_worker", mismatch.get("missing_labels") or [])

    def test_validation_failure_rolls_back_dispatch(self):
        with harness() as h:
            fail = {"ok": False, "reason": "remote_label_mismatch", "worker": "w1"}
            with mock.patch.object(bst, "validate_remote_workers", return_value=fail):
                with self.assertRaisesRegex(RuntimeError, "remote_label_mismatch"):
                    h.dispatch(worker_specs=REMOTE_SPECS, machine=MACHINE)
            st = h.read_state()
            live = [n for n, t in (st.get("terminals") or {}).items()
                    if n != h.coord and t.get("state") == "live" and not t.get("removed")]
            self.assertEqual(live, [])
            self.assertEqual(h.manager.list_runs(h.project), [])


class RemoteEvidenceTests(unittest.TestCase):
    def test_auto_default_records_advisory_attention_and_diagnostic_only(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h)
            # A stale local file at the (remote) report path must never be read.
            rpath = pathlib.Path(rnd["report"]["path"])
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text("STALE LOCAL REPORT\n", encoding="utf-8")
            diag_text = "REMOTE DIAGNOSTIC SCREEN TEXT\nFLEET FINAL RESULT\nnot settling in auto"
            h.set_terminal(term, screen=diag_text)
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "remote_final_evidence_unavailable")
            self.assertEqual(got.get("evidence_grade"), "none")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            eps = episodes(h, rp)
            self.assertTrue(eps)
            ep = next(e for e in eps if e.get("kind") == "remote_final_evidence_unavailable")
            self.assertEqual(ep.get("tier"), 1)
            self.assertFalse(ep.get("wake_requested"))
            time.sleep(0.15)
            self.assertEqual(coord_sends(h), [])
            # diagnostic screen is archived in the run dir and metadata only elsewhere
            diag = got.get("diagnostic_screen") or {}
            self.assertTrue(diag.get("available"), diag)
            drel = str(diag.get("path") or "")
            dpath = pathlib.Path(drel)
            if not dpath.is_absolute():
                dpath = rp.run_dir / dpath
            self.assertTrue(dpath.is_file(), diag)
            self.assertIn("REMOTE DIAGNOSTIC SCREEN TEXT", dpath.read_text(encoding="utf-8"))
            self.assertTrue(diag.get("diagnostic_only"))
            inbox_dump = json.dumps(h.inbox(rp), ensure_ascii=False)
            self.assertNotIn("REMOTE DIAGNOSTIC SCREEN TEXT", inbox_dump)
            self.assertNotIn("STALE LOCAL REPORT", inbox_dump)
            self.assertNotIn("REMOTE DIAGNOSTIC SCREEN TEXT", audit_text(rp))
            sw = h.state(rp)["workers"][worker]
            collect = h.manager.collect(h.project, mf["run_id"])
            cw = next(w for w in collect["workers"] if w["name"] == worker)
            self.assertEqual(cw.get("source"), "remote_report_unreachable")
            self.assertEqual(cw.get("report_source"), "remote_report_unreachable")
            self.assertFalse(cw.get("report_exists"))
            self.assertFalse(cw.get("report_fresh"))
            self.assertFalse(cw.get("report_writable"))
            self.assertTrue(cw.get("report_remote_unreachable"))
            self.assertEqual(cw.get("completion_evidence_policy"), "report_or_final")
            self.assertEqual(cw.get("evidence_grade"), "none")
            self.assertIn("no report file; remote report unreachable", cw.get("report_warning") or "")
            self.assertNotIn("STALE LOCAL REPORT", cw.get("summary") or "")
            self.assertNotIn("REMOTE DIAGNOSTIC SCREEN TEXT", cw.get("summary") or "")
            self.assertTrue(cw.get("diagnostic_screen", {}).get("available"))
            self.assertIn(drel, cw.get("capture_paths") or [])
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(shown.get("report_source"), "remote_report_unreachable")
            self.assertIn("no report file; remote report unreachable", shown.get("report_warning") or "")
            self.assertNotIn("STALE LOCAL REPORT", shown.get("summary") or "")
            sv = h.manager.settle_view(h.project, mf["run_id"])
            self.assertTrue(any("remote report unreachable" in w for w in sv["warnings"]), sv["warnings"])
            sr = sv["rounds"][0]
            self.assertEqual(sr.get("evidence_grade"), "none")
            self.assertTrue(sr.get("report_absent"))
            self.assertFalse(sr.get("report_writable"))
            self.assertTrue(sr.get("report_remote_unreachable"))
            self.assertEqual(sr.get("completion_evidence_policy"), "report_or_final")
            self.assertTrue(sr.get("diagnostic_screen", {}).get("available"))
            self.assertIn(drel, sr.get("capture_paths") or [])
            self.assertTrue(sw.get("report_remote_unreachable"))

    def test_explicit_screen_settles_screen_final_without_autoack(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            body = "FLEET FINAL RESULT\nremote screen result body\n"
            h.set_terminal(term, read={"text": body, "complete": True, "how": "stitched", "why": None})
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertFalse(got.get("auto_acked"))
            self.assertFalse(got.get("delivery_acknowledged"))
            prov = got.get("provenance") or {}
            self.assertEqual(prov.get("how"), "screen")
            self.assertTrue(prov.get("complete"))
            spath = pathlib.Path(str(prov.get("source_path") or ""))
            if not spath.is_absolute():
                spath = rp.run_dir / spath
            self.assertTrue(spath.is_file(), prov)
            self.assertIn("remote screen result body", spath.read_text(encoding="utf-8"))
            self.assertEqual(coord_sends(h), [])
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(shown.get("report_source"), "screen_final")
            self.assertEqual(shown.get("evidence_grade"), "screen_final")
            self.assertIn("no report file; captured final message (grade=screen_final", shown.get("report_warning") or "")
            self.assertIn("remote screen result body", shown.get("summary") or "")
            self.assertFalse(shown.get("report_exists"))
            self.assertIn(str(prov.get("source_path")), shown.get("capture_paths") or [])
            sv = h.manager.settle_view(h.project, mf["run_id"])
            sr = sv["rounds"][0]
            self.assertEqual(sr.get("evidence_grade"), "screen_final")
            self.assertTrue(sr.get("report_absent"))
            self.assertFalse(sr.get("auto_acked"))
            self.assertIn(str(prov.get("source_path")), sr.get("capture_paths") or [])

    def test_explicit_screen_invalid_completes_to_no_result_capture(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            h.set_terminal(term, read={
                "text": "FLEET FINAL RESULT\npartial output", "complete": False,
                "how": "screen", "why": "working",
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "no_result_capture")
            self.assertEqual(got.get("evidence_grade"), "none")
            self.assertFalse(got.get("auto_acked"))
            eps = episodes(h, rp)
            ep = next(e for e in eps if e.get("kind") == "no_result_capture")
            self.assertEqual(ep.get("tier"), 2)
            self.assertTrue(ep.get("wake_requested"))
            msgs = wait_until(lambda: coord_sends(h), timeout=4)
            self.assertTrue(msgs)
            self.assertIn("no_result_capture", msgs[-1]["message"])

    def test_strict_requires_report_tier2(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="strict")
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "report_required_unwritable")
            self.assertFalse(got.get("auto_acked"))
            eps = episodes(h, rp)
            ep = next(e for e in eps if e.get("kind") == "report_required_unwritable")
            self.assertEqual(ep.get("tier"), 2)
            self.assertTrue(ep.get("wake_requested"))
            msgs = wait_until(lambda: coord_sends(h), timeout=4)
            self.assertTrue(msgs)
            self.assertIn("report_required_unwritable", msgs[-1]["message"])

    def test_close_auto_advisory_and_never_settles(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h)
            wait_start(h, rp, worker, term)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "remote_final_evidence_unavailable")
            self.assertEqual(got.get("evidence_grade"), "none")
            self.assertFalse(got.get("auto_acked"))
            eps = episodes(h, rp)
            ep = next(e for e in eps if e.get("kind") == "remote_final_evidence_unavailable")
            self.assertEqual(ep.get("tier"), 1)
            self.assertFalse(ep.get("wake_requested"))
            time.sleep(0.15)
            self.assertEqual(coord_sends(h), [])

    def test_close_screen_without_capture_becomes_no_result_capture(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            h.set_terminal(term, read={"text": "still running", "complete": False, "how": "screen", "why": "working"})
            wait_start(h, rp, worker, term)
            h.finish_terminal(term, reason="killed", exit_code=0)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "attention")
            self.assertEqual(got.get("outcome"), "no_result_capture")
            self.assertFalse(got.get("auto_acked"))
            eps = episodes(h, rp)
            ep = next(e for e in eps if e.get("kind") == "no_result_capture")
            self.assertEqual(ep.get("tier"), 2)
            self.assertTrue(ep.get("wake_requested"))

    def test_followup_round_keeps_remote_policy_and_settles_on_screen(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            h.set_terminal(term, read={"text": "FLEET FINAL RESULT\nfirst remote round", "complete": True, "how": "stitched", "why": None})
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got1 = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got1.get("state"), "settled")
            self.assertEqual(got1.get("evidence_grade"), "screen_final")
            h.set_terminal(term, read={"text": "FLEET FINAL RESULT\nsecond remote round", "complete": True, "how": "stitched", "why": None})
            enq = h.manager.send_to_worker(h.project, worker, "second remote task")
            self.assertTrue(enq.get("queued") or enq.get("delivered") or enq.get("accepted"), enq)
            rnd2 = wait_until(lambda: round_of(h, rp, worker, 2), timeout=8)
            self.assertTrue(rnd2)
            self.assertFalse(rnd2.get("report_writable"))
            self.assertTrue(rnd2.get("report_remote_unreachable"))
            self.assertTrue(rnd2.get("report_absent"))
            self.assertEqual(rnd2.get("completion_evidence_policy"), "report_or_final")
            self.assertEqual(rnd2.get("binding"), "final_message_token")
            self.assertEqual(rnd2.get("final_evidence"), "screen")
            self.assertTrue(wait_until(
                lambda: (round_of(h, rp, worker, 2) or {}).get("delivery_confirmed_by") == "backend_ack",
                timeout=8,
            ))
            wait_start(h, rp, worker, term, n=2)
            h.set_idle(term)
            got2 = wait_round(h, rp, worker, 2, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got2)
            self.assertEqual(got2.get("state"), "settled")
            self.assertEqual(got2.get("evidence_grade"), "screen_final")
            self.assertFalse(got2.get("auto_acked"))
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(shown.get("report_source"), "screen_final")
            self.assertIn("second remote round", shown.get("summary") or "")


    def test_remote_screen_does_not_capture_pre_start_boot_screen(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            h.set_terminal(term, read={
                "text": "CLI BOOT PROMPT\nready>", "complete": True,
                "how": "screen", "why": None,
            })
            time.sleep(0.3)
            # No post-delivery progress yet: no screen_final read may happen.
            self.assertEqual(screen_reads(h), [])
            self.assertIsNone((round_of(h, rp, worker, 1) or {}).get("screen_capture"))
            body = "FLEET FINAL RESULT\nreal round one body\n"
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            prov = got.get("provenance") or {}
            spath = pathlib.Path(str(prov.get("source_path") or ""))
            if not spath.is_absolute():
                spath = rp.run_dir / spath
            archived = spath.read_text(encoding="utf-8")
            self.assertIn("real round one body", archived)
            self.assertNotIn("CLI BOOT PROMPT", archived)
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertIn("real round one body", shown.get("summary") or "")
            self.assertNotIn("CLI BOOT PROMPT", shown.get("summary") or "")

    def test_remote_screen_ignores_pre_start_incomplete_read_and_settles_after_start(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            h.set_terminal(term, read={
                "text": "partial boot", "complete": False,
                "how": "screen", "why": "working",
            })
            time.sleep(0.3)
            self.assertEqual(screen_reads(h), [])
            self.assertIsNone((round_of(h, rp, worker, 1) or {}).get("screen_capture"))
            body = "FLEET FINAL RESULT\nincomplete boot ignored\n"
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("outcome"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertIn("incomplete boot ignored", json.dumps(got, ensure_ascii=False))

    def test_followup_remote_screen_ignores_previous_round_output_before_start(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            body1 = "FLEET FINAL RESULT\nfirst remote round\n"
            h.set_terminal(term, read={
                "text": body1, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got1 = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got1.get("state"), "settled")
            # Terminal still shows round 1 output when round 2 is delivered.
            enq = h.manager.send_to_worker(h.project, worker, "second remote task")
            self.assertTrue(enq.get("queued") or enq.get("delivered") or enq.get("accepted"), enq)
            rnd2 = wait_until(lambda: round_of(h, rp, worker, 2), timeout=8)
            self.assertTrue(rnd2)
            self.assertTrue(wait_until(
                lambda: (round_of(h, rp, worker, 2) or {}).get("delivery_confirmed_by") == "backend_ack",
                timeout=8,
            ))
            time.sleep(0.3)
            r2 = round_of(h, rp, worker, 2) or {}
            self.assertNotIn(r2.get("state"), fs.TERMINAL_ROUND_STATES)
            self.assertIsNone(r2.get("screen_capture"))
            body2 = "FLEET FINAL RESULT\nsecond remote round\n"
            h.set_terminal(term, read={
                "text": body2, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term, n=2)
            h.set_idle(term)
            got2 = wait_round(h, rp, worker, 2, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got2)
            self.assertEqual(got2.get("state"), "settled")
            self.assertEqual(got2.get("evidence_grade"), "screen_final")
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertIn("second remote round", shown.get("summary") or "")
            self.assertNotIn("first remote round", shown.get("summary") or "")

    def test_remote_screen_changed_pair_does_not_escalate_before_stabilizing(self):
        with harness() as h:
            h.set_env(BATON_FLEET_QUIET_SECONDS="1.0")
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            body1 = "FLEET FINAL RESULT\nfirst body"
            h.set_terminal(term, read={
                "text": body1, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)

            def _cap1():
                cap = (round_of(h, rp, worker, 1) or {}).get("screen_capture") or {}
                if cap.get("text") == body1 and cap.get("usable"):
                    return cap
                return None

            cap1 = wait_until(_cap1, timeout=6)
            self.assertTrue(cap1, round_of(h, rp, worker, 1))
            body2 = "FLEET FINAL RESULT\nsecond stabilized body"
            h.set_terminal(term, read={
                "text": body2, "complete": True, "how": "stitched", "why": None,
            })

            def _cap2():
                cap = (round_of(h, rp, worker, 1) or {}).get("screen_capture") or {}
                if (cap.get("text") == body2 and cap.get("valid") is False
                        and cap.get("reason") == "screen_unstable"):
                    return cap
                return None

            cap2 = wait_until(_cap2, timeout=6)
            self.assertTrue(cap2, round_of(h, rp, worker, 1))
            self.assertTrue(cap2.get("usable"))
            self.assertIsNone(cap2.get("invalid_since_epoch"))
            mid = round_of(h, rp, worker, 1) or {}
            self.assertNotIn(mid.get("state"), fs.TERMINAL_ROUND_STATES)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            self.assertIn("second stabilized body", json.dumps(got, ensure_ascii=False))

    def test_remote_screen_never_reuses_saved_capture_without_after_progress(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            epoch = (fs.read_control(rp) or {}).get("epoch")
            with fs.run_lock(rp):
                store = fs.SidecarStore(rp)
                doc = store.load_round(worker, 1, rnd["delivery_id"])
                self.assertIsNotNone(doc)
                doc["screen_capture"] = {
                    "text": "STALE PRE-START CAPTURE", "complete": True,
                    "blocked": False, "error": False, "stable": True, "valid": True,
                    "how": "screen", "lines": 300, "sha256": "b" * 64,
                    "captured_at": "2026-12-17T00:00:01Z",
                    "captured_at_epoch": 1.0, "truncated": False,
                    "usable": True, "after_progress": False,
                }
                store.commit_locked(None, rounds=[doc], expected_epoch=int(epoch or 0))
            time.sleep(0.3)
            cur = round_of(h, rp, worker, 1) or {}
            self.assertNotIn(cur.get("state"), fs.TERMINAL_ROUND_STATES)
            body = "FLEET FINAL RESULT\nreal body after start\n"
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            during = round_of(h, rp, worker, 1) or {}
            self.assertNotIn("STALE PRE-START CAPTURE", json.dumps(during, ensure_ascii=False))
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            shown = h.manager.show_worker(h.project, worker, run_id=mf["run_id"])
            self.assertIn("real body after start", shown.get("summary") or "")
            self.assertNotIn("STALE PRE-START CAPTURE", shown.get("summary") or "")

    def test_remote_auto_attention_pauses_queue_and_ack_resumes_it(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h)
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got1 = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got1.get("state"), "attention")
            enq = h.manager.send_to_worker(h.project, worker, "second remote task")
            self.assertTrue(enq.get("queued"), enq)
            self.assertEqual(enq.get("paused_reason"), "paused_attention")
            self.assertEqual(enq.get("queue_paused_reason"), "paused_attention")
            self.assertEqual((enq.get("result") or {}).get("paused_reason"), "paused_attention")
            self.assertIn("paused", enq.get("message") or "")
            self.assertNotIn("steward will deliver", enq.get("message") or "")
            qrec = ((h.queue(rp).get("workers") or {}).get(worker) or {})
            self.assertEqual(qrec.get("paused_reason"), "paused_attention")
            time.sleep(0.25)
            self.assertIsNone(round_of(h, rp, worker, 2))
            ack = h.manager.acknowledge_worker(h.project, worker, run_id=mf["run_id"])
            self.assertTrue(ack.get("acknowledged"), ack)
            self.assertTrue(ack.get("attention_resolved"), ack)
            self.assertIsNone(ack.get("queue_paused_reason"))
            self.assertEqual(ack.get("round_state"), "attention")
            self.assertIn("attention acknowledged and resolved", ack.get("message") or "")
            rnd1 = round_of(h, rp, worker, 1) or {}
            self.assertEqual(rnd1.get("state"), "attention")
            self.assertTrue(rnd1.get("attention_resolved"))
            qrec2 = ((h.queue(rp).get("workers") or {}).get(worker) or {})
            self.assertIsNone(qrec2.get("paused_reason"))
            rnd2 = wait_until(lambda: round_of(h, rp, worker, 2), timeout=8)
            self.assertTrue(rnd2)
            self.assertTrue(wait_until(
                lambda: (round_of(h, rp, worker, 2) or {}).get("delivery_confirmed_by") == "backend_ack",
                timeout=8,
            ))
            wait_start(h, rp, worker, term, n=2)
            h.set_idle(term)
            got2 = wait_round(h, rp, worker, 2, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got2)
            self.assertEqual(got2.get("state"), "attention")

    def test_queue_clear_discards_attention_pause_for_queued_items(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h)
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got1 = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got1.get("state"), "attention")
            enq = h.manager.send_to_worker(h.project, worker, "queued while paused")
            self.assertTrue(enq.get("queued"), enq)
            self.assertEqual(enq.get("paused_reason"), "paused_attention")
            cleared = h.manager.queue_clear(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(cleared.get("cleared"), 1)
            self.assertIsNone(cleared.get("paused_reason"))
            self.assertIsNone(cleared.get("queue_paused_reason"))
            qrec = ((h.queue(rp).get("workers") or {}).get(worker) or {})
            self.assertEqual(qrec.get("items") or [], [])
            self.assertIsNone(qrec.get("paused_reason"))
            enq2 = h.manager.send_to_worker(h.project, worker, "queued again while attention")
            self.assertEqual(enq2.get("paused_reason"), "paused_attention")
            cleared2 = h.manager.queue_clear(h.project, worker, run_id=mf["run_id"])
            self.assertEqual(cleared2.get("cleared"), 1)
            self.assertIsNone(cleared2.get("paused_reason"))
            time.sleep(0.25)
            self.assertIsNone(round_of(h, rp, worker, 2))

    def test_slow_remote_hc_read_does_not_trip_stale_heartbeat(self):
        with harness() as h:
            wrapper = slow_json_read_hc(h.root, delay=1.0)
            h.set_env(
                BATON_HC_BIN=str(wrapper),
                BATON_FLEET_HEARTBEAT_STALE_SECONDS="0.6",
            )
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            doc0 = bst.read_steward_doc(rp)
            child_pid = int(doc0.get("child_pid") or 0)
            self.assertGreater(child_pid, 0)
            body = "FLEET FINAL RESULT\nslow read survived heartbeat\n"
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=12)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            doc1 = bst.read_steward_doc(rp)
            self.assertEqual(int(doc1.get("child_pid") or 0), child_pid)
            self.assertNotIn("stale_heartbeat_kill", str(doc1.get("last_error") or ""))

    def test_remote_wait_and_watch_do_not_report_stale_local_report(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            body = "FLEET FINAL RESULT\nwait watch remote result\n"
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertEqual(got.get("state"), "settled")
            rpath = pathlib.Path(got["report"]["path"])
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text("STALE LOCAL REPORT\n", encoding="utf-8")
            for fn in (h.manager.wait, h.manager.watch_run):
                res = fn(h.project, mf["run_id"], timeout=1)
                wview = next(w for w in res["workers"] if w["name"] == worker)
                self.assertFalse(wview.get("report_exists"), wview)
                self.assertTrue(wview.get("report_remote_unreachable"), wview)
                self.assertEqual(wview.get("report_source"), "remote_report_unreachable")
                self.assertIn("remote report unreachable", wview.get("report_warning") or "")
                self.assertNotIn("STALE LOCAL REPORT", json.dumps(wview, ensure_ascii=False))

    def test_hc_read_json_transport_failure_keeps_error_flag(self):
        import baton_fleet_evidence as fe
        with mock.patch.object(
            bst, "hc_json_call",
            return_value={"ok": False, "stdout": "", "parsed": None},
        ):
            r = bst.hc_read_json("term-x")
        self.assertTrue(r.get("error"), r)
        self.assertEqual(r.get("why"), "command_failed")
        again = fe.parse_hc_read_result(r)
        self.assertTrue(again.get("error"), again)
        self.assertEqual(again.get("why"), "command_failed")

    def test_remote_screen_read_uses_lines_300_and_preserves_truncated(self):
        with harness() as h:
            mf, rp, worker, term, rnd = start_remote(h, final_evidence="screen")
            body = "FLEET FINAL RESULT\n" + "\n".join(f"line {i}" for i in range(305))
            # Explicit fixture does not set `truncated`: the fake hc must derive
            # it from --lines, and the provenance/archive must carry it.
            h.set_terminal(term, read={
                "text": body, "complete": True, "how": "stitched", "why": None,
            })
            wait_start(h, rp, worker, term)
            h.set_idle(term)
            got = wait_round(h, rp, worker, 1, states=fs.TERMINAL_ROUND_STATES, timeout=8)
            self.assertIsNotNone(got)
            self.assertEqual(got.get("state"), "settled")
            self.assertEqual(got.get("evidence_grade"), "screen_final")
            prov = got.get("provenance") or {}
            self.assertTrue(prov.get("truncated"), prov)
            reads = screen_reads(h)
            self.assertTrue(reads, reads)
            self.assertTrue(
                any("--lines" in argv and "300" in argv and term in argv for argv in reads),
                reads,
            )
            spath = pathlib.Path(str(prov.get("source_path") or ""))
            if not spath.is_absolute():
                spath = rp.run_dir / spath
            archived = spath.read_text(encoding="utf-8")
            header = archived.split("\n---\n", 1)[0]
            self.assertIn("truncated: true", header)
            self.assertIn("lines: 300", header)


class RemoteLegacyCollectTests(unittest.TestCase):
    def test_legacy_collect_untouched_without_v2_sidecar(self):
        with harness() as h:
            mf = h.dispatch(worker_specs=REMOTE_SPECS, machine=MACHINE)
            rid = mf["run_id"]
            rp = h.paths_for(rid)
            bst.stop_supervisor(rp, timeout=2.0)
            # Simulate a legacy manifest without warm-round v2 protocol markers.
            doc = json.loads(rp.manifest.read_text(encoding="utf-8"))
            for key in ("fleet_schema", "round_protocol", "settle_protocol", "supervision"):
                doc.pop(key, None)
            doc["status"] = "stopped"
            rp.manifest.write_text(json.dumps(doc), encoding="utf-8")
            collect = h.manager.collect(h.project, rid)
            cw = next(w for w in collect["workers"] if w["name"] == "w1")
            self.assertNotIn("report_remote_unreachable", cw)

    def test_degraded_remote_collect_and_show_never_read_local_report_or_screen(self):
        with harness() as h:
            wrapper = failing_events_hc(h.root)
            h.set_env(BATON_HC_BIN=str(wrapper), BATON_FLEET_HANDSHAKE_TIMEOUT="0.4")
            mf = h.dispatch(
                worker_specs=REMOTE_SPECS, machine=MACHINE, final_evidence="screen",
            )
            rid = mf["run_id"]
            self.assertEqual((mf.get("supervision") or {}).get("mode"), "degraded")
            manifest = h.manifest(rid)
            self.assertFalse(h.manager._is_stewarded(manifest))
            w = manifest["workers"][0]
            worker = w["name"]
            term = w["terminal"]
            h.set_terminal(term, read={
                "text": "REMOTE SECRET SCREEN TEXT", "complete": True,
                "how": "screen", "why": None,
            })
            rpath = pathlib.Path(w["report_path"])
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text("STALE LOCAL REPORT CANARY\n", encoding="utf-8")

            collected = h.manager.collect(h.project, rid)
            cw = next(x for x in collected["workers"] if x["name"] == worker)
            self.assertEqual(cw.get("source"), "remote_report_unreachable")
            self.assertEqual(cw.get("report_source"), "remote_report_unreachable")
            self.assertFalse(cw.get("report_exists"))
            self.assertFalse(cw.get("report_fresh"))
            self.assertFalse(cw.get("stale_report"))
            self.assertTrue(cw.get("report_remote_unreachable"))
            self.assertFalse(cw.get("report_writable"))
            self.assertEqual(cw.get("completion_evidence_policy"), "report_or_final")
            self.assertIn("remote report unreachable", cw.get("report_warning") or "")
            self.assertIn("remote report unreachable", cw.get("summary") or "")
            collected_dump = json.dumps(collected, ensure_ascii=False)
            self.assertNotIn("STALE LOCAL REPORT CANARY", collected_dump)
            self.assertNotIn("REMOTE SECRET SCREEN TEXT", collected_dump)

            shown = h.manager.show_worker(h.project, worker, run_id=rid)
            self.assertEqual(shown.get("report_source"), "remote_report_unreachable")
            self.assertTrue(shown.get("report_remote_unreachable"))
            self.assertFalse(shown.get("report_exists"))
            self.assertFalse(shown.get("report_writable"))
            self.assertIn("remote report unreachable", shown.get("report") or "")
            shown_dump = json.dumps(shown, ensure_ascii=False)
            self.assertNotIn("STALE LOCAL REPORT CANARY", shown_dump)
            self.assertNotIn("REMOTE SECRET SCREEN TEXT", shown_dump)

            live = h.manager._inspect_workers_live(
                manifest, backend=h.manager._backend_for_manifest(manifest),
            )
            lw = next(x for x in live if x["name"] == worker)
            self.assertFalse(lw.get("report_exists"))
            self.assertTrue(lw.get("report_remote_unreachable"))
            live_dump = json.dumps(lw, ensure_ascii=False)
            self.assertNotIn("STALE LOCAL REPORT CANARY", live_dump)
            self.assertNotIn("REMOTE SECRET SCREEN TEXT", live_dump)


if __name__ == "__main__":
    unittest.main()

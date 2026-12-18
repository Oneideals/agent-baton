"""Tests for baton_convo_search (FTS5 conversation index) and the recall usage ledger."""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_convo_search as bcs  # noqa: E402
import baton_transcripts as bt  # noqa: E402
import baton_memory_port as bmp  # noqa: E402


class ConvoSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = pathlib.Path(self.tmp.name) / "convo.sqlite3"
        self._disc = bt.discover_sessions
        self._load = bt.load_transcript
        self.sessions = [
            bt.SessionDescriptor(tool="claude", session_id="s1", cwd="/x", title="T1",
                                 updated_at="2026-12-18T00:00:00Z", source_path="/x/s1.jsonl"),
            bt.SessionDescriptor(tool="codex", session_id="s2", cwd="/y", title="T2",
                                 updated_at="2026-12-17T00:00:00Z", source_path="/y/s2.jsonl"),
        ]

        def fake_disc(*a, **k):
            return list(self.sessions)

        def fake_load(tool, sid, *a, **k):
            text = "记忆系统迁移 discussion about Chat Memo" if sid == "s1" else "codex unrelated text"
            return bt.CanonicalTranscript(
                tool=tool, session_id=sid, cwd="/", source_path="", title="T", updated_at="",
                loss=bt.LossAccounting(omitted_attachments=2 if sid == "s1" else 0),
                turns=[
                    bt.CanonicalTurn(turn=1, role="user", ts="2026-12-18T00:00:00Z",
                                     tool_source=tool, text=text),
                    bt.CanonicalTurn(turn=2, role="assistant", ts="2026-12-18T00:00:01Z",
                                     tool_source=tool, text="reply " + text),
                ])

        bt.discover_sessions = fake_disc
        bt.load_transcript = fake_load

    def tearDown(self):
        bt.discover_sessions = self._disc
        bt.load_transcript = self._load
        self.tmp.cleanup()

    def test_build_search_and_ingestion_events(self):
        r = bcs.build_index(db=self.db)
        self.assertEqual(r["indexed"], 2)
        self.assertEqual(r["turns"], 4)
        self.assertTrue(r["batch_id"].startswith("cb_"))
        self.assertEqual(r["ingestions"], 2)

        res = bcs.search("记忆系统", db=self.db)
        self.assertEqual(res["mode"], "fts")
        self.assertGreaterEqual(len(res["hits"]), 1)
        self.assertEqual(res["hits"][0]["tool"], "claude")
        self.assertIn("记忆系统", res["hits"][0]["snippet"])

        res2 = bcs.search("记", db=self.db)  # <3 chars -> LIKE fallback
        self.assertEqual(res2["mode"], "like")
        self.assertGreaterEqual(len(res2["hits"]), 1)

        st = bcs.stats(db=self.db)
        self.assertEqual(st["ingestions"], 2)
        self.assertEqual(st["attachments"], 2)
        self.assertEqual(st["ingest_batches"], 1)

        # incremental: nothing changed -> nothing re-indexed
        r2 = bcs.build_index(db=self.db)
        self.assertEqual(r2["indexed"], 0)

    def test_multi_word_and_miss_falls_back_to_or(self):
        bcs.build_index(db=self.db)

        res = bcs.search("记忆系统 没有的词xyz", db=self.db)
        self.assertEqual(res["mode"], "fts-or")
        self.assertGreaterEqual(len(res["hits"]), 1)

        # single unknown term -> plain fts, no hits (no OR retry for one word)
        res2 = bcs.search("完全不存在的词组xyz", db=self.db)
        self.assertEqual(res2["mode"], "fts")
        self.assertEqual(res2["hits"], [])

    def test_recent(self):
        bcs.build_index(db=self.db)
        rows = bcs.recent(db=self.db, days=0, limit=10)
        self.assertEqual(rows[0]["tool"], "claude")  # newer updated_at first

    def test_export_jsonl_md_and_filtered(self):
        bcs.build_index(db=self.db)
        out = pathlib.Path(self.tmp.name) / "out.jsonl"
        info = bcs.export(path=out, db=self.db)
        self.assertEqual(info["sessions"], 2)
        lines = out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("记忆系统", lines[0])

        md = pathlib.Path(self.tmp.name) / "out.md"
        bcs.export(path=md, db=self.db, fmt="md")
        self.assertTrue(md.read_text(encoding="utf-8").startswith("# Baton conversation export"))

        only = pathlib.Path(self.tmp.name) / "only.jsonl"
        info3 = bcs.export(path=only, db=self.db, session_keys=["claude:s1"])
        self.assertEqual(info3["sessions"], 1)


class RecallLedgerTests(unittest.TestCase):
    def test_ledger_records_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = object.__new__(bmp.MemoryPort)
            port.store = types.SimpleNamespace(root=pathlib.Path(tmp))
            port._recall_impl = lambda *a, **k: [{"memory_key": "k1"}]
            out = port.recall("hello")
            self.assertEqual(out, [{"memory_key": "k1"}])
            st = bmp.recall_ledger_stats(port.store, days=30)
            self.assertEqual(st["total"], 1)
            self.assertEqual(st["with_hits"], 1)
            self.assertEqual(st["top_queries"][0][0], "hello")

    def test_ledger_records_failure_and_reraises(self):
        with tempfile.TemporaryDirectory() as tmp:
            port = object.__new__(bmp.MemoryPort)
            port.store = types.SimpleNamespace(root=pathlib.Path(tmp))

            def boom(*a, **k):
                raise RuntimeError("nope")

            port._recall_impl = boom
            with self.assertRaises(RuntimeError):
                port.recall("bad")
            st = bmp.recall_ledger_stats(port.store, days=30)
            self.assertEqual(st["total"], 1)
            self.assertEqual(st["ok"], 0)

class DoctorConvoIndexWarningTests(unittest.TestCase):
    def test_doctor_warns_when_conversation_index_is_missing(self):
        from unittest import mock
        import baton_core

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "baton-home"
            store = baton_core.Store(root)
            env = {"AGENT_BATON_HOME": str(root),
                   "BATON_CONVO_DB": str(root / "convo-index.sqlite3")}
            with mock.patch.dict(os.environ, env):
                notes = store.doctor_warnings()
            self.assertTrue(any("conversation search index not built yet" in n for n in notes), notes)


if __name__ == "__main__":
    unittest.main()

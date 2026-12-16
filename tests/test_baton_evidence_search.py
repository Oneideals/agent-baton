"""Exercise the production search gates against temporary, synthetic memories."""
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from baton_core import Store
import baton_semantic as semantic
from service_test_support import identities


class EvidenceSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="baton-evidence-search-")
        self.addCleanup(tmp.cleanup)
        self.project = pathlib.Path(tmp.name) / "project"
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
        self.store = Store(pathlib.Path(tmp.name) / "state")
        client = mock.patch.object(semantic, "Client", autospec=True)
        self.backend = client.start().return_value
        self.addCleanup(client.stop)
        semantic.manage(self.store, "configure", project=self.project,
                        endpoint="http://127.0.0.1:18888", enabled=True)

    def sync(self, notes):
        events = [self.store.remember("test", key, "lesson", text, project=self.project)
                  for key, text in notes]
        semantic.manage(self.store, "sync", project=self.project)
        self.backend.recall.return_value = [
            {"metadata": {"baton_source_id": event["id"]}, "scores": {"final": 1 - i / 100},
             "text": "Redis timeout=99 s."} for i, event in enumerate(events)]
        return events

    def test_unrelated_ambiguous_and_retracted_values_never_answer(self):
        self.sync([("Redis", "Postgres 超时时间为 30 秒。"),
                   ("cache", "Redis is active. Postgres timeout=30 s."),
                   ("minutes", "Redis timeout=10 min or 20 min."),
                   ("hours", "Redis timeout=1 h to 2 h."),
                   ("range", "Redis 超时为 1 分钟到 2 分钟。"),
                   ("obsolete", "Redis 超时为 2 分钟，已废弃。"),
                   ("incorrect", "Redis timeout=2 s is wrong.")])
        for query in ["Redis 的超时时间是多少？", "What is the Redis timeout?"]:
            for hybrid in (False, True):
                with self.subTest(query=query, hybrid=hybrid):
                    result = semantic.search(self.store, query, project=self.project,
                                             semantic=hybrid, evidence=not hybrid)
                    self.assertEqual(result["memories"], [])
                    self.assertEqual(result["retrieval"]["evidence_status"], "missing")
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
                    self.assertEqual(result["retrieval"]["proofs"], [])
        self.backend.recall.assert_not_called()

    def test_only_matching_canonical_fact_survives_higher_ranked_candidates(self):
        events = self.sync([("wrong", "Redis 已启动。Postgres 超时时间为 30 秒。"),
                            ("range", "Redis timeout=1 h to 2 h."),
                            ("obsolete", "Redis timeout=10 min is wrong."),
                            ("current", "Redis 的超时时间为 500 毫秒。")])
        good = events[-1]
        result = semantic.search(self.store, "What is the Redis timeout?", project=self.project, semantic=True)
        self.backend.recall.assert_called_once()
        # The service records its own source, so compare identity rather than
        # the write-time tool/verified/files envelope.
        self.assertEqual(identities(result["memories"]), identities([good]))
        details = result["retrieval"]
        self.assertEqual(details["mode"], "hybrid")
        self.assertTrue(details["answer_sufficient"])
        self.assertEqual(details["evidence_status"], "supported")
        proof, = details["proofs"]
        self.assertEqual((proof["source_id"], proof["value"], proof["unit"]), (good["id"], "0.5", "seconds"))
        self.assertEqual(proof["quote"], good["summary"][proof["start"]:proof["end"]])

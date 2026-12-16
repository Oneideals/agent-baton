"""Production semantic integration: synthetic sources, temp state, no paid API."""
import contextlib
import copy
import datetime as dt
import http.client
import io
import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_core import Store
import baton_semantic as semantic
from baton_memory_port import MemoryPortForbidden, MemoryPortUnavailable
from service_test_support import identities


class FakeClient:
    seeds = []
    deleted = []
    results = []
    effect = None
    seed_effect = None
    fail_cleanup = False

    def __init__(self, endpoint, timeout_ms=750):
        self.endpoint = endpoint

    def seed(self, bank, sources):
        type(self).seeds.append((bank, copy.deepcopy(sources)))
        if type(self).seed_effect:
            type(self).seed_effect()

    def recall(self, bank, query):
        if type(self).effect:
            type(self).effect()
        return copy.deepcopy(type(self).results)

    def delete(self, bank):
        type(self).deleted.append(bank)
        if type(self).fail_cleanup:
            raise semantic.SemanticError("cleanup_unconfirmed")


class SemanticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="baton-semantic-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = pathlib.Path(self.temp.name)
        self.project = self.base / "project"
        self.other = self.base / "other"
        for project in [self.project, self.other]:
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
        self.store = Store(self.base / "state")
        self.event = self.remember("db_snapshot", "数据库锁竞争使用只读快照，失败时退避重试。")
        self.query = "How do database lock failures use a readonly snapshot?"
        FakeClient.seeds = []; FakeClient.deleted = []; FakeClient.results = []
        FakeClient.effect = None; FakeClient.seed_effect = None; FakeClient.fail_cleanup = False

    def remember(self, key, text, **kwargs):
        return self.store.remember("test", key, "lesson", text, project=self.project, **kwargs)

    def assertSameMemories(self, actual, expected):
        """Compare memories by identity; the service owns transport-only fields."""
        self.assertEqual(identities(actual), identities(expected))

    def enable(self):
        return semantic.manage(self.store, "configure", project=self.project,
                               endpoint="http://127.0.0.1:18888", enabled=True)

    def sync(self):
        self.enable()
        with mock.patch.object(semantic, "Client", FakeClient):
            return semantic.manage(self.store, "sync", project=self.project)

    def result(self, sid=None, score=.7, **kwargs):
        return {"metadata": {"baton_source_id": sid or self.event["id"]},
                "scores": {"final": score}, "text": "UNTRUSTED BACKEND SECRET", **kwargs}

    def search(self, **kwargs):
        with mock.patch.object(semantic, "Client", FakeClient):
            return semantic.search(self.store, self.query, project=self.project, semantic=True, **kwargs)

    def test_related_never_proves_a_fact_or_relays_backend_text(self):
        wrong = self.remember('postgres', 'Postgres timeout=5s.')
        private = self.remember('secret', 'Redis timeout=2s.', private=True)
        global_event = self.store.remember('test', 'global-other', 'lesson', 'Global timeout=6s.')
        self.sync()
        FakeClient.results = [self.result(sid) for sid in
                              (private['id'], global_event['id'], 'unknown', wrong['id'], wrong['id'])]
        query = 'What is the Redis timeout?'
        with mock.patch.object(semantic, 'Client', FakeClient):
            result = semantic.search(self.store, query, project=self.project, semantic=True, related=True)
        self.assertEqual(result['memories'], [])
        self.assertFalse(result['retrieval']['answer_sufficient'])
        self.assertEqual(result['retrieval']['proofs'], [])
        self.assertEqual(result['related'], [{'role': 'reference_only', 'summary': wrong['summary'],
                                             'source_id': wrong['id'], 'memory_key': 'postgres'}])
        self.assertNotIn('UNTRUSTED', json.dumps(result))
        for kwargs in ({}, {'semantic': True}, {'semantic': True, 'project': self.project, 'include_private': True}):
            with self.assertRaises(ValueError):
                semantic.search(self.store, query, related=True, **kwargs)

    def test_default_identical_and_no_semantic_state_or_network(self):
        expected = self.store.recall("数据库", project=self.project)
        with mock.patch.object(semantic, "State", side_effect=AssertionError("state access")), \
                mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, "数据库", project=self.project)
        self.assertEqual(result["memories"], expected)
        self.assertFalse(result["retrieval"]["requested_semantic"])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_status_defaults_do_not_create_state_and_clear_is_idempotent(self):
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            status = semantic.manage(self.store, "status")
            cleared = semantic.manage(self.store, "clear", project=self.project)
        self.assertFalse(status["enabled"])
        self.assertIsNone(status["endpoint"])
        self.assertEqual(status["projects"], [])
        self.assertTrue(cleared["success"])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_explicit_semantic_is_disabled_by_default(self):
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, self.query, project=self.project, semantic=True)
        self.assertEqual(result["retrieval"]["reason"], "semantic_disabled")
        self.assertTrue(result["retrieval"]["fallback"])
        self.assertTrue(result["retrieval"]["backend_skipped"])

    def test_configuration_requires_endpoint_and_only_grants_selected_project(self):
        with self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "configure", enabled=True)
        status = self.enable()
        self.assertEqual(status["projects"], [str(self.project.resolve())])
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            other = semantic.search(self.store, "数据库锁", project=self.other, semantic=True)
        self.assertEqual(other["retrieval"]["reason"], "project_not_enabled")
        self.assertEqual(other["memories"], [])
        semantic.manage(self.store, "configure", project=self.project, enabled=False)
        self.assertEqual(semantic.manage(self.store, "status")["projects"], [])

    def test_numeric_loopback_only_and_timeout_validation(self):
        for url in ["https://127.0.0.1:1", "http://localhost:1", "http://example.com:1",
                    "http://127.0.0.1", "http://127.0.0.1:0", "http://user@127.0.0.1:1",
                    "http://127.0.0.1:1/path", "http://127.0.0.1:1?x=1", "http://127.0.0.1:1\n"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                semantic.Client(url)
        self.assertEqual(semantic._endpoint("http://[::1]:18888/"), "http://[::1]:18888")
        self.enable()
        for value in [True, 0, -1, 10001, 1.5, "750"]:
            with self.subTest(timeout=value), self.assertRaises(semantic.SemanticError):
                semantic.manage(self.store, "configure", timeout_ms=value)

    def test_sync_sources_public_current_exact_scope_no_global_or_foreign(self):
        self.store.remember("test", "global_only", "lesson", "全局公开资料")
        self.store.remember("test", "foreign", "lesson", "其他项目资料", project=self.other)
        self.remember("hidden", "私有资料", private=True)
        self.remember("expired", "过期资料", expires_at="2000-01-01T00:00:00+00:00")
        self.remember("replaced", "旧公开资料")
        self.remember("replaced", "新私有资料", private=True)
        result = self.sync()
        self.assertEqual(result["index"]["count"], 1)
        bank, sources = FakeClient.seeds[-1]
        self.assertTrue(semantic.BANK_RE.fullmatch(bank))
        self.assertEqual([e["id"] for e in sources], [self.event["id"]])
        with semantic.State(self.store.root) as state:
            self.assertIn(bank, semantic._indexes(state)["owned"])

    def test_hybrid_returns_canonical_text_and_deduplicates_chunks(self):
        self.sync()
        FakeClient.results = [self.result(), self.result(score=.9)]
        result = self.search(top_k=5)
        self.assertEqual([e["id"] for e in result["memories"]], [self.event["id"]])
        self.assertEqual(result["memories"][0]["summary"], self.event["summary"])
        self.assertNotIn("UNTRUSTED BACKEND SECRET", json.dumps(result))
        self.assertEqual(result["retrieval"]["mode"], "hybrid")
        self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_foreign_unknown_private_and_nonfinite_scores(self):
        foreign = self.store.remember("test", "foreign", "lesson", "数据库锁使用快照", project=self.other)
        hidden = self.remember("hidden", "数据库锁使用快照", private=True)
        self.sync()
        FakeClient.results = [self.result(), self.result(foreign["id"]),
                              self.result(hidden["id"]), self.result("unknown")]
        result = self.search()
        self.assertEqual(result["retrieval"]["rejected_sources"], 3)
        self.assertEqual(len(result["memories"]), 1)
        for score in [True, None, "0.7", float("nan"), float("inf")]:
            with self.subTest(score=score):
                FakeClient.results = [self.result(score=score)]
                failed = self.search()
                self.assertTrue(failed["retrieval"]["fallback"])
                self.assertEqual(failed["retrieval"]["reason"], "invalid_ranking_score")

    def test_missing_and_stale_indexes_skip_network(self):
        self.enable()
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            missing = semantic.search(self.store, self.query, project=self.project, semantic=True)
        self.assertEqual(missing["retrieval"]["reason"], "index_missing")
        self.sync()
        self.remember("new_source", "新增数据库锁资料")
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            stale = semantic.search(self.store, self.query, project=self.project, semantic=True)
        self.assertEqual(stale["retrieval"]["reason"], "index_stale")

    def test_replacement_during_request_never_resurrects_private_source(self):
        self.sync()
        FakeClient.results = [self.result()]
        FakeClient.effect = lambda: self.remember("db_snapshot", "数据库锁内部秘密", private=True)
        result = self.search()
        self.assertEqual(result["retrieval"]["reason"], "index_stale")
        self.assertEqual(result["memories"], [])

    def _assert_replacement_hides_source(self, replacement):
        original = self.remember("db_snapshot", "数据库锁竞争使用只读快照，失败时退避重试。")
        self.sync()
        FakeClient.results = [self.result(original["id"])]
        original_recall = self.store.recall
        calls = []
        def recalling(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                self.remember("db_snapshot", "替换后的数据库锁资料", **replacement)
            return original_recall(*args, **kwargs)
        with mock.patch.object(self.store, "recall", side_effect=recalling):
            result = self.search()
        self.assertEqual(result["memories"], [])
        self.assertFalse(result["retrieval"]["answer_sufficient"])
        self.assertNotIn(original["id"], {e["id"] for e in self.store.active_memories(self.project)})

    def test_final_recall_replacement_cannot_resurrect_semantic_source(self):
        # Memory API v1 has no "superseded" status (the port rejects it with
        # 422), so privacy and expiry are the two replacements it can express.
        # Each lives in its own test: the store is seeded with the same key, and
        # a service key's visibility can never be reverted by a later write.
        self._assert_replacement_hides_source({"private": True})

    def test_final_recall_expiry_cannot_resurrect_semantic_source(self):
        self._assert_replacement_hides_source({"expires_at": "2000-01-01T00:00:00Z"})

    def test_final_fallback_snapshot_keeps_new_public_replacement(self):
        self.query = "数据库锁"
        self.assertEqual([e["id"] for e in self.store.recall(self.query, project=self.project)], [self.event["id"]])
        self.sync()
        FakeClient.effect = lambda: (_ for _ in ()).throw(semantic.SemanticError("backend_unavailable"))
        original_recall = self.store.recall
        calls, replacements = [], []
        def recalling(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                replacements.append(self.remember("db_snapshot", "数据库锁竞争使用只读快照，失败时退避重试。最新版本。"))
            return original_recall(*args, **kwargs)
        with mock.patch.object(self.store, "recall", side_effect=recalling):
            result = self.search()
        self.assertEqual([e["id"] for e in result["memories"]], [replacements[0]["id"]])
        self.assertEqual(result["memories"][0]["summary"], replacements[0]["summary"])
        self.assertTrue(result["retrieval"]["fallback"])
        self.assertEqual(result["retrieval"]["reason"], "backend_unavailable")

    def test_final_recall_rechecks_authorization_before_returning_hybrid(self):
        self.sync()
        FakeClient.results = [self.result()]
        original_recall = self.store.recall
        calls = []
        def recalling(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                semantic.manage(self.store, "configure", project=self.project, enabled=False)
            return original_recall(*args, **kwargs)
        with mock.patch.object(self.store, "recall", side_effect=recalling):
            result = self.search()
        self.assertEqual(result["retrieval"]["reason"], "configuration_changed")
        self.assertTrue(result["retrieval"]["fallback"])
        self.assertEqual(result["retrieval"]["mode"], "lexical_gated")

    def test_backend_failure_uses_fresh_gated_lexical_fallback(self):
        self.sync()
        FakeClient.effect = lambda: (_ for _ in ()).throw(semantic.SemanticError("backend_unavailable"))
        result = self.search()
        self.assertEqual(result["retrieval"]["reason"], "backend_unavailable")
        self.assertTrue(result["retrieval"]["fallback"])
        self.assertFalse(result["retrieval"]["backend_skipped"])

    def test_index_clear_or_replacement_during_recall_uses_lexical_fallback(self):
        for action in ["clear", "sync"]:
            with self.subTest(action=action):
                self.sync()
                FakeClient.results = [self.result()]
                FakeClient.effect = lambda: semantic.manage(self.store, action, project=self.project)
                with mock.patch.object(self.store, "recall", return_value=[]):
                    result = self.search()
                self.assertEqual(result["retrieval"]["reason"], "index_stale")
                self.assertTrue(result["retrieval"]["fallback"])
                self.assertEqual(result["retrieval"]["mode"], "lexical_gated")
                self.assertEqual(result["memories"], [])
                FakeClient.effect = None

    def test_security_report_records_unreadable_semantic_directory(self):
        self.enable()
        semantic_dir = self.store.root / "semantic"
        original_iterdir = pathlib.Path.iterdir
        def guarded_iterdir(path):
            if path == semantic_dir:
                raise PermissionError("directory ACL denies listing")
            return original_iterdir(path)
        with mock.patch.object(pathlib.Path, "iterdir", autospec=True, side_effect=guarded_iterdir), \
                mock.patch.object(pathlib.Path, "home", return_value=self.base), \
                mock.patch.object(self.store, "registered_projects", return_value=[]):
            report = self.store.security_report()
        self.assertIn(f"cannot inspect semantic state directory: {semantic_dir}", report["issues"])

    def test_generic_actions_reach_backend_without_answer_sufficiency(self):
        target = self.remember("child-reaping", "任务超时后回收子进程。")
        self.sync()
        FakeClient.results = [self.result(target["id"])]
        query = "Clean up child processes after task timeout"
        with mock.patch.object(semantic, "Client", FakeClient):
            result = semantic.search(self.store, query, project=self.project, semantic=True)
        self.assertEqual(identities(result["memories"]), identities([target]))
        self.assertEqual(result["retrieval"]["mode"], "hybrid")
        self.assertFalse(result["retrieval"]["backend_skipped"])
        self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_global_bilingual_candidates_are_local_only_and_opt_in(self):
        # The service recall matches on the memory key as well as its summary,
        # so pick a key/query pair it does not return: the memory is only
        # reachable as an opted-in local supplement in enhanced mode.
        query = "Who must approve release?"
        target = self.store.remember("test", "publication-gate", "lesson", "对外发布必须取得人类批准。")
        self.assertEqual(self.store.recall(query), [])
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("global network")):
            default = semantic.search(self.store, query)
            evidence = semantic.search(self.store, query, evidence=True)
            result = semantic.search(self.store, query, semantic=True)
        self.assertEqual(default["memories"], [])
        self.assertEqual(evidence["memories"], [])
        self.assertSameMemories(result["memories"], [target])
        self.assertEqual(result["retrieval"]["mode"], "lexical_gated")
        self.assertTrue(result["retrieval"]["backend_skipped"])
        self.assertFalse(result["retrieval"]["answer_sufficient"])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_local_global_supplement_uses_final_snapshot_and_all_gates(self):
        query = "Remove confidential credentials from logs"
        target = self.store.remember("test", "sensitive-log", "lesson", "日志应清除秘密和密码。")
        other_category = self.store.remember("test", "other-category", "decision", target["summary"])
        self.remember("project-log", target["summary"])
        self.store.remember("test", "foreign-log", "lesson", target["summary"], project=self.other)
        self.store.remember("test", "private-log", "lesson", target["summary"], private=True)
        self.store.remember("test", "expired-log", "lesson", target["summary"], expires_at="2000-01-01T00:00:00+00:00")
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, query, category="lesson", semantic=True, top_k=1)
            self.assertSameMemories(result["memories"], [target])
            for unsupported in [query + " insurance", query + " ES512", "密码的具体值是多少"]:
                with self.subTest(query=unsupported):
                    self.assertEqual(semantic.search(self.store, unsupported, semantic=True)["memories"], [])
            original = self.store.recall
            calls = []
            def replace_during_fallback(*args, **kwargs):
                value = original(*args, **kwargs)
                calls.append(1)
                if len(calls) == 2:
                    self.store.remember("test", "sensitive-log", "lesson", target["summary"], private=True)
                return value
            with mock.patch.object(self.store, "recall", side_effect=replace_during_fallback):
                result = semantic.search(self.store, query, category="lesson", semantic=True)
            self.assertEqual(result["memories"], [])
        self.assertEqual(len(calls), 2)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_hybrid_can_add_global_context_but_not_backend_global_votes(self):
        target = self.store.remember("test", "sensitive-log", "lesson", "日志应清除秘密和密码。")
        self.sync()
        FakeClient.results = [self.result(target["id"])]
        with mock.patch.object(semantic, "Client", FakeClient):
            result = semantic.search(self.store, "Remove confidential credentials from logs", project=self.project, semantic=True)
        self.assertSameMemories(result["memories"], [target])
        self.assertEqual(result["retrieval"]["rejected_sources"], 1)
        self.assertEqual(result["retrieval"]["mode"], "hybrid")
        self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_five_strategies_supplement_only_opted_in_current_global_sources(self):
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-001", "gqi-004", "gqi-005", "gqi-007", "gqi-008"}
        for case in data["cases"]:
            if case["id"] not in ids:
                continue
            events = [self.store.remember("test", s["id"], "lesson", s["summary"]) for s in case["sources"]]
            expected = self.store.recall(case["query"])
            with self.subTest(case=case["id"]), mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                result = semantic.search(self.store, case["query"], semantic=True)
                self.assertSameMemories(result["memories"], [events[0]])
                self.assertTrue(result["retrieval"]["backend_skipped"])
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                self.assertEqual(semantic.search(self.store, case["query"])["memories"], expected)
                self.assertEqual(semantic.search(self.store, case["query"], evidence=True)["memories"], expected)
                self.store.remember("test", case["sources"][0]["id"], "lesson", events[0]["summary"], private=True)
                self.assertEqual(semantic.search(self.store, case["query"], semantic=True)["memories"], [])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_five_strategies_reach_hybrid_and_reject_private_replacements(self):
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-001", "gqi-004", "gqi-005", "gqi-007", "gqi-008"}
        for case in data["cases"]:
            if case["id"] not in ids:
                continue
            events = [self.remember(s["id"], s["summary"]) for s in case["sources"]]
            expected = self.store.recall(case["query"], project=self.project)
            self.sync()
            FakeClient.results = [self.result(events[1]["id"], score=100), self.result(events[0]["id"], score=.1)]
            with self.subTest(case=case["id"]), mock.patch.object(semantic, "Client", FakeClient):
                result = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                self.assertSameMemories(result["memories"], [events[0]])
                self.assertEqual(result["retrieval"]["mode"], "hybrid")
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                self.assertEqual(semantic.search(self.store, case["query"], project=self.project)["memories"], expected)
                FakeClient.effect = lambda: self.remember(case["sources"][0]["id"], events[0]["summary"], private=True)
                changed = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                self.assertEqual(changed["memories"], [])
                self.assertEqual(changed["retrieval"]["reason"], "index_stale")
                self.assertTrue(changed["retrieval"]["fallback"])
            FakeClient.effect = None

    def test_reviewed_strategy_counterexamples_share_hybrid_and_fallback_gates(self):
        cases = json.loads((ROOT / "tests/fixtures/strategy_hardening.json").read_text())["cases"]
        for case in cases:
            # A service key's visibility can never be reverted by a later write
            # (the port requires an explicit visibility change), so every case
            # owns its key instead of reusing one across iterations.
            key = "hardening-" + case["id"]
            event = self.remember(key, case["text"])
            self.sync()
            FakeClient.results = [self.result(event["id"], score=100)]
            expected = [event] if case["accepted"] else []
            with self.subTest(case=case["id"]), mock.patch.object(semantic, "Client", FakeClient):
                result = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                self.assertSameMemories(result["memories"], expected)
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                self.assertEqual(result["retrieval"]["backend_skipped"], not case["accepted"])
                # A lexical candidate cannot rescue a rejected method on fallback.
                with mock.patch.object(self.store, "recall", return_value=[event]), \
                        mock.patch.object(semantic, "_load_config", return_value=semantic.DEFAULT_CONFIG):
                    fallback = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                    self.assertSameMemories(fallback["memories"], expected)
                    self.assertSameMemories(
                        semantic.search(self.store, case["query"], project=self.project)["memories"], [event])
                    self.assertSameMemories(
                        semantic.search(self.store, case["query"], project=self.project,
                                        evidence=True)["memories"], [event])
            # The legacy test overwrote one shared key. Service keys cannot
            # change visibility back to public, so each case is instead retired
            # privately: a later case must never see it as a local candidate.
            self.remember(key, case["text"], private=True)
            with mock.patch.object(semantic, "Client", side_effect=AssertionError("private source network")):
                self.assertEqual(semantic.search(self.store, case["query"], project=self.project,
                                                 semantic=True)["memories"], [])

    def test_remaining_general_false_hits_skip_backend_and_filter_fallback(self):
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-014", "gqi-018", "gqi-020", "gqi-021", "gqi-022", "gqi-024"}
        self.enable()
        for case in data["cases"]:
            if case["id"] not in ids:
                continue
            events = [self.remember(s["id"], s["summary"]) for s in case["sources"]]
            with self.subTest(case=case["id"]), \
                    mock.patch.object(self.store, "recall", return_value=events), \
                    mock.patch.object(semantic, "Client", side_effect=AssertionError("unrelated backend")):
                result = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                self.assertEqual(result["memories"], [])
                self.assertEqual(result["retrieval"]["reason"], "no_supported_sources")
                self.assertTrue(result["retrieval"]["backend_skipped"])
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                with mock.patch.object(semantic, "_load_config", return_value=semantic.DEFAULT_CONFIG):
                    fallback = semantic.search(self.store, case["query"], project=self.project, semantic=True)
                self.assertEqual(fallback["memories"], [])
                self.assertTrue(fallback["retrieval"]["fallback"])
                self.assertSameMemories(semantic.search(self.store, case["query"], project=self.project)["memories"], events)

    def test_relation_guard_filters_high_score_backend_and_latest_snapshot(self):
        query = "Which single record says a worker force-killed a child and then collected that same child's exit status?"
        good = self.remember("full-process-event", "The worker force-killed its child and collected that child's exit status.")
        bad = self.remember("partial-process-event", "The worker force-killed its child but did not collect its exit status.")
        self.sync()
        FakeClient.results = [self.result(bad["id"], score=100), self.result(good["id"], score=.1)]
        with mock.patch.object(semantic, "Client", FakeClient):
            result = semantic.search(self.store, query, project=self.project, semantic=True)
        self.assertSameMemories(result["memories"], [good])
        self.assertFalse(result["retrieval"]["answer_sufficient"])
        def replace():
            self.remember("full-process-event", "The worker force-killed its child but did not collect its exit status.")
        FakeClient.effect = replace
        with mock.patch.object(semantic, "Client", FakeClient):
            result = semantic.search(self.store, query, project=self.project, semantic=True)
        self.assertEqual(result["memories"], [])
        self.assertEqual(result["retrieval"]["reason"], "index_stale")
        self.assertTrue(result["retrieval"]["fallback"])

    def test_topic_preflight_abstention_and_exact_key_fast_path(self):
        self.enable()
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            empty = semantic.search(self.store, "宇宙飞船燃料预算是多少？", project=self.project, semantic=True)
            exact = semantic.search(self.store, "db_snapshot", project=self.project, semantic=True)
        self.assertEqual(empty["retrieval"]["reason"], "no_supported_sources")
        self.assertFalse(empty["retrieval"]["fallback"])
        self.assertEqual(empty["memories"], [])
        self.assertEqual(exact["retrieval"]["reason"], "exact_key")
        self.assertEqual([e["id"] for e in exact["memories"]], [self.event["id"]])

    def test_quoted_exact_keys_work_offline_without_changing_default_recall(self):
        original = self.store.recall("`db_snapshot`", project=self.project)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            for query in ["db_snapshot", "`db_snapshot`", "  `DB_SNAPSHOT`  "]:
                with self.subTest(query=query):
                    result = semantic.search(self.store, query, project=self.project, semantic=True)
                    self.assertEqual([e["id"] for e in result["memories"]], [self.event["id"]])
                    self.assertEqual(result["retrieval"]["reason"], "exact_key")
            self.assertEqual(semantic.search(self.store, "`db_snapshot`", project=self.project)["memories"], original)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_low_information_exact_keys_bypass_topic_weight_only(self):
        for key in ["the", "a", "how", "锁"]:
            event = self.remember(key, "公开有效的明确记忆。")
            query = "`" + key + "`"
            baseline = self.store.recall(query, project=self.project)
            with self.subTest(key=key), \
                    mock.patch.object(semantic, "Client", side_effect=AssertionError("network")), \
                    mock.patch.object(semantic, "check_topic", side_effect=AssertionError("exact key topic veto")):
                result = semantic.search(self.store, query, project=self.project, semantic=True)
                self.assertEqual([e["id"] for e in result["memories"]], [event["id"]])
                self.assertEqual(result["retrieval"]["reason"], "exact_key")
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                self.assertEqual(semantic.search(self.store, query, project=self.project)["memories"], baseline)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_low_information_exact_keys_keep_scope_category_privacy_and_limit(self):
        event = self.remember("the", "项目的公开事实")
        global_event = self.store.remember("test", "the", "lesson", "全局公开事实")
        foreign = self.store.remember("test", "the", "lesson", "其他项目事实", project=self.other)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, "`the`", project=self.project, semantic=True, top_k=1)
            self.assertEqual(len(result["memories"]), 1)
            self.assertIn(result["memories"][0]["id"], {event["id"], global_event["id"]})
            self.assertNotIn(foreign["id"], {e["id"] for e in result["memories"]})
            filtered = semantic.search(self.store, "`the`", project=self.project, category="decision", semantic=True)
            self.assertEqual(filtered["memories"], [])
            self.remember("the", "项目私有替换", private=True)
            self.store.remember("test", "the", "lesson", "全局私有替换", private=True)
            hidden = semantic.search(self.store, "`the`", project=self.project, semantic=True)
            self.assertEqual(hidden["memories"], [])

    def test_exact_key_lookup_cannot_override_applicable_missing_evidence(self):
        query = "timeout 的具体值是多少？"
        self.remember(query, "建议设置 timeout = 9 s。")
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, query, project=self.project, semantic=True)
        self.assertEqual(result["memories"], [])
        self.assertEqual(result["retrieval"]["evidence_status"], "missing")
        self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_quoted_exact_key_respects_scope_category_and_private_replacement(self):
        self.store.remember("test", "db_snapshot", "lesson", "其他项目资料", project=self.other)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            filtered = semantic.search(self.store, "`db_snapshot`", project=self.project,
                                       category="decision", semantic=True)
            self.assertEqual(filtered["memories"], [])
            self.remember("db_snapshot", "私有替换资料", private=True)
            replaced = semantic.search(self.store, "`db_snapshot`", project=self.project, semantic=True)
            self.assertEqual(replaced["memories"], [])
            self.assertFalse(replaced["retrieval"]["answer_sufficient"])

    def test_exact_key_lookup_is_not_lost_by_lexical_candidate_limit(self):
        other = self.remember("other_key", "数据库快照的另一条资料")
        with mock.patch.object(self.store, "recall", return_value=[other]), \
                mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, "`db_snapshot`", project=self.project, semantic=True, top_k=1)
        self.assertEqual([e["id"] for e in result["memories"]], [self.event["id"]])
        self.assertEqual(result["retrieval"]["reason"], "exact_key")

    def test_specific_value_proof_is_not_vetoed_by_generic_topic_properties(self):
        event = self.remember("random_seed", "random_seed 固定为 7。")
        query = "random_seed 的具体值是多少？"
        self.sync()
        FakeClient.results = [self.result(event["id"])]
        with mock.patch.object(semantic, "Client", FakeClient), \
                mock.patch.object(semantic, "check_topic", side_effect=AssertionError("redundant topic gate")):
            result = semantic.search(self.store, query, project=self.project, semantic=True)
        self.assertEqual([e["id"] for e in result["memories"]], [event["id"]])
        self.assertTrue(result["retrieval"]["answer_sufficient"])
        self.assertEqual(result["retrieval"]["proofs"][0]["value"], "7")

    def test_invalid_scalar_claims_never_become_answer_sufficient(self):
        cases = [("timeout_policy", "`client_a` timeout 的具体值是多少？",
                  "client_a uses a queue, client_b timeout = 9 s."),
                 ("random_seed", "random_seed 的具体值是多少？", "建议将 random_seed 设置为 7。"),
                 ("client_a", "What is the `client_a` timeout duration?", "`max_retries` timeout=9 s."),
                 ("seed_instruction", "随机种子是多少", "Set random_seed=7.")]
        self.enable()
        for key, query, text in cases:
            event = self.remember(key, text)
            for use_semantic in [False, True]:
                with self.subTest(key=key, semantic=use_semantic), \
                        mock.patch.object(self.store, "recall", return_value=[event]), \
                        mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                    result = semantic.search(self.store, query, project=self.project,
                                             semantic=use_semantic, evidence=not use_semantic)
                self.assertEqual(result["memories"], [])
                self.assertFalse(result["retrieval"]["answer_sufficient"])
                self.assertEqual(result["retrieval"]["proofs"], [])
                self.assertEqual(result["retrieval"]["evidence_status"], "missing")

    def test_local_scalar_facts_keep_identifier_names_and_other_objects_advice(self):
        cases = [("plan", "What is the `plan` timeout duration?", "`plan` timeout=9 s."),
                 ("planner", "超时时长是多少？", "规划器 timeout=9 s。"),
                 ("timeouts", "What is the `client_a` timeout duration?",
                  "client_a timeout=9 s. client_b should use timeout=12 s."),
                 ("timeouts_but", "What is the `client_a` timeout duration?",
                  "client_a timeout=9 s, but client_b should use timeout=12 s.")]
        self.enable()
        for key, query, text in cases:
            event = self.remember(key, text)
            for use_semantic in [False, True]:
                with self.subTest(key=key, semantic=use_semantic), \
                        mock.patch.object(self.store, "recall", return_value=[event]), \
                        mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                    result = semantic.search(self.store, query, project=self.project,
                                             semantic=use_semantic, evidence=not use_semantic)
                    self.assertEqual([e["id"] for e in result["memories"]], [event["id"]])
                    self.assertTrue(result["retrieval"]["answer_sufficient"])
                    self.assertEqual({p["value"] for p in result["retrieval"]["proofs"]}, {"9"})

    def test_review_scalar_claims_cannot_become_sufficient_in_shared_engine(self):
        cases = [
            ("What is the `client_b` timeout duration?",
             "We recommend client_a timeout=9 s and client_b timeout=12 s.", "missing"),
            ("随机种子是多少", "random_seed=7, random_seed=9.", "conflicting"),
            ("重试次数上限是多少", "max_retries=3, max_retries=4.", "conflicting"),
            ("随机种子是多少", "Then set random_seed=7.", "missing"),
            ("随机种子是多少", "random_seed=7 % 3.", "missing"),
        ]
        for query, text, status in cases:
            event = self.remember("review_scalar_claim", text)
            for use_semantic in [False, True]:
                with self.subTest(text=text, semantic=use_semantic), \
                        mock.patch.object(self.store, "recall", return_value=[event]), \
                        mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                    result = semantic.search(self.store, query, project=self.project,
                                             semantic=use_semantic, evidence=not use_semantic)
                    self.assertEqual(result["memories"], [])
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
                    self.assertEqual(result["retrieval"]["proofs"], [])
                    self.assertEqual(result["retrieval"]["evidence_status"], status)
                    # The opt-out path deliberately retains legacy lexical output.
                    default = semantic.search(self.store, query, project=self.project)
                    self.assertEqual(default["memories"], [event])
                    self.assertFalse(default["retrieval"]["requested_semantic"])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_independent_nonnumeric_advice_keeps_sufficient_local_fact(self):
        text = "client_a timeout=9 s, but client_b should restart."
        event = self.remember("review_timeout", text)
        query = "What is the `client_a` timeout duration?"
        for use_semantic in [False, True]:
            with self.subTest(semantic=use_semantic), \
                    mock.patch.object(self.store, "recall", return_value=[event]), \
                    mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                result = semantic.search(self.store, query, project=self.project,
                                         semantic=use_semantic, evidence=not use_semantic)
                self.assertSameMemories(result["memories"], [event])
                self.assertTrue(result["retrieval"]["answer_sufficient"])
                self.assertEqual(result["retrieval"]["evidence_status"], "supported")
                self.assertEqual({p["value"] for p in result["retrieval"]["proofs"]}, {"9"})
                for proof in result["retrieval"]["proofs"]:
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_evidence_only_supported_zero_and_conflict(self):
        event = self.remember("random_seed", "random_seed = 0。")
        query = "random_seed 的具体值是多少？"
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            supported = semantic.search(self.store, query, project=self.project, evidence=True)
        # The normal lexical query may not retrieve a paraphrase; proof never
        # injects a source absent from lexical candidates.
        with mock.patch.object(self.store, "recall", return_value=[event]):
            supported = semantic.search(self.store, query, project=self.project, evidence=True)
        self.assertEqual(supported["retrieval"]["proofs"][0]["value"], "0")
        self.assertTrue(supported["retrieval"]["answer_sufficient"])
        self.remember("conflicting_seed", "random_seed = 9。")
        with mock.patch.object(self.store, "recall", return_value=[event]):
            conflict = semantic.search(self.store, query, project=self.project, evidence=True)
        self.assertEqual(conflict["memories"], [])
        self.assertEqual(conflict["retrieval"]["evidence_status"], "conflicting")

    def test_sync_rebuild_retires_only_own_bank_and_clear_deletes_owned(self):
        first = self.sync()["index"]["bank"]
        second = self.sync()["index"]["bank"]
        self.assertNotEqual(first, second)
        self.assertEqual(FakeClient.deleted, [first])
        with mock.patch.object(semantic, "Client", FakeClient):
            cleared = semantic.manage(self.store, "clear", project=self.project)
        self.assertTrue(cleared["success"])
        self.assertEqual(FakeClient.deleted, [first, second])
        self.assertIsNone(semantic.manage(self.store, "status", project=self.project)["index"])

    def test_moved_project_can_be_revoked_and_cleared_without_touching_other_banks(self):
        bank = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        semantic.manage(self.store, "configure", project=self.other, enabled=True)
        with mock.patch.object(semantic, "Client", FakeClient):
            other_bank = semantic.manage(self.store, "sync", project=self.other)["index"]["bank"]
        self.project.rename(self.base / "moved-project")
        with mock.patch.object(self.store, "project_root", side_effect=AssertionError("old workspace accessed")), \
                mock.patch.object(semantic, "Client", FakeClient):
            revoked = semantic.manage(self.store, "configure", project=self.project, enabled=False)
            self.assertNotIn(scope, revoked["projects"])
            cleared = semantic.manage(self.store, "clear", project=self.project)
        self.assertTrue(cleared["success"])
        self.assertEqual(cleared["deleted_banks"], 1)
        self.assertEqual(FakeClient.deleted, [bank])
        with semantic.State(self.store.root) as state:
            indexes = semantic._indexes(state)
        self.assertNotIn(scope, indexes["entries"])
        self.assertNotIn(bank, indexes["owned"])
        self.assertIn(other_bank, indexes["owned"])

    def test_deleted_project_cleanup_can_use_manifest_only_identity(self):
        bank = self.sync()["index"]["bank"]
        scope = self.project.resolve()
        semantic.manage(self.store, "configure", project=self.project, enabled=False)
        # Move the fixture away so the indexed path no longer exists.
        self.project.rename(self.base / "deleted-workspace-fixture")
        with mock.patch.object(self.store, "project_root", side_effect=AssertionError("old workspace accessed")), \
                mock.patch.object(semantic, "Client", FakeClient):
            cleared = semantic.manage(self.store, "clear", project=scope)
        self.assertTrue(cleared["success"])
        self.assertEqual(FakeClient.deleted, [bank])

    def test_cleanup_keeps_stored_identity_when_old_path_is_retargeted_symlink(self):
        bank = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        semantic.manage(self.store, "configure", project=self.other, enabled=True)
        with mock.patch.object(semantic, "Client", FakeClient):
            other_bank = semantic.manage(self.store, "sync", project=self.other)["index"]["bank"]
        self.project.rename(self.base / "moved-project")
        self.project.symlink_to(self.other, target_is_directory=True)
        with mock.patch.object(semantic, "Client", FakeClient):
            semantic.manage(self.store, "configure", project=self.project, enabled=False)
            cleared = semantic.manage(self.store, "clear", project=self.project)
        self.assertEqual(cleared["project"], scope)
        self.assertEqual(FakeClient.deleted, [bank])
        with semantic.State(self.store.root) as state:
            self.assertIn(other_bank, semantic._indexes(state)["owned"])
        self.assertIn(str(self.other.resolve()), semantic.manage(self.store, "status")["projects"])

    def test_repeated_clear_retains_identity_across_restart_and_symlink_retarget(self):
        bank = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        semantic.manage(self.store, "configure", project=self.other, enabled=True)
        with mock.patch.object(semantic, "Client", FakeClient):
            other_bank = semantic.manage(self.store, "sync", project=self.other)["index"]["bank"]
        self.project.rename(self.base / "moved-project")
        self.project.symlink_to(self.other, target_is_directory=True)
        semantic.manage(self.store, "configure", project=self.project, enabled=False)
        for attempt in range(3):
            restarted = Store(self.store.root)
            with self.subTest(attempt=attempt), mock.patch.object(semantic, "Client", FakeClient):
                cleared = semantic.manage(restarted, "clear", project=self.project)
                self.assertTrue(cleared["success"])
                self.assertEqual(cleared["project"], scope)
                self.assertEqual(cleared["deleted_banks"], 1 if attempt == 0 else 0)
                semantic.manage(restarted, "configure", project=self.project, enabled=False)
            self.assertEqual(FakeClient.deleted, [bank])
            self.assertIn(str(self.other.resolve()), semantic.manage(restarted, "status")["projects"])
            with semantic.State(restarted.root) as state:
                self.assertIn(other_bank, semantic._indexes(state)["owned"])
        with semantic.State(self.store.root) as state:
            self.assertIn(scope, semantic._indexes(state)["cleared"])

    def test_repeated_clear_missing_workspace_is_idempotent_without_authorizing_it(self):
        self.sync()
        scope = str(self.project.resolve())
        semantic.manage(self.store, "configure", project=self.project, enabled=False)
        self.project.rename(self.base / "moved-project")
        with mock.patch.object(semantic, "Client", FakeClient):
            first = semantic.manage(self.store, "clear", project=self.project)
            second = semantic.manage(Store(self.store.root), "clear", project=self.project)
        self.assertEqual((first["project"], second["project"]), (scope, scope))
        self.assertEqual(second["deleted_banks"], 0)
        self.assertNotIn(scope, semantic.manage(self.store, "status")["projects"])
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")), \
                self.assertRaises(ValueError):
            semantic.manage(self.store, "configure", project=self.project, enabled=True)

    def test_unrecorded_symlink_cannot_redirect_revocation_or_cleanup(self):
        bank = self.sync()["index"]["bank"]
        alias = self.base / "unrecorded-alias"
        alias.symlink_to(self.project, target_is_directory=True)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("DELETE")):
            for action, kwargs in [("clear", {}), ("configure", {"enabled": False})]:
                with self.subTest(action=action), self.assertRaises(semantic.SemanticError):
                    semantic.manage(self.store, action, project=alias, **kwargs)
        self.assertEqual(FakeClient.deleted, [])
        self.assertEqual(semantic.manage(self.store, "status", project=self.project)["index"]["bank"], bank)

    def test_unrecorded_parent_symlink_cannot_redirect_destructive_requests(self):
        bank = self.sync()["index"]["bank"]
        alias_parent = self.base / "unrecorded-parent-alias"
        alias_parent.symlink_to(self.base, target_is_directory=True)
        alias_project = alias_parent / self.project.name
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("DELETE")):
            for action, kwargs in [("clear", {}), ("configure", {"enabled": False})]:
                with self.subTest(action=action), self.assertRaises(semantic.SemanticError):
                    semantic.manage(self.store, action, project=alias_project, **kwargs)
        self.assertEqual(FakeClient.deleted, [])
        self.assertEqual(semantic.manage(self.store, "status", project=self.project)["index"]["bank"], bank)

    def test_raw_symlink_dotdot_cannot_select_lexically_matching_project(self):
        bank = self.sync()["index"]["bank"]
        outside = self.base / "outside"
        child = outside / "child"
        child.mkdir(parents=True)
        (outside / self.project.name).mkdir()
        alias = self.base / "raw-alias"
        alias.symlink_to(child, target_is_directory=True)
        raw = alias / ".." / self.project.name
        self.assertEqual(pathlib.Path(os.path.abspath(raw)), self.project)
        self.assertNotEqual(raw.resolve(), self.project.resolve())
        config = (self.store.root / "semantic" / "config.json").read_bytes()
        indexes = (self.store.root / "semantic" / "indexes.json").read_bytes()
        with mock.patch.object(semantic, "Client", FakeClient):
            for action, kwargs in [("clear", {}), ("configure", {"enabled": False})]:
                relative = os.path.relpath(self.base, pathlib.Path.cwd()) + "/" + str(raw.relative_to(self.base))
                for path in [raw, relative, alias / "nested" / ".." / ".." / self.project.name]:
                    with self.subTest(action=action, path=str(path)):
                        with self.assertRaisesRegex(semantic.SemanticError, "project_symlink"):
                            semantic.manage(self.store, action, project=path, **kwargs)
                        self.assertEqual((self.store.root / "semantic" / "config.json").read_bytes(), config)
                        self.assertEqual((self.store.root / "semantic" / "indexes.json").read_bytes(), indexes)
                        self.assertEqual(FakeClient.deleted, [])
                        status = semantic.manage(self.store, "status", project=self.project)
                        self.assertEqual(status["index"]["bank"], bank)

    def test_dotdot_cannot_lexically_pop_even_an_immutable_symlink(self):
        alias = self.base / "system-alias-fixture"
        alias.symlink_to(self.other, target_is_directory=True)
        # Simulate an immutable system prefix without changing actual permissions.
        with mock.patch.object(semantic, "_mutable_symlink", return_value=False):
            self.assertEqual(semantic._destructive_path(alias / "child"), alias / "child")
            with self.assertRaisesRegex(semantic.SemanticError, "project_symlink"):
                semantic._destructive_path(alias / ".." / self.project.name)

    def test_plain_dotdot_still_addresses_recorded_missing_project(self):
        bank = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        directory = self.base / "plain-child"
        directory.mkdir()
        raw = directory / ".." / self.project.name
        self.project.rename(self.base / "moved-project")
        with mock.patch.object(semantic, "Client", FakeClient):
            revoked = semantic.manage(self.store, "configure", project=raw, enabled=False)
            cleared = semantic.manage(self.store, "clear", project=raw)
        self.assertNotIn(scope, revoked["projects"])
        self.assertEqual(cleared["project"], scope)
        self.assertEqual(FakeClient.deleted, [bank])

    def test_legacy_manifest_loads_and_records_cleared_identity(self):
        self.sync()
        with semantic.State(self.store.root) as state:
            legacy = semantic._indexes(state)
            legacy.pop("cleared", None)
            state.write("indexes.json", legacy)
        with mock.patch.object(semantic, "Client", FakeClient):
            semantic.manage(self.store, "clear", project=self.project)
        with semantic.State(self.store.root) as state:
            self.assertEqual(semantic._indexes(state)["cleared"], [str(self.project.resolve())])

    def test_invalid_cleared_identities_do_not_authorize_any_cleanup(self):
        self.sync()
        with semantic.State(self.store.root) as state:
            valid = semantic._indexes(state)
        for cleared in [None, {}, "invalid", ["relative"], [True], ["/a", "/a"]]:
            with self.subTest(cleared=cleared):
                invalid = copy.deepcopy(valid)
                invalid["cleared"] = cleared
                with semantic.State(self.store.root) as state:
                    state.write("indexes.json", invalid)
                with mock.patch.object(semantic, "Client", side_effect=AssertionError("DELETE")), \
                        self.assertRaises(semantic.SemanticError):
                    semantic.manage(self.store, "clear", project=self.project)

    def test_missing_unknown_project_cannot_be_enabled_or_authorize_cleanup(self):
        self.enable()
        missing = self.base / "not-a-recorded-project"
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            for action, kwargs in [("configure", {"enabled": True}), ("configure", {"enabled": False}),
                                   ("sync", {}), ("clear", {})]:
                with self.subTest(action=action, kwargs=kwargs), self.assertRaises(ValueError):
                    semantic.manage(self.store, action, project=missing, **kwargs)
        self.assertEqual(semantic.manage(self.store, "status")["projects"], [str(self.project.resolve())])

    def test_failed_sync_cleans_only_new_generation_and_keeps_old(self):
        old = self.sync()["index"]["bank"]
        FakeClient.seed_effect = lambda: (_ for _ in ()).throw(semantic.SemanticError("retain_unconfirmed"))
        with mock.patch.object(semantic, "Client", FakeClient), self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "sync", project=self.project)
        self.assertNotIn(old, FakeClient.deleted)
        self.assertEqual(semantic.manage(self.store, "status", project=self.project)["index"]["bank"], old)

    def test_invalid_pending_queue_cannot_publish_or_contact_backend(self):
        old = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        with semantic.State(self.store.root) as state:
            before = copy.deepcopy(semantic._indexes(state))
            state.write("pending.json", {scope: 123})
        seeds = len(FakeClient.seeds)
        with mock.patch.object(semantic, "Client", FakeClient), \
                self.assertRaisesRegex(semantic.SemanticError, "invalid_pending_queue"):
            semantic.manage(self.store, "sync", project=self.project)
        with semantic.State(self.store.root) as state:
            after = semantic._indexes(state)
        self.assertEqual(after["entries"], before["entries"])
        self.assertEqual(after["owned"], before["owned"])
        self.assertEqual(len(FakeClient.seeds), seeds)
        self.assertNotIn(old, FakeClient.deleted)

    def test_queue_corruption_during_seed_cannot_publish_new_pointer(self):
        old = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        def corrupting_queue():
            with semantic.State(self.store.root) as state:
                state.write("pending.json", {scope: 123})
        FakeClient.seed_effect = corrupting_queue
        with mock.patch.object(semantic, "Client", FakeClient), \
                self.assertRaisesRegex(semantic.SemanticError, "invalid_pending_queue"):
            semantic.manage(self.store, "sync", project=self.project)
        with semantic.State(self.store.root) as state:
            manifest = semantic._indexes(state)
        self.assertEqual(manifest["entries"][scope]["bank"], old)
        self.assertEqual(set(manifest["owned"]), {old})
        self.assertNotIn(old, FakeClient.deleted)
        self.assertEqual(len(FakeClient.deleted), 1)

    def test_published_sync_reports_pending_cleanup_failure_without_failing(self):
        old = self.sync()["index"]["bank"]
        self.remember("queued", "新增数据库锁资料")
        scope = str(self.project.resolve())
        with semantic.State(self.store.root) as state:
            queued = semantic._pending(state)
        original_write = semantic.State.write
        def writing(state, name, value):
            if name == "pending.json":
                raise OSError("injected queue write failure")
            return original_write(state, name, value)
        with mock.patch.object(semantic.State, "write", autospec=True, side_effect=writing), \
                mock.patch.object(semantic, "Client", FakeClient):
            try:
                result = semantic.manage(self.store, "sync", project=self.project)
            except OSError:
                self.fail("a published generation must not be reported as a failed sync")
        self.assertTrue(result["success"])
        self.assertTrue(result["queue_cleanup_pending"])
        self.assertNotEqual(result["index"]["bank"], old)
        with semantic.State(self.store.root) as state:
            self.assertEqual(semantic._indexes(state)["entries"][scope], result["index"])
            self.assertEqual(semantic._pending(state), queued)
        self.assertEqual(FakeClient.deleted, [old])
        with mock.patch.object(semantic, "Client", FakeClient):
            retry = semantic.manage(self.store, "sync", project=self.project)
        self.assertTrue(retry["success"])
        self.assertFalse(retry["queue_cleanup_pending"])
        self.assertFalse(retry["publication_warning"])
        self.assertNotEqual(retry["index"]["bank"], result["index"]["bank"])
        with semantic.State(self.store.root) as state:
            self.assertNotIn(scope, semantic._pending(state))
        self.assertEqual(FakeClient.deleted, [old, result["index"]["bank"]])

    def test_publication_failure_keeps_old_pointer_and_retry_marker(self):
        old = self.sync()["index"]["bank"]
        self.remember("queued", "新增数据库锁资料")
        scope = str(self.project.resolve())
        with semantic.State(self.store.root) as state:
            queued = semantic._pending(state)
        original_write = semantic.State.write
        def writing(state, name, value):
            if name == "indexes.json" and value["entries"][scope]["bank"] != old:
                raise OSError("injected pre-publication failure")
            return original_write(state, name, value)
        with mock.patch.object(semantic.State, "write", autospec=True, side_effect=writing), \
                mock.patch.object(semantic, "Client", FakeClient), self.assertRaises(OSError):
            semantic.manage(self.store, "sync", project=self.project)
        with semantic.State(self.store.root) as state:
            self.assertEqual(semantic._indexes(state)["entries"][scope]["bank"], old)
            self.assertEqual(semantic._pending(state), queued)
        self.assertNotIn(old, FakeClient.deleted)
        self.assertEqual(len(FakeClient.deleted), 1)

    def test_visible_publication_survives_post_replace_write_error(self):
        old = self.sync()["index"]["bank"]
        scope = str(self.project.resolve())
        original_write = semantic.State.write
        def writing(state, name, value):
            result = original_write(state, name, value)
            if name == "indexes.json" and value["entries"][scope]["bank"] != old:
                raise OSError("injected post-replace failure")
            return result
        with mock.patch.object(semantic.State, "write", autospec=True, side_effect=writing), \
                mock.patch.object(semantic, "Client", FakeClient):
            try:
                result = semantic.manage(self.store, "sync", project=self.project)
            except OSError:
                self.fail("visible publication must be reported explicitly, not as an aborted sync")
        self.assertTrue(result["success"])
        self.assertTrue(result["publication_warning"])
        self.assertNotEqual(result["index"]["bank"], old)
        with semantic.State(self.store.root) as state:
            self.assertEqual(semantic._indexes(state)["entries"][scope], result["index"])
        self.assertNotIn(result["index"]["bank"], FakeClient.deleted)

    def test_cleanup_failure_retains_manifest_for_retry(self):
        old = self.sync()["index"]["bank"]
        FakeClient.fail_cleanup = True
        new = self.sync()
        self.assertEqual(new["cleanup_pending"], 1)
        with semantic.State(self.store.root) as state:
            self.assertIn(old, semantic._indexes(state)["owned"])
        FakeClient.fail_cleanup = False
        with mock.patch.object(semantic, "Client", FakeClient):
            cleared = semantic.manage(self.store, "clear", project=self.project)
        self.assertTrue(cleared["success"])
        self.assertEqual(cleared["deleted_banks"], 2)

    def test_source_change_during_sync_does_not_publish_stale_generation(self):
        self.enable()
        FakeClient.seed_effect = lambda: self.remember("changed", "新数据库锁资料")
        with mock.patch.object(semantic, "Client", FakeClient), self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "sync", project=self.project)
        status = semantic.manage(self.store, "status", project=self.project)
        self.assertIsNone(status["index"])
        self.assertEqual(len(FakeClient.deleted), 1)

    def test_queue_is_local_coalesced_and_truth_survives_queue_failure(self):
        # M6 writes memory truth through the service, so ``Store.remember`` no
        # longer calls ``queue_index``: there is no local truth file to protect
        # and no write-side marker to lose. The queue remains the local,
        # coalescing signal the worker drains, so drive it directly.
        self.enable()
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            one = self.remember("one", "数据库锁资料一")
            two = self.remember("two", "数据库锁资料二")
            semantic.queue_index(self.store, self.project.resolve(), one["id"])
            semantic.queue_index(self.store, self.project.resolve(), two["id"])
        with semantic.State(self.store.root) as state:
            self.assertEqual(semantic._pending(state), {str(self.project.resolve()): two["id"]})
        with mock.patch.object(semantic, "queue_index", side_effect=OSError("disk full")):
            saved = self.remember("three", "数据库锁资料三")
        # The service write is the truth: a failed local marker never rolls it back.
        self.assertIn(saved["id"], {e["id"] for e in self.store.active_memories(self.project)})
        self.assertEqual(semantic.manage(self.store, "status")["pending"], [str(self.project.resolve())])

    def test_permission_symlink_and_hardlink_state_rejected(self):
        self.enable()
        folder = self.store.root / "semantic"
        config = folder / "config.json"
        original = config.read_bytes()
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        os.chmod(config, 0o644)
        with self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "status")
        os.chmod(config, 0o600)
        outside = self.base / "outside.json"; outside.write_bytes(original)
        os.chmod(outside, 0o600)
        config.unlink(); config.symlink_to(outside)
        with self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "configure", enabled=False)
        self.assertEqual(outside.read_bytes(), original)
        config.unlink(); os.link(outside, config)
        with self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "status")
        config.unlink(); config.write_bytes(original); os.chmod(config, 0o600)
        moved = self.store.root / "moved"; folder.rename(moved); folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "status")

    def test_corrupt_manifest_cannot_authorize_foreign_bank_cleanup(self):
        self.sync()
        with semantic.State(self.store.root) as state:
            value = semantic._indexes(state)
            bank, record = next(iter(value["owned"].items()))
            value["owned"] = {"someone-elses-bank": record}
            value["entries"] = {}
            state.write("indexes.json", value)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("DELETE")), \
                self.assertRaises(semantic.SemanticError):
            semantic.manage(self.store, "clear", project=self.project)

    def test_client_protocol_size_redirect_and_proxy_boundaries(self):
        class Response:
            def __init__(self, data): self.data = data
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, size): return self.data[:size]
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://proxy.invalid:1"}):
            client = semantic.Client("http://127.0.0.1:18888")
        self.assertFalse(any(getattr(handler, "proxies", {}) for handler in client.opener.handlers))
        for data, reason in [(b"not json", "backend_protocol_error"), (b"[]", "backend_protocol_error"),
            (b"["*3000+b"0"+b"]"*3000, "backend_protocol_error"),
            (b"x"*(semantic.MAX_BYTES+1), "backend_response_too_large")]:
            with self.subTest(reason=reason), mock.patch.object(client.opener, "open", return_value=Response(data)), \
                    self.assertRaisesRegex(semantic.SemanticError, reason):
                client.request("GET", "/v1/version")
        with self.assertRaisesRegex(semantic.SemanticError, "backend_redirect"):
            semantic.NoRedirect().redirect_request(None, None, 302, "", {}, "http://remote.invalid")

    def test_http_protocol_errors_are_safe_semantic_errors(self):
        client = semantic.Client("http://127.0.0.1:18888")
        for error in [http.client.IncompleteRead(b"private partial response", 20),
                      http.client.BadStatusLine("private invalid status"),
                      http.client.RemoteDisconnected("private disconnect")]:
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(client.opener, "open", side_effect=error), \
                    self.assertRaisesRegex(semantic.SemanticError, "^backend_protocol_error$"):
                client.request("GET", "/v1/version")
        with mock.patch.object(client.opener, "open", side_effect=ValueError("programming error")), \
                self.assertRaisesRegex(ValueError, "programming error"):
            client.request("GET", "/v1/version")

    def backend_opener(self, response):
        """Break only the semantic backend client, not the memory service.

        In service mode ``store.recall`` is itself an HTTP call, so patching
        ``OpenerDirector.open`` globally would intercept the memory port before
        the semantic backend is ever reached. Install the fake opener on the
        semantic ``Client`` instance instead; the port keeps using the real
        in-process service.
        """
        real_init = semantic.Client.__init__
        def install(client, endpoint, timeout_ms=semantic.DEFAULT_TIMEOUT_MS):
            real_init(client, endpoint, timeout_ms)
            client.opener = mock.MagicMock()
            client.opener.open.return_value = response
        return mock.patch.object(semantic.Client, "__init__", install)

    def test_truncated_http_response_returns_fresh_gated_fallback(self):
        self.sync()
        for replace in [False, True]:
            with self.subTest(private_replacement=replace):
                def read(size=-1):
                    if replace:
                        self.remember("db_snapshot", "私有替换数据库资料", private=True)
                    raise http.client.IncompleteRead(b"PRIVATE BACKEND FRAGMENT", 20)
                response = mock.MagicMock()
                response.__enter__.return_value = response
                response.read.side_effect = read
                with self.backend_opener(response):
                    result = semantic.search(self.store, "数据库", project=self.project, semantic=True)
                self.assertTrue(result["retrieval"]["fallback"])
                self.assertFalse(result["retrieval"]["backend_skipped"])
                self.assertEqual(result["retrieval"]["reason"], "backend_protocol_error")
                self.assertEqual(result["retrieval"]["mode"], "lexical_gated")
                self.assertEqual([e["id"] for e in result["memories"]], [] if replace else [self.event["id"]])
                self.assertNotIn("PRIVATE BACKEND FRAGMENT", json.dumps(result))
                self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_deep_corrupt_state_and_unhashable_bank_fail_closed(self):
        self.sync()
        with semantic.State(self.store.root) as state:
            indexes = semantic._indexes(state)
            indexes["entries"][str(self.project.resolve())]["bank"] = []
            state.write("indexes.json", indexes)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, self.query, project=self.project, semantic=True)
        self.assertEqual(result["retrieval"]["reason"], "invalid_index_manifest")
        config = self.store.root / "semantic/config.json"
        config.write_text("["*3000+"0"+"]"*3000)
        with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
            result = semantic.search(self.store, self.query, project=self.project, semantic=True)
        self.assertEqual(result["retrieval"]["reason"], "invalid_semantic_state")

    def test_oversized_json_integer_scores_use_safe_lexical_fallback(self):
        self.sync()
        for score in [10**400, -(10**400)]:
            raw = json.dumps({"results": [self.result(score=score)]}).encode()
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.read.side_effect = lambda *args, **kwargs: raw
            with self.subTest(sign=score > 0), self.backend_opener(response):
                result = semantic.search(self.store, "数据库", project=self.project, semantic=True)
                self.assertEqual(result["retrieval"]["reason"], "invalid_ranking_score")
                self.assertTrue(result["retrieval"]["fallback"])
                self.assertFalse(result["retrieval"]["backend_skipped"])
                self.assertEqual([e["id"] for e in result["memories"]], [self.event["id"]])

    def test_oversized_manifest_timestamp_is_a_safe_error(self):
        self.sync()
        with semantic.State(self.store.root) as state:
            valid = semantic._indexes(state)
        for timestamp in [10**400, -(10**400)]:
            with self.subTest(sign=timestamp > 0):
                invalid = copy.deepcopy(valid)
                invalid["entries"][str(self.project.resolve())]["synced_at"] = timestamp
                with semantic.State(self.store.root) as state:
                    state.write("indexes.json", invalid)
                with mock.patch.object(semantic, "Client", side_effect=AssertionError("network")):
                    result = semantic.search(self.store, "数据库", project=self.project, semantic=True)
                    self.assertEqual(result["retrieval"]["reason"], "invalid_index_manifest")
                    self.assertTrue(result["retrieval"]["fallback"])
                    with self.assertRaisesRegex(semantic.SemanticError, "invalid_index_manifest"):
                        semantic.manage(self.store, "status")

    def test_finite_number_validation_preserves_zero_and_large_finite_values(self):
        for value in [0, -0.0, .5, -1, 10**308, 1e308]:
            with self.subTest(value_type=type(value).__name__, value=value):
                self.assertTrue(semantic._finite_number(value))
        for value in [True, None, "1", float("inf"), float("nan"), 10**400]:
            with self.subTest(value_type=type(value).__name__):
                self.assertFalse(semantic._finite_number(value))

    def test_missing_bank_delete_is_idempotent_without_accepting_foreign_ids(self):
        client = semantic.Client("http://127.0.0.1:18888")
        missing = semantic.urllib.error.HTTPError(client.endpoint, 404, "missing", {}, None)
        with mock.patch.object(client.opener, "open", side_effect=missing) as opened:
            client.delete("baton-index-" + "a"*32)
            self.assertEqual(opened.call_count, 1)
            with self.assertRaisesRegex(semantic.SemanticError, "foreign_bank_rejected"):
                client.delete("foreign-bank")
            self.assertEqual(opened.call_count, 1)

    def test_sync_does_not_hold_queue_lock_while_waiting_for_model(self):
        self.enable()
        started, release = threading.Event(), threading.Event()
        errors = []
        def waiting_seed():
            started.set()
            self.assertTrue(release.wait(5), "memory write waited for model")
        FakeClient.seed_effect = waiting_seed
        def sync_job():
            try:
                semantic.manage(self.store, "sync", project=self.project)
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=sync_job, daemon=True)
        with mock.patch.object(semantic, "Client", FakeClient):
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                saved = self.remember("while_syncing", "新数据库锁资料")
            finally:
                release.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], semantic.SemanticError)
        self.assertEqual(str(errors[0]), "source_changed_during_sync")
        self.assertIn(saved["id"], {e["id"] for e in self.store.active_memories(self.project)})

    def test_seed_stops_subsequent_batches_after_revocation_or_source_change(self):
        old = self.sync()['index']
        for i in range(80):
            self.remember(f'batch-{i}', 'a' * 3990)
        for mutation in ('revoke', 'global-revoke', 'endpoint', 'source'):
            with self.subTest(mutation=mutation):
                self.enable()
                uploads = []
                deletes = []
                def request(client, method, path, body=None):
                    if method == 'PATCH':
                        return {'config': body['updates']}
                    if method == 'DELETE':
                        deletes.append(path)
                    if method == 'POST':
                        uploads.append(body['items'])
                        if len(uploads) == 1:
                            if mutation == 'revoke':
                                semantic.manage(self.store, 'configure', project=self.project, enabled=False)
                            elif mutation == 'global-revoke':
                                semantic.manage(self.store, 'configure', enabled=False)
                            elif mutation == 'endpoint':
                                semantic.manage(self.store, 'configure', endpoint='http://127.0.0.1:18889')
                            else:
                                self.remember('batch-79', 'now private', private=True)
                    return {'success': True}
                with mock.patch.object(semantic.Client, 'request', request), self.assertRaisesRegex(
                        semantic.SemanticError, 'configuration_changed|source_changed_during_sync'):
                    semantic.manage(self.store, 'sync', project=self.project)
                # A revoked or changed source must stop at the first 256 KiB
                # batch, never upload the remaining ones.
                self.assertEqual(len(uploads), 1)
                self.assertEqual(len(deletes), 1)
                status = semantic.manage(self.store, 'status', project=self.project)
                self.assertEqual(status['index'], old)
                # M6 has no write-side queue marker: the worker reconciles every
                # authorized project, so the retry state is the unpublished
                # generation itself, not a local ``pending.json`` entry.
                self.assertEqual(status['pending'], [])

    def once(self, expected_code=0):
        out = io.StringIO()
        with mock.patch.object(semantic, "Client", FakeClient), contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "path", list(sys.path)):
            worker = runpy.run_path(str(ROOT / "scripts/baton_semantic_worker.py"))
            code = worker["main"](["--root", str(self.store.root), "--once"])
        self.assertEqual(code, expected_code, out.getvalue())
        return json.loads(out.getvalue())["results"]

    def test_default_home_installation_alias_keeps_internal_state_protections(self):
        real = self.store.root
        alias = self.base / ".agent-baton"
        alias.symlink_to(real, target_is_directory=True)
        with mock.patch.dict(os.environ, {"HOME": str(self.base)}):
            os.environ.pop("AGENT_BATON_HOME", None)
            self.store = Store(pathlib.Path("~/.agent-baton"))
            self.enable()
            self.remember("new", "new source")
            self.assertTrue(self.once()[0]["success"])
            self.assertEqual(semantic.manage(Store(real), "status")["pending"], [])
            result = subprocess.run([sys.executable, "-B", "-I", str(ROOT / "bin/baton"),
                                     "semantic", "status", "--json"], check=True, capture_output=True, text=True)
            self.assertTrue(json.loads(result.stdout)["enabled"])
            real.chmod(0o755)
            with self.assertRaises(semantic.SemanticError):
                semantic.manage(self.store, "status")
            real.chmod(0o700)
            (real / "semantic").rename(real / "moved")
            (real / "semantic").symlink_to(real / "moved", target_is_directory=True)
            with self.assertRaises(semantic.SemanticError):
                semantic.manage(self.store, "status")

    def test_worker_reconciles_expiration_without_write_or_repeat_seed(self):
        future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        self.remember("db_snapshot", "short-lived replacement", expires_at=future.isoformat())
        old = self.sync()["index"]["bank"]
        self.assertEqual(self.once(), [])
        class Later(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return future + dt.timedelta(seconds=1)
        with mock.patch("baton_core.dt.datetime", Later):
            self.assertEqual(len(self.once()), 1)
            self.assertEqual(FakeClient.seeds[-1][1], [])
            self.assertEqual(FakeClient.deleted, [old])
            self.assertEqual(self.once(), [])

    def test_worker_recovers_lost_markers_but_clear_requires_explicit_sync(self):
        self.enable()
        self.assertEqual(len(self.once()), 1)  # pre-existing source, no queue
        with mock.patch.object(semantic, "queue_index", side_effect=OSError("no space")):
            self.remember("lost", "marker lost")
        # Service truth is what the worker reconciles: a lost local marker only
        # costs a re-read, so the new generation is still published.
        self.assertEqual(len(self.once()), 1)
        with mock.patch.object(semantic, "Client", FakeClient):
            semantic.manage(self.store, "clear", project=self.project)
        self.assertEqual(self.once(), [])
        self.remember("after", "new after clear")
        self.assertEqual(semantic.manage(self.store, "status")["pending"], [])
        self.assertEqual(self.once(), [])
        self.sync()
        self.remember("after", "second write")
        self.assertEqual(len(self.once()), 1)
        self.assertEqual(self.once(), [])

    def test_source_read_failure_before_and_during_seed_keeps_pointer(self):
        old = self.sync()["index"]
        self.remember("db_snapshot", "new private value", private=True)
        # The service is the source of truth, so an unavailable read is the
        # failure to inject; there is no local event log to corrupt instead.
        original = Store.active_memories
        def denied(*args, **kwargs):
            raise MemoryPortUnavailable("injected source failure")
        with mock.patch.object(Store, "active_memories", side_effect=denied):
            self.assertEqual(self.once(expected_code=1)[0]["reason"], "sync_failed")
        self.assertEqual(len(FakeClient.seeds), 1)
        failing = {"on": False}
        def flaky(*args, **kwargs):
            if failing["on"]:
                raise MemoryPortUnavailable("injected source failure")
            return original(*args, **kwargs)
        FakeClient.seed_effect = lambda: failing.__setitem__("on", True)
        with mock.patch.object(Store, "active_memories", flaky), \
                mock.patch.object(semantic, "Client", FakeClient), self.assertRaisesRegex(
                        semantic.SemanticError, "memory_source_unavailable"):
            semantic.manage(self.store, "sync", project=self.project)
        status = semantic.manage(self.store, "status", project=self.project)
        self.assertEqual(status["index"], old)
        # No write-side marker exists in service mode: the unpublished
        # generation itself is what the next reconcile retries.
        self.assertEqual(status["pending"], [])
        self.assertEqual(FakeClient.deleted, [FakeClient.seeds[-1][0]])

    def test_unreadable_source_snapshot_is_not_a_normal_empty_snapshot(self):
        old = self.sync()["index"]
        self.remember("queued", "new value")
        failures = {"unavailable": MemoryPortUnavailable("down"),
                    "forbidden": MemoryPortForbidden("no"),
                    "invalid": ValueError("bad snapshot")}
        for name, failure in failures.items():
            with self.subTest(failure=name):
                with mock.patch.object(Store, "active_memories", side_effect=failure):
                    self.assertEqual(self.once(expected_code=1)[0]["reason"], "sync_failed")
                    status = semantic.manage(self.store, "status", project=self.project)
                    self.assertEqual(status["index"], old)
                    self.assertEqual(status["pending"], [])
        self.assertEqual(len(FakeClient.seeds), 1)

    def test_duplicate_source_ids_do_not_publish_or_resurrect_older_memory(self):
        old = self.sync()["index"]
        self.remember("queued", "queued value")
        original = Store.active_memories
        def duplicated(*args, **kwargs):
            events = list(original(*args, **kwargs))
            return events + events[:1]
        with mock.patch.object(Store, "active_memories", duplicated):
            with mock.patch.object(semantic, "Client", side_effect=AssertionError("HTTP")):
                with self.assertRaisesRegex(semantic.SemanticError, "memory_source_unavailable"):
                    semantic.manage(self.store, "sync", project=self.project)
                with self.assertRaisesRegex(semantic.SemanticError, "memory_source_unavailable"):
                    semantic.search(self.store, "db_snapshot", project=self.project, semantic=True)
            status = semantic.manage(self.store, "status", project=self.project)
        self.assertEqual(status["index"], old)
        self.assertEqual(status["pending"], [])

    def test_real_lexical_candidates_gated_before_limit_and_proofs_never_inject(self):
        query = "随机种子是多少"
        # ``remember`` always writes a lesson; this one must be a decision so the
        # service ranks the unproven memory first and the gates have work to do.
        bad = self.store.remember("test", query + "-manual", "decision",
                                  "随机种子是多少，尚未决定。", project=self.project)
        self.remember("published", "random_seed = 7。随机种子是多少。")
        self.assertSameMemories(self.store.recall(query, project=self.project, top_k=1), [bad])
        for mode in ("default", "evidence", "fallback", "hybrid"):
            if mode == "hybrid":
                self.sync()
            with self.subTest(mode=mode), mock.patch.object(semantic, "Client", FakeClient):
                result = semantic.search(self.store, query, project=self.project, top_k=1,
                                         evidence=mode == "evidence", semantic=mode in {"fallback", "hybrid"})
                # Only the ungated lexical path returns the unproven hit. Every
                # enhanced mode keeps the proof gate, and no proof exists yet, so
                # the candidate is filtered rather than replaced by ``good``.
                self.assertSameMemories(result["memories"], [bad] if mode == "default" else [])
                self.assertFalse(result["retrieval"]["answer_sufficient"])
        self.remember("published", "random_seed = 7。")  # proof, not a lexical hit
        self.sync()
        with mock.patch.object(semantic, "Client", FakeClient):
            for enhanced in (True, False):
                result = semantic.search(self.store, query, project=self.project, limit=1,
                                         semantic=enhanced, evidence=not enhanced)
                self.assertEqual(result["memories"], [])
                self.assertEqual(result["retrieval"]["proofs"], [])
                self.assertFalse(result["retrieval"]["answer_sufficient"])

    def test_worker_disabled_never_creates_semantic_state(self):
        root = self.base / "worker-state"
        completed = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/baton_semantic_worker.py"),
            "--root", str(root), "--once"], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(completed.stdout), {"enabled": False, "results": []})
        self.assertFalse((root / "semantic").exists())

    def test_private_invalid_boolean_and_management_options_rejected(self):
        for kwargs in [{"include_private": True, "semantic": True}, {"semantic": "false"}, {"evidence": 1}]:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                semantic.search(self.store, "query", project=self.project, **kwargs)
        for action in ["sync", "clear"]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                semantic.manage(self.store, action)
        with self.assertRaises(ValueError):
            semantic.manage(self.store, "status", enabled=True)


if __name__ == "__main__":
    unittest.main()

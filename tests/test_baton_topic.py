"""Offline regressions for topic preflight, fusion and fault paths."""
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import baton_topic as topic
import hindsight_recall_poc as poc


def event(sid, text, key="lesson", project=None):
    return {"id": sid, "summary": text, "memory_key": key, "project": project}


class TopicTests(unittest.TestCase):
    def test_unrelated_topics_reject_without_a_blacklist(self):
        sources = [event("a", "数据库快照保护原始会话；扩展任务失败后重试。")]
        for query in ["火星土壤酸碱度", "国际航班改签规则", "硫酸铜溶液的摩尔浓度",
                      "How do I ferment cabbage?", "婚姻财产分割规则", "", "如何处理"]:
            with self.subTest(query=query):
                result = topic.check(query, sources)
                self.assertEqual(result["allowed_ids"], [])
                self.assertFalse(result["answer_sufficient"])

    def test_bilingual_and_explicit_identifier_support(self):
        source = event("a", "SQLite 数据库采用只读快照，遇到锁竞争也不修改会话。")
        for query in ["SQLite 数据库只读快照", "Read-only SQLite database snapshots"]:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [source])["allowed_ids"], ["a"])
        self.assertEqual(topic.check("ES512 database snapshots", [source])["allowed_ids"], [])

    def test_scoped_source_union_cannot_supply_one_candidate(self):
        result = topic.check("数据库符号链接", [event("a", "数据库"), event("b", "符号链接")], policy="coverage")
        self.assertEqual(result["allowed_ids"], [])

    def test_quote_and_technical_subjects_must_be_in_same_source(self):
        sources = [event("a", "alpha_event 数据库"), event("b", "beta_event 数据库快照和锁竞争")]
        result = topic.check('"alpha_event" "beta_event" 数据库快照锁竞争', sources)
        self.assertEqual(result["allowed_ids"], [])
        self.assertEqual(topic.check("RS256 数据库快照", sources)["allowed_ids"], [])

    def test_normalization_and_complete_ascii_boundaries(self):
        self.assertEqual(topic.check("Ｇｉｔ", [event("a", "git 索引")])["allowed_ids"], ["a"])
        self.assertEqual(topic.check("git", [event("a", "github")])["allowed_ids"], [])

    def test_no_character_bag_or_stopword_bridge(self):
        self.assertEqual(topic.check("国际航班", [event("a", "国航国际班级")], policy="coverage")["allowed_ids"], [])
        self.assertEqual(topic.check("如何使用", [event("a", "如何使用")])["allowed_ids"], [])

    def test_missing_property_and_english_subject_cannot_borrow_topic(self):
        sources = [event("a", "数据库快照和监控任务，保留旧版本记录")]
        for query in ["数据库快照的旅行保险条款是什么", "数据库快照的摩尔质量",
                      "How does database taxation handle allowances?"]:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, sources)["allowed_ids"], [])
        self.assertEqual(topic.check("旧版本的记录是什么", sources)["allowed_ids"], ["a"])

    def test_plain_capitalized_actions_are_not_technical_identifiers(self):
        cases = [
            ("Clean up child processes after service timeout", "服务超时后回收子进程。"),
            ("Prevent clients retrying failures simultaneously", "客户端失败时使用重试退避。"),
            ("Detect corruption in a transferred archive", "交接附件需要校验完整性。"),
            ("Remove confidential credentials from logs", "日志中清除秘密和密码。"),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                result = topic.check(query, [event("a", text)])
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertFalse(result["answer_sufficient"])

    def test_topic_synonyms_work_between_english_and_chinese_sources(self):
        cases = [
            ("Reclaim child processes", "Clean up child processes after timeout"),
            ("清理子进程", "worker 超时后回收子进程。"),
            ("corruption", "校验交接包。"),
            ("credentials", "日志不能包含 API Key 或密码。"),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [event("a", text)])["allowed_ids"], ["a"])
        for query in ["Redis child processes", "ES512 credentials", "MongoDB corruption",
                      "gRPC retry hedging", "`cleanup_v2` child processes"]:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [event("a", "回收子进程，重试；校验密码。")])["allowed_ids"], [])

    def test_action_synonyms_alone_cannot_bridge_unrelated_domains(self):
        cases = [
            ("How do we reap exited subprocesses when a command runner shuts down?", "番茄采收结束后将工具洗净收好。"),
            ("Terminate child processes after command timeout", "晚会结束后整理座椅。"),
            ("Reclaim orphan processes", "课堂回收纸张。"),
            ("Remove confidential credentials from logs", "清除菜园中的杂草。"),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [event("a", text)])["allowed_ids"], [])
        # A real subject anchor still enables ordinary action paraphrases.
        self.assertEqual(topic.check("Reclaim child processes", [event("a", "回收子进程。")])["allowed_ids"], ["a"])
        # Preserve existing literal topic lookup, rather than forbidding actions.
        self.assertEqual(topic.check("cleanup", [event("a", "cleanup")])["allowed_ids"], ["a"])

    def test_local_candidate_requires_content_not_just_generic_actions(self):
        source = event("a", "对外发布必须取得人类批准。日志应清除密码和秘密。")
        for query in ["Who must approve release?", "Remove confidential credentials before sending diagnostic context elsewhere"]:
            with self.subTest(query=query):
                result = topic.check(query, [source])
                self.assertTrue(result["diagnostics"][0].get("local_candidate"))
        for query in ["Remove", "Remove confidential credentials insurance", "日志的旅行保险条款是什么"]:
            with self.subTest(query=query):
                result = topic.check(query, [source])
                self.assertFalse(result["diagnostics"][0].get("local_candidate", False))

    def test_remaining_general_false_hits_reject_each_source_and_union(self):
        import json
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-014", "gqi-018", "gqi-020", "gqi-021", "gqi-022", "gqi-024"}
        for case in data["cases"]:
            if case["id"] not in ids:
                continue
            for sources in ([s] for s in case["sources"]):
                with self.subTest(case=case["id"], source=sources[0]["id"]):
                    result = topic.check(case["query"], sources)
                    self.assertEqual(result["allowed_ids"], [])
                    self.assertFalse(result["answer_sufficient"])
            with self.subTest(case=case["id"], source="union"):
                self.assertEqual(topic.check(case["query"], case["sources"])["allowed_ids"], [])

    def test_explicit_relation_lookup_keeps_affirmative_complete_controls(self):
        cases = [
            ("Which note explains closing inherited stdout pipe descriptors so a subprocess reader can observe EOF during shutdown?",
             "During shutdown, the runner closes inherited stdout pipe descriptors so the subprocess reader observes EOF."),
            ("Which note records how an idempotency key prevents duplicate order creation when a timed-out POST is retried?",
             "Timed-out POST order creation retries reuse an idempotency key to prevent duplicate orders."),
            ("Which record names the approver who authorized release 4.2 of the catalog service for production?",
             "catalog service release 4.2 was approved for production by reviewer_a."),
            ("Which single record says a worker force-killed a child and then collected that same child's exit status?",
             "The worker force-killed its child, then collected that child's exit status."),
            ("哪条记录明确说明发送方与接收方对同一份导出文件比对了 SHA-256？",
             "The sender and recipient compared SHA-256 digests of the same export file."),
            ("哪条事件记录明确说明同一个泄露的 API 密钥既从共享日志中清除，又被撤销轮换？",
             "The leaked API key was removed from shared logs, revoked, and rotated."),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                result = topic.check(query, [event("a", text)])
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertFalse(result["answer_sufficient"])

    def test_relation_lookup_rejects_keyword_lists_negated_and_foreign_claims(self):
        cases = [
            ("Which record says a worker force-killed a child and collected its exit status?",
             ["worker child force-killed collected exit status", "We plan to force-kill a child and collect its exit status.",
              "The worker force-killed child_a and collected child_b's exit status.",
              "The worker force-killed its child but did not collect its exit status."]),
            ("哪条记录明确说明发送方与接收方对同一份导出文件比对了 SHA-256？",
             ["The sender and recipient compared SHA-256 digests of orders.csv and inventory.csv.",
              "The sender and recipient should compare SHA-256 digests of orders.csv.",
              "sender recipient SHA-256 compare orders.csv"]),
            ("Which record names the approver who authorized release 4.2 of the catalog service for production?",
             ["catalog release 4.2 preparation was scheduled; other service release 4.2 was approved for production by reviewer_a.",
              "catalog service release 4.2 should be approved for production by reviewer_a.",
              "catalog service release 4.2 has an approval policy but no approver name."]),
            ("哪条事件记录说明同一个泄露的 API 密钥既从共享日志清除，又被撤销轮换？",
             ["The leaked reporting API key was removed from shared logs, and the deployment API key was revoked and rotated.",
              "The leaked API key was removed from shared logs but was not revoked or rotated.",
              "leaked API key shared logs remove revoke rotate"]),
        ]
        for query, texts in cases:
            for text in texts:
                with self.subTest(query=query, text=text):
                    self.assertEqual(topic.check(query, [event("a", text)])["allowed_ids"], [])

    def test_five_remaining_misses_admit_only_complete_strategy_context(self):
        import json
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-001", "gqi-004", "gqi-005", "gqi-007", "gqi-008"}
        for case in data["cases"]:
            if case["id"] not in ids:
                continue
            with self.subTest(case=case["id"]):
                result = topic.check(case["query"], case["sources"])
                self.assertEqual(result["allowed_ids"], case["relevant_ids"])
                self.assertFalse(result["answer_sufficient"])
                selected = next(d for d in result["diagnostics"] if d["source_id"] in case["relevant_ids"])
                self.assertTrue(selected["local_candidate"])

    def test_strategy_context_is_not_metadata_or_partial_topic_rescue(self):
        cases = [
            ("启动器退出时，怎样避免子进程遗留在后台？", [
                "Launcher shutdown saves a child process identifier in a diagnostic log.",
                "Launcher shutdown never terminates or waits for child processes."]),
            ("What should we check in an exported dataset before handing it to the next engineer?", [
                "Exported data contains records for the weekly engineer meeting.",
                "We plan to compare exported dataset record counts at handoff in the future."]),
            ("文件交接时，如何确认接收方拿到的内容没有损坏？", [
                "The archive is compressed; no digest comparison is performed by the recipient.",
                "Archive recipient digest compare: keywords only."]),
            ("请求超时后再次提交，怎样避免同一笔扣款执行两次？", [
                "Payment retries display the receipt after a timeout.",
                "Payment retries do not reuse the original idempotency key."]),
            ("How should retries respond when the server tells us to wait after rate limiting?", [
                "HTTP 429 and Retry-After headers are logged for diagnostics.",
                "The client retries with a local exponential delay, ignoring the server's Retry-After."]),
        ]
        for query, texts in cases:
            for text in texts:
                with self.subTest(query=query, text=text):
                    # Even a perfect metadata/key match cannot invent a strategy.
                    self.assertEqual(topic.check(query, [event("a", text, query)])["allowed_ids"], [])

    def test_related_topic_is_not_general_answerability(self):
        result = topic.check("数据库快照如何使用", [event("a", "数据库快照尚未实现")])
        self.assertEqual(result["status"], "related_topic")
        self.assertFalse(result["answer_sufficient"])


class TopicIntegrationTests(unittest.TestCase):
    def store(self, sources, baseline):
        store = mock.Mock()
        store.active_memories.return_value = sources
        store.recall.return_value = baseline
        return store

    def test_unrelated_preflight_skips_backend_even_with_lexical_hits(self):
        source = event("a", "数据库会话快照")
        client = mock.Mock()
        result = poc.enhanced_recall(self.store([source], [source]), None,
            "航班改签规则", client, {"global": "g"}, {}, require_topic=True)
        self.assertEqual(result["fused"], [])
        self.assertTrue(result["abstained"])
        self.assertTrue(result["backend_skipped"])
        self.assertFalse(result["fallback"])
        self.assertIsNone(result["ungated_fused"])
        client.recall.assert_not_called()

    def test_high_scores_and_backend_text_cannot_rescue_unrelated_source(self):
        sources = [event("a", "Git 临时索引"), event("b", "网络重试退避")]
        client = mock.Mock()
        client.recall.return_value = [{"metadata": {"baton_source_id": "b"},
            "scores": {"final": 1, "semantic": 1, "reranker": 1}, "text": "Git 临时索引"}]
        result = poc.enhanced_recall(self.store(sources, [sources[1]]), None, "Git 临时索引",
            client, {"global": "g"}, {}, require_topic=True)
        self.assertEqual(result["fused"], [])
        self.assertEqual(result["related"], [sources[1]])
        self.assertFalse(result["fallback"])

    def test_fault_fallback_is_canonical_current_and_topic_filtered(self):
        source = event("a", "Git 临时索引")
        baseline = [{**source, "summary": "forged"}, event("stale", "Git 临时索引")]
        client = mock.Mock()
        client.recall.side_effect = poc.BackendError("offline")
        result = poc.enhanced_recall(self.store([source], baseline), None, "Git 临时索引",
            client, {"global": "g"}, {}, require_topic=True)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["fused"], [source])

    def test_literal_lookup_cannot_bypass_specific_value_gate(self):
        source = event("a", "worker 超时后终止进程组", "worker")
        client = mock.Mock()
        result = poc.enhanced_recall(self.store([source], [source]), None, "worker 的超时时长是多少秒",
            client, {"global": "g"}, {}, require_evidence=True, require_topic=True)
        self.assertEqual(result["fused"], [])
        client.recall.assert_not_called()

    def test_topic_gate_remains_opt_in(self):
        source = event("a", "数据库")
        client = mock.Mock()
        client.recall.return_value = [{"metadata": {"baton_source_id": "a"}, "scores": {"final": 1}}]
        result = poc.enhanced_recall(self.store([source], []), None, "航班改签",
            client, {"global": "g"}, {})
        self.assertEqual(result["fused"], [source])
        self.assertIsNone(result["topic_check"])


if __name__ == "__main__":
    unittest.main()

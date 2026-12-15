"""Finite strategy context regressions, never paid/model-driven tests."""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_memory_topic as topic
from baton_memory_strategy import request


def source(text, key="context"):
    return {"id": "a", "summary": text, "memory_key": key}


class StrategyTests(unittest.TestCase):
    def test_alternate_bilingual_forms_and_advice_are_relevant_not_proof(self):
        cases = [
            ("How do we handle children when the launcher shuts down?",
             "启动器退出后结束子进程，并等待子进程退出。"),
            ("How should exported data be verified before handoff?",
             "导出数据交付前核对行数，并记录不一致的结果。"),
            ("How can the receiver check archive integrity at file handoff?",
             "接收方对下载文件计算校验和并比对后接受交付。"),
            ("How do we avoid duplicate payments when retrying?",
             "支付重试复用原幂等键，返回首次处理结果。"),
            ("How should retries wait after rate limiting?",
             "On HTTP 429, the client honors Retry-After and waits before retrying."),
            ("文件交接时，如何确认接收方拿到的内容没有损坏？",
             "The recipient should compare the archive digest with the sender digest before accepting the archive."),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                result = topic.check(query, [source(text)])
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertFalse(result["answer_sufficient"])
                self.assertTrue(result["diagnostics"][0]["strategy_supported"])

    def test_property_nouns_and_technical_identifiers_stay_strict(self):
        text = "Launcher shutdown sends a termination signal to its child group and waits for children to exit."
        for query in [
            "启动器退出时，怎样避免子进程遗留？它的旅行保险条款是什么？",
            "How should launcher shutdown handle child process group cleanup for gRPC?",
            "How should launcher shutdown handle child processes for `missing_id`?",
            "How should launcher shutdown handle child processes for release_9?",
            "How should launcher shutdown handle child processes insurance?",
        ]:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])
        self.assertEqual(topic.property_subjects("启动器的运行模式是什么")[0], ["运行模式"])
        self.assertEqual(topic.property_subjects("启动器的继续运行模式是什么")[0], ["继续运行模式"])

    def test_technical_identifier_cannot_borrow_a_different_statement(self):
        query = "How should launcher shutdown handle child processes for `worker_v2`?"
        text = ("Launcher shutdown sends a termination signal to its child group and waits for children to exit. "
                "worker_v2 is the logging display name.")
        self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_negation_contractions_examples_and_keyword_lists_reject(self):
        query = "How do we avoid duplicate payments when retrying?"
        texts = [
            "Payment retries don't reuse the original idempotency key.",
            "Payment retries cannot reuse the original idempotency key.",
            "Example: Payment retries reuse the original idempotency key.",
            "If payments retry, reuse the original idempotency key.",
            "The payment retries idempotency key reuse.",
            "Keywords: the payment retries reuse an idempotency key.",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text, query)])["allowed_ids"], [])

    def test_same_source_and_same_named_child_are_required(self):
        query = "启动器退出时，怎样避免子进程遗留在后台？"
        parts = [source("Launcher shutdown terminates its child group."),
                 {"id": "b", "summary": "The launcher waits for children to exit.", "memory_key": "context"}]
        self.assertEqual(topic.check(query, parts)["allowed_ids"], [])
        self.assertEqual(topic.check(query, [source(
            "Launcher shutdown terminates child Alpha and waits for child Beta to exit.")])["allowed_ids"], [])
        self.assertEqual(topic.check(query, [source(
            "Launcher shutdown terminates child Alpha and waits for child Alpha to exit.")])["allowed_ids"], ["a"])

    def test_artifact_names_cannot_be_composed_into_integrity_context(self):
        query = "文件交接时，如何确认接收方拿到的内容没有损坏？"
        text = "The recipient compares the SHA-256 digest of orders.csv with the digest of inventory.csv before file handoff."
        self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])
        self.assertEqual(topic.check(query, [source(
            "The recipient computes the digest of the archive and compares font styles at handoff.")])["allowed_ids"], [])

    def test_rate_limit_context_needs_server_directive_not_local_delay(self):
        query = "How should retries wait after rate limiting?"
        texts = [
            "The client logs HTTP 429 and Retry-After for the support team.",
            "The client uses a local delay after HTTP 429 and ignores Retry-After.",
            "The HTTP 429 Retry-After wait schedule.",
            "The client respects Retry-After but does not wait after HTTP 429.",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text, query)])["allowed_ids"], [])

    def test_tail_denials_and_multiline_examples_cannot_become_strategies(self):
        query = "How do we avoid duplicate payments when retrying?"
        texts = [
            "Payment retries reuse the original idempotency key but this is not implemented.",
            "Example\nPayment retries reuse the original idempotency key.",
            "Examples:\nPayment retries reuse the original idempotency key.",
            "e.g. Payment retries reuse the original idempotency key.",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_mechanism_object_cannot_be_borrowed_from_another_action(self):
        cases = [
            ("How do we avoid duplicate payments when retrying?",
             "Payment retries reuse the API credential, while an idempotency key is only logged."),
            ("文件交接时，如何确认接收方拿到的内容没有损坏？",
             "The recipient computes the archive digest, reads a report, and compares it with a template at handoff."),
        ]
        for query, text in cases:
            with self.subTest(query=query):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_action_and_object_must_share_a_mechanism_clause(self):
        cases = [
            ("How should exported data be verified before handoff?",
             "At exported data handoff, we check spelling, and the report lists row counts."),
            ("How do we avoid duplicate payments when retrying?",
             "Payment retries log receipts, and the cache reuses the original idempotency key."),
            ("How should launcher shutdown handle child processes?",
             "Launcher shutdown terminates a logger and inspects child processes and waits for them to exit."),
            ("How should retries wait after rate limiting?",
             "After HTTP 429 the client honors a local schedule, and logs Retry-After while waiting."),
        ]
        for query, text in cases:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_requested_actor_cannot_borrow_another_actor_method(self):
        query = "How do we avoid duplicate payments when retrying for `client_b`?"
        for text in [
            "client_b logs receipts, while client_a payment retries reuse the original idempotency key.",
            "client_b logs receipts and client_a payment retries reuse the original idempotency key.",
            "client_a payment retries reuse the original idempotency key and log receipts for client_b.",
        ]:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])
        text = "client_b payment retries reuse the original idempotency key."
        self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], ["a"])

    def test_unnamed_different_children_and_artifacts_are_not_one_method(self):
        cases = [
            ("How should launcher shutdown handle child processes?",
             "Launcher shutdown terminates one child and waits for another child to exit."),
            ("启动器退出时，怎样避免子进程遗留在后台？",
             "启动器退出时结束一个子进程，并等待另一个子进程退出。"),
            ("文件交接时，如何确认接收方拿到的内容没有损坏？",
             "The recipient compares the digest of the received archive with a different archive digest at file handoff."),
        ]
        for query, text in cases:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_common_nonfactual_forms_cannot_supply_a_strategy(self):
        query = "How do we avoid duplicate payments when retrying?"
        for text in [
            "支付重试未复用原幂等键。", "支付重试不再复用原幂等键。",
            "Payment retries don’t reuse the original idempotency key.",
            "假如发生支付重试，复用原幂等键。", "支付重试打算复用原幂等键。",
            "举例说明：支付重试复用原幂等键。",
            "支付重试复用原幂等键，但尚未部署。",
        ]:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])

    def test_alternative_tail_does_not_erase_a_method_denial(self):
        query = "How do we avoid duplicate payments when retrying?"
        for tail in ("rather than issuing a second charge", "instead of issuing a second charge"):
            for denial in (", but this is not implemented.", ", this is not implemented.",
                           ", although this is not implemented."):
                text = "Payment retries reuse the original idempotency key " + tail + denial
                with self.subTest(text=text):
                    self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], [])
            positive = "Payment retries reuse the original idempotency key " + tail + "."
            self.assertEqual(topic.check(query, [source(positive)])["allowed_ids"], ["a"])

    def test_whitespace_does_not_disable_strategy_enforcement(self):
        query = "How do we avoid duplicate payments when retrying?"
        for padding in (" ", "\t", "\n", "　"):
            with self.subTest(padding=padding):
                result = topic.check(padding + query + padding, [source("Payment retries log receipts.")])
                self.assertEqual(result["allowed_ids"], [])
                self.assertEqual(result["diagnostics"][0]["strategy_required"], "payment_retry")
                self.assertEqual(topic.check(padding + query, [source(
                    "Payment retries reuse the original idempotency key.")])["allowed_ids"], ["a"])

    def test_english_subject_uses_the_supported_bilingual_mechanism(self):
        query = "How should the launcher handle child processes during shutdown?"
        result = topic.check(query, [source("启动器退出后结束子进程，并等待子进程退出。")])
        self.assertEqual(result["allowed_ids"], ["a"])
        self.assertTrue(result["diagnostics"][0]["anchors_supported"])
        self.assertFalse(result["answer_sufficient"])

    def test_supported_action_vocabulary_has_matching_mechanism_forms(self):
        cases = [
            ("How should exported data be verified before handoff?",
             "The engineer verifies exported data row counts before handoff."),
            ("How should launcher shutdown handle child processes?",
             "During launcher shutdown, the runner terminates its subprocesses and waits for them to exit."),
        ]
        for query, text in cases:
            with self.subTest(text=text):
                self.assertEqual(topic.check(query, [source(text)])["allowed_ids"], ["a"])

    def test_outcome_negation_and_paired_not_only_do_not_deny_the_method(self):
        query = "How do we avoid duplicate payments when retrying?"
        for text in [
            "Payment retries reuse the original idempotency key and return no errors.",
            "Payment retries reuse the original idempotency key without creating duplicate charges.",
            "Payment retries not only reuse the original idempotency key but also return the first result.",
        ]:
            with self.subTest(text=text):
                result = topic.check(query, [source(text)])
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertFalse(result["answer_sufficient"])
        # Removing result negation must not remove denial of the method itself.
        self.assertEqual(topic.check(query, [source(
            "Payment retries return no errors without reusing the original idempotency key.")])["allowed_ids"], [])

    def test_explicit_records_still_use_existing_relation_gate(self):
        for query in [
            "Which note records how an idempotency key prevents duplicate order creation when POST is retried?",
            "哪条记录说明发送方与接收方对同一份导出文件比对了 SHA-256？",
            "数据库快照如何使用",
        ]:
            with self.subTest(query=query):
                self.assertIsNone(request(query))


if __name__ == "__main__":
    unittest.main()

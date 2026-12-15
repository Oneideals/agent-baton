"""Finite relation support tests; no network, model or external state."""
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_memory_relation as relation


class RelationTests(unittest.TestCase):
    child = "Which record says a worker force-killed a child and collected that same child's exit status?"
    key = "Which record says the same leaked API key was removed from shared logs, revoked and rotated?"
    approval = "Which record names the approver who authorized release 4.2 of the catalog service for production?"

    def check(self, query, text):
        request = relation.request(query)
        self.assertIsNotNone(request)
        return relation.supported(request, text)

    def test_multiple_explicit_entities_cannot_share_one_statement(self):
        cases = [
            (self.child, "The worker force-killed child Alpha and collected child Beta's exit status."),
            (self.child, "The worker force-killed child_a and collected child_b's exit status."),
            (self.key, "The leaked API key key_a was removed from shared logs, and API key key_b was revoked and rotated."),
            (self.key, "The leaked reporting API key was removed from shared logs, and deployment API key was revoked and rotated."),
            (self.approval, "catalog service release 4.2 preparation finished, and billing service release 4.2 was approved for production by reviewer_a."),
            (self.approval, "catalog service release 4.2 preparation finished, and release 3.0 was approved for production by reviewer_a."),
            (self.approval, "catalog service release 4.2 was approved for production by release owner."),
        ]
        for query, text in cases:
            with self.subTest(text=text):
                self.assertFalse(self.check(query, text))

    def test_nonfacts_and_unlinked_statements_do_not_supply_relations(self):
        cases = [
            "e.g. The worker force-killed its child and collected that child's exit status.",
            "Example:\nThe worker force-killed its child and collected that child's exit status.",
            "The worker may force-kill its child and collect that child's exit status.",
            "The worker force-killed its child. A separate runner collected a child's exit status.",
            "The worker force-killed its child but did not collect its exit status.",
            "The following keywords: worker child force-killed and collected exit status.",
            "The worker child force-killed collected exit status.",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(self.check(self.child, text))
        for text in [
            "The worker not only force-killed its child but also collected that child's exit status.",
            "No errors occurred while the worker force-killed its child and collected that child's exit status.",
            "The worker force-killed child_a and collected child_a's exit status.",
        ]:
            with self.subTest(text=text):
                self.assertTrue(self.check(self.child, text))

    def test_approval_name_and_scope_are_affirmatively_bound(self):
        for text in [
            "catalog service release 4.2 was approved for production by reviewer_a.",
            "catalog service release 4.2 was approved for production, approver=reviewer_a.",
        ]:
            with self.subTest(text=text):
                self.assertTrue(self.check(self.approval, text))
        self.assertFalse(relation.supported(relation.request(self.approval),
            "billing service release 4.2 was approved for production by reviewer_a."))

    def test_unsupported_ordinary_queries_do_not_become_answer_proofs(self):
        for query in ["Clean up child processes after timeout", "Who must approve release?", "Detect corruption before handoff"]:
            with self.subTest(query=query):
                self.assertIsNone(relation.request(query))
                self.assertTrue(relation.supported(None, ""))


if __name__ == "__main__":
    unittest.main()

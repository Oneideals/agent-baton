"""The empty engine must fail closed and never claim success."""
from __future__ import annotations

import unittest

from adapters.hindsight.capabilities import (
    REFERENCE_COMMIT,
    REFERENCE_EMBEDDING_DIMENSIONS,
    REFERENCE_EMBEDDING_MODEL,
    REFERENCE_VERSION,
    empty_capabilities,
    reference_capabilities,
)
from adapters.hindsight.empty_engine import EmptyEngine
from adapters.hindsight.protocol import CAPABILITY_NAMES, EngineDocument, EngineStatus, InternalEngine


class EmptyEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = EmptyEngine()

    def test_is_protocol_compatible(self) -> None:
        self.assertIsInstance(self.engine, InternalEngine)

    def test_capabilities_are_all_false(self) -> None:
        capabilities = self.engine.capabilities()
        self.assertEqual(capabilities.version, "none")
        self.assertEqual(set(capabilities.capabilities), set(CAPABILITY_NAMES))
        self.assertFalse(any(capabilities.capabilities.values()))

    def test_retain_is_unavailable(self) -> None:
        result = self.engine.retain(EngineDocument(memory_id="mem_01", revision=1, text="x"))
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertEqual(result.error.code, "engine_unavailable")
        self.assertFalse(result.error.retryable)

    def test_operation_status_preserves_id_and_fails(self) -> None:
        result = self.engine.operation_status("op_01")
        self.assertEqual(result.operation_id, "op_01")
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertIsNotNone(result.error)

    def test_recall_is_unavailable(self) -> None:
        result = self.engine.recall("query", scopes=[{"tenant_id": "t", "scope_id": "s", "scope_type": "project"}])
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertEqual(result.hits, ())
        self.assertEqual(result.error.code, "engine_unavailable")

    def test_read_document_returns_no_document(self) -> None:
        result = self.engine.read_document("mem_01", 1)
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertIsNone(result.document)
        self.assertIsNotNone(result.error)

    def test_remove_document_is_unavailable(self) -> None:
        result = self.engine.remove_document("mem_01", 1)
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertIsNotNone(result.error)

    def test_reflect_is_unavailable_and_empty(self) -> None:
        result = self.engine.reflect("query", scopes=[])
        self.assertEqual(result.status, EngineStatus.UNAVAILABLE)
        self.assertEqual(result.text, "")
        self.assertEqual(result.citations, ())
        self.assertIsNotNone(result.error)

    def test_no_method_ever_returns_ok_or_empty(self) -> None:
        results = [
            self.engine.retain(EngineDocument(memory_id="m", revision=1, text="t")),
            self.engine.operation_status("op"),
            self.engine.recall("q", scopes=[]),
            self.engine.read_document("m", 1),
            self.engine.remove_document("m", 1),
            self.engine.reflect("q", scopes=[]),
        ]
        for result in results:
            self.assertNotIn(result.status, {EngineStatus.OK, EngineStatus.EMPTY})


class ReferenceCapabilitiesTest(unittest.TestCase):
    def test_pins_are_specific(self) -> None:
        self.assertEqual(REFERENCE_VERSION, "1.3.2")
        self.assertEqual(REFERENCE_COMMIT, "a37f1f3bc7541195ffbb1492b34d957198475698")
        self.assertEqual(REFERENCE_EMBEDDING_MODEL, "intfloat/multilingual-e5-small")
        self.assertEqual(REFERENCE_EMBEDDING_DIMENSIONS, 384)

    def test_reference_declares_every_capability(self) -> None:
        capabilities = reference_capabilities()
        self.assertEqual(set(capabilities.capabilities), set(CAPABILITY_NAMES))
        self.assertTrue(all(capabilities.capabilities.values()))

    def test_empty_and_reference_differ(self) -> None:
        self.assertNotEqual(empty_capabilities().version, reference_capabilities().version)
        self.assertFalse(any(empty_capabilities().capabilities.values()))


if __name__ == "__main__":
    unittest.main()

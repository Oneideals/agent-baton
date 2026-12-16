"""Pinned Hindsight reference facts and capability probes (M0.2).

Pinning is deliberate: M0.5 compares the reference version with the then-stable
release, and the upgrade runbook needs to reproduce the same engine.  Update
these constants only together with a new validation record.
"""
from __future__ import annotations

from .protocol import CAPABILITY_NAMES, EngineCapabilities

REFERENCE_VERSION = "1.3.2"
REFERENCE_COMMIT = "a37f1f3bc7541195ffbb1492b34d957198475698"
REFERENCE_EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
REFERENCE_EMBEDDING_SNAPSHOT = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
REFERENCE_EMBEDDING_DIMENSIONS = 384
REFERENCE_RERANK_MODEL = "hindsight-ai/hs-rerank-1"
REFERENCE_RERANK_SNAPSHOT = "6bc7caf42bfcd5873ed76309cd0785cb1f550f51"
REFERENCE_CPU_BATCH_SIZE = 32


def reference_capabilities() -> EngineCapabilities:
    return EngineCapabilities(
        version=REFERENCE_VERSION,
        capabilities={name: True for name in CAPABILITY_NAMES},
        notes=f"pinned commit {REFERENCE_COMMIT}",
    )


def empty_capabilities() -> EngineCapabilities:
    return EngineCapabilities(
        version="none",
        capabilities={name: False for name in CAPABILITY_NAMES},
        notes="empty engine used before an engine is configured",
    )

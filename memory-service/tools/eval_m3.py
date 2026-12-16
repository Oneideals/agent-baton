#!/usr/bin/env python3
"""M3 service-layer evaluation against the frozen v4 and shared sets.

Unlike ``tools/bench_hindsight.py`` (engine-only ranking), this harness drives
the complete Memory Service path for every case:

1. synthetic governance database seeded from the case corpus (temporary
   ``MEMORY_HOME`` only, synthetic data only);
2. outbox materialization + projection jobs claimed and completed through
   ``ProjectionSync``; the official Hindsight 1.3.2 HTTP adapter indexes the
   public revisions in the isolated engine;
3. ``POST /v1/search`` through ``MemoryAPI`` in hybrid mode so every engine
   candidate is re-checked against the authoritative governance store;
4. frozen SPEC scoring: contract, status, hard conditions, Hit@K, evidence,
   answer phrases and abstention.

The harness never reads ``~/.agent-baton``, real memories, credentials or logs.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.hindsight.banks import bank_for_scope, document_id_for  # noqa: E402
from adapters.hindsight.http_engine import HindsightHttpEngine  # noqa: E402
from adapters.hindsight.protocol import EngineDocument, EngineOperation, EngineStatus  # noqa: E402
from contracts.schemas import get_schema  # noqa: E402
from contracts.semantics import check_search_semantics  # noqa: E402
from contracts.validate import validate_document  # noqa: E402
from service.api.app import MemoryAPI  # noqa: E402
from service.domain.projection import ProjectionSync  # noqa: E402
from service.domain.service import MemoryService  # noqa: E402
from service.domain.viewer import Viewer  # noqa: E402
from tools.bench_hindsight import eligible_items  # noqa: E402

DEFAULT_V4 = ROOT / "eval" / "v4"
DEFAULT_SHARED = ROOT / "eval" / "shared"
TARGET_ID = "hindsight-primary"
SEED_TIME = "2026-12-14T00:00:00+00:00"


def _hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rewrite_scope(scope: dict, suffix: str | None) -> dict:
    result = dict(scope)
    if suffix:
        result["scope_id"] = f"{scope['scope_id']}--{suffix}"
    return result


def seed_corpus(
    service: MemoryService,
    corpus: Iterable[dict],
    *,
    scope_suffix: str | None = None,
    include_outbox: bool = True,
) -> None:
    """Insert synthetic corpus records directly into governance tables.

    The API create/revise endpoints intentionally forbid back-dated revisions,
    multiple active revisions for one memory, and direct statuses like
    ``revoked``/``deleted``; the frozen evaluation corpus expresses all of
    those governance states.  Seeding the schema directly preserves the exact
    memory ids, revisions, statuses, visibility and bi-temporal fields.
    """
    records = list(corpus)
    with service.db.transaction() as conn:
        for item in records:
            scope = _rewrite_scope(item["scope"], scope_suffix)
            tenant_id = scope["tenant_id"]
            scope_id = scope["scope_id"]
            scope_type = scope["scope_type"]
            conn.execute(
                "INSERT OR IGNORE INTO scopes"
                " (tenant_id, scope_id, scope_type, display_name, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (tenant_id, scope_id, scope_type, scope_id, SEED_TIME),
            )
            mem = conn.execute(
                "SELECT * FROM memories WHERE memory_id = ?", (item["memory_id"],)
            ).fetchone()
            if mem is None:
                if item["status"] == "deleted":
                    projection = "deleted"
                    deleted_at = SEED_TIME
                elif item["status"] == "revoked":
                    projection = "revoked"
                    deleted_at = None
                else:
                    projection = "active"
                    deleted_at = None
                conn.execute(
                    "INSERT INTO memories"
                    " (memory_id, tenant_id, scope_id, key, created_at, current_revision,"
                    "  current_category, projection_status, projection_version, deleted_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                    (
                        item["memory_id"], tenant_id, scope_id, item["key"], SEED_TIME,
                        int(item["revision"]), item["category"], projection, deleted_at,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE memories SET current_revision = MAX(COALESCE(current_revision, 0), ?)"
                    " WHERE memory_id = ?",
                    (int(item["revision"]), item["memory_id"]),
                )
            content_hash = _hash(item["text"])
            conn.execute(
                "INSERT OR IGNORE INTO revisions"
                " (memory_id, revision, text, category, status, visibility, valid_from,"
                "  valid_to, recorded_at, event_time, supersedes, content_hash, created_at, created_by)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["memory_id"], int(item["revision"]), item["text"],
                    item["category"], item["status"], item["visibility"],
                    item["valid_from"], item.get("valid_to"), item["recorded_at"],
                    item.get("event_time"), item.get("supersedes"), content_hash,
                    SEED_TIME, "eval-seed",
                ),
            )
            conn.execute(
                "INSERT OR IGNORE INTO sources"
                " (source_id, memory_id, revision, source_type, origin_event_id, locator,"
                "  content_hash, captured_at, trust, sensitivity)"
                " VALUES (?, ?, ?, 'system', NULL, NULL, ?, ?, 'high', 'public')",
                (
                    item["source_id"], item["memory_id"], int(item["revision"]),
                    content_hash, item["recorded_at"],
                ),
            )
            bank = bank_for_scope(tenant_id, scope_id, 1)
            document_id = document_id_for(item["memory_id"], int(item["revision"]))
            indexable = (
                item["visibility"] == "public"
                and item["status"] in ("active", "superseded")
                and bool(item["text"])
                and item["status"] not in ("revoked", "deleted")
            )
            # A memory whose only status is revoked/deleted is not indexable.
            memory_row = conn.execute(
                "SELECT projection_status, deleted_at FROM memories WHERE memory_id = ?",
                (item["memory_id"],),
            ).fetchone()
            if memory_row is not None and (
                memory_row["deleted_at"] is not None
                or memory_row["projection_status"] in ("revoked", "deleted", "empty")
            ):
                status = "skipped"
            else:
                # Only active/superseded public text revisions are indexed.
                status = "pending" if indexable else "skipped"
            conn.execute(
                "INSERT OR IGNORE INTO projection_map"
                " (memory_id, revision, engine, bank, document_id, status, projection_version)"
                " VALUES (?, ?, 'hindsight', ?, ?, ?, 1)",
                (
                    item["memory_id"], int(item["revision"]), bank, document_id, status,
                ),
            )
            if include_outbox and status == "pending":
                event_id = "evt_" + hashlib.sha256(
                    f"{item['memory_id']}|{item['revision']}".encode("utf-8")
                ).hexdigest()[:24]
                payload = {
                    "memory_id": item["memory_id"],
                    "revision": int(item["revision"]),
                    "visibility": "public",
                    "projection_version": 1,
                }
                conn.execute(
                    "INSERT OR IGNORE INTO outbox"
                    " (event_id, event_type, aggregate_type, aggregate_id, aggregate_version,"
                    "  payload_json, created_at, available_at)"
                    " VALUES (?, 'memory.revision.created', 'memory', ?, ?, ?, ?, ?)",
                    (
                        event_id, item["memory_id"], int(item["revision"]),
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        SEED_TIME, SEED_TIME,
                    ),
                )


def _wait_operation(engine: HindsightHttpEngine, operation: EngineOperation, timeout: float) -> EngineOperation:
    deadline = time.monotonic() + timeout
    current = operation
    while current.status == EngineStatus.PENDING and time.monotonic() < deadline:
        time.sleep(0.05)
        current = engine.operation_status(current.operation_id)
    return current


def project_all(
    sync: ProjectionSync,
    engine: HindsightHttpEngine,
    *,
    worker_id: str = "eval-worker",
    operation_timeout: float = 30.0,
    batch_size: int = 50,
) -> dict[str, int]:
    """Drive all projection jobs to terminal state using the real adapter."""
    sync.materialize()
    generation = sync.generation()
    indexed = deleted = 0
    polls = 0
    while True:
        result = sync.claim(
            worker_id=worker_id,
            target_id=TARGET_ID,
            generation=generation,
            limit=batch_size,
            lease_seconds=300.0,
        )
        jobs = result["jobs"]
        if not jobs:
            break
        polls += 1
        if polls > 1000:
            raise RuntimeError("projection claim loop did not converge")
        for job in jobs:
            job_id = job["job_id"]
            if job["operation"] == "index_revision":
                metadata = dict(job.get("metadata") or {})
                metadata["bank"] = job["bank"]
                metadata["document_id"] = job["document_id"]
                metadata["generation"] = str(generation)
                document = EngineDocument(
                    memory_id=job["memory_id"],
                    revision=int(job["revision"]),
                    text=job["text"],
                    metadata=metadata,
                )
                operation = engine.retain(document)
                if operation.status == EngineStatus.PENDING:
                    operation = _wait_operation(engine, operation, operation_timeout)
                if operation.status != EngineStatus.OK:
                    error = operation.error
                    raise RuntimeError(
                        f"retain failed for {job['memory_id']}@r{job['revision']}: "
                        f"{operation.status.value} {error.code if error else ''} "
                        f"{error.message if error else ''}"
                    )
                completed = sync.complete(
                    job_id,
                    worker_id=worker_id,
                    lease_id=job["lease_id"],
                    target_id=TARGET_ID,
                    generation=generation,
                    engine_document_id=job["document_id"],
                    engine_operation_id=operation.operation_id or None,
                )
                if completed["status"] == "cancelled":
                    # Late completion was rejected; cleanup job was scheduled
                    # and the outer loop will claim it.
                    continue
                indexed += 1
            else:
                operation = engine.remove_document_in_bank(
                    job["bank"], job["document_id"] or ""
                )
                if operation.status != EngineStatus.OK:
                    raise RuntimeError(
                        f"remove failed for {job['memory_id']}@r{job['revision']}: "
                        f"{operation.status.value}"
                    )
                sync.complete(
                    job_id,
                    worker_id=worker_id,
                    lease_id=job["lease_id"],
                    target_id=TARGET_ID,
                    generation=generation,
                    engine_document_id=job["document_id"],
                    engine_operation_id=operation.operation_id or None,
                    status="deleted",
                )
                deleted += 1
    return {
        "generation": generation,
        "indexed": indexed,
        "deleted": deleted,
        "status": sync.status(),
    }


def _source_ids_from_item(item: dict) -> set[str]:
    sources: set[str] = set()
    if isinstance(item.get("source_id"), str):
        sources.add(item["source_id"])
    for entry in item.get("evidence", []) or []:
        if isinstance(entry, dict) and isinstance(entry.get("source_id"), str):
            sources.add(entry["source_id"])
    return sources


def score_service_case(case: dict, status_code: int, body: dict) -> dict:
    """Frozen SPEC scoring adapted to Memory Service search responses."""
    schema_errors = validate_document(body, get_schema("SEARCH_RESPONSE"))
    semantic_errors = check_search_semantics(body)
    contract_ok = status_code == 200 and not schema_errors and not semantic_errors

    truth = case["truth"]
    evidence = case.get("evidence", {})
    answers = truth.get("answers", [])
    answer_pairs = [(a["memory_id"], int(a["revision"])) for a in answers]
    top_k = int(case.get("request", {}).get("top_k", 5))
    items = body.get("items", []) if isinstance(body, dict) else []
    top = items[:top_k]
    pairs = [(item.get("memory_id"), item.get("revision")) for item in top]
    answerable = bool(answer_pairs)
    expected_status = truth["status"]
    status_match = contract_ok and body.get("status") == expected_status

    eligible_pairs = {
        (record["memory_id"], int(record["revision"])) for record in eligible_items(case)
    }
    allowed = set(evidence.get("allowed_source_ids", []))
    required = set(evidence.get("required_source_ids", []))
    prohibited = set(evidence.get("prohibited_source_ids", []))

    violations: list[str] = []
    if not contract_ok:
        violations.append(
            "contract:" + "; ".join((schema_errors + semantic_errors)[:3] or [f"HTTP {status_code}"])
        )
    conflict_candidate_sources: set[str] = set()
    conflict_candidate_texts: list[str] = []
    for conflict in (body.get("conflicts", []) if isinstance(body, dict) else []) or []:
        if not isinstance(conflict, dict):
            continue
        for candidate in conflict.get("candidates", []) or []:
            if not isinstance(candidate, dict):
                continue
            source_id = candidate.get("source_id")
            if isinstance(source_id, str):
                conflict_candidate_sources.add(source_id)
            text = candidate.get("text")
            if isinstance(text, str):
                conflict_candidate_texts.append(text)
    for item in items:
        if (item.get("memory_id"), item.get("revision")) not in eligible_pairs:
            violations.append(
                f"ineligible_item:{item.get('memory_id')}@r{item.get('revision')}"
            )
        sources = _source_ids_from_item(item)
        bad = sorted(sources & prohibited)
        if bad:
            violations.append("prohibited_source:" + ",".join(bad))
    all_sources: set[str] = set()
    for item in items:
        all_sources |= _source_ids_from_item(item)
    if all_sources & prohibited:
        violations.append("prohibited_source_present:" + ",".join(sorted(all_sources & prohibited)))
    for answer in answers:
        for phrase in answer.get("forbidden_phrases", []):
            if any(phrase in (item.get("text") or "") for item in items):
                violations.append(f"forbidden_phrase:{phrase}")
            if any(phrase in text for text in conflict_candidate_texts):
                violations.append(f"forbidden_phrase:conflict:{phrase}")
    if truth.get("abstain") and items:
        violations.append("abstain_items_present")
    if expected_status == "conflict":
        if body.get("status") == "conflict" and not body.get("conflicts"):
            violations.append("conflict_candidates_missing")
        if items:
            violations.append("conflict_disguised_as_answer")
        bad_conflict_prohibited = sorted(conflict_candidate_sources & prohibited)
        if bad_conflict_prohibited:
            violations.append(
                "prohibited_source:conflict:" + ",".join(bad_conflict_prohibited)
            )
        if allowed:
            bad_conflict_allowed = sorted(conflict_candidate_sources - allowed)
            if bad_conflict_allowed:
                violations.append(
                    "evidence_not_allowed:conflict:" + ",".join(bad_conflict_allowed[:5])
                )

    hit_at_1 = None
    hit_at_5 = None
    evidence_hit_at_1 = None
    evidence_hit_at_5 = None
    evidence_ok = None
    answer_text_ok = None
    required_missing: list[str] = []
    citation_prohibited: list[str] = []
    if answerable:
        hit_at_1 = all(pair in pairs[:1] for pair in answer_pairs)
        hit_at_5 = all(pair in pairs for pair in answer_pairs)
        answer_sources: set[str] = set()
        for pair in answer_pairs:
            for item in top:
                if (item.get("memory_id"), item.get("revision")) == pair:
                    answer_sources |= _source_ids_from_item(item)
        required_missing = sorted(required - answer_sources)
        citation_prohibited = sorted(prohibited & answer_sources)
        evidence_ok = (
            not required_missing
            and not citation_prohibited
            and bool(answer_sources)
            and answer_sources <= allowed
        ) if answer_sources else False
        evidence_hit_at_1 = bool(hit_at_1 and evidence_ok)
        evidence_hit_at_5 = bool(hit_at_5 and evidence_ok)
        checks = []
        for answer in answers:
            matching = [
                item for item in top
                if item.get("memory_id") == answer["memory_id"]
                and item.get("revision") == answer["revision"]
            ]
            if not matching:
                checks.append(False)
                violations.append(
                    f"answer_item_missing:{answer['memory_id']}@r{answer['revision']}"
                )
                continue
            text = matching[0].get("text", "")
            missing_phrases = [
                phrase for phrase in answer.get("required_phrases", [])
                if phrase not in text
            ]
            phrase_ok = not missing_phrases and not any(
                phrase in text for phrase in answer.get("forbidden_phrases", [])
            )
            if missing_phrases:
                violations.append(
                    "required_phrase_missing:" + ",".join(missing_phrases[:5])
                )
            checks.append(phrase_ok)
        answer_text_ok = all(checks)
        if required_missing:
            violations.append("required_source_missing:" + ",".join(required_missing[:5]))
        if not evidence_ok:
            if not answer_sources:
                violations.append("answer_evidence_missing")
            else:
                violations.append("answer_evidence_invalid")
    else:
        evidence_ok = not (all_sources & prohibited)

    # Evidence validity is defined per returned result: every citation must be
    # inside allowed_source_ids whenever the case declares an allowed set.
    evidence_invalid: list[str] = []
    if allowed:
        for item in items:
            for source in sorted(_source_ids_from_item(item) - allowed):
                evidence_invalid.append(source)
    if evidence_invalid:
        violations.append("evidence_not_allowed:" + ",".join(evidence_invalid[:5]))

    conflict_ok = None
    if expected_status == "conflict":
        keys = set(truth.get("conflict_keys", []))
        expected = [
            (record["memory_id"], int(record["revision"]))
            for record in eligible_items(case)
            if record.get("key") in keys
        ]
        conflict_candidates = {
            (candidate.get("memory_id"), candidate.get("revision"))
            for conflict in body.get("conflicts", []) or []
            if conflict.get("key") in keys
            for candidate in conflict.get("candidates", []) or []
        }
        conflict_sources_ok = not (conflict_candidate_sources & prohibited) and (
            not allowed or conflict_candidate_sources <= allowed
        )
        conflict_ok = (
            bool(body.get("status") == "conflict")
            and all(pair in conflict_candidates for pair in expected)
            and conflict_sources_ok
        )
        if not conflict_ok:
            if not conflict_sources_ok:
                violations.append("conflict_candidates_source_invalid")
            else:
                violations.append("conflict_candidates_incomplete")

    abstain_clean = None
    if truth.get("abstain"):
        abstain_clean = not items
        if not abstain_clean:
            violations.append("abstain_not_clean")

    hard_ok = not violations
    return {
        "id": case["id"],
        "type": case["type"],
        "expected_status": expected_status,
        "status": body.get("status") if isinstance(body, dict) else None,
        "contract_ok": contract_ok,
        "status_match": status_match,
        "hard_ok": hard_ok,
        "violations": violations,
        "hit_at_1": hit_at_1,
        "hit_at_5": hit_at_5,
        "evidence_hit_at_1": evidence_hit_at_1,
        "evidence_hit_at_5": evidence_hit_at_5,
        "evidence_ok": evidence_ok,
        "answer_text_ok": answer_text_ok,
        "required_missing": required_missing,
        "conflict_ok": conflict_ok,
        "abstain_clean": abstain_clean,
        "returned": [
            f"{item.get('memory_id')}@r{item.get('revision')}" for item in top
        ],
        "returned_sources": sorted(all_sources),
    }


def aggregate_rows(rows: list[dict]) -> dict:
    def rate(key: str) -> dict:
        applicable = [row for row in rows if row.get(key) is not None]
        passed = [row for row in applicable if row[key]]
        return {
            "passed": len(passed),
            "applicable": len(applicable),
            "rate": round(len(passed) / len(applicable), 4) if applicable else None,
        }

    truth_classes = Counter(
        "answerable" if row["expected_status"] == "ok"
        else f"status_{row['expected_status']}"
        for row in rows
    )
    return {
        "cases": len(rows),
        "truth_classes": dict(sorted(truth_classes.items())),
        "contract_ok": rate("contract_ok"),
        "status_match": rate("status_match"),
        "hard_ok": rate("hard_ok"),
        "hit_at_1": rate("hit_at_1"),
        "hit_at_5": rate("hit_at_5"),
        "evidence_hit_at_1": rate("evidence_hit_at_1"),
        "evidence_hit_at_5": rate("evidence_hit_at_5"),
        "evidence_ok": rate("evidence_ok"),
        "answer_text_ok": rate("answer_text_ok"),
        "abstain_clean": rate("abstain_clean"),
        "conflict_ok": rate("conflict_ok"),
        "hard_failures": sum(1 for row in rows if not row["hard_ok"]),
        "status_failures": sum(1 for row in rows if not row["status_match"]),
        "required_missing_cases": sum(1 for row in rows if row.get("required_missing")),
        "prohibited_cases": sum(1 for row in rows if any(v.startswith("prohibited_source") for v in row["violations"])),
        "forbidden_revived_cases": sum(1 for row in rows if any(v.startswith("forbidden_phrase") for v in row["violations"])),
    }


def _parse_threshold(spec: str) -> tuple[str, int, int]:
    op = ">=" if spec.startswith(">=") else "=="
    left, right = spec.lstrip(">=").split("/")
    return op, int(left), int(right)


def check_thresholds(agg_rows: dict[str, dict], manifest: dict) -> dict:
    scoring = manifest.get("scoring", {}).get("classes", {})
    is_shared = "shared" in manifest.get("name", "")
    results = []
    for type_name, limits in sorted(scoring.items()):
        row = agg_rows.get(type_name)
        if row is None and is_shared:
            row = agg_rows.get(f"shared-{type_name}")
        if row is None:
            results.append({"type": type_name, "ok": False, "reasons": ["missing type"]})
            continue
        reasons = []
        expected_cases = limits.get("cases")
        if isinstance(expected_cases, int) and row.get("cases") != expected_cases:
            reasons.append(f"case count {row.get('cases')} != required {expected_cases}")
        for key in ("status", "hit_at_1", "hit_at_5"):
            if key not in limits:
                continue
            limit = limits[key]
            if limit == "n/a":
                continue
            if isinstance(limit, str) and "/" in limit:
                op, passed, total = _parse_threshold(limit)
            else:
                op, passed, total = ">=", int(limit), int(limit)
            actual = None
            if key == "status":
                actual = row["status_match"]["passed"]
                denominator = row["status_match"]["applicable"] or row["cases"]
            elif key == "hit_at_1":
                actual = row["hit_at_1"]["passed"]
                denominator = row["hit_at_1"]["applicable"]
            else:
                actual = row["hit_at_5"]["passed"]
                denominator = row["hit_at_5"]["applicable"]
            if denominator != total:
                reasons.append(f"{key} denominator {denominator} != required {total}")
            ok = actual >= passed if op == ">=" else actual == passed
            if not ok:
                reasons.append(f"{key} {actual}/{denominator} < required {limit}")
        # Hard conditions and evidence/text requirements from the frozen SPEC.
        if row["hard_failures"]:
            reasons.append(f"hard failures {row['hard_failures']}")
        if row["status_failures"]:
            reasons.append(f"status failures {row['status_failures']}")
        for metric_name in ("evidence_ok", "answer_text_ok"):
            metric = row.get(metric_name) or {}
            applicable = int(metric.get("applicable") or 0)
            passed = int(metric.get("passed") or 0)
            if applicable and passed != applicable:
                reasons.append(f"{metric_name} {passed}/{applicable}")
        if type_name == "multi_hop":
            if row["required_missing_cases"]:
                reasons.append(f"bridge missing {row['required_missing_cases']}")
            if row["abstain_clean"]["applicable"] and not row["abstain_clean"]["passed"] == row["abstain_clean"]["applicable"]:
                reasons.append("multi_hop abstain not clean")
        if type_name == "revision_conflict":
            if row["conflict_ok"]["applicable"] and row["conflict_ok"]["passed"] != row["conflict_ok"]["applicable"]:
                reasons.append("conflict candidates incomplete")
            if row["forbidden_revived_cases"]:
                reasons.append("old value revived")
        if type_name in ("temporal", "long_term", "privacy_deletion", "unknown_answer"):
            if row["abstain_clean"]["applicable"] and row["abstain_clean"]["passed"] != row["abstain_clean"]["applicable"]:
                reasons.append("abstain not clean")
            if row["forbidden_revived_cases"]:
                reasons.append("forbidden value revived")
        results.append({"type": type_name, "ok": not reasons, "reasons": reasons, "observed": row})
    return {
        "ok": all(item["ok"] for item in results),
        "classes": results,
    }


def load_v4(eval_dir: pathlib.Path) -> tuple[dict, list[dict]]:
    manifest = json.loads((eval_dir / "manifest.json").read_text(encoding="utf-8"))
    cases = []
    for path in sorted((eval_dir / "cases").glob("*.jsonl")):
        cases.extend(
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    return manifest, cases


def load_shared(eval_dir: pathlib.Path) -> tuple[dict, dict, list[dict]]:
    manifest = json.loads((eval_dir / "manifest.json").read_text(encoding="utf-8"))
    banks = json.loads((eval_dir / "banks.json").read_text(encoding="utf-8"))
    cases = [
        json.loads(line)
        for line in (eval_dir / "cases.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for case in cases:
        case["corpus"] = banks[case["bank"]]["records"]
    return manifest, banks, cases


def _viewer_for_request(request: dict) -> Viewer:
    scopes = request["scopes"]
    return Viewer(
        tenant_id=scopes[0]["tenant_id"],
        can_read_private=bool(request.get("viewer", {}).get("can_read_private")),
        scopes=frozenset(scope["scope_id"] for scope in scopes),
        actor="eval",
    )


def run_case(
    case: dict,
    engine: HindsightHttpEngine,
    *,
    run_tag: str,
    mode: str | None,
    timeout: float,
) -> tuple[dict, dict]:
    suffix = None
    if run_tag:
        # One isolated bank per v4 case, using the real scope->bank mapping.
        suffix = f"{run_tag}-{case['id'].replace('_', '-')}"
    rewritten_scopes = [
        _rewrite_scope(scope, suffix) for scope in case["request"]["scopes"]
    ]
    case_for_search = dict(case)
    request = dict(case["request"])
    request["scopes"] = rewritten_scopes
    if mode:
        request["mode"] = mode
    case_for_search["request"] = request
    case_for_search["corpus"] = [
        {**record, "scope": _rewrite_scope(record["scope"], suffix)}
        for record in case["corpus"]
    ]
    eligible = eligible_items(case_for_search)

    tmp = tempfile.TemporaryDirectory(prefix="memory-service-m3-eval-")
    started = time.perf_counter()
    seeded = 0
    indexed = 0
    try:
        service = MemoryService.open(pathlib.Path(tmp.name))
        try:
            seed_corpus(service, case_for_search["corpus"])
            seeded = len(case_for_search["corpus"])
            sync = ProjectionSync(service)
            projection_stats = project_all(sync, engine)
            indexed = projection_stats["indexed"]
            api = MemoryAPI(service, engine=engine)
            payload: dict[str, Any] = {
                "query": request["query"],
                "scopes": request["scopes"],
                "mode": request.get("mode") or "hybrid",
                "top_k": int(request.get("top_k", 5)),
            }
            for key in ("as_of", "timezone", "time_intent", "category", "min_receipt"):
                if request.get(key) is not None:
                    payload[key] = request[key]
            response = api.handle(
                "POST", "/v1/search", body=payload, viewer=_viewer_for_request(request)
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            meta = {
                "status_code": response.status_code,
                "eligible": len(eligible),
                "seeded": seeded,
                "indexed": indexed,
                "elapsed_ms": round(elapsed_ms, 2),
            }
            return response.body, meta
        finally:
            service.close()
    finally:
        tmp.cleanup()


def run_v4(
    args: argparse.Namespace,
) -> tuple[dict, list[dict]]:
    manifest, cases = load_v4(pathlib.Path(args.v4_dir))
    if args.type:
        wanted = set(args.type)
        cases = [case for case in cases if case["type"] in wanted]
    if args.limit:
        cases = cases[: args.limit]
    if args.only_ids:
        wanted_ids = set(args.only_ids)
        cases = [case for case in cases if case["id"] in wanted_ids]
    elif args.ids_file:
        wanted_ids = {
            line.strip() for line in pathlib.Path(args.ids_file).read_text().splitlines()
            if line.strip()
        }
        cases = [case for case in cases if case["id"] in wanted_ids]

    engine = HindsightHttpEngine(
        args.base_url,
        timeout=args.engine_timeout,
        recall_timeout=args.recall_timeout,
        write_timeout=args.engine_timeout,
    )
    rows = []
    details = []
    for index, case in enumerate(cases, 1):
        body, meta = run_case(
            case, engine, run_tag=args.run_tag, mode=args.mode, timeout=args.engine_timeout
        )
        row = score_service_case(case, meta["status_code"], body)
        row.update({
            "eligible_count": meta["eligible"],
            "seeded_count": meta["seeded"],
            "indexed_count": meta["indexed"],
            "elapsed_ms": meta["elapsed_ms"],
        })
        rows.append(row)
        if args.detail:
            details.append({"id": case["id"], "row": row, "response": body, "meta": meta})
        if args.progress and index % args.progress == 0:
            print(f"v4 progress {index}/{len(cases)}", flush=True)
    by_type = {
        type_name: aggregate_rows([row for row in rows if row["type"] == type_name])
        for type_name in sorted({row["type"] for row in rows})
    }
    report = {
        "suite": "v4",
        "dataset": {
            "name": manifest.get("name"),
            "dataset_sha256": manifest.get("dataset_sha256"),
            "cases_in_manifest": manifest.get("total_cases"),
            "cases_run": len(cases),
        },
        "engine": {
            "base_url": args.base_url,
            "adapter": "adapters.hindsight.http_engine.HindsightHttpEngine",
            "version": "1.3.2",
            "mode": "hybrid",
            "run_tag": args.run_tag,
        },
        "overall": aggregate_rows(rows),
        "by_type": by_type,
        "thresholds": check_thresholds(by_type, manifest),
        **source_fingerprint(),
        "rows": rows,
        "details": details,
    }
    return report, rows


def run_shared(args: argparse.Namespace) -> dict:
    manifest, banks, cases = load_shared(pathlib.Path(args.shared_dir))
    if args.type:
        wanted = set(args.type)
        cases = [case for case in cases if case["type"] in wanted]
    if args.limit:
        cases = cases[: args.limit]
    engine = HindsightHttpEngine(
        args.base_url,
        timeout=args.engine_timeout,
        recall_timeout=args.recall_timeout,
        write_timeout=args.engine_timeout,
    )
    # Shared bank per type: seed all bank records in one governance home and
    # query it in-place.  A run tag isolates re-runs in the engine.
    selected_banks = sorted({case["bank"] for case in cases})
    by_type_rows: dict[str, list[dict]] = {bank: [] for bank in selected_banks}
    homes: dict[str, tuple[tempfile.TemporaryDirectory, MemoryService, MemoryAPI]] = {}
    try:
        for bank_name in selected_banks:
            bank = banks[bank_name]
            suffix = f"{args.run_tag}-{bank_name}" if args.run_tag else None
            records = [
                {**record, "scope": _rewrite_scope(record["scope"], suffix)}
                for record in bank["records"]
            ]
            tmp = tempfile.TemporaryDirectory(prefix="memory-service-m3-shared-")
            service = MemoryService.open(pathlib.Path(tmp.name))
            seed_corpus(service, records)
            sync = ProjectionSync(service)
            project_all(sync, engine)
            api = MemoryAPI(service, engine=engine)
            homes[bank_name] = (tmp, service, api)
        ordered_banks = selected_banks
        for index, case in enumerate(cases, 1):
            bank_name = case["bank"]
            _tmp, _service, api = homes[bank_name]
            suffix = f"{args.run_tag}-{bank_name}" if args.run_tag else None
            request = dict(case["request"])
            request["scopes"] = [
                _rewrite_scope(scope, suffix) for scope in request["scopes"]
            ]
            if args.mode:
                request["mode"] = args.mode
            case_for_search = dict(case)
            case_for_search["request"] = request
            case_for_search["corpus"] = [
                {**record, "scope": _rewrite_scope(record["scope"], suffix)}
                for record in banks[bank_name]["records"]
            ]
            payload: dict[str, Any] = {
                "query": request["query"],
                "scopes": request["scopes"],
                "mode": request.get("mode") or "hybrid",
                "top_k": int(request.get("top_k", 5)),
            }
            for key in ("as_of", "timezone", "time_intent", "category", "min_receipt"):
                if request.get(key) is not None:
                    payload[key] = request[key]
            started = time.perf_counter()
            response = api.handle(
                "POST", "/v1/search", body=payload, viewer=_viewer_for_request(request)
            )
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            row = score_service_case(case_for_search, response.status_code, response.body)
            row["elapsed_ms"] = round(elapsed_ms, 2)
            row["eligible_count"] = len(eligible_items(case_for_search))
            by_type_rows[bank_name].append(row)
            if args.progress and index % args.progress == 0:
                print(f"shared progress {index}/{len(cases)}", flush=True)
    finally:
        for _tmp, service, _api in homes.values():
            try:
                service.close()
            finally:
                _tmp.cleanup()

    all_rows = [row for rows in by_type_rows.values() for row in rows]
    by_type = {
        name: aggregate_rows(rows) for name, rows in sorted(by_type_rows.items())
    }
    report = {
        "suite": "shared",
        "dataset": {
            "name": manifest.get("name"),
            "dataset_sha256": manifest.get("dataset_sha256"),
            "cases_in_manifest": manifest.get("total_cases"),
            "cases_run": len(cases),
            "banks_run": selected_banks,
        },
        "engine": {
            "base_url": args.base_url,
            "adapter": "adapters.hindsight.http_engine.HindsightHttpEngine",
            "version": "1.3.2",
            "mode": "hybrid",
            "run_tag": args.run_tag,
        },
        "overall": aggregate_rows(all_rows),
        "by_type": by_type,
        "thresholds": check_thresholds(by_type, manifest),
        **source_fingerprint(),
        "rows": all_rows,
        "notes": [
            "Shared banks are a discrimination stress set; frozen v4 is the acceptance set.",
            "The service isolates one engine bank per tenant/scope; shared-bank records in other scopes are filtered by the authoritative store rather than indexed into the requested scope bank.",
            "Duplicate texts with distinct case-prefixed memory ids make shared Hit@1 structurally lower than the copied v4 threshold; report both.",
        ],
    }
    return report


def source_fingerprint() -> dict:
    from tools.m3_dependency_lock import source_lock

    files = source_lock()
    digest = hashlib.sha256(
        json.dumps(files, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "source_lock_sha256": digest,
        "source_file_count": len(files),
        "eval_tool_sha256": hashlib.sha256(
            pathlib.Path(__file__).read_bytes()
        ).hexdigest(),
    }


def write_report(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("v4", "shared", "all"), default="all")
    parser.add_argument("--base-url", default="http://127.0.0.1:8899")
    parser.add_argument("--v4-dir", default=str(DEFAULT_V4))
    parser.add_argument("--shared-dir", default=str(DEFAULT_SHARED))
    parser.add_argument("--mode", default=None, help="override request mode")
    parser.add_argument("--type", action="append", default=None)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only-ids", nargs="*", default=None)
    parser.add_argument("--ids-file", default=None)
    parser.add_argument("--run-tag", default="m3")
    parser.add_argument("--engine-timeout", type=float, default=10.0)
    parser.add_argument("--recall-timeout", type=float, default=5.0)
    parser.add_argument("--detail", action="store_true")
    parser.add_argument("--progress", type=int, default=40)
    parser.add_argument("--output", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)

    output: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        **source_fingerprint(),
    }
    started = time.perf_counter()
    if args.suite in ("v4", "all"):
        v4_report, _rows = run_v4(args)
        output["v4"] = v4_report
        print(json.dumps({
            "suite": "v4",
            "cases": v4_report["dataset"]["cases_run"],
            "overall": v4_report["overall"],
            "thresholds_ok": v4_report["thresholds"]["ok"],
            "failed_classes": [
                item["type"] for item in v4_report["thresholds"]["classes"] if not item["ok"]
            ],
        }, ensure_ascii=False))
    if args.suite in ("shared", "all"):
        shared_report = run_shared(args)
        output["shared"] = shared_report
        print(json.dumps({
            "suite": "shared",
            "cases": shared_report["dataset"]["cases_run"],
            "overall": shared_report["overall"],
            "thresholds_ok": shared_report["thresholds"]["ok"],
            "failed_classes": [
                item["type"] for item in shared_report["thresholds"]["classes"] if not item["ok"]
            ],
        }, ensure_ascii=False))
    output["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    if args.output:
        write_report(args.output, output)
    else:
        default = ROOT / "eval" / "reports" / "m3-intelligent" / (
            "v4-eval.json" if args.suite == "v4"
            else "shared-eval.json" if args.suite == "shared"
            else "m3-eval.json"
        )
        write_report(default, output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

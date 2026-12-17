"""M3 intelligent retrieval layered on the authoritative governance store.

The retrieval engine (Hindsight) is only a candidate generator.  Every engine
hit is re-read from the governance database, mapped to the revision that is
actually effective at the request's ``as_of``/``time_intent`` (including
explicitly closed historical validity windows), and checked for scope,
visibility, revocation/deletion, category and prohibition before it can be
returned as an answer.

Service-layer decisions on top of the candidate set:

* deterministic key path and receipt lookup;
* explicit and inferred conflict detection;
* bounded two-hop bridging through a shared identifier, with all bridge source
  ids attached to the answer evidence;
* category/lexical/engine reranking where engine scores are one signal only;
* evidence discipline: an answer whose requested attribute is absent is
  reported as ``insufficient_evidence`` (never as a guessed candidate), and a
  key whose only remaining rows are unrelated public distractors is ``empty``;
* degraded lexical fallback when the engine is unavailable.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable

from adapters.hindsight.protocol import EngineStatus
from service.retrieval.lexical import LexicalRetriever, _stored_time

_ASCII_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[._/-][A-Za-z0-9]+)*")
_CJK_RUN = re.compile(r"[一-鿿]+")

_ASCII_STOP = frozenset({
    "the", "a", "an", "of", "to", "in", "on", "for", "is", "are", "was",
    "were", "be", "been", "being", "what", "which", "how", "when", "where",
    "who", "why", "does", "do", "did", "should", "would", "could", "can",
    "will", "shall", "with", "and", "or", "by", "at", "from", "as", "it",
    "this", "that", "these", "those", "about", "if", "then", "than", "have",
    "has", "had", "not", "no", "yes", "you", "your", "we", "our", "they",
    "their", "my", "me", "i", "there", "here", "so", "such", "into", "over",
    "under", "after", "before", "between", "through", "during", "without",
    "need", "needs", "use", "uses", "used", "using", "get", "got", "make",
    "made", "also", "just", "any", "all", "some", "more", "most", "very",
})

# Plain lowercase English words that commonly appear as conversational or
# operational context in mixed Chinese/English questions (e.g. "上周 bug 修复
# 的原因", "为什么 log 里报 error").  In a mixed-script query with real CJK
# content terms these should not turn multi-hop evidence checking into a hard
# missing-ASCII abstention when the matching memory expresses the same idea in
# Chinese.  Concrete identifiers (hard anchors, mixed-case names, digits,
# underscores, paths) and ordinary lowercase entity tokens remain anchors.
_GENERIC_ASCII_QUERY_WORDS = frozenset({
    "bug", "bugs", "error", "errors", "exception", "exceptions",
    "log", "logs", "logging", "config", "configs", "configuration",
    "configurations", "release", "releases", "memory", "memories",
    "token", "tokens", "service", "services", "server", "servers",
    "issue", "issues", "problem", "problems", "failure", "failures",
    "fix", "fixes", "fixed", "change", "changes", "update", "updates",
    "feature", "features", "deploy", "deployment", "cache", "queue",
    "worker", "workers", "job", "jobs", "file", "files", "path", "paths",
    "request", "requests", "response", "responses", "event", "events",
    "test", "tests", "build", "run", "env", "environment",
    "value", "values", "status", "state", "reason", "reasons", "cause",
    "causes", "note", "notes", "doc", "docs", "message", "messages",
    "result", "results", "option", "options", "setting", "settings",
    "behavior", "behaviour", "work", "works", "working", "fail", "failed",
    "failing", "database", "databases", "connection", "connections",
    "connect", "connected", "auth", "authentication", "authorization",
    "network", "storage", "disk", "timeout", "timeouts", "version",
    "versions", "type", "types", "field", "fields", "check", "checks",
    "call", "calls", "start", "stop", "end", "new", "old", "current",
    "local", "remote", "read", "write", "load", "save", "create",
    "delete", "remove", "add", "set", "get", "show", "list", "find",
    "search", "query", "queries", "race", "races", "lock", "locks",
    "thread", "threads", "latency", "deadline", "retry", "retries",
    "limit", "limits", "window", "schedule", "bucket", "gateway",
    "backend", "client", "clients", "http", "json", "sql",
})


_STOP_PHRASES = sorted(
    (
        "什么时候", "是什么", "是多少", "哪个服务", "为什么", "怎么样", "哪一天",
        "在哪里", "有哪些", "哪些", "哪个", "哪里", "哪天", "几个", "多久",
        "多少", "什么", "是否", "如何", "怎么", "怎样", "现在", "当前",
        "请问", "时候", "可以", "能否", "需要", "应该", "使用",
    ),
    key=len,
    reverse=True,
)

# Connector/question characters that should not form CJK content bigrams.
_CJK_STOP_CHARS = frozenset("的了呢吗吧啊呀是在和与及或把被将对请于")

_GENERIC_PREDICATE = frozenset({"服务", "项目", "系统"})

# Common Chinese attribute phrases mapped to ASCII key segments so a
# paraphrase question can still match a structured key (e.g. 部署命令 ->
# deploy.command, 数据库连接池 -> db.pool).  Aliases are only consulted when
# the query has no hard identifier, keeping hard-anchor predicate checks
# literal in the visible text/key.
_PREDICATE_KEY_ALIASES = {
    "部署命令": ("deploy", "command"),
    "部署": ("deploy",),
    "命令": ("command",),
    "区域": ("region",),
    "超时": ("timeout",),
    "端口": ("port",),
    "版本": ("version",),
    "数据库": ("database", "db"),
    "连接池": ("pool",),
    "引擎": ("engine",),
    "令牌": ("token",),
    "重试": ("retry",),
    "上限": ("limit",),
    "副本": ("replica",),
    "缓存": ("cache",),
    "分区": ("partitions", "partition"),
    "网关": ("gateway",),
    "存储": ("storage", "bucket"),
    "调度": ("schedule",),
    "窗口": ("window",),
    "所有者": ("owner",),
    "组件": ("component",),
    "发布通道": ("release", "channel"),
    "日志级别": ("log", "level"),
    "功能开关": ("feature", "flag"),
    "签名算法": ("signing", "algorithm", "cipher"),
    "算法": ("algorithm", "cipher"),
    "后端": ("backend",),
    "日志保留": ("log", "retention"),
    "保留": ("retention",),
    "批次大小": ("batch",),
    "批次": ("batch",),
    "上报地址": ("endpoint",),
    "地址": ("endpoint",),
}

_CATEGORY_BONUS = {
    "decision": 0.30,
    "preference": 0.16,
    "plan": 0.16,
    "project": 0.16,
    "lesson": 0.16,
    "progress": 0.08,
    "episode": 0.08,
    "observation": 0.0,
}

_TIE_EPSILON = 0.01


def _ascii_tokens(text: str) -> list[str]:
    return _ASCII_TOKEN.findall(text or "")


def tokenize_terms(text: str) -> dict[str, float]:
    """Extract weighted ASCII identifier terms and CJK content bigrams."""
    if not text:
        return {}
    cleaned = " " + text + " "
    for phrase in _STOP_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    out: dict[str, float] = {}

    def add(token: str, weight: float) -> None:
        if token and weight > out.get(token, 0.0):
            out[token] = weight

    for raw in _ascii_tokens(cleaned):
        low = raw.lower()
        if low in _ASCII_STOP:
            continue
        add(low, 2.0)
        for part in re.split(r"[._/-]", low):
            if len(part) >= 2 and part not in _ASCII_STOP:
                add(part, 1.0)
    for run in _CJK_RUN.findall(cleaned):
        segment = ""
        for ch in run + "\x00":
            if ch == "\x00" or ch in _CJK_STOP_CHARS:
                if len(segment) == 1:
                    add(segment, 1.0)
                else:
                    for index in range(len(segment) - 1):
                        add(segment[index:index + 2], 1.0)
                segment = ""
            else:
                segment += ch
    return out


def query_anchors(query: str) -> set[str]:
    """Identifier-like ASCII anchors in the raw query (answers/values excluded)."""
    anchors: set[str] = set()
    for raw in _ascii_tokens(query or ""):
        low = raw.lower()
        if len(low) < 2 or low in _ASCII_STOP:
            continue
        if not any(ch.isalpha() for ch in raw):
            continue
        if raw.isupper() and not any(ch.isdigit() for ch in raw):
            continue
        anchors.add(low)
    return anchors


def hard_anchors(anchors: Iterable[str]) -> set[str]:
    result: set[str] = set()
    for token in anchors:
        if any(ch in "-_./" for ch in token) or any(ch.isdigit() for ch in token):
            result.add(token)
    return result


def anchor_parts(token: str) -> set[str]:
    parts = {token}
    for part in re.split(r"[._/-]", token):
        if part:
            parts.add(part)
    return parts


def _multihop_query_anchors(
    query: str, anchors: set[str], soft_ascii: set[str] | frozenset[str] = frozenset()
) -> set[str]:
    """Anchors that may seed entity/multi-hop resolution.

    A pure ASCII natural-language question only seeds multi-hop resolution
    through hard identifiers or mixed-case proper nouns; ordinary English words
    (``release``, ``memory``, ``token``, ...) in unrelated memories must not
    turn a semantic query into a failed multi-hop lookup.  Mixed-script queries
    keep concrete identifiers and ordinary lowercase entity tokens (``orion``)
    but drop soft generic English words when the query also carries CJK
    content, so Chinese wording of the same concept is not rejected as a
    missing ASCII term.
    """
    if not anchors:
        return set()
    if not _CJK_RUN.search(query or ""):
        strong = set(hard_anchors(anchors))
        for raw in _ascii_tokens(query or ""):
            low = raw.lower()
            if low not in anchors:
                continue
            if any(ch.isupper() for ch in raw) and not raw.isupper():
                strong.add(low)
        return strong
    strong = set(anchors) - set(soft_ascii)
    strong |= set(hard_anchors(anchors))
    for raw in _ascii_tokens(query or ""):
        low = raw.lower()
        if low not in anchors:
            continue
        if any(ch.isupper() for ch in raw) and not raw.isupper():
            strong.add(low)
    return strong


def _soft_ascii_terms(main_terms: dict[str, float]) -> set[str]:
    """Generic lowercase English terms that should not hard-block a mixed query."""
    has_cjk = any(
        any("\u4e00" <= ch <= "\u9fff" for ch in token)
        for token in main_terms
    )
    if not has_cjk:
        return set()
    return {
        token for token in main_terms
        if token in _GENERIC_ASCII_QUERY_WORDS
    }


def _script_flags(text: str) -> tuple[bool, bool]:
    return bool(_CJK_RUN.search(text or "")), bool(re.search(r"[A-Za-z]", text or ""))


def _weighted_coverage(terms: dict[str, float], doc_terms: set[str]) -> float:
    total = sum(terms.values())
    if total <= 0:
        return 0.0
    hit = sum(weight for token, weight in terms.items() if token in doc_terms)
    return hit / total


def _predicate_coverage(
    terms: dict[str, float],
    doc_terms: set[str],
    allow_aliases: bool,
    predicate_text: str = "",
) -> float:
    total = sum(terms.values())
    if total <= 0:
        return 1.0
    matched_phrases: list[str] = []
    if allow_aliases and predicate_text:
        for phrase, aliases in _PREDICATE_KEY_ALIASES.items():
            if phrase in predicate_text and any(alias in doc_terms for alias in aliases):
                matched_phrases.append(phrase)

    def present(token: str) -> bool:
        if token in doc_terms:
            return True
        return any(token in phrase for phrase in matched_phrases)

    hit = sum(weight for token, weight in terms.items() if present(token))
    return hit / total


def _key_parts(key: str) -> list[str]:
    return [part.lower() for part in re.split(r"[./_-]", key or "") if part]


_QUERY_NUMBER = re.compile(r"(?<![A-Za-z0-9._/-])\d+(?:\.\d+)*(?![A-Za-z0-9_/-]|\.[A-Za-z0-9])")
_DATE_UNITS = "年月日号时分秒"
_DATE_TIME_ONLY_CHARS = frozenset("年月日号时分秒点")


def _query_numbers(query: str) -> set[str]:
    """Standalone numeric literals in a query, excluding date/time context."""
    numbers: set[str] = set()
    for match in _QUERY_NUMBER.finditer(query or ""):
        following = (query or "")[match.end():match.end() + 4].lstrip()
        if following.startswith(tuple(_DATE_UNITS)):
            continue
        numbers.add(match.group(0).lower())
    return numbers


def _numeric_compatible(query_numbers: set[str], text: str) -> bool:
    """Reject a candidate that states only different numeric literals."""
    if not query_numbers:
        return True
    text_numbers = {match.group(0).lower() for match in _QUERY_NUMBER.finditer(text or "")}
    if not text_numbers:
        return True
    return bool(query_numbers & text_numbers)


def _text_tokens(text: str) -> set[str]:
    tokens = {raw.lower() for raw in _ascii_tokens(text or "") if raw.lower() not in _ASCII_STOP}
    for run in _CJK_RUN.findall(text or ""):
        for index in range(len(run) - 1):
            pair = run[index:index + 2]
            if not any(ch in _CJK_STOP_CHARS for ch in pair):
                tokens.add(pair)
    return tokens


def _entity_tokens(text: str) -> set[str]:
    return {
        raw.lower()
        for raw in _ascii_tokens(text or "")
        if len(raw) >= 3 and any(ch.isalpha() for ch in raw) and raw.lower() not in _ASCII_STOP
    }


def last_cjk_bigram(text: str) -> str | None:
    """Last CJK content bigram in a question (the queried attribute head)."""
    cleaned = " " + (text or "") + " "
    for phrase in _STOP_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    best: str | None = None
    for run in _CJK_RUN.findall(cleaned):
        for index in range(len(run) - 1):
            pair = run[index:index + 2]
            if any(ch in _CJK_STOP_CHARS for ch in pair):
                continue
            best = pair
    return best


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 1.0
    union = left | right
    if not union:
        return 1.0
    return len(left & right) / len(union)


class IntelligentRetriever(LexicalRetriever):
    """Governance-verified semantic/hybrid/web retrieval for M3."""

    # -- engine helpers ----------------------------------------------------
    def _engine_generation(self) -> int:
        try:
            row = self.db.conn.execute(
                "SELECT generation FROM engine_targets WHERE target_id = ?",
                ("hindsight-primary",),
            ).fetchone()
            if row is not None:
                return int(row["generation"])
        except Exception:
            pass
        return 1

    def _engine_recall(
        self, query: str, scopes: list[dict], top_k: int
    ) -> tuple[bool, dict[tuple[str, int], float], str | None]:
        if self.engine is None:
            return False, {}, "semantic engine is not configured"
        generation = self._engine_generation()
        scoped = []
        for scope in scopes:
            copy = dict(scope)
            copy["engine_generation"] = generation
            scoped.append(copy)
        guard = getattr(self, "engine_call_guard", None)
        try:
            if guard is not None:
                with guard():
                    result = self.engine.recall(
                        query, scopes=scoped, top_k=max(200, top_k * 20)
                    )
            else:
                result = self.engine.recall(
                    query, scopes=scoped, top_k=max(200, top_k * 20)
                )
        except Exception:
            return False, {}, "semantic engine call failed"
        if result.status in (EngineStatus.UNAVAILABLE, EngineStatus.FAILED):
            message = (
                result.error.message
                if result.error is not None
                else "semantic engine unavailable"
            )
            return False, {}, message
        pairs: dict[tuple[str, int], float] = {}
        for hit in result.hits:
            metadata = dict(hit.metadata or {})
            score: float | None = None
            reranker = metadata.get("_engine_reranker")
            final = metadata.get("_engine_final")
            if isinstance(reranker, (int, float)) and not isinstance(reranker, bool):
                if float(reranker) > 0.0:
                    score = float(reranker)
            if score is None and isinstance(final, (int, float)) and not isinstance(final, bool):
                if float(final) > 0.0:
                    score = float(final)
            if score is None:
                try:
                    score = float(hit.score or 0.0)
                except (TypeError, ValueError):
                    score = 0.0
            score = max(0.0, min(1.0, score))
            key = (str(hit.memory_id), int(hit.revision))
            if key not in pairs or score > pairs[key]:
                pairs[key] = score
        return True, pairs, None

    # -- effective governance view ----------------------------------------
    def _effective_records(
        self,
        scopes: list[dict],
        viewer,
        category: str | None,
        as_of: datetime,
        time_intent: str,
    ) -> list[dict]:
        tenant_id = scopes[0]["tenant_id"]
        scope_ids = [scope["scope_id"] for scope in scopes]
        placeholders = ",".join("?" for _ in scope_ids)
        rows = self.db.conn.execute(
            "SELECT m.memory_id, m.tenant_id, m.scope_id, m.key, m.current_revision,"
            " m.projection_status, m.deleted_at,"
            " r.revision, r.text, r.category, r.status, r.visibility,"
            " r.valid_from, r.valid_to, r.recorded_at, r.event_time"
            " FROM memories m JOIN revisions r ON r.memory_id = m.memory_id"
            " WHERE m.tenant_id = ? AND m.scope_id IN (" + placeholders + ")"
            "   AND m.deleted_at IS NULL"
            "   AND m.projection_status IN ('active', 'conflict')"
            "   AND r.status IN ('active', 'superseded')"
            " ORDER BY m.memory_id, r.revision",
            (tenant_id, *scope_ids),
        ).fetchall()
        grouped: dict[str, list[dict]] = defaultdict(list)
        memory_meta: dict[str, dict] = {}
        for row in rows:
            record = {
                "memory_id": row["memory_id"],
                "tenant_id": row["tenant_id"],
                "scope_id": row["scope_id"],
                "key": row["key"],
                "projection_status": row["projection_status"],
                "revision": int(row["revision"]),
                "text": row["text"] or "",
                "category": row["category"],
                "status": row["status"],
                "visibility": row["visibility"],
                "valid_from": row["valid_from"],
                "valid_to": row["valid_to"],
                "recorded_at": row["recorded_at"],
                "event_time": row["event_time"],
            }
            grouped[row["memory_id"]].append(record)
            memory_meta[row["memory_id"]] = dict(record)

        out: list[dict] = []
        for memory_id, revisions in grouped.items():
            meta = memory_meta[memory_id]
            if category is not None and meta["category"] != category:
                # Category is a filter on the memory; do not fall back to a
                # historical revision with a different category.
                continue
            active_all = [rev for rev in revisions if rev["status"] == "active"]
            visible_active_all = [
                rev for rev in active_all
                if rev["visibility"] != "private" or viewer.can_read_private
            ]
            if active_all and not visible_active_all:
                # A private/protected active revision blocks old public history
                # for viewers without permission.
                continue
            if len(active_all) > 1 and len(visible_active_all) < len(active_all):
                # A hidden active claim may conflict with a visible one; never
                # silently present the remaining visible side as the unique
                # answer to an unauthorized viewer.
                continue
            candidates = revisions
            if category is not None:
                candidates = [rev for rev in candidates if rev["category"] == category]
                if not candidates:
                    continue

            active_candidate = [rev for rev in candidates if rev["status"] == "active"]
            # Visibility-hidden active revisions must not fall back to history.
            hidden_active = [
                rev for rev in active_candidate
                if rev["visibility"] == "private" and not viewer.can_read_private
            ]
            if hidden_active and len(hidden_active) == len(active_candidate):
                continue
            visible_active: list[dict] = []
            for rev in active_candidate:
                if rev["visibility"] == "private" and not viewer.can_read_private:
                    continue
                if self._revision_time_visible(rev, as_of, time_intent):
                    visible_active.append(rev)
            selected: list[dict] = []
            conflict_multi = False
            if len(visible_active) == 1:
                selected = visible_active
            elif len(visible_active) > 1:
                selected = sorted(visible_active, key=lambda rev: rev["revision"])
                conflict_multi = True
            else:
                # Only an explicitly closed superseded revision can be used
                # as historical evidence; never revive an open old value.
                historical = []
                for rev in candidates:
                    if rev["status"] != "superseded":
                        continue
                    if rev["visibility"] == "private" and not viewer.can_read_private:
                        continue
                    if not rev.get("valid_to"):
                        continue
                    if self._revision_time_visible(rev, as_of, time_intent):
                        historical.append(rev)
                if historical:
                    selected = [max(historical, key=lambda rev: rev["revision"])]
            for rev in selected:
                source_id, evidence = self._primary_evidence(memory_id, rev["revision"])
                record = dict(rev)
                record.update({
                    "tenant_id": meta["tenant_id"],
                    "scope_id": meta["scope_id"],
                    "key": meta["key"],
                    "projection_status": meta["projection_status"],
                    "source_id": source_id,
                    "evidence": evidence,
                    "conflict_multi": conflict_multi,
                })
                out.append(record)
        return out

    # -- conflicts ---------------------------------------------------------
    @staticmethod
    def _conflict_relevant(
        query: str, query_terms: dict[str, float], anchors: set[str],
        key: str, candidate_terms: list[set[str]],
    ) -> bool:
        if query.strip() == key:
            return True
        key_terms = set(tokenize_terms(key).keys())
        if any(anchor in key_terms or anchor in key.lower() for anchor in anchors):
            return True
        if any(_weighted_coverage(query_terms, terms) >= 0.2 for terms in candidate_terms):
            return True
        if any(_weighted_coverage(tokenize_terms(key), terms) >= 0.5 for terms in candidate_terms):
            return True
        return False

    def _explicit_conflicts(
        self,
        scopes: list[dict],
        query: str,
        query_terms: dict[str, float],
        anchors: set[str],
        viewer,
        category: str | None,
        as_of: datetime,
        time_intent: str,
    ) -> list[dict]:
        views: list[dict] = []
        for scope in scopes:
            rows = self.db.conn.execute(
                "SELECT * FROM conflicts WHERE tenant_id = ? AND scope_id = ?"
                " AND status = 'open' ORDER BY conflict_id",
                (scope["tenant_id"], scope["scope_id"]),
            ).fetchall()
            for conflict in rows:
                claims = self.db.conn.execute(
                    "SELECT cc.memory_id, cc.revision FROM conflict_claims cc"
                    " JOIN revisions r ON r.memory_id = cc.memory_id AND r.revision = cc.revision"
                    " WHERE cc.conflict_id = ? ORDER BY cc.memory_id, cc.revision",
                    (conflict["conflict_id"],),
                ).fetchall()
                candidates: list[dict] = []
                candidate_terms: list[set[str]] = []
                for claim in claims:
                    mem = self.db.conn.execute(
                        "SELECT * FROM memories WHERE memory_id = ?", (claim["memory_id"],)
                    ).fetchone()
                    if mem is None or mem["deleted_at"] is not None:
                        continue
                    if (
                        mem["tenant_id"] != conflict["tenant_id"]
                        or mem["scope_id"] != conflict["scope_id"]
                    ):
                        continue
                    if mem["projection_status"] not in ("active", "conflict"):
                        continue
                    revision = self.db.conn.execute(
                        "SELECT * FROM revisions WHERE memory_id = ? AND revision = ?",
                        (claim["memory_id"], claim["revision"]),
                    ).fetchone()
                    if revision is None or revision["status"] != "active" or not revision["text"]:
                        continue
                    if revision["visibility"] == "private" and not viewer.can_read_private:
                        continue
                    if category is not None and revision["category"] != category:
                        continue
                    try:
                        if not self._revision_time_visible(revision, as_of, time_intent):
                            continue
                    except Exception:
                        raise
                    source_id, _evidence = self._primary_evidence(
                        claim["memory_id"], claim["revision"]
                    )
                    candidates.append({
                        "memory_id": claim["memory_id"],
                        "revision": int(claim["revision"]),
                        "source_id": source_id,
                        "text": revision["text"],
                    })
                    candidate_terms.append(
                        set(tokenize_terms(revision["text"] + " " + mem["key"]).keys())
                    )
                if not candidates:
                    continue
                if not self._conflict_relevant(
                    query, query_terms, anchors, conflict["key"], candidate_terms
                ):
                    continue
                views.append({"key": conflict["key"], "candidates": candidates})
        return views

    def _inferred_conflicts(
        self,
        records: list[dict],
        query: str,
        query_terms: dict[str, float],
        anchors: set[str],
        engine_pairs: dict[tuple[str, int], float],
    ) -> list[dict]:
        grouped: dict[str, list[dict]] = defaultdict(list)
        for record in records:
            if record.get("conflict_multi"):
                grouped[record["memory_id"]].append(record)
        views: list[dict] = []
        for memory_id, group in grouped.items():
            key = group[0]["key"]
            candidate_terms = [
                set(tokenize_terms(record["text"] + " " + key).keys()) for record in group
            ]
            if not self._conflict_relevant(
                query, query_terms, anchors, key, candidate_terms
            ):
                continue
            # Only active conflicting revisions are surfaced as candidates.
            candidates = []
            for record in sorted(group, key=lambda rev: rev["revision"]):
                candidates.append({
                    "memory_id": record["memory_id"],
                    "revision": record["revision"],
                    "source_id": record["source_id"],
                    "text": record["text"],
                })
            if candidates:
                views.append({"key": key, "candidates": candidates})
        return views

    # -- multihop bridging -------------------------------------------------
    def _build_adjacency(self, records: list[dict]) -> tuple[list[dict], dict[tuple[str, int], list[dict]]]:
        """Build an undirected relation graph over visible, non-observation records.

        Edges connect distinct memories/keys that share an ASCII entity without
        being near-duplicate texts.  Paths are bounded to two hops by the
        caller; a connected component's transitive closure is never treated as
        directly reachable.
        """
        pool = [
            record for record in records
            if record["category"] != "observation"
            and record.get("doc_entities")
        ]
        adjacency: dict[tuple[str, int], list[dict]] = defaultdict(list)
        for i in range(len(pool)):
            left = pool[i]
            left_key = (left["memory_id"], left["revision"])
            for j in range(i + 1, len(pool)):
                right = pool[j]
                if left["memory_id"] == right["memory_id"]:
                    continue
                if left["key"] == right["key"]:
                    continue
                shared = left["doc_entities"] & right["doc_entities"]
                if not shared:
                    continue
                if _jaccard(left["doc_text_tokens"], right["doc_text_tokens"]) >= 0.55:
                    continue
                right_key = (right["memory_id"], right["revision"])
                adjacency[left_key].append(right)
                adjacency[right_key].append(left)
        return pool, adjacency

    def _bounded_paths(
        self,
        seed: dict,
        adjacency: dict[tuple[str, int], list[dict]],
        max_hops: int = 2,
    ) -> list[tuple[dict, list[dict]]]:
        seed_key = (seed["memory_id"], seed["revision"])
        visited = {seed_key}
        queue: list[tuple[dict, list[dict], int]] = [(seed, [seed], 0)]
        found: list[tuple[dict, list[dict]]] = []
        while queue:
            node, path, depth = queue.pop(0)
            if depth >= max_hops:
                continue
            node_key = (node["memory_id"], node["revision"])
            for neighbour in adjacency.get(node_key, ()):
                neighbour_key = (neighbour["memory_id"], neighbour["revision"])
                if neighbour_key in visited:
                    continue
                visited.add(neighbour_key)
                next_path = path + [neighbour]
                found.append((neighbour, next_path))
                queue.append((neighbour, next_path, depth + 1))
        return found

    def _bridge_partner(
        self, answer: dict, candidates: list[dict]
    ) -> dict | None:
        answer_key_parts = set(_key_parts(answer["key"]))
        choices: list[tuple[int, str, dict]] = []
        for other in candidates:
            if other["memory_id"] == answer["memory_id"]:
                continue
            if other["key"] == answer["key"]:
                continue
            shared_entities = answer["doc_entities"] & other["doc_entities"]
            if not shared_entities:
                continue
            if _jaccard(answer["doc_text_tokens"], other["doc_text_tokens"]) >= 0.55:
                continue
            overlap = len(answer_key_parts & set(_key_parts(other["key"])))
            choices.append((overlap, other["memory_id"], other))
        if not choices:
            return None
        choices.sort(key=lambda item: (-item[0], item[1]))
        return choices[0][2]

    def _resolve_multihop(
        self,
        records: list[dict],
        matched: list[dict],
        query_terms: dict[str, float],
        anchors: set[str],
        soft_ascii: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[str | None, list[dict], dict[tuple[str, int], list[dict]]]:
        """Directional bounded multi-hop resolution.

        Returns ``(outcome, chosen_records, path_by_record)``.  Seed records
        must themselves carry a query anchor; a bridge record ranked highly by
        a key bonus can never become the seed and reverse the answer direction.
        Targets are only reachable within two graph hops from the seed and must
        contribute to the requested predicate terms.
        """
        if not anchors:
            return None, [], {}
        pool, adjacency = self._build_adjacency(records)
        anchored = [
            record for record in pool
            if anchors & set(record.get("doc_terms") or ())
        ]
        if not anchored:
            return None, [], {}

        requested_terms = {
            token: weight
            for token, weight in query_terms.items()
            if not token.isdigit()
            and not all(ch in _DATE_TIME_ONLY_CHARS for ch in token)
        }
        def term_present(token: str, record: dict) -> bool:
            if token in record["doc_terms"]:
                return True
            # CJK bigrams can straddle a word boundary when a candidate adds a
            # modifier between two query words (默认端口 vs 默认监听端口).  If
            # every character is present, the term is represented, not absent.
            if all("\u4e00" <= ch <= "\u9fff" for ch in token):
                text = record.get("text") or ""
                return all(ch in text for ch in token)
            return False

        direct_candidates: list[dict] = []
        path_options: list[tuple] = []
        missing_ascii: set[str] = set()
        for seed in anchored:
            missing = {
                token: weight
                for token, weight in requested_terms.items()
                if not term_present(token, seed)
            }
            if not missing:
                direct_candidates.append(seed)
                continue
            missing_ascii.update(
                token for token in missing
                if any(ch.isascii() and ch.isalpha() for ch in token)
                and token not in soft_ascii
            )
            missing_total = sum(missing.values()) or 1.0
            for target, path in self._bounded_paths(seed, adjacency, max_hops=2):
                if target["memory_id"] == seed["memory_id"]:
                    continue
                covered = sum(
                    weight for token, weight in missing.items()
                    if term_present(token, target)
                )
                # The answer component must state every requested term the
                # anchor component lacked; partial bridging would guess at an
                # attribute that is absent from the visible facts.
                if covered <= 0 or covered + 1e-9 < missing_total:
                    continue
                coverage = covered / missing_total
                path_options.append((
                    coverage,
                    len(path),
                    seed["lex_cov"],
                    seed["rank_score"],
                    target["rank_score"],
                    target["memory_id"],
                    target["revision"],
                    target,
                    path,
                ))

        if direct_candidates:
            direct_candidates.sort(
                key=lambda record: (
                    -record["lex_cov"],
                    -record["rank_score"],
                    record["memory_id"],
                    record["revision"],
                )
            )
            seed = direct_candidates[0]
            chosen = [
                record for record in direct_candidates
                if abs(record["lex_cov"] - seed["lex_cov"]) <= _TIE_EPSILON
                and record["rank_score"] >= seed["rank_score"] - _TIE_EPSILON
            ]
            for record in chosen:
                for tied in self._tied(matched, record):
                    if tied not in chosen:
                        chosen.append(tied)
            chosen = self._dedupe(chosen)
            paths = {
                (record["memory_id"], record["revision"]): [record]
                for record in chosen
            }
            return "answer", chosen, paths

        if not path_options:
            # A missing ASCII term is a concrete queried attribute/identifier:
            # if it cannot be reached by a bounded bridge, abstain instead of
            # guessing.  CJK question fillers/paraphrases that merely failed
            # bigram overlap fall through to the normal predicate-coverage gate.
            if missing_ascii:
                return "insufficient", [], {}
            return None, [], {}

        # Prefer highest requested-predicate coverage, then the shortest path,
        # then the strongest seed (the record that actually anchors the query),
        # then target ranking.  Path length is bounded by two edges.
        path_options.sort(
            key=lambda item: (
                -item[0],
                item[1],
                -item[2],
                -item[3],
                -item[4],
                item[5],
                item[6],
            )
        )
        best = path_options[0]
        best_covered, best_hops = best[0], best[1]
        best_seed_cov = best[2]
        tied = [
            option for option in path_options
            if abs(option[0] - best_covered) <= 1e-9
            and option[1] == best_hops
            and abs(option[2] - best_seed_cov) <= 1e-9
        ]
        top_rank = max(option[4] for option in tied)
        chosen_options = [
            option for option in tied
            if option[4] >= top_rank - _TIE_EPSILON
        ]
        chosen_records: list[dict] = []
        paths: dict[tuple[str, int], list[dict]] = {}
        seen: set[tuple[str, int]] = set()
        for option in chosen_options:
            record = option[7]
            key = (record["memory_id"], record["revision"])
            if key in seen:
                continue
            seen.add(key)
            chosen_records.append(record)
            paths[key] = option[8]
        return "answer", chosen_records, paths

    @staticmethod
    def _tied(component: list[dict], seed: dict) -> list[dict]:
        result = []
        for record in component:
            if record["memory_id"] == seed["memory_id"]:
                continue
            if _jaccard(record["doc_text_tokens"], seed["doc_text_tokens"]) >= 0.55:
                if abs(record["rank_score"] - seed["rank_score"]) <= _TIE_EPSILON:
                    result.append(record)
        return result

    @staticmethod
    def _dedupe(records: list[dict]) -> list[dict]:
        seen: set[tuple[str, int]] = set()
        out: list[dict] = []
        for record in records:
            key = (record["memory_id"], record["revision"])
            if key in seen:
                continue
            seen.add(key)
            out.append(record)
        return out

    # -- item construction -------------------------------------------------
    @staticmethod
    def _item(record: dict, score: float, extra_evidence: list[dict] | None = None) -> dict:
        item: dict[str, Any] = {
            "memory_id": record["memory_id"],
            "revision": record["revision"],
            "key": record["key"],
            "text": record["text"],
            "source_id": record["source_id"],
            "evidence": list(record["evidence"]),
            "score": float(score),
        }
        evidence = item["evidence"]
        seen = {
            (entry["source_id"], entry["revision"]) for entry in evidence
            if isinstance(entry, dict) and "source_id" in entry and "revision" in entry
        }
        for entry in extra_evidence or []:
            key = (entry["source_id"], entry["revision"])
            if key not in seen:
                seen.add(key)
                evidence.append(dict(entry))
        if record.get("valid_from"):
            item["valid_from"] = record["valid_from"]
        if record.get("valid_to"):
            item["valid_to"] = record["valid_to"]
        if record.get("event_time"):
            item["occurred_start"] = record["event_time"]
        return item

    @staticmethod
    def _evidence_for(record: dict) -> list[dict]:
        return [dict(entry) for entry in record.get("evidence", [])]

    # -- search ------------------------------------------------------------
    def search(self, payload: dict, viewer, request_id: str) -> dict:
        from contracts.schemas import get_schema
        from contracts.validate import validate_document
        from service.errors import InvalidRequest
        from service.retrieval.lexical import resolve_as_of

        errors = validate_document(payload, get_schema("SEARCH_REQUEST"))
        if errors:
            raise InvalidRequest("; ".join(errors), request_id=request_id)
        scopes = self._scopes(payload, viewer, request_id)
        time_intent = payload.get("time_intent") or "instant"
        mode = payload.get("mode") or "lexical"
        top_k = int(payload.get("top_k") or 10)
        category = payload.get("category")
        query = payload["query"]
        as_of = resolve_as_of(
            payload.get("as_of"), payload.get("timezone"), time_intent, request_id
        )
        assumptions: list[str] = []

        # The governance view is authoritative and always evaluated first.
        records = self._effective_records(
            scopes, viewer, category, as_of, time_intent
        )
        query_terms = tokenize_terms(query)
        anchors = query_anchors(query)
        q_hard = hard_anchors(anchors)
        # Primary question clause (drop a parenthetical side question).
        main_query = re.split(r"[（(]", query, maxsplit=1)[0]
        main_terms = tokenize_terms(main_query)
        anchor_part_tokens: set[str] = set()
        for anchor in anchors:
            anchor_part_tokens |= anchor_parts(anchor)
        q_pred_terms = {
            token: weight
            for token, weight in main_terms.items()
            if token not in anchor_part_tokens
            and token not in _GENERIC_PREDICATE
            and not token.isdigit()
            and not all(ch in _DATE_TIME_ONLY_CHARS for ch in token)
        }
        q_cjk_terms = {
            token: weight
            for token, weight in query_terms.items()
            if any("\u4e00" <= ch <= "\u9fff" for ch in token)
        }

        # Engine candidates (only for semantic/hybrid modes).
        engine_ok = False
        engine_pairs: dict[tuple[str, int], float] = {}
        degraded_reason: str | None = None
        retrieval_used = "lexical"
        if mode in ("semantic", "hybrid"):
            engine_ok, engine_pairs, engine_error = self._engine_recall(
                query, scopes, top_k
            )
            if engine_ok:
                retrieval_used = mode
            else:
                retrieval_used = "lexical"
                degraded_reason = (
                    f"semantic engine unavailable ({engine_error}); lexical results only"
                )
                assumptions.append("semantic engine unavailable; lexical fallback used")

        # The engine call may release the API lock for hundreds of ms.  Re-read
        # the authoritative governance view afterwards so a concurrent
        # privatisation/revocation/deletion can never leak stale public text
        # or an earlier permission view.
        if mode in ("semantic", "hybrid"):
            records = self._effective_records(
                scopes, viewer, category, as_of, time_intent
            )

        # Exact key path and idempotency receipt are deterministic key paths.
        key_hits = self._key_candidates(query, scopes)
        receipt_memory: str | None = None
        min_receipt = payload.get("min_receipt")
        receipt_weights: dict[str, float] = {}
        if min_receipt:
            receipt_memory = self._receipt_memory(viewer, min_receipt)
            if receipt_memory:
                receipt_weights[receipt_memory] = 1.0
            else:
                assumptions.append(
                    "min_receipt did not resolve to a readable memory"
                )

        for record in records:
            text = record["text"]
            doc_terms_map = tokenize_terms(text + " " + record["key"])
            doc_terms = set(doc_terms_map.keys())
            text_only = tokenize_terms(text)
            record["doc_terms_map"] = doc_terms_map
            record["doc_terms"] = doc_terms
            record["doc_text_tokens"] = _text_tokens(text)
            record["doc_entities"] = _entity_tokens(text)
            record["lex_cov"] = _weighted_coverage(query_terms, doc_terms)
            record["pred_cov"] = _predicate_coverage(
                q_pred_terms,
                doc_terms,
                allow_aliases=not q_hard,
                predicate_text=main_query,
            )
            text_terms = set(text_only.keys())
            record["text_terms"] = text_terms
            record["text_cjk_cov"] = (
                _weighted_coverage(q_cjk_terms, text_terms)
                if q_cjk_terms
                else 0.0
            )
            record["engine_score"] = float(
                engine_pairs.get((record["memory_id"], record["revision"]), 0.0)
            )
            record["anchor_match"] = bool(anchors & doc_terms)
            record["anchor_matched"] = record["anchor_match"]
            record["hard_match"] = bool(q_hard & doc_terms)
            record["key_exact"] = key_hits.get(record["memory_id"]) == 1.0
            record["receipt_match"] = record["memory_id"] in receipt_weights
            key_parts = _key_parts(record["key"])
            q_token_set = set(query_terms)
            extra_parts = sum(
                1 for part in key_parts
                if part and part not in q_token_set and len(part) > 1
            )
            key_overlap = sum(
                1 for part in key_parts if part and part in q_token_set
            )
            key_bonus = 0.04 * min(4, key_overlap)
            key_penalty = 0.03 * extra_parts
            category_bonus = _CATEGORY_BONUS.get(record["category"], 0.0)
            rank = (
                0.45 * record["engine_score"]
                + 0.30 * record["lex_cov"]
                + category_bonus
                + key_bonus
                - key_penalty
            )
            if record["key_exact"]:
                rank = max(rank, 1.0)
            if record["receipt_match"]:
                rank += 0.5
            record["key_bonus"] = key_bonus
            record["key_penalty"] = key_penalty
            record["rank_score"] = rank
            record["score"] = rank

        # --- conflict decisions happen before any answer ------------------
        explicit = self._explicit_conflicts(
            scopes, query, query_terms, anchors, viewer, category, as_of, time_intent
        )
        inferred = self._inferred_conflicts(
            records, query, query_terms, anchors, engine_pairs
        )
        conflicts = self._dedupe_conflicts(explicit + inferred)
        if conflicts:
            return {
                "status": "conflict",
                "reason": "conflicting active revisions exist for the matched key",
                "retrieval": retrieval_used,
                "coverage": "partial",
                "items": [],
                "assumptions": assumptions,
                "conflicts": conflicts,
                "request_id": request_id,
            }

        # Multi-active memory revisions are never surfaced as ordinary answers.
        answer_records = [
            record for record in records if not record.get("conflict_multi")
        ]

        # Relevance gate: a record must have at least one service signal.
        matched = [
            record for record in answer_records
            if record["key_exact"]
            or record["receipt_match"]
            or record["lex_cov"] > 0.0
            or record["anchor_match"]
            or record["engine_score"] > 0.0
        ]

        def negative_response(kind: str, reason: str = "") -> dict:
            if degraded_reason is not None:
                return self._degraded_response(
                    [], degraded_reason, retrieval_used, assumptions, request_id
                )
            if kind == "insufficient":
                return self._insufficient_response(
                    reason, retrieval_used, assumptions, request_id
                )
            return self._empty_response(retrieval_used, assumptions, request_id)

        def ok_response(selected: list[dict]) -> dict:
            if degraded_reason is not None:
                return self._degraded_response(
                    selected, degraded_reason, retrieval_used, assumptions, request_id
                )
            return self._ok_response(selected, retrieval_used, assumptions, request_id)

        # Deterministic key path / receipt answers short-circuit ranking.
        special = [
            record for record in matched
            if record["key_exact"] or record["receipt_match"]
        ]
        if special:
            special.sort(
                key=lambda record: (
                    0 if record["key_exact"] else 1,
                    -record["rank_score"],
                    record["memory_id"],
                    record["revision"],
                )
            )
            selected = [
                self._item(
                    record,
                    1.0 if record["key_exact"] else 0.9,
                )
                for record in special[:top_k]
            ]
            return ok_response(selected)

        if not matched:
            return negative_response("empty")

        # Numeric literals in the query (excluding date context) conflict with
        # candidates that state only different numbers.  A symptom number like
        # "401" with no competing number in the candidate remains allowed.
        query_numbers = _query_numbers(query)
        if query_numbers:
            compatible = [
                record for record in matched
                if _numeric_compatible(query_numbers, record["text"])
            ]
            if not compatible:
                return negative_response("empty")
            matched = compatible

        # --- evidence discipline -----------------------------------------
        # Hard identifiers that do not exist in any visible candidate cannot
        # be satisfied semantically: never return a different identifier.
        if q_hard:
            matched_hard = {
                anchor for anchor in q_hard
                if any(
                    anchor in record["doc_terms"] or anchor in record["key"].lower()
                    for record in matched
                )
            }
            unmatched_hard = q_hard - matched_hard
            if unmatched_hard:
                query_has_cjk = bool(_CJK_RUN.search(query))
                strict_unmatched = {
                    anchor for anchor in unmatched_hard
                    if query_has_cjk
                    or any(ch.isdigit() or ch == "_" for ch in anchor)
                }
                if matched_hard or strict_unmatched:
                    return negative_response("empty")

        # Two-hop resolution with path-covering bridge evidence.  The full
        # authoritative answer set is used for graph edges so a bridge record
        # that did not lexically match the query can still connect two hops.
        soft_ascii = _soft_ascii_terms(main_terms)
        multihop_anchors = _multihop_query_anchors(query, anchors, soft_ascii)
        multihop_outcome, multihop_records, multihop_paths = self._resolve_multihop(
            answer_records, matched, main_terms, multihop_anchors, soft_ascii
        )
        if multihop_outcome == "insufficient":
            return negative_response(
                "insufficient",
                "the query mentions a known entity but no effective memory states the requested attribute",
            )
        if multihop_outcome == "answer" and multihop_records:
            selected: list[dict] = []
            evidence_pool = [
                record for record in matched
                if record["category"] != "observation"
            ]
            for record in multihop_records:
                record_key = (record["memory_id"], record["revision"])
                path = multihop_paths.get(record_key) or [record]
                extra: list[dict] = []
                for path_record in path:
                    if (path_record["memory_id"], path_record["revision"]) == record_key:
                        continue
                    extra.extend(self._evidence_for(path_record))
                if len(path) == 1:
                    partner = self._bridge_partner(record, evidence_pool)
                    if partner is not None:
                        extra.extend(self._evidence_for(partner))
                selected.append(
                    self._item(
                        record,
                        max(record["rank_score"], 0.0),
                        extra_evidence=extra,
                    )
                )
            return ok_response(selected[:top_k])

        # Anchored predicate coverage rule: an anchored query whose primary
        # question terms are absent from every candidate is insufficient.
        if anchors and q_pred_terms:
            best_pred = max(record["pred_cov"] for record in matched)
            if q_hard:
                if best_pred < 0.30:
                    return negative_response(
                        "insufficient",
                        "matching memories exist but do not state the requested attribute",
                    )
            elif best_pred < 0.30:
                # Predicate evidence is authoritative even when the engine
                # returned a semantic candidate: a semantic hit cannot invent a
                # requested attribute that no visible record states.
                return negative_response(
                    "insufficient",
                    "matching memories exist but do not state the requested attribute",
                )

        # Choose the top confident cluster.
        matched.sort(
            key=lambda record: (
                -record["rank_score"],
                record["memory_id"],
                record["revision"],
            )
        )
        top = matched[0]
        # A no-anchor question whose best candidate is an observation with
        # weak CJK/text overlap asks about an attribute that is not present in
        # the visible (e.g. public) text: privacy/emptiness abstention.
        q_cjk, q_en = _script_flags(query)
        t_cjk, t_en = _script_flags(top["text"])
        same_script = (q_cjk and t_cjk) or (q_en and t_en and not q_cjk) or (
            q_cjk and not q_en and t_cjk
        )
        head = last_cjk_bigram(query)
        if not anchors and top["category"] == "observation" and same_script:
            def observation_sufficient(record: dict) -> bool:
                if q_cjk_terms:
                    if head is not None and head not in record["text_terms"]:
                        return False
                    return record["text_cjk_cov"] >= 0.30
                return record["lex_cov"] >= 0.40

            if not observation_sufficient(top):
                strong = [
                    record for record in matched
                    if record["category"] != "observation"
                    or observation_sufficient(record)
                ]
                if not strong:
                    return negative_response("empty")
                top = max(
                    strong,
                    key=lambda record: (record["rank_score"], record["memory_id"]),
                )
                matched = strong

        chosen = [
            record for record in matched
            if record["rank_score"] >= top["rank_score"] - _TIE_EPSILON
        ]
        chosen.sort(
            key=lambda record: (
                -record["rank_score"],
                record["memory_id"],
                record["revision"],
            )
        )
        selected = [
            self._item(record, record["rank_score"]) for record in chosen[:top_k]
        ]
        return ok_response(selected)

    # -- response helpers --------------------------------------------------
    @staticmethod
    def _dedupe_conflicts(views: list[dict]) -> list[dict]:
        merged: dict[str, dict] = {}
        for view in views:
            key = view["key"]
            if key not in merged:
                merged[key] = {"key": key, "candidates": []}
            existing = {
                (c["memory_id"], c["revision"]) for c in merged[key]["candidates"]
            }
            for candidate in view["candidates"]:
                pair = (candidate["memory_id"], candidate["revision"])
                if pair not in existing:
                    existing.add(pair)
                    merged[key]["candidates"].append(candidate)
        return list(merged.values())

    @staticmethod
    def _ok_response(
        items: list[dict], retrieval: str, assumptions: list[str], request_id: str
    ) -> dict:
        return {
            "status": "ok",
            "retrieval": retrieval,
            "coverage": "full",
            "items": items,
            "assumptions": assumptions,
            "conflicts": [],
            "request_id": request_id,
        }

    @staticmethod
    def _degraded_response(
        items: list[dict],
        reason: str,
        retrieval: str,
        assumptions: list[str],
        request_id: str,
    ) -> dict:
        return {
            "status": "degraded",
            "reason": (reason or "semantic engine unavailable")[:1000],
            "retrieval": retrieval,
            "coverage": "partial" if items else "none",
            "items": items,
            "assumptions": assumptions,
            "conflicts": [],
            "request_id": request_id,
        }

    @staticmethod
    def _empty_response(
        retrieval: str, assumptions: list[str], request_id: str
    ) -> dict:
        return {
            "status": "empty",
            "retrieval": retrieval,
            "coverage": "none",
            "items": [],
            "assumptions": assumptions,
            "conflicts": [],
            "request_id": request_id,
        }

    @staticmethod
    def _insufficient_response(
        reason: str, retrieval: str, assumptions: list[str], request_id: str
    ) -> dict:
        return {
            "status": "insufficient_evidence",
            "reason": reason[:1000],
            "retrieval": retrieval,
            "coverage": "none",
            "items": [],
            "assumptions": assumptions,
            "conflicts": [],
            "request_id": request_id,
        }

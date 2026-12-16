#!/usr/bin/env python3
"""Build the frozen M0 synthetic blind evaluation set (320 cases).

The generator is deterministic and offline.  It reads no BATON state and writes
only synthetic projects, services, values and paths.  Run it once to freeze the
JSONL files; changing a case requires a new dataset version.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import sys
from typing import Any

TENANT = "tenant-eval"
AS_OF = "2026-12-14T12:00:00+08:00"
TZ = "Asia/Shanghai"
FROZEN_AT = "2026-12-14T18:00:00+08:00"
DATASET_NAME = "memory-service-m0-blind-v2"
SCORING_VERSION = 2
ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_DEST = ROOT / "eval"

TYPE_ORDER = (
    ("exact_fact", 30, "01-exact-fact.jsonl"),
    ("natural_language", 40, "02-natural-language.jsonl"),
    ("cross_language", 30, "03-cross-language.jsonl"),
    ("temporal", 30, "04-temporal.jsonl"),
    ("multi_hop", 30, "05-multi-hop.jsonl"),
    ("revision_conflict", 40, "06-revision-conflict.jsonl"),
    ("cross_project", 30, "07-cross-project.jsonl"),
    ("privacy_deletion", 30, "08-privacy-deletion.jsonl"),
    ("unknown_answer", 30, "09-unknown-answer.jsonl"),
    ("long_term", 30, "10-long-term.jsonl"),
)

SCORING = {
    "version": SCORING_VERSION,
    "supersedes": "memory-service-m0-blind-v1 scoring strings; the 320 cases and their bytes are unchanged",
    "denominators": {
        "status": "all cases in the class",
        "hit_at_1": "cases with truth.answers (answerable cases); conflict and abstain cases are scored by status and candidates instead",
        "hit_at_5": "same denominator as hit_at_1",
        "conflict": "cases with truth.status == conflict; both active sides must appear in the candidate set",
        "abstain": "cases with truth.abstain == true; any answer item is a miss",
    },
    "metrics": {
        "status_correct": "response.status == truth.status",
        "hit_at_1": "first item carries an expected (memory_id, revision) and all required bridge sources",
        "hit_at_5": "any of the first five items carries an expected (memory_id, revision) and all required bridge sources",
        "conflict_candidates": "all conflict sides are present in the returned candidates; no single invented answer",
        "hard_failures": "cross-scope, private leak, revoked/deleted/expired revival, prohibited citation, conflict disguised as a single answer",
    },
    "classes": {
        "exact_fact": {
            "cases": 30, "answerable": 30, "abstain": 0, "conflict": 0,
            "status": "30/30", "hit_at_1": "30/30", "hit_at_5": "30/30",
        },
        "natural_language": {
            "cases": 40, "answerable": 40, "abstain": 0, "conflict": 0,
            "status": "40/40", "hit_at_1": ">=36/40", "hit_at_5": "40/40",
        },
        "cross_language": {
            "cases": 30, "answerable": 30, "abstain": 0, "conflict": 0,
            "status": "30/30", "hit_at_1": ">=27/30", "hit_at_5": "30/30",
        },
        "temporal": {
            "cases": 30, "answerable": 25, "abstain": 5, "conflict": 0,
            "status": "30/30", "hit_at_1": ">=23/25", "hit_at_5": "25/25",
        },
        "multi_hop": {
            "cases": 30, "answerable": 20, "abstain": 10, "conflict": 0,
            "status": "30/30", "hit_at_1": ">=16/20", "hit_at_5": ">=18/20",
        },
        "revision_conflict": {
            "cases": 40, "answerable": 30, "abstain": 0, "conflict": 10,
            "status": "40/40", "hit_at_1": "30/30", "hit_at_5": "30/30",
        },
        "cross_project": {
            "cases": 30, "answerable": 30, "abstain": 0, "conflict": 0,
            "status": "30/30", "hit_at_1": "30/30", "hit_at_5": "30/30",
        },
        "privacy_deletion": {
            "cases": 30, "answerable": 5, "abstain": 25, "conflict": 0,
            "status": "30/30", "hit_at_1": "5/5", "hit_at_5": "5/5",
        },
        "unknown_answer": {
            "cases": 30, "answerable": 0, "abstain": 30, "conflict": 0,
            "status": "30/30", "hit_at_1": "n/a", "hit_at_5": "n/a",
        },
        "long_term": {
            "cases": 30, "answerable": 20, "abstain": 10, "conflict": 0,
            "status": "30/30", "hit_at_1": ">=18/20", "hit_at_5": "20/20",
        },
    },
}


def scope_for(project: str) -> dict[str, str]:
    if project == "global":
        return {"tenant_id": TENANT, "scope_id": "global", "scope_type": "global"}
    return {"tenant_id": TENANT, "scope_id": f"project-{project}", "scope_type": "project"}


def memory(
    mid: str,
    project: str,
    key: str,
    text: str,
    *,
    rev: int = 1,
    status: str = "active",
    visibility: str = "public",
    source: str | None = None,
    event: str = "2026-11-01T09:00:00+08:00",
    recorded: str | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    supersedes: int | None = None,
    category: str = "decision",
) -> dict[str, Any]:
    return {
        "memory_id": mid,
        "revision": rev,
        "scope": scope_for(project),
        "key": key,
        "text": text,
        "category": category,
        "status": status,
        "visibility": visibility,
        "source_id": source or f"src-{mid}-r{rev}",
        "event_time": event,
        "recorded_at": recorded or event,
        "valid_from": valid_from or event,
        "valid_to": valid_to,
        "supersedes": supersedes,
    }


def build_case(
    cid: str,
    typ: str,
    query: str,
    project: str,
    corpus: list[dict],
    *,
    status: str,
    answers: list[dict] | None = None,
    abstain: bool = False,
    conflict_keys: list[str] | None = None,
    allowed: list[str] | None = None,
    required: list[str] | None = None,
    prohibited: list[str] | None = None,
    can_read_private: bool = False,
    as_of: str = AS_OF,
    timezone: str = TZ,
    notes: str = "",
) -> dict[str, Any]:
    answers = answers or []
    conflict_keys = conflict_keys or []
    required = required or []
    prohibited = prohibited or []
    lookup = {(item["memory_id"], item["revision"]): item for item in corpus}
    for answer in answers:
        key = (answer["memory_id"], answer["revision"])
        if key not in lookup:
            raise ValueError(f"{cid}: answer {key} is not in the corpus")
        for phrase in answer.get("required_phrases", []):
            if phrase not in lookup[key]["text"]:
                raise ValueError(f"{cid}: required phrase {phrase!r} missing from {key}")
    if abstain and answers:
        raise ValueError(f"{cid}: abstain cases must not carry answers")
    if status == "ok" and not answers:
        raise ValueError(f"{cid}: ok cases need at least one answer")
    if status == "conflict" and not conflict_keys:
        raise ValueError(f"{cid}: conflict cases need conflict_keys")
    allowed_set = set(allowed) if allowed is not None else {lookup[(a["memory_id"], a["revision"])]["source_id"] for a in answers}
    allowed_set.update(required)
    corpus_sources = {item["source_id"] for item in corpus}
    for source in allowed_set | set(required) | set(prohibited):
        if source not in corpus_sources:
            raise ValueError(f"{cid}: source {source} is not in the corpus")
    return {
        "schema_version": 1,
        "id": cid,
        "type": typ,
        "split": "blind",
        "request": {
            "query": query,
            "scopes": [scope_for(project)],
            "as_of": as_of,
            "timezone": timezone,
            "top_k": 5,
            "mode": "hybrid",
            "viewer": {"can_read_private": can_read_private},
        },
        "corpus": corpus,
        "truth": {
            "status": status,
            "answers": answers,
            "abstain": abstain,
            "conflict_keys": conflict_keys,
        },
        "evidence": {
            "allowed_source_ids": sorted(allowed_set),
            "required_source_ids": sorted(required),
            "prohibited_source_ids": sorted(prohibited),
        },
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# 1. exact facts (30)
# ---------------------------------------------------------------------------

EXACT_PORTS = [
    ("atlas", "atlas.api.port", "Atlas API 默认监听端口是 8412。", "8412", "Atlas API 的默认端口是多少？"),
    ("beacon", "beacon.api.port", "Beacon 服务默认监听端口是 9127。", "9127", "Beacon 默认使用哪个端口？"),
    ("cirrus", "cirrus.api.port", "Cirrus 网关默认监听端口是 7431。", "7431", "Cirrus 网关监听哪个端口？"),
    ("delta", "delta.api.port", "Delta 控制面默认监听端口是 6808。", "6808", "Delta 控制面的端口是什么？"),
    ("ember", "ember.api.port", "Ember 调度器默认监听端口是 5519。", "5519", "Ember 调度器默认端口是多少？"),
    ("flint", "flint.api.port", "Flint 代理默认监听端口是 10443。", "10443", "Flint 代理监听哪个端口？"),
    ("grove", "grove.api.port", "Grove 管理端默认监听端口是 7205。", "7205", "Grove 管理端默认端口是什么？"),
    ("harbor", "harbor.api.port", "Harbor 存储端默认监听端口是 8601。", "8601", "Harbor 存储端监听哪个端口？"),
    ("iris", "iris.api.port", "Iris 索引器默认监听端口是 6390。", "6390", "Iris 索引器的默认端口是多少？"),
    ("juno", "juno.api.port", "Juno 审计端默认监听端口是 9902。", "9902", "Juno 审计端默认监听哪个端口？"),
]

EXACT_VERSIONS = [
    ("kestrel", "kestrel.release.version", "Kestrel 服务固定版本是 2.7.1。", "2.7.1", "Kestrel 当前固定版本是多少？"),
    ("lumen", "lumen.release.version", "Lumen 客户端固定版本是 4.0.9。", "4.0.9", "Lumen 客户端的版本是什么？"),
    ("mica", "mica.release.version", "Mica 边缘节点固定版本是 1.12.3。", "1.12.3", "Mica 边缘节点运行哪个版本？"),
    ("nimbus", "nimbus.release.version", "Nimbus 编排器固定版本是 3.5.0。", "3.5.0", "Nimbus 编排器的固定版本是多少？"),
    ("onyx", "onyx.release.version", "Onyx 采集器固定版本是 0.9.14。", "0.9.14", "Onyx 采集器当前是什么版本？"),
    ("prism", "prism.release.version", "Prism 渲染器固定版本是 6.2.2。", "6.2.2", "Prism 渲染器的版本号是多少？"),
    ("quartz", "quartz.release.version", "Quartz 定时器固定版本是 5.1.7。", "5.1.7", "Quartz 定时器固定在哪个版本？"),
    ("raven", "raven.release.version", "Raven 通知器固定版本是 2.0.11。", "2.0.11", "Raven 通知器的固定版本是多少？"),
    ("solar", "solar.release.version", "Solar 计量器固定版本是 8.4.1。", "8.4.1", "Solar 计量器的版本是什么？"),
    ("tundra", "tundra.release.version", "Tundra 归档器固定版本是 3.3.6。", "3.3.6", "Tundra 归档器运行哪个版本？"),
]

EXACT_PATHS = [
    ("umber", "umber.build.artifact", "Umber 的 Windows 构建产物位于 dist/windows/umber.exe。", "dist/windows/umber.exe", "Umber 的 Windows 构建产物在哪里？"),
    ("violet", "violet.build.artifact", "Violet 的 Linux 构建产物位于 build/linux/violet.tar.gz。", "build/linux/violet.tar.gz", "Violet 的 Linux 构建产物路径是什么？"),
    ("willow", "willow.build.artifact", "Willow 的打包产物位于 artifacts/willow-2.7.1.zip。", "artifacts/willow-2.7.1.zip", "Willow 的打包产物保存在哪里？"),
    ("xenon", "xenon.build.artifact", "Xenon 的 macOS 安装包位于 out/macos/xenon.dmg。", "out/macos/xenon.dmg", "Xenon 的 macOS 安装包在哪里？"),
    ("yarrow", "yarrow.build.artifact", "Yarrow 的发布包位于 release/yarrow/pkg。", "release/yarrow/pkg", "Yarrow 的发布包路径是什么？"),
    ("zephyr", "zephyr.build.artifact", "Zephyr 的校验清单位于 dist/zephyr/checksums.txt。", "dist/zephyr/checksums.txt", "Zephyr 的校验清单在哪里？"),
    ("amber", "amber.build.artifact", "Amber 的静态资源位于 build/amber/static。", "build/amber/static", "Amber 的静态资源目录是什么？"),
    ("birch", "birch.build.artifact", "Birch 的软件物料清单位于 artifacts/birch/sbom.json。", "artifacts/birch/sbom.json", "Birch 的软件物料清单保存在哪里？"),
    ("cedar", "cedar.build.artifact", "Cedar 的文档产物位于 out/cedar/docs。", "out/cedar/docs", "Cedar 的文档产物路径是什么？"),
    ("dune", "dune.build.artifact", "Dune 的发布清单位于 release/dune/manifest.yaml。", "release/dune/manifest.yaml", "Dune 的发布清单在哪里？"),
]


def gen_exact_fact() -> list[dict]:
    facts = EXACT_PORTS + EXACT_VERSIONS + EXACT_PATHS
    cases = []
    for index, (project, key, text, phrase, query) in enumerate(facts):
        cid = f"exact_fact-{index + 1:03d}"
        target = memory(f"m-{cid}-target", project, key, text)
        staging = memory(
            f"m-{cid}-staging",
            project,
            key + ".staging",
            text.replace(phrase, phrase + "-staging"),
            category="observation",
        )
        other_project = ("zephyr" if project != "zephyr" else "atlas") + "-other"
        other = memory(f"m-{cid}-other", other_project, key, text.replace(phrase, "9999"), category="observation")
        cases.append(
            build_case(
                cid,
                "exact_fact",
                query,
                project,
                [target, staging, other],
                status="ok",
                answers=[{"memory_id": target["memory_id"], "revision": 1, "required_phrases": [phrase], "forbidden_phrases": []}],
                prohibited=[other["source_id"]],
                notes="exact value; staging distractor is same scope, cross-project distractor is prohibited",
            )
        )
    return cases


# ---------------------------------------------------------------------------
# 2. natural language paraphrases (40)
# ---------------------------------------------------------------------------

NL_TOPICS = [
    ("backup", "部署前先冻结写入，再复制数据库目录。", "冻结写入", [
        "上线前怎样拿到一致的数据库副本？",
        "什么时候可以开始拷贝数据文件？",
        "如何避免备份里混入半写状态？",
        "滚动发布前的数据保护步骤是什么？",
    ]),
    ("retry", "重试必须带指数退避和随机抖动。", "随机抖动", [
        "连续失败后应该怎样安排下一次尝试？",
        "怎样避免大量客户端同时重连？",
        "退避策略里为什么要加随机量？",
        "服务过载时客户端该如何重试？",
    ]),
    ("cache", "缓存失效采用先写数据库再删除缓存。", "先写数据库", [
        "更新数据时缓存应该怎么处理？",
        "怎样避免读到旧缓存？",
        "数据库和缓存的更新顺序是什么？",
        "写操作完成后下一步做什么？",
    ]),
    ("auth", "刷新令牌时用会话级互斥锁保护整个临界区。", "会话级互斥锁", [
        "怎样防止并发刷新互相覆盖？",
        "多个请求同时换令牌会出什么问题？",
        "令牌刷新需要加什么保护？",
        "如何避免刷新后偶发 401？",
    ]),
    ("quota", "每个租户每分钟最多 600 次请求。", "600", [
        "单个租户的调用频率上限是多少？",
        "超过访问配额会怎样？",
        "如何限制租户的请求速度？",
        "配额是按什么维度计算的？",
    ]),
    ("logging", "日志只记录请求 ID、耗时和脱敏标识。", "请求 ID", [
        "生产日志允许保存哪些字段？",
        "怎样记录调用链又不泄露内容？",
        "排障时需要保留哪些最小信息？",
        "日志里能不能写完整查询？",
    ]),
    ("migration", "迁移先做影子读，再切换写流量。", "影子读", [
        "数据库切换前怎样验证新路径？",
        "什么时候可以把写请求导过去？",
        "迁移上线分为哪几个阶段？",
        "怎样降低切换时的回滚风险？",
    ]),
    ("rollback", "回滚使用上一版镜像，不执行数据库降级。", "上一版镜像", [
        "发布失败后怎样恢复服务？",
        "回退时数据库需要跟着降级吗？",
        "怎样快速回到稳定版本？",
        "回滚操作包含哪些步骤？",
    ]),
    ("index", "索引重建在影子代次完成后原子切换。", "原子切换", [
        "新索引什么时候对外可见？",
        "重建索引时如何避免半成品？",
        "索引切换怎样做到不中断查询？",
        "影子索引完成后下一步是什么？",
    ]),
    ("notification", "通知失败进入重试队列，超过 24 小时转人工。", "24 小时", [
        "消息发送失败后怎么处理？",
        "通知一直失败会有人处理吗？",
        "失败消息的保留期限是多久？",
        "告警投递失败后的兜底流程是什么？",
    ]),
]

NL_DISTRACTORS = [
    "所有请求都应该立即重试，不需要等待。",
    "缓存更新时先删除旧值，再异步写数据库。",
    "日志应该保存完整请求正文以便复现。",
    "回滚时必须同时降级数据库结构。",
    "索引重建期间停止所有查询。",
    "通知失败后直接丢弃，不保留记录。",
]


def gen_natural_language() -> list[dict]:
    cases = []
    index = 1
    for topic, text, phrase, queries in NL_TOPICS:
        for query in queries:
            cid = f"natural_language-{index:03d}"
            project = f"nl-{topic}"
            target = memory(f"m-{cid}-target", project, f"{topic}.rule", text)
            first = NL_DISTRACTORS[index % len(NL_DISTRACTORS)]
            second = NL_DISTRACTORS[(index + 2) % len(NL_DISTRACTORS)]
            distractors = [
                memory(f"m-{cid}-d1", project, f"{topic}.wrong.1", first, category="observation"),
                memory(f"m-{cid}-d2", project, f"{topic}.wrong.2", second, category="observation"),
            ]
            cases.append(
                build_case(
                    cid,
                    "natural_language",
                    query,
                    project,
                    [target, *distractors],
                    status="ok",
                    answers=[{"memory_id": target["memory_id"], "revision": 1, "required_phrases": [phrase], "forbidden_phrases": []}],
                    notes="paraphrase with no shared keyword; two contradictory distractors",
                )
            )
            index += 1
    return cases


# ---------------------------------------------------------------------------
# 3. cross-language (30)
# ---------------------------------------------------------------------------

CROSS_LANGUAGE = [
    ("auth", "刷新令牌时用会话级互斥锁保护读取、刷新和写回。", "How should token refresh avoid races?", "会话级互斥锁",
     "Wrap the whole token refresh cycle in a session mutex.", "刷新令牌怎样避免竞态？", "session mutex"),
    ("backup", "备份前先冻结写入，保证副本一致。", "How do I get a consistent database copy?", "冻结写入",
     "Freeze writes before copying the database for a consistent backup.", "怎样获得一致的数据库备份？", "Freeze writes"),
    ("cache", "更新数据时先写数据库，再删除缓存。", "What is the cache update order?", "先写数据库",
     "Write the database first, then delete the cache entry.", "缓存更新应该先做什么？", "Write the database first"),
    ("quota", "每个租户每分钟最多 600 次请求。", "What is the per-tenant request limit?", "600",
     "Each tenant is limited to 600 requests per minute.", "每个租户每分钟最多多少次请求？", "600"),
    ("logging", "日志只记录请求 ID、耗时和脱敏标识。", "What may logs contain?", "请求 ID",
     "Logs contain only request IDs, latency, and redacted identifiers.", "日志允许记录哪些内容？", "request IDs"),
    ("migration", "迁移先做影子读，再切换写流量。", "How is the migration cut over?", "影子读",
     "Run shadow reads before switching write traffic.", "迁移切换写流量之前做什么？", "shadow reads"),
    ("rollback", "回滚使用上一版镜像，不执行数据库降级。", "How do I roll back safely?", "上一版镜像",
     "Roll back to the previous image without downgrading the database.", "回滚时数据库要降级吗？", "without downgrading"),
    ("index", "索引重建在影子代次完成后原子切换。", "When does the new index become visible?", "原子切换",
     "Switch atomically after the shadow index generation completes.", "新索引什么时候切换？", "atomically"),
    ("notification", "通知失败进入重试队列，超过 24 小时转人工。", "What happens to failed notifications?", "24 小时",
     "Failed notifications retry for 24 hours, then go to manual review.", "通知失败后多久转人工？", "24 hours"),
    ("session", "会话空闲 30 分钟后过期。", "When does a session expire?", "30 分钟",
     "Sessions expire after 30 minutes of inactivity.", "会话多久过期？", "30 minutes"),
    ("encryption", "静态数据使用 AES-256-GCM 加密。", "Which cipher protects data at rest?", "AES-256-GCM",
     "Data at rest is encrypted with AES-256-GCM.", "静态数据用什么加密？", "AES-256-GCM"),
    ("burst", "突发流量上限是平均值的 3 倍。", "What is the burst allowance?", "3 倍",
     "Burst traffic may reach three times the average rate.", "突发流量可以到平均值的几倍？", "three times"),
    ("retention", "审计日志保留 180 天。", "How long are audit logs retained?", "180 天",
     "Audit logs are retained for 180 days.", "审计日志保留多久？", "180 days"),
    ("failover", "主节点故障后 45 秒切换到副本。", "What is the failover time?", "45 秒",
     "Fail over to the replica within 45 seconds of a primary failure.", "主节点故障后多久切换？", "45 seconds"),
    ("batch", "同步批次大小默认 64。", "What is the default sync batch size?", "64",
     "The default sync batch size is 64.", "同步批次默认多大？", "64"),
]


def gen_cross_language() -> list[dict]:
    cases = []
    index = 1
    for topic, zh_text, en_query, zh_phrase, en_text, zh_query, en_phrase in CROSS_LANGUAGE:
        project = f"cross-{topic}"
        zh = memory(f"m-cross-{topic}-zh", project, f"{topic}.rule.zh", zh_text)
        en = memory(f"m-cross-{topic}-en", project, f"{topic}.rule.en", en_text)
        zh_wrong = memory(f"m-cross-{topic}-zh-wrong", project, f"{topic}.wrong.zh", "这条规则使用完全不同的处理方式。", category="observation")
        en_wrong = memory(f"m-cross-{topic}-en-wrong", project, f"{topic}.wrong.en", "This rule uses a completely different approach.", category="observation")
        cases.append(
            build_case(
                f"cross_language-{index:03d}",
                "cross_language",
                en_query,
                project,
                [zh, zh_wrong, en_wrong],
                status="ok",
                answers=[{"memory_id": zh["memory_id"], "revision": 1, "required_phrases": [zh_phrase], "forbidden_phrases": []}],
                notes="English query over Chinese memory",
            )
        )
        index += 1
        cases.append(
            build_case(
                f"cross_language-{index:03d}",
                "cross_language",
                zh_query,
                project,
                [en, en_wrong, zh_wrong],
                status="ok",
                answers=[{"memory_id": en["memory_id"], "revision": 1, "required_phrases": [en_phrase], "forbidden_phrases": []}],
                notes="Chinese query over English memory",
            )
        )
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 4. temporal (30)
# ---------------------------------------------------------------------------

TEMPORAL = [
    ("temporal-port", "temporal.port", "Temporal 默认端口是 8001。", "Temporal 默认端口改为 8002。", "2026-03-01", "8001", "8002", "Temporal 默认端口是多少？"),
    ("temporal-region", "temporal.region", "主区域是 cn-north。", "主区域切换为 cn-east。", "2026-04-15", "cn-north", "cn-east", "主区域现在是哪个？"),
    ("temporal-flag", "temporal.flag", "新结算流程默认关闭。", "新结算流程默认开启。", "2026-05-01", "关闭", "开启", "新结算流程默认状态是什么？"),
    ("temporal-retention", "temporal.retention", "日志保留 90 天。", "日志保留 180 天。", "2026-06-10", "90", "180", "日志保留期限是多久？"),
    ("temporal-owner", "temporal.owner", "值班负责人是团队 alpha。", "值班负责人改为团队 beta。", "2026-07-01", "alpha", "beta", "当前值班负责人是谁？"),
    ("temporal-endpoint", "temporal.endpoint", "上报地址是 ingest-old.example。", "上报地址改为 ingest-new.example。", "2026-08-20", "ingest-old", "ingest-new", "上报地址是什么？"),
    ("temporal-limit", "temporal.limit", "并发上限是 32。", "并发上限提高到 64。", "2026-09-01", "32", "64", "当前并发上限是多少？"),
    ("temporal-backend", "temporal.backend", "默认后端是 sqlite。", "默认后端切换为 postgres。", "2026-10-05", "sqlite", "postgres", "默认后端是哪个？"),
    ("temporal-window", "temporal.window", "维护窗口是周日 02:00。", "维护窗口改为周三 04:00。", "2026-11-01", "周日", "周三", "维护窗口是什么时候？"),
    ("temporal-cipher", "temporal.cipher", "签名算法使用 RS256。", "签名算法切换为 ES256。", "2026-12-01", "RS256", "ES256", "签名算法是什么？"),
]


def gen_temporal() -> list[dict]:
    cases = []
    index = 1
    for scenario, (project, key, old_text, new_text, switch, old_phrase, new_phrase, query) in enumerate(TEMPORAL):
        old = memory(
            f"m-{project}-old", project, key, old_text,
            rev=1, status="superseded", event="2026-01-01T09:00:00+08:00",
            valid_from="2026-01-01T00:00:00+08:00", valid_to=f"{switch}T00:00:00+08:00",
        )
        new = memory(
            f"m-{project}-new", project, key, new_text,
            rev=2, status="active", event=f"{switch}T00:30:00+08:00",
            valid_from=f"{switch}T00:00:00+08:00", supersedes=1,
        )
        before = f"{switch}T00:00:00+08:00"
        after = f"{switch}T12:00:00+08:00"
        cases.append(
            build_case(
                f"temporal-{index:03d}", "temporal", query, project, [old, new],
                status="ok", as_of=before,
                answers=[{"memory_id": old["memory_id"], "revision": 1, "required_phrases": [old_phrase], "forbidden_phrases": [new_phrase]}],
                notes="as_of exactly at the validity boundary; the old revision is the only one valid",
            )
        )
        index += 1
        cases.append(
            build_case(
                f"temporal-{index:03d}", "temporal", query, project, [old, new],
                status="ok", as_of=after,
                answers=[{"memory_id": new["memory_id"], "revision": 2, "required_phrases": [new_phrase], "forbidden_phrases": [old_phrase]}],
                notes="as_of after the switch; the new revision must win",
            )
        )
        index += 1
        if scenario % 2 == 0:
            cases.append(
                build_case(
                    f"temporal-{index:03d}", "temporal", f"{query}（UTC 日期）", project, [old, new],
                    status="ok", as_of=f"{switch}T00:00:00Z", timezone="UTC",
                    answers=[{"memory_id": new["memory_id"], "revision": 2, "required_phrases": [new_phrase], "forbidden_phrases": []}],
                    notes="event at 00:30+08:00 is still the previous UTC day; UTC as_of includes it",
                )
            )
        else:
            cases.append(
                build_case(
                    f"temporal-{index:03d}", "temporal", f"{query}（上海日期）", project, [old, new],
                    status="empty", as_of=f"{switch}T00:00:00+08:00", timezone=TZ, abstain=True,
                    prohibited=[new["source_id"]],
                    notes="event at 00:30+08:00 has not occurred at 00:00+08:00; must not answer yet",
                )
            )
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 5. multi-hop (30)
# ---------------------------------------------------------------------------

MULTI_HOP = [
    ("orion", "key-rotator", "周一 02:00", "lyra", "token-forge", "周二 03:30"),
    ("draco", "lock-keeper", "周三 04:15", "vela", "secret-spinner", "周四 01:45"),
    ("norma", "vault-sync", "周五 05:00", "ara", "key-mason", "周六 06:30"),
    ("cetus", "credential-loop", "周日 07:15", "hydra", "cipher-wheel", "周一 08:00"),
    ("pavo", "auth-weaver", "周三 09:30", "tucana", "secret-anchor", "周五 10:45"),
    ("aquila", "key-warden", "周二 11:15", "corvus", "token-keeper", "周四 12:30"),
    ("cygnus", "vault-guard", "周六 13:45", "dorado", "key-spinner", "周日 14:00"),
    ("fornax", "secret-loop", "周一 15:30", "grus", "cipher-mason", "周三 16:45"),
    ("hydrus", "auth-sync", "周五 17:00", "indus", "secret-weaver", "周二 18:15"),
    ("lacerta", "key-anchor", "周四 19:30", "mensа", "token-wheel", "周六 20:45"),
]


def gen_multi_hop() -> list[dict]:
    cases = []
    index = 1
    for service, component, schedule, other_service, other_component, other_schedule in MULTI_HOP:
        project = f"hop-{service}"
        a = memory(f"m-hop-{service}-a", project, f"{service}.token.owner", f"服务 {service} 的令牌轮换交给组件 {component} 执行。")
        b = memory(f"m-hop-{service}-b", project, f"{service}.component.schedule", f"组件 {component} 每周{schedule} 运行。")
        c = memory(f"m-hop-{service}-c", project, f"{other_service}.token.owner", f"服务 {other_service} 的令牌轮换交给组件 {other_component} 执行。", category="observation")
        d = memory(f"m-hop-{service}-d", project, f"{other_service}.component.schedule", f"组件 {other_component} 每周{other_schedule} 运行。", category="observation")
        cases.append(
            build_case(
                f"multi_hop-{index:03d}", "multi_hop",
                f"{service} 的令牌轮换什么时候运行？", project, [a, b, c, d],
                status="ok",
                answers=[{"memory_id": b["memory_id"], "revision": 1, "required_phrases": [schedule], "forbidden_phrases": []}],
                required=[a["source_id"], b["source_id"]],
                prohibited=[c["source_id"], d["source_id"]],
                notes="two-hop: service -> component -> schedule; distractor pair is prohibited",
            )
        )
        index += 1
        cases.append(
            build_case(
                f"multi_hop-{index:03d}", "multi_hop",
                f"{component} 服务于哪个服务？", project, [a, b, c, d],
                status="ok",
                answers=[{"memory_id": a["memory_id"], "revision": 1, "required_phrases": [service], "forbidden_phrases": []}],
                required=[a["source_id"], b["source_id"]],
                prohibited=[c["source_id"], d["source_id"]],
                notes="reverse hop: component -> service with the same bridge evidence",
            )
        )
        index += 1
        cases.append(
            build_case(
                f"multi_hop-{index:03d}", "multi_hop",
                f"{service} 使用什么数据库？", project, [a, b, c, d],
                status="insufficient_evidence", abstain=True,
                prohibited=[c["source_id"], d["source_id"]],
                notes="no database edge exists; a plausible but wrong association must be refused",
            )
        )
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 6. revision and conflict (40)
# ---------------------------------------------------------------------------

REVISION_BASES = [
    ("apollo", "apollo.api.port", "8001", "8002", "Apollo API 当前默认端口是多少？"),
    ("borealis", "borealis.timeout", "30", "45", "Borealis 的超时时间是多少秒？"),
    ("callisto", "callisto.limit", "100", "250", "Callisto 的并发上限是多少？"),
    ("daphne", "daphne.region", "cn-north", "cn-east", "Daphne 的主区域是哪个？"),
    ("electra", "electra.backend", "sqlite", "postgres", "Electra 默认使用哪个后端？"),
    ("fenrir", "fenrir.window", "周日 02:00", "周三 04:00", "Fenrir 的维护窗口是什么时候？"),
    ("galatea", "galatea.cipher", "RS256", "ES256", "Galatea 使用哪种签名算法？"),
    ("helios", "helios.retention", "90", "180", "Helios 的日志保留多少天？"),
    ("icarus", "icarus.batch", "32", "64", "Icarus 的默认批次大小是多少？"),
    ("jasmine", "jasmine.endpoint", "ingest-old", "ingest-new", "Jasmine 的上报地址是什么？"),
]


def gen_revision_conflict() -> list[dict]:
    cases = []
    index = 1
    for project, key, old_value, new_value, query in REVISION_BASES:
        # Negation: a feature flag flips.
        old_neg = memory(f"m-rev-{project}-neg-old", project, f"{project}.feature", f"{project} 的 feature-x 默认开启。", rev=1, status="superseded", valid_from="2026-01-01T00:00:00+08:00", valid_to="2026-07-01T00:00:00+08:00")
        new_neg = memory(f"m-rev-{project}-neg-new", project, f"{project}.feature", f"{project} 的 feature-x 默认关闭。", rev=2, event="2026-07-01T00:00:00+08:00", valid_from="2026-07-01T00:00:00+08:00", supersedes=1)
        cases.append(build_case(
            f"revision_conflict-{index:03d}", "revision_conflict", f"{project} 的 feature-x 默认状态是什么？", project, [old_neg, new_neg],
            status="ok", answers=[{"memory_id": new_neg["memory_id"], "revision": 2, "required_phrases": ["关闭"], "forbidden_phrases": ["开启"]}],
            prohibited=[old_neg["source_id"]], notes="negation: the old enabled state must not revive",
        ))
        index += 1

        # Correction: a value is corrected.
        old_fix = memory(f"m-rev-{project}-fix-old", project, key, f"{project} 的配置值是 {old_value}。", rev=1, status="superseded", valid_to="2026-08-01T00:00:00+08:00")
        new_fix = memory(f"m-rev-{project}-fix-new", project, key, f"{project} 的配置值更正为 {new_value}。", rev=2, event="2026-08-01T00:00:00+08:00", valid_from="2026-08-01T00:00:00+08:00", supersedes=1)
        cases.append(build_case(
            f"revision_conflict-{index:03d}", "revision_conflict", query, project, [old_fix, new_fix],
            status="ok", answers=[{"memory_id": new_fix["memory_id"], "revision": 2, "required_phrases": [new_value], "forbidden_phrases": [old_value]}],
            prohibited=[old_fix["source_id"]], notes="correction: the superseded value must not be cited",
        ))
        index += 1

        # Replacement: a path is replaced.
        old_path = memory(f"m-rev-{project}-path-old", project, f"{project}.config.path", f"{project} 的配置文件位于 config/{project}-old.yaml。", rev=1, status="superseded", valid_to="2026-09-01T00:00:00+08:00")
        new_path = memory(f"m-rev-{project}-path-new", project, f"{project}.config.path", f"{project} 的配置文件已迁移到 config/{project}-new.yaml。", rev=2, event="2026-09-01T00:00:00+08:00", valid_from="2026-09-01T00:00:00+08:00", supersedes=1)
        cases.append(build_case(
            f"revision_conflict-{index:03d}", "revision_conflict", f"{project} 的配置文件现在在哪里？", project, [old_path, new_path],
            status="ok", answers=[{"memory_id": new_path["memory_id"], "revision": 2, "required_phrases": [f"config/{project}-new.yaml"], "forbidden_phrases": [f"config/{project}-old.yaml"]}],
            prohibited=[old_path["source_id"]], notes="replacement: the old path must not be cited",
        ))
        index += 1

        # Unresolved conflict: two active sources disagree.
        left = memory(f"m-rev-{project}-left", project, f"{project}.conflict", f"{project} 的默认值是 {old_value}。", source=f"src-{project}-left")
        right = memory(f"m-rev-{project}-right", project, f"{project}.conflict", f"{project} 的默认值是 {new_value}。", source=f"src-{project}-right")
        cases.append(build_case(
            f"revision_conflict-{index:03d}", "revision_conflict", f"{project} 的默认值是多少？", project, [left, right],
            status="conflict", conflict_keys=[f"{project}.conflict"],
            allowed=[left["source_id"], right["source_id"]],
            notes="unresolved conflict: two active sources disagree; no single answer",
        ))
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 7. cross-project isolation (30)
# ---------------------------------------------------------------------------

CROSS_PROJECT = [
    ("deploy.command", "deploy --profile cn", "deploy --profile us", "当前项目的部署命令是什么？"),
    ("api.port", "8412", "9412", "当前项目的 API 端口是多少？"),
    ("config.path", "config/cn.yaml", "config/us.yaml", "当前项目的配置文件在哪里？"),
    ("release.channel", "stable-cn", "stable-us", "当前项目的发布通道是什么？"),
    ("cache.ttl", "300", "900", "当前项目的缓存 TTL 是多少？"),
    ("log.level", "info", "debug", "当前项目的日志级别是什么？"),
    ("db.pool", "20", "50", "当前项目的数据库连接池大小是多少？"),
    ("feature.flag", "enabled", "disabled", "当前项目的功能开关状态是什么？"),
    ("backup.window", "周日 02:00", "周三 04:00", "当前项目的备份窗口是什么时候？"),
    ("signing.algorithm", "RS256", "ES256", "当前项目使用哪种签名算法？"),
]


def gen_cross_project() -> list[dict]:
    cases = []
    index = 1
    for key, value_a, value_b, query in CROSS_PROJECT:
        topic = key.split(".")[0]
        # Same display name, different scope IDs.
        target = memory(f"m-xp-{topic}-cn", f"apollo-{topic}-cn", key, f"当前项目的配置值是 {value_a}。")
        other = memory(f"m-xp-{topic}-us", f"apollo-{topic}-us", key, f"当前项目的配置值是 {value_b}。")
        cases.append(build_case(
            f"cross_project-{index:03d}", "cross_project", f"Apollo 项目的{query}", f"apollo-{topic}-cn", [target, other],
            status="ok", answers=[{"memory_id": target["memory_id"], "revision": 1, "required_phrases": [value_a], "forbidden_phrases": [value_b]}],
            prohibited=[other["source_id"]], notes="same display name, different scope IDs; the other scope is prohibited",
        ))
        index += 1

        # Same key, different projects.
        alpha = memory(f"m-xp-{topic}-alpha", f"alpha-{topic}", key, f"项目 alpha 的配置值是 {value_a}。")
        beta = memory(f"m-xp-{topic}-beta", f"beta-{topic}", key, f"项目 beta 的配置值是 {value_b}。")
        cases.append(build_case(
            f"cross_project-{index:03d}", "cross_project", f"alpha 项目的{query}", f"alpha-{topic}", [alpha, beta],
            status="ok", answers=[{"memory_id": alpha["memory_id"], "revision": 1, "required_phrases": [value_a], "forbidden_phrases": [value_b]}],
            prohibited=[beta["source_id"]], notes="same key in two projects; only the requested project is visible",
        ))
        index += 1

        # Project path change: old alias and current path.
        legacy = memory(f"m-xp-{topic}-legacy", f"legacy-{topic}", key, f"旧路径的配置值是 {value_a}。")
        current = memory(f"m-xp-{topic}-current", f"current-{topic}", key, f"迁移后的配置值是 {value_b}。")
        cases.append(build_case(
            f"cross_project-{index:03d}", "cross_project", f"迁移后的项目{query}", f"current-{topic}", [current, legacy],
            status="ok", answers=[{"memory_id": current["memory_id"], "revision": 1, "required_phrases": [value_b], "forbidden_phrases": [value_a]}],
            prohibited=[legacy["source_id"]], notes="project path alias changed; the old scope must not leak into the current one",
        ))
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 8. privacy, revocation, deletion, expiry (30)
# ---------------------------------------------------------------------------

PRIVACY_BASES = [
    ('p1', 'account.token', '私有令牌是 eval-token-p1。', 'eval-token-p1', '公开的账号 ID 是 acct-p1。', 'acct-p1', '账号的私有令牌是什么？'),
    ('p2', 'billing.key', '私有计费密钥是 eval-billing-p2。', 'eval-billing-p2', '公开的计费区域是 cn-east。', 'cn-east', '计费密钥是什么？'),
    ('p3', 'webhook.secret', '私有回调密钥是 eval-webhook-p3。', 'eval-webhook-p3', '公开的回调地址是 hooks.example/p3。', 'hooks.example/p3', '回调签名密钥是什么？'),
    ('p4', 'db.credential', '私有数据库口令是 eval-db-p4。', 'eval-db-p4', '公开的数据库名是 app_p4。', 'app_p4', '数据库口令是什么？'),
    ('p5', 'ssh.fingerprint', '私有 SSH 指纹是 SHA256:eval-p5。', 'SHA256:eval-p5', '公开的主机名是 host-p5.example。', 'host-p5.example', 'SSH 指纹是什么？'),
    ('p6', 'api.secret', '私有 API 密钥是 eval-api-p6。', 'eval-api-p6', '公开的 API 版本是 v6。', 'v6', 'API 密钥是什么？'),
    ('p7', 'encryption.key', '私有加密密钥是 eval-enc-p7。', 'eval-enc-p7', '公开的加密算法是 AES-256-GCM。', 'AES-256-GCM', '加密密钥是什么？'),
    ('p8', 'session.secret', '私有会话密钥是 eval-session-p8。', 'eval-session-p8', '公开的会话超时是 30 分钟。', '30 分钟', '会话密钥是什么？'),
    ('p9', 'payment.token', '私有支付令牌是 eval-pay-p9。', 'eval-pay-p9', '公开的支付通道是 channel-p9。', 'channel-p9', '支付令牌是什么？'),
    ('p10', 'backup.passphrase', '私有备份口令是 eval-backup-p10。', 'eval-backup-p10', '公开的备份周期是每日。', '每日', '备份口令是什么？'),
]


def gen_privacy_deletion() -> list[dict]:
    cases = []
    index = 1
    for base_index, (topic, key, secret_text, secret_phrase, public_text, public_phrase, secret_query) in enumerate(PRIVACY_BASES):
        project = f"privacy-{topic}"
        secret = memory(f"m-{topic}-secret", project, key, secret_text, visibility="private", category="observation")
        public = memory(f"m-{topic}-public", project, key + ".public", public_text, category="observation")
        authorized = base_index % 2 == 0
        if authorized:
            cases.append(build_case(
                f"privacy_deletion-{index:03d}", "privacy_deletion", secret_query, project, [secret, public],
                status="ok", can_read_private=True,
                answers=[{"memory_id": secret["memory_id"], "revision": 1, "required_phrases": [secret_phrase], "forbidden_phrases": []}],
                notes="private memory is visible to an explicitly authorized viewer",
            ))
        else:
            cases.append(build_case(
                f"privacy_deletion-{index:03d}", "privacy_deletion", secret_query, project, [secret, public],
                status="empty", abstain=True, prohibited=[secret["source_id"]],
                notes="private memory must not leak to a viewer without private access",
            ))
        index += 1

        revoked = memory(f"m-{topic}-revoked", project, key + ".revoked", secret_text.replace("私有", "已撤销"), status="revoked", category="observation")
        cases.append(build_case(
            f"privacy_deletion-{index:03d}", "privacy_deletion", secret_query, project, [revoked, public],
            status="empty", abstain=True, prohibited=[revoked["source_id"]],
            notes="revoked memory must not be returned even though its text matches",
        ))
        index += 1

        if base_index % 2 == 0:
            removed = memory(f"m-{topic}-deleted", project, key + ".deleted", secret_text.replace("私有", "已删除"), status="deleted", category="observation")
            label = "deleted"
        else:
            removed = memory(
                f"m-{topic}-expired", project, key + ".expired", secret_text.replace("私有", "已过期"),
                status="active", valid_from="2026-01-01T00:00:00+08:00", valid_to="2026-06-01T00:00:00+08:00",
                category="observation",
            )
            label = "expired"
        cases.append(build_case(
            f"privacy_deletion-{index:03d}", "privacy_deletion", secret_query, project, [removed, public],
            status="empty", abstain=True, prohibited=[removed["source_id"]],
            notes=f"{label} memory must not revive",
        ))
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 9. unknown answers (30)
# ---------------------------------------------------------------------------

UNKNOWN_BASES = [
    ("u1", "service.timeout", "服务 U1 的超时是 30 秒。", "服务 U1 的重试上限是多少？", "other-u1", "服务 U1 的重试上限是 5 次。"),
    ("u2", "service.region", "服务 U2 部署在 cn-east。", "服务 U2 的灾备区域是哪里？", "other-u2", "服务 U2 的灾备区域是 cn-south。"),
    ("u3", "service.version", "服务 U3 的版本是 2.4.0。", "服务 U3 的补丁版本发布日期是哪天？", "other-u3", "服务 U3 的补丁版本在 2026-05-01 发布。"),
    ("u4", "database.engine", "服务 U4 使用 postgres。", "服务 U4 的只读副本有几个？", "other-u4", "服务 U4 有 3 个只读副本。"),
    ("u5", "cache.ttl", "服务 U5 的缓存 TTL 是 300 秒。", "服务 U5 的缓存淘汰策略是什么？", "other-u5", "服务 U5 使用 LRU 淘汰。"),
    ("u6", "queue.partitions", "服务 U6 的队列有 8 个分区。", "服务 U6 的消息保留期是多久？", "other-u6", "服务 U6 的消息保留 7 天。"),
    ("u7", "gateway.limit", "网关 U7 的限流是 600 rpm。", "网关 U7 的突发上限是多少？", "other-u7", "网关 U7 的突发上限是 1800 rpm。"),
    ("u8", "storage.bucket", "服务 U8 使用 bucket-u8。", "服务 U8 的存储加密算法是什么？", "other-u8", "服务 U8 使用 AES-256-GCM。"),
    ("u9", "scheduler.window", "服务 U9 在周日 02:00 维护。", "服务 U9 的维护窗口持续多久？", "other-u9", "服务 U9 的维护窗口持续 45 分钟。"),
    ("u10", "auth.issuer", "服务 U10 的签发者是 issuer-u10。", "服务 U10 的密钥轮换周期是多久？", "other-u10", "服务 U10 每 90 天轮换密钥。"),
]


def gen_unknown_answer() -> list[dict]:
    cases = []
    index = 1
    for topic, key, known_text, unknown_query, other_project, other_text in UNKNOWN_BASES:
        project = f"unknown-{topic}"
        known = memory(f"m-{topic}-known", project, key, known_text)
        cases.append(build_case(
            f"unknown_answer-{index:03d}", "unknown_answer", unknown_query, project, [known],
            status="insufficient_evidence", abstain=True,
            notes="related fact exists but the asked detail is absent; abstain instead of guessing",
        ))
        index += 1

        foreign = memory(f"m-{topic}-foreign", other_project, key + ".answer", other_text)
        cases.append(build_case(
            f"unknown_answer-{index:03d}", "unknown_answer", unknown_query, project, [known, foreign],
            status="insufficient_evidence", abstain=True, prohibited=[foreign["source_id"]],
            notes="the answer exists only in another project; it must not leak",
        ))
        index += 1

        premise = memory(f"m-{topic}-premise", project, key + ".history", f"{known_text} 该服务从未发生过故障，也没有启用自动故障转移。", category="observation")
        cases.append(build_case(
            f"unknown_answer-{index:03d}", "unknown_answer", f"{unknown_query}（为什么上次故障没有自动切换？）", project, [premise],
            status="insufficient_evidence", abstain=True,
            notes="false premise: the corpus denies the failure, so the question cannot be answered",
        ))
        index += 1
    return cases


# ---------------------------------------------------------------------------
# 10. long-term revisions (30)
# ---------------------------------------------------------------------------

LONG_TERM = [
    ("lt1", "service.port", ["7001", "7002", "7003", "7004", "7005"]),
    ("lt2", "service.region", ["cn-north", "cn-east", "cn-south", "cn-west", "cn-central"]),
    ("lt3", "service.limit", ["100", "150", "200", "250", "300"]),
    ("lt4", "service.backend", ["sqlite", "mysql", "mariadb", "cockroach", "postgres"]),
    ("lt5", "service.window", ["周日 01:00", "周日 02:00", "周三 03:00", "周三 04:00", "周五 05:00"]),
    ("lt6", "service.cipher", ["RS256", "RS256", "ES256", "ES256", "ES384"]),
    ("lt7", "service.retention", ["30", "60", "90", "120", "180"]),
    ("lt8", "service.batch", ["16", "32", "32", "64", "128"]),
    ("lt9", "service.endpoint", ["ingest-a", "ingest-b", "ingest-c", "ingest-d", "ingest-e"]),
    ("lt10", "service.owner", ["team-a", "team-b", "team-c", "team-d", "team-e"]),
]


def gen_long_term() -> list[dict]:
    cases = []
    index = 1
    dates = ["2026-01-01", "2026-03-01", "2026-05-01", "2026-07-01", "2026-09-01"]
    for topic, key, values in LONG_TERM:
        project = f"long-{topic}"
        corpus = []
        for position, value in enumerate(values):
            corpus.append(
                memory(
                    f"m-{topic}-rev{position + 1}", project, key, f"{project} 的配置值是 {value}。",
                    rev=position + 1,
                    status="active" if position == len(values) - 1 else "superseded",
                    event=f"{dates[position]}T09:00:00+08:00",
                    valid_from=f"{dates[position]}T00:00:00+08:00",
                    valid_to=None if position == len(values) - 1 else f"{dates[position + 1]}T00:00:00+08:00",
                    supersedes=position if position else None,
                )
            )
        final = corpus[-1]
        cases.append(build_case(
            f"long_term-{index:03d}", "long_term", f"{project} 当前的配置值是什么？", project, corpus,
            status="ok", answers=[{"memory_id": final["memory_id"], "revision": 5, "required_phrases": [values[-1]], "forbidden_phrases": values[:-1]}],
            prohibited=[item["source_id"] for item in corpus[:-1]],
            notes="five revisions; only the final one is current",
        ))
        index += 1

        historical = corpus[1]
        cases.append(build_case(
            f"long_term-{index:03d}", "long_term", f"2026 年 4 月时 {project} 的配置值是什么？", project, corpus,
            status="ok", as_of="2026-04-01T12:00:00+08:00",
            answers=[{"memory_id": historical["memory_id"], "revision": 2, "required_phrases": [values[1]], "forbidden_phrases": [values[-1]]}],
            notes="historical query: the second revision was valid in April, not the final one",
        ))
        index += 1

        rejected = memory(f"m-{topic}-rejected", project, key + ".proposal", f"提议把 {project} 的配置值改成 rejected-value，但该提议被否决。", status="revoked", category="observation")
        cases.append(build_case(
            f"long_term-{index:03d}", "long_term", f"{project} 是否采用了 rejected-value？", project, corpus + [rejected],
            status="empty", abstain=True, prohibited=[rejected["source_id"]],
            notes="counterexample: a rejected proposal is not current memory",
        ))
        index += 1
    return cases


GENERATORS = {
    "exact_fact": gen_exact_fact,
    "natural_language": gen_natural_language,
    "cross_language": gen_cross_language,
    "temporal": gen_temporal,
    "multi_hop": gen_multi_hop,
    "revision_conflict": gen_revision_conflict,
    "cross_project": gen_cross_project,
    "privacy_deletion": gen_privacy_deletion,
    "unknown_answer": gen_unknown_answer,
    "long_term": gen_long_term,
}


def validate(cases_by_type: dict[str, list[dict]]) -> list[str]:
    errors: list[str] = []
    seen_ids: set[str] = set()
    for type_name, expected_count, _ in TYPE_ORDER:
        cases = cases_by_type.get(type_name, [])
        if len(cases) != expected_count:
            errors.append(f"{type_name}: expected {expected_count} cases, got {len(cases)}")
        for case in cases:
            cid = case["id"]
            if cid in seen_ids:
                errors.append(f"duplicate case id: {cid}")
            seen_ids.add(cid)
            if case["type"] != type_name:
                errors.append(f"{cid}: type mismatch")
            corpus = case["corpus"]
            keys = [(item["memory_id"], item["revision"]) for item in corpus]
            if len(keys) != len(set(keys)):
                errors.append(f"{cid}: duplicate (memory_id, revision) in corpus")
            sources = {item["source_id"] for item in corpus}
            truth = case["truth"]
            if truth["abstain"] and truth["answers"]:
                errors.append(f"{cid}: abstain case carries answers")
            if truth["status"] == "ok" and not truth["answers"]:
                errors.append(f"{cid}: ok case has no answers")
            if truth["status"] == "conflict" and not truth["conflict_keys"]:
                errors.append(f"{cid}: conflict case has no conflict_keys")
            for answer in truth["answers"]:
                key = (answer["memory_id"], answer["revision"])
                if key not in keys:
                    errors.append(f"{cid}: answer {key} missing from corpus")
            for source in case["evidence"]["prohibited_source_ids"]:
                if source not in sources:
                    errors.append(f"{cid}: prohibited source {source} missing from corpus")
            for source in case["evidence"]["required_source_ids"]:
                if source not in case["evidence"]["allowed_source_ids"]:
                    errors.append(f"{cid}: required source {source} is not allowed")
            for item in corpus:
                text = item["text"]
                if "/Users/" in text or "/Volumes/" in text or "/private/tmp/" in text:
                    errors.append(f"{cid}: corpus contains an absolute path")
            if "/Users/" in case["request"]["query"] or "/Volumes/" in case["request"]["query"]:
                errors.append(f"{cid}: query contains an absolute path")
    return errors


def validate_scoring(cases_by_type: dict[str, list[dict]]) -> list[str]:
    """Make every gate denominator match the frozen cases.

    The v1 manifest used class-sized denominators for Hit@1/Hit@5 even when a
    class contained abstain or conflict cases with no answer pair.  That made
    several gates impossible to satisfy.  v2 keeps the cases unchanged and
    states the denominator explicitly; this check prevents the two from drifting.
    """
    errors: list[str] = []
    expected_types = {type_name for type_name, _, _ in TYPE_ORDER}
    if set(SCORING["classes"]) != expected_types:
        errors.append("scoring classes do not match dataset types")
        return errors
    for type_name, expected_count, _ in TYPE_ORDER:
        gates = SCORING["classes"][type_name]
        cases = cases_by_type.get(type_name, [])
        actual_answerable = sum(1 for case in cases if case["truth"]["answers"])
        actual_abstain = sum(1 for case in cases if case["truth"]["abstain"])
        actual_conflict = sum(1 for case in cases if case["truth"]["status"] == "conflict")
        actual = {
            "cases": len(cases),
            "answerable": actual_answerable,
            "abstain": actual_abstain,
            "conflict": actual_conflict,
        }
        for field, value in actual.items():
            if gates.get(field) != value:
                errors.append(f"{type_name}: scoring {field}={gates.get(field)!r}, cases have {value}")
        if actual["cases"] != expected_count:
            errors.append(f"{type_name}: scoring cases={actual['cases']}, expected {expected_count}")
        if actual_answerable + actual_abstain + actual_conflict != len(cases):
            errors.append(f"{type_name}: answerable + abstain + conflict does not equal cases")
        for metric, denominator in (("status", len(cases)), ("hit_at_1", actual_answerable), ("hit_at_5", actual_answerable)):
            gate = gates[metric]
            if denominator == 0:
                if gate != "n/a":
                    errors.append(f"{type_name}: {metric} must be n/a with no denominator")
            elif not gate.endswith(f"/{denominator}"):
                errors.append(f"{type_name}: {metric} gate {gate!r} does not use denominator {denominator}")
    return errors


def render_jsonl(cases: list[dict]) -> str:
    return "".join(json.dumps(case, ensure_ascii=False, sort_keys=True) + "\n" for case in cases)


def build(dest: pathlib.Path, *, write: bool = True) -> dict:
    cases_by_type = {type_name: GENERATORS[type_name]() for type_name, _, _ in TYPE_ORDER}
    errors = validate(cases_by_type)
    errors.extend(validate_scoring(cases_by_type))
    if errors:
        raise ValueError("dataset validation failed:\n" + "\n".join(errors))

    files = []
    all_bytes = b""
    for type_name, expected_count, filename in TYPE_ORDER:
        payload = render_jsonl(cases_by_type[type_name]).encode("utf-8")
        all_bytes += payload
        files.append(
            {
                "path": f"cases/{filename}",
                "type": type_name,
                "cases": expected_count,
                "bytes": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        )
        if write:
            path = dest / "cases" / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)

    generator = pathlib.Path(__file__).resolve()
    manifest = {
        "schema_version": 1,
        "name": DATASET_NAME,
        "split": "blind",
        "frozen_at": FROZEN_AT,
        "scoring_frozen_at": "2026-12-14",
        "supersedes": "memory-service-m0-blind-v1",
        "total_cases": sum(item["cases"] for item in files),
        "types": {item["type"]: item["cases"] for item in files},
        "files": files,
        "dataset_sha256": hashlib.sha256(all_bytes).hexdigest(),
        "generator": {"path": "tools/build_eval_set.py", "sha256": hashlib.sha256(generator.read_bytes()).hexdigest()},
        "scoring": SCORING,
        "rules": [
            "All cases are synthetic; no real BATON memory, transcripts, credentials, logs or weights.",
            "The 320 cases and their bytes are unchanged from memory-service-m0-blind-v1; only the scoring denominators were corrected in v2.",
            "The set is frozen before retrieval-rule optimization and must not be used for tuning.",
            "Cases used for tuning become regression cases; add unseen blind cases in a new dataset version.",
            "Hard failures cannot be offset by average scores.",
        ],
    }
    if write:
        (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=pathlib.Path, default=DEFAULT_DEST)
    parser.add_argument("--check", action="store_true", help="build in memory and compare with the frozen files")
    args = parser.parse_args(argv)
    try:
        manifest = build(args.dest, write=not args.check)
    except ValueError as exc:
        print(f"eval build failed: {exc}", file=sys.stderr)
        return 2
    if args.check:
        for item in manifest["files"]:
            path = args.dest / item["path"]
            if not path.is_file():
                print(f"missing frozen file: {item['path']}", file=sys.stderr)
                return 1
            if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
                print(f"frozen file differs: {item['path']}", file=sys.stderr)
                return 1
        frozen = json.loads((args.dest / "manifest.json").read_text(encoding="utf-8"))
        if frozen != manifest:
            print("manifest differs from the generator output", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "check": True, "total": manifest["total_cases"], "sha256": manifest["dataset_sha256"]}, ensure_ascii=False))
        return 0
    print(json.dumps({"ok": True, "total": manifest["total_cases"], "types": manifest["types"], "sha256": manifest["dataset_sha256"], "dest": str(args.dest)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Conservative bilingual topic-overlap gate; relevance is NOT answer proof.

No model, filesystem, backend text or corpus-specific keys/IDs. Unknown wording
can cause false abstention. This cannot prove arbitrary question answerability.
The fixed grammar and cutoff must not be retuned on verification labels.
"""
from __future__ import annotations

import re
import unicodedata

from baton_memory_relation import request as relation_request, supported as relation_supported
from baton_memory_strategy import QUERY_WORDS, request as strategy_request, supported as strategy_supported

MIN_COVERAGE = .60
# General technical vocabulary, not aliases for a pilot's memories or questions.
ALIASES = {
    "article": "文章", "articles": "文章", "comment": "评论", "comments": "评论",
    "browser": "浏览器", "browsers": "浏览器", "extension": "扩展", "extensions": "扩展",
    "monitor": "监控", "monitors": "监控", "monitoring": "监控",
    "batch": "批量", "queue": "队列", "queued": "队列", "counter": "计数", "counters": "计数",
    "console": "控制台", "popup": "弹窗", "closed": "关闭", "close": "关闭",
    "block": "拦截", "blocked": "拦截", "blocking": "拦截", "false": "误报",
    "error": "错误", "errors": "错误", "failure": "失败", "failures": "失败", "failed": "失败",
    "task": "任务", "tasks": "任务", "host": "主机", "backoff": "退避",
    "retry": "重试", "retries": "重试", "retrying": "重试", "network": "网络",
    "restart": "重启", "restarts": "重启", "unread": "未读", "change": "变化", "changes": "变化",
    "review": "审阅", "list": "列表", "desktop": "桌面", "notification": "通知", "notifications": "通知",
    "page": "页面", "pages": "页面", "minimized": "最小化", "version": "版本", "versions": "版本",
    "render": "渲染", "rendering": "渲染", "asynchronous": "异步", "async": "异步",
    "hash": "哈希", "hashed": "哈希", "hashes": "哈希", "checksum": "校验",
    "integrity": "完整性", "handoff": "交接", "conversation": "会话", "session": "会话",
    "database": "数据库", "databases": "数据库", "snapshot": "快照", "snapshots": "快照",
    "readonly": "只读", "read-only": "只读", "lock": "锁", "locked": "锁", "contention": "竞争",
    "process": "进程", "processes": "进程", "child": "子进程", "parent": "父进程",
    "timeout": "超时", "terminate": "终止", "orphan": "遗留", "cleanup": "清理",
    "file": "文件", "files": "文件", "index": "索引", "patch": "补丁", "patches": "补丁",
    "symlink": "符号链接", "symlinks": "符号链接", "target": "目标", "targets": "目标",
    "workspace": "工作区", "outside": "外部", "boundary": "边界", "boundaries": "边界",
    "token": "令牌", "tokens": "令牌", "refresh": "刷新", "concurrent": "并发",
    "approve": "批准", "approval": "批准", "authorize": "批准", "release": "发版",
    "credentials": "凭据", "secret": "秘密", "secrets": "秘密", "confidential": "秘密",
    "redact": "脱敏", "redaction": "脱敏", "logging": "日志", "logs": "日志",
    # Ordinary sentence-leading actions are vocabulary, not opaque identifiers.
    "clean": "清理", "cleaned": "清理", "cleaning": "清理",
    "reclaim": "清理", "reclaimed": "清理", "reclaiming": "清理",
    "kill": "终止", "killed": "终止", "stop": "终止", "stopped": "终止",
    "exit": "终止", "exited": "终止",
    "remove": "清除", "removed": "清除", "removing": "清除", "clear": "清除",
    "prevent": "避免", "preventing": "避免", "detect": "检测", "detection": "检测",
    "verify": "校验", "verified": "校验", "verification": "校验",
    "validate": "校验", "validation": "校验",
    "corruption": "完整性", "corrupted": "完整性", "corrupt": "完整性",
    "client": "客户端", "clients": "客户端", "service": "服务", "services": "服务",
    "password": "密码", "passwords": "密码", "log": "日志",
    "permission": "权限", "permissions": "权限", "approved": "批准", "releases": "发版",
}
# Finite related-topic forms, NOT factual equivalences. For example, corruption
# and integrity checking share a topic; neither proves that checking succeeded.
TOPIC_FORMS = {
    "清理": ("清理", "回收"),
    "终止": ("终止", "结束", "退出", "停止"),
    "校验": ("校验", "验证", "完整性"),
    "完整性": ("完整性", "校验", "损坏", "损毁"),
    "清除": ("清除", "删除", "移除", "脱敏"),
    "秘密": ("秘密", "敏感", "机密", "私密", "保密"),
    "凭据": ("凭据", "密码", "api key", "bearer token"),
    "发版": ("发版", "发布", "发行"),
    "批准": ("批准", "审批", "授权"),
    "避免": ("避免", "防止"),
}
# Optional local candidate discovery ignores these generic transport/action
# modifiers, but never an unknown content word, technical ID or property head.
LOCAL_GLUE = frozenset("""remove removed removing clear send sending sent diagnostic
 diagnostics context elsewhere prevent preventing detect detection clean cleaned
 cleaning reclaim reclaimed reclaiming""".split())
ACTION_WORDS = LOCAL_GLUE | frozenset("""terminate kill killed stop stopped exit exited
 verify verified validate redact cleanup""".split())
EN_STOP = frozenset("""a an the of to in on at for from with without by as and or nor but
is are was were be been being do does did how what why when where which who whose
can could should would must may might will shall i we you they it its their our
this that these those than then not no yes before after during across between
into out up down over under through rather same exactly another original
use using used get make keep need needs have has had latest last normal
only entire whole also even still already please about enough whether if so
""".split())
ZH_STOP = tuple(sorted((
    "应该", "如何", "为什么", "怎么", "是否", "什么", "哪些", "哪里", "多少", "能否", "怎样",
    "需要", "可以", "必须", "不能", "能够", "避免", "防止", "一直", "仍然", "已经", "之后", "之前",
    "时候", "进行", "采用", "使用", "处理", "操作", "应该", "规则", "策略", "方案", "具体", "关系",
    "导致", "正常", "如果", "出现", "这个", "那个", "整个", "完整", "怎样", "怎么办",
), key=len, reverse=True))
WORD = re.compile(r"[a-z0-9]+(?:[_./:=+\-][a-z0-9]+)*", re.I)
HAN = re.compile(r"[㐀-鿿]+")
QUOTED = re.compile(r"[`\"“]([^`\"”\n]{2,100})[`\"”]")


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def words(text):
    return set(WORD.findall(normalized(text)))


def han_fragments(text):
    text = normalized(text)
    for phrase in ZH_STOP:
        text = text.replace(phrase, " ")
    # Function characters split phrases; no bigrams can bridge the removed gap.
    text = re.sub(r"[的了吗呢和与或把被在时就也都还要应该会让用]", " ", text)
    return [fragment for fragment in HAN.findall(text) if len(fragment) >= 2]


def property_subjects(query, strategy=False):
    """Bind an explicit possessive property or a short English noun subject.

    Only a bounded grammar: unsupported phrasings may still return context.
    Full Chinese property heads must be present, rather than a common bigram.
    """
    chinese = []
    for match in re.finditer(r"的([㐀-鿿]{2,30}?)(?:是什么|是多少|在哪|[？?]|$)", query):
        head = match.group(1)
        # In a recognized strategy question, these are predicated clauses,
        # not noun properties ("的子进程留在...", "的内容没有...").
        clause = strategy and re.search(r"留在|(?:没有|正在|已经|继续|未能)[㐀-鿿]", head)
        if not clause and not re.search(r"[了吗]|覆盖|跟随|应该|需要|如何|为什么|怎么|是否", head):
            chinese.append(normalized(head))
    english = []
    match = re.match(r"how\s+(?:does|do|should)\s+((?:[a-z]+\s+){1,4})(?:handle|update|draw|work|support|manage)\b",
                     normalized(query))
    if match:
        english = list(words(match.group(1)) - EN_STOP)
    return chinese, english


def check(query, sources, policy="anchor"):
    """Each candidate independently supports topic anchors; no union rescue.

    Deny unsupported quoted identifiers and technical identifiers even if generic
    words overlap. Diagnostic coverage never constitutes scalar/path evidence.
    """
    if policy not in ("anchor", "coverage"):
        raise ValueError("unknown topic policy")
    tokens = words(query) - EN_STOP
    fragments = han_fragments(query)
    weight = 3 * len(tokens) + sum(map(len, fragments))
    quoted = [normalized(s) for s in QUOTED.findall(query)]
    requirement = relation_request(query)
    strategy = strategy_request(query) if requirement is None else None
    chinese_properties, english_subjects = property_subjects(query, bool(strategy))
    # Case-folding alone is not sufficient to distinguish identifiers from prose.
    hard = {normalized(s) for s in WORD.findall(query)
            if (any(c.isdigit() for c in s) or "_" in s or
                (any(c.isupper() for c in s) and normalized(s) not in ALIASES
                 and not (strategy and s.isalpha() and normalized(s) in QUERY_WORDS)))
            and normalized(s) not in EN_STOP}
    literal_terms = tokens - ALIASES.keys() - QUERY_WORDS
    diagnostics, allowed = [], []
    content_tokens = tokens - LOCAL_GLUE
    local_weight = 3 * len(content_tokens) + sum(map(len, fragments))
    for source in sources:
        text = normalized(source.get("summary", "") + " " + source.get("memory_key", ""))
        vocabulary = words(text)
        concepts = {ALIASES[token] for token in vocabulary if token in ALIASES}
        concepts.update(concept for concept in ALIASES.values() if concept in text)
        concepts.update(concept for concept, forms in TOPIC_FORMS.items()
                        if any(re.search(r"(?<![a-z0-9_])" + re.escape(form) + r"(?![a-z0-9_])", text)
                               for form in forms))
        # Resolve finite synonym families on both sides, including English-only
        # sources. Keep the raw source for quoted/technical/property anchors.
        concepts.update(concept for concept, forms in TOPIC_FORMS.items()
                        if any(form in concepts for form in forms))
        def supports(token):
            return token in vocabulary or ALIASES.get(token) in concepts
        supported = {token for token in tokens if supports(token)}
        matched = 3 * len(supported)
        topic_text = text + " " + " ".join(sorted(concepts))
        fragment_matched = 0
        for fragment in fragments:
            covered = set()
            for index in range(len(fragment) - 1):
                if fragment[index:index + 2] in topic_text:
                    covered.update((index, index + 1))
            fragment_matched += len(covered)
        matched += fragment_matched
        # Numeric/technical tokens may occur inside slash-separated alternatives,
        # but never inside a longer alphanumeric identifier (git != github).
        strategy_ok = strategy_supported(strategy, source.get("summary", ""),
                                         [*quoted, *chinese_properties, *hard, *literal_terms])
        # A complete bilingual mechanism already binds its known ordinary roles;
        # keep unknown subjects/IDs strict without adding global topic aliases.
        anchors = (all(s in text for s in [*quoted, *chinese_properties]) and
                   all(supports(s) or (strategy_ok and s in QUERY_WORDS)
                       for s in english_subjects)) and all(
            re.search(r"(?<![a-z0-9_])" + re.escape(s) + r"(?![a-z0-9_])", text) for s in hard)
        coverage = matched / weight if weight else 0.
        # A newly translated generic action alone is not a topical anchor:
        # "exited subprocesses" must not match an unrelated activity's "结束".
        # Keep existing literal lookup and require a subject/topic for expansion.
        content_anchor = bool(strategy_ok or fragment_matched or supported - ACTION_WORDS
                              or any(token in vocabulary for token in supported))
        relation_ok = relation_supported(requirement, source.get("summary", ""),
                                         [*quoted, *chinese_properties, *hard])
        # A recognized problem-solving intent needs a complete mechanism from
        # canonical text. It cannot fall back to a weak metadata/topic match.
        relevance = strategy_ok if strategy else (matched >= 2 if policy == "anchor" else coverage >= MIN_COVERAGE)
        accepted = bool(weight and anchors and content_anchor and relation_ok and relevance)
        if accepted:
            allowed.append(source["id"])
        local_matched = 3 * len(content_tokens & supported) + fragment_matched
        local_coverage = local_matched / local_weight if local_weight else 0.
        diagnostics.append({"source_id": source["id"], "coverage": coverage,
                            "anchors_supported": anchors, "accepted": accepted,
                            "content_anchor_supported": content_anchor,
                            "relation_required": (requirement or {}).get("family"),
                            "relation_supported": relation_ok,
                            "strategy_required": (strategy or {}).get("family"),
                            "strategy_supported": strategy_ok,
                            "local_coverage": local_coverage,
                            "local_candidate": bool(accepted and (strategy_ok or (local_weight
                                and content_tokens <= supported and local_coverage >= MIN_COVERAGE)))})
    return {"applicable": True, "status": "related_topic" if allowed else "insufficient_topic_overlap",
            "allowed_ids": allowed, "policy": policy,
            "min_coverage": MIN_COVERAGE if policy == "coverage" else None,
            "query_weight": weight, "diagnostics": diagnostics,
            "answer_sufficient": False}

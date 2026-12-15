"""Finite explicit-detail relation gate; never general answer proof.

Only authored record lookups in bounded technical families are recognized.
Requires one affirmative statement, not keywords, metadata or a source union.
No model, IO, expression evaluation, paths opened, or corpus keys/IDs.
"""
from __future__ import annotations

import re
import unicodedata


LOOKUP = re.compile(r"\bwhich\s+(?:(?:single|event)\s+)?(?:note|record|event)\b|哪(?:一)?(?:条|个).{0,12}(?:记录|事件|笔记)", re.I)
FORMS = {
    "pipe": r"\bpipes?\b|管道",
    "descriptor": r"\bdescriptors?\b|描述符",
    "stdout": r"\bstdout\b|标准输出",
    "eof": r"\beof\b|文件结束|文件尾",
    "inherit": r"\binherit(?:ed|s|ing)?\b|继承",
    "close": r"\bclos(?:e|es|ed|ing)\b|关闭",
    "idempotency": r"\bidempoten(?:cy|t)\b|幂等",
    "post": r"\bpost\b",
    "duplicate": r"\bduplicat(?:e|ed|es|ion)\b|重复|两次",
    "order": r"\borders?\b|订单",
    "approval": r"\bapprov(?:al|als|e|ed|es|er)\b|\bauthoriz(?:e|ed|es|ation)\b|批准|审批|授权",
    "production": r"\bproduction\b|生产",
    "child": r"\bchild(?:ren)?\b|\bchild[_-][a-z0-9_]+\b|\bsubprocess(?:es)?\b|子进程",
    "force_kill": r"\bforce[ -]?kill(?:ed|s|ing)?\b|\bforc(?:ed|ibly)\b.{0,24}\bkill|\bsigkill\b|强制.{0,8}(?:杀|终止)",
    "collect": r"\bcollect(?:ed|s|ing)?\b|\breap(?:ed|s|ing)?\b|\bwaitpid\b|收集|回收",
    "exit_status": r"\bexit\s+(?:status|code)\b|退出状态|退出码",
    "digest": r"\bsha[ -]?\d+\b|\bdigests?\b|\bchecksums?\b|摘要|哈希|校验和",
    "compare": r"\bcompar(?:e|ed|es|ing|ison)\b|比对|核对|比较",
    "sender": r"\bsender\b|发送方",
    "recipient": r"\brecipient\b|接收方",
    "key": r"\b(?:api\s+)?key\b|密钥",
    "leaked": r"\bleak(?:ed|ing)?\b|泄露|泄漏",
    "logs": r"\blogs?\b|日志",
    "remove": r"\bremov(?:e|ed|es|ing)\b|\bclear(?:ed|s|ing)?\b|清除|删除|移除",
    "revoke": r"\brevok(?:e|ed|es|ing)\b|撤销|吊销",
    "rotate": r"\brotat(?:e|ed|es|ing|ion)\b|轮换|轮转",
}
PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in FORMS.items()}
BOUNDARY = re.compile(r"[。；;!?！？\n]|\.(?=\s|$)|\bbut\b(?!\s+also\b)|然而|但是|(?<!不)但", re.I)
NONFACTUAL = re.compile(r"\b(?:not|never|without|recommend(?:ed)?|suggest(?:ed)?|should|must|shall|plan(?:ned)?|will|may|might|could|would|if|unless|example)\b|\bno\b(?!\s+(?:errors?|failures?|issues?|exceptions?)\b)|未(?:涉及|包含|记录|收集|比对|批准)|没有|不曾|尚未|建议|计划|应当|应该|需要|必须|打算|示例|例如|如果|假设", re.I)
GRAMMAR = re.compile(r"\b(?:the|a|an|its|their|that|was|were|is|are|has|have|had|and|then|by|to|so|from)\b|将|把|被|已|了|从|并|又|且|由|向|对|在", re.I)
IDENTITY = re.compile(r"\b(?:approved|authorized)\b.{0,50}?\bby\s+([a-z][a-z0-9_-]*)\b|\bapprover\s*(?:is|was|=|:)\s*([a-z][a-z0-9_-]*)\b|(?:审批人|批准人)\s*(?:为|是|[:：=])\s*([\w-]+)", re.I)
CHILD_ID = re.compile(r"\b(?:child|pid)[_-][a-z0-9_]+\b|\bpid\s*[:=#]?\s*\d+\b", re.I)
FILE_ID = re.compile(r"(?<![a-z0-9_])([a-z0-9][a-z0-9_./-]*\.(?:csv|json|zip|tar|gz|txt|parquet|bin))\b", re.I)
KEY_ID = re.compile(r"\b([a-z][a-z0-9_-]*)\s+(?:api\s+)?key\b", re.I)
KEY_QUALIFIERS = frozenset("the a an api leaked affected same original this that its shared secret confidential".split())
DIFFERENT = re.compile(r"\b(?:different|separate|another)\b|另一|不同|单独", re.I)
NAMED_CHILD = re.compile(r"\bchild\s+(?:named\s+)?([a-z][a-z0-9_-]*)\b", re.I)
KEY_TRAILING = re.compile(r"\b(?:api\s+)?key\s+([a-z][a-z0-9_-]*)\b", re.I)
ENTITY_GLUE = frozenset("was were is are has had have and then with after before process processes for that the same its exit status but in of as to from which it".split())
SERVICE_ID = re.compile(r"\b([a-z][a-z0-9_-]*)\s+(?:service|release)\b", re.I)
SERVICE_GLUE = frozenset("the a an of this that approved authorized approve release production version service".split())
VERSION_ID = re.compile(r"\b\d+(?:\.\d+)+\b")
UNNAMED_IDENTITY = frozenset("the a an unknown none required pending not release owner reviewer approver person operator policy automation tests".split())
KEYWORD_LIST = re.compile(r"\b(?:keywords?|tags?)\s*[:：]|关键词|术语列表|标签列表", re.I)
RELATION_LINK = re.compile(r"\b(?:and|then|followed\s+by|but\s+also)\b|并|且|又|随后|接着|与|和", re.I)


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def concepts(text):
    return {name for name, pattern in PATTERNS.items() if pattern.search(text)}


def request(query):
    """Only bounded explicit fact/detail lookups; ordinary topic queries stay out."""
    text = normalized(query)
    identity_lookup = bool(re.search(r"\bnames?\s+(?:the\s+)?approver\b|\bwho\s+(?:approved|authorized)\b|审批人.{0,10}(?:姓名|是谁)|谁.{0,12}批准了", text))
    if not LOOKUP.search(text) and not identity_lookup:
        return None
    present = concepts(text)
    family = None
    required = set()
    if present & {"pipe", "descriptor"} and present & {"stdout", "eof"}:
        family = "pipe_detail"
        required = present & {"pipe", "descriptor", "stdout", "eof", "inherit", "close"}
    elif "idempotency" in present:
        family = "idempotency_detail"
        required = present & {"idempotency", "post", "duplicate", "order"}
    elif identity_lookup and "approval" in present:
        family = "approval_identity"
        required = present & {"approval", "production"}
    elif {"force_kill", "exit_status", "collect"} <= present:
        family = "child_lifecycle"
        required = present & {"force_kill", "exit_status", "collect", "child"}
    elif {"digest", "compare"} <= present:
        family = "digest_comparison"
        required = present & {"digest", "compare", "sender", "recipient"}
    elif "key" in present and len(present & {"remove", "revoke", "rotate"}) >= 2:
        family = "key_lifecycle"
        required = present & {"key", "leaked", "logs", "remove", "revoke", "rotate"}
    if family is None:
        return None
    scope_terms = []
    if family == "approval_identity":
        scope_terms = sorted(set(SERVICE_ID.findall(text)) - SERVICE_GLUE)
        scope_terms.extend(VERSION_ID.findall(text))
    return {"family": family, "required": sorted(required), "scope_terms": scope_terms}


def statements(text):
    text = re.sub(r"\be\.g\.", "example", normalized(text))
    # A leading multiline example header governs this whole short record.
    if re.match(r"\s*(?:example|示例|例如)\s*[:：]", text):
        return
    for part in BOUNDARY.split(text):
        # Paired not-only/but-also asserts, rather than denies, both actions.
        part = re.sub(r"\bnot\s+only\b|不但", "", part)
        if (part.strip() and not NONFACTUAL.search(part) and not KEYWORD_LIST.search(part)
                and GRAMMAR.search(part)):
            yield part


def anchored(term, statement):
    if term.isascii():
        return bool(re.search(r"(?<![a-z0-9_])" + re.escape(term) + r"(?![a-z0-9_])", statement))
    return term in statement


def supported(requirement, text, anchors=()):
    """One affirmative statement must cover every requested recognized relation.

    Unknown cross-sentence coreference is deliberately unsupported. Explicit
    same-object relationships reject multiple child IDs, files or key identities.
    Identifiers/paths are compared as text only; metadata keys cannot supply them.
    """
    if requirement is None:
        return True
    family = requirement["family"]
    for statement in statements(text):
        if not set(requirement["required"]) <= concepts(statement):
            continue
        if not all(anchored(normalized(s), statement) for s in (*anchors, *requirement["scope_terms"])):
            continue
        if family == "approval_identity":
            identities = [v for match in IDENTITY.findall(statement) for v in match if v]
            if not identities or any(v in UNNAMED_IDENTITY for v in identities):
                continue
            if (len(set(SERVICE_ID.findall(statement)) - SERVICE_GLUE) > 1
                    or len(set(VERSION_ID.findall(statement))) > 1):
                continue
        if family in {"child_lifecycle", "digest_comparison", "key_lifecycle"}:
            if not RELATION_LINK.search(statement):
                continue
            if DIFFERENT.search(statement):
                continue
            child_ids = set(CHILD_ID.findall(statement)) | (set(NAMED_CHILD.findall(statement)) - ENTITY_GLUE)
            if family == "child_lifecycle" and len(child_ids) > 1:
                continue
            if family == "digest_comparison" and len(set(FILE_ID.findall(statement))) > 1:
                continue
            key_ids = ((set(KEY_ID.findall(statement)) - KEY_QUALIFIERS)
                       | (set(KEY_TRAILING.findall(statement)) - KEY_QUALIFIERS - ENTITY_GLUE))
            if family == "key_lifecycle" and len(key_ids) > 1:
                continue
        return True
    return False

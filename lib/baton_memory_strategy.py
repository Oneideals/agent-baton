"""Finite, clause-bound strategy context; never completed-event or answer proof.

One canonical statement must contain a complete method. Context headers may
qualify a method, but another predicate, actor or object cannot donate support.
Unknown wording remains conservatively unsupported. No IO or model dependency.
"""
from __future__ import annotations

import re
import unicodedata

from baton_memory_relation import CHILD_ID, ENTITY_GLUE, FILE_ID, NAMED_CHILD

PATTERNS = {
    "launcher": r"\blauncher\b|启动器",
    "shutdown": r"\bshutdown\b|\bshuts?\s+down\b|退出|关闭|停止",
    "child": r"\bchild(?:ren)?\b|\bchild[_-][a-z0-9_]+\b|\bsubprocess(?:es)?\b|子进程",
    "terminate": r"\bterminat(?:e|es|ed|ion)\b|\bkills?\b|终止|结束|停止",
    "wait_exit": r"\bwait(?:s|ed)?\b.{0,100}\bexit\b|\b(?:waitpid|reap(?:s|ed)?)\b|等待.{0,30}退出|收集.{0,20}退出状态|回收.{0,20}子进程",
    "export": r"\bexport(?:ed|s|ing)?\b|导出",
    "data": r"\b(?:dataset|data\s+set|data|records?|rows?)\b|数据|记录|行数",
    "handoff": r"\bhandoff\b|\bhand(?:ing)?\b.{0,50}\bto\b|交接|交付",
    "check": r"\bcheck(?:s|ed|ing)?\b|\bcompar(?:e|es|ed|ing)\b|\b(?:verif(?:y|ies|ied)|validat(?:e|es|ed))\b|核对|校验|验证|比对|确认|核查",
    "count": r"\b(?:record|row)\s+counts?\b|记录数|行数",
    "schema": r"\bschema\b|字段类型|列类型|数据类型",
    "artifact": r"\b(?:file|files|archive|archives|bundle|bundles)\b|文件|附件|归档|交接包",
    "integrity": r"\b(?:digest|digests|checksum|checksums|integrity|sha-256)\b|完整性|损坏|摘要|哈希|校验和",
    "recipient": r"\b(?:recipient|receiver)\b|接收方|接收端",
    "compare": r"\bcompar(?:e|es|ed|ing)\b|比对|核对|比较",
    "retry": r"\bretr(?:y|ies|ied|ying)\b|\bresend(?:s)?\b|重试|再次提交|再次请求|再次尝试|下一次尝试|下一次请求",
    "payment": r"\b(?:payment|payments|charge|charges)\b|扣款|支付|付款",
    "duplicate": r"\bduplicate\b|\bsecond\s+charge\b|执行两次|重复扣款|重复支付",
    "idempotency": r"\bidempotency\s+key\b|幂等键|幂等标识",
    "reuse": r"\breus(?:e|es|ed|ing)\b|复用|重用",
    "rate_limit": r"\brate[ -]limit(?:ing|ed|s)?\b|\bhttp\s+429\b|限流|限速",
    "delay": r"\b(?:wait|waits|waiting|delay|delays)\b|等待|延迟",
    "retry_after": r"\bretry-after\b",
}
PATTERNS = {key: re.compile(pattern, re.I) for key, pattern in PATTERNS.items()}
QUERY_WORDS = frozenset("""launcher shutdown shuts child children subprocess subprocesses processes
termination signal group waits exit background running parent stops leaving remain
check checked checking export exported exporting dataset data set records rows count
counts handing hand engineer next archive archives file files sender recipient receiver
digest digests checksum checksums compares compare integrity transferred transfer
payment payments charge charges duplicate idempotency reuse key resends timeout
respond tells us wait waiting rate limiting limited server retries retry after header
headers honor honors respect respects instructed instruction schedule scheduling
handle avoid prevent preserve verify verifies validate ensure confirm them gracefully completed
shutdowns stop terminate kill collect cleanup before""".split())
STRATEGY = re.compile(r"^(?:how\b|what\s+should\b)|如何|怎样|怎么|怎么办", re.I)
LOOKUP = re.compile(r"\bwhich\b.{0,40}\b(?:note|record|event)\b|哪.{0,10}(?:记录|事件|笔记)", re.I)
NEGATIVE_ACTION = (r"(?:复用|重用|执行|实施|部署|实现|终止|结束|停止|收集|回收|比对|核对|"
                   r"遵守|遵循|等待|使用|采用|校验|验证)")
NONFACT = re.compile(
    r"\b(?:no|not|never|without|plan|planned|plans|planning|if|unless|example|examples|"
    r"ignoring|ignore|cannot|can't|don't|doesn't|didn't|won't|isn't|aren't|wasn't|will)\b|"
    r"没有|尚未|未能|不曾|未(?:曾|再|实际|真正|被)?" + NEGATIVE_ACTION +
    r"|不(?:再|应|应该|会|能|曾|实际|真正)?" + NEGATIVE_ACTION +
    r"|计划|打算|准备|假设|假如|如果|例如|示例|举例|忽略", re.I)
KEYWORDS = re.compile(r"\b(?:keywords?|tags?)\b|关键词|术语列表|标签列表", re.I)
GRAMMAR = re.compile(r"\b(?:the|a|an|its|we|our|sends?|reus(?:e|es)|waits?|computes?|compares?)\b|"
                     r"在|将|按|并|后|前|收到|采用|使用|复用|核对|比对", re.I)
DIFFERENT = re.compile(r"\b(?:different|separate|another|other)\b|另一|不同|别的|其他", re.I)
ACTOR_ID = re.compile(r"\b(client|worker|service|launcher)[_-][a-z0-9_-]+\b", re.I)
OTHER_PREDICATE = re.compile(r"\b(?:logs?|records?|lists?|reads?|inspects?|checks?|verifies|"
                             r"validates?|reuses?|honors?|respects?|follows?|terminates?|"
                             r"sends?|computes?|compares?|waits?)\b|"
                             r"记录|注明|读取|检查|核对|比对|复用|终止|结束|等待|安排|按", re.I)
CLAUSE = re.compile(r"[，,]|\b(?:while|whereas|however)\b|"
                   r"\s+and\s+(?!\s*(?:then\s+)?(?:wait(?:s|ed)?|compar(?:e|es|ed|ing))\b)|"
                   r"\s+but\s+also\s+|\s+but\s+|然而|但是|(?<!不)但|同时", re.I)
CHILD_NOUN = r"(?:child(?:ren)?|subprocess(?:es)?|child[_-][a-z0-9_]+)\b"
DETERMINER = r"(?:(?:the|a|an|its|our|their|same|one|own)\s+){0,3}"
STOP_CHILD = re.compile(
    r"\b(?:sends?|sent)\s+(?:a\s+|the\s+)?termination\s+signal\s+to\s+" + DETERMINER + CHILD_NOUN +
    r"|\b(?:terminat(?:e|es|ed)|kills?|killed)\s+" + DETERMINER + CHILD_NOUN +
    r"|(?:终止|结束|停止)(?:其|它的|自己的|同一组|同一个|一个)?子进程", re.I)
WAIT_CHILD = re.compile(
    r"\bwait(?:s|ed)?\s+(?:for\s+)?" + DETERMINER +
    r"(?:" + CHILD_NOUN + r"(?:\s+(?:process(?:es)?|group|[a-z][a-z0-9_-]*))?|them)\s+(?:to\s+)?exit\b|"
    r"\b(?:reaps?|waitpid)\b|等待(?:其|它的|同一组|同一个|一个)?子进程退出|收集(?:子进程的?)?退出状态|回收(?:其)?子进程", re.I)
KEY_OBJECT = r"(?:(?:the|an?|same|original|existing|previous|payment)\s+){0,4}idempotency\s+key\b"
REUSE_KEY = re.compile(
    r"\bpayments?\s+retr(?:y|ies)\s+(?:(?:should|must)\s+)?reus(?:e|es|ed|ing)\s+" + KEY_OBJECT +
    r"|(?:支付|扣款|付款)重试(?:时|后)?(?:应当|应该|应)?(?:复用|重用)\s*"
    r"(?:(?:原|原有|同一个|同一|原来的|已有|之前的)\s*)?幂等(?:键|标识)", re.I)
EXPORT_OBJECT = r"(?:(?:record|row)\s+counts?|schema|digests?|checksums?)\b"
VALIDATE_EXPORT = re.compile(
    r"\b(?:check(?:s|ed|ing)?|compar(?:e|es|ed|ing)|verif(?:y|ies|ied)|validat(?:e|es|ed))\s+"
    r"(?:(?:the|a|an|actual|expected|exported|data|dataset|both|their)\s+){0,5}" + EXPORT_OBJECT +
    r"|\b(?:record|row)\s+counts?\s+(?:are\s+|were\s+)?(?:checked|verified|compared)\b|"
    r"(?:核对|比对|校验|验证|核查)(?:实际|预期|导出数据的?|数据集的?|的)*"
    r"(?:记录数|行数|字段类型|列类型|校验和|哈希|摘要)|"
    r"(?:记录数|行数|字段类型|列类型|校验和|哈希|摘要)"
    r"(?:(?:与|和)(?:实际|预期)?(?:记录数|行数|字段类型|列类型|校验和|哈希|摘要))?"
    r"(?:进行)?(?:核对|比对|校验|验证|核查)", re.I)
COMPARE_DIGEST = re.compile(
    r"\bcompar(?:e|es|ed|ing)\s+(?:(?:(?:the|this|that|both|their|archive)\s+)*"
    r"(?:sha-256\s+)?(?:digests?|checksums?)\b|sha-256\b)|"
    r"\b(?:computes?|calculates?)\s+(?:the\s+)?(?:sha-256\s+)?(?:digest|checksum)\s+"
    r"of\s+(?:the\s+)?(?:downloaded\s+)?(?:archive|file|bundle)\s+and\s+compares?\s+it\b|"
    r"(?:摘要|哈希|校验和)(?:并|后)(?:进行)?(?:比对|核对|比较)|"
    r"(?:比对|核对|比较)(?:其|文件的?|下载文件的?)?(?:摘要|哈希|校验和)", re.I)
FOLLOW_DELAY = re.compile(
    r"\b(?:honor|honors|respect|respects|follow|follows)\s+(?:the\s+)?retry-after\b|"
    r"\b(?:uses?|used)\s+(?:the\s+)?retry-after\b.{0,30}\b(?:wait|delay|schedule|retry)\b|"
    r"\b(?:waits?|delays?|schedules?)\s+(?:according\s+to|as\s+specified\s+by)\s+(?:the\s+)?retry-after\b|"
    r"(?:按|遵循|遵守)\s*retry-after\s*(?:指定的)?(?:等待时间|时间|指令|头)?(?:来)?(?:安排|等待|延迟|重试)", re.I)


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold().translate(str.maketrans({"’": "'", "‘": "'"}))


def concepts(text):
    return {key for key, pattern in PATTERNS.items() if pattern.search(text)}


def request(query):
    text = normalized(query).strip()
    if not STRATEGY.search(text) or LOOKUP.search(text):
        return None
    atoms = concepts(text)
    if {"launcher", "shutdown", "child"} <= atoms:
        return {"family": "launcher_shutdown", "required": {"launcher", "shutdown", "child", "terminate", "wait_exit"}}
    if {"export", "data", "handoff", "check"} <= atoms:
        return {"family": "export_validation", "required": {"export", "data", "handoff", "check"}}
    if {"artifact", "handoff", "integrity"} <= atoms:
        required = {"artifact", "integrity", "compare"}
        if "recipient" in atoms:
            required.add("recipient")
        return {"family": "transfer_integrity", "required": required}
    if {"retry", "payment", "duplicate"} <= atoms:
        return {"family": "payment_retry", "required": {"retry", "payment", "idempotency", "reuse"}}
    if {"retry", "rate_limit", "delay"} <= atoms:
        return {"family": "rate_limit_delay", "required": {"rate_limit", "retry_after", "delay"}}
    return None


def _chosen_statement(sentence):
    # Remove only an unwanted alternative, retaining its subsequent disclaimer.
    parts = re.split(r"\b(?:rather\s+than|instead\s+of)\b|而不是", sentence, maxsplit=1)
    if len(parts) == 2:
        tail = re.split(r"[，,]|\b(?:but|however|yet|although|though|despite)\b|但是|然而|(?<!不)但", parts[1], maxsplit=1)
        sentence = parts[0] + (" " + tail[1] if len(tail) == 2 else "")
    if re.search(r"\bnot\s+only\b.*\bbut\s+also\b", sentence):
        sentence = re.sub(r"\bnot\s+only\b", "", sentence)
    # These finite result phrases do not deny the method. Do not strip a bare
    # no/without or other negatives: "without reusing" must still be rejected.
    sentence = re.sub(r"\breturn(?:s|ed)?\s+no\s+(?:errors?|failures?|issues?|exceptions?)\b", "returns success", sentence)
    sentence = re.sub(r"\bwithout\s+(?:creating|issuing|making)\s+(?:duplicate\s+charges?|a\s+second\s+charge)\b", "avoiding duplicate charges", sentence)
    return sentence


def _method_units(sentence, family):
    parts = [part.strip() for part in CLAUSE.split(sentence) if part.strip()]
    header = ""
    if len(parts) > 1 and not OTHER_PREDICATE.search(parts[0]):
        atoms = concepts(parts[0])
        context = {"launcher_shutdown": {"launcher", "shutdown"},
                   "export_validation": {"export", "data", "handoff"},
                   "payment_retry": {"payment", "retry"},
                   "rate_limit_delay": {"rate_limit"},
                   "transfer_integrity": {"recipient", "artifact"}}[family]
        if context <= atoms:
            header = parts.pop(0)
    units = []
    for part in parts:
        continuation = ((family == "launcher_shutdown" and re.match(r"^(?:and\s+)?(?:then\s+)?wait|^(?:并|随后|接着)?(?:等待|收集|回收)", part))
                        or (family == "transfer_integrity" and re.match(r"^(?:and\s+)?compar|^(?:并)?(?:比对|核对|比较)", part)))
        if continuation and units:
            glue = " " if re.match(r"^(?:and\b|并)", part) else (" and " if part.isascii() else "并")
            units[-1] += glue + part
        else:
            units.append((header + " " + part).strip())
    return units


def _same_actors(unit):
    groups = {}
    for match in ACTOR_ID.finditer(unit):
        groups.setdefault(match[1], set()).add(match[0])
    return all(len(ids) == 1 for ids in groups.values())


def supported(requirement, text, literal_terms=()):
    if requirement is None:
        return False
    text = re.sub(r"\be\.g\.", "example", normalized(text))
    if re.match(r"\s*(?:examples?|示例|例如|举例(?:说明)?)(?:\s*[:：]|\s*\n)", text):
        return False
    family = requirement["family"]
    for raw in re.split(r"[。；;!?！？\n]|\.(?=\s|$)", text):
        sentence = _chosen_statement(raw)
        if NONFACT.search(sentence) or KEYWORDS.search(sentence):
            continue
        for unit in _method_units(sentence, family):
            if not GRAMMAR.search(unit) or not _same_actors(unit):
                continue
            if not all(re.search(r"(?<![a-z0-9_])" + re.escape(normalized(term)) + r"(?![a-z0-9_])", unit)
                       for term in literal_terms):
                continue
            if not requirement["required"] <= concepts(unit):
                continue
            pattern = {"export_validation": VALIDATE_EXPORT, "payment_retry": REUSE_KEY,
                       "rate_limit_delay": FOLLOW_DELAY, "transfer_integrity": COMPARE_DIGEST,
                       "launcher_shutdown": STOP_CHILD}[family]
            mechanism = pattern.search(unit)
            # A logging/reporting predicate cannot donate its actor or ID to a
            # later method even when punctuation or conjunctions are absent.
            if not mechanism or OTHER_PREDICATE.search(unit[:mechanism.start()]):
                continue
            if family == "transfer_integrity" and (DIFFERENT.search(unit) or len(set(FILE_ID.findall(unit))) > 1):
                continue
            if family == "launcher_shutdown":
                if DIFFERENT.search(unit) or not STOP_CHILD.search(unit) or not WAIT_CHILD.search(unit):
                    continue
                child_ids = set(CHILD_ID.findall(unit)) | (set(NAMED_CHILD.findall(unit)) - ENTITY_GLUE - {"group"})
                if len(child_ids) > 1:
                    continue
            return True
    return False

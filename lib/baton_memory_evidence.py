"""Conservative, source-only evidence for scalar values and file locations.

No LLM, no guessing, no backend text. This is a bounded PoC recognizer, NOT
universal question answering. Unrecognized explicit value queries fail closed.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, localcontext
import re

from baton_memory_path_evidence import plain_owners, request as path_request, proofs_for as path_proofs

DIGIT = r"[\d零〇一二两三四五六七八九十百千]"
NUM = r"(?P<number>-?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+)"
SEED = r"(?:随机(?:数生成器)?种子|随机数种子|种子|(?<![a-z0-9])(?:random(?: number generator)? seed|(?:rng|prng) seed|seed))"
TIMEOUT = r"(?:超时(?:时长|时间)?|timeout(?: duration)?|time[- ]out)"
LINK = r"`?\s*(?:(?:设置为|固定为|设为|为|是|等于|(?:is|was|has been) set to|is|of|at|set to)\s*|[:：=]\s*)?"
UNITS = {"ms": "0.001", "millisecond": "0.001", "milliseconds": "0.001", "毫秒": "0.001",
         "s": "1", "sec": "1", "second": "1", "seconds": "1", "秒": "1",
         "min": "60", "minute": "60", "minutes": "60", "分钟": "60",
         "h": "3600", "hour": "3600", "hours": "3600", "小时": "3600"}
UNIT = "|".join(sorted(UNITS, key=len, reverse=True))
RETRY_UNIT = r"次|attempts?|retries"
SCALAR_SUFFIX = DIGIT + r"\s*(?:" + UNIT + "|" + RETRY_UNIT + r")?\s*"
PATTERNS = {
    "random_seed": [re.compile(SEED + LINK + NUM + r"(?![\w/+-]|[.,，]\d|\.(?!\s|$))", re.I)],
    "retry_limit": [
        re.compile(r"(?:重试(?:次数)?(?:上限|限制)|重试次数|max(?:imum)?[_ ]retries|retry[_ ]limit)" + LINK + NUM + r"\s*(?:" + RETRY_UNIT + r")?(?![\w/+-]|[.,，]\d|\.(?!\s|$))", re.I),
        re.compile(r"(?:最多(?:重试|尝试)?|上限)\s*" + NUM + r"\s*次", re.I),
        re.compile(r"(?:at most|up to|maximum of)\s*" + NUM + r"\s*(?:retries|attempts)", re.I),
    ],
    "timeout": [re.compile(TIMEOUT + LINK + NUM + r"\s*(?P<unit>" + UNIT
                           + r")(?![a-z0-9_]|\s*" + DIGIT + r")", re.I)],
}
UNCERTAIN = re.compile(
    r"未(?:记录|确认|设置|配置|使用)|未知|不确定|没有(?:记录|说明|设置)|尚未|可能|大概|示例|举例|例如|"
    r"旧(?:值|配置|版本)|以前|曾经|原先|过去|历史(?:值|配置)|废弃|弃用|作废|失效|过期|淘汰|撤销|停用|"
    r"不再|错误|有误|不正确|不准确|错的|已(?:经)?重试|不是|并非|不使用|不采用|"
    r"\b(?:unknown|unspecified|unconfirmed|maybe|example|previous(?:ly)?|deprecated|not|never|retried|attempted|"
    r"wrong|incorrect|inaccurate|invalid|obsolete|outdated|superseded|expired|retired|revoked|discarded|"
    r"formerly|former|historical|old|no longer)\b|e\.g\.", re.I)
# Scalar-only: keep path evidence's existing uncertainty policy unchanged.
NON_FACT = re.compile(
    r"\b(?:recommend(?:s|ed|ing|ations?)?|suggest(?:s|ed|ing|ions?)?|"
    r"propos(?:e|es|ed|ing|als?)|plan(?:s|ned|ning)?|intend(?:s|ed|ing)?|"
    r"should|shall|must|ought|need(?:s|ed)?|requir(?:e|es|ed|ements?)|will|would|could|"
    r"can|may|might|please|if|unless|assuming|suppos(?:e|ed|ing)|provided|"
    r"when(?:ever)?|once|hypothetical(?:ly)?|expected|scheduled|"
    r"consider(?:s|ed|ing)?|desired|pending)\b|\b(?:going|has|have|had) to\b|"
    r"\b(?:in case|on condition|subject to)\b|"
    r"建议|推荐|提议|计划|规划|打算|准备|考虑|设想|预计|预期|"
    r"拟(?:将|把|定|设|配置|采用|使用)|应当|应该|应(?:将|把|设|配置|采用|使用|作为)|"
    r"需(?:要|将|把|设|配置|采用|使用)|必须|务必|要求|请(?!求)|假(?:如|设|定|若)|"
    r"如果|若|倘若|除非|前提|一旦|只有|只要|当[^。；;\n]*时|"
    r"(?<!已)(?<!已经)将", re.I)
# Match scalars on intact text first. Boundaries separate attributable relations;
# fragments without another value stay attached as qualifiers, not new facts.
RELATION_BOUNDARY = re.compile(
    r"(?<!\d)[,，]|[,，](?!\d)|\.(?=\s|$)|\b(?:and|but|while|whereas|with)\b|而|但|同时", re.I)
IMPERATIVE = re.compile(
    r"^\s*(?:(?:then|first|second|third|next|finally|now|afterwards|subsequently)\b\s*[,，]?\s+)?"
    r"(?:(?:set|configure|use|assign)\b|"
    r"(?:设置|配置|使用|设定)(?=\s|[`a-z_]|随机|种子|超时|重试))", re.I)
# A nonnumeric fragment is a new relation only with an explicit subject and a
# finite predicate. Names alone ('client_b, example only') remain qualifiers.
INDEPENDENT_RELATION = re.compile(
    r"^\s*(?P<subject>`[^`]+`|[a-z][a-z0-9]*_[a-z0-9_]+)\s+"
    r"(?:(?:(?:should|shall|must|can|could|may|might|will|would|does|do|did)\s+"
    r"(?:not\s+)?)?(?:restart|start|stop|run|use|need|require|work|fail|retry)"
    r"(?:s|ed|ing)?\b|(?:is|are|was|were|has|have|had)\b\s+\S)", re.I)
SCALAR_KEYS = {"random_seed", "seed", "max_retries", "retry_limit", "timeout"}
SUBJECT_LINK = re.compile(r"\s*`?\s*(?:(?:['’]s|的|has|uses|of)\s*)?[:：=]?\s*`?", re.I)
VALUE_SUBJECT_LINK = re.compile(r"\s*(?:(?:for|of)\s+(?:the\s+)?|属于|用于)\s*[`'’]*\s*", re.I)
# Reuse the literal grammar's units: an endpoint in *any* spelling is not
# an exact scalar. Match the last digit so long numbers stay linear to scan.
AMBIGUOUS = re.compile(
    SCALAR_SUFFIX + r"(?:[,，、]\s*)?(?:或者?|到|至|和|与|及|or|and|to|through|\.\.+|…|[,，、])"
    + r"\s*[-+]?" + DIGIT, re.I)
SCALAR_EXPRESSION = re.compile(
    SCALAR_SUFFIX + r"(?:\(\s*)?(?:[-–—−+*/%^×÷±~～]|加|乘|除)", re.I)
QUESTION = re.compile(r"多少|几次|多长|多久|什么值|数值|具体值|\b(?:what|which|how many|how long|values?)\b", re.I)
QUOTED_IDENTIFIER = re.compile(r"`([A-Za-z][A-Za-z0-9_]*|[㐀-鿿]+)`")
IDENTIFIER = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+")
PROPERTY = (r"random_seed|max_retries|retry_limit|" + SEED + "|" + TIMEOUT
            + r"|(?:最大|网络)?重试(?:次数)?(?:上限|限制)?|retry(?:[_ ]limit| attempts?)|max(?:imum)?[_ ]retries")
FOLLOWING_ATTRIBUTE = re.compile(r"^\s*(?:(?:的|['’]s)\s*)?`?(?:" + PROPERTY + ")", re.I)
SCALAR_PROPERTY = re.compile(r"`?(?:" + PROPERTY + r")`?", re.I)
SLOT_COORDINATION = re.compile(r"[,，、&]|以及|还有|和|与|及|\b(?:and|or|plus|along with|together with)\b", re.I)
NAME_JOIN = re.compile(r"\s*(?:(?:[,，、&]|以及|还有|和|与|及|\b(?:and|plus|along with|together with)\b)\s*)+", re.I)


def query_name_roles(query):
    """Classify simple names as requested attributes or locally bound subjects."""
    quoted = [(m.start(), m.end(), m.group(1).casefold()) for m in QUOTED_IDENTIFIER.finditer(query)]
    names = quoted + [(m.start(), m.end(), m.group().casefold()) for m in IDENTIFIER.finditer(query)
                      if not any(left <= m.start() and m.end() <= right for left, right, _ in quoted)]
    names.sort()
    subjects = {i for i, (left, right, _) in enumerate(names)
                if FOLLOWING_ATTRIBUTE.search(query[right:])
                or re.search(r"(?:\b(?:for|of)\s+|属于\s*|用于\s*)$", query[:left], re.I)}
    # Coordinated owners before a shared property, or after 'for/of', remain
    # subjects too. Attribute-name spelling alone must not create extra slots.
    for i in list(subjects):
        for direction in (-1, 1):
            previous, current = i, i + direction
            while 0 <= current < len(names):
                left, right = sorted((previous, current))
                if not NAME_JOIN.fullmatch(query[names[left][1]:names[right][0]]):
                    break
                subjects.add(current)
                previous, current = current, current + direction
    return [(left, right, term, term in SCALAR_KEYS and i not in subjects, i in subjects)
            for i, (left, right, term) in enumerate(names)]


def scalar_query_text(query):
    for left, right, term, attribute, subject in reversed(query_name_roles(query)):
        query = query[:left] + (term if attribute else "subject" if subject else "unrecognized") + query[right:]
    return query


def scalar_requirements(query):
    requested = []
    if re.search(SEED, query, re.I):
        requested.append("random_seed")
    if re.search(r"重试|retry|retries|attempt", query, re.I) and re.search(r"次数|几次|多少次|上限|最多|限制|limit|max|how many", query, re.I):
        requested.append("retry_limit")
    if re.search(TIMEOUT, query, re.I):
        requested.append("timeout")
    return requested


def mixed_unknown_slots(query):
    """A coordinated value list must not silently drop an unrecognized slot."""
    parts = [part for part in SLOT_COORDINATION.split(query) if part.strip()]
    if len(parts) < 2:
        return False
    for part in parts:
        location = path_request(part)
        if scalar_requirements(part) or location is not None and location["supported"]:
            continue
        # Confirmed object names are constraints on a shared attribute, not
        # separate value slots. Unrecognized names in a value list stay visible.
        rest = re.sub(r"\b(?:what|which|is|are|the|values?|for|of|subject)\b|的|分别|具体值|数值|是多少|什么值", "", part, flags=re.I)
        if re.search(r"[\w㐀-鿿]", rest):
            return True
    return False


def requirements(query):
    """None means outside the grammar; [] means explicit but unsupported."""
    path = path_request(query)
    if path is not None and not path["supported"]:
        return []
    if not QUESTION.search(query) and path is None:
        return None
    requested = ["file_path"] if path is not None else []
    if path is not None and not re.search(r"多少|几次|多长|多久|什么值|数值|具体值|\b(?:how many|how long|value)\b", query, re.I):
        return requested  # 'Where is the timeout log?' does not ask for a duration.
    scalar_query = scalar_query_text(query)
    requested += scalar_requirements(scalar_query)
    if requested:
        return [] if mixed_unknown_slots(scalar_query) else requested
    return [] if re.search(r"数值|具体值|值(?:是|为|等于)?多少|\bvalues?\b", query, re.I) else None


def number(text):
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return Decimal(text)
    digits = dict(zip("零〇一二两三四五六七八九", [0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9]))
    units = {"十": 10, "百": 100, "千": 1000}
    if not any(char in units for char in text):
        return Decimal("".join(str(digits[char]) for char in text))
    total, current, previous_unit = 0, None, 10000
    for index, char in enumerate(text):
        if char in digits:
            digit = digits[char]
            if current is not None and not (current == 0 and digit > 0 and total > 0):
                raise ValueError("unsupported numeral digits")
            current = digit
        elif char in units:
            if units[char] >= previous_unit or current == 0:
                raise ValueError("unsupported numeral order")
            if current is None and not (index == 0 and char == "十"):
                raise ValueError("missing numeral coefficient")
            previous_unit = units[char]
            total += (1 if current is None else current) * units[char]
            current = None
        else:
            raise ValueError("unsupported numeral")
    return Decimal(total + (current or 0))


def normalized(value):
    if value == 0:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def explicit_anchors(query):
    """Bind explicit subjects, not the attribute names requested as value slots."""
    roles = query_name_roles(query)
    owners = {term for _, _, term, attribute, _ in roles if not attribute}
    for left, right, _, attribute, _ in reversed(roles):
        if not attribute:
            query = query[:left] + ":" + query[right:]  # e.g. ingest_seed isn't a seed slot
    return owners | plain_owners(query, SCALAR_PROPERTY)


def scalar_matches(text):
    return [(attribute, match) for attribute, patterns in PATTERNS.items()
            for pattern in patterns for match in pattern.finditer(text)]


def property_start(text, match):
    # 'seed' may match inside ingest_seed/random_seed. Keep the whole key for
    # attribution without changing the recognized literal or its proof offsets.
    start = match.start()
    while start and re.fullmatch(r"[a-z0-9_]", text[start - 1], re.I):
        start -= 1
    return start


def named_subject_mentions(text, matches, start=0, end=None):
    """Only actual attribute tokens are exempt, not identical names elsewhere."""
    end = len(text) if end is None else end
    mentions = [(m.start(1), m.end(1), m.group(1).casefold())
                for m in QUOTED_IDENTIFIER.finditer(text)]
    mentions += [(m.start(), m.end(), m.group().casefold()) for m in IDENTIFIER.finditer(text)]
    return [(left, right, term) for left, right, term in mentions if start <= left and right <= end
            and not (term in SCALAR_KEYS and any(
                property_start(text, match) <= left and right <= match.start("number")
                for _, match in matches))]


def named_subjects(text, matches, start=0, end=None):
    return {term for _, _, term in named_subject_mentions(text, matches, start, end)}


def mask_names(text):
    # Only mask a simple identifier proven to be an attribute or its subject.
    # Code/prose quotations and quoted qualifiers retain their factual markers.
    matches = scalar_matches(text)

    def replacement(quoted):
        for _, match in matches:
            start = property_start(text, match)
            if (start <= quoted.start(1) and quoted.end(1) <= match.start("number")
                    or quoted.end() <= start and SUBJECT_LINK.fullmatch(text[quoted.end():start])
                    or quoted.start() >= match.end() and VALUE_SUBJECT_LINK.fullmatch(text[match.end():quoted.start()])):
                return " " * len(quoted.group())
        return quoted.group()

    return QUOTED_IDENTIFIER.sub(replacement, text)


def value_context(content, match, matches):
    fragments, left = [], 0
    boundaries = list(RELATION_BOUNDARY.finditer(mask_names(content)))
    for boundary in boundaries:
        fragments.append((left, boundary.start()))
        left = boundary.end()
    fragments.append((left, len(content)))
    scalars = {index for index, (left, right) in enumerate(fragments)
               if any(left <= m.start() and m.end() <= right for _, m in matches)}
    index = next((i for i in scalars if fragments[i][0] <= match.start()
                  and match.end() <= fragments[i][1]), None)
    if index is None:
        return None  # A relation crossing a syntactic boundary is unsupported.
    start, end = fragments[index]
    subjects = named_subjects(content, matches, start, end)
    occupied = set(scalars)
    for i, (left, right) in enumerate(fragments):
        relation = INDEPENDENT_RELATION.match(content[left:right])
        if relation and relation.group("subject").strip("`").casefold() not in subjects:
            occupied.add(i)
    scope_start = start if any(i < index for i in occupied) else 0
    scope_end = min((fragments[i][0] for i in occupied if i > index), default=len(content))

    # Only the prefix BEFORE the first scalar's subject is shared. A modality
    # after that subject belongs to its own relation; periods end inheritance.
    sentence_start = max((b.end() for b in boundaries
                          if b.group() == "." and b.end() <= match.start()), default=0)
    first = min(i for i in scalars if fragments[i][0] >= sentence_start)
    shared = None
    if first < index:
        first_start, first_end = fragments[first]
        first_match = min((m for _, m in matches
                           if first_start <= m.start() and m.end() <= first_end), key=lambda m: m.start())
        mentions = named_subject_mentions(content, matches, first_start, first_end)
        prefix_end = min([property_start(content, first_match), *(left for left, _, _ in mentions)])
        prefix_start = first_start if any(i < first and fragments[i][0] >= sentence_start
                                          for i in occupied) else sentence_start
        shared = (content[prefix_start:prefix_end], prefix_start, first_match)
    return {"start": start, "text": content[start:end], "subjects": subjects,
            "scope_start": scope_start, "scope": content[scope_start:scope_end], "shared": shared}


def factual_scope(content, match, scope, start):
    if IMPERATIVE.search(scope):
        return False
    for pattern in (UNCERTAIN, NON_FACT):
        for marker in pattern.finditer(scope):
            # Chinese modality nouns immediately forming a subject name (e.g.
            # 规划器) are not planning verbs. Conditions before that name remain.
            end = start + marker.end()
            if (end <= property_start(content, match)
                    and re.fullmatch(r"(?:器|服务|模块|客户端)\s*",
                                     content[end:property_start(content, match)])):
                continue
            return False
    return True


def actual_fact(content, match, context):
    # Protect names in this value relation, not quoted words in its qualifiers.
    offset = context["start"] - context["scope_start"]
    scope = (context["scope"][:offset] + mask_names(context["text"])
             + context["scope"][offset + len(context["text"]):])
    if (AMBIGUOUS.search(scope) or SCALAR_EXPRESSION.search(scope)
            or not factual_scope(content, match, scope, context["scope_start"])):
        return False
    if context["shared"] is not None:
        prefix, start, first_match = context["shared"]
        if not factual_scope(content, first_match, prefix, start):
            return False
    return True


def subject_bound(event, content, match, anchors, context, source_subjects):
    """Require each explicit subject to own this local scalar relation."""
    subjects = context["subjects"]
    if len(subjects) > 1 or anchors and subjects - set(anchors):
        return False
    start, local = context["start"], context["text"]
    value_start = property_start(content, match)
    before, after = content[start:value_start], local[match.end() - start:]
    # A second, incompatible owner must not be hidden behind the first:
    # "Redis timeout=5s for Postgres" is not a proof for either service.
    trailing = VALUE_SUBJECT_LINK.match(after)
    for anchor in anchors or subjects:
        boundary = r"(?<![a-z0-9_㐀-鿿-])" + re.escape(anchor) + r"(?![a-z0-9_-])"
        if trailing and (before.strip(" `") or not re.match(boundary, after[trailing.end():], re.I)):
            return False
        mentions = list(re.finditer(boundary, local, re.I))
        if mentions:
            for mention in mentions:
                left, right = start + mention.start(), start + mention.end()
                if (left < match.end() and right > value_start
                        or right <= value_start and SUBJECT_LINK.fullmatch(content[right:value_start])
                        or left >= match.end() and VALUE_SUBJECT_LINK.fullmatch(content[match.end():left])):
                    break
            else:
                return False
        elif (source_subjects or before.strip(" `") or after.strip(" `")
              or event["summary"].strip(" \t\r\n。.;；!！") != local.strip()
              or not re.fullmatch(re.escape(anchor) + r"(?:[-.](?:retry|retries|seed|timeout|policy))?",
                                  event.get("memory_key", ""), re.I)):
            # The key can own one bare fact only, never a second sentence,
            # another named subject, or a query string used as an exact key.
            return False
    return True


def proofs_for(event, attribute, anchors=(), query=""):
    if attribute == "file_path":
        return path_proofs(event, query, UNCERTAIN)
    text = event.get("summary", "")
    if any(not re.search(r"(?<![a-z0-9_])" + re.escape(anchor) + r"(?![a-z0-9_])",
                         (text + " " + event.get("memory_key", "")).casefold()) for anchor in anchors):
        return []
    proofs = []
    source_subjects = named_subjects(text, scalar_matches(text))
    # Match intact clauses so neither numeric separators nor qualifiers disappear.
    for clause in re.finditer(r"[^。；;\n!?！？]+", text):
        content = clause.group()
        matches = scalar_matches(content)
        for pattern in PATTERNS[attribute]:
            for match in pattern.finditer(content):
                context = value_context(content, match, matches)
                if (context is None or not actual_fact(content, match, context)
                        or not subject_bound(event, content, match, anchors, context, source_subjects)):
                    continue
                # A bare '上限三次' must begin its comma-delimited fragment in a
                # retry-keyed source. An earlier mention of retry cannot bind a
                # later '线程上限三次' in the same sentence.
                if (attribute == "retry_limit" and re.match(r"(?:上限|最多)", match.group())
                        and not re.search(r"重试|尝试", match.group())):
                    prefix = re.split(r"[，,]", content[:match.start()])[-1].strip()
                    if prefix or not re.search(r"重试|retry|retries", event.get("memory_key", ""), re.I):
                        continue
                if attribute == "retry_limit" and not re.search(r"重试|retry|retries", context["scope"], re.I):
                    if not (re.match(r"\s*(?:上限|最多|at most|up to|maximum of)", context["scope"], re.I)
                            and re.search(r"重试|retry|retries", event.get("memory_key", ""), re.I)):
                        continue
                try:
                    value = number(match.group("number"))
                except (InvalidOperation, ValueError):
                    continue
                if attribute != "timeout" and value != value.to_integral_value():
                    continue
                if attribute != "random_seed" and value < 0:
                    continue
                unit = "integer"
                if attribute == "timeout":
                    factor = Decimal(UNITS[match.group("unit").casefold()])
                    with localcontext() as context:
                        context.prec = max(28, len(value.as_tuple().digits) + len(factor.as_tuple().digits) + 4)
                        value *= factor
                    unit = "seconds"
                start, end = clause.start() + match.start(), clause.start() + match.end()
                proof = {"source_id": event["id"], "memory_key": event["memory_key"],
                         "attribute": attribute, "value": normalized(value), "unit": unit,
                         "quote": text[start:end], "start": start, "end": end}
                if proof not in proofs:
                    proofs.append(proof)
    return proofs


def check(query, candidates):
    """Check only current, scoped, public sources supplied by the caller.

Each returned source must itself supply all requested slots. Conflicting values
across current candidates cause abstention; ranking scores cannot settle them.
"""
    requested = requirements(query)
    if requested is None:
        return {"applicable": False, "status": "not_applicable", "allowed_ids": None, "proofs": []}
    if not requested:
        return {"applicable": True, "status": "unsupported_path" if path_request(query) is not None else "unsupported_value", "requirements": [],
                "allowed_ids": [], "proofs": []}
    anchors, by_source = explicit_anchors(query), {}
    for event in candidates:
        by_source[event["id"]] = {attr: proofs_for(event, attr, anchors, query) for attr in requested}
    for attr in requested:
        values = {(p["value"], p["unit"]) for slots in by_source.values() for p in slots[attr]}
        if len(values) > 1:
            return {"applicable": True, "status": "conflicting", "requirements": requested,
                    "allowed_ids": [], "proofs": []}
    allowed = [sid for sid, slots in by_source.items() if all(slots[attr] for attr in requested)]
    proofs = [p for sid in allowed for attr in requested for p in by_source[sid][attr]]
    return {"applicable": True, "status": "supported" if allowed else "missing",
            "requirements": requested, "allowed_ids": allowed, "proofs": proofs}

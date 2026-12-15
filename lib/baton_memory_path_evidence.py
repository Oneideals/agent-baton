"""Bounded file-location proofs from canonical memory text, never the filesystem.

A path-shaped token alone is not evidence: its local subject must explicitly
state the requested file's purpose and location. Paths are returned verbatim,
without resolving, expanding environment variables, opening files or guessing
whether a file exists. Ambiguous/unsupported syntax fails closed.
"""
from __future__ import annotations

import re

ROLES = {
    "hash": r"哈希|校验和|摘要|(?<![a-z0-9])(?:sha[- ]?256|hash|checksum|digest)(?![a-z0-9])",
    "config": r"配置|(?<![a-z0-9])(?:config(?:uration)?|settings)(?![a-z0-9])",
    "log": r"日志|(?<![a-z0-9])logs?(?![a-z0-9])",
    "attachment": r"附件|(?<![a-z0-9])attachments?(?![a-z0-9])",
    "manifest": r"清单|(?<![a-z0-9])manifest(?![a-z0-9])",
}
ROLE_PATTERNS = {role: re.compile(pattern, re.I) for role, pattern in ROLES.items()}
TOPICS = {"handoff": re.compile(r"交接|\bhandoff\b", re.I),
          "sha256": re.compile(r"(?<![a-z0-9])sha[- ]?256(?![a-z0-9])", re.I)}
FILE_CUE = re.compile(r"文件|路径|位置|保存|存储|存放|\b(?:files?|paths?|locations?|where)\b", re.I)
LOCATION_QUESTION = re.compile(r"在哪|哪里|何处|哪(?:个|一[个份]?)文件|什么位置|(?:路径|位置)(?:是|为)?什么|\bwhere\b|\b(?:what|which)\b.*\b(?:paths?|locations?)\b|\b(?:what|which)\s+file\b", re.I)
ROLE_COORDINATION = re.compile(r"[,，、&]|以及|还有|和|与|及|\b(?:and|or|plus|along with|together with)\b", re.I)
CONCEPT_QUESTION = re.compile(r"为什么|为何|如何|怎么|什么内容|什么格式|\b(?:why|how)\b|\bwhat\b.*\b(?:contain|content|format|encoding|purpose)\b", re.I)
RELATION = re.compile(
    r"(?P<subject>.+?)(?P<relation>"
    r"保存在|保存于|保存到|存储在|存储于|存放在|存放于|写入|写到|记录在|记录于|位于|放在|"
    r"(?:文件)?路径(?:是|为|[:：=])|(?:文件|位置)(?:是|为|[:：=])|"
    r"\b(?:is|are)\s+(?:stored|saved|written|located|recorded)\s+(?:in|at|to)|"
    r"\b(?:stored|saved|written|located|recorded)\s+(?:in|at|to)|"
    r"\b(?:is|are)|是|为|[:：=])\s*[:：]?\s*$", re.I)
FILE_HINT = re.compile(r"文件|路径|位置|\b(?:file|path|location)\b|_(?:file|path|log|config)\b", re.I)
DIRECTORY_HINT = re.compile(r"目录|文件夹|\b(?:directory|folder)\b", re.I)
TOKEN = re.compile(r"`[^`\n]+`|\"[^\"\n]+\"|'[^'\n]+'|(?:[a-zA-Z]:)?[a-zA-Z0-9_./\\~@+-]+")
BAD_PATH = re.compile(r"[<>|*?{}$%#\[\],;\x00-\x1f]")
DOTFILES = {".env", ".gitignore", ".npmrc", ".editorconfig", ".bashrc", ".zshrc"}
NO_EXTENSION = {"hosts", "sshd_config", "Makefile", "Dockerfile", "LICENSE"}


# Bare names are only owners in a property phrase ("Redis timeout",
# "队列的超时", "timeout for Redis"), not every word in the question.
# Quoted names and snake_case identifiers are handled separately by callers.
PLAIN_NAME = r"[a-z㐀-鿿][a-z0-9㐀-鿿-]*"
OWNER_BEFORE = re.compile(r"(?<![a-z0-9_㐀-鿿-])" + PLAIN_NAME + r"$", re.I)
OWNER_MODIFIER = re.compile(r"connection|request|service|client|server|连接|请求|服务|客户端", re.I)
OWNER_AFTER = re.compile(r"\s*(?:values?\s+)?(?:for|of)\s+(?:the\s+)?(" + PLAIN_NAME + r")(?![a-z0-9_-])", re.I)
OWNER_GLUE = frozenset((
    "what where which how many long is are the a an its this that for of and or with plus "
    "current actual configured default maximum max retry 当前 现在 实际 默认 具体 最大 和 与 及"
).split())
FILE_PROPERTY = re.compile(r"(?:" + "|".join(ROLES.values()) + r")(?:\s+files?|文件)?", re.I)


def plain_owners(query, properties):
    owners = set()
    last = 0
    for prop in properties.finditer(query):
        # Don't lose the actual name to a generic modifier such as
        # "the Redis default timeout" or "Redis 的当前超时".
        before = re.sub(r"(?:\b(?:current|actual|configured|default)|当前|现在|默认|实际)$", "",
                        query[last:prop.start()].rstrip(), flags=re.I).rstrip()
        before = re.sub(r"(?:['’]s|的)$", "", before, flags=re.I).rstrip()
        last = prop.end()
        name = OWNER_BEFORE.search(before)
        if name:
            term = re.sub(r"^(?:请问|当前|现在)", "", name.group().casefold())
            if OWNER_MODIFIER.fullmatch(term):
                parent = OWNER_BEFORE.search(before[:name.start()].rstrip())
                if parent and parent.group().casefold() not in OWNER_GLUE:
                    term = before[parent.start():].casefold()
            if term and term not in OWNER_GLUE:
                owners.add(term)
        after = OWNER_AFTER.match(query, last)
        if after and not properties.match(query, after.start(1)):
            owners.add(after.group(1).casefold())
    return owners


def last_role(text):
    matches = [(match.end(), role) for role, pattern in ROLE_PATTERNS.items() for match in pattern.finditer(text)]
    return max(matches, default=(0, None), key=lambda item: item[0])[1]


def request(query):
    """None: not a file-location question. An unbound question is unsupported."""
    anchors = re.findall(r"`([^`]+)`", query)
    file_cue = FILE_CUE.search(query) or any(path_value("`" + anchor + "`") for anchor in anchors)
    if not file_cue or not LOCATION_QUESTION.search(query) or CONCEPT_QUESTION.search(query):
        return None
    prose = re.sub(r"`[^`]+`", "", query)
    role = last_role(prose)
    # One path slot cannot answer a coordinated request for different roles.
    # Uncoordinated modifiers ('config hash file') still describe one role.
    roles = {last_role(part) for part in ROLE_COORDINATION.split(prose)} - {None}
    anchors += re.findall(r"(?<![a-zA-Z0-9_])[a-zA-Z][a-zA-Z0-9]*_[a-zA-Z0-9_]+", query)
    # Keep quoted spans opaque. Role and topic modifiers (e.g. "handoff
    # SHA-256 checksum", "配置文件的日志文件") aren't additional owners.
    possessives = re.findall(r"(?<![a-z0-9_])([a-z][a-z0-9_-]*)(?:['’]s\b|\s*的)", prose, re.I)
    anchors += [name for name in possessives if name.casefold() not in {"what", "where", "who", "it", "that", "there"}]
    for name in plain_owners(query, FILE_PROPERTY):
        if not FILE_PROPERTY.search(name) and not any(p.search(name) for p in TOPICS.values()):
            anchors.append(name)
    return {"role": role, "anchors": set(anchors),
            "topics": [topic for topic, pattern in TOPICS.items() if pattern.search(query)],
            "supported": len(roles) <= 1 and (role is not None or bool(anchors))}


def path_value(token):
    """Return (literal value, kind), or None; intentionally not an OS path API."""
    quoted = token[:1] in ("`", '"', "'")
    value = token[1:-1] if quoted else token
    # An unquoted English sentence period is punctuation, not a guessed suffix.
    if not quoted and value.endswith("."):
        if value.endswith(".."):
            return None
        value = value[:-1]
    if (not value or value != value.strip() or BAD_PATH.search(value)
            or value.endswith(("/", "\\")) or "://" in value or value.startswith("//")):
        return None
    windows = bool(re.match(r"^[a-zA-Z]:[\\/]", value))
    if ":" in value and not (windows and value.count(":") == 1):
        return None
    if " " in value and not quoted:
        return None
    leaf = re.split(r"[/\\]", value)[-1]
    if leaf.startswith(".") and leaf.count(".") == 1:
        file_like = leaf in DOTFILES
    else:
        file_like = bool(re.search(r"\.[a-zA-Z][a-zA-Z0-9]{0,11}$", leaf)) or leaf in NO_EXTENSION
    if not file_like or leaf.casefold().endswith((".com", ".org", ".net", ".io", ".ai")):
        return None
    # Unquoted whitespace may have ended a longer filename; require quoting.
    if not quoted and re.search(r"[㐀-鿿]+$", leaf):
        return None
    kind = ("windows" if windows or "\\" in value else
            "home" if value.startswith("~/") else "absolute" if value.startswith("/") else "relative")
    return value, kind


def anchor_in(anchor, text):
    # A previous mention in the same fragment ("Redis runs and Postgres
    # config file ...") is not the owner of this file role.
    pattern = r"(?<![a-z0-9_㐀-鿿-])" + re.escape(anchor) + r"(?![a-z0-9_-])"
    for mention in re.finditer(pattern, text, re.I):
        rest = text[mention.end():].strip(" `")
        rest = re.sub(r"^(?:['’]s|的)\s*", "", rest, flags=re.I)
        if not rest or FILE_PROPERTY.match(rest) or FILE_HINT.match(rest):
            return True
    return False


def fragment_start(text):
    """Bind one local subject, excluding prior English sentences and commas."""
    start, quote = 0, None
    for index, char in enumerate(text):
        if char in ("`", '"', "'"):
            if quote is None:
                quote = char
            elif char == quote:
                quote = None
        if quote is None and (char in (",", "，") or (char == "." and text[index + 1:index + 2].isspace())):
            start = index + 1
    return start


def proofs_for(event, query, uncertain):
    spec = request(query)
    if spec is None or not spec["supported"]:
        return []
    text = event.get("summary", "")
    proofs = []
    qualifiers = re.compile(uncertain.pattern + r"|旧(?:路径|文件|位置)|曾经|过去|默认|可以|建议|计划|推荐|将|不得|不能|禁止|不应|必须|务必|应当|请|(?:不|未|应)(?:保存|存储|存放|写入|位于|记录)|\b(?:old|formerly|historical|default|can|may|might|could|should|would|will|must|shall|required|please|proposed|planned|recommended|optional)\b", re.I)
    # Keep commas for qualifiers; bind the relation only within the last fragment.
    for clause in re.finditer(r"[^。；;\n！？]+", text):
        content = clause.group()
        if qualifiers.search(content):
            continue
        for token in TOKEN.finditer(content):
            parsed = path_value(token.group())
            if parsed is None:
                continue
            value, kind = parsed
            # Reject truncated URI, glob, substitution, fragment or unquoted filename.
            tail = content[token.end():]
            if tail[:1] in ("?", "#", "$", "%", "*", "{", "[", "("):
                continue
            if re.match(r"\s*(?:或|和|及|、|or\b|and\b)", tail, re.I):
                continue
            # Only a complete token with a recognized terminator is admissible.
            # A suffix or ':backup' must not create a shorter filename, even quoted.
            if tail and not re.fullmatch(r"\s*(?:[,，].*|\.(?:\s.*)?|[中内里]\s*)?", tail):
                continue
            before = content[:token.start()]
            offset = fragment_start(before)
            fragment = before[offset:]
            relation = RELATION.fullmatch(fragment)
            if relation is None:
                continue
            subject = relation.group("subject")
            if DIRECTORY_HINT.search(subject):
                continue
            if spec["role"] is not None and last_role(subject) != spec["role"]:
                continue
            if any(not TOPICS[topic].search(subject) for topic in spec["topics"]):
                continue
            # Bare assignments must say file/path, not confuse a hash value with a path.
            if relation.group("relation").strip().casefold() in ("is", "are", "是", "为", ":", "：", "="):
                if not FILE_HINT.search(subject):
                    continue
            bound = True
            for anchor in spec["anchors"]:
                if anchor_in(anchor, subject):
                    continue
                # A named filename may bind through the exact basename/path itself.
                if path_value("`" + anchor + "`") and (anchor == value or anchor == re.split(r"[/\\]", value)[-1]):
                    continue
                bound = False
                break
            if not bound:
                continue
            start = clause.start() + offset + relation.start()
            end = clause.start() + token.end()
            proof = {"source_id": event["id"], "memory_key": event["memory_key"],
                     "attribute": "file_path", "value": value, "unit": "path", "path_kind": kind,
                     "quote": text[start:end], "start": start, "end": end}
            if proof not in proofs:
                proofs.append(proof)
    return proofs

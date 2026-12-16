"""Opt-in local semantic retrieval. BATON owns truth, scope and answer evidence.

No model dependencies or automatic network calls. Configuration, queue and
index manifests are disposable owner-only state, never a second memory store.
"""
from __future__ import annotations

from contextlib import contextmanager
import sys
try:
    import fcntl
except ImportError:  # Disabled lexical retrieval remains portable.
    fcntl = None
import hashlib
import http.client
import ipaddress
import json
import math
import os
import pathlib
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from baton_memory_evidence import check as check_evidence
from baton_memory_topic import check as check_topic
from baton_memory_port import MemoryPortError, service_mode

MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT_MS = 750
BANK_RE = re.compile(r"baton-index-[0-9a-f]{32}\Z")
DEFAULT_CONFIG = {"version": 1, "enabled": False, "endpoint": None,
                  "timeout_ms": DEFAULT_TIMEOUT_MS, "projects": []}


class SemanticError(RuntimeError):
    """Safe reason code, without URLs, backend bodies or source text."""


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _endpoint(value):
    if not isinstance(value, str) or any(ord(c) <= 32 for c in value):
        raise ValueError("endpoint must be numeric loopback HTTP with an explicit port")
    try:
        parsed = urllib.parse.urlsplit(value)
        address = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port
    except ValueError as exc:
        raise ValueError("endpoint must be numeric loopback HTTP with an explicit port") from exc
    if (parsed.scheme != "http" or not address.is_loopback or not port
            or "@" in parsed.netloc or "%" in (parsed.hostname or "")
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("endpoint must be numeric loopback HTTP with an explicit port")
    return value.rstrip("/")


def _config(value):
    if not isinstance(value, dict) or set(value) != set(DEFAULT_CONFIG):
        raise SemanticError("invalid_configuration")
    if value["version"] != 1 or isinstance(value["version"], bool) or type(value["enabled"]) is not bool:
        raise SemanticError("invalid_configuration")
    timeout = value["timeout_ms"]
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 50 <= timeout <= 10000:
        raise SemanticError("invalid_configuration")
    projects = value["projects"]
    if (not isinstance(projects, list) or any(not isinstance(p, str) or not pathlib.Path(p).is_absolute()
                                            for p in projects) or len(set(projects)) != len(projects)):
        raise SemanticError("invalid_configuration")
    if value["endpoint"] is not None:
        try:
            _endpoint(value["endpoint"])
        except ValueError as exc:
            raise SemanticError("invalid_configuration") from exc
    elif value["enabled"]:
        raise SemanticError("invalid_configuration")
    return value


def _validate_fd(fd, directory=False):
    info = os.fstat(fd)
    good_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not good_type or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (not directory and info.st_nlink != 1)):
        raise SemanticError("unsafe_semantic_state")


class State:
    """Directory-fd anchored state, refusing symlinks, hardlinks and open modes."""
    max_bytes = MAX_BYTES
    def __init__(self, root, create=False):
        self.fd = None
        if fcntl is None or not hasattr(os, "O_NOFOLLOW"):
            if create:
                raise SemanticError("unsupported_platform")
            return
        root_fd = None
        try:
            # Only the installation root may be an alias (e.g. ~/.agent-baton).
            # Pin its resolved directory and verify it still names that inode;
            # all state below it remains relative to validated, no-follow fds.
            root = pathlib.Path(root).expanduser()
            try:
                target = root.resolve(strict=True)
            except RuntimeError as exc:  # symlink loop on older Python
                raise SemanticError("unsafe_semantic_state") from exc
            root_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            _validate_fd(root_fd, True)
            if not os.path.samestat(os.fstat(root_fd), root.stat()):
                raise SemanticError("unsafe_semantic_state")
            if create:
                try:
                    os.mkdir("semantic", 0o700, dir_fd=root_fd)
                except FileExistsError:
                    pass
            try:
                self.fd = os.open("semantic", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
            except FileNotFoundError:
                if create:
                    raise
            if self.fd is not None:
                _validate_fd(self.fd, True)
        except (OSError, SemanticError) as exc:
            self.close()
            if isinstance(exc, SemanticError):
                raise
            raise SemanticError("unsafe_semantic_state") from exc
        finally:
            if root_fd is not None:
                os.close(root_fd)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def read(self, name, default):
        if self.fd is None:
            return json.loads(json.dumps(default))
        fd = None
        try:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
            except FileNotFoundError:
                return json.loads(json.dumps(default))
            _validate_fd(fd)
            with os.fdopen(fd, "rb") as stream:
                fd = None
                raw = stream.read(self.max_bytes + 1)
            if len(raw) > self.max_bytes:
                raise SemanticError("invalid_semantic_state")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise SemanticError("invalid_semantic_state")
            return result
        except (OSError, ValueError, RecursionError) as exc:
            raise SemanticError("invalid_semantic_state") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def write(self, name, value):
        if self.fd is None:
            raise SemanticError("unsafe_semantic_state")
        # Refuse replacing an unsafe existing entry even though replace is atomic.
        self.read(name, {})
        data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        if len(data) > self.max_bytes:
            raise SemanticError("semantic_state_too_large")
        temporary = ".tmp-" + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=self.fd)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
            os.fsync(self.fd)
        finally:
            try:
                os.unlink(temporary, dir_fd=self.fd)
            except FileNotFoundError:
                pass

    @contextmanager
    def lock(self, name=".lock"):
        if self.fd is None:
            raise SemanticError("unsafe_semantic_state")
        if not re.fullmatch(r"\.(?:lock|sync-[0-9a-f]{64}\.lock)", name):
            raise ValueError("invalid semantic lock name")
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=self.fd)
        try:
            _validate_fd(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _load_config(store):
    with State(store.root) as state:
        return _config(state.read("config.json", DEFAULT_CONFIG))


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _indexes(state):
    value = state.read("indexes.json", {"version": 1, "entries": {}, "owned": {}, "cleared": []})
    # Read legacy v1 manifests without tombstones; only explicit management
    # writes the new field. Retained identities are never project authorization.
    if (set(value) not in ({"version", "entries", "owned"}, {"version", "entries", "owned", "cleared"})
            or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["entries"], dict) or not isinstance(value["owned"], dict)):
        raise SemanticError("invalid_index_manifest")
    cleared = value.setdefault("cleared", [])
    if (not isinstance(cleared, list) or any(not isinstance(p, str) or not pathlib.Path(p).is_absolute()
                                            for p in cleared) or len(set(cleared)) != len(cleared)):
        raise SemanticError("invalid_index_manifest")
    for bank, record in value["owned"].items():
        if (not BANK_RE.fullmatch(bank) or not isinstance(record, dict)
                or set(record) != {"endpoint", "project"} or not isinstance(record["project"], str)
                or not pathlib.Path(record["project"]).is_absolute()):
            raise SemanticError("invalid_index_manifest")
        try:
            _endpoint(record["endpoint"])
        except ValueError as exc:
            raise SemanticError("invalid_index_manifest") from exc
    for project, entry in value["entries"].items():
        if (not isinstance(entry, dict) or set(entry) != {"bank", "endpoint", "fingerprint", "count", "synced_at"}
                or not isinstance(entry["bank"], str) or entry["bank"] not in value["owned"]
                or value["owned"][entry["bank"]] != {"endpoint": entry["endpoint"], "project": project}
                or not isinstance(entry["fingerprint"], str) or not re.fullmatch(r"[0-9a-f]{64}", entry["fingerprint"])
                or isinstance(entry["count"], bool) or not isinstance(entry["count"], int) or entry["count"] < 0
                or not _finite_number(entry["synced_at"])):
            raise SemanticError("invalid_index_manifest")
    return value


def _pending(state):
    value = state.read("pending.json", {})
    if any(not isinstance(p, str) or not isinstance(mark, str) for p, mark in value.items()):
        raise SemanticError("invalid_pending_queue")
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise SemanticError("backend_redirect")


class Client:
    def __init__(self, endpoint, timeout_ms=DEFAULT_TIMEOUT_MS):
        self.endpoint = _endpoint(endpoint)
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ValueError("timeout_ms must be a positive integer")
        self.timeout = timeout_ms / 1000
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(self, method, path, body=None):
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not path.startswith("/v1/"):
            raise ValueError("invalid local API request")
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        if raw is not None and len(raw) > MAX_BYTES:
            raise SemanticError("request_too_large")
        request = urllib.request.Request(self.endpoint + path, data=raw, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise SemanticError("backend_not_found" if exc.code == 404 else "backend_unavailable") from exc
        except http.client.HTTPException as exc:
            raise SemanticError("backend_protocol_error") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise SemanticError("backend_unavailable") from exc
        if len(data) > MAX_BYTES:
            raise SemanticError("backend_response_too_large")
        try:
            value = json.loads(data)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise SemanticError("backend_protocol_error") from exc
        if not isinstance(value, dict):
            raise SemanticError("backend_protocol_error")
        return value

    @staticmethod
    def bank_path(bank):
        if not isinstance(bank, str) or not BANK_RE.fullmatch(bank):
            raise SemanticError("foreign_bank_rejected")
        return "/v1/default/banks/" + bank

    def seed(self, bank, sources):
        path = self.bank_path(bank)
        self.request("PUT", path, {"name": "BATON derived project index"})
        config = self.request("PATCH", path + "/config", {"updates": {
            "retain_extraction_mode": "chunks", "enable_observations": False}}).get("config", {})
        if not isinstance(config, dict) or config.get("retain_extraction_mode") != "chunks" or config.get("enable_observations") is not False:
            raise SemanticError("no_llm_configuration_unconfirmed")
        batch = []
        for source in sources:
            item = {"content": source["summary"], "document_id": "baton-" + source["id"],
                    "metadata": {"baton_source_id": source["id"]}}
            if len(json.dumps({"items": [item]}, ensure_ascii=False).encode()) > MAX_BYTES:
                raise SemanticError("source_too_large")
            if batch and len(json.dumps({"items": [*batch, item]}, ensure_ascii=False).encode()) > 256 * 1024:
                self._retain(path, batch)
                batch = []
            batch.append(item)
        if batch:
            self._retain(path, batch)

    def _retain(self, path, items):
        validate = getattr(self, 'before_retain', None)
        if validate is not None:
            validate()
        if self.request("POST", path + "/memories", {"items": items, "async": False}).get("success") is not True:
            raise SemanticError("retain_unconfirmed")

    def recall(self, bank, query):
        result = self.request("POST", self.bank_path(bank) + "/memories/recall",
                              {"query": query, "budget": "low", "max_tokens": 4096}).get("results")
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise SemanticError("backend_protocol_error")
        return result

    def delete(self, bank):
        try:
            if self.request("DELETE", self.bank_path(bank)).get("success") is not True:
                raise SemanticError("cleanup_unconfirmed")
        except SemanticError as exc:
            if str(exc) != "backend_not_found":
                raise  # A lost prior DELETE response may leave an already-absent bank.


def _sources(store, project, category=None, include_private=False):
    scope = str(project) if project is not None else None
    try:
        events = store.active_memories(project=project, include_private=include_private, strict=True)
    except (MemoryPortError, OSError, ValueError) as exc:
        # Service mode has no partial local truth to fall back to: an
        # unavailable or forbidden read must never look like an empty index.
        raise SemanticError("memory_source_unavailable") from exc
    eligible = {}
    for event in events:
        if (event.get("project") not in (None, scope) or event.get("kind") != "memory"
                or event.get("memory_status") != "active" or (event.get("private") and not include_private)
                or not store._memory_not_expired(event) or not isinstance(event.get("id"), str)
                or not isinstance(event.get("summary"), str) or not isinstance(event.get("memory_key"), str)):
            continue
        if category is None or event.get("category") == category:
            if event["id"] in eligible:
                raise SemanticError("memory_source_unavailable")
            eligible[event["id"]] = event
    return eligible


def _project_snapshot(snapshot, project):
    return sorted((e for e in snapshot.values() if e.get("project") == str(project)), key=lambda e: e["id"])


def _project_sources(store, project, *, require_history=False):
    sources = _project_snapshot(_sources(store, project), project)
    if require_history and not sources and not service_mode():
        # A never-used Git root can lack a log. A previously populated one
        # needs a readable history even when every memory has expired. Service
        # mode has no such log: its strict snapshot is the complete truth, so a
        # previously indexed project that expires everything is a real empty set.
        try:
            (project / ".agent-baton" / "events.jsonl").lstat()
        except OSError as exc:
            raise SemanticError("memory_source_unavailable") from exc
    return sources


def _gates(query, sources, semantic, evidence):
    proof = check_evidence(query, list(sources.values())) if semantic or evidence else None
    # Exact value/path proof is stronger than generic topic overlap; do not
    # veto a complete proof because a generic property word is absent in text.
    topic = check_topic(query, list(sources.values())) if semantic and not (proof and proof["applicable"]) else None
    permitted = set(sources)
    for gate in (proof, topic):
        if gate and gate["applicable"]:
            permitted &= set(gate["allowed_ids"])
    return proof, topic, permitted


def _result(memories, semantic, proof=None, topic=None, mode="lexical", reason=None,
            fallback=False, backend_skipped=True, rejected=0):
    ids = {event["id"] for event in memories}
    proofs = [p for p in (proof or {}).get("proofs", []) if p["source_id"] in ids]
    status = (proof or {}).get("status", "not_requested")
    if status == "supported" and not memories:
        status = "filtered_by_retrieval"
    return {"memories": memories, "retrieval": {"mode": mode, "reason": reason,
        "requested_semantic": semantic, "fallback": fallback, "backend_skipped": backend_skipped,
        "rejected_sources": rejected, "evidence_status": status,
        "topic_status": (topic or {}).get("status", "not_requested"), "proofs": proofs,
        "answer_sufficient": bool(memories and proof and proof["applicable"] and status == "supported")}}


def _fuse(lexical, semantic, limit):
    scores, first = {}, {}
    for ranking in (lexical, semantic):
        seen = set()
        for sid in ranking:
            if sid in seen:
                continue
            seen.add(sid)
            first.setdefault(sid, len(first))
            scores[sid] = scores.get(sid, 0) + 1 / (60 + len(seen))
    return sorted(scores, key=lambda sid: (-scores[sid], first[sid]))[:limit]


def _lexical_candidates(baseline, sources, permitted, topic, maximum):
    """Supplement opted-in global context locally; never index/vote it remotely.

    Preserve lexical ordering. Extras must pass the same gates and the stricter
    local-content coverage check, using only the caller's canonical snapshot.
    Applicable value/path proof has no topic diagnostics and cannot use extras.
    """
    ids = list(dict.fromkeys(e["id"] for e in baseline if e.get("id") in permitted))
    seen = set(ids)
    extras = [d for d in (topic or {}).get("diagnostics", [])
              if d.get("local_candidate") and d["source_id"] in permitted
              and d["source_id"] not in seen
              and sources[d["source_id"]].get("project") is None]
    extras.sort(key=lambda d: (-d["local_coverage"], -d["coverage"], d["source_id"]))
    ids.extend(d["source_id"] for d in extras)
    return [sources[sid] for sid in ids[:maximum]]


def _with_related(result, ranked, sources, maximum):
    """Discovery only. Never supply evidence or substitute text from a backend."""
    seen = {e['id'] for e in result['memories']}
    result['related'] = []
    for sid in ranked:
        if sid in seen or sid not in sources:
            continue
        event = sources[sid]
        seen.add(sid)
        result['related'].append({'source_id': sid, 'memory_key': event['memory_key'],
                                  'summary': event['summary'][:900], 'role': 'reference_only'})
        if len(result['related']) >= min(maximum, 5):
            break
    return result


def search(store, query="", project=None, category=None, limit=20, top_k=None,
           include_private=False, semantic=False, evidence=False, related=False, text3=False):
    if type(text3) is not bool or (text3 and (semantic or not project or not isinstance(query, str) or not query.strip())):
        raise ValueError('text3 requires a nonempty query, an explicit project and no --semantic')
    if text3:
        semantic = True
    if type(related) is not bool or (related and (not semantic or not project or not isinstance(query, str) or not query.strip())):
        raise ValueError('related requires a nonempty semantic query and project')
    result = _search(store, query, project, category, limit, top_k, include_private,
                     semantic, evidence, related, text3)
    if related:
        result.setdefault('related', [])
    return result


def _search(store, query, project, category, limit, top_k, include_private, semantic, evidence, related, text3):
    if type(semantic) is not bool or type(evidence) is not bool or type(include_private) is not bool:
        raise ValueError("semantic, evidence and include_private must be booleans")
    if semantic and include_private:
        raise ValueError("semantic retrieval cannot include private memories")
    maximum = top_k if top_k is not None else limit
    if not semantic and not evidence:
        baseline = store.recall(query, project=project, category=category, limit=limit,
                                top_k=top_k, include_private=include_private)
        return _result(baseline, False)  # No configuration or network access.
    if not isinstance(query, str) or len(query) > 8192:
        raise ValueError("enhanced query must be a string of at most 8192 characters")
    if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= 0:
        raise ValueError("limit must be a positive integer")
    canonical_project = store.project_root(project) if project is not None else None

    def candidates():
        # Store already ranks all lexical matches before slicing. Don't let a
        # rejected high-ranked hit consume a slot, or substitute proof for a hit.
        return store.recall(query, project=canonical_project, category=category,
                            limit=sys.maxsize if query.strip() else maximum,
                            include_private=include_private, strict=True)

    baseline = candidates()
    if not query.strip():
        return _result(baseline, semantic, reason="empty_query")
    snapshot = _sources(store, canonical_project, include_private=include_private)
    sources = {sid: event for sid, event in snapshot.items()
               if category is None or event.get("category") == category}
    # Exact identity is sufficient for retrieval relevance, even for stop-word
    # or one-character keys. It cannot bypass source validity or scalar proof.
    term = query.strip()
    if len(term) >= 2 and term.startswith("`") and term.endswith("`"):
        term = term[1:-1]
    matches = [e for e in sources.values() if e["memory_key"].casefold() == term.casefold()] if semantic else []
    if matches:
        proof = check_evidence(query, list(sources.values()))
        permitted = set(proof["allowed_ids"]) if proof["applicable"] else set(sources)
        exact = [e for e in matches if e["id"] in permitted]
        priority = {e["id"]: i for i, e in enumerate(baseline) if isinstance(e.get("id"), str)}
        exact.sort(key=lambda e: priority.get(e["id"], len(baseline)))
        return _result(exact[:maximum], True, proof, mode="lexical_gated",
                       reason="exact_key" if exact else "no_supported_sources")
    proof, topic, permitted = _gates(query, sources, semantic, evidence)
    if not semantic:
        lexical = _lexical_candidates(baseline, sources, permitted, None, maximum)
        return _result(lexical, False, proof, mode="lexical_gated")
    attempted = False
    rejected = 0
    try:
        if text3:
            from baton_text3 import Project
            if not permitted and not related:
                return _result([], True, proof, topic, 'lexical_gated', 'no_supported_sources')
            provider = Project(store, canonical_project)
            try:
                ranked, grant, attempted = provider.rank(query, snapshot, sources)
                fresh = candidates()
                current = _sources(store, canonical_project)
                provider.validate(grant)
            except OSError:
                raise SemanticError('text3_state_unavailable') from None
            if _digest(current) != _digest(snapshot):
                raise SemanticError('index_stale')
            return _combine(fresh, sources, ranked, maximum, proof, topic, permitted, related,
                            'text3', not attempted, 0)
        config = _load_config(store)
        if not config["enabled"]:
            raise SemanticError("semantic_disabled")
        if canonical_project is None:
            raise SemanticError("project_required")
        scope = str(canonical_project)
        if scope not in config["projects"]:
            raise SemanticError("project_not_enabled")
        if not permitted and not related:
            return _result([], True, proof, topic, "lexical_gated", "no_supported_sources")
        with State(store.root) as state:
            indexes = _indexes(state)
        entry = indexes["entries"].get(scope)
        if entry is None:
            raise SemanticError("index_missing")
        if entry["endpoint"] != config["endpoint"] or entry["fingerprint"] != _digest(_project_snapshot(snapshot, scope)):
            raise SemanticError("index_stale")
        client = Client(config["endpoint"], config["timeout_ms"])
        attempted = True
        results = client.recall(entry["bank"], query)
        # Read lexical candidates BEFORE the final canonical snapshot. A newer
        # Recall must never be combined with an older semantic source dictionary.
        fresh = candidates()
        # Never return pre-request versions after expiration/private replacement.
        if _load_config(store) != config:
            raise SemanticError("configuration_changed")
        with State(store.root) as state:
            published = _indexes(state)["entries"].get(scope)
        if published != entry:
            raise SemanticError("index_stale")
        snapshot = _sources(store, canonical_project)
        if entry["fingerprint"] != _digest(_project_snapshot(snapshot, scope)):
            raise SemanticError("index_stale")
        sources = {sid: event for sid, event in snapshot.items()
                   if category is None or event.get("category") == category}
        proof, topic, permitted = _gates(query, sources, True, True)
        scores = {}
        for result in results:
            metadata = result.get("metadata")
            sid = metadata.get("baton_source_id") if isinstance(metadata, dict) else None
            if not isinstance(sid, str) or sid not in sources or sources[sid].get("project") != scope:
                rejected += 1
                continue
            values = result.get("scores")
            score = values.get("final") if isinstance(values, dict) else None
            if not _finite_number(score):
                raise SemanticError("invalid_ranking_score")
            scores[sid] = max(scores.get(sid, -math.inf), score)
        ranked = sorted(scores, key=lambda sid: -scores[sid])
        return _combine(fresh, sources, ranked, maximum, proof, topic, permitted, related,
                        'hybrid', False, rejected)
    except SemanticError as exc:
        if str(exc) == "memory_source_unavailable":
            raise  # Never turn an incomplete local snapshot into a fallback.
        # Reload canonical events and gates on EVERY fallback; cached raw baseline
        # must not resurrect expired/private/replaced records after an HTTP call.
        fresh = candidates()
        sources = _sources(store, canonical_project, category)
        proof, topic, permitted = _gates(query, sources, True, True)
        lexical = _lexical_candidates(fresh, sources, permitted, topic, maximum)
        if text3 and str(exc) in ('text3_gateway_error', 'text3_request_failed', 'invalid_embedding_response', 'invalid_embedding'):
            attempted = True
        return _result(lexical, True, proof, topic, "lexical_gated", str(exc), True,
                       not attempted, rejected)


def _combine(fresh, sources, ranked, maximum, proof, topic, permitted, related, mode, skipped, rejected):
    lexical = _lexical_candidates(fresh, sources, permitted, topic, maximum)
    fused = _fuse([e['id'] for e in lexical], [sid for sid in ranked if sid in permitted], maximum)
    result = _result([sources[sid] for sid in fused], True, proof, topic, mode,
                     'no_supported_candidates' if not fused else None, backend_skipped=skipped, rejected=rejected)
    return _with_related(result, ranked, sources, maximum) if related else result


def queue_index(store, project, event_id=""):
    """Best effort local coalesced queue. Call AFTER truth commit; never HTTP."""
    if project is None:
        return
    config = _load_config(store)
    scope = str(project)
    if not config["enabled"] or scope not in config["projects"]:
        return
    with State(store.root) as state, state.lock():
        current = _config(state.read("config.json", DEFAULT_CONFIG))
        if current != config:
            return
        indexes = _indexes(state)
        if scope in indexes["cleared"] and scope not in indexes["entries"]:
            return  # Only explicit sync can resume a cleared index.
        pending = _pending(state)
        pending[scope] = event_id or uuid.uuid4().hex
        state.write("pending.json", pending)


def _cleanup(store, bank, record):
    """Only manifests proving local ownership can authorize a bank DELETE."""
    with State(store.root) as state, state.lock():
        indexes = _indexes(state)
        if indexes["owned"].get(bank) != record or any(e["bank"] == bank for e in indexes["entries"].values()):
            return False
    try:
        Client(record["endpoint"], 30000).delete(bank)
    except SemanticError:
        return False
    with State(store.root) as state, state.lock():
        indexes = _indexes(state)
        if indexes["owned"].get(bank) == record:
            indexes["owned"].pop(bank)
            state.write("indexes.json", indexes)
    return True


def _mutable_symlink(path):
    return path.is_symlink() and (os.getuid() == 0 or path.lstat().st_uid != 0
                                  or os.access(path.parent, os.W_OK))


def _destructive_path(project):
    """Inspect original components before any lexical '..' removal.

    A mutable parent link followed by '..' is ambiguous as a recorded identity.
    Even immutable system links cannot themselves be popped lexically, though
    unchanged system prefixes remain usable for ordinary temp-directory paths.
    """
    raw = pathlib.Path(project).expanduser()
    if not raw.is_absolute():
        raw = pathlib.Path.cwd() / raw
    prefix, mutable_link = pathlib.Path(raw.anchor), False
    for part in raw.parts[1:]:
        if part == "..":
            if mutable_link or prefix.is_symlink():
                raise SemanticError("unrecorded_project_symlink")
            prefix = prefix.parent
        else:
            prefix = prefix / part
            mutable_link = mutable_link or _mutable_symlink(prefix)
    return pathlib.Path(os.path.abspath(raw))


def _management_project(store, action, project, enabled=None):
    """Revocation/cleanup can address recorded identities without a live repo.

    Match the stored path before following its final component: a moved project
    may have been replaced by a symlink to another authorized workspace.
    Unrecorded paths, activation and indexing still require a real Git project.
    """
    if project is None:
        return None
    if action == "clear" or (action == "configure" and enabled is False):
        absolute = _destructive_path(project)
        # Keep immutable system prefixes (e.g. macOS temp aliases) usable, but
        # never resolve a user-controlled parent link into another identity.
        unsafe_parent = any(_mutable_symlink(parent) for parent in reversed(absolute.parents))
        candidates = [absolute] if unsafe_parent else [absolute, absolute.parent.resolve() / absolute.name]
        with State(store.root) as state:
            config = _config(state.read("config.json", DEFAULT_CONFIG))
            known = set(config["projects"])
            # Config alone suffices to revoke an authorization. Cleanup still
            # validates the entire ownership manifest before issuing a DELETE.
            if not any(str(candidate) in known for candidate in candidates):
                indexes = _indexes(state)
                known.update(indexes["entries"])
                known.update(record["project"] for record in indexes["owned"].values())
                known.update(indexes["cleared"])
        for candidate in candidates:
            if str(candidate) in known:
                return candidate
        if unsafe_parent or absolute.is_symlink():
            raise SemanticError("unrecorded_project_symlink")
    return store.project_root(project)


def _manage(store, action, project=None, endpoint=None, enabled=None, timeout_ms=None, *, reconcile=False):
    if action not in {"status", "configure", "sync", "clear"}:
        raise ValueError("unknown semantic management action")
    if action != "configure" and any(value is not None for value in (endpoint, enabled, timeout_ms)):
        raise ValueError("endpoint, enable/disable and timeout-ms are configure-only")
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("enabled must be a boolean")
    # Sync/clear have already pinned this identity before taking the project lock.
    canonical = project if action in {"sync", "clear"} else _management_project(store, action, project, enabled)
    scope = str(canonical) if canonical is not None else None
    if action in {"sync", "clear"} and scope is None:
        raise ValueError("semantic sync/clear requires an explicit project")
    if action == "configure":
        with State(store.root, create=True) as state, state.lock():
            config = _config(state.read("config.json", DEFAULT_CONFIG))
            config = json.loads(json.dumps(config))
            if endpoint is not None:
                config["endpoint"] = _endpoint(endpoint)
            if timeout_ms is not None:
                config["timeout_ms"] = timeout_ms
            if enabled is not None:
                if scope is None:
                    config["enabled"] = enabled
                elif enabled:
                    config["enabled"] = True
                    config["projects"] = sorted(set([*config["projects"], scope]))
                else:
                    config["projects"] = [p for p in config["projects"] if p != scope]
            _config(config)
            state.write("config.json", config)
    config = _load_config(store)
    if action == "status" or action == "configure":
        with State(store.root) as state:
            indexes, pending = _indexes(state), _pending(state)
        entry = indexes["entries"].get(scope) if scope else None
        return {"action": action, **config, "project": scope, "index": entry,
                "pending": sorted(pending), "cleanup_pending": len(indexes["owned"]) - len(indexes["entries"])}
    if action == "clear":
        with State(store.root) as state, state.lock():
            indexes = _indexes(state)
            indexes["cleared"] = sorted(set([*indexes["cleared"], scope]))
            indexes["entries"].pop(scope, None)
            records = {bank: record for bank, record in indexes["owned"].items() if record["project"] == scope}
            pending = _pending(state)
            pending.pop(scope, None)
            state.write("indexes.json", indexes)
            state.write("pending.json", pending)
        deleted = sum(_cleanup(store, bank, record) for bank, record in records.items())
        return {"action": action, **config, "project": scope, "deleted_banks": deleted,
                "cleanup_pending": len(records) - deleted, "success": deleted == len(records)}
    if not config["enabled"] or scope not in config["projects"]:
        raise SemanticError("project_not_enabled")
    # The project lock serializes this check with clear. In legacy manifests
    # a historical clear may coexist with a subsequent explicit publication.
    with State(store.root) as state:
        indexes = _indexes(state)
        previous = indexes["entries"].get(scope)
        if reconcile and previous is None and scope in indexes["cleared"]:
            return None
        queued = scope in _pending(state)
    if reconcile and store.project_root(canonical) != canonical:
        raise SemanticError("project_identity_changed")
    require_history = queued or bool(previous and previous["count"])
    sources = _project_sources(store, canonical, require_history=require_history)
    fingerprint = _digest(sources)
    if reconcile and not queued:
        if previous is None and not sources:
            return None
        if previous and previous["endpoint"] == config["endpoint"] and previous["fingerprint"] == fingerprint:
            return None
    bank = "baton-index-" + uuid.uuid4().hex
    record = {"endpoint": config["endpoint"], "project": scope}
    with State(store.root) as state, state.lock():
        if _config(state.read("config.json", DEFAULT_CONFIG)) != config:
            raise SemanticError("configuration_changed")
        # Invalid local bookkeeping must fail before creating a remote bank.
        _pending(state)
        indexes = _indexes(state)
        previous = indexes["entries"].get(scope)
        if bank in indexes["owned"]:
            raise SemanticError("index_generation_collision")
        indexes["owned"][bank] = record  # Record before PUT can partially succeed.
        state.write("indexes.json", indexes)
    queue_cleanup_pending = publication_warning = False
    try:
        def validate_batch():
            with State(store.root) as state, state.lock():
                if _config(state.read("config.json", DEFAULT_CONFIG)) != config:
                    raise SemanticError("configuration_changed")
            if store.project_root(canonical) != canonical:
                raise SemanticError("project_identity_changed")
            if _digest(_project_sources(store, canonical, require_history=require_history)) != fingerprint:
                raise SemanticError("source_changed_during_sync")
            # Recheck after source I/O, then release the shared lock before HTTP.
            with State(store.root) as state, state.lock():
                if _config(state.read("config.json", DEFAULT_CONFIG)) != config:
                    raise SemanticError("configuration_changed")

        client = Client(config["endpoint"], 30000)
        client.before_retain = validate_batch
        client.seed(bank, sources)
        with State(store.root) as state, state.lock():
            if _config(state.read("config.json", DEFAULT_CONFIG)) != config:
                raise SemanticError("configuration_changed")
            indexes = _indexes(state)
            if _digest(_project_sources(store, canonical, require_history=require_history)) != fingerprint:
                raise SemanticError("source_changed_during_sync")
            if indexes["entries"].get(scope) != previous:
                raise SemanticError("concurrent_sync")
            # Validate the latest queue BEFORE the manifest's commit point.
            pending = _pending(state)
            entry = {"bank": bank, "endpoint": config["endpoint"], "fingerprint": fingerprint,
                     "count": len(sources), "synced_at": time.time()}
            indexes["entries"][scope] = entry
            if scope in indexes["cleared"]:
                indexes["cleared"].remove(scope)
            try:
                state.write("indexes.json", indexes)
            except (OSError, SemanticError):
                # replace() may already have published the pointer before a
                # directory fsync fails. Report that visible outcome explicitly.
                if _indexes(state)["entries"].get(scope) != entry:
                    raise
                publication_warning = True
            # Publication has committed. Bookkeeping failure is maintenance work,
            # not an aborted sync; keep the marker for an explicit later retry.
            pending.pop(scope, None)
            try:
                state.write("pending.json", pending)
            except (OSError, SemanticError):
                queue_cleanup_pending = True
            retired = {b: r for b, r in indexes["owned"].items() if r["project"] == scope and b != bank}
    except BaseException:
        try:
            _cleanup(store, bank, record)
        except (OSError, SemanticError):
            pass  # Retained ownership allows cleanup retry without masking failure.
        raise
    cleaned = 0
    for retired_bank, retired_record in retired.items():
        try:
            cleaned += bool(_cleanup(store, retired_bank, retired_record))
        except (OSError, SemanticError):
            pass  # A published generation remains successful; ownership is kept.
    return {"action": action, **config, "project": scope, "index": entry,
            "success": True, "cleanup_pending": len(retired) - cleaned,
            "queue_cleanup_pending": queue_cleanup_pending, "publication_warning": publication_warning}


def manage(store, action, project=None, endpoint=None, enabled=None, timeout_ms=None, *, reconcile=False):
    """Serialize project sync/clear separately from short queue/config locks.

    A worker reconciliation returns None when no publication is needed.
    """
    if action not in {"sync", "clear"}:
        return _manage(store, action, project, endpoint, enabled, timeout_ms)
    if project is None:
        raise ValueError("semantic sync/clear requires an explicit project")
    if any(value is not None for value in (endpoint, enabled, timeout_ms)):
        raise ValueError("endpoint, enable/disable and timeout-ms are configure-only")
    # Worker names are recorded identities. Lock the recorded name and check
    # for a clear before following any possibly moved workspace.
    canonical = pathlib.Path(project) if reconcile else _management_project(store, action, project)
    with State(store.root) as state:
        if state.fd is None:
            if action == "clear":
                return {"action": action, **_load_config(store), "project": str(canonical),
                        "deleted_banks": 0, "cleanup_pending": 0, "success": True}
            raise SemanticError("project_not_enabled")
        name = ".sync-" + hashlib.sha256(str(canonical).encode()).hexdigest() + ".lock"
        with state.lock(name):
            return _manage(store, action, canonical, reconcile=reconcile)

"""Explicitly authorized, disposable per-project Magpie vectors. No scheduler."""
import base64
import http.client
import json
import math
import os
import re
import struct
import uuid

from baton_semantic import (State, SemanticError, _destructive_path, _mutable_symlink, _digest, _finite_number,
                            _project_sources, _project_snapshot)

MODEL = 'aihubmix/text-embedding-3-small'
DIM = 1536
VERSION = 1
MAX_SOURCES = 768
# Heuristic for this specific model, never a confidence score or evidence.
MIN_QUERY_COSINE = 0.45
FORMAT = struct.Struct('<1536f')
ACCOUNTING = ('requests', 'reported_tokens', 'failures')
# A 24-input batch has at most 192 KiB of source text. A million reported
# tokens is already above its possible input usage; counters saturate at 2^53-1.
MAX_REQUEST_TOKENS = 1_000_000
MAX_COUNTER = 2 ** 53 - 1


class VectorState(State):
    # Larger than ordinary semantic metadata; a float32 vector is 8 KiB in base64.
    max_bytes = 8 * 1024 * 1024


def _unit(v):
    if not isinstance(v, (tuple, list)) or len(v) != DIM or not all(map(_finite_number, v)):
        raise SemanticError('invalid_embedding')
    length = math.hypot(*v)
    if not length or not math.isfinite(length):
        raise SemanticError('invalid_embedding')
    return tuple(x / length for x in v)


def _embed(texts, timeout):
    conn = http.client.HTTPConnection('127.0.0.1', 3425, timeout=timeout)
    try:
        body = json.dumps({'model': MODEL, 'input': texts, 'encoding_format': 'float'}).encode()
        conn.request('POST', '/v1/embeddings', body,
                     {'Authorization': 'Bearer magpie', 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise SemanticError('text3_gateway_error')
        raw = response.read(2 ** 21 + 1)
        if len(raw) > 2 ** 21:
            raise SemanticError('invalid_embedding_response')
        payload = json.loads(raw)
        items = payload['data']
        tokens = payload['usage']['total_tokens']
        if (payload['model'] not in (MODEL, MODEL.split('/')[1]) or type(tokens) is not int
                or not 0 <= tokens <= MAX_REQUEST_TOKENS or not isinstance(items, list) or len(items) != len(texts)
                or any(type(x['index']) is not int for x in items)):
            raise SemanticError('invalid_embedding_response')
        items.sort(key=lambda x: x['index'])
        if [x['index'] for x in items] != list(range(len(texts))):
            raise SemanticError('invalid_embedding_response')
        return [_unit(x['embedding']) for x in items], tokens
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError,
            OverflowError, RecursionError):
        raise SemanticError('text3_request_failed') from None
    finally:
        conn.close()


def _decode(value):
    try:
        return _unit(FORMAT.unpack(base64.b64decode(value, validate=True)))
    except (ValueError, TypeError, struct.error):
        raise SemanticError('invalid_embedding_cache') from None


def _similarity(left, right):
    if hasattr(math, 'sumprod'):
        return math.sumprod(left, right)
    return sum(a * b for a, b in zip(left, right))


def _key(event):
    return _digest([VERSION, MODEL, event['summary']])


def _neighbors(events, vectors):
    # This graph is a review queue, not a truth or equivalence relation.
    rows = [(e['id'], vectors[_key(e)]) for e in events]
    edges = {sid: [] for sid, _ in rows}
    for i, (left, x) in enumerate(rows):
        for right, y in rows[i + 1:]:
            score = round(_similarity(x, y), 5)
            if score >= 0.50:
                edges[left].append((right, score))
                edges[right].append((left, score))
    return {sid: sorted(items, key=lambda pair: (-pair[1], pair[0]))[:3]
            for sid, items in edges.items()}


def _hint(left, right):
    numbers = r'\d+(?:\.\d+)?'
    negation = r"\b(?:no|not|never|cannot|without|forbidden|disabled)\b|n't\b|不|禁止|不得|无需|无须"
    if (re.findall(numbers, left) != re.findall(numbers, right) or
            bool(re.search(negation, left, re.I)) != bool(re.search(negation, right, re.I))):
        return 'check_difference'
    return 'possible_duplicate_or_related'


class Project:
    def __init__(self, store, project, *, recorded=False):
        self.store = store
        self.recorded = recorded
        if recorded:
            # Match a stored identity before following its final component or
            # mutable parent links. Reuse the Hindsight guard for symlink + '..'.
            path = _destructive_path(project)
            unsafe_parent = any(_mutable_symlink(parent) for parent in path.parents)
            candidates = [path] if unsafe_parent else [path, path.parent.resolve() / path.name]
            self.path = None
            with VectorState(store.root) as state:
                for candidate in candidates:
                    identity = {'version': VERSION, 'model': MODEL, 'project': str(candidate)}
                    if state.read('text3-' + _digest(identity) + '.json', {}):
                        self.path = candidate
                        break
            if self.path is None:
                if unsafe_parent or path.is_symlink():
                    raise SemanticError('unrecorded_project_symlink')
                self.path = store.project_root(project)
        else:
            self.path = store.project_root(project)
        self.identity = {'version': VERSION, 'model': MODEL, 'project': str(self.path)}
        self.prefix = 'text3-' + _digest(self.identity)
        self.config = self.prefix + '.json'
        self.cache = self.prefix + '-vectors.json'
        self.links = self.prefix + '-links.json'

    def _config(self, state):
        cfg = state.read(self.config, {})
        if not cfg:
            return dict(self.identity, grant=None, **dict.fromkeys(ACCOUNTING, 0))
        grant = cfg.get('grant')
        if (any(cfg.get(k) != v for k, v in self.identity.items()) or 'grant' not in cfg
                or (grant is not None and (not isinstance(grant, str) or len(grant) != 32))
                or any(type(cfg.get(k)) is not int or cfg[k] < 0 for k in ACCOUNTING)):
            raise SemanticError('invalid_text3_config')
        # Repair legacy oversized accounting in memory, without blocking revoke.
        # The next state write persists the bounded values; status remains read-only.
        for key in ACCOUNTING:
            cfg[key] = min(cfg[key], MAX_COUNTER)
        return cfg

    def _live(self):
        if self.recorded or self.store.project_root(self.path) != self.path:
            raise SemanticError('project_identity_changed')

    def _authorized(self, state, expected=None):
        cfg = self._config(state)
        if not cfg['grant'] or (expected is not None and expected != cfg['grant']):
            raise SemanticError('text3_not_authorized')
        return cfg

    def status(self):
        with VectorState(self.store.root) as state:
            cfg = self._config(state)
            grant = cfg.pop('grant')
            index = state.read(self.links, {}) if grant else {}
            return dict(cfg, enabled=bool(grant), dimensions=DIM,
                        indexed=index.get('count', 0) if index.get('grant') == grant else 0,
                        accounting_saturated=any(cfg[k] == MAX_COUNTER for k in ACCOUNTING),
                        estimated_usd=round(cfg['reported_tokens'] / 5_000_000, 8))

    def configure(self, *, allow_export):
        if type(allow_export) is not bool:
            raise ValueError('explicit authorization required')
        if allow_export:
            self._live()
        with VectorState(self.store.root, create=True) as state, state.lock():
            cfg = self._config(state)
            cfg['grant'] = (cfg['grant'] or uuid.uuid4().hex) if allow_export else None
            state.write(self.config, cfg)
            if not allow_export:
                for name in (self.cache, self.links):
                    try:
                        os.unlink(name, dir_fd=state.fd)
                    except FileNotFoundError:
                        pass
                os.fsync(state.fd)
        return self.status()

    def _request(self, state, grant, texts, timeout):
        if any(self.store._redact_unbounded(text) != text for text in texts):
            raise SemanticError('text3_sensitive_input')
        # Never hold the shared state lock during gateway I/O. Revocation stops
        # subsequent batches and prevents publication of an in-flight response.
        with state.lock():
            cfg = self._authorized(state, grant)
            cfg['requests'] = min(cfg['requests'] + 1, MAX_COUNTER)
            state.write(self.config, cfg)
        tokens = None
        try:
            vectors, tokens = _embed(texts, timeout)
        finally:
            with state.lock():
                cfg = self._config(state)
                if tokens is None:
                    cfg['failures'] = min(cfg['failures'] + 1, MAX_COUNTER)
                else:
                    cfg['reported_tokens'] = min(cfg['reported_tokens'] + tokens, MAX_COUNTER)
                state.write(self.config, cfg)
        self._authorized(state, grant)
        return vectors

    def sync(self):
        self._live()
        with VectorState(self.store.root) as state:
            self._authorized(state)
            with state.lock('.sync-' + _digest(self.prefix) + '.lock'):
                grant = self._authorized(state)['grant']
                old = state.read(self.cache, {})
                previous = old.get('vectors', {}) if old.get('grant') == grant else {}
                if not isinstance(previous, dict):
                    raise SemanticError('invalid_embedding_cache')
                events = _project_sources(self.store, self.path, require_history=bool(previous))
                fingerprint = _digest(events)
                if len(events) > MAX_SOURCES or any(len(e['summary'].encode()) > 8000 for e in events):
                    raise SemanticError('text3_input_limit')
                texts = {_key(e): e['summary'] for e in events}
                vectors = {k: _decode(previous[k]) for k in texts if k in previous}
                missing = [k for k in texts if k not in vectors]

                def validate():
                    if (self.store.project_root(self.path) != self.path or
                            _digest(_project_sources(self.store, self.path)) != fingerprint):
                        raise SemanticError('source_changed_during_sync')

                for start in range(0, len(missing), 24):
                    batch = missing[start:start + 24]
                    validate()
                    values = self._request(state, grant, [texts[k] for k in batch], 15)
                    vectors.update(zip(batch, values, strict=True))
                links = state.read(self.links, {})
                if (not missing and old.get('fingerprint') == fingerprint and links.get('grant') == grant
                        and links.get('fingerprint') == fingerprint and 'edges' in links):
                    self._authorized(state, grant)
                    return {'indexed': len(events), 'embedded': 0, 'reused': len(texts)}
                packed = {k: base64.b64encode(FORMAT.pack(*v)).decode() for k, v in vectors.items()}
                meta = dict(grant=grant, fingerprint=fingerprint, count=len(events))
                edges = _neighbors(events, vectors)
                validate()
                with state.lock():
                    self._authorized(state, grant)
                    state.write(self.cache, dict(meta, vectors=packed))
                    state.write(self.links, dict(meta, edges=edges))
                return {'indexed': len(events), 'embedded': len(missing), 'reused': len(texts) - len(missing)}

    def rank(self, query, snapshot, sources):
        self._live()
        if len(query.encode()) > 8000:
            raise SemanticError('text3_input_limit')
        events = _project_snapshot(snapshot, self.path)
        fingerprint = _digest(events)
        with VectorState(self.store.root) as state:
            grant = self._authorized(state)['grant']
            index = state.read(self.cache, {})
            if index.get('grant') != grant or index.get('fingerprint') != fingerprint:
                raise SemanticError('text3_index_stale')
            vectors = index.get('vectors')
            if not isinstance(vectors, dict) or set(vectors) != {_key(e) for e in events}:
                raise SemanticError('invalid_embedding_cache')
            docs = {e['id']: _decode(vectors[_key(e)]) for e in events if e['id'] in sources}
            if not docs:
                return [], grant, False
            needle, = self._request(state, grant, [query], 3)
            scores = {sid: _similarity(needle, value) for sid, value in docs.items()}
            matches = (sid for sid in scores if scores[sid] >= MIN_QUERY_COSINE)
            return sorted(matches, key=lambda sid: -scores[sid])[:20], grant, True

    def validate(self, grant):
        with VectorState(self.store.root) as state:
            self._authorized(state, grant)

    def _graph(self):
        self._live()
        with State(self.store.root) as state:
            grant = self._authorized(state)['grant']
            graph = state.read(self.links, {})
            events = _project_sources(self.store, self.path)
            if graph.get('grant') != grant or graph.get('fingerprint') != _digest(events):
                raise SemanticError('text3_index_stale')
            sources = {e['id']: e for e in events}
            edges = graph.get('edges')
            if not isinstance(edges, dict) or set(edges) != set(sources):
                raise SemanticError('invalid_text3_graph')
            for sid, items in edges.items():
                if not isinstance(items, list) or len(items) > 3:
                    raise SemanticError('invalid_text3_graph')
                for item in items:
                    if (not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
                            or item[0] not in sources or item[0] == sid or not _finite_number(item[1])
                            or not 0.5 <= item[1] <= 1):
                        raise SemanticError('invalid_text3_graph')
            self._authorized(state, grant)
            return sources, edges

    def review(self):
        sources, edges = self._graph()
        # Keep local neighborhoods separate: A~B and B~C do not imply A~C.
        groups = []
        for sid, items in edges.items():
            if not items:
                continue
            anchor = sources[sid]
            candidates = [{'source_id': other, 'key': sources[other]['memory_key'],
                           'similarity': score, 'hint': _hint(anchor['summary'], sources[other]['summary'])}
                          for other, score in items]
            groups.append({'source_id': sid, 'key': anchor['memory_key'], 'candidates': candidates})
        return {'groups': groups, 'role': 'review_only', 'model_writeback': False}

    def suggestions(self, seeds, *, handoff=None):
        sources, edges = self._graph()
        if handoff is not None:
            from baton_core import canon_tool_name
            session = handoff.get('session_id')
            if not session or not isinstance(handoff.get('tool'), str):
                return []
            sender = canon_tool_name(handoff['tool'])
            if not sender:
                return []
            seeds = [sid for sid, event in sources.items()
                     if event.get('source_session') == session and canon_tool_name(event.get('tool')) == sender]
        seen = set(seeds)
        candidates = {}
        for sid in seeds:
            for other, score in edges.get(sid, []):
                if other not in seen:
                    candidates[other] = max(score, candidates.get(other, 0))
        return [{'role': 'reference_only', 'source_id': sid, 'memory_key': sources[sid]['memory_key'],
                 'summary': sources[sid]['summary'][:300]}
                for sid in sorted(candidates, key=lambda k: (-candidates[k], k))[:2]]


def local_suggestions(store, project, seeds=(), *, handoff=None):
    if not project or (not seeds and not handoff):
        return []
    try:
        return Project(store, project).suggestions(seeds, handoff=handoff)
    except (SemanticError, ValueError, OSError):
        return []

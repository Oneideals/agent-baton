#!/usr/bin/env python3
"""Offline replay of synthetic embedding contrasts. No real memory or model requests."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from baton_core import Store
from baton_semantic import search
import baton_text3 as t3

FIXTURE = ROOT / 'tests/fixtures/embedding_contrasts.txt'
CHECKSUM = '9cc078bb0c819e956afb9f03a062a85b7154951646807f81a834ef1f39e67cd8'


def load_vectors(file, texts):
    table = {}
    for line in file.read_text(encoding='utf-8').splitlines():
        row = json.loads(line)
        for index, vector in zip(row['ids'], row['v'], strict=True):
            if type(index) is not int or not 0 <= index < len(texts) or texts[index] in table:
                raise ValueError('duplicate or invalid vector index')
            table[texts[index]] = t3._unit(vector)
    if len(table) != len(texts):
        raise ValueError('incomplete replay')
    return table


def evaluate(folder, vectors, contrasts, negatives):
    root = folder / 'state'
    store = Store(root)
    metrics = {}

    def offline(texts, timeout):
        return [vectors[text] for text in texts], 0

    def pool(name, docs, queries):
        path = folder / name
        subprocess.run(['git', 'init', '-q', str(path)], check=True)
        for key, summary in docs.items():
            store.remember('test', key, 'lesson', summary, project=path)
        project = t3.Project(store, path)
        project.configure(allow_export=True)
        project.sync()
        for label, query, expected in queries:
            result = search(store, query, project=path, text3=True, related=True, top_k=5)
            if result['retrieval']['fallback']:
                raise RuntimeError('invalid replay: unexpected fallback')
            regular = {item['memory_key'] for item in result['memories']}
            related = {item['memory_key'] for item in result['related']}
            score = metrics.setdefault(label, dict(queries=0, regular_hits=0, additional_hits=0,
                                                   regular_nonempty=0, related_nonempty=0,
                                                   unrelated_references=0, sufficient=0))
            score['queries'] += 1
            score['regular_hits'] += expected in regular
            score['additional_hits'] += expected in related and expected not in regular
            score['regular_nonempty'] += bool(regular)
            score['related_nonempty'] += bool(related)
            score['unrelated_references'] += len(related - {expected})
            score['sufficient'] += result['retrieval']['answer_sufficient']

    docs = {f'n{i:02}-{j}': row[j] for i, row in enumerate(contrasts) for j in (0, 3)}
    questions = [(label, row[j], f'n{i:02}-0') for i, row in enumerate(contrasts)
                 for j, label in [(4, 'same_language'), (5, 'cross_language')]]
    with patch.object(t3, '_embed', side_effect=offline), patch('socket.socket.connect', side_effect=AssertionError('offline only')):
        pool('positive', docs, questions)
        for case in negatives:
            distractors = {s['id']: s['summary'] for s in case['sources']}
            pool(case['id'], {**docs, **distractors}, [('no_answer', case['query'], None)])
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vectors', type=Path, required=True, help='96 frozen inputs in JSONL batches with ids and v')
    parser.add_argument('--general-vectors', type=Path, help='original general query replay with entries by source/query ID')
    args = parser.parse_args()
    if hashlib.sha256(FIXTURE.read_bytes()).hexdigest() != CHECKSUM:
        raise ValueError('contrast fixture changed')
    contrasts = [line.split('|') for line in FIXTURE.read_text(encoding='utf-8').splitlines()]
    vectors = load_vectors(args.vectors, [text for row in contrasts for text in row])
    negatives = []
    if args.general_vectors:
        prior = json.loads(args.general_vectors.read_text())
        if prior['model'] != t3.MODEL:
            raise ValueError('wrong model')
        lookup = {r['id']: r for r in prior['entries']}
        cases = json.loads((ROOT / 'tests/fixtures/general_query_independent.json').read_text())['cases']
        negatives = [c for c in cases if not c['relevant_ids']]
        for case in negatives:
            for item in [case, *case['sources']]:
                entry = lookup[item['id']]
                text = item.get('summary') or item['query']
                if entry['text'] != text and not ('summary' in item and entry['text'].startswith(text + ' (happened in ')):
                    raise ValueError('fixture mismatch')
                vectors[text] = t3._unit(entry['vector'])
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'HOME': tmp, 'GIT_CONFIG_NOSYSTEM': '1'}):
        for var in ('AGENT_BATON_HOME', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE'):
            os.environ.pop(var, None)
        print(json.dumps(evaluate(Path(tmp).resolve(), vectors, contrasts, negatives), indent=2))


if __name__ == '__main__':
    main()

"""No actual HTTP, user memory, or credentials."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import baton_semantic as semantic
import baton_text3 as t3
from baton_core import Store


class Text3Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.path = self.base / 'project'
        subprocess.run(['git', 'init', '-q', str(self.path)], check=True)
        self.store = Store(self.base / 'state')
        self.provider = t3.Project(self.store, self.path)
        self.sent = []
        self.effect = None
        # Patch only text3's view of http.client.  Patching the shared module
        # attribute would also replace the connection class urllib uses for the
        # loopback Memory API v1, which these tests exercise through Store.
        fake = patch.object(t3, "http", new=SimpleNamespace(
            client=SimpleNamespace(
                HTTPConnection=MagicMock(), HTTPException=http.client.HTTPException,
            ),
        ))
        self.connection = fake.start().client.HTTPConnection
        self.addCleanup(fake.stop)
        self.conn = self.connection.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.side_effect = self.reply

    def reply(self, limit):
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ('POST', '/v1/embeddings'))
        body = json.loads(body)
        texts = body['input']
        self.assertEqual(body['model'], t3.MODEL)
        self.sent.append(texts)
        data = [{'index': i, 'embedding': [1, int('other' in s)] + [0] * 1534}
                for i, s in reversed(list(enumerate(texts)))]
        if self.effect:
            self.effect(data)
        return json.dumps({'model': t3.MODEL, 'data': data, 'usage': {'total_tokens': len(texts)}}).encode()

    def remember(self, key, text, **kwargs):
        return self.store.remember('test', key, 'lesson', text, project=self.path, **kwargs)

    def enable(self):
        self.provider.configure(allow_export=True)

    def search(self, q='What is the Redis timeout?', **kw):
        return semantic.search(self.store, q, project=self.path, text3=True, related=True, **kw)

    def test_opt_in_and_incremental_cache(self):
        self.assertFalse(self.provider.status()['enabled'])
        self.assertFalse((self.store.root / 'semantic').exists())
        self.assertEqual(self.search()['retrieval']['reason'], 'text3_not_authorized')
        with self.assertRaises(t3.SemanticError):
            self.provider.sync()
        self.enable()
        self.store.remember('test', 'global', 'lesson', 'global')
        self.remember('a', 'version one')
        self.remember('a', 'version two')
        self.remember('b', 'version two')
        self.remember('c', 'secret', private=True)
        self.remember('d', 'expired', expires_at='2000-01-01T00:00:00Z')
        self.assertEqual(self.search()['retrieval']['reason'], 'text3_index_stale')
        self.connection.assert_not_called()
        self.assertEqual(self.provider.sync(), {'indexed': 2, 'embedded': 1, 'reused': 0})
        self.assertEqual(self.provider.sync()['embedded'], 0)
        self.remember('a', 'other')
        self.assertEqual(self.provider.sync()['reused'], 1)
        self.assertEqual(self.sent, [['version two'], ['other']])
        self.assertEqual(self.search()['related'][0]['memory_key'], 'b')
        self.assertEqual(self.provider.status()['reported_tokens'], 3)
        self.assertEqual(self.connection.call_args.args, ('127.0.0.1', 3425))
        self.assertEqual(self.connection.call_args.kwargs['timeout'], 3)
        for p in (self.store.root / 'semantic').glob('text3-*.json'):
            self.assertNotIn('version two', p.read_text())
            self.assertNotIn('What is', p.read_text())
            self.assertEqual(p.stat().st_mode & 0o077, 0)
        self.provider.configure(allow_export=False)
        self.assertFalse((self.store.root / 'semantic' / self.provider.cache).exists())
        self.assertEqual(self.search()['related'], [])

    def test_exact_key_private_and_invalid_requests_do_not_export(self):
        self.enable()
        self.remember('invoice', 'original')
        self.assertEqual(self.search('invoice')['retrieval']['reason'], 'exact_key')
        for kw in ({'include_private': True}, {'semantic': True}, {'text3': 'true'}):
            with self.assertRaises(ValueError):
                semantic.search(self.store, 'q', project=self.path, **{'text3': True, **kw})
        self.connection.assert_not_called()

    def test_post_request_source_replacement_and_revocation(self):
        self.enable()
        self.remember('timeout', 'Postgres timeout=9s.')
        self.provider.sync()
        self.effect = lambda _: self.remember('timeout', 'private', private=True)
        result = self.search()
        self.assertEqual(result['retrieval']['reason'], 'index_stale')
        self.assertEqual(result['related'], [])
        self.assertNotIn('Postgres', json.dumps(result))
        # A new public key gives the next sync real work.  Re-publishing the
        # privatized key as public is refused by the port (explicit visibility
        # change required), so the test does not depend on that transition.
        self.remember('timeout-public', 'new')
        self.effect = lambda _: self.provider.configure(allow_export=False)
        with self.assertRaisesRegex(t3.SemanticError, 'not_authorized'):
            self.provider.sync()
        self.assertFalse(self.provider.status()['enabled'])

    def test_partial_batch_revocation_blocks_second_request(self):
        self.enable()
        for i in range(25):
            self.remember(f'item{i}', f'document {i}')
        self.effect = lambda _: self.provider.configure(allow_export=False)
        with self.assertRaisesRegex(t3.SemanticError, 'not_authorized'):
            self.provider.sync()
        self.assertEqual(list(map(len, self.sent)), [24])
        self.assertEqual(self.provider.status()['indexed'], 0)
        self.assertFalse((self.store.root / 'semantic' / self.provider.cache).exists())

    def test_known_credential_and_damaged_cache_never_trigger_query_export(self):
        self.enable()
        self.remember('record', 'one')
        self.provider.sync()
        result = self.search('Authorization: Bearer ' + 'x' * 32)
        self.assertEqual(result['retrieval']['reason'], 'text3_sensitive_input')
        cache = self.store.root / 'semantic' / self.provider.cache
        payload = json.loads(cache.read_bytes())
        payload['vectors'][next(iter(payload['vectors']))] = 'broken'
        cache.write_text(json.dumps(payload))
        self.assertEqual(self.search()['retrieval']['reason'], 'invalid_embedding_cache')
        self.assertEqual(self.sent, [['one']])

    def test_worker_never_infers_paid_scope(self):
        import contextlib
        import io
        import runpy
        with patch.object(sys, 'path', list(sys.path)):
            worker = runpy.run_path(str(ROOT / 'scripts/baton_semantic_worker.py'))
        def invoke(*args):
            with contextlib.redirect_stdout(io.StringIO()):
                return worker['main'](['--root', str(self.store.root), '--once', *args])
        self.remember('item', 'new')
        self.assertEqual(invoke('--text3-project', str(self.path)), 1)
        self.enable()
        self.assertEqual(invoke(), 0)
        self.connection.assert_not_called()
        self.assertEqual(invoke('--text3-project', str(self.path)), 0)
        self.assertEqual(invoke('--text3-project', str(self.path)), 0)
        self.assertEqual(self.sent, [['new']])

    def test_bad_responses_preserve_published_snapshot(self):
        self.enable()
        self.remember('a', 'first')
        self.provider.sync()
        cache = self.store.root / 'semantic' / self.provider.cache
        old = cache.read_bytes()
        self.remember('b', 'second')
        for field, value in [('index', 2), ('embedding', [1]), ('embedding', [float('nan')] * 1536),
                             ('embedding', [0] * 1536)]:
            with self.subTest(field=field), self.assertRaises(t3.SemanticError):
                self.effect = lambda data: data[0].update({field: value})
                self.provider.sync()
            self.assertEqual(cache.read_bytes(), old)
        self.assertEqual(self.provider.status()['failures'], 4)

    def test_orthogonal_query_reports_attempt_but_no_reference(self):
        self.enable()
        self.remember('x', 'unrelated record')
        self.provider.sync()
        self.effect = lambda data: data[0].update(embedding=[0, 1] + [0] * 1534)
        result = self.search()
        self.assertFalse(result['retrieval']['backend_skipped'])
        self.assertEqual(result['related'], [])
        self.assertFalse(result['retrieval']['answer_sufficient'])

    def test_timeout_falls_back_without_retry(self):
        self.enable()
        self.remember('db', 'Redis timeout=5s.')
        self.provider.sync()
        self.response.read.side_effect = TimeoutError('sensitive gateway body')
        result = self.search('Redis timeout')
        self.assertTrue(result['retrieval']['fallback'])
        self.assertFalse(result['retrieval']['backend_skipped'])
        self.assertNotIn('sensitive', json.dumps(result))
        self.assertEqual(self.provider.status()['requests'], 2)
        self.assertEqual(self.provider.status()['failures'], 1)

    def test_offline_consumers_check_source_and_sender_and_do_not_write_back(self):
        from baton_agent_context import build_context
        self.enable()
        self.store.remember('claude', 'invoice', 'lesson', 'Invoice downloads expire after 15 minutes.',
                            project=self.path)
        self.remember('archive', 'Download links expire after 50 minutes.')
        self.provider.sync()
        envelope = self.store.handoff(self.path, 'claude', 'preview', to_tool='codex',
                                      session_id='prior', attach_transcript=False)
        log = self.path / '.agent-baton/events.jsonl'
        before = log.read_bytes()
        # Memory API v1 persists neither the caller's tool name nor a source
        # session, so handoff-scoped seeds cannot be resolved from the service;
        # the offline suggestion path returns nothing rather than guessing.
        self.assertEqual(t3.local_suggestions(self.store, self.path, handoff=dict(envelope, tool='pi')), [])
        self.assertEqual(t3.local_suggestions(self.store, self.path, handoff=dict(envelope, session_id='')), [])
        self.assertEqual(t3.local_suggestions(self.store, self.path, handoff=envelope), [])
        self.assertEqual(self.provider.review()['groups'][0]['candidates'][0]['hint'], 'check_difference')
        # M6's startup context is built straight from the memory-service port;
        # it has no related-reference section (the legacy store-only
        # BATON_CONTEXT_RELATED path is gone with the JSONL store).
        snapshot = build_context(self.store.root, str(self.path), 'omp', query='invoice')
        self.assertEqual(snapshot['count'], 1)
        self.assertIn('15 minutes', snapshot['context'])
        self.assertLessEqual(len(snapshot['context']), 6000)
        vault = self.base / 'vault'
        vault.mkdir()
        def offline(script, *args):
            p = subprocess.run([sys.executable, '-IB', str(ROOT / script), *map(str, args)],
                               capture_output=True, text=True,
                               env={**os.environ, 'AGENT_BATON_HOME': str(self.store.root)})
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)
        preview = offline('bin/baton', 'resume', self.path, '--tool', 'codex', '--no-accept',
                          '--handoff-id', envelope['handoff_id'], '--related', '--json')
        self.assertEqual(preview['related'], [])
        def daily():
            return offline('scripts/baton_daily_review.py', '--vault', vault, '--state',
                           self.base / 'job/checkpoint.json', '--related-project', self.path)
        job = daily()
        self.assertEqual(job['related_review'][0]['groups'], self.provider.review()['groups'])
        self.assertFalse(any('check_difference' in p.read_text() for p in vault.rglob('*.md')))
        self.assertEqual(log.read_bytes(), before)
        # Privatising a source makes the whole offline view unavailable rather
        # than publishing a stale or partial graph.
        self.remember('archive', 'hidden now', private=True)
        self.assertEqual(t3.local_suggestions(self.store, self.path, handoff=envelope), [])
        self.assertEqual(daily()['related_review'][0]['status'], 'unavailable')
        self.assertEqual(self.provider.status()['requests'], 1)

    def test_cli_requires_authorization_and_does_not_send_on_enable(self):
        def cli(*args):
            return subprocess.run([sys.executable, '-IB', str(ROOT / 'bin/baton'), 'text3', *args,
                                   '--project', str(self.path), '--json'], text=True, capture_output=True,
                                  env={**os.environ, 'AGENT_BATON_HOME': str(self.store.root)})
        self.assertNotEqual(cli('enable').returncode, 0)
        self.assertFalse(json.loads(cli('status').stdout)['enabled'])
        self.assertTrue(json.loads(cli('enable', '--allow-export').stdout)['enabled'])
        self.assertEqual(json.loads(cli('status').stdout)['requests'], 0)
        self.assertFalse(json.loads(cli('disable').stdout)['enabled'])

    def management_cli(self, action):
        result = subprocess.run([sys.executable, '-IB', str(ROOT / 'bin/baton'), 'text3', action,
                                 '--project', str(self.path), '--json'], text=True, capture_output=True,
                                env={**os.environ, 'AGENT_BATON_HOME': str(self.store.root)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_revoke_recorded_identity_after_move_or_symlink_replacement(self):
        self.enable()
        self.remember('item', 'original')
        self.provider.sync()
        moved = self.base / 'moved'
        self.path.rename(moved)
        self.assertTrue(self.management_cli('status')['enabled'])
        other = t3.Project(self.store, moved)
        other.configure(allow_export=True)
        self.path.symlink_to(moved, target_is_directory=True)
        self.assertFalse(self.management_cli('disable')['enabled'])
        self.assertTrue(other.status()['enabled'])
        self.assertFalse((self.store.root / 'semantic' / self.provider.cache).exists())
        self.assertFalse((self.store.root / 'semantic' / self.provider.links).exists())
        self.assertEqual(self.sent, [['original']])

    def test_revoke_after_git_directory_deleted(self):
        self.enable()
        shutil.rmtree(self.path / '.git')
        self.assertTrue(self.management_cli('status')['enabled'])
        self.assertFalse(self.management_cli('disable')['enabled'])
        self.connection.assert_not_called()

    def test_oversized_usage_rejected_without_poisoning_accounting(self):
        self.enable()
        self.remember('item', 'original')
        self.provider.sync()
        cache = self.store.root / 'semantic' / self.provider.cache
        previous = cache.read_bytes()
        self.remember('item', 'replacement')
        normal = self.reply
        def oversized(limit):
            data = json.loads(normal(limit))
            data['usage']['total_tokens'] = 10 ** 309
            return json.dumps(data).encode()
        self.response.read.side_effect = oversized
        with self.assertRaises(t3.SemanticError):
            self.provider.sync()
        self.assertEqual(self.provider.status()['reported_tokens'], 1)
        self.assertEqual(self.provider.status()['failures'], 1)
        self.assertEqual(cache.read_bytes(), previous)
        self.assertFalse(self.provider.configure(allow_export=False)['enabled'])

    def test_legacy_huge_accounting_does_not_prevent_status_or_revoke(self):
        self.enable()
        config = self.store.root / 'semantic' / self.provider.config
        data = json.loads(config.read_bytes())
        data['reported_tokens'] = 10 ** 309
        config.write_text(json.dumps(data))
        self.assertTrue(self.management_cli('status')['enabled'])
        self.assertFalse(self.management_cli('disable')['enabled'])
        self.connection.assert_not_called()

    def test_accounting_saturates_and_recorded_mode_cannot_export(self):
        self.enable()
        config = self.store.root / 'semantic' / self.provider.config
        data = json.loads(config.read_bytes())
        for key in t3.ACCOUNTING:
            data[key] = t3.MAX_COUNTER
        config.write_text(json.dumps(data))
        self.remember('item', 'original')
        self.provider.sync()
        persisted = json.loads(config.read_bytes())
        self.assertTrue(all(persisted[key] == t3.MAX_COUNTER for key in t3.ACCOUNTING))
        self.assertGreater(self.provider.status()['estimated_usd'], 0)
        self.assertTrue(self.provider.status()['accounting_saturated'])
        recorded = t3.Project(self.store, self.path, recorded=True)
        with self.assertRaisesRegex(t3.SemanticError, 'project_identity_changed'):
            recorded.configure(allow_export=True)
        with self.assertRaisesRegex(t3.SemanticError, 'project_identity_changed'):
            recorded.sync()
        with self.assertRaisesRegex(t3.SemanticError, 'project_identity_changed'):
            recorded.review()
        self.assertEqual(self.sent, [['original']])

    def test_recorded_identity_rejects_mutable_symlink_dotdot(self):
        self.enable()
        other_path = self.base / 'other'
        subprocess.run(['git', 'init', '-q', str(other_path)], check=True)
        other = t3.Project(self.store, other_path)
        other.configure(allow_export=True)
        link = self.base / 'link'
        link.symlink_to(self.path, target_is_directory=True)
        with self.assertRaisesRegex(t3.SemanticError, 'unrecorded_project_symlink'):
            t3.Project(self.store, link / '..' / 'other', recorded=True).configure(allow_export=False)
        self.assertTrue(other.status()['enabled'])
        self.assertTrue(self.provider.status()['enabled'])
        self.connection.assert_not_called()

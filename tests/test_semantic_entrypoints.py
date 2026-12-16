"""Isolated CLI/MCP contracts; semantic engine and all networking are mocked."""
import builtins
import contextlib
import importlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import runpy
import socket
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import baton_core
import baton_mcp
from conftest import is_memory_service_target
from service_test_support import identities


def _guard(real, pick):
    def call(*args, **kwargs):
        if is_memory_service_target(pick(args, kwargs)):
            return real(*args, **kwargs)
        raise AssertionError("entrypoint test attempted networking")

    return call


def _first(args, kwargs):
    return args[0] if args else (kwargs.get("address") or kwargs.get("url"))


def _second(args, kwargs):
    return args[1] if len(args) > 1 else kwargs.get("address")


# A plain function patched in as a class attribute binds like a method, so
# socket.socket.connect still receives the socket instance; a MagicMock would
# swallow it and the real call would fail with a descriptor TypeError.
NETWORK_GUARDS = (
    ("socket.create_connection", lambda real: _guard(real, _first)),
    ("socket.socket.connect", lambda real: _guard(real, _second)),
    ("urllib.request.urlopen", lambda real: _guard(real, _first)),
)


@contextlib.contextmanager
def forbid_semantic_import():
    original = builtins.__import__

    def guarded(name, *args, **kwargs):
        if name == "baton_semantic":
            raise AssertionError("default path imported semantic integration")
        return original(name, *args, **kwargs)

    with mock.patch("builtins.__import__", side_effect=guarded):
        yield


def load_cli():
    loader = importlib.machinery.SourceFileLoader("baton_semantic_entrypoint_cli", str(CLI))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


# Inline bootstrap also forbids network access in subprocess tests. It injects a
# module double for opted-in calls, so tests do not depend on engine availability.
# M6 routes memory through the local Memory API v1, so the one loopback service
# this test session started stays reachable; every other host is refused.
SUBPROCESS_BOOTSTRAP = """
import builtins, os, runpy, socket, sys, types, urllib.parse, urllib.request

def _service_address():
    parsed = urllib.parse.urlsplit(os.environ.get('BATON_MEMORY_URL') or '')
    try:
        return (parsed.hostname, int(parsed.port))
    except (TypeError, ValueError):
        return None

SERVICE = _service_address()

def _is_service(target):
    if SERVICE is None or not isinstance(target, tuple) or len(target) < 2:
        return False
    try:
        return (str(target[0]), int(target[1])) == SERVICE
    except (TypeError, ValueError):
        return False

_real_create_connection = socket.create_connection
_real_socket_connect = socket.socket.connect
_real_urlopen = urllib.request.urlopen

def create_connection(address, *args, **kwargs):
    if _is_service(address):
        return _real_create_connection(address, *args, **kwargs)
    raise AssertionError('entrypoint test attempted networking')

def socket_connect(self, address, *args, **kwargs):
    if _is_service(address):
        return _real_socket_connect(self, address, *args, **kwargs)
    raise AssertionError('entrypoint test attempted networking')

def urlopen(request, *args, **kwargs):
    target = getattr(request, 'full_url', request)
    parsed = urllib.parse.urlsplit(target) if isinstance(target, str) else None
    if parsed is not None and SERVICE is not None and (parsed.hostname, parsed.port) == SERVICE:
        return _real_urlopen(request, *args, **kwargs)
    raise AssertionError('entrypoint test attempted networking')

socket.create_connection = create_connection
socket.socket.connect = socket_connect
urllib.request.urlopen = urlopen
mode, path, *args = sys.argv[1:]
if mode == 'default':
    original_import = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name == 'baton_semantic':
            raise AssertionError('default path imported semantic integration')
        return original_import(name, *args, **kwargs)
    builtins.__import__ = guarded
else:
    semantic = types.ModuleType('baton_semantic')
    def search(store, query='', **kwargs):
        if kwargs['semantic'] and kwargs['include_private']:
            raise ValueError('private semantic retrieval is not allowed')
        return {'memories': [], 'retrieval': {
            'mode': 'lexical', 'reason': 'disabled',
            'semantic': kwargs['semantic'], 'evidence': kwargs['evidence']}}
    semantic.search = search
    sys.modules['baton_semantic'] = semantic
sys.argv = [path, *args]
runpy.run_path(path, run_name='__main__')
"""


class SemanticEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-semantic-entrypoints-")
        self.addCleanup(self.tmp.cleanup)
        self.home = pathlib.Path(self.tmp.name)
        self.env = dict(
            os.environ, HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / "state"),
            XDG_CONFIG_HOME=str(self.home / "xdg"),
            GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
            BATON_TEST="1", PYTHONDONTWRITEBYTECODE="1",
        )
        env_patch = mock.patch.dict(os.environ, self.env)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        real_targets = {
            "socket.create_connection": socket.create_connection,
            "socket.socket.connect": socket.socket.connect,
            "urllib.request.urlopen": urllib.request.urlopen,
        }
        for target, build in NETWORK_GUARDS:
            patcher = mock.patch(target, new=build(real_targets[target]))
            patcher.start()
            self.addCleanup(patcher.stop)
        with forbid_semantic_import():
            self.cli = load_cli()
        self.store = baton_core.Store(self.home / "state")
        self.event = self.store.remember(
            "codex", "entrypoint-memory", "lesson", "Canonical lexical source text",
        )
        self.memories = self.store.recall("entrypoint-memory")
        self.result = {
            "memories": self.memories,
            "retrieval": {"mode": "lexical", "reason": "disabled"},
        }
        self.semantic = types.ModuleType("baton_semantic")
        self.semantic.search = mock.Mock(return_value=self.result)
        self.semantic.manage = mock.Mock(return_value={"enabled": False, "projects": []})

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.cli, "store", return_value=self.store), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def run_cli(self, *args, mode="default"):
        return subprocess.run(
            [sys.executable, "-I", "-c", SUBPROCESS_BOOTSTRAP, mode, str(CLI), *args],
            cwd=self.home, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def mcp_call(self, arguments):
        response = baton_mcp.handle_request({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "recall", "arguments": arguments},
        }, self.store)
        return response["result"]

    def test_default_cli_calls_store_directly_and_keeps_json_list(self):
        with forbid_semantic_import(), mock.patch.object(self.store, "recall", return_value=self.memories) as recall:
            code, out, err = self.invoke(
                "recall", "entrypoint-memory", "--project", str(self.home),
                "--category", "lesson", "--limit", "7", "--top-k", "3",
                "--include-private", "--json",
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out), self.memories)
        self.assertEqual(err, "")
        recall.assert_called_once_with(
            "entrypoint-memory", project=self.home, category="lesson", limit=7,
            top_k=3, include_private=True,
        )

    def test_default_cli_text_is_exactly_legacy_formatter_without_diagnostics(self):
        expected = io.StringIO()
        with contextlib.redirect_stdout(expected):
            self.cli.print_memories(self.memories)
        with forbid_semantic_import():
            code, out, err = self.invoke("recall", "entrypoint-memory")
        self.assertEqual(code, 0, err)
        self.assertEqual(out, expected.getvalue())
        self.assertEqual(err, "")
        with forbid_semantic_import():
            # The service matches on shared tokens, so an unrelated key must not
            # share any term with the stored memory to prove the empty path.
            code, out, err = self.invoke("recall", "absent-key-xyzzy")
        self.assertEqual((code, out, err), (0, "no matching memory\n", ""))

    def test_default_cli_subprocess_never_imports_semantic_and_preserves_shape(self):
        response = self.run_cli("recall", "entrypoint-memory", "--json")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout), self.memories)
        self.assertEqual(response.stderr, "")

    def test_recall_parser_defaults_and_flags(self):
        parser = self.cli.build_parser()
        defaults = parser.parse_args(["recall"])
        self.assertIs(defaults.semantic, False)
        self.assertIs(defaults.evidence, False)
        for flags, semantic, evidence in (
            (["--semantic"], True, False), (["--evidence"], False, True),
            (["--semantic", "--evidence"], True, True),
        ):
            with self.subTest(flags=flags):
                parsed = parser.parse_args(["recall", *flags])
                self.assertIs(parsed.semantic, semantic)
                self.assertIs(parsed.evidence, evidence)
        for action in ("status", "configure", "sync", "clear"):
            self.assertIs(parser.parse_args(["semantic", action]).enabled, None)
        for flags in (
            ["semantic", "configure", "--enable", "--disable"],
            ["semantic", "configure", "--timeout-ms", "not-an-int"],
            ["semantic"], ["semantic", "unknown"], ["recall", "--semantic=false"],
        ):
            with self.subTest(flags=flags), forbid_semantic_import(), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(self.cli, "store") as store_factory:
                with self.assertRaises(SystemExit) as raised:
                    self.cli.main(flags)
                self.assertEqual(raised.exception.code, 2)
                store_factory.assert_not_called()

    def test_opted_in_cli_forwards_all_filters_and_returns_object(self):
        for flags, semantic, evidence in (
            (["--semantic"], True, False), (["--evidence"], False, True),
            (["--semantic", "--evidence"], True, True),
        ):
            with self.subTest(flags=flags), mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}), \
                    mock.patch.object(self.store, "recall", side_effect=AssertionError("must use search")):
                self.semantic.search.reset_mock()
                code, out, err = self.invoke(
                    "recall", "query token", "--project", str(self.home), "--category", "lesson",
                    "--limit", "9", "--top-k", "4", *flags, "--json",
                )
                self.assertEqual((code, err), (0, ""))
                self.assertEqual(json.loads(out), self.result)
                self.semantic.search.assert_called_once_with(
                    self.store, "query token", project=self.home, category="lesson",
                    limit=9, top_k=4, include_private=False, semantic=semantic, evidence=evidence,
                )
        self.semantic.search.reset_mock()
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            code, out, err = self.invoke("recall", "--evidence", "--include-private", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), self.result)
        self.semantic.search.assert_called_once_with(
            self.store, "", project=None, category=None, limit=20, top_k=None,
            include_private=True, semantic=False, evidence=True,
        )

    def test_opted_in_cli_subprocess_flags_return_object_not_list(self):
        for flags, semantic, evidence in (
            (["--semantic"], True, False), (["--evidence"], False, True),
            (["--semantic", "--evidence"], True, True),
        ):
            with self.subTest(flags=flags):
                response = self.run_cli("recall", *flags, "--json", mode="opted-in")
                self.assertEqual(response.returncode, 0, response.stderr)
                self.assertEqual(json.loads(response.stdout), {
                    "memories": [], "retrieval": {
                        "mode": "lexical", "reason": "disabled",
                        "semantic": semantic, "evidence": evidence,
                    },
                })
                self.assertEqual(response.stderr, "")

    def test_real_shared_engine_quoted_key_works_for_cli_and_mcp_while_disabled(self):
        engine = importlib.import_module("baton_semantic")
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}):
            code, out, err = self.invoke("recall", "`entrypoint-memory`", "--semantic", "--json")
            self.assertEqual((code, err), (0, ""))
            cli_result = json.loads(out)
            self.assertEqual([e["id"] for e in cli_result["memories"]], [self.event["id"]])
            self.assertEqual(cli_result["retrieval"]["reason"], "exact_key")
            response = self.mcp_call({"query": "`entrypoint-memory`", "semantic": True})
            self.assertFalse(response["isError"])
            self.assertEqual(json.loads(response["content"][0]["text"]), cli_result)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_real_global_bilingual_retrieval_matches_cli_mcp_without_network(self):
        engine = importlib.import_module("baton_semantic")
        query = "Who must approve release?"
        event = self.store.remember("test", "release-policy", "lesson", "对外发布必须取得人类批准。")
        # The service's lexical retriever shares tokens across languages
        # ("approve release" vs 对外发布…批准), so the same query is answered in
        # default, semantic and evidence modes; nothing falls back to the
        # backend and CLI/MCP must agree.
        expected = self.store.recall(query)
        self.assertEqual([e["memory_key"] for e in expected], ["release-policy"])
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for flag, argument in [("--semantic", "semantic"), ("--evidence", "evidence")]:
                with self.subTest(flag=flag):
                    code, out, err = self.invoke("recall", query, flag, "--json")
                    self.assertEqual((code, err), (0, ""))
                    result = json.loads(out)
                    response = self.mcp_call({"query": query, argument: True})
                    self.assertFalse(response["isError"])
                    self.assertEqual(json.loads(response["content"][0]["text"]), result)
                    self.assertEqual([e["memory_key"] for e in result["memories"]], ["release-policy"])
                    self.assertTrue(result["retrieval"]["backend_skipped"])
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
            code, out, err = self.invoke("recall", query, "--json")
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), expected)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_five_strategy_queries_match_cli_mcp_without_enabling_or_network(self):
        engine = importlib.import_module("baton_semantic")
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-001", "gqi-004", "gqi-005", "gqi-007", "gqi-008"}
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for case in data["cases"]:
                if case["id"] not in ids:
                    continue
                events = [self.store.remember("test", s["id"], "lesson", s["summary"]) for s in case["sources"]]
                baseline = self.store.recall(case["query"])
                with self.subTest(case=case["id"]):
                    code, out, err = self.invoke("recall", case["query"], "--semantic", "--json")
                    self.assertEqual((code, err), (0, ""))
                    result = json.loads(out)
                    response = self.mcp_call({"query": case["query"], "semantic": True})
                    self.assertFalse(response["isError"])
                    self.assertEqual(json.loads(response["content"][0]["text"]), result)
                    self.assertEqual(identities(result["memories"]), identities([events[0]]))
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
                    self.assertTrue(result["retrieval"]["backend_skipped"])
                    with forbid_semantic_import():
                        code, out, err = self.invoke("recall", case["query"], "--json")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out), baseline)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_reviewed_strategy_cases_match_cli_mcp_and_preserve_defaults(self):
        engine = importlib.import_module("baton_semantic")
        cases = json.loads((ROOT / "tests/fixtures/strategy_hardening.json").read_text())["cases"]
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for case in cases:
                event = self.store.remember("test", "hardening-context", "lesson", case["text"])
                with self.subTest(case=case["id"]), mock.patch.object(self.store, "recall", return_value=[event]):
                    code, out, err = self.invoke("recall", case["query"], "--semantic", "--json")
                    self.assertEqual((code, err), (0, ""))
                    result = json.loads(out)
                    response = self.mcp_call({"query": case["query"], "semantic": True})
                    self.assertFalse(response["isError"])
                    self.assertEqual(json.loads(response["content"][0]["text"]), result)
                    self.assertEqual(identities(result["memories"]),
                                     identities([event] if case["accepted"] else []))
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
                    self.assertTrue(result["retrieval"]["backend_skipped"])
                    with forbid_semantic_import():
                        code, out, err = self.invoke("recall", case["query"], "--json")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(identities(json.loads(out)), identities([event]))
        self.assertFalse((self.store.root / "semantic").exists())

    def test_remaining_general_false_hits_match_cli_mcp_while_default_is_unchanged(self):
        engine = importlib.import_module("baton_semantic")
        data = json.loads((ROOT / "tests/fixtures/general_query_independent.json").read_text())
        ids = {"gqi-014", "gqi-018", "gqi-020", "gqi-021", "gqi-022", "gqi-024"}
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for case in data["cases"]:
                if case["id"] not in ids:
                    continue
                events = [self.store.remember("test", s["id"], "lesson", s["summary"]) for s in case["sources"]]
                with self.subTest(case=case["id"]), mock.patch.object(self.store, "recall", return_value=events):
                    code, out, err = self.invoke("recall", case["query"], "--semantic", "--json")
                    self.assertEqual((code, err), (0, ""))
                    result = json.loads(out)
                    response = self.mcp_call({"query": case["query"], "semantic": True})
                    self.assertFalse(response["isError"])
                    self.assertEqual(json.loads(response["content"][0]["text"]), result)
                    self.assertEqual(result["memories"], [])
                    self.assertFalse(result["retrieval"]["answer_sufficient"])
                    with forbid_semantic_import():
                        code, out, err = self.invoke("recall", case["query"], "--json")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out), events)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_real_scalar_review_regressions_match_cli_and_mcp_with_defaults_off(self):
        engine = importlib.import_module("baton_semantic")
        cases = [
            ("What is the `client_b` timeout duration?",
             "We recommend client_a timeout=9 s and client_b timeout=12 s.", "missing"),
            ("随机种子是多少", "random_seed=7, random_seed=9.", "conflicting"),
            ("重试次数上限是多少", "max_retries=3, max_retries=4.", "conflicting"),
            ("随机种子是多少", "Then set random_seed=7.", "missing"),
            ("随机种子是多少", "random_seed=7 % 3.", "missing"),
            ("What is the `client_a` timeout duration?",
             "client_a timeout=9 s, but client_b should restart.", "supported"),
        ]
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for query, text, status in cases:
                event = self.store.remember("test", "review-scalar", "lesson", text)
                for flag, argument in [("--semantic", "semantic"), ("--evidence", "evidence")]:
                    with self.subTest(text=text, flag=flag), \
                            mock.patch.object(self.store, "recall", return_value=[event]):
                        code, out, err = self.invoke("recall", query, flag, "--json")
                        self.assertEqual((code, err), (0, ""))
                        result = json.loads(out)
                        response = self.mcp_call({"query": query, argument: True})
                        self.assertFalse(response["isError"])
                        self.assertEqual(json.loads(response["content"][0]["text"]), result)
                        self.assertEqual(result["retrieval"]["evidence_status"], status)
                        self.assertEqual(result["retrieval"]["answer_sufficient"], status == "supported")
                        self.assertEqual(identities(result["memories"]),
                                         identities([event] if status == "supported" else []))
                        if status == "supported":
                            self.assertEqual({p["value"] for p in result["retrieval"]["proofs"]}, {"9"})
                        else:
                            self.assertEqual(result["retrieval"]["proofs"], [])
        self.assertFalse((self.store.root / "semantic").exists())

    def test_complete_evidence_contract_matches_real_cli_and_mcp(self):
        engine = importlib.import_module("baton_semantic")
        cases = [
            ("随机种子和数据库池容量的具体值是多少？", "random_seed=7。", "unsupported_value", set()),
            ("随机种子是多少", "`random_seed=7, example only`", "missing", set()),
            ("配置文件和日志文件分别在哪里？", "日志文件位于 logs/worker.log。", "unsupported_path", set()),
            ("`random_seed` 和 `max_retries` 的具体值是多少？", "random_seed=7；max_retries=3。", "supported", {"7", "3"}),
            ("What is the `max_retries` timeout duration?", "`max_retries` timeout=9 s.", "supported", {"9"}),
        ]
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for query, text, status, values in cases:
                event = self.store.remember("test", "completeness-review", "lesson", text)
                for flag, argument in [("--semantic", "semantic"), ("--evidence", "evidence")]:
                    with self.subTest(text=text, flag=flag), \
                            mock.patch.object(self.store, "recall", return_value=[event]):
                        code, out, err = self.invoke("recall", query, flag, "--json")
                        self.assertEqual((code, err), (0, ""))
                        result = json.loads(out)
                        response = self.mcp_call({"query": query, argument: True})
                        self.assertFalse(response["isError"])
                        self.assertEqual(json.loads(response["content"][0]["text"]), result)
                        self.assertEqual(result["retrieval"]["evidence_status"], status)
                        self.assertEqual(result["retrieval"]["answer_sufficient"], status == "supported")
                        self.assertEqual(identities(result["memories"]),
                                         identities([event] if status == "supported" else []))
                        self.assertEqual({p["value"] for p in result["retrieval"]["proofs"]}, values)
                        for proof in result["retrieval"]["proofs"]:
                            self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
                        with forbid_semantic_import():
                            default_code, default_out, default_err = self.invoke("recall", query, "--json")
                        self.assertEqual((default_code, default_err), (0, ""))
                        self.assertEqual(identities(json.loads(default_out)), identities([event]))
        self.assertFalse((self.store.root / "semantic").exists())

    def test_real_shared_engine_handles_low_information_keys_in_cli_and_mcp(self):
        engine = importlib.import_module("baton_semantic")
        with mock.patch.dict(sys.modules, {"baton_semantic": engine}), \
                mock.patch.object(engine, "Client", side_effect=AssertionError("network")):
            for key in ["the", "a", "how", "锁"]:
                event = self.store.remember("test", key, "lesson", "Canonical exact key source")
                query = "`" + key + "`"
                with self.subTest(key=key):
                    code, out, err = self.invoke("recall", query, "--semantic", "--json")
                    self.assertEqual((code, err), (0, ""))
                    result = json.loads(out)
                    self.assertEqual([e["id"] for e in result["memories"]], [event["id"]])
                    self.assertEqual(result["retrieval"]["reason"], "exact_key")
                    response = self.mcp_call({"query": query, "semantic": True})
                    self.assertFalse(response["isError"])
                    self.assertEqual(json.loads(response["content"][0]["text"]), result)
        self.assertFalse((self.store.root / "semantic").exists())

    def test_opted_in_cli_text_uses_legacy_memories_and_short_metadata_only(self):
        self.semantic.search.return_value = {
            **self.result, "retrieval": {
                "mode": "lexical", "reason": "project_not_allowed",
                "query": "sensitive query", "source_text": "sensitive source",
                "candidates": [{"text": "sensitive candidate"}],
            },
        }
        expected = io.StringIO()
        with contextlib.redirect_stdout(expected):
            self.cli.print_memories(self.memories)
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            code, out, err = self.invoke("recall", "sensitive query", "--semantic")
        self.assertEqual(code, 0)
        self.assertEqual(out, expected.getvalue())
        self.assertEqual(err, "retrieval: lexical (reason=project_not_allowed)\n")
        for text in ("sensitive query", "sensitive source", "sensitive candidate", self.event["summary"]):
            self.assertNotIn(text, err)

        self.semantic.search.return_value = {
            "memories": [], "retrieval": {
                "mode": "source text\nwith newline", "reason": "query text " + "x" * 500,
            },
        }
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            code, out, err = self.invoke("recall", "--evidence")
        self.assertEqual((code, out, err), (0, "no matching memory\n", "retrieval: unknown (reason=unknown)\n"))

    def test_private_semantic_cli_rejection_is_surfaced(self):
        self.semantic.search.side_effect = ValueError("private semantic retrieval is not allowed")
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            code, out, err = self.invoke("recall", "--semantic", "--include-private", "--json")
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err, "ERROR: private semantic retrieval is not allowed\n")
        self.assertIs(self.semantic.search.call_args.kwargs["include_private"], True)
        response = self.run_cli("recall", "--semantic", "--include-private", mode="opted-in")
        self.assertEqual(response.returncode, 2)
        self.assertIn("private semantic retrieval is not allowed", response.stderr)
        self.assertEqual(response.stdout, "")

    def test_manage_actions_forward_explicit_scopes_and_disabled_defaults(self):
        for action in ("status", "configure", "sync", "clear"):
            for project in (None, self.home):
                flags = ["--project", str(project)] if project else []
                with self.subTest(action=action, project=project), mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
                    self.semantic.manage.reset_mock()
                    code, out, err = self.invoke("semantic", action, *flags, "--json")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(out), {"enabled": False, "projects": []})
                    self.semantic.manage.assert_called_once_with(
                        self.store, action, project=project, endpoint=None, enabled=None, timeout_ms=None,
                    )
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            code, out, err = self.invoke("semantic", "status")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, "semantic status\n  enabled: false\n  projects: []\n")
        self.semantic.search.assert_not_called()

    def test_published_sync_maintenance_warnings_are_visible_without_failure(self):
        cases = [("queue_cleanup_pending", "WARNING: semantic index queue cleanup pending\n"),
                 ("publication_warning", "WARNING: semantic index publication durability unconfirmed\n")]
        for flag, warning in cases:
            result = {"success": True, "cleanup_pending": 0, flag: True}
            self.semantic.manage.return_value = result
            with self.subTest(flag=flag), mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
                code, out, err = self.invoke("semantic", "sync", "--project", str(self.home), "--json")
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out), result)
                self.assertEqual(err, warning)

    def test_worker_preserves_published_sync_maintenance_metadata(self):
        worker = runpy.run_path(str(ROOT / "scripts" / "baton_semantic_worker.py"))
        scope = str(self.home)
        result = {"success": True, "cleanup_pending": 0,
                  "queue_cleanup_pending": True, "publication_warning": True}
        manage = mock.Mock(side_effect=[{"enabled": True, "pending": [scope], "projects": [scope]}, result])
        out = io.StringIO()
        with mock.patch.dict(worker["main"].__globals__, {"manage": manage}), contextlib.redirect_stdout(out):
            code = worker["main"](["--root", str(self.home / "worker-state"), "--once"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"enabled": True, "results": [{"project": scope, **result}]})

    def test_configure_explicit_global_and_project_enable_disable_are_distinct(self):
        for project, flag, enabled in (
            (None, "--enable", True), (self.home, "--enable", True),
            (None, "--disable", False), (self.home, "--disable", False),
        ):
            flags = ["--project", str(project)] if project else []
            with self.subTest(project=project, flag=flag), mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
                self.semantic.manage.reset_mock()
                code, out, err = self.invoke(
                    "semantic", "configure", *flags, flag, "--endpoint", "http://127.0.0.1:8888",
                    "--timeout-ms", "250", "--json",
                )
                self.assertEqual((code, err), (0, ""))
                self.semantic.manage.assert_called_once_with(
                    self.store, "configure", project=project, endpoint="http://127.0.0.1:8888",
                    enabled=enabled, timeout_ms=250,
                )

    def test_manage_parent_validation_errors_surface_without_entrypoint_defaults(self):
        cases = (
            (["sync"], "sync requires an explicit project", None, None, None),
            (["clear"], "clear requires an explicit project", None, None, None),
            (["status", "--enable"], "status does not accept enabled", None, True, None),
            (["sync", "--endpoint", "http://127.0.0.1"], "sync does not accept endpoint", "http://127.0.0.1", None, None),
            (["configure", "--timeout-ms", "0"], "timeout_ms must be positive", None, None, 0),
        )
        for flags, message, endpoint, enabled, timeout in cases:
            with self.subTest(flags=flags), mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
                self.semantic.manage.reset_mock()
                self.semantic.manage.side_effect = ValueError(message)
                code, out, err = self.invoke("semantic", *flags, "--json")
                self.assertEqual((code, out, err), (2, "", f"ERROR: {message}\n"))
                self.semantic.manage.assert_called_once_with(
                    self.store, flags[0], project=None, endpoint=endpoint, enabled=enabled, timeout_ms=timeout,
                )

    def test_cli_subprocess_help_and_invalid_flags_do_not_load_integration(self):
        response = self.run_cli("recall", "--help")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertIn("--semantic", response.stdout)
        self.assertIn("--evidence", response.stdout)
        response = self.run_cli("semantic", "configure", "--help")
        self.assertEqual(response.returncode, 0, response.stderr)
        for flag in ("--project", "--endpoint", "--timeout-ms", "--enable", "--disable", "--json"):
            self.assertIn(flag, response.stdout)
        response = self.run_cli("semantic", "configure", "--enable", "--disable")
        self.assertEqual(response.returncode, 2)
        self.assertIn("not allowed with argument", response.stderr)

    def test_mcp_schema_adds_only_optional_booleans_without_new_tools(self):
        with forbid_semantic_import():
            importlib.reload(baton_mcp)
            response = baton_mcp.handle_request({
                "jsonrpc": "2.0", "id": 1, "method": "tools/list",
            }, self.store)
        tools = response["result"]["tools"]
        self.assertEqual(len(tools), 26)
        self.assertEqual({tool["name"] for tool in tools}, {
            "status", "start", "heartbeat", "finish", "checkpoint", "remember", "recall", "why",
            "timeline", "checkpoints", "rollback", "commit", "amend", "trace", "doctor", "handoff",
            "pickup", "sessions", "resume", "handoff_dismiss", "transcript", "hooks_drift",
            "fleet_list", "fleet_collect", "fleet_show", "fleet_ask",
        })
        schema = next(tool for tool in tools if tool["name"] == "recall")["inputSchema"]
        for name in ("semantic", "evidence", "related"):
            self.assertEqual(schema["properties"][name]["type"], "boolean")
            self.assertIs(schema["properties"][name]["default"], False)
            self.assertNotIn(name, schema.get("required", []))

    def test_default_mcp_missing_and_false_booleans_keep_direct_lexical_list(self):
        for flags in ({}, {"semantic": False}, {"evidence": False}, {"semantic": False, "evidence": False}):
            with self.subTest(flags=flags), forbid_semantic_import(), \
                    mock.patch.object(self.store, "recall", return_value=self.memories) as recall:
                response = self.mcp_call({
                    "query": "q", "project": str(self.home), "category": "lesson",
                    "limit": 8, "top_k": 2, "include_private": True, **flags,
                })
                self.assertIs(response["isError"], False)
                self.assertEqual(json.loads(response["content"][0]["text"]), self.memories)
                recall.assert_called_once_with("q", self.home, "lesson", 8, top_k=2, include_private=True)
        with forbid_semantic_import():
            response = self.mcp_call({})
        # An empty query is the authorized active-list path, so the service adds
        # its score to every row; compare identity, not transport extras.
        self.assertEqual(identities(json.loads(response["content"][0]["text"])),
                         identities(self.memories))

    def test_opted_in_mcp_forwards_filters_and_returns_search_object(self):
        for semantic, evidence in ((True, False), (False, True), (True, True)):
            with self.subTest(semantic=semantic, evidence=evidence), \
                    mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}), \
                    mock.patch.object(self.store, "recall", side_effect=AssertionError("must use search")):
                self.semantic.search.reset_mock()
                response = self.mcp_call({
                    "query": "q", "project": str(self.home), "category": "lesson", "limit": 6,
                    "top_k": 3, "include_private": False, "semantic": semantic, "evidence": evidence,
                })
                self.assertIs(response["isError"], False)
                self.assertEqual(json.loads(response["content"][0]["text"]), self.result)
                self.semantic.search.assert_called_once_with(
                    self.store, "q", project=self.home, category="lesson", limit=6, top_k=3,
                    include_private=False, semantic=semantic, evidence=evidence,
                )

    def test_mcp_related_forwards_only_local_semantic_options(self):
        with mock.patch.dict(sys.modules, {'baton_semantic': self.semantic}):
            response = self.mcp_call({'query': 'q', 'project': str(self.home), 'semantic': True,
                                      'related': True, 'text3': True})
        self.assertFalse(response['isError'])
        self.assertTrue(self.semantic.search.call_args.kwargs['related'])
        self.assertNotIn('text3', self.semantic.search.call_args.kwargs)

    def test_mcp_opted_in_defaults_do_not_infer_current_directory(self):
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}):
            response = self.mcp_call({"evidence": True})
        self.assertIs(response["isError"], False)
        self.semantic.search.assert_called_once_with(
            self.store, "", project=None, category=None, limit=20, top_k=None,
            include_private=False, semantic=False, evidence=True,
        )

    def test_mcp_rejects_invalid_new_boolean_values_before_loading_integration(self):
        for name in ("semantic", "evidence", "related"):
            for value in ("false", "true", "yes", "garbage", 0, 1, None, [], {}):
                with self.subTest(name=name, value=value), forbid_semantic_import(), \
                        mock.patch.object(self.store, "recall") as recall:
                    response = self.mcp_call({name: value, "query": "sensitive query"})
                    self.assertIs(response["isError"], True)
                    self.assertEqual(response["content"][0]["text"], f"{name} must be a boolean")
                    recall.assert_not_called()

    def test_mcp_invalid_filters_are_validated_before_opted_in_search(self):
        for arguments, message in (
            ({"semantic": True, "query": []}, "query must be a string"),
            ({"evidence": True, "project": []}, "project must be a string"),
            ({"semantic": True, "category": 1}, "category must be a string"),
            ({"semantic": True, "limit": False}, "limit must be an integer >= 1"),
            ({"semantic": True, "top_k": 0}, "top_k must be >= 1"),
        ):
            with self.subTest(arguments=arguments), forbid_semantic_import():
                response = self.mcp_call(arguments)
                self.assertIs(response["isError"], True)
                self.assertEqual(response["content"][0]["text"], message)

    def test_private_semantic_mcp_rejection_is_tool_error_not_lexical_success(self):
        self.semantic.search.side_effect = ValueError("private semantic retrieval is not allowed")
        with mock.patch.dict(sys.modules, {"baton_semantic": self.semantic}), \
                mock.patch.object(self.store, "recall", side_effect=AssertionError("must not fall back")):
            response = self.mcp_call({"semantic": True, "include_private": True})
        self.assertIs(response["isError"], True)
        self.assertEqual(response["content"][0]["text"], "private semantic retrieval is not allowed")
        self.assertIs(self.semantic.search.call_args.kwargs["include_private"], True)


if __name__ == "__main__":
    unittest.main()

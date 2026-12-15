"""Optional adapter can be tested without importing its third-party service."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import builtins
import hashlib
import importlib.util
import json
import pathlib
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from baton_memory_rerank import independent_scores
spec = importlib.util.spec_from_file_location("optional_hindsight_service", ROOT / "integrations/hindsight/service.py")
service = importlib.util.module_from_spec(spec)
spec.loader.exec_module(service)


class ServiceTests(unittest.TestCase):
    def encoder(self, rerank):
        def tokenize(pairs):
            maximum = max(len(t) + 2 for q,t in pairs)
            return [SimpleNamespace(attention_mask=[1]*(len(t)+2)+[0]*(maximum-len(t)-2)) for q,t in pairs]
        return SimpleNamespace(_ranker=SimpleNamespace(rerank=rerank,
            tokenizer=SimpleNamespace(encode_batch=tokenize)), _device_type="cpu")

    def test_single_pair_identity_zero_scores_and_private_diagnostics(self):
        calls, releases, records = [], [], []
        def rerank(request):
            self.assertEqual(len(request.passages), 1)
            passage = request.passages[0]
            calls.append((request.query, dict(passage)))
            return [dict(passage, score=passage["id"] / 10)]
        pairs = [("private_query", "small"), ("other", "long private source")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = service.predictor(independent_scores, SimpleNamespace, pool,
                releases.append, records.append)(self.encoder(rerank), pairs)
        self.assertEqual(result, [0., .1])
        self.assertEqual(sorted((q,p["id"],p["text"]) for q,p in calls),
                         sorted((q,i,t) for i,(q,t) in enumerate(pairs)))
        self.assertEqual(releases, ["cpu"])
        self.assertEqual(records[0]["model_batch_size"], 1)
        self.assertNotIn("private", json.dumps(records))

    def test_invalid_identity_or_score_fails_and_releases_once(self):
        for output in [[], [None], [{"id":False,"score":1}], [{"id":0.0,"score":1}],
                       [{"id":7,"score":1}], [{"id":0}], [{"id":0,"score":float("nan")}]]:
            with self.subTest(output=output):
                released, records = [], []
                with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(ValueError):
                    service.predictor(independent_scores, SimpleNamespace, pool,
                        released.append, records.append)(self.encoder(lambda r:output), [("q","t")])
                self.assertEqual(released, ["cpu"])
                self.assertEqual(records, [])

    def test_empty_and_cancelled_before_model(self):
        def fail(*args):raise AssertionError("model called")
        with ThreadPoolExecutor(max_workers=1) as pool:
            predict = service.predictor(independent_scores, SimpleNamespace, pool, fail, fail)
            self.assertEqual(predict(self.encoder(fail), []), [])
            cancelled = threading.Event(); cancelled.set()
            with self.assertRaises(asyncio.CancelledError):
                predict(self.encoder(fail), [("q","t")], cancelled)

    def test_versions_and_predictor_are_locked(self):
        requirements = (ROOT / "integrations/hindsight/requirements.txt").read_text()
        self.assertEqual(service.VERSIONS["hindsight-api-slim"], "1.3.2")
        self.assertIn("==1.3.2", requirements)
        self.assertIn("==0.2.10", requirements)
        self.assertIn("==1.32.0", requirements)
        self.assertEqual(len(service.PREDICTOR_SHA256), 64)
        self.assertEqual(len(service.RERANKER_SHA256), 64)

    def test_mismatched_versions_fail_before_any_third_party_import(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(service.importlib.metadata, "version", return_value="wrong"), \
                self.assertRaises(RuntimeError):
            service.main(["--cache-root", temp])

    def test_default_offline_refuses_missing_flashrank_model(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(service.os.environ), \
                mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]), \
                self.assertRaises(RuntimeError):
            service.main(["--cache-root", temp])

    def test_inherited_cache_overrides_are_fixed_before_third_party_imports(self):
        class ImportBoundaryReached(Exception):
            pass
        real_import = builtins.__import__
        for allow_downloads in (False, True):
            with self.subTest(allow_downloads=allow_downloads), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp).resolve()
                cache, external = root / "dedicated", root / "external"
                external.mkdir()
                sentinel = external / "untouched"
                sentinel.write_bytes(b"external cache must not be used")
                expected = {
                    "HOME": str(cache), "XDG_CACHE_HOME": str(cache / ".cache"),
                    "HF_HOME": str(cache / "models"),
                    "HF_HUB_CACHE": str(cache / "models/hub"),
                    "HUGGINGFACE_HUB_CACHE": str(cache / "models/hub"),
                    "TRANSFORMERS_CACHE": str(cache / "models/hub"),
                    "PYTORCH_TRANSFORMERS_CACHE": str(cache / "models/hub"),
                    "PYTORCH_PRETRAINED_BERT_CACHE": str(cache / "models/hub"),
                    "TOKENIZERS_CACHE": str(cache / "models/hub"),
                    "HF_MODULES_CACHE": str(cache / "models/modules"),
                    "HF_ASSETS_CACHE": str(cache / "models/assets"),
                    "HUGGINGFACE_ASSETS_CACHE": str(cache / "models/assets"),
                    "HF_XET_CACHE": str(cache / "models/xet"),
                }
                offline = "0" if allow_downloads else "1"
                inherited = {name: str(external) for name in expected}
                inherited.update({"HF_HUB_OFFLINE": "1" if allow_downloads else "0",
                                  "TRANSFORMERS_OFFLINE": "1" if allow_downloads else "0"})
                model = b"hermetic reranker fixture"
                if not allow_downloads:
                    cache.mkdir(mode=0o700)
                    weights = cache / "reranker/ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
                    weights.parent.mkdir(parents=True)
                    weights.write_bytes(model)
                imports = []
                def guarded_import(name, *args, **kwargs):
                    if name.split(".")[0] in {"flashrank", "hindsight_api", "huggingface_hub",
                                              "transformers", "tokenizers"}:
                        imports.append(name)
                        for key, value in expected.items():
                            self.assertEqual(service.os.environ.get(key), value, key)
                        self.assertEqual(service.os.environ["HF_HUB_OFFLINE"], offline)
                        self.assertEqual(service.os.environ["TRANSFORMERS_OFFLINE"], offline)
                        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
                        raise ImportBoundaryReached()
                    return real_import(name, *args, **kwargs)
                argv = ["--cache-root", str(cache)]
                if allow_downloads:
                    argv.append("--allow-model-downloads")
                with mock.patch.dict(service.os.environ, inherited, clear=True), \
                        mock.patch.object(service.sys, "path", list(sys.path)), \
                        mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]), \
                        mock.patch.object(service, "RERANKER_SHA256", hashlib.sha256(model).hexdigest()), \
                        mock.patch.object(builtins, "__import__", side_effect=guarded_import), \
                        self.assertRaises(ImportBoundaryReached):
                    service.main(argv)
                self.assertEqual(imports, ["flashrank"])
                self.assertEqual(list(external.iterdir()), [sentinel])
                self.assertEqual(sentinel.read_bytes(), b"external cache must not be used")

    def test_offline_does_not_use_inherited_external_reranker_weights(self):
        with tempfile.TemporaryDirectory() as temp:
            root = pathlib.Path(temp)
            external = root / "external"
            weights = external / "ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
            weights.parent.mkdir(parents=True)
            model = b"hermetic external reranker fixture"
            weights.write_bytes(model)
            with mock.patch.dict(service.os.environ, {
                    "HOME": str(external), "HF_HOME": str(external),
                    "HF_HUB_CACHE": str(external), "HUGGINGFACE_HUB_CACHE": str(external),
                    "HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0",
                    "HINDSIGHT_API_RERANKER_FLASHRANK_CACHE_DIR": str(external)}, clear=True), \
                    mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]), \
                    mock.patch.object(service, "RERANKER_SHA256", hashlib.sha256(model).hexdigest()), \
                    mock.patch.object(builtins, "__import__", wraps=builtins.__import__) as imports, \
                    self.assertRaisesRegex(RuntimeError, "weights.*missing"):
                service.main(["--cache-root", str(root / "dedicated")])
            self.assertFalse(any(call.args[0].split(".")[0] in {"flashrank", "hindsight_api",
                "huggingface_hub", "transformers", "tokenizers"} for call in imports.call_args_list))
            self.assertEqual(weights.read_bytes(), model)

    def assert_symlink_rejected_before_reads_or_imports(self, cache, external, model, allow_downloads):
        real_import = builtins.__import__
        reads, imports = [], []
        def guarded_open(path, *args, **kwargs):
            reads.append(path)
            raise AssertionError("cache file read before destination rejection")
        def guarded_import(name, *args, **kwargs):
            if name.split(".")[0] in {"flashrank", "hindsight_api", "huggingface_hub",
                                      "transformers", "tokenizers"}:
                imports.append(name)
                raise AssertionError("third-party import before rejection")
            return real_import(name, *args, **kwargs)
        before = {str(path.relative_to(external)): (path.stat().st_mode,
                  path.read_bytes() if path.is_file() else None) for path in external.rglob("*")}
        argv = ["--cache-root", str(cache)]
        if allow_downloads:
            argv.append("--allow-model-downloads")
        with mock.patch.dict(service.os.environ, clear=True), \
                mock.patch.object(service.sys, "path", list(sys.path)), \
                mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]), \
                mock.patch.object(service, "RERANKER_SHA256", hashlib.sha256(model).hexdigest()), \
                mock.patch.object(pathlib.Path, "open", guarded_open), \
                mock.patch.object(builtins, "__import__", side_effect=guarded_import), \
                self.assertRaisesRegex(ValueError, "cache.*root"):
            service.main(argv)
        self.assertEqual(reads, [])
        self.assertEqual(imports, [])
        after = {str(path.relative_to(external)): (path.stat().st_mode,
                 path.read_bytes() if path.is_file() else None) for path in external.rglob("*")}
        self.assertEqual(after, before)

    def test_model_cache_symlink_escapes_are_rejected_before_loading(self):
        paths = ["models/hub", "models", "models/modules", "models/assets", "models/xet",
                 ".cache", "models/hub/models--fixture/snapshots/revision/tokenizer.json"]
        for name in paths:
            for broken in (False, True):
                for allow_downloads in (False, True):
                    with self.subTest(path=name, broken=broken, allow_downloads=allow_downloads), \
                            tempfile.TemporaryDirectory() as temp:
                        root = pathlib.Path(temp).resolve()
                        cache, external = root / "dedicated", root / "external"
                        cache.mkdir(mode=0o700); external.mkdir()
                        model = b"hermetic dedicated reranker"
                        weights = cache / "reranker/ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
                        weights.parent.mkdir(parents=True); weights.write_bytes(model)
                        (external / "untouched").write_bytes(b"private external cache")
                        link = cache / name
                        link.parent.mkdir(parents=True, exist_ok=True)
                        target = external / "missing" if broken else external
                        link.symlink_to(service.os.path.relpath(target, link.parent) if broken else target)
                        self.assert_symlink_rejected_before_reads_or_imports(cache, external, model, allow_downloads)

    def test_reranker_symlink_escapes_are_rejected_before_weight_reads(self):
        paths = ["reranker", "reranker/ms-marco-MultiBERT-L-12",
                 "reranker/ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"]
        for name in paths:
            for broken in (False, True):
                for allow_downloads in (False, True):
                    with self.subTest(path=name, broken=broken, allow_downloads=allow_downloads), \
                            tempfile.TemporaryDirectory() as temp:
                        root = pathlib.Path(temp).resolve()
                        cache, external = root / "dedicated", root / "external"
                        cache.mkdir(mode=0o700); external.mkdir()
                        model = b"hermetic external reranker"
                        outside_weights = external / "ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
                        outside_weights.parent.mkdir(); outside_weights.write_bytes(model)
                        link = cache / name
                        link.parent.mkdir(parents=True, exist_ok=True)
                        target = external / pathlib.Path(name).relative_to("reranker")
                        target = target / "missing" if broken else target
                        link.symlink_to(service.os.path.relpath(target, link.parent) if broken else target)
                        self.assert_symlink_rejected_before_reads_or_imports(cache, external, model, allow_downloads)

    def test_outside_ancestor_linking_back_in_root_is_rejected(self):
        for allow_downloads in (False, True):
            with self.subTest(allow_downloads=allow_downloads), tempfile.TemporaryDirectory() as temp:
                root = pathlib.Path(temp).resolve()
                cache, external = root / "dedicated", root / "external"
                cache.mkdir(mode=0o700); external.mkdir()
                (cache / "blob-cache").mkdir()
                (external / "back").symlink_to(cache / "blob-cache")
                (cache / "models").mkdir()
                hub = cache / "models/hub"
                hub.symlink_to("../../external/back")
                self.assertTrue(hub.resolve().is_relative_to(cache))
                model = b"hermetic dedicated reranker"
                weights = cache / "reranker/ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
                weights.parent.mkdir(parents=True); weights.write_bytes(model)
                self.assert_symlink_rejected_before_reads_or_imports(cache, external, model, allow_downloads)

    def test_safe_in_root_hub_and_weight_symlinks_reach_import_boundary(self):
        class ImportBoundaryReached(Exception):
            pass
        real_import = builtins.__import__
        for allow_downloads in (False, True):
            with self.subTest(allow_downloads=allow_downloads), tempfile.TemporaryDirectory() as temp:
                cache = pathlib.Path(temp).resolve() / "dedicated"
                cache.mkdir(mode=0o700)
                blobs = cache / "blob-cache/models--fixture/blobs"
                blobs.mkdir(parents=True)
                (blobs / "tokenizer").write_bytes(b"hermetic tokenizer blob")
                snapshot = blobs.parent / "snapshots/revision"
                snapshot.mkdir(parents=True)
                (snapshot / "tokenizer.json").symlink_to("../../blobs/tokenizer")
                (cache / "models").mkdir()
                (cache / "models/hub").symlink_to("../blob-cache")
                (cache / "models/assets").symlink_to("../missing-assets")
                model = b"hermetic in-root reranker blob"
                (cache / "model-blob").write_bytes(model)
                weights = cache / "reranker/ms-marco-MultiBERT-L-12/flashrank-MultiBERT-L12_Q.onnx"
                weights.parent.mkdir(parents=True)
                weights.symlink_to("../../model-blob")
                imports = []
                def guarded_import(name, *args, **kwargs):
                    if name.split(".")[0] in {"flashrank", "hindsight_api", "huggingface_hub",
                                              "transformers", "tokenizers"}:
                        imports.append(name)
                        self.assertEqual(service.os.environ["HF_HUB_CACHE"], str(cache / "models/hub"))
                        self.assertEqual(service.os.environ["HF_HUB_OFFLINE"], "0" if allow_downloads else "1")
                        raise ImportBoundaryReached()
                    return real_import(name, *args, **kwargs)
                argv = ["--cache-root", str(cache)] + (["--allow-model-downloads"] if allow_downloads else [])
                with mock.patch.dict(service.os.environ, clear=True), \
                        mock.patch.object(service.sys, "path", list(sys.path)), \
                        mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]), \
                        mock.patch.object(service, "RERANKER_SHA256", hashlib.sha256(model).hexdigest()), \
                        mock.patch.object(builtins, "__import__", side_effect=guarded_import), \
                        self.assertRaises(ImportBoundaryReached):
                    service.main(argv)
                self.assertEqual(imports, ["flashrank"])
                self.assertEqual(weights.read_bytes(), model)

    def test_shared_cache_directory_is_rejected_without_chmod(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(service.importlib.metadata, "version", side_effect=lambda n:service.VERSIONS[n]):
            cache = pathlib.Path(temp) / "shared"
            cache.mkdir(); cache.chmod(0o755)
            with self.assertRaises(ValueError):
                service.main(["--cache-root", str(cache)])
            self.assertEqual(cache.stat().st_mode & 0o777, 0o755)

    def test_remote_listen_address_is_rejected_before_loading(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            service.main(["--cache-root", "unused", "--host", "0.0.0.0"])


if __name__ == "__main__":
    unittest.main()

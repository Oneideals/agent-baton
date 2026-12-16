"""Version-pinned optional Hindsight service. Not a BATON runtime dependency.

All third-party imports live in main and run only in an isolated service venv.
The adapter changes this process only; installed package files are never edited.
"""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.metadata
import inspect
import json
import math
import numbers
import os
from pathlib import Path
import sys
import threading
import time

PREDICTOR_SHA256 = "bb0aeb58545b86fde0f2191760d16af96ea1b5c24be81b7d322150ef975fc47b"
VERSIONS = {"hindsight-api-slim": "1.3.2", "FlashRank": "0.2.10", "onnxruntime": "1.32.0"}
RERANKER_SHA256 = "ff24c4abf96a982ce24b021bab80d9d8a1c3c2ba6926fb41e372a9be1d8cba9b"


def _validate_pairs(pairs, lengths):
    if len(pairs) != len(lengths):
        raise ValueError("one token length is required for every pair")
    for pair, length in zip(pairs, lengths):
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(not isinstance(value, str) for value in pair)):
            raise ValueError("pairs must contain query and text strings")
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            raise ValueError("token lengths must be positive integers")


def _restore_scores(order, scores):
    if (len(order) != len(scores)
            or any(isinstance(index, bool) or not isinstance(index, int) for index in order)
            or sorted(order) != list(range(len(order)))):
        raise ValueError("scores require a complete original-position permutation")
    restored = [0.] * len(order)
    for index, score in zip(order, scores):
        if isinstance(score, bool) or not isinstance(score, numbers.Real) or not math.isfinite(score):
            raise ValueError("model scores must be finite real numbers")
        restored[index] = float(score)
    return restored


def independent_scores(pairs, score_one, executor, cancelled=None, order=None):
    """Score each pair alone; dynamic quantization otherwise couples passages."""
    _validate_pairs(pairs, [1] * len(pairs))
    order = list(range(len(pairs))) if order is None else list(order)
    _restore_scores(order, [0.] * len(pairs))

    def check_cancelled():
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError()

    def invoke(index):
        check_cancelled()
        value = score_one(pairs[index], index)
        check_cancelled()
        return index, value

    check_cancelled()
    futures = []
    values = [0.] * len(pairs)
    try:
        for index in order:
            check_cancelled()
            futures.append(executor.submit(invoke, index))
        for future in as_completed(futures):
            check_cancelled()
            index, value = future.result()
            values[index] = value
        check_cancelled()
        return _restore_scores(list(range(len(pairs))), values)
    except BaseException:
        for future in futures:
            future.cancel()
        for future in futures:
            if not future.cancelled():
                try:
                    future.result()
                except BaseException:
                    pass
        raise


def predictor(score_pairs, request_factory, executor, release, emit):
    """One original pair per model call, bounded workers, one final release."""
    def predict(self, pairs, cancelled=None):
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError()
        if not pairs:
            return []
        started = time.perf_counter()
        encoded = self._ranker.tokenizer.encode_batch([[q, text] for q, text in pairs])
        lengths = [int(sum(item.attention_mask)) for item in encoded]
        del encoded
        if cancelled is not None and cancelled.is_set():
            raise asyncio.CancelledError()
        schedule = sorted(range(len(pairs)), key=lambda i: (-lengths[i], i))
        def score_one(pair, index):
            results = self._ranker.rerank(request_factory(query=pair[0],
                passages=[{"id": index, "text": pair[1]}]))
            if (len(results) != 1 or not isinstance(results[0], dict)
                    or type(results[0].get("id")) is not int or results[0]["id"] != index
                    or "score" not in results[0]):
                raise ValueError("independent inference returned an invalid identity or missing score")
            return results[0]["score"]
        try:
            scores = score_pairs(pairs, score_one, executor, cancelled, schedule)
        finally:
            release(self._device_type)
        emit({"mode": "independent", "model_batch_size": 1, "pairs": len(pairs),
              "min_length": min(lengths), "max_length": max(lengths),
              "predict_ms": (time.perf_counter() - started) * 1000})
        return scores
    return predict


def cache_destination(cache, path):
    """Resolve links component-by-component without traversing outside cache.

    Missing in-root targets are valid for first-time downloads. Checking only
    Path.resolve()'s final result would miss an outside ancestor that links back
    inside, and checking exists() would miss broken escape links.
    """
    def relative_parts(target):
        try:
            return list(target.relative_to(cache).parts)
        except ValueError:
            raise ValueError("cache destination must stay within cache root") from None
    pending = relative_parts(path)
    current, links = cache, 0
    while pending:
        part = pending.pop(0)
        if part == "..":
            if current == cache:
                raise ValueError("cache destination must stay within cache root")
            current = current.parent
        elif part != ".":
            candidate = current / part
            if candidate.is_symlink():
                links += 1
                if links > 40:
                    raise ValueError("cache destination has a symlink loop within cache root")
                target = Path(os.readlink(candidate))
                if target.is_absolute():
                    pending[:0] = relative_parts(target)
                    current = cache
                else:
                    pending[:0] = target.parts
            else:
                current = candidate
    return current


def validate_cache_destinations(cache):
    """Preflight existing cache trees, including HF snapshot-to-blob links."""
    pending = [cache / "models", cache / ".cache", cache / "reranker"]
    visited = set()
    while pending:
        destination = cache_destination(cache, pending.pop())
        if destination in visited or not destination.is_dir():
            continue
        visited.add(destination)
        with os.scandir(destination) as entries:
            pending.extend(Path(entry.path) for entry in entries)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-root", type=Path, required=True,
                        help="explicit isolated directory for model and embedded database caches")
    parser.add_argument("--database", default="baton-semantic",
                        help="local embedded database name; not a remote database URL")
    parser.add_argument("--host", choices=["127.0.0.1", "::1"], default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18888)
    parser.add_argument("--pair-workers", type=int, choices=[1, 2, 4], default=4)
    parser.add_argument("--threads", type=int, choices=[1, 2, 4, 8, 10], default=2)
    parser.add_argument("--allow-model-downloads", action="store_true",
                        help="explicitly allow initial model downloads; offline by default")
    parser.add_argument("--stats", type=Path, help="new owner-only numeric diagnostic file (optional)")
    args = parser.parse_args(argv)
    import re
    if not 1 <= args.port <= 65535 or not re.fullmatch(r"[a-z0-9-]{1,64}", args.database):
        parser.error("port or local database name is invalid")
    for package, expected in VERSIONS.items():
        if importlib.metadata.version(package) != expected:
            raise RuntimeError("optional service dependency differs from the tested version")
    if args.cache_root.is_symlink():
        raise ValueError("cache root must not be a symlink")
    args.cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = args.cache_root.resolve()
    info = cache.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("cache root must be an owner-only directory")
    # Validate before even reading pinned weights, not merely before imports.
    validate_cache_destinations(cache)
    # Set before importing any Hindsight configuration. No LLM provider, remote
    # database, telemetry or model download can be selected by ambient settings.
    for name in list(os.environ):
        if name.startswith("HINDSIGHT_API_"):
            os.environ.pop(name)
    weights = cache / "reranker" / "ms-marco-MultiBERT-L-12" / "flashrank-MultiBERT-L12_Q.onnx"
    def verify_weights():
        # Recheck after an explicitly allowed first download, too.
        actual_weights = cache_destination(cache, weights)
        if not actual_weights.is_file():
            raise RuntimeError("reranker weights differ from the tested model or are missing")
        digest = hashlib.sha256()
        with actual_weights.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != RERANKER_SHA256:
            raise RuntimeError("reranker weights differ from the tested model or are missing")
    prechecked = cache_destination(cache, weights).is_file()
    if prechecked or not args.allow_model_downloads:
        verify_weights()  # FlashRank itself does not honor HF_HUB_OFFLINE.
    # Hub/tokenizer/Transformers cache constants are captured at import time.
    # Override both current and legacy destinations: HF_HOME alone loses to
    # inherited per-cache settings, including XDG's fallback for other caches.
    hub_cache = str(cache / "models" / "hub")
    os.environ.update({"HOME": str(cache), "XDG_CACHE_HOME": str(cache / ".cache"),
        "HF_HOME": str(cache / "models"),
        "HF_HUB_CACHE": hub_cache, "HUGGINGFACE_HUB_CACHE": hub_cache,
        "TRANSFORMERS_CACHE": hub_cache, "PYTORCH_TRANSFORMERS_CACHE": hub_cache,
        "PYTORCH_PRETRAINED_BERT_CACHE": hub_cache, "TOKENIZERS_CACHE": hub_cache,
        "HF_MODULES_CACHE": str(cache / "models" / "modules"),
        "HF_ASSETS_CACHE": str(cache / "models" / "assets"),
        "HUGGINGFACE_ASSETS_CACHE": str(cache / "models" / "assets"),
        "HF_XET_CACHE": str(cache / "models" / "xet"),
        "HF_HUB_OFFLINE": "0" if args.allow_model_downloads else "1",
        "TRANSFORMERS_OFFLINE": "0" if args.allow_model_downloads else "1",
        "HF_HUB_DISABLE_TELEMETRY": "1", "OMP_NUM_THREADS": str(args.threads),
        "HINDSIGHT_API_LLM_PROVIDER": "none", "HINDSIGHT_API_EMBEDDINGS_PROVIDER": "onnx",
        "HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_ID": "intfloat/multilingual-e5-small",
        "HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS": "384",
        "HINDSIGHT_API_EMBEDDINGS_ONNX_QUERY_PREFIX": "query: ",
        "HINDSIGHT_API_EMBEDDINGS_ONNX_PASSAGE_PREFIX": "passage: ",
        "HINDSIGHT_API_RETAIN_EXTRACTION_MODE": "chunks",
        "HINDSIGHT_API_RERANKER_PROVIDER": "flashrank",
        "HINDSIGHT_API_RERANKER_FLASHRANK_MODEL": "ms-marco-MultiBERT-L-12",
        "HINDSIGHT_API_RERANKER_FLASHRANK_BATCH_SIZE": "8",
        "HINDSIGHT_API_RERANKER_FLASHRANK_CACHE_DIR": str(cache / "reranker"),
        "HINDSIGHT_API_DATABASE_URL": "pg0://" + args.database,
        "HINDSIGHT_API_ENABLE_OBSERVATIONS": "false"})
    from flashrank import RerankRequest
    from hindsight_api.engine.cross_encoder import FlashRankCrossEncoder, release_local_inference_memory
    from hindsight_api.main import main as api_main
    original = FlashRankCrossEncoder._predict_sync
    if hashlib.sha256(inspect.getsource(original).encode()).hexdigest() != PREDICTOR_SHA256:
        raise RuntimeError("installed predictor differs from the tested source")
    output = None
    if args.stats:
        output = os.fdopen(os.open(args.stats, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
    lock = threading.Lock()
    def emit(record):
        if output is not None:
            with lock:
                output.write(json.dumps(record) + "\n")
                output.flush()
    pool = ThreadPoolExecutor(max_workers=args.pair_workers, thread_name_prefix="baton-single-pair")
    independent_predict = predictor(independent_scores, RerankRequest, pool,
                                    release_local_inference_memory, emit)
    checked = [prechecked]
    def guarded_predict(self, pairs, cancelled=None):
        if not checked[0]:
            with lock:
                if not checked[0]:
                    verify_weights()
                    checked[0] = True
        return independent_predict(self, pairs, cancelled)
    FlashRankCrossEncoder._predict_sync = guarded_predict
    sys.argv = ["hindsight-api", "--host", args.host, "--port", str(args.port), "--workers", "1"]
    try:
        return api_main()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        FlashRankCrossEncoder._predict_sync = original
        if output is not None:
            output.close()


if __name__ == "__main__":
    raise SystemExit(main())

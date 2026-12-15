"""Standard-library batch planning and independent scoring; no model dependency.

Plan by exact query and truncated token length, or dispatch one pair at a time
through a supplied bounded executor. Retain every pair and restore scores by
original position. Never shorten source text or change scoring formulas here.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import as_completed
import math
import numbers


def plan(pairs, lengths, batch_size=8, length_aware=True):
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size <= 0:
        raise ValueError("batch size must be a positive integer")
    if len(pairs) != len(lengths):
        raise ValueError("one token length is required for every pair")
    groups = {}
    for index, (pair, length) in enumerate(zip(pairs, lengths)):
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(not isinstance(value, str) for value in pair)):
            raise ValueError("pairs must contain query and text strings")
        if isinstance(length, bool) or not isinstance(length, int) or length <= 0:
            raise ValueError("token lengths must be positive integers")
        groups.setdefault(pair[0], []).append(index)
    batches = []
    for indices in groups.values():
        if length_aware:
            indices = sorted(indices, key=lambda index: (lengths[index], index))
        batches.extend(indices[start:start + batch_size] for start in range(0, len(indices), batch_size))
    order = [index for batch in batches for index in batch]
    if sorted(order) != list(range(len(pairs))):
        raise ValueError("batch plan lost or duplicated a pair")
    return {"order": order, "batches": batches,
            "attention_units": sum(len(batch) * max(lengths[index] for index in batch) ** 2 for batch in batches),
            "padded_tokens": sum(len(batch) * max(lengths[index] for index in batch) for batch in batches)}


def restore(order, scores):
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
    """Score each pair alone; bounded concurrency belongs to the supplied executor.

    Dynamic per-tensor quantization otherwise couples unrelated passages. Never
    return partial scores; drain active calls before the caller releases memory.
    """
    plan(pairs, [1] * len(pairs), 1, False)  # Validate before dispatching work.
    order = list(range(len(pairs))) if order is None else list(order)
    restore(order, [0.] * len(pairs))  # Validate a complete permutation.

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
        return restore(list(range(len(pairs))), values)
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

"""No model, network, source corpus or third-party dependency."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import pathlib
import threading
import random
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from baton_rerank_batches import independent_scores, plan, restore


class RerankBatchTests(unittest.TestCase):
    def test_length_sort_reduces_padding_without_dropping_long_passages(self):
        pairs = [("q", str(i)) for i in range(8)]
        lengths = [512, 32, 512, 32, 512, 32, 512, 32]
        control = plan(pairs, lengths, 4, False)
        aware = plan(pairs, lengths, 4)
        self.assertEqual(aware["order"], [1, 3, 5, 7, 0, 2, 4, 6])
        self.assertEqual(sorted(aware["order"]), list(range(8)))
        self.assertLess(aware["attention_units"], control["attention_units"])
        self.assertLess(aware["padded_tokens"], control["padded_tokens"])
        self.assertEqual(pairs[0], ("q", "0"))

    def test_group_exact_queries_and_restore_interleaved_original_positions(self):
        pairs = [("q1", "a"), ("q2", "b"), ("q1", "c"), ("Q1", "d"), ("q2", "e")]
        result = plan(pairs, [100, 40, 20, 80, 10], 2)
        self.assertEqual(result["order"], [2, 0, 4, 1, 3])
        for batch in result["batches"]:
            self.assertEqual(len({pairs[i][0] for i in batch}), 1)
        self.assertEqual(restore(result["order"], [.2, .0, .4, .1, .3]), [.0, .1, .2, .3, .4])

    def test_equal_lengths_are_stable_and_batch_size_is_bounded(self):
        pairs = [("q", "duplicate")] * 9
        result = plan(pairs, [10] * 9, 4)
        self.assertEqual(result["order"], list(range(9)))
        self.assertEqual(list(map(len, result["batches"])), [4, 4, 1])

    def test_empty_and_single_inputs(self):
        self.assertEqual(plan([], [], 8)["attention_units"], 0)
        self.assertEqual(restore([], []), [])
        self.assertEqual(plan([("q", "")], [3], 8)["order"], [0])
        self.assertEqual(restore([0], [0]), [0.])

    def test_invalid_lengths_pairs_or_batch_size_fail(self):
        for length in [0, -1, True, 3.5, "5", None]:
            with self.subTest(length=length), self.assertRaises(ValueError):
                plan([("q", "t")], [length])
        for batch in [0, -1, True, 1.5, None]:
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                plan([], [], batch)
        for pair in ["qt", ("q",), ("q", "t", "x"), ("q", None)]:
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                plan([pair], [1])
        with self.assertRaises(ValueError):
            plan([("q", "t")], [])

    def test_invalid_permutation_or_scores_fail_not_silent_zero(self):
        for order in [[0, 0], [0, 2], [0, True], [0, "1"]]:
            with self.subTest(order=order), self.assertRaises(ValueError):
                restore(order, [.1, .2])
        for score in [True, None, "0.1", float("nan"), float("inf")]:
            with self.subTest(score=score), self.assertRaises(ValueError):
                restore([0], [score])
        with self.assertRaises(ValueError):
            restore([0, 1], [.1])

    def test_many_random_shapes_preserve_every_pair_and_score_identity(self):
        rng = random.Random(731)
        for size in range(1, 100):
            pairs = [(str(rng.randrange(4)), str(index)) for index in range(size)]
            lengths = [rng.randrange(1, 513) for _ in pairs]
            result = plan(pairs, lengths, 8)
            scores = [index / 100 for index in result["order"]]
            self.assertEqual(restore(result["order"], scores), [i / 100 for i in range(size)])
            self.assertTrue(all(len(b) <= 8 for b in result["batches"]))


class IndependentScoreTests(unittest.TestCase):
    def test_single_pairs_all_positions_zero_and_schedule_invariance(self):
        pairs = [("q1", "a"), ("q2", "b"), ("q1", "c")]
        for order in [None, [2, 0, 1], [1, 2, 0]]:
            seen = []
            def score(pair, index):
                seen.append((pair, index))
                return index / 10
            with ThreadPoolExecutor(max_workers=2) as pool:
                result = independent_scores(pairs, score, pool, order=order)
            self.assertEqual(result, [0., .1, .2])
            self.assertEqual(sorted(seen, key=lambda x: x[1]), list(zip(pairs, range(3))))

    def test_executor_bounds_active_calls(self):
        lock, both_started = threading.Lock(), threading.Event()
        active = peak = 0
        def score(pair, index):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    both_started.set()
            self.assertTrue(both_started.wait(3))
            with lock:
                active -= 1
            return index
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = independent_scores([("q", str(i)) for i in range(6)], score, pool)
        self.assertEqual(result, list(map(float, range(6))))
        self.assertEqual(peak, 2)
        self.assertEqual(active, 0)

    def test_empty_invalid_inputs_and_cancel_before_dispatch(self):
        def fail(*args):
            raise AssertionError("model must not run")
        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(independent_scores([], fail, pool), [])
            for order in [[0, 0], [1], [True], [0, 2]]:
                with self.subTest(order=order), self.assertRaises(ValueError):
                    independent_scores([("q", "a")], fail, pool, order=order)
            with self.assertRaises(ValueError):
                independent_scores([("q", None)], fail, pool)
            cancelled = threading.Event()
            cancelled.set()
            with self.assertRaises(asyncio.CancelledError):
                independent_scores([("q", "a")], fail, pool, cancelled)

    def test_invalid_scores_do_not_return_partial_values(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            for value in [True, None, "0", float("nan"), float("inf")]:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    independent_scores([("q", "a"), ("q", "b")],
                                       lambda pair, i: 0 if i == 0 else value, pool)

    def test_error_or_cancellation_drains_active_call_before_return(self):
        for cancel in [False, True]:
            with self.subTest(cancel=cancel):
                started, finish, drained = (threading.Event() for _ in range(3))
                cancelled = threading.Event()
                def score(pair, index):
                    if index == 0:
                        started.set()
                        self.assertTrue(finish.wait(3))
                        drained.set()
                        return 0
                    self.assertTrue(started.wait(3))
                    if cancel:
                        cancelled.set()
                    finish.set()
                    if not cancel:
                        raise RuntimeError("inference failed")
                    return 1
                with ThreadPoolExecutor(max_workers=2) as pool:
                    with self.assertRaises(asyncio.CancelledError if cancel else RuntimeError):
                        independent_scores([("q", "a"), ("q", "b")], score, pool, cancelled)
                    self.assertTrue(drained.is_set())


if __name__ == "__main__":
    unittest.main()

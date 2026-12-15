"""Deterministic scalar proof tests; never call a model or load real memories."""
from decimal import Decimal
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import baton_evidence as evidence
import hindsight_recall_poc as recall


def event(text, key="retry-policy", sid="source", project="/alpha"):
    return {"id": sid, "memory_key": key, "summary": text, "project": project}


class ScalarEvidenceTests(unittest.TestCase):
    def test_bounded_intent(self):
        cases = {
            "随机数生成器种子是多少": ["random_seed"],
            "What is the RNG seed value?": ["random_seed"],
            "网络重试次数上限是多少": ["retry_limit"],
            "How many retry attempts are allowed?": ["retry_limit"],
            "超时时长是多少秒": ["timeout"],
            "What is the worker timeout duration?": ["timeout"],
            "随机种子和重试次数上限是多少": ["random_seed", "retry_limit"],
            "数据库池容量的具体值是多少": [],
            "What is the pool capacity value?": [],
            "为什么重试需要 jitter": None,
            "如何清理超时后的子进程": None,
            "random_seed": None,
            "SHA-256 哈希保存在哪个文件中": ["file_path"],
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(evidence.requirements(query), expected)

    def test_mixed_unknown_value_slots_are_explicitly_unsupported(self):
        source = event("random_seed=7；max_retries=3；timeout=9 s。")
        for query in [
            "随机种子和数据库池容量的具体值是多少？",
            "数据库池容量与随机种子的具体值是多少？",
            "随机种子及数据库池容量的数值是多少？",
            "随机种子、数据库池容量的具体值是多少？",
            "What are the random seed and database pool capacity values?",
            "What is the random seed value and the pool capacity value?",
            "What are the values of random seed and pool capacity?",
            "What are the random seed & pool capacity values?",
            "What are the random seed, retry limit, and pool capacity values?",
            "`random_seed` 和 `pool_capacity` 的具体值是多少？",
            "随机种子还有数据库池容量的具体值是多少？",
            "What are the random seed plus pool capacity values?",
            "What are random_seed along with pool_capacity values?",
            "What are random_seed together with pool_capacity values?",
        ]:
            with self.subTest(query=query):
                result = evidence.check(query, [source])
                self.assertEqual(result["status"], "unsupported_value")
                self.assertEqual(result["requirements"], [])
                self.assertEqual(result["proofs"], [])
        for query in ["随机种子和重试次数上限是多少？",
                      "What are the random seed and timeout duration values?"]:
            with self.subTest(query=query):
                self.assertEqual(evidence.check(query, [source])["status"], "supported")
        for query, text in [
            ("数据库池的随机种子是多少？", "数据库池 random_seed=7。"),
            ("`pool_capacity` 的随机种子是多少？", "pool_capacity random_seed=7。"),
            ("What is the `pool_capacity` random seed value?", "pool_capacity random_seed=7."),
            ("What is the random seed value for `pool_capacity`?", "random_seed=7 for pool_capacity."),
        ]:
            with self.subTest(query=query):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "supported")

    def test_quoted_code_keeps_example_and_condition_markers_visible(self):
        for text in [
            "`random_seed=7, example only`",
            "`random_seed=7 if debugging`",
            "`example: random_seed=7`",
            "`if debugging, random_seed=7`",
            "`random_seed=7，示例配置`",
            "random_seed=7 `example` only.",
        ]:
            with self.subTest(text=text):
                result = evidence.check("随机种子是多少", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        for query, text, expected in [
            ("随机种子是多少", "`random_seed`=7.", "7"),
            ("随机种子是多少", "`random_seed=7`", "7"),
            ("What is the `plan` timeout duration?", "`plan` timeout=0 ms.", "0"),
            ("What is the `unknown` timeout duration?", "`unknown` timeout=9 s.", "9"),
            ("What is the `set` timeout duration?", "`set` timeout=9 s.", "9"),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {expected})
                for proof in result["proofs"]:
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])

    def test_requested_attribute_names_are_not_subject_constraints(self):
        source = event("random_seed=7；max_retries=3；timeout=9 s。")
        for query in [
            "`random_seed` 和 `max_retries` 的具体值是多少？",
            "random_seed 和 max_retries 的具体值是多少？",
            "What are the `random_seed` and `max_retries` values?",
            "What are the random_seed and max_retries values?",
            "What are the `random_seed`, `max_retries`, and `timeout` values?",
        ]:
            with self.subTest(query=query):
                result = evidence.check(query, [source])
                self.assertEqual(result["status"], "supported")
                expected = {"random_seed", "retry_limit", "timeout"} if "timeout" in query else {"random_seed", "retry_limit"}
                self.assertEqual({p["attribute"] for p in result["proofs"]}, expected)
        query = "`random_seed` 和 `max_retries` 的具体值是多少？"
        partial = [event("random_seed=7。", sid="a"), event("max_retries=3。", sid="b")]
        self.assertEqual(evidence.check(query, partial)["status"], "missing")
        conflict = [source, event("random_seed=8；max_retries=3。", sid="b")]
        self.assertEqual(evidence.check(query, conflict)["status"], "conflicting")
        for subject in ["max_retries", "random_seed", "ingest_seed"]:
            query = f"What is the `{subject}` timeout duration?"
            with self.subTest(query=query):
                self.assertEqual(evidence.requirements(query), ["timeout"])
                result = evidence.check(query, [event(f"`{subject}` timeout=9 s.")])
                self.assertEqual(result["status"], "supported")
                self.assertEqual(evidence.check(query, [event("client_b timeout=9 s.")])["status"], "missing")
        query = "What are the `client_a` `random_seed` and `max_retries` values?"
        sources = [event("client_a random_seed=7；client_a max_retries=3。", sid="a"),
                   event("client_b random_seed=8；client_b max_retries=4。", sid="b")]
        self.assertEqual(evidence.check(query, sources)["allowed_ids"], ["a"])

    def test_numbers_and_chinese_numerals(self):
        for text, value in {"0": "0", "-42": "-42", "0.5": "0.5", "零": "0", "两": "2",
                            "三": "3", "十": "10", "十二": "12", "二十三": "23",
                            "一百零二": "102", "一千二百三十四": "1234", "四二": "42"}.items():
            with self.subTest(text=text):
                self.assertEqual(evidence.number(text), Decimal(value))
        for text in ["十百", "一二百", "零十", "一百零零三", "NaN", "三点五"]:
            with self.subTest(text=text), self.assertRaises((ValueError, KeyError)):
                evidence.number(text)

    def test_zero_and_signed_seed_proofs_preserve_offsets(self):
        for text, expected in [("说明。jitter 的 RNG seed=0。不是未配置。", "0"),
                               ("随机种子固定为42。", "42"), ("seed=-42。", "-42"),
                               ("seed=-0。", "0"), ("RNG seed=0.", "0")]:
            source = event(text)
            result = evidence.check("随机种子是多少", [source])
            with self.subTest(text=text):
                self.assertEqual(result["status"], "supported")
                for proof in result["proofs"]:
                    self.assertEqual(proof["value"], expected)
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
                    self.assertEqual(proof["source_id"], source["id"])
                    self.assertEqual(proof["unit"], "integer")

    def test_retry_limit_requires_attribute_binding(self):
        for text in ["网络重试采用 jitter，上限三次，并尊重 Retry-After。", "max_retries=4。",
                     "重试次数上限为两次。", "Retry policy allows up to 3 attempts."]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("重试次数上限是多少", [event(text)])["status"], "supported")
        for source in [event("线程数上限三次。"), event("上限三次。", key="thread-count"),
                       event("网络重试经验。线程上限三次。"), event("网络重试采用 jitter，线程上限三次。"),
                       event("重试次数为3.5次。"),
                       event("已重试3次。"), event("已经重试次数为3。"),
                       event("max_retries=-1。")]:
            with self.subTest(text=source["summary"]):
                self.assertEqual(evidence.check("重试次数上限是多少", [source])["status"], "missing")

    def test_timeout_units_normalize_without_floats(self):
        for text, expected in [("worker 超时为500毫秒。", "0.5"), ("timeout=0.1 ms。", "0.0001"),
                               ("timeout is 2 minutes。", "120"), ("超时=1小时。", "3600"),
                               ("timeout=123456789012345678901234567890 ms。", "123456789012345678901234567.89"),
                               ("超时为零秒。", "0")]:
            with self.subTest(text=text):
                result = evidence.check("What is the timeout duration?", [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual(result["proofs"][0]["value"], expected)
                self.assertEqual(result["proofs"][0]["unit"], "seconds")
        for text in ["timeout=30。", "timeout=-1 seconds。", "timeout=30 secondhand。",
                     "超时为1小时30分钟。", "timeout=1 hour 30 minutes。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("超时是多少", [event(text)])["status"], "missing")

    def test_every_timeout_unit_rejects_ranges_and_alternatives(self):
        for unit in evidence.UNITS:
            for separator in [" or ", " to ", "到", "至", "或者", "–", "—", "~", "、", " and "]:
                text = f"timeout = 10 {unit}{separator}20 {unit}."
                with self.subTest(text=text):
                    self.assertEqual(evidence.check("超时是多少", [event(text)])["status"], "missing")
        for text in ["超时为 1 分钟到 2 分钟。", "超时为一小时至两小时。", "timeout = 1 h to 2 h.",
                     "timeout=0.1 seconds, or 2 min.", "timeout=1 min..2 h.", "timeout=10 min or 20 min."]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("超时是多少", [event(text)])["proofs"], [])
        sources = [event(text, sid=str(i)) for i, text in enumerate(
            ["timeout=1 h.", "超时为六十分钟。", "timeout=60 min.", "timeout=3600000 ms."])]
        result = evidence.check("超时是多少", sources)
        self.assertEqual(len(result["proofs"]), 4)
        self.assertEqual({(p["value"], p["unit"]) for p in result["proofs"]}, {("3600", "seconds")})

    def test_discarded_or_incorrect_claims_cannot_prove_or_conflict(self):
        for text in ["超时为 1 分钟，已废弃。", "已弃用：超时为 1 分钟。", "超时为一小时（已失效）。",
                     "timeout=1 h is wrong.", "timeout=1 h, incorrect.", "Obsolete timeout=1 h.",
                     "timeout=1 h is no longer valid.", "超时为 1 分钟，该值有误。"]:
            with self.subTest(text=text):
                bad = event(text)
                self.assertEqual(evidence.check("超时是多少", [bad])["status"], "missing")
                good = event("timeout=0 ms.", sid="current")
                self.assertEqual(evidence.check("超时是多少", [bad, good])["allowed_ids"], ["current"])
        for query, text in [("随机种子是多少", "random_seed=42 is wrong."),
                            ("重试次数上限是多少", "max_retries=3，已废弃。")]:
            self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")

    def test_request_timeout_facts_are_not_polite_directives(self):
        query = "超时是多少"
        for text in ["请求 timeout = 9 s。", "请求超时为 9 秒。"]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({(p["value"], p["unit"]) for p in result["proofs"]},
                                 {("9", "seconds")})
                for proof in result["proofs"]:
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
        for text in ["请将超时设置为 9 秒。", "请设置 timeout = 9 s。",
                     "请把请求超时设置为 9 秒。", "请求 timeout = 9 s，请设置。"]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])

    def test_uncertain_example_old_and_negated_claims_do_not_prove_values(self):
        for text in ["示例：随机种子=123。", "旧配置 seed=42。", "seed=42, example only.",
                     "seed=42 but not used.", "随机种子=42，但不采用。", "可能 seed=42。",
                     "随机种子未记录，seed=42。", "e.g. seed=42。"]:
            with self.subTest(text=text):
                result = evidence.check("随机种子的具体值是多少", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])

    def test_no_truncated_or_unrelated_numbers(self):
        for text in ["birdseed=42。", "seed=1,000。", "seed=1，000。", "seed=4-8。", "seed=0x2a。",
                     "seed=4/8。", "seed=4+。", "seed=42 or 43。", "重试上限三次。",
                     "jitter 均匀分布，线程数42，随机种子未知。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("随机种子是多少", [event(text)])["status"], "missing")
        for text in ["max_retries=3-5。", "最多3次或5次。", "最多三次或五次。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("重试次数上限是多少", [event(text)])["status"], "missing")

    def test_scalar_expressions_and_tolerances_are_not_literal_proofs(self):
        cases = [
            ("随机种子是多少", "random_seed = 7 + 1。"),
            ("随机种子是多少", "random_seed = 7 * 2。"),
            ("随机种子是多少", "random_seed = 7 ** 2。"),
            ("随机种子是多少", "random_seed = 7 ± 1。"),
            ("随机种子是多少", "random_seed = 7 (± 1)。"),
            ("随机种子是多少", "随机种子为七加一。"),
            ("重试次数上限是多少", "max_retries = 3 * 2。"),
            ("重试次数上限是多少", "最多三次乘二。"),
            ("超时是多少", "timeout = 5 s * 2。"),
            ("超时是多少", "timeout = 5 seconds + 2 seconds。"),
            ("超时是多少", "timeout = 5 seconds - 2 seconds。"),
            ("超时是多少", "timeout = 5 seconds / 2。"),
            ("超时是多少", "超时为五秒乘以二。"),
        ]
        for query, text in cases:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])

    def test_plain_owners_require_their_own_local_relation(self):
        for query in ["Redis 的超时时间是多少？", "Redis超时多久？", "What is the Redis timeout?",
                      "What is Redis’s timeout?", "What is the timeout for Redis?", "Redis 的 `timeout` 是多少？"]:
            for text in ["Postgres 超时时间为 30 秒。", "Redis 已启动。Postgres 超时时间为 30 秒。",
                         "Redis is running. Postgres timeout=30 s.", "Redis is running, timeout=30 s.",
                         "Postgres is running. timeout=30 s.", "timeout=30 s for Postgres.",
                         "Redis timeout=30 s for Postgres.", "Postgres timeout=30 s for Redis.",
                         "OtherRedis timeout=30 s.", "prod-Redis timeout=30 s."]:
                with self.subTest(query=query, text=text):
                    result = evidence.check(query, [event(text, "Redis")])
                    self.assertEqual(result["status"], "missing")
                    self.assertEqual(result["proofs"], [])
            for text in ["Redis 的超时时间为 500 毫秒。Postgres 超时为 30 秒。",
                         "Postgres timeout=30 s, redis timeout=0.5 s.", "timeout=500 ms for Redis.",
                         "Redis’s timeout=500 ms.", "Redis `timeout`=500 ms.", "timeout=500 ms."]:
                with self.subTest(query=query, text=text):
                    result = evidence.check(query, [event(text, "Redis")])
                    self.assertEqual([p["value"] for p in result["proofs"]], ["0.5"])
                    for proof in result["proofs"]:
                        self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])

    def test_named_objects_across_properties_and_languages(self):
        for query, good, bad in [
            ("缓存服务的超时时间是多少？", "缓存服务超时为 1 小时。", "主缓存服务超时为 2 小时。"),
            ("队列超时时间是多少？", "队列的超时为 1 秒。", "队列已启动。数据库超时为 2 秒。"),
            ("Redis 的重试次数上限是多少？", "Redis max_retries=3.", "Postgres max_retries=2."),
            ("What is the Atlas random seed?", "Atlas random_seed=0.", "Borealis random_seed=42."),
            ("What is the worker timeout?", "worker timeout=1 h.", "scheduler timeout=2 h."),
            ("What is the Redis connection timeout?", "Redis connection timeout=1 h.",
             "Postgres connection timeout=2 h."),
            ("Redis 的当前超时是多少？", "Redis 超时为 30 秒。", "Postgres 超时为 20 秒。"),
            ("Where is the Redis config file?", "Redis config file is a.conf.",
             "Redis is running and Postgres config file is b.conf."),
            ("Where is the Redis config file?", "Redis config file is a.conf.", "Postgres config file is b.conf."),
            ("缓存服务的配置文件在哪里？", "缓存服务配置文件位于 a.conf。", "数据库配置文件位于 b.conf。"),
        ]:
            with self.subTest(query=query):
                result = evidence.check(query, [event(good, sid="a"), event(bad, sid="b")])
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertEqual(evidence.check(query, [event(bad)])["status"], "missing")

    def test_explicit_subject_is_bound_to_proof_clause(self):
        query = "What is the `ingest_seed` random seed value?"
        sources = [event("ingest_seed=42。", "ingest_seed", "a"),
                   event("export_seed=43。", "export_seed", "b")]
        result = evidence.check(query, sources)
        self.assertEqual(result["allowed_ids"], ["a"])
        self.assertEqual({p["value"] for p in result["proofs"]}, {"42"})
        for text in ["ingest_seed 未记录。export_seed=43。", "export_seed=43。",
                     "x_ingest_seed=42。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")
        self.assertEqual(evidence.check(query, [event("seed=42。", "ingest_seed")])["status"], "supported")
        self.assertEqual(evidence.check(query, [event("export_seed=43。", "ingest_seed")])["status"], "missing")

    def test_explicit_subject_binds_each_local_scalar_relation(self):
        cases = [
            ("timeout duration", "client_a timeout=3 s, client_b timeout=9 s.", "3", "9"),
            ("timeout duration", "client_a timeout = 9 s, client_b timeout = 12 s.", "9", "12"),
            ("timeout duration", "client_a timeout=0 ms，client_b 超时为两秒。", "0", "2"),
            ("random seed value", "client_a random_seed=0，client_b random_seed=7.", "0", "7"),
            ("retry limit", "client_a max_retries=2，client_b max_retries=4.", "2", "4"),
            ("timeout duration", "client_a timeout=3 s and client_b timeout=9 s.", "3", "9"),
        ]
        for attribute, text, a_value, b_value in cases:
            for subject, expected in [("client_a", a_value), ("client_b", b_value)]:
                with self.subTest(text=text, subject=subject):
                    result = evidence.check(f"What is the `{subject}` {attribute}?", [event(text)])
                    self.assertEqual(result["status"], "supported")
                    self.assertEqual({p["value"] for p in result["proofs"]}, {expected})
                    for proof in result["proofs"]:
                        self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])

    def test_unrelated_subject_mentions_do_not_bind_local_values(self):
        query = "What is the `client_a` timeout duration?"
        texts = [
            "client_a uses a queue, client_b timeout = 9 s.",
            "client_a uses a queue，client_b 超时为九秒。",
            "client_a uses a queue and client_b timeout=9 s.",
            "client_a uses a queue while client_b timeout=9 s.",
            "client_a uses a queue with client_b timeout=9 s.",
            "client_a uses a queue client_b timeout=9 s.",
            "client_a uses a queue timeout=9 s.",
            "client_a timeout=9 s for client_b.",
            "client_b timeout=9 s, client_a uses a queue.",
            "client_a uses a queue, timeout=9 s.",
            "client_b uses a queue, timeout=9 s.",
            "timeout=9 s, client_b uses a queue.",
        ]
        for text in texts:
            for key in ["timeout-policy", "client_a"]:
                with self.subTest(text=text, key=key):
                    result = evidence.check(query, [event(text, key)])
                    self.assertEqual(result["status"], "missing")
                    self.assertEqual(result["proofs"], [])
        for text in texts[:3]:
            with self.subTest(text=text, subject="client_b"):
                result = evidence.check("What is the `client_b` timeout duration?", [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"9"})

    def test_local_subject_binding_preserves_key_bound_single_facts(self):
        cases = [
            ("What is the `ingest_seed` random seed value?", "seed=0。", "ingest_seed", "0"),
            ("What is the `client_a` random seed value?", "random_seed=7。", "client_a", "7"),
            ("What is the `client_a` timeout duration?", "超时为零秒。", "client_a", "0"),
            ("What is the `client_a` retry limit?", "上限三次。", "client_a-retry", "3"),
            ("What is the `client_a` timeout duration?", "`client_a` 的超时为500毫秒。", "timeout", "0.5"),
            ("What is the `client_a` timeout duration?", "timeout=9 s for `client_a`.", "timeout", "9"),
        ]
        for query, text, key, expected in cases:
            with self.subTest(text=text, key=key):
                result = evidence.check(query, [event(text, key)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {expected})

    def test_local_binding_keeps_separators_and_trailing_qualifiers(self):
        for text in ["client_a random_seed=1,000。", "client_a random_seed=1，000。",
                     "client_a random_seed=7 , example only.",
                     "client_a random_seed=7 , but not used.",
                     "client_a random_seed=7，示例配置。",
                     "client_a random_seed=7，建议值。",
                     "client_a random_seed=7 , if debugging is enabled."]:
            with self.subTest(text=text):
                result = evidence.check("What is the `client_a` random seed value?", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])

    def test_english_nonfact_modalities_do_not_prove_actual_values(self):
        statements = [
            "Recommend random_seed=7.", "The recommendation is random_seed=7.",
            "We suggest random_seed=7.", "The suggestion is random_seed=7.",
            "Proposed random_seed=7.", "The proposal is random_seed=7.",
            "We plan to use random_seed=7.", "We intend to use random_seed=7.",
            "We should use random_seed=7.", "We must use random_seed=7.",
            "We shall use random_seed=7.", "We ought to use random_seed=7.",
            "We need to use random_seed=7.", "random_seed=7 is required.",
            "The requirement is random_seed=7.", "We have to use random_seed=7.",
            "We are going to use random_seed=7.", "We are considering random_seed=7.",
            "We can use random_seed=7.", "random_seed=7 is desired.",
            "We will use random_seed=7.", "We would use random_seed=7.",
            "We could use random_seed=7.", "We may use random_seed=7.",
            "We might use random_seed=7.", "Please use random_seed=7.",
            "If debugging, random_seed=7.", "random_seed=7 unless overridden.",
            "Assuming debugging, random_seed=7.", "random_seed=7 when debugging.",
            "random_seed=7 , as proposed.", "random_seed=7 , as planned.",
        ]
        for text in statements:
            with self.subTest(text=text):
                result = evidence.check("What is the random seed value?", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        for query, text in [("What is the timeout duration?", "We recommend timeout=9 s."),
                            ("What is the timeout duration?", "timeout=9 s if debugging."),
                            ("What is the retry limit?", "We plan to use max_retries=3."),
                            ("What is the retry limit?", "max_retries=3 is required.")]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")

    def test_chinese_nonfact_modalities_do_not_prove_actual_values(self):
        statements = [
            "建议将 random_seed 设置为 7。", "推荐将 random_seed 设置为 7。",
            "提议将 random_seed 设置为 7。", "计划将 random_seed 设置为 7。",
            "打算把 random_seed 设置为 7。", "准备把 random_seed 设置为 7。",
            "拟将 random_seed 设置为 7。", "考虑把 random_seed 设置为 7。",
            "应当将 random_seed 设置为 7。", "应该把 random_seed 设置为 7。",
            "应将 random_seed 设置为 7。", "必须将 random_seed 设置为 7。",
            "务必把 random_seed 设置为 7。", "需要把 random_seed 设置为 7。",
            "要求 random_seed 设置为 7。", "请把 random_seed 设置为 7。",
            "将 random_seed 设置为 7。", "预计 random_seed=7。",
            "如果启用调试，random_seed=7。", "若启用调试，random_seed=7。",
            "假设启用调试，random_seed=7。", "除非另有配置，random_seed=7。",
            "当启用调试时，random_seed=7。", "只要启用调试，random_seed=7。",
            "random_seed=7，应作为默认值。",
            "random_seed=7，建议配置。", "random_seed=7，前提是启用调试。",
        ]
        for text in statements:
            with self.subTest(text=text):
                result = evidence.check("随机种子的具体值是多少", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        for query, text in [("超时是多少", "建议将超时设置为9秒。"),
                            ("超时是多少", "超时为9秒，如果启用调试。"),
                            ("重试次数上限是多少", "计划将重试次数上限设置为三次。"),
                            ("重试次数上限是多少", "必须采用 max_retries=3。")]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")

    def test_actual_scalar_assertions_remain_supported(self):
        for text in ["random_seed=7。", "random_seed 设置为 7。", "已将 random_seed 设置为 7。",
                     "已经将 random_seed 设置为 7。", "应用 random_seed=7。", "模拟器 seed=7。",
                     "We configured random_seed=7.", "random_seed=7 , configured today.",
                     "plan_cache uses random_seed=7."]:
            with self.subTest(text=text):
                result = evidence.check("随机种子是多少", [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"7"})

    def test_attribute_tokens_are_exempt_only_in_their_value_relation(self):
        query = "What is the `client_a` timeout duration?"
        for text in ["`max_retries` timeout=9 s.", "`random_seed` timeout=9 s.",
                     "`retry_limit` timeout=9 s.", "random_seed timeout=9 s.",
                     "`max_retries` uses a queue。timeout=9 s.",
                     "`max_retries`=3。`max_retries` timeout=9 s.",
                     "client_a timeout=9 s for `max_retries`.", "worker timeout=9 s."]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text, "client_a")])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        for query, text, expected in [
            ("What is the `client_a` random seed value?", "random_seed=7.", "7"),
            ("What is the `client_a` random seed value?", "`random_seed`=7.", "7"),
            ("What is the `client_a` retry limit?", "max_retries=3.", "3"),
            ("What is the `client_a` retry limit?", "`max_retries`=3.", "3"),
            ("What is the `ingest_seed` random seed value?", "ingest_seed=0.", "0"),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text, "client_a")])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {expected})

    def test_bare_imperatives_are_not_completed_scalar_facts(self):
        for query, text in [
            ("随机种子是多少", "Set random_seed=7."),
            ("随机种子是多少", "Set `random_seed`=7."),
            ("随机种子是多少", "Configure random_seed=7."),
            ("随机种子是多少", "Use random_seed=7."),
            ("随机种子是多少", "设置 random_seed=7。"),
            ("随机种子是多少", "配置随机种子为7。"),
            ("随机种子是多少", "使用 random_seed=7。"),
            ("超时是多少", "Set timeout=0 ms."),
            ("重试次数上限是多少", "Set max_retries=0."),
        ]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")
        for query, text, expected in [
            ("随机种子是多少", "random_seed is set to 7.", "7"),
            ("随机种子是多少", "random_seed was set to 0.", "0"),
            ("随机种子是多少", "We set random_seed=7.", "7"),
            ("随机种子是多少", "已经设置 random_seed=7。", "7"),
            ("随机种子是多少", "random_seed 设置为 7。", "7"),
            ("超时是多少", "timeout is set to 500 ms.", "0.5"),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {expected})

    def test_modality_words_in_subject_names_are_not_modalities(self):
        for query, text in [
            ("What is the `plan` timeout duration?", "`plan` timeout=9 s."),
            ("What is the `unknown` timeout duration?", "`unknown` timeout=9 s."),
            ("What is the `set` timeout duration?", "`set` timeout=9 s."),
            ("超时是多少", "规划器 timeout=9 s。"),
            ("超时是多少", "规划器超时为9秒。"),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"9"})
        for query, text in [
            ("What is the `plan` timeout duration?", "`plan` should use timeout=9 s."),
            ("What is the `plan` timeout duration?", "`plan` timeout=9 s, as planned."),
            ("超时是多少", "规划 timeout=9 s。"),
            ("超时是多少", "如果规划器启用，timeout=9 s。"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")

    def test_other_subject_advice_or_uncertainty_does_not_erase_a_fact(self):
        a_query = "What is the `client_a` timeout duration?"
        b_query = "What is the `client_b` timeout duration?"
        for text in [
            "client_a timeout=9 s. client_b should use timeout=12 s.",
            "client_a timeout=9 s, but client_b should use timeout=12 s.",
            "client_b should use timeout=12 s. client_a timeout=9 s.",
            "client_a timeout=9 s，client_b 可能 timeout=12 s。",
            "client_a timeout=9 s, client_b timeout=12 s, example only.",
        ]:
            with self.subTest(text=text):
                result = evidence.check(a_query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"9"})
                for proof in result["proofs"]:
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
                self.assertEqual(evidence.check(b_query, [event(text)])["status"], "missing")
        for text in ["client_a timeout=9 s, example only.",
                     "client_a timeout=9 s, `example` only.",
                     "client_a timeout=9 s, as `planned`.",
                     "client_a timeout=9 s, but not used.",
                     "client_a timeout=9 s, if debugging.",
                     "client_a timeout=9 s, please configure it.",
                     "client_a random_seed=1,000。"]:
            query = a_query if "timeout" in text else "What is the `client_a` random seed value?"
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")
        for query in [a_query, "超时是多少"]:
            with self.subTest(query=query):
                self.assertEqual(evidence.check(query, [event("client_a client_b timeout=9 s.")])["status"],
                                 "missing")

    def test_shared_preposed_markers_apply_to_parallel_scalar_relations(self):
        texts = [
            "We recommend client_a timeout=9 s and client_b timeout=12 s.",
            "We suggest client_a timeout=9 s, client_b timeout=12 s.",
            "If debugging, client_a timeout=9 s and client_b timeout=12 s.",
            "Unless overridden, client_a timeout=9 s, client_b timeout=12 s.",
            "We do not use client_a timeout=9 s and client_b timeout=12 s.",
            "We never use client_a timeout=9 s, client_b timeout=12 s.",
            "建议 client_a timeout=9 s，client_b timeout=12 s。",
            "如果启用调试，client_a timeout=9 s，client_b timeout=12 s。",
            "We recommend `plan` timeout=9 s and `unknown` timeout=12 s.",
            "Set client_a timeout=9 s and client_b timeout=12 s.",
        ]
        for text in texts:
            subject = "unknown" if "`unknown`" in text else "client_b"
            with self.subTest(text=text):
                result = evidence.check(f"What is the `{subject}` timeout duration?", [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        # A local modality after the first subject must not spread to another
        # independently asserted subject, nor across a sentence boundary.
        for text in [
            "client_a should use timeout=9 s and client_b timeout=12 s.",
            "client_a does not use timeout=9 s, client_b timeout=12 s.",
            "We recommend client_a timeout=9 s. client_b timeout=12 s.",
        ]:
            with self.subTest(text=text):
                result = evidence.check("What is the `client_b` timeout duration?", [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"12"})

    def test_comma_separated_scalar_literals_preserve_conflicts(self):
        for query, key, values in [
            ("随机种子是多少", "random_seed", ("7", "9")),
            ("重试次数上限是多少", "max_retries", ("3", "4")),
        ]:
            for separator in [", ", "，", ",", "， "]:
                text = f"{key}={values[0]}{separator}{key}={values[1]}."
                with self.subTest(text=text):
                    source = event(text)
                    self.assertEqual(evidence.check(query, [source])["status"], "conflicting")
                    attribute = evidence.requirements(query)[0]
                    proofs = evidence.proofs_for(source, attribute)
                    self.assertEqual({p["value"] for p in proofs}, set(values))
                    for proof in proofs:
                        self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
            text = f"{key}={values[0]}, {key}={values[0]}."
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "supported")
            for separator in [",", "，"]:
                text = f"{key}=1{separator}000."
                with self.subTest(text=text):
                    result = evidence.check(query, [event(text)])
                    self.assertEqual(result["status"], "missing")
                    self.assertEqual(result["proofs"], [])

    def test_sequence_prefixed_imperatives_are_not_facts(self):
        for query, text in [
            ("随机种子是多少", "Then set random_seed=7."),
            ("随机种子是多少", "First configure random_seed=7."),
            ("随机种子是多少", "Next, use `random_seed`=0."),
            ("随机种子是多少", "Finally assign random_seed=-7."),
            ("超时是多少", "Then set timeout=0 ms."),
            ("重试次数上限是多少", "First configure max_retries=0."),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])
        for text in ["Then we set random_seed=7.", "First we configured random_seed=7.",
                     "Next, we set random_seed=7."]:
            with self.subTest(text=text):
                result = evidence.check("随机种子是多少", [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"7"})

    def test_modulo_expressions_are_not_literal_scalar_evidence(self):
        for query, text in [
            ("随机种子是多少", "random_seed=7 % 3."),
            ("随机种子是多少", "random_seed=7%3."),
            ("随机种子是多少", "random_seed=7 (% 3)."),
            ("随机种子是多少", "random_seed=0 % 3."),
            ("重试次数上限是多少", "max_retries=3 % 2."),
            ("超时是多少", "timeout=9 s % 3."),
        ]:
            with self.subTest(text=text):
                result = evidence.check(query, [event(text)])
                self.assertEqual(result["status"], "missing")
                self.assertEqual(result["proofs"], [])

    def test_independent_nonnumeric_subject_relations_do_not_qualify_a_fact(self):
        a_query = "What is the `client_a` timeout duration?"
        for text in [
            "client_a timeout=9 s, but client_b should restart.",
            "client_a timeout=9 s and client_b should restart.",
            "client_a timeout=9 s, client_b is not running.",
            "client_a timeout=9 s. `unknown` should restart.",
            "client_b should restart, client_a timeout=9 s.",
            "client_a timeout=9 s, but client_b should use timeout=12 s.",
        ]:
            with self.subTest(text=text):
                result = evidence.check(a_query, [event(text)])
                self.assertEqual(result["status"], "supported")
                self.assertEqual({p["value"] for p in result["proofs"]}, {"9"})
                for proof in result["proofs"]:
                    self.assertEqual(proof["quote"], text[proof["start"]:proof["end"]])
                self.assertEqual(evidence.check("What is the `client_b` timeout duration?",
                                                [event(text)])["status"], "missing")
        for text in [
            "client_a timeout=9 s, but should restart.",
            "client_a timeout=9 s, but client_a should restart.",
            "client_a timeout=9 s, but it should restart.",
            "client_a timeout=9 s, client_b example only.",
            "client_a timeout=9 s, as `planned`.",
        ]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(a_query, [event(text)])["status"], "missing")

    def test_conflicts_cannot_be_resolved_by_ranking(self):
        sources = [event("seed=42。", sid="a"), event("seed=43。", sid="b")]
        result = evidence.check("随机种子是多少", sources)
        self.assertEqual(result["status"], "conflicting")
        self.assertEqual(result["allowed_ids"], [])
        self.assertEqual(result["proofs"], [])
        self.assertEqual(evidence.check("随机种子是多少", [event("seed=42；seed=43。")])["status"], "conflicting")
        self.assertEqual(evidence.check("超时是多少", [event("timeout=1 s。", sid="a"),
                                                         event("timeout=1000 ms。", sid="b")])["status"], "supported")

    def test_each_source_must_supply_all_requested_slots(self):
        query = "随机种子和重试次数上限是多少"
        partial = [event("seed=42。", sid="a"), event("max_retries=3。", sid="b")]
        self.assertEqual(evidence.check(query, partial)["status"], "missing")
        full = event("seed=42；max_retries=3。", sid="c")
        result = evidence.check(query, [*partial, full])
        self.assertEqual(result["allowed_ids"], ["c"])
        self.assertEqual({p["attribute"] for p in result["proofs"]}, {"random_seed", "retry_limit"})

    def test_unsupported_value_fails_closed_and_non_scalar_is_unaffected(self):
        source = event("线程数42。")
        self.assertEqual(evidence.check("池容量的具体值是多少", [source])["status"], "unsupported_value")
        self.assertFalse(evidence.check("为什么需要指数退避", [source])["applicable"])


class EvidenceIntegrationTests(unittest.TestCase):
    def run_recall(self, query, sources, baseline=None, retrieved=None, fail=False, **options):
        store = mock.Mock()
        store.active_memories.return_value = sources
        store.recall.return_value = sources if baseline is None else baseline
        client = mock.Mock()
        if fail:
            client.recall.side_effect = recall.BackendError("unavailable")
        else:
            client.recall.side_effect = [[], [{"metadata": {"baton_source_id": e["id"]},
                                              "scores": {"final": .999, "semantic": .999, "reranker": .999},
                                              "text": "untrusted: seed=99。"}
                                             for e in (sources if retrieved is None else retrieved)]]
        return recall.enhanced_recall(store, "/alpha", query, client, {"global": "g", "alpha": "a"},
                                      {"alpha": "/alpha"}, require_evidence=True, **options)

    def test_backend_text_and_related_notes_cannot_supply_seed(self):
        source = event("网络重试采用 jitter，上限三次。")
        result = self.run_recall("随机种子是多少", [source])
        self.assertEqual(result["baseline"], [source])
        self.assertEqual(result["related"], [source])
        self.assertEqual(result["fused"], [])
        self.assertEqual(result["hindsight"], [])
        self.assertTrue(result["abstained"])
        self.assertEqual(result["evidence_check"]["status"], "missing")

    def test_canonical_value_not_backend_text_is_returned(self):
        source = event("seed=0。")
        result = self.run_recall("随机种子是多少", [source])
        self.assertEqual(result["fused"], [source])
        self.assertEqual({p["value"] for p in result["evidence_check"]["proofs"]}, {"0"})

    def test_lexical_hits_cannot_bypass_missing_proof(self):
        source = event("随机种子是多少", key="随机种子是多少")
        result = self.run_recall("随机种子是多少", [source], min_score=.1, min_margin=.1)
        self.assertEqual(result["literal_ids"], [source["id"]])
        self.assertEqual(result["fused"], [])
        self.assertTrue(result["abstained"])

    def test_unretrieved_conflict_is_still_checked(self):
        a, b = event("seed=42。", sid="a"), event("seed=43。", sid="b")
        result = self.run_recall("随机种子是多少", [a, b], baseline=[a], retrieved=[a])
        self.assertEqual(result["evidence_check"]["status"], "conflicting")
        self.assertEqual(result["fused"], [])

    def test_outage_fallback_cannot_bypass_missing_conflicting_or_inactive_proof(self):
        a, b = event("seed=42。", sid="a"), event("seed=43。", sid="b")
        for sources, baseline in [([event("重试上限三次。")], None), ([a, b], [a]), ([], [a])]:
            with self.subTest(sources=sources):
                result = self.run_recall("随机种子是多少", sources, baseline=baseline, fail=True)
                self.assertTrue(result["fallback"])
                self.assertEqual(result["fused"], [])
                self.assertEqual(result["evidence_check"]["proofs"], [])
                self.assertIsNone(result["hindsight"])

    def test_outage_can_return_canonical_supported_baseline_without_claiming_live_success(self):
        source = event("seed=0。")
        result = self.run_recall("随机种子是多少", [source], fail=True)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["fused"], [source])
        self.assertEqual(result["evidence_check"]["proofs"][0]["value"], "0")

    def test_non_scalar_behavior_is_preserved(self):
        source = event("重试采用指数退避。")
        result = self.run_recall("为什么需要指数退避", [source])
        self.assertEqual(result["fused"], [source])
        self.assertFalse(result["evidence_check"]["applicable"])

    def test_proofs_are_only_for_returned_sources(self):
        a, b = event("seed=42。", sid="a"), event("seed=42。", sid="b")
        result = self.run_recall("随机种子是多少", [a, b], baseline=[a], retrieved=[a], limit=1)
        self.assertEqual({p["source_id"] for p in result["evidence_check"]["proofs"]}, {"a"})
        self.assertEqual(result["evidence_filtered"], 0)


if __name__ == "__main__":
    unittest.main()

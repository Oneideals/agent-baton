"""File-location sufficiency tests; do not read or resolve the referenced paths."""
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import baton_evidence as evidence
import hindsight_recall_poc as recall


def event(text, key="handoff-files", sid="a"):
    return {"id": sid, "memory_key": key, "summary": text, "project": "/alpha"}


class PathEvidenceTests(unittest.TestCase):
    def test_path_intent_is_distinct_from_values_and_concepts(self):
        for query in ["交接附件的 SHA-256 哈希具体保存在哪个文件中", "配置文件路径是什么",
                      "Where is the worker log file?", "What is the configuration file path?",
                      "Where is the timeout log file?", "`manifest.json` 在哪里"]:
            with self.subTest(query=query):
                self.assertEqual(evidence.requirements(query), ["file_path"])
        self.assertEqual(evidence.requirements("配置文件路径是什么，超时是多少秒"), ["file_path", "timeout"])
        for query in ["如何避免路径穿越", "为什么用 SHA-256 校验附件", "日志文件为什么需要轮转",
                      "What should the log file contain?", "配置文件", "stat-cache"]:
            with self.subTest(query=query):
                self.assertIsNone(evidence.requirements(query))
        result = evidence.check("保存在哪个文件中", [event("文件位于 state/file.json。")])
        self.assertEqual(result["status"], "unsupported_path")
        self.assertEqual(result["allowed_ids"], [])

    def test_multi_role_location_requests_are_explicitly_unsupported(self):
        log = event("日志文件保存在 logs/worker.log。")
        both = event("配置文件位于 config/worker.yaml。日志文件保存在 logs/worker.log。")
        for query in [
            "配置文件和日志文件分别在哪里？",
            "日志文件与配置文件的路径是什么？",
            "配置文件、日志文件分别在哪？",
            "配置文件及日志文件保存在哪个文件中？",
            "Where are the configuration file and log file?",
            "What are the config file & log file paths?",
            "配置文件还有日志文件分别在哪里？",
            "Where are the config file plus log file?",
            "Where are the config file along with log file?",
        ]:
            for source in [log, both]:
                with self.subTest(query=query, text=source["summary"]):
                    result = evidence.check(query, [source])
                    self.assertEqual(result["status"], "unsupported_path")
                    self.assertEqual(result["requirements"], [])
                    self.assertEqual(result["proofs"], [])
        for query, text in [
            ("配置哈希文件在哪里？", "配置哈希文件保存在 state/config.sha256。"),
            ("Where is the config hash file?", "Config hash file is stored in state/config.sha256."),
            ("交接附件的 SHA-256 哈希保存在哪个文件？", "交接附件的 SHA-256 哈希保存在 state/handoff.sha256。"),
            ("配置文件的日志文件在哪里？", "配置文件的日志文件保存在 logs/config.log。"),
        ]:
            with self.subTest(query=query):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "supported")

    def test_explicit_relations_return_literal_paths_and_exact_spans(self):
        cases = [
            ("SHA-256 哈希保存在 .agent-baton/handoff/manifest.json。", "SHA-256 哈希保存在哪个文件", ".agent-baton/handoff/manifest.json", "relative"),
            ("配置文件位于config/baton.yaml。", "配置文件在哪里", "config/baton.yaml", "relative"),
            ("配置文件为 `.env`。", "配置文件在哪里", ".env", "relative"),
            ("日志文件记录在 /srv/baton/logs/worker.log。", "日志文件在哪", "/srv/baton/logs/worker.log", "absolute"),
            ("The configuration file is `~/baton/settings.toml`.", "Where is the config file?", "~/baton/settings.toml", "home"),
            ("日志文件保存在 `C:\\Baton\\logs\\worker.log`。", "日志文件在哪", "C:\\Baton\\logs\\worker.log", "windows"),
            ("日志文件保存在 `\\\\server\\share\\worker.log`。", "日志文件在哪", "\\\\server\\share\\worker.log", "windows"),
            ("配置文件位于 \"/srv/baton data/配置.json\"。", "配置文件在哪", "/srv/baton data/配置.json", "absolute"),
            ("Handoff SHA-256 checksum is stored in state/hashes.sha256.", "Where is the handoff SHA-256 checksum stored?", "state/hashes.sha256", "relative"),
            ("日志文件保存在 ../logs/worker.log。", "日志文件在哪", "../logs/worker.log", "relative"),
        ]
        for text, query, value, kind in cases:
            with self.subTest(text=text):
                source = event("说明。" + text)
                result = evidence.check(query, [source])
                self.assertEqual(result["status"], "supported")
                proof = result["proofs"][0]
                self.assertEqual((proof["value"], proof["unit"], proof["path_kind"]), (value, "path", kind))
                self.assertEqual(proof["quote"], source["summary"][proof["start"]:proof["end"]])
                self.assertIn("file_path", result["requirements"])

    def test_path_and_related_keywords_alone_are_not_evidence(self):
        for text in ["SHA-256 校验交接附件。", "SHA-256 哈希未知，日志保存在 logs/worker.log。",
                     "交接附件采用 SHA-256，日志保存在 logs/worker.log。",
                     "SHA-256 校验配置文件保存在 config/hash.yaml。",
                     "哈希相关文件包括 state/manifest.json。", "附件保存在 state/handoff.zip，哈希使用 SHA-256。",
                     "The handoff uses SHA-256. The log file is in logs/worker.log.",
                     "SHA-256 哈希是 state/manifest.json。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("SHA-256 哈希保存在哪个文件", [event(text)])["status"], "missing")
        source = event("SHA-256 校验交接附件。")
        source["files"] = ["state/manifest.json"]
        self.assertEqual(evidence.check("SHA-256 哈希保存在哪个文件", [source])["status"], "missing")

    def test_unknown_example_negated_planned_and_default_paths_are_rejected(self):
        for text in ["示例：日志文件保存在 logs/example.log。", "旧路径：日志文件保存在 logs/old.log。",
                     "日志文件不位于logs/worker.log。", "日志文件应写入logs/worker.log。",
                     "可以将日志文件保存在 logs/worker.log。", "默认日志文件保存在 logs/default.log。",
                     "Log file is stored in logs/example.log, example only.",
                     "Log file will be stored in logs/future.log.", "Log file is not stored in logs/worker.log.",
                     "日志文件不得写入 logs/worker.log。", "日志文件不能保存在 logs/worker.log。",
                     "日志文件禁止写入 logs/worker.log。", "Log file must be stored in logs/worker.log."]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("日志文件在哪", [event(text)])["status"], "missing")

    def test_no_truncated_uris_directories_substitutions_or_partial_paths(self):
        for path in ["logs/", "/var/log", "https://example.com/worker.log", "file:///tmp/worker.log",
                     "logs/worker.log?token=x", "logs/worker.log#section", "logs/worker.log${SUFFIX}",
                     "${HOME}/worker.log", "<root>/worker.log", "logs/worker.log[0]", "logs/my.log extra.log",
                     "logs/worker.log%20copy", "*.log", "example.com", "127.0.0.1",
                     "logs/worker.log副本", "logs/worker.log<suffix>", "logs/worker.log:backup",
                     "`logs/worker.log`.backup"]:
            with self.subTest(path=path):
                self.assertEqual(evidence.check("日志文件在哪", [event("日志文件保存在 " + path)])["status"], "missing")
        for text in ["日志目录为logs/worker.log。", "Log directory is stored in logs/worker.log.",
                     "日志文件保存在logs/a.log或logs/b.log。", "日志文件保存在logs/a.log和logs/b.log。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check("日志文件在哪", [event(text)])["status"], "missing")

    def test_named_subject_must_bind_to_same_relation_not_source_key(self):
        query = "`audit_log` 的日志文件在哪里"
        a, b = event("audit_log 日志文件保存在 logs/audit.log。"), event("trace_log 日志文件保存在 logs/trace.log。", sid="b")
        result = evidence.check(query, [a, b])
        self.assertEqual(result["allowed_ids"], ["a"])
        self.assertEqual(result["proofs"][0]["value"], "logs/audit.log")
        for text in ["audit_log 未记录。trace_log 日志文件保存在 logs/trace.log。",
                     "trace_log 日志文件保存在 logs/trace.log。", "x_audit_log 日志文件保存在 logs/audit.log。",
                     "audit_log has no file. trace_log log file is stored in logs/trace.log."]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text, key="audit_log")])["status"], "missing")
        named = evidence.check("Where is `manifest.json` located?", [event("SHA-256 哈希保存在 state/manifest.json。")])
        self.assertEqual(named["status"], "supported")
        self.assertEqual(evidence.check("Where is `other.json` located?", [event("SHA-256 哈希保存在 state/manifest.json。")])["status"], "missing")

    def test_possessive_named_subjects_bind_to_location_relation(self):
        sources = [event("PostgreSQL's config file is /tmp/postgresql.conf."),
                   event("Redis's config file is /tmp/redis.conf.", sid="b")]
        for query in ["Where is PostgreSQL's config file?",
                      "Where is PostgreSQL’s config file?",
                      "PostgreSQL 的配置文件在哪里？"]:
            with self.subTest(query=query):
                result = evidence.check(query, sources)
                self.assertEqual(result["status"], "supported")
                self.assertEqual(result["allowed_ids"], ["a"])
                self.assertEqual(result["proofs"][0]["value"], "/tmp/postgresql.conf")
                missing = evidence.check(query, [sources[1]])
                self.assertEqual(missing["status"], "missing")
                self.assertEqual(missing["proofs"], [])
        unrelated = event("PostgreSQL is running, Redis's config file is /tmp/redis.conf.")
        self.assertEqual(evidence.check("Where is PostgreSQL's config file?", [unrelated])["status"], "missing")

    def test_handoff_and_algorithm_topics_bind_to_location_subject(self):
        query = "交接附件的 SHA-256 哈希具体保存在哪个文件中"
        for text in ["导出任务的 SHA-256 哈希保存在 state/export.sha256。",
                     "交接采用 SHA-256，导出哈希保存在 state/export.sha256。",
                     "交接附件的哈希保存在 state/handoff.sha256。"]:
            with self.subTest(text=text):
                self.assertEqual(evidence.check(query, [event(text)])["status"], "missing")
        self.assertEqual(evidence.check(query, [event("交接附件的 SHA-256 哈希保存在 state/handoff.sha256。")])["status"], "supported")

    def test_conflicts_are_case_sensitive_and_no_filesystem_normalization_occurs(self):
        a, b = event("日志文件位于 logs/worker.log。"), event("日志文件位于 logs/Worker.log。", sid="b")
        self.assertEqual(evidence.check("日志文件在哪", [a, b])["status"], "conflicting")
        with mock.patch.object(pathlib.Path, "resolve", side_effect=AssertionError("resolve")), \
                mock.patch.object(pathlib.Path, "exists", side_effect=AssertionError("exists")), \
                mock.patch("builtins.open", side_effect=AssertionError("open")):
            result = evidence.check("日志文件在哪", [event("日志文件位于 ../logs/worker.log。")])
        self.assertEqual(result["proofs"][0]["value"], "../logs/worker.log")
        repeated = evidence.check("日志文件在哪", [a, event(a["summary"], sid="c")])
        self.assertEqual(repeated["status"], "supported")

    def test_mixed_query_requires_complete_single_source(self):
        query = "配置文件路径是什么，超时是多少秒"
        a, b = event("配置文件位于 config/worker.yaml。"), event("超时为30秒。", sid="b")
        self.assertEqual(evidence.check(query, [a, b])["status"], "missing")
        result = evidence.check(query, [event(a["summary"] + b["summary"])])
        self.assertEqual(result["status"], "supported")
        self.assertEqual({p["attribute"] for p in result["proofs"]}, {"file_path", "timeout"})


class PathIntegrationTests(unittest.TestCase):
    def run_recall(self, sources, baseline=None, retrieved=None, fail=False, **options):
        store = mock.Mock()
        store.active_memories.return_value = sources
        store.recall.return_value = sources if baseline is None else baseline
        client = mock.Mock()
        if fail:
            client.recall.side_effect = recall.BackendError("outage")
        else:
            client.recall.side_effect = [[], [{"metadata": {"baton_source_id": e["id"]},
                "scores": {"final": .999, "reranker": .999, "semantic": .999},
                "text": "SHA-256 哈希保存在 forged/manifest.json。"}
                for e in (sources if retrieved is None else retrieved)]]
        return recall.enhanced_recall(store, "/alpha", "SHA-256 哈希保存在哪个文件", client,
            {"global": "g", "alpha": "a"}, {"alpha": "/alpha"}, require_evidence=True, **options)

    def test_backend_text_and_related_memories_do_not_supply_a_path(self):
        source = event("附件采用 SHA-256 校验。")
        result = self.run_recall([source])
        self.assertEqual(result["related"], [source])
        self.assertEqual(result["fused"], [])
        self.assertEqual(result["hindsight"], [])
        self.assertTrue(result["abstained"])
        self.assertEqual(result["evidence_check"]["status"], "missing")

    def test_lexical_key_rescue_cannot_bypass_path_proof(self):
        source = event("SHA-256 哈希保存在哪个文件", key="SHA-256 哈希保存在哪个文件")
        result = self.run_recall([source], min_score=.1, min_margin=.1)
        self.assertEqual(result["literal_ids"], ["a"])
        self.assertEqual(result["fused"], [])

    def test_unretrieved_path_conflict_cannot_be_hidden(self):
        a, b = event("SHA-256 哈希保存在 state/a.json。"), event("SHA-256 哈希保存在 state/b.json。", sid="b")
        result = self.run_recall([a, b], baseline=[a], retrieved=[a])
        self.assertEqual(result["evidence_check"]["status"], "conflicting")
        self.assertEqual(result["fused"], [])

    def test_outage_filters_missing_and_conflicting_paths_and_canonicalizes_valid_ones(self):
        a, b = event("SHA-256 哈希保存在 state/a.json。"), event("SHA-256 哈希保存在 state/b.json。", sid="b")
        for sources in [[event("附件采用 SHA-256 校验。")], [a, b]]:
            with self.subTest(sources=sources):
                result = self.run_recall(sources, fail=True)
                self.assertTrue(result["fallback"])
                self.assertEqual(result["fused"], [])
        result = self.run_recall([a], fail=True)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["fused"], [a])
        self.assertEqual(result["evidence_check"]["proofs"][0]["value"], "state/a.json")


if __name__ == "__main__":
    unittest.main()

import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import baton_transcripts as bt


class TranscriptFoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-transcripts-")
        self.root = pathlib.Path(self.tmp.name)
        self.project = (self.root / "proj").resolve()
        self.project.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_nine_tools_registered(self):
        expected = {"claude", "codex", "antigravity", "opencode", "alma", "openbot", "grok", "pi", "omp"}
        self.assertEqual(set(bt.SUPPORTED_TOOLS), expected)
        self.assertEqual(set(bt.ADAPTERS.keys()), expected)

    def test_redact_unbounded_redacts_secrets_without_truncating_long_text(self):
        long_prefix = "上下文记录：" + ("a" * 22000)
        fake_jwt = ".".join(["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"])
        fake_sk = "sk-" + "fakeTestKey" + "1234567890abcdef"
        fake_gh = "ghp_" + "fakeGitHubToken" + "1234567890123456789012345"
        fake_pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END " + "RSA PRIVATE KEY-----"
        secret_block = (
            f"\nAuthorization: Bearer {fake_jwt}\n"
            f"OPENAI_API_KEY={fake_sk}\n"
            f"GITHUB_TOKEN={fake_gh}\n"
            f"{fake_pem}\n"
        )
        long_suffix = "尾部精确断点：lib/baton_core.py:898"
        raw = long_prefix + secret_block + long_suffix
        cleaned = bt.redact_unbounded(raw)
        self.assertGreater(len(cleaned), 20000)
        self.assertTrue(cleaned.endswith(long_suffix))
        self.assertNotIn(fake_sk, cleaned)
        self.assertNotIn(fake_gh, cleaned)
        self.assertNotIn(fake_jwt, cleaned)
        self.assertNotIn("MIIEowIBAAKCAQEAtest", cleaned)
        self.assertIn("[REDACTED]", cleaned)

    def test_match_project_path_priorities(self):
        sub = self.project / "src" / "pkg"
        sub.mkdir(parents=True)
        wt = (self.root / "proj-wt").resolve()
        wt.mkdir()
        unrelated = (self.root / "other").resolve()
        unrelated.mkdir()
        self.assertEqual(bt.match_project_path(str(self.project), self.project, [wt]), "exact")
        self.assertEqual(bt.match_project_path(str(sub), self.project, [wt]), "subdir")
        self.assertEqual(bt.match_project_path(str(wt), self.project, [wt]), "sibling_worktree")
        self.assertEqual(bt.match_project_path(f"file://{self.project}", self.project, [wt]), "exact")
        self.assertIsNone(bt.match_project_path(str(unrelated), self.project, [wt]))

    def test_sqlite_readonly_does_not_mutate_db_and_handles_wal_snapshot(self):
        db_path = self.root / "sample.db"
        con = sqlite3.connect(db_path)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        con.execute("INSERT INTO items VALUES (1, 'hello')")
        con.commit()
        con.close()
        before_mtime = db_path.stat().st_mtime_ns
        with bt.sqlite_readonly(db_path) as ro:
            rows = ro.execute("SELECT val FROM items").fetchall()
            self.assertEqual(rows, [("hello",)])
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("INSERT INTO items VALUES (2, 'mutate')")
        self.assertEqual(db_path.stat().st_mtime_ns, before_mtime)

    def test_streaming_jsonl_skips_malformed_and_oversized_lines_into_loss(self):
        p = self.root / "bad.jsonl"
        p.write_text(
            '{"ok": 1}\n'
            '{not valid json\n'
            + '{"big": "' + ("x" * 2048) + '"}\n'
            + '{"ok": 2}\n',
            encoding="utf-8",
        )
        loss = bt.LossAccounting()
        rows = list(bt.iter_jsonl_safe(p, loss, max_line_bytes=512))
        self.assertEqual(rows, [{"ok": 1}, {"ok": 2}])
        self.assertEqual(loss.skipped_lines, 1)
        self.assertEqual(loss.oversized_lines, 1)


class NineToolsAdaptersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-9tools-")
        self.root = pathlib.Path(self.tmp.name)
        self.project = (self.root / "myproj").resolve()
        self.project.mkdir()
        self.env_patch = {
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
            "CODEX_HOME": str(self.root / "codex"),
            "ANTIGRAVITY_HOME": str(self.root / "antigravity"),
            "OPENCODE_DATA_HOME": str(self.root / "opencode"),
            "ALMA_DATA_DIR": str(self.root / "alma"),
            "OPENBOT_DATA_DIR": str(self.root / "openbot"),
            "GROK_HOME": str(self.root / "grok"),
            "PI_HOME": str(self.root / "pi"),
            "OMP_HOME": str(self.root / "omp"),
        }
        self._old_env = {k: os.environ.get(k) for k in self.env_patch}
        os.environ.update(self.env_patch)

    def tearDown(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _create_claude_fixture(self):
        d = pathlib.Path(self.env_patch["CLAUDE_CONFIG_DIR"]) / "projects" / "-myproj"
        d.mkdir(parents=True)
        fp = d / "cc-sess-1.jsonl"
        rows = [
            {"type": "api-request", "sessionId": "cc-sess-1", "timestamp": "2026-11-27T08:00:00Z"},
            {
                "type": "user", "sessionId": "cc-sess-1", "cwd": str(self.project),
                "gitBranch": "main", "timestamp": "2026-11-27T08:01:00Z",
                "message": {"role": "user", "content": "请重构 JWT 验签并保留旧接口兼容"},
            },
            {
                "type": "assistant", "sessionId": "cc-sess-1", "cwd": str(self.project),
                "timestamp": "2026-11-27T08:02:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "hidden"},
                        {"type": "text", "text": "我先检查 src/jwt.py 并运行测试"},
                        {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "pytest tests/test_jwt.py"}},
                    ],
                },
            },
            {
                "type": "user", "sessionId": "cc-sess-1", "cwd": str(self.project),
                "timestamp": "2026-11-27T08:02:30Z",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu_1", "is_error": True, "content": "AssertionError: invalid signature"},
                    ],
                },
            },
            {"type": "system", "subtype": "compact_boundary", "sessionId": "cc-sess-1", "cwd": str(self.project), "timestamp": "2026-11-27T08:03:00Z"},
            {
                "type": "user", "sessionId": "cc-sess-1", "cwd": str(self.project),
                "timestamp": "2026-11-27T08:04:00Z",
                "message": {"role": "user", "content": "不要修改公开参数顺序"},
            },
        ]
        fp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return fp

    def _create_codex_fixture(self):
        d = pathlib.Path(self.env_patch["CODEX_HOME"]) / "sessions" / "2026" / "11" / "27"
        d.mkdir(parents=True)
        fp = d / "rollout-2026-11-27T08-10-00-codex-sess-1.jsonl"
        rows = [
            {"type": "session_meta", "timestamp": "2026-11-27T08:10:00Z", "payload": {"id": "codex-sess-1", "cwd": str(self.project)}},
            {"type": "response_item", "timestamp": "2026-11-27T08:10:10Z", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "sys"}]}},
            {"type": "response_item", "timestamp": "2026-11-27T08:11:00Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "修复 lease-break 权限检查"}]}},
            {"type": "response_item", "timestamp": "2026-11-27T08:11:30Z", "payload": {"type": "function_call", "call_id": "fc_1", "name": "shell", "arguments": json.dumps({"command": "pytest tests/test_core.py"})}},
            {"type": "response_item", "timestamp": "2026-11-27T08:11:40Z", "payload": {"type": "function_call_output", "call_id": "fc_1", "output": "Process exited with code 1\nFAILED test_lease"}},
            {"type": "response_item", "timestamp": "2026-11-27T08:12:00Z", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已定位到 lease 过滤条件"}]}},
            {"type": "event_msg", "timestamp": "2026-11-27T08:12:30Z", "payload": {"type": "turn_aborted", "reason": "quota_exceeded"}},
        ]
        fp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return fp

    def _create_grok_fixture(self):
        from urllib.parse import quote
        base = pathlib.Path(self.env_patch["GROK_HOME"]) / "sessions"
        encoded = quote(str(self.project), safe="")
        sdir = base / encoded / "grok-sess-1"
        sdir.mkdir(parents=True)
        (sdir / "prompt_context.json").write_text(json.dumps({"working_directory": str(self.project)}), encoding="utf-8")
        (sdir / "summary.json").write_text(json.dumps({"session_summary": "Grok 正在排查 MCP schema", "updated_at": "2026-11-27T08:20:00Z"}), encoding="utf-8")
        ch = [
            {"type": "system", "content": "system prompt"},
            {"type": "user", "content": "检查 MCP tools/list 返回"},
            {"type": "reasoning", "encrypted_content": "enc_blob_123"},
            {"type": "assistant", "content": "发现 handoff 缺少 context 参数"},
        ]
        (sdir / "chat_history.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in ch) + "\n", encoding="utf-8")
        con = sqlite3.connect(base / "session_search.sqlite")
        con.execute("CREATE TABLE session_docs (session_id TEXT, cwd TEXT, updated_at TEXT, title TEXT, content TEXT, content_hash TEXT)")
        con.execute("INSERT INTO session_docs VALUES (?, ?, ?, ?, ?, ?)", ("grok-sess-1", str(self.project), "2026-11-27T08:20:00Z", "MCP Schema 检查", "content", "h1"))
        con.commit()
        con.close()
        return sdir

    def _create_pi_and_omp_fixtures(self):
        # Pi tree with abandoned branch + compaction
        pi_dir = pathlib.Path(self.env_patch["PI_HOME"]) / "agent" / "sessions" / "--myproj--"
        pi_dir.mkdir(parents=True)
        pi_file = pi_dir / "2026-11-27T08-30-00Z_pi-sess-1.jsonl"
        pi_rows = [
            {"type": "session", "id": "pi-sess-1", "cwd": str(self.project), "timestamp": "2026-11-27T08:30:00Z", "version": 3},
            {"type": "message", "id": "n1", "parentId": None, "timestamp": "2026-11-27T08:30:10Z", "message": {"role": "user", "content": [{"type": "text", "text": "第一步需求"}]}},
            # Abandoned branch off n1
            {"type": "message", "id": "abandoned", "parentId": "n1", "timestamp": "2026-11-27T08:30:20Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "被放弃的错误方案"}]}},
            # Active branch off n1
            {"type": "compaction", "id": "c1", "parentId": "n1", "timestamp": "2026-11-27T08:31:00Z", "summary": "压缩摘要"},
            {"type": "message", "id": "n2", "parentId": "c1", "timestamp": "2026-11-27T08:31:10Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "采用正确方案"}, {"type": "toolCall", "id": "tc1", "name": "bash", "arguments": {"command": "pytest"}}]}},
            {"type": "message", "id": "n3", "parentId": "n2", "timestamp": "2026-11-27T08:31:20Z", "message": {"role": "toolResult", "toolCallId": "tc1", "toolName": "bash", "isError": True, "content": [{"type": "text", "text": "exit 1 failed"}]}},
        ]
        pi_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in pi_rows) + "\n", encoding="utf-8")

        # OMP tree + history.db recaps
        omp_root = pathlib.Path(self.env_patch["OMP_HOME"]) / "agent"
        omp_dir = omp_root / "sessions" / "-myproj"
        omp_dir.mkdir(parents=True)
        omp_file = omp_dir / "2026-11-27T08-40-00Z_omp-sess-1.jsonl"
        omp_rows = [
            {"type": "title", "title": "OMP 迁移任务", "updatedAt": "2026-11-27T08:42:00Z"},
            {"type": "session", "id": "omp-sess-1", "cwd": str(self.project), "timestamp": "2026-11-27T08:40:00Z", "version": 3},
            {"type": "message", "id": "m1", "parentId": None, "timestamp": "2026-11-27T08:40:10Z", "message": {"role": "user", "content": [{"type": "text", "text": "OMP 执行 hooks 集成"}]}},
            {"type": "message", "id": "m2", "parentId": "m1", "timestamp": "2026-11-27T08:41:00Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "已更新 session-context.sh"}]}},
        ]
        omp_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in omp_rows) + "\n", encoding="utf-8")
        con = sqlite3.connect(omp_root / "history.db")
        con.execute("CREATE TABLE session_titles (session_id TEXT, title TEXT, updated_at TEXT)")
        con.execute("CREATE TABLE session_recaps (id INTEGER PRIMARY KEY, session_id TEXT, cwd TEXT, recap TEXT, created_at TEXT)")
        con.execute("INSERT INTO session_titles VALUES ('omp-sess-1', 'OMP 迁移任务', '2026-11-27T08:42:00Z')")
        con.execute("INSERT INTO session_recaps (session_id, cwd, recap, created_at) VALUES (?, ?, ?, ?)", ("omp-sess-1", str(self.project), "已完成 hooks 改造并验证", "2026-11-27T08:42:00Z"))
        con.commit()
        con.close()

    def _create_sqlite_tool_fixtures(self):
        # Antigravity
        ag_dir = pathlib.Path(self.env_patch["ANTIGRAVITY_HOME"])
        ag_dir.mkdir(parents=True)
        con = sqlite3.connect(ag_dir / "conversation_summaries.db")
        con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, raw_summary TEXT)")
        con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INT, user_body TEXT, agent_body TEXT)")
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ag-conv-1", "Antigravity 调试", "preview", 4, "2026-11-27 08:50:00+00:00", json.dumps([f"file://{self.project}"]), "raw summary"),
        )
        con.execute("INSERT INTO conversations_fts VALUES (?, ?, ?, ?)", ("ag-conv-1", 0, "请修复 antigravity hook 注入", "已检查 antigravity-baton-hook.py"))
        con.commit()
        con.close()

        # OpenCode (v2 tables)
        oc_dir = pathlib.Path(self.env_patch["OPENCODE_DATA_HOME"])
        oc_dir.mkdir(parents=True)
        con = sqlite3.connect(oc_dir / "opencode.db")
        con.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, path TEXT, title TEXT, time_created INT, time_updated INT)")
        con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, time_updated INT, data TEXT)")
        con.execute("CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INT, type TEXT, call_id TEXT, time_created INT, time_updated INT, data TEXT)")
        con.execute("INSERT INTO session_v2 VALUES (?, ?, '', ?, ?, ?)", ("oc-sess-1", str(self.project), "OpenCode 修复", 1795520200000, 1795520260000))
        con.execute("INSERT INTO session_message VALUES (?, ?, 'user', 1, 1795520201000, 1795520201000, ?)", ("msg1", "oc-sess-1", json.dumps({"text": "给 opencode 加解析器"})))
        con.execute("INSERT INTO session_message VALUES (?, ?, 'assistant', 2, 1795520205000, 1795520205000, ?)", ("msg2", "oc-sess-1", json.dumps({"content": "正在读取 session_v2 表"})))
        con.execute("INSERT INTO session_part VALUES (?, ?, 0, 'tool', 'call_oc', 1795520206000, 1795520207000, ?)", ("msg2", "oc-sess-1", json.dumps({"name": "bash", "state": {"status": "error", "input": {"command": "pytest"}, "error": "ImportError"}})))
        con.commit()
        con.close()

        # Alma
        al_dir = pathlib.Path(self.env_patch["ALMA_DATA_DIR"])
        al_dir.mkdir(parents=True)
        con = sqlite3.connect(al_dir / "chat_threads.db")
        con.execute("CREATE TABLE workspaces (id TEXT, path TEXT, name TEXT)")
        con.execute("CREATE TABLE chat_threads (id TEXT, title TEXT, workspace_id TEXT, updated_at TEXT)")
        con.execute("CREATE TABLE chat_messages (id TEXT, thread_id TEXT, message TEXT, timestamp TEXT)")
        con.execute("CREATE TABLE thread_briefs (thread_id TEXT, brief TEXT, updated_at TEXT)")
        con.execute("CREATE TABLE agent_handoffs (id TEXT, status TEXT, packet TEXT, created_at TEXT)")
        con.execute("INSERT INTO workspaces VALUES ('ws1', ?, 'myproj')", (str(self.project),))
        con.execute("INSERT INTO chat_threads VALUES ('alma-t1', 'Alma 研发任务', 'ws1', '2026-11-27T09:00:00Z')")
        con.execute("INSERT INTO thread_briefs VALUES ('alma-t1', 'Alma 原生简报：推进交接协议', '2026-11-27T09:00:00Z')")
        u_msg = {"role": "user", "parts": [{"type": "text", "text": "在 Alma 里接着做 baton 升级"}]}
        a_msg = {"role": "assistant", "parts": [
            {"type": "reasoning", "text": "secret thought"},
            {"type": "text", "text": "先编辑 lib/baton_core.py"},
            {"type": "tool-Bash", "toolCallId": "tb1", "input": {"command": "pytest -q"}, "output": {"exitCode": 1, "stderr": "SyntaxError"}, "state": "output-error"},
            {"type": "tool-Edit", "toolCallId": "te1", "input": {"file_path": "lib/baton_core.py"}, "output": "ok", "state": "output-available"},
        ]}
        con.execute("INSERT INTO chat_messages VALUES ('m1', 'alma-t1', ?, '2026-11-27T08:55:00Z')", (json.dumps(u_msg, ensure_ascii=False),))
        con.execute("INSERT INTO chat_messages VALUES ('m2', 'alma-t1', ?, '2026-11-27T08:56:00Z')", (json.dumps(a_msg, ensure_ascii=False),))
        con.commit()
        con.close()

        # OpenBot
        ob_dir = pathlib.Path(self.env_patch["OPENBOT_DATA_DIR"])
        ob_dir.mkdir(parents=True)
        con = sqlite3.connect(ob_dir / "openbot.db")
        con.execute("CREATE TABLE projection_agents (agent_id TEXT, thread_id TEXT, model TEXT, agent_json TEXT)")
        con.execute("CREATE TABLE projection_threads (thread_id TEXT, agent_id TEXT, title TEXT, updated_at TEXT)")
        con.execute("CREATE TABLE projection_thread_messages (thread_id TEXT, message_id TEXT, turn_id TEXT, author TEXT, status TEXT, item_type TEXT, created_at TEXT, ordinal INT, message_json TEXT)")
        con.execute("CREATE TABLE projection_provider_sessions (id TEXT, thread_id TEXT, provider TEXT, external_session_id TEXT, state TEXT)")
        con.execute("INSERT INTO projection_agents VALUES ('ag1', 'ob-t1', 'omp/model', ?)", (json.dumps({"workspacePath": str(self.project), "name": "DevBot"}),))
        con.execute("INSERT INTO projection_threads VALUES ('ob-t1', 'ag1', 'OpenBot 接力线程', '2026-11-27T09:10:00Z')")
        con.execute("INSERT INTO projection_provider_sessions VALUES ('ps1', 'ob-t1', 'opencode', 'oc-sess-1', 'active')")
        con.execute("INSERT INTO projection_thread_messages VALUES ('ob-t1', 'om1', 't1', 'user', 'completed', NULL, '2026-11-27T09:05:00Z', 1, ?)", (json.dumps({"text": "OpenBot 开始测试验证"}),))
        con.execute("INSERT INTO projection_thread_messages VALUES ('ob-t1', 'om2', 't1', 'assistant', 'completed', 'plan', '2026-11-27T09:06:00Z', 2, ?)", (json.dumps({"text": "计划：1. 跑单测 2. 查日志"}),))
        con.execute("INSERT INTO projection_thread_messages VALUES ('ob-t1', 'om3', 't1', 'assistant', 'completed', 'final_answer', '2026-11-27T09:07:00Z', 3, ?)", (json.dumps({"text": "已跑完第一轮检查"}),))
        con.commit()
        con.close()

    def test_discover_and_load_all_nine_tools(self):
        self._create_claude_fixture()
        self._create_codex_fixture()
        self._create_grok_fixture()
        self._create_pi_and_omp_fixtures()
        self._create_sqlite_tool_fixtures()

        sessions = bt.discover_sessions(self.project, limit=50)
        found_tools = {s.tool for s in sessions}
        self.assertEqual(found_tools, set(bt.SUPPORTED_TOOLS))

        # 1. Claude: compaction + failed tool call
        cc = bt.load_transcript("claude", "cc-sess-1", self.project)
        self.assertTrue(any("重构 JWT" in t.text for t in cc.turns if t.role == "user"))
        self.assertTrue(any(tc.status == "error" for t in cc.turns for tc in t.tool_calls))
        cc_post_compact = bt.distill_transcript(cc, since_compact=True)
        self.assertEqual(len(cc_post_compact["user_spine"]), 1)
        self.assertIn("不要修改公开参数顺序", cc_post_compact["user_spine"][0]["text"])

        # 2. Codex: turn_aborted + failed shell
        cx = bt.load_transcript("codex", "codex-sess-1", self.project)
        self.assertTrue(cx.loss.source_aborted)
        cx_d = bt.distill_transcript(cx)
        self.assertTrue(len(cx_d["failures"]) >= 1)

        # 3. Grok: encrypted reasoning counted in loss + summary recap
        gk = bt.load_transcript("grok", "grok-sess-1", self.project)
        self.assertEqual(gk.loss.encrypted_reasoning_blocks, 1)
        self.assertIn("MCP schema", gk.recap)

        # 4. Pi: tree branch pruning drops abandoned node
        pi_t = bt.load_transcript("pi", "pi-sess-1", self.project)
        all_pi_text = "\n".join(t.text for t in pi_t.turns)
        self.assertNotIn("被放弃的错误方案", all_pi_text)
        self.assertIn("采用正确方案", all_pi_text)
        self.assertTrue(any(tc.status == "error" for t in pi_t.turns for tc in t.tool_calls))

        # 5. OMP: tree + history.db recap
        omp_t = bt.load_transcript("omp", "omp-sess-1", self.project)
        self.assertIn("hooks 改造", omp_t.recap)
        self.assertTrue(any("hooks 集成" in t.text for t in omp_t.turns))

        # 6. Antigravity
        ag_t = bt.load_transcript("antigravity", "ag-conv-1", self.project)
        self.assertTrue(any("antigravity hook" in t.text for t in ag_t.turns))

        # 7. OpenCode v2
        oc_t = bt.load_transcript("opencode", "oc-sess-1", self.project)
        self.assertTrue(any("opencode 加解析器" in t.text for t in oc_t.turns))
        self.assertTrue(any(tc.status == "error" for t in oc_t.turns for tc in t.tool_calls))

        # 8. Alma: thread_brief + failed tool-Bash + touched file from tool-Edit
        al_t = bt.load_transcript("alma", "alma-t1", self.project)
        self.assertIn("Alma 原生简报", al_t.recap)
        al_d = bt.distill_transcript(al_t)
        self.assertTrue(len(al_d["failures"]) >= 1)
        self.assertIn("lib/baton_core.py", al_d["touched_files"])

        # 9. OpenBot: plan + final_answer + provider lineage
        ob_t = bt.load_transcript("openbot", "ob-t1", self.project)
        self.assertTrue(any("OpenBot 开始测试验证" in t.text for t in ob_t.turns))
        self.assertIn("oc-sess-1", json.dumps(ob_t.metadata))

    def test_distill_budget_before_user_and_query_transcript(self):
        turns = []
        for i in range(1, 16):
            turns.append(bt.CanonicalTurn(turn=i * 2 - 1, role="user", ts=f"2026-11-27T08:{i:02d}:00Z", tool_source="claude", text=f"用户指令 #{i}"))
            tc = []
            if i == 3:
                tc.append(bt.CanonicalToolCall(id="e1", name="Bash", input_summary="pytest", files=["a.py"], status="error", exit_code=1, error_excerpt="BoomError"))
            turns.append(bt.CanonicalTurn(turn=i * 2, role="assistant", ts=f"2026-11-27T08:{i:02d}:30Z", tool_source="claude", text=f"助手回复 #{i}", tool_calls=tc))
        tr = bt.CanonicalTranscript(tool="claude", session_id="s-big", cwd=str(self.project), source_path="/tmp/s.jsonl", turns=turns)

        d_min = bt.distill_transcript(tr, budget="minimal")
        d_std = bt.distill_transcript(tr, budget="standard")
        self.assertLess(len(d_min["recent_turns"]), len(d_std["recent_turns"]))
        # User spine and failures are always preserved even in minimal budget
        self.assertEqual(len(d_min["user_spine"]), 15)
        self.assertEqual(len(d_min["failures"]), 1)

        # before_user=4 slices before 4th user message (keeps user #1..#3)
        d_cut = bt.distill_transcript(tr, before_user=4)
        self.assertEqual(len(d_cut["user_spine"]), 3)

        # query_transcript on JSONL
        out_jsonl = self.root / "transcript.jsonl"
        bt.write_canonical_transcript_jsonl(tr, out_jsonl)
        hits = bt.query_transcript(out_jsonl, search="指令 #12")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["turn"], 23)
        fails = bt.query_transcript(out_jsonl, failures_only=True)
        self.assertEqual(len(fails), 1)
        self.assertEqual(fails[0]["turn"], 6)
        users = bt.query_transcript(out_jsonl, user_only=True, tail=2)
        self.assertEqual([u["text"] for u in users], ["用户指令 #14", "用户指令 #15"])

    def test_audit_regressions_quoted_redaction_and_real_schemas(self):
        # 1. Quoted credentials redacted while preserving JSON/quote wrappers
        raw = 'secret: "my_super_secret_token_value"\nCOOKIE="session_id=abcdef1234567890; path=/"\n'
        red = bt.redact_unbounded(raw)
        self.assertNotIn("my_super_secret_token_value", red)
        self.assertNotIn("abcdef1234567890", red)
        self.assertIn('"[REDACTED]"', red)

        # 2. Broken symlink and subagents/*.jsonl do not break Claude discovery
        with tempfile.TemporaryDirectory(prefix="baton-reg-") as tmp:
            root = pathlib.Path(tmp)
            proj = (root / "proj").resolve()
            proj.mkdir()
            cc_dir = root / "cc"
            pdir = cc_dir / "projects" / "-proj"
            (pdir / "subagents").mkdir(parents=True)
            (pdir / "broken.jsonl").symlink_to(root / "does-not-exist.jsonl")
            (pdir / "subagents" / "sub1.jsonl").write_text(
                json.dumps({"type": "user", "sessionId": "sub1", "cwd": str(proj), "message": {"role": "user", "content": "sub"}}) + "\n",
                encoding="utf-8",
            )
            (pdir / "main1.jsonl").write_text(
                json.dumps({"type": "user", "sessionId": "main1", "cwd": str(proj), "message": {"role": "user", "content": "主会话"}}) + "\n",
                encoding="utf-8",
            )

            # Grok real type=tool_result + exit: 1 + updates.jsonl aborted + summary.json title
            from urllib.parse import quote
            gk_dir = root / "grok"
            sdir = gk_dir / "sessions" / quote(str(proj), safe="") / "gk-1"
            sdir.mkdir(parents=True)
            (sdir / "prompt_context.json").write_text(json.dumps({"working_directory": str(proj)}), encoding="utf-8")
            (sdir / "summary.json").write_text(json.dumps({"session_summary": "Grok 修复标题"}), encoding="utf-8")
            (sdir / "chat_history.jsonl").write_text("\n".join([
                json.dumps({"type": "user", "content": "跑一下单测"}),
                json.dumps({"type": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "run_terminal_command", "arguments": "{\"command\":\"pytest\"}"}]}),
                json.dumps({"type": "tool_result", "tool_call_id": "c1", "content": "exit: 1\nAssertionError: boom"}),
            ]) + "\n", encoding="utf-8")
            (sdir / "updates.jsonl").write_text(
                json.dumps({"params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "未落盘尾巴"}}}}) + "\n",
                encoding="utf-8",
            )
            con = sqlite3.connect(gk_dir / "sessions" / "session_search.sqlite")
            con.execute("CREATE TABLE session_docs (session_id TEXT, cwd TEXT, updated_at TEXT, title TEXT, content TEXT, content_hash TEXT)")
            con.execute("INSERT INTO session_docs VALUES ('gk-1', ?, '2026-11-27T10:00:00Z', '', 'c', 'h')", (str(proj),))
            con.commit()
            con.close()

            # Antigravity binary raw_summary BLOB & empty FTS warning
            ag_dir = root / "ag"
            ag_dir.mkdir()
            con = sqlite3.connect(ag_dir / "conversation_summaries.db")
            con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, raw_summary BLOB)")
            con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INT, user_body TEXT, agent_body TEXT)")
            con.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)", ("ag-blob", "AG Blob", "clean preview text", 2, "2026-11-27T10:00:00Z", json.dumps([f"file://{proj}"]), b"\n\x05proto\xff\xfe"))
            con.commit()
            con.close()

            # OpenBot :thought commentary filtered + projection_turns aborted
            ob_dir = root / "ob"
            ob_dir.mkdir()
            con = sqlite3.connect(ob_dir / "openbot.db")
            con.execute("CREATE TABLE projection_agents (agent_id TEXT, thread_id TEXT, model TEXT, agent_json TEXT)")
            con.execute("CREATE TABLE projection_threads (thread_id TEXT, agent_id TEXT, title TEXT, updated_at TEXT)")
            con.execute("CREATE TABLE projection_turns (turn_id TEXT, thread_id TEXT, status TEXT)")
            con.execute("CREATE TABLE projection_thread_activities (activity_id TEXT, thread_id TEXT, activity_type TEXT)")
            con.execute("CREATE TABLE projection_thread_messages (thread_id TEXT, message_id TEXT, turn_id TEXT, author TEXT, status TEXT, item_type TEXT, created_at TEXT, ordinal INT, message_json TEXT)")
            con.execute("INSERT INTO projection_agents VALUES ('a1', 'ob-1', 'm', ?)", (json.dumps({"workspacePath": str(proj)}),))
            con.execute("INSERT INTO projection_threads VALUES ('ob-1', 'a1', 'OB Thread', '2026-11-27T10:00:00Z')")
            con.execute("INSERT INTO projection_turns VALUES ('t1', 'ob-1', 'interrupted')")
            con.execute("INSERT INTO projection_thread_activities VALUES ('act1', 'ob-1', 'turn.started')")
            con.execute("INSERT INTO projection_thread_messages VALUES ('ob-1', 't1:thought', 't1', 'assistant', 'completed', 'commentary', '2026-11-27T10:00:00Z', 1, ?)", (json.dumps({"text": "SECRET INTERNAL THOUGHT"}),))
            con.execute("INSERT INTO projection_thread_messages VALUES ('ob-1', 't1:assistant', 't1', 'assistant', 'completed', 'final_answer', '2026-11-27T10:00:01Z', 2, ?)", (json.dumps({"text": "Final visible answer"}),))
            con.commit()
            con.close()

            # OMP __advisor.jsonl/changes.jsonl excluded + custom_message preserved
            omp_dir = root / "omp" / "agent" / "sessions" / "-proj"
            omp_dir.mkdir(parents=True)
            (omp_dir / "__advisor.jsonl").write_text(json.dumps({"type": "title", "title": "adv"}) + "\n", encoding="utf-8")
            (omp_dir / "changes.jsonl").write_text(json.dumps({"type": "change", "tool": "write"}) + "\n", encoding="utf-8")
            (omp_dir / "2026-11-27T10-00-00Z_omp-c1.jsonl").write_text("\n".join([
                json.dumps({"type": "session", "id": "omp-c1", "cwd": str(proj)}),
                json.dumps({"type": "custom_message", "id": "cm1", "parentId": None, "customType": "note", "content": [{"type": "text", "text": "自定义指令保留"}]}),
            ]) + "\n", encoding="utf-8")

            # Alma agent_handoffs + dangling tool + OpenCode todo + pending tool
            al_dir = root / "alma"
            al_dir.mkdir()
            con = sqlite3.connect(al_dir / "chat_threads.db")
            con.execute("CREATE TABLE workspaces (id TEXT, path TEXT)")
            con.execute("CREATE TABLE chat_threads (id TEXT, title TEXT, workspace_id TEXT, updated_at TEXT)")
            con.execute("CREATE TABLE chat_messages (id TEXT, thread_id TEXT, message TEXT, timestamp TEXT)")
            con.execute("CREATE TABLE agent_missions (id TEXT, thread_id TEXT)")
            con.execute("CREATE TABLE agent_handoffs (id TEXT, mission_id TEXT, status TEXT, packet TEXT, created_at TEXT)")
            con.execute("INSERT INTO workspaces VALUES ('w1', ?)", (str(proj),))
            con.execute("INSERT INTO chat_threads VALUES ('al-1', 'Alma T', 'w1', '2026-11-27T10:00:00Z')")
            con.execute("INSERT INTO agent_missions VALUES ('mis1', 'al-1')")
            con.execute("INSERT INTO agent_handoffs VALUES ('ah1', 'mis1', 'completed', ?, '2026-11-27T10:00:00Z')", (json.dumps({"goal": "交付交接包"}),))
            con.execute("INSERT INTO chat_messages VALUES ('m1', 'al-1', ?, '2026-11-27T10:00:00Z')", (json.dumps({"role": "assistant", "parts": [{"type": "tool-Bash", "toolCallId": "tb", "input": {"command": "sleep 9"}, "state": "input-streaming"}]}),))
            con.commit()
            con.close()

            oc_dir = root / "oc"
            oc_dir.mkdir()
            con = sqlite3.connect(oc_dir / "opencode.db")
            con.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, path TEXT, title TEXT, time_created INT, time_updated INT)")
            con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, time_updated INT, data TEXT)")
            con.execute("CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INT, type TEXT, call_id TEXT, time_created INT, time_updated INT, data TEXT)")
            con.execute("CREATE TABLE todo (session_id TEXT, content TEXT, status TEXT, priority TEXT, position INT, time_created INT, time_updated INT)")
            con.execute("INSERT INTO session_v2 VALUES ('oc-1', ?, '', 'OC Todo', 1795520200000, 1795520260000)", (str(proj),))
            con.execute("INSERT INTO session_message VALUES ('m1', 'oc-1', 'assistant', 1, 1795520201000, 1795520201000, '{}')")
            con.execute("INSERT INTO session_part VALUES ('m1', 'oc-1', 0, 'tool', 'c1', 1795520202000, 1795520202000, ?)", (json.dumps({"name": "bash", "state": {"status": "running", "input": {"command": "make"}}}),))
            con.execute("INSERT INTO todo VALUES ('oc-1', '补全集成测试', 'pending', 'high', 0, 1795520200000, 1795520200000)")
            con.commit()
            con.close()

            old_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "GROK_HOME", "ANTIGRAVITY_HOME", "OPENBOT_DATA_DIR", "OMP_HOME", "ALMA_DATA_DIR", "OPENCODE_DATA_HOME")}
            os.environ.update({
                "CLAUDE_CONFIG_DIR": str(cc_dir),
                "GROK_HOME": str(gk_dir),
                "ANTIGRAVITY_HOME": str(ag_dir),
                "OPENBOT_DATA_DIR": str(ob_dir),
                "OMP_HOME": str(root / "omp"),
                "ALMA_DATA_DIR": str(al_dir),
                "OPENCODE_DATA_HOME": str(oc_dir),
            })
            try:
                cc_list = bt.discover_sessions(proj, tools=["claude"], limit=10)
                self.assertEqual([s.session_id for s in cc_list], ["main1"])

                gk_list = bt.discover_sessions(proj, tools=["grok"], limit=10)
                self.assertEqual(gk_list[0].title, "Grok 修复标题")
                gk_tr = bt.load_transcript("grok", "gk-1", proj)
                self.assertTrue(gk_tr.loss.source_aborted)
                self.assertTrue(any(tc.status == "error" and tc.exit_code == 1 for t in gk_tr.turns for tc in t.tool_calls))
                self.assertTrue(any("未落盘尾巴" in t.text for t in gk_tr.turns))

                ag_tr = bt.load_transcript("antigravity", "ag-blob", proj)
                self.assertEqual(ag_tr.recap, "clean preview text")
                self.assertFalse(ag_tr.recap.startswith("b'"))
                self.assertTrue(any("no FTS" in w for w in ag_tr.loss.warnings))

                ob_tr = bt.load_transcript("openbot", "ob-1", proj)
                self.assertTrue(ob_tr.loss.source_aborted)
                self.assertEqual(ob_tr.loss.omitted_reasoning_blocks, 1)
                self.assertNotIn("SECRET INTERNAL THOUGHT", "\n".join(t.text for t in ob_tr.turns))
                self.assertIn("Final visible answer", "\n".join(t.text for t in ob_tr.turns))

                omp_list = bt.discover_sessions(proj, tools=["omp"], limit=10)
                self.assertEqual([s.session_id for s in omp_list], ["omp-c1"])
                omp_tr = bt.load_transcript("omp", "omp-c1", proj)
                self.assertTrue(any("自定义指令保留" in t.text for t in omp_tr.turns))

                al_tr = bt.load_transcript("alma", "al-1", proj)
                self.assertEqual(al_tr.loss.dangling_tool_calls, 1)
                self.assertIn("交付交接包", json.dumps(al_tr.metadata, ensure_ascii=False))

                oc_tr = bt.load_transcript("opencode", "oc-1", proj)
                self.assertEqual(oc_tr.loss.dangling_tool_calls, 1)
                self.assertIn("补全集成测试", json.dumps(oc_tr.metadata, ensure_ascii=False))
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

        # 3. truncated_tool_outputs counted in distilled loss without mutating transcript.loss
        big_err = "E" * 2000
        tr_err = bt.CanonicalTranscript(
            tool="claude", session_id="s-err", cwd=str(self.project), source_path="/tmp/x",
            turns=[bt.CanonicalTurn(
                turn=1, role="assistant", ts="2026-11-27T10:00:00Z", tool_source="claude", text="err",
                tool_calls=[bt.CanonicalToolCall(id="1", name="Bash", status="error", error_excerpt=big_err)],
            )],
        )
        d_err = bt.distill_transcript(tr_err, budget="minimal")
        self.assertEqual(d_err["loss_accounting"]["truncated_tool_outputs"], 1)
        self.assertEqual(tr_err.loss.truncated_tool_outputs, 0)
        self.assertIn("truncated", d_err["failures"][0]["error"])

        # 4. redact_unbounded handles JSON key-value pairs and JSON-escaped quotes, and redacts metadata
        sec_a = "my_super_" + "secret_1234"
        sec_b = "abc_secret_" + "xyz_999"
        sec_c = "raw_json_" + "secret_1234"
        sec_d = "raw_json_" + "pw_5678"
        sec_e = "sk-ant-" + "secret1234567890abcd"
        escaped_json = json.dumps({
            "cmd": f'API_KEY="{sec_a}" token="{sec_b}"',
            "api_key": sec_c,
            "password": sec_d,
        })
        red = bt.redact_unbounded(escaped_json)
        self.assertNotIn(sec_a, red)
        self.assertNotIn(sec_b, red)
        self.assertNotIn(sec_c, red)
        self.assertNotIn(sec_d, red)
        tr_meta = bt.CanonicalTranscript(
            tool="opencode", session_id="s-meta", cwd=str(self.project), source_path="/tmp/oc.db",
            metadata={"todos": [{"content": f"deploy {sec_e}", "status": "pending"}]},
        )
        d_meta = bt.distill_transcript(tr_meta)
        self.assertNotIn(sec_e, json.dumps(d_meta["metadata"]))

        # 5. Codex skips boilerplate title & parses custom_tool_call / tool_search_call; Claude skips subagents & matches sessionId
        old_env2 = {k: os.environ.get(k) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "OPENCODE_DATA_HOME")}
        try:
            cx_root = self.root / "cx_custom"
            cx_dir = cx_root / "sessions" / "2026" / "11" / "27"
            cx_dir.mkdir(parents=True)
            (cx_dir / "rollout-custom.jsonl").write_text("\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "cx-custom-1", "cwd": str(self.project)}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "# AGENTS.md instructions\n<INSTRUCTIONS>\nfoo\n</INSTRUCTIONS>"}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": "真正的用户需求：修复认证回归"}}),
                json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "*** Begin Patch\n*** Update File: lib/baton_core.py\n@@\n"}}),
                json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "c1", "output": "Exit code: 1\nPatch failed"}}),
                json.dumps({"type": "response_item", "payload": {"type": "tool_search_call", "call_id": "c2", "status": "completed", "arguments": {"query": "baton"}}}),
            ]) + "\n", encoding="utf-8")

            cc_root = self.root / "cc_custom"
            sub_dir = cc_root / "projects" / "-p" / "subagents"
            sub_dir.mkdir(parents=True)
            (sub_dir / "agent-1.jsonl").write_text(json.dumps({"type": "user", "sessionId": "cc-real-9", "cwd": str(self.project), "message": {"role": "user", "content": "subagent leak"}}) + "\n")
            (cc_root / "projects" / "-p" / "weird_filename.jsonl").write_text(json.dumps({"type": "user", "sessionId": "cc-real-9", "cwd": str(self.project), "message": {"role": "user", "content": "主会话内容"}}) + "\n")

            oc_root = self.root / "oc_legacy"
            oc_root.mkdir(parents=True)
            con = sqlite3.connect(oc_root / "opencode.db")
            con.execute("CREATE TABLE session (id TEXT, directory TEXT, path TEXT, title TEXT, time_updated INT)")
            con.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT)")
            con.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INT, data TEXT)")
            con.execute("INSERT INTO session VALUES ('oc-leg-1', ?, '', 'Legacy', 1795520200000)", (str(self.project),))
            con.execute("INSERT INTO message VALUES ('m1', 'oc-leg-1', 1795520201000, ?)", (json.dumps({"role": "user"}),))
            con.execute("INSERT INTO part VALUES ('p1', 'm1', 'oc-leg-1', 1795520201000, ?)", (json.dumps({"type": "text", "text": "旧版消息"}),))
            con.execute("INSERT INTO message VALUES ('m2', 'oc-leg-1', 1795520202000, ?)", (json.dumps({"role": "assistant"}),))
            con.execute("INSERT INTO part VALUES ('p2', 'm2', 'oc-leg-1', 1795520202000, ?)", (json.dumps({"type": "tool", "tool": "bash", "state": {"status": "completed", "input": {"command": "pytest"}, "output": "Exit code: 2\nBoom"}}),))
            con.commit()
            con.close()

            os.environ["CODEX_HOME"] = str(cx_root)
            os.environ["CLAUDE_CONFIG_DIR"] = str(cc_root)
            os.environ["OPENCODE_DATA_HOME"] = str(oc_root)
            cx_tr = bt.load_transcript("codex", "cx-custom-1", self.project)
            self.assertEqual(cx_tr.title, "真正的用户需求：修复认证回归")
            self.assertEqual(len([tc for t in cx_tr.turns for tc in t.tool_calls]), 2)
            self.assertIn("lib/baton_core.py", bt.distill_transcript(cx_tr)["touched_files"])
            cc_tr = bt.load_transcript("claude", "cc-real-9", self.project)
            self.assertIsNotNone(cc_tr)
            self.assertIn("主会话内容", cc_tr.turns[0].text)
            oc_leg = bt.load_transcript("opencode", "oc-leg-1", self.project)
            self.assertEqual(oc_leg.turns[1].tool_calls[0].status, "error")
            self.assertEqual(oc_leg.turns[1].tool_calls[0].exit_code, 2)
        finally:
            for k, v in old_env2.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_adversarial_transcript_regressions(self):
        # 1. C2: sqlite_readonly never creates -wal/-shm sidecars in source dir & rejects missing db
        with self.assertRaises(sqlite3.OperationalError):
            with bt.sqlite_readonly(self.root / "missing.db"):
                pass
        wal_dir = self.root / "wal_ro_test"
        wal_dir.mkdir()
        wal_db = wal_dir / "ext.db"
        con = sqlite3.connect(wal_db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (x TEXT)")
        con.execute("INSERT INTO t VALUES ('hello-wal')")
        con.commit()
        con.close()
        # Clean sidecars so only ext.db remains in WAL header mode
        for suf in ("-wal", "-shm"):
            p = pathlib.Path(str(wal_db) + suf)
            if p.exists():
                p.unlink()
        before_entries = sorted(p.name for p in wal_dir.iterdir())
        with bt.sqlite_readonly(wal_db) as rcon:
            self.assertEqual(rcon.execute("SELECT x FROM t").fetchone()[0], "hello-wal")
        after_entries = sorted(p.name for p in wal_dir.iterdir())
        self.assertEqual(before_entries, after_entries)

        # 2. C3: dict-key redaction, redact-before-truncate, truncated PEM, Basic, URL creds, no prose false positive
        raw_sec = "myval_" + "supersecret9999"
        red_dict = bt._redact_value({"api_key": raw_sec, "normal": "The token: represents auth state"})
        self.assertEqual(red_dict["api_key"], "[REDACTED]")
        self.assertEqual(red_dict["normal"], "The token: represents auth state")
        basic_str = "Authorization: Bas" + "ic dXNlcjpwYXNzMTIz"
        url_str = "https://admin:" + "s3cr3tp4ss@db.example.com/app"
        trunc_pem = "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEAtruncated"
        self.assertNotIn("dXNlcjpwYXNzMTIz", bt.redact_unbounded(basic_str))
        self.assertNotIn("s3cr3tp4ss", bt.redact_unbounded(url_str))
        self.assertNotIn("MIIEowIBAAKCAQEA", bt.redact_unbounded(trunc_pem))
        long_cmd = "echo " + ("a" * 285) + " API_KEY=" + raw_sec + " tail"
        self.assertNotIn(raw_sec, bt._summarize_tool_input({"command": long_cmd}))

        # 3. H12: shell error detection skips Read tool, parses JSON exit_code on Bash
        self.assertEqual(bt._detect_shell_error("exit_code: 1", "Read"), (False, None))
        self.assertEqual(bt._detect_shell_error('{"metadata": {"exit_code": 2}, "output": "fail"}', "Bash"), (True, 2))

        # 4. H13: iter_jsonl_safe skips oversized lines safely; query_transcript reads large canonical lines
        big_fp = self.root / "oversized.jsonl"
        big_fp.write_text('{"a": "' + ("x" * 2048) + '"}\n{"ok": 1}\n', encoding="utf-8")
        loss_big = bt.LossAccounting()
        rows_big = list(bt.iter_jsonl_safe(big_fp, loss_big, max_line_bytes=256))
        self.assertEqual(rows_big, [{"ok": 1}])
        self.assertEqual(loss_big.oversized_lines, 1)
        tr_large = bt.CanonicalTranscript(
            tool="claude", session_id="large-1", cwd=str(self.project), source_path="/tmp/l",
            turns=[bt.CanonicalTurn(turn=1, role="user", ts="2026-11-27T10:00:00Z", tool_source="claude", text="Z" * (bt.MAX_JSONL_LINE_BYTES + 100))],
        )
        tr_out = self.root / "canonical_large.jsonl"
        bt.write_canonical_transcript_jsonl(tr_large, tr_out)
        self.assertEqual(len(bt.query_transcript(tr_out, search="ZZZ")), 1)

        # 5. H14 & M14: Pi/OMP branch_summary leaf + compaction recap + cycle fallback; timestamp/path normalization
        self.assertEqual(bt.normalize_timestamp(True), "")
        self.assertTrue(bt.normalize_timestamp(1795520000000000).startswith("2026-"))
        self.assertIsNone(bt.normalize_path("relative/path"))
        pi_cyc = self.root / "pi_cyc.jsonl"
        pi_cyc.write_text("\n".join([
            json.dumps({"type": "session", "id": "pi-c1", "cwd": str(self.project)}),
            json.dumps({"type": "message", "id": "n1", "parentId": "n2", "message": {"role": "user", "content": "cycle msg"}}),
            json.dumps({"type": "compaction", "id": "n2", "parentId": "n1", "summary": "compaction recap text"}),
            json.dumps({"type": "branch_summary", "id": "n3", "parentId": "n2", "summary": "branch kept"}),
        ]) + "\n", encoding="utf-8")
        tr_cyc = bt._load_tree_jsonl("pi", self.root, str(pi_cyc))
        self.assertEqual(tr_cyc.recap, "compaction recap text")
        self.assertTrue(any("cycle" in w for w in tr_cyc.loss.warnings))
        self.assertTrue(any("branch kept" in t.text for t in tr_cyc.turns))

        # 6. OpenCode schema without `path` column + legacy time.compacted after message
        old_oc = os.environ.get("OPENCODE_DATA_HOME")
        try:
            oc_min = self.root / "oc_min"
            oc_min.mkdir()
            con = sqlite3.connect(oc_min / "opencode.db")
            con.execute("CREATE TABLE session (id TEXT, directory TEXT, title TEXT, time_updated INT)")
            con.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INT, data TEXT)")
            con.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INT, data TEXT)")
            con.execute("INSERT INTO session VALUES ('oc-min-1', ?, 'Minimal', 1795520200000)", (str(self.project),))
            con.execute("INSERT INTO message VALUES ('m1', 'oc-min-1', 1795520201000, ?)", (json.dumps({"role": "user", "time": {"compacted": 1795520201500}}),))
            con.execute("INSERT INTO part VALUES ('p1', 'm1', 'oc-min-1', 1795520201000, ?)", (json.dumps({"type": "text", "text": "old compacted turn"}),))
            con.execute("INSERT INTO message VALUES ('m2', 'oc-min-1', 1795520202000, ?)", (json.dumps({"role": "user"}),))
            con.execute("INSERT INTO part VALUES ('p2', 'm2', 'oc-min-1', 1795520202000, ?)", (json.dumps({"type": "text", "text": "fresh after compact"}),))
            con.commit()
            con.close()
            os.environ["OPENCODE_DATA_HOME"] = str(oc_min)
            tr_oc = bt.load_transcript("opencode", "oc-min-1", self.project)
            self.assertIsNotNone(tr_oc)
            sliced = bt.slice_turns(tr_oc.turns, since_compact=True)
            self.assertEqual([t.text for t in sliced], ["fresh after compact"])
        finally:
            if old_oc is None:
                os.environ.pop("OPENCODE_DATA_HOME", None)
            else:
                os.environ["OPENCODE_DATA_HOME"] = old_oc

    def test_antigravity_brain_logs_lossless_claude_pasted_title_and_user_spine_clamp(self):
        root = self.root / "ag-cc"
        proj = (root / "proj").resolve()
        proj.mkdir(parents=True)
        ag_dir = root / "ag"
        ag_dir.mkdir(parents=True)
        cc_dir = root / "cc"
        cc_proj = cc_dir / "projects" / "-proj"
        cc_proj.mkdir(parents=True)

        # Antigravity DB with empty conversations_fts + lossless brain logs + brain artifact
        con = sqlite3.connect(ag_dir / "conversation_summaries.db")
        con.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT, title TEXT, preview TEXT, step_count INT, last_modified_time TEXT, workspace_uris TEXT, raw_summary BLOB)"
        )
        con.execute("CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INT, user_body TEXT, agent_body TEXT)")
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("ag-brain-1", "Brain Session", "preview", 7, "2026-11-30T10:00:00Z", json.dumps([f"file://{proj}"]), b""),
        )
        con.commit()
        con.close()

        brain_dir = ag_dir / "brain" / "ag-brain-1"
        logs_dir = brain_dir / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        (brain_dir / "implementation_plan.md").write_text("# Plan\nFix login callback\n", encoding="utf-8")
        (brain_dir / "implementation_plan.md.metadata.json").write_text(
            json.dumps({"summary": "认证超时根因与修复计划"}), encoding="utf-8"
        )
        app_path = str(proj / "app.py")
        brain_rows = [
            {
                "step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                "created_at": "2026-11-30T09:50:00Z",
                "content": "<USER_REQUEST>\n修复登录回调超时并跑单测\n</USER_REQUEST>",
            },
            {
                "step_index": 1, "source": "SYSTEM", "type": "CHECKPOINT",
                "created_at": "2026-11-30T09:52:00Z",
                "content": "Compaction completed at step 1",
            },
            {
                "step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T09:53:00Z",
                "thinking": "internal thoughts omitted",
                "content": "准备修改 app.py 并运行 pytest",
                "tool_calls": [
                    {"name": "replace_file_content", "args": {"TargetFile": {"stringValue": app_path}}},
                    {"name": "run_command", "args": {"CommandLine": {"stringValue": "pytest -q"}}},
                ],
            },
            {
                "step_index": 3, "source": "TOOL", "type": "GENERIC", "status": "DONE",
                "created_at": "2026-11-30T09:54:00Z", "content": "File updated",
            },
            {
                "step_index": 4, "source": "TOOL", "type": "GENERIC", "status": "RUNNING",
                "created_at": "2026-11-30T09:55:00Z",
                "content": "Tool is running as a background task with task id: bg-1",
            },
            {
                "step_index": 5, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                "created_at": "2026-11-30T09:56:00Z",
                "content": 'Task id "bg-1" finished with result:\nCommand exited with code 1\nAssertionError: token expired',
            },
            {
                "step_index": 6, "source": "MODEL", "type": "PLANNER_RESPONSE",
                "created_at": "2026-11-30T09:57:00Z",
                "content": "正在读取失败细节",
                "tool_calls": [{"name": "read_file", "args": {"Path": {"stringValue": app_path}}}],
            },
        ]
        (logs_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in brain_rows) + "\n",
            encoding="utf-8",
        )

        # Claude pasted_content + bootstrap /baton-resume
        (cc_proj / "cc-paste-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-paste-1", "cwd": str(proj),
                "timestamp": "2026-11-30T09:58:00Z",
                "message": {
                    "role": "user",
                    "content": "\n\n<pasted_content id=\"c439\">一大段无关剪贴板内容\n第二行</pasted_content id=\"c439\">\n请修复支付验签问题",
                },
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (cc_proj / "cc-boot-1.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "cc-boot-1", "cwd": str(proj),
                "timestamp": "2026-11-30T09:59:00Z",
                "message": {"role": "user", "content": "/baton-resume"},
            }) + "\n",
            encoding="utf-8",
        )

        old_ag = os.environ.get("ANTIGRAVITY_HOME")
        old_cc = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["ANTIGRAVITY_HOME"] = str(ag_dir)
        os.environ["CLAUDE_CONFIG_DIR"] = str(cc_dir)
        try:
            tr_ag = bt.load_transcript("antigravity", "ag-brain-1", proj)
            self.assertIsNotNone(tr_ag)
            self.assertEqual(tr_ag.loss.omitted_reasoning_blocks, 1)
            self.assertEqual(tr_ag.loss.dangling_tool_calls, 1)
            self.assertTrue(any(t.is_compaction for t in tr_ag.turns))
            user_turns = [t for t in tr_ag.turns if t.role == "user"]
            self.assertEqual(len(user_turns), 1)
            self.assertEqual(user_turns[0].text, "修复登录回调超时并跑单测")
            tcalls = [tc for t in tr_ag.turns for tc in t.tool_calls]
            self.assertEqual(tcalls[0].status, "ok")
            self.assertIn(app_path, tcalls[0].files)
            self.assertEqual(tcalls[1].status, "error")
            self.assertEqual(tcalls[1].exit_code, 1)
            self.assertEqual(tcalls[2].status, "dangling")
            self.assertEqual(
                tr_ag.metadata.get("brain_artifacts"),
                [{"file": "implementation_plan.md", "summary": "认证超时根因与修复计划"}],
            )
            self.assertFalse(any("no FTS" in w for w in tr_ag.loss.warnings))

            # Claude title skips <pasted_content id="...">...</pasted_content id="...">
            cc_list = bt.discover_sessions(proj, tools=["claude"], limit=10)
            by_id = {s.session_id: s for s in cc_list}
            self.assertEqual(by_id["cc-paste-1"].title, "请修复支付验签问题")
            self.assertFalse(bt.is_bootstrap_resume_session(by_id["cc-paste-1"], proj))
            self.assertTrue(bt.is_bootstrap_resume_session(by_id["cc-boot-1"], proj))
            filtered = bt.discover_sessions(proj, tools=["claude"], limit=10, exclude_sessions=["cc-paste-1"])
            self.assertEqual([s.session_id for s in filtered], ["cc-boot-1"])
        finally:
            if old_ag is None:
                os.environ.pop("ANTIGRAVITY_HOME", None)
            else:
                os.environ["ANTIGRAVITY_HOME"] = old_ag
            if old_cc is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cc

        # distill_transcript keeps user_spine count exact while clamping huge user turns unless budget=='full'
        huge_turns = [
            bt.CanonicalTurn(turn=1, role="user", ts="2026-11-30T10:00:00Z", tool_source="claude", text="U" * 5000),
            bt.CanonicalTurn(turn=2, role="user", ts="2026-11-30T10:01:00Z", tool_source="claude", text="second request"),
        ]
        tr_huge = bt.CanonicalTranscript(
            tool="claude", session_id="cc-huge", cwd=str(proj), source_path="/tmp/h.jsonl", turns=huge_turns
        )
        d_std = bt.distill_transcript(tr_huge, budget="standard")
        d_full = bt.distill_transcript(tr_huge, budget="full")
        self.assertEqual(len(d_std["user_spine"]), 2)
        self.assertLess(len(d_std["user_spine"][0]["text"]), 1400)
        self.assertIn("truncated in brief", d_std["user_spine"][0]["text"])
        self.assertEqual(len(d_full["user_spine"][0]["text"]), 5000)

    def test_stream3_transcripts_hardening(self):
        # T1/T2: sqlite_readonly through symlink to WAL DB & corrupt DB tolerance
        real_dir = self.root / "wal_real"
        real_dir.mkdir()
        real_db = real_dir / "state.db"
        con = sqlite3.connect(real_db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (k TEXT)")
        con.execute("INSERT INTO t VALUES ('from_wal')")
        con.commit()
        con_wal_writer = sqlite3.connect(real_db)
        con_wal_writer.execute("PRAGMA journal_mode=WAL")
        con_wal_writer.execute("INSERT INTO t VALUES ('uncheckpointed_wal')")
        con_wal_writer.commit()
        link_db = self.root / "wal_link.db"
        link_db.symlink_to(real_db)
        try:
            with bt.sqlite_readonly(link_db) as ro:
                vals = [r[0] for r in ro.execute("SELECT k FROM t").fetchall()]
            self.assertEqual(sorted(vals), ["from_wal", "uncheckpointed_wal"])
        finally:
            con_wal_writer.close()
            con.close()

        # T3: write_canonical_transcript_jsonl survives unpaired surrogates
        surr_tr = bt.CanonicalTranscript(
            tool="claude", session_id="surr-1", cwd=str(self.project), source_path="/tmp/s.jsonl",
            turns=[bt.CanonicalTurn(turn=1, role="user", ts="2026-11-30T10:00:00Z", tool_source="claude", text="hello \ud800 world")],
        )
        surr_out = self.root / "surr.jsonl"
        bt.write_canonical_transcript_jsonl(surr_tr, surr_out)
        written = surr_out.read_text(encoding="utf-8")
        self.assertIn("hello", written)

        # T4: session_ref empty or tiny substring must NOT accidentally load unrelated file
        cc_dir = self.root / "t4_cc"
        cc_proj = cc_dir / "projects" / "-proj"
        cc_proj.mkdir(parents=True)
        (cc_proj / "other-123.jsonl").write_text(
            json.dumps({
                "type": "user", "sessionId": "other-123", "cwd": str(self.project),
                "timestamp": "2026-11-30T10:00:00Z",
                "message": {"role": "user", "content": "<pasted_content>clip</pasted_content>\nreal issue"},
            }) + "\n",
            encoding="utf-8",
        )
        # T5: >2500-char tool error preserved losslessly in L0 error_excerpt
        long_err = "E" * 2600
        (cc_proj / "err-long-1.jsonl").write_text(
            "\n".join([
                json.dumps({
                    "type": "user", "sessionId": "err-long-1", "cwd": str(self.project),
                    "timestamp": "2026-11-30T10:00:00Z", "message": {"role": "user", "content": "run"},
                }),
                json.dumps({
                    "type": "assistant", "timestamp": "2026-11-30T10:00:01Z",
                    "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "pytest"}}]},
                }),
                json.dumps({
                    "type": "user", "timestamp": "2026-11-30T10:00:02Z",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu1", "is_error": True, "content": long_err}]},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        # T7: empty/corrupt file skipped cleanly even under all_projects=True
        (cc_proj / "empty-ghost.jsonl").write_text("", encoding="utf-8")

        old_cc = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = str(cc_dir)
        try:
            self.assertIsNone(bt.load_transcript("claude", "", self.project))
            self.assertIsNone(bt.load_transcript("claude", "1", self.project))
            # T8: _load_claude strips <pasted_content> from title
            loaded_other = bt.load_transcript("claude", "other-123", self.project)
            self.assertIsNotNone(loaded_other)
            self.assertEqual(loaded_other.title, "real issue")
            loaded_err = bt.load_transcript("claude", "err-long-1", self.project)
            self.assertEqual(len(loaded_err.turns[1].tool_calls[0].error_excerpt), 2600)
            all_cc = bt.discover_sessions(self.project, tools=["claude"], all_projects=True, limit=20)
            self.assertNotIn("empty-ghost", [s.session_id for s in all_cc])
        finally:
            if old_cc is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old_cc

        # T6: Antigravity interrupted RUNNING non-task tool call -> dangling, ERROR -> source_aborted
        ag_dir = self.root / "t6_ag"
        logs_dir = ag_dir / "brain" / "ag-err-1" / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-11-30T10:00:00Z", "content": "check"}),
                json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": "2026-11-30T10:00:01Z", "content": "calling", "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/x"}}]}),
                json.dumps({"step_index": 2, "source": "TOOL", "type": "GENERIC", "status": "RUNNING", "created_at": "2026-11-30T10:00:02Z", "content": "aborted mid call"}),
                json.dumps({"step_index": 3, "source": "SYSTEM", "type": "ERROR_MESSAGE", "status": "DONE", "created_at": "2026-11-30T10:00:03Z", "content": "quota exhausted"}),
            ]) + "\n",
            encoding="utf-8",
        )
        old_ag = os.environ.get("ANTIGRAVITY_HOME")
        os.environ["ANTIGRAVITY_HOME"] = str(ag_dir)
        try:
            tr_ag = bt.load_transcript("antigravity", "ag-err-1", self.project)
            self.assertIsNotNone(tr_ag)
            self.assertEqual(tr_ag.turns[1].tool_calls[0].status, "dangling")
            self.assertTrue(tr_ag.loss.source_aborted)
            self.assertTrue(any("quota exhausted" in t.text for t in tr_ag.turns))
        finally:
            if old_ag is None:
                os.environ.pop("ANTIGRAVITY_HOME", None)
            else:
                os.environ["ANTIGRAVITY_HOME"] = old_ag

        # T9: tree JSONL discovers late explicit title & preserves id-less trailing node
        pi_dir = self.root / "t9_pi"
        pi_sess = pi_dir / "sessions"
        pi_sess.mkdir(parents=True)
        rows = [json.dumps({"type": "session", "id": "pi-late-1", "cwd": str(self.project)})]
        for idx in range(25):
            rows.append(json.dumps({
                "type": "message", "id": f"n{idx}",
                **({"parentId": f"n{idx - 1}"} if idx > 0 else {}),
                "message": {"role": "user", "content": f"msg {idx}"},
            }))
        rows.append(json.dumps({"type": "title", "title": "Late Explicit Title"}))
        rows.append(json.dumps({"type": "message", "message": {"role": "assistant", "content": "idless tail"}}))
        (pi_sess / "pi-late-1.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
        old_pi = os.environ.get("PI_HOME")
        os.environ["PI_HOME"] = str(pi_dir)
        try:
            pi_list = bt.discover_sessions(self.project, tools=["pi"], limit=10)
            self.assertEqual(pi_list[0].title, "Late Explicit Title")
            pi_tr = bt.load_transcript("pi", "pi-late-1", self.project)
            self.assertTrue(any("idless tail" in t.text for t in pi_tr.turns))
        finally:
            if old_pi is None:
                os.environ.pop("PI_HOME", None)
            else:
                os.environ["PI_HOME"] = old_pi

        # T10: Grok updates.jsonl-only session discovered & loaded cleanly without false warning
        grok_dir = self.root / "t10_grok"
        enc = urllib.parse.quote(str(self.project.resolve()), safe="")
        gsdir = grok_dir / "sessions" / enc / "grok-up-1"
        gsdir.mkdir(parents=True)
        (gsdir / "updates.jsonl").write_text(
            json.dumps({
                "timestamp": "2026-11-30T10:00:00Z",
                "params": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "aborted prompt"}}},
            }) + "\n",
            encoding="utf-8",
        )
        old_grok = os.environ.get("GROK_HOME")
        os.environ["GROK_HOME"] = str(grok_dir)
        try:
            g_list = bt.discover_sessions(self.project, tools=["grok"], limit=10)
            self.assertEqual([s.session_id for s in g_list], ["grok-up-1"])
            g_tr = bt.load_transcript("grok", "grok-up-1", self.project)
            self.assertIsNotNone(g_tr)
            self.assertTrue(g_tr.loss.source_aborted)
            self.assertFalse(any("cannot read" in w for w in g_tr.loss.warnings))
        finally:
            if old_grok is None:
                os.environ.pop("GROK_HOME", None)
            else:
                os.environ["GROK_HOME"] = old_grok

        # T11: Alma errorText & OpenCode v1 user part & assistant error
        alma_dir = self.root / "t11_alma"
        alma_dir.mkdir()
        acon = sqlite3.connect(alma_dir / "chat_threads.db")
        acon.execute("CREATE TABLE workspaces (id TEXT, path TEXT)")
        acon.execute("CREATE TABLE chat_threads (id TEXT, title TEXT, updated_at INT, workspace_id TEXT)")
        acon.execute("CREATE TABLE chat_messages (thread_id TEXT, message TEXT, timestamp INT)")
        acon.execute("INSERT INTO workspaces VALUES ('w1', ?)", (str(self.project.resolve()),))
        acon.execute("INSERT INTO chat_threads VALUES ('al-err-1', 'Alma Err', 1795520200000, 'w1')")
        acon.execute("INSERT INTO chat_messages VALUES ('al-err-1', ?, 1795520201000)", (json.dumps({
            "role": "assistant",
            "parts": [{"type": "tool-bash", "toolCallId": "tc1", "input": {}, "state": "output-error", "errorText": "alma secret command failed"}],
        }),))
        acon.commit()
        acon.close()
        old_alma = os.environ.get("ALMA_DATA_DIR")
        os.environ["ALMA_DATA_DIR"] = str(alma_dir)
        try:
            al_tr = bt.load_transcript("alma", "al-err-1", self.project)
            self.assertEqual(al_tr.turns[0].tool_calls[0].status, "error")
            self.assertIn("alma secret command failed", al_tr.turns[0].tool_calls[0].error_excerpt)
        finally:
            if old_alma is None:
                os.environ.pop("ALMA_DATA_DIR", None)
            else:
                os.environ["ALMA_DATA_DIR"] = old_alma

        # T12/T13/T15: _flatten_text_blocks, camelCase secret redaction, normalize_timestamp space+offset & worktree priority
        self.assertIn("abc", bt._flatten_text_blocks({"value": "abc"}))
        red = bt.redact_unbounded('{"apiKey": "sk-test-secret-12345", "accessToken": "tok_xyz_999"}')
        self.assertNotIn("sk-test-secret-12345", red)
        self.assertNotIn("tok_xyz_999", red)
        self.assertEqual(bt.normalize_timestamp("2026-11-30 10:00:00 +08:00"), "2026-11-30T02:00:00Z")
        self.assertEqual(bt.normalize_timestamp(0), "")
        nested_wt = self.project / ".worktrees" / "w1"
        nested_wt.mkdir(parents=True)
        self.assertEqual(bt.match_project_path(str(nested_wt), self.project, [nested_wt]), "sibling_worktree")

    def test_security_redaction_schema_confinement_and_edge_regressions(self):
        import time

        # 1. Plural keys, Authorization Token/ApiKey, gh[pousr]_, single-token URL, yet LLM token counts survive
        p_sec = "sk-proj-" + "plural1234567890"
        p_pass = "db-pass-" + "plural-9999"
        p_sec2 = "sec-plural-" + "9999"
        p_tok = "tok_abc_" + "123456789"
        p_key = "key_xyz_" + "123456789"
        p_pat = "glpat-" + "token998877"
        raw = json.dumps({
            "api_keys": p_sec,
            "passwords": p_pass,
            "secrets": p_sec2,
            "input_tokens": 1200,
            "output_tokens": 350,
            "auth": "Authorization: Token " + p_tok,
            "api": "Authorization: ApiKey " + p_key,
            "gh": "ghu_" + "A" * 24 + " " + "ghr_" + "B" * 24,
            "url": f"https://{p_pat}@gitlab.com/org/repo.git",
        })
        red = bt.redact_unbounded(raw)
        for leaked in (p_sec, p_pass, p_sec2, p_tok, p_key, p_pat, "A" * 24, "B" * 24):
            self.assertNotIn(leaked, red)
        self.assertIn("1200", red)
        self.assertIn("350", red)

        # Linear-time ReDoS immunity on long escaped-quote payloads
        t0 = time.monotonic()
        _ = bt.redact_unbounded('{"text": "token=\\"' + ('a\\"b' * 2500) + '"}')
        self.assertLess(time.monotonic() - t0, 0.5)

        # 2. _detect_shell_error handles camelCase tool names & trailing exit code after earlier 0
        self.assertEqual(bt._detect_shell_error("Command exited with code 0\n...\nCommand exited with code 2", "runCommand"), (True, 2))

        # 3. Cross-tool schema rejection & outside-root path confinement
        cx_foreign = self.root / "foreign_codex.jsonl"
        cx_foreign.write_text(json.dumps({
            "type": "session_meta", "timestamp": "2026-12-01T10:00:00Z",
            "payload": {"id": "cx-f1", "cwd": str(self.project)},
        }) + "\n", encoding="utf-8")
        self.assertIsNone(bt.load_transcript("claude", str(cx_foreign), self.project))
        self.assertIsNone(bt.load_transcript("claude", str(cx_foreign), self.project, allow_outside_root=True))

        outside_cc = self.root / "outside_cc.jsonl"
        outside_cc.write_text(json.dumps({
            "type": "user", "sessionId": "out-1", "cwd": str(self.project),
            "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "secret file"},
        }) + "\n", encoding="utf-8")
        self.assertIsNone(bt.load_transcript("claude", str(outside_cc), self.project))
        self.assertIsNotNone(bt.load_transcript("claude", str(outside_cc), self.project, allow_outside_root=True))

        # 4. Pi tree header_ids: parentId pointing to session header does NOT trigger linear fallback
        pi_dir = self.root / "hdr_pi"
        (pi_dir / "sessions").mkdir(parents=True)
        (pi_dir / "sessions" / "hdr-1.jsonl").write_text("\n".join([
            json.dumps({"type": "session", "id": "hdr-1", "cwd": str(self.project)}),
            json.dumps({"type": "message", "id": "abandoned", "parentId": "hdr-1", "message": {"role": "user", "content": "ABANDONED_BRANCH"}}),
            json.dumps({"type": "message", "id": "keep1", "parentId": "hdr-1", "message": {"role": "user", "content": "ACTIVE_BRANCH"}}),
        ]) + "\n", encoding="utf-8")
        old_pi = os.environ.get("PI_HOME")
        os.environ["PI_HOME"] = str(pi_dir)
        try:
            pi_tr = bt.load_transcript("pi", "hdr-1", self.project)
            self.assertEqual([t.text for t in pi_tr.turns], ["ACTIVE_BRANCH"])
            self.assertFalse(pi_tr.loss.warnings)
        finally:
            if old_pi is None:
                os.environ.pop("PI_HOME", None)
            else:
                os.environ["PI_HOME"] = old_pi

        # 5. Grok preserves assistant text alongside encrypted_content; Antigravity chunks sort naturally (10 after 9)
        grok_dir = self.root / "enc_grok"
        enc = urllib.parse.quote(str(self.project.resolve()), safe="")
        gsdir = grok_dir / "sessions" / enc / "gk-enc"
        gsdir.mkdir(parents=True)
        (gsdir / "chat_history.jsonl").write_text(json.dumps({
            "role": "assistant", "encrypted_content": "cipher123", "content": "KEEP_ASSISTANT_TEXT",
        }) + "\n", encoding="utf-8")
        old_grok = os.environ.get("GROK_HOME")
        os.environ["GROK_HOME"] = str(grok_dir)
        try:
            gk_tr = bt.load_transcript("grok", "gk-enc", self.project)
            self.assertEqual(gk_tr.loss.encrypted_reasoning_blocks, 1)
            self.assertIn("KEEP_ASSISTANT_TEXT", gk_tr.turns[0].text)
        finally:
            if old_grok is None:
                os.environ.pop("GROK_HOME", None)
            else:
                os.environ["GROK_HOME"] = old_grok

        ag_root = self.root / "nat_ag"
        chunks = ag_root / "brain" / "ag-chunk-1" / ".system_generated" / "logs" / "chunks" / "transcript"
        chunks.mkdir(parents=True)
        (chunks / "9.jsonl").write_text(json.dumps({"source": "USER_EXPLICIT", "content": "TURN_9"}) + "\n", encoding="utf-8")
        (chunks / "10.jsonl").write_text(json.dumps({"source": "USER_EXPLICIT", "content": "TURN_10"}) + "\n", encoding="utf-8")
        old_ag = os.environ.get("ANTIGRAVITY_HOME")
        os.environ["ANTIGRAVITY_HOME"] = str(ag_root)
        try:
            ag_tr = bt.load_transcript("antigravity", "ag-chunk-1", self.project)
            self.assertEqual([t.text for t in ag_tr.turns], ["TURN_9", "TURN_10"])
        finally:
            if old_ag is None:
                os.environ.pop("ANTIGRAVITY_HOME", None)
            else:
                os.environ["ANTIGRAVITY_HOME"] = old_ag


if __name__ == "__main__":
    unittest.main()

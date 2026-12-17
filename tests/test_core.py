import json
import multiprocessing
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest
from typing import List
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / "lib"))

try:
    import baton_core as hc
except ImportError:
    hc = None


def append_worker(root, index):
    import sys
    sys.path.insert(0, str(pathlib.Path(root).parent / "lib"))
    from baton_core import Store
    Store(pathlib.Path(root)).append_event({"kind": "workbench", "tool": "worker", "summary": str(index)})


def start_worker(root, project, index, queue):
    import sys
    sys.path.insert(0, str(pathlib.Path(root).parent / "lib"))
    from baton_core import ActiveLeaseError, Store
    try:
        Store(pathlib.Path(root)).start(pathlib.Path(project), "worker", str(index), ["a.txt"], session_id="s" + str(index))
        queue.put("ok")
    except ActiveLeaseError:
        queue.put("blocked")


@unittest.skipIf(hc is None, "baton_core not implemented")
class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-v2-test-")
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        # GIT_CONFIG_GLOBAL 屏蔽不掉 XDG 默认忽略文件(~/.config/git/ignore):
        # core.excludesFile 一旦存在就会覆盖它,不存在就回落生效。测试要的是
        # 「没有全局忽略」的确定环境,所以连 XDG 目录一起指向空目录。
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)
        # doctor_fix() 用 pathlib.Path.home() 定位 ~/.local/bin/baton，不读 Store root。
        # 不隔离 HOME 时，调用 doctor_fix 的用例会把真实用户的 CLI 软链重指到本仓库，
        # 2026-12-15 的全量测试就因此把 M6 副本的软链改回了生产实现（静默回退）。
        # 必须恢复原值而不是 pop：HOME 被删掉会让同进程后续用例与子进程失去 home。
        prev_home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp.name
        self.addCleanup(
            lambda: os.environ.__setitem__("HOME", prev_home)
            if prev_home is not None
            else os.environ.pop("HOME", None)
        )
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = (self.home / "repo").resolve()
        self.project.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.project, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.project, check=True)
        (self.project / "a.txt").write_text("one\n")
        subprocess.run(["git", "add", "a.txt"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.project, check=True)
        subprocess.run(["git", "branch", "-M", "main"], cwd=self.project, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_register_project_does_not_modify_worktree(self):
        before = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.project, text=True)
        self.store.register_project(self.project)
        after = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.project, text=True)
        self.assertEqual(before, after)
        self.assertFalse((self.project / "AGENTS.md").exists())
        self.assertFalse((self.project / ".agent-baton").exists())

    def test_append_event_has_uuid_utc_and_private_redaction(self):
        event = self.store.append_event({
            "kind": "workbench",
            "tool": "hermes",
            "summary": "API key sk-abcdefghijklmnop changed",
            "files": [str(self.home / ".zshrc")],
            "private": False,
        })
        self.assertRegex(event["id"], r"^[0-9a-f-]{36}$")
        self.assertTrue(event["ts"].endswith("Z"))
        self.assertNotIn("sk-abcdefghijklmnop", event["summary"])
        self.assertIn("[REDACTED]", event["summary"])
        self.assertEqual(oct(self.store.workbench_path.stat().st_mode & 0o777), "0o600")

    def test_private_event_not_rendered(self):
        self.store.append_event({"kind": "workbench", "tool": "claude", "summary": "secret", "private": True})
        text = self.store.render_overview()
        self.assertNotIn("secret", text)

    def test_issue_lifecycle_uses_latest_status(self):
        self.store.register_project(self.project)
        self.store.append_project_event(self.project, {
            "kind": "finish", "tool": "codex", "summary": "partial", "session_id": "s1",
            "issues": [{"id": "auth-test", "status": "open", "text": "add auth test"}],
        })
        self.store.append_project_event(self.project, {
            "kind": "resolve", "tool": "hermes", "summary": "done",
            "issues": [{"id": "auth-test", "status": "resolved", "text": "add auth test"}],
        })
        status = self.store.project_status(self.project)
        self.assertEqual(status["open_issues"], [])

    def test_status_reports_unknown_when_git_fails(self):
        self.store.register_project(self.project)
        with mock.patch("baton_core.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 1)):
            status = self.store.project_status(self.project)
        self.assertEqual(status["git"]["state"], "unknown")
        self.assertIn("error", status["git"])

    def test_start_detects_active_lease_and_base_head(self):
        self.store.register_project(self.project)
        first = self.store.start(self.project, "claude", "auth", ["a.txt"], session_id="s1")
        self.assertTrue(first["base_head"])
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "codex", "same", ["a.txt"], session_id="s2")

    def test_finish_closes_lease_and_captures_git_facts(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "edit", ["a.txt"], session_id="s1")
        (self.project / "a.txt").write_text("two\n")
        event = self.store.finish(self.project, "claude", "edited", session_id="s1")
        self.assertEqual(event["kind"], "finish")
        self.assertIn("a.txt", [x["path"] for x in event["git"]["changes"]])
        self.assertEqual(self.store.active_leases(self.project), [])

    def test_malformed_jsonl_is_reported_not_silently_ignored(self):
        self.store.root.mkdir(parents=True, exist_ok=True)
        self.store.workbench_path.write_text("{bad json}\n")
        problems = self.store.doctor()
        self.assertTrue(any("malformed" in p for p in problems))

    def test_atomic_overview_write_and_permissions(self):
        self.store.append_event({"kind": "workbench", "tool": "hermes", "summary": "changed zshrc"})
        path = self.store.write_overview()
        self.assertTrue(path.exists())
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertFalse(any(path.parent.glob("*.tmp")))

    def test_archive_keeps_recent_events(self):
        self.store.root.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            self.store.append_event({"kind": "workbench", "tool": "x", "summary": str(i)})
        archived = self.store.archive(retain=2)
        self.assertEqual(archived, 3)
        self.assertEqual(len(self.store.read_jsonl(self.store.workbench_path)), 2)

    def test_concurrent_writers_do_not_lose_events(self):
        ctx = multiprocessing.get_context("spawn")
        procs = [ctx.Process(target=append_worker, args=(str(self.store.root), i)) for i in range(12)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(10)
            self.assertEqual(p.exitcode, 0)
        rows = self.store.read_jsonl(self.store.workbench_path)
        self.assertEqual(len(rows), 12)
        self.assertEqual({x["summary"] for x in rows}, {str(i) for i in range(12)})

    def test_invalid_event_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store._append(self.store.workbench_path, {"schema": 2, "id": "x", "ts": "bad", "kind": "evil"})

    def test_heartbeat_keeps_lease_and_abort_closes_it(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "edit", ["a.txt"], session_id="s1")
        self.store.heartbeat(self.project, "claude", "s1", "still active")
        self.assertEqual(len(self.store.active_leases(self.project)), 1)
        self.store.abort(self.project, "claude", "s1", "stopped")
        self.assertEqual(self.store.active_leases(self.project), [])

    def test_concurrent_overlapping_start_is_atomic(self):
        self.store.register_project(self.project)
        ctx = multiprocessing.get_context("spawn")
        q = ctx.Queue()
        ps = [ctx.Process(target=start_worker, args=(str(self.store.root), str(self.project), i, q)) for i in range(12)]
        for p in ps: p.start()
        for p in ps: p.join(10)
        results = [q.get(timeout=2) for _ in ps]
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(len(self.store.active_leases(self.project)), 1)

    def test_archive_refuses_malformed_jsonl_without_data_loss(self):
        self.store.append_event({"kind": "workbench", "tool": "x", "summary": "good"})
        with self.store.workbench_path.open("a") as fh: fh.write("{truncated\n")
        before = self.store.workbench_path.read_bytes()
        with self.assertRaises(ValueError): self.store.archive(retain=1)
        self.assertEqual(self.store.workbench_path.read_bytes(), before)

    def test_git_facts_preserve_spaces_and_rename_paths(self):
        old = self.project / "a b.txt"
        old.write_text("x")
        subprocess.run(["git", "add", "a b.txt"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "space"], cwd=self.project, check=True)
        subprocess.run(["git", "mv", "a b.txt", "c d.txt"], cwd=self.project, check=True)
        changes = self.store.git_facts(self.project)["changes"]
        self.assertEqual(changes, [{"status": "R.", "path": "c d.txt", "orig_path": "a b.txt"}])

    def _no_global_gitignore(self):
        """让本用例不受用户全局 gitignore 影响 —— 否则 .agent-baton/ 那半边断言恒真。"""
        for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            os.environ[k] = os.devnull
            self.addCleanup(os.environ.pop, k, None)
        # GIT_CONFIG_GLOBAL 屏蔽不掉 XDG 默认忽略文件(~/.config/git/ignore):
        # core.excludesFile 一旦存在就会覆盖它,不存在就回落生效。测试要的是
        # 「没有全局忽略」的确定环境,所以连 XDG 目录一起指向空目录。
        xdg = pathlib.Path(self.tmp.name) / "xdg-empty"
        xdg.mkdir(exist_ok=True)
        os.environ["XDG_CONFIG_HOME"] = str(xdg)
        self.addCleanup(os.environ.pop, "XDG_CONFIG_HOME", None)

    def test_git_facts_ignores_batons_own_projection_files(self):
        """排除:把自己写的投影算进项目变更的实现。

        PROGRESS.md 与 .agent-baton/current.md 由 baton 自己写出,写入动作本身
        会弄脏工作区。若把它们计入 changes,投影就会报告自己造成的变动,
        且 state 永远翻不回 clean —— 这与任何"工作区干净才动手"的自动化构成竞态
        (2026-08-22 实测让 update-dev-tools 的 skm cli 步骤报过一次假失败)。
        """
        # 本机有全局 gitignore 忽略 .agent-baton/,会让该半边断言恒真而测不到东西。
        # 关掉全局与系统配置,让 git 如实上报,两半才都能咬住。
        self._no_global_gitignore()
        (self.project / "PROGRESS.md").write_text("x")
        (self.project / ".agent-baton").mkdir(exist_ok=True)
        (self.project / ".agent-baton" / "current.md").write_text("x")
        facts = self.store.git_facts(self.project)
        self.assertEqual(facts["changes"], [])
        self.assertEqual(facts["state"], "clean")

    def test_git_facts_still_reports_real_changes_alongside_projections(self):
        """排除:把所有未跟踪文件都滤掉的过度实现。"""
        (self.project / "PROGRESS.md").write_text("x")
        (self.project / "real.txt").write_text("x")
        facts = self.store.git_facts(self.project)
        self.assertEqual([c["path"] for c in facts["changes"]], ["real.txt"])
        self.assertEqual(facts["state"], "dirty")

    def test_private_project_event_not_rendered_or_aggregated(self):
        self.store.register_project(self.project)
        self.store.append_project_event(self.project, {"kind": "finish", "tool": "x", "summary": "PRIVATE-TEXT", "session_id": "private-s", "private": True, "issues": [{"id":"private","status":"open","text":"PRIVATE-TEXT"}]})
        view = (self.project / ".agent-baton/current.md").read_text()
        self.assertNotIn("PRIVATE-TEXT", view)
        self.assertEqual(self.store.project_status(self.project)["open_issues"], [])

    def test_duplicate_active_session_and_wrong_tool_finish_rejected(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "one", ["a.txt"], session_id="same")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "claude", "two", ["other.txt"], session_id="same")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.finish(self.project, "codex", "bad", session_id="same")

    def test_paths_are_normalized_and_outside_project_rejected(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "one", ["a.txt"], session_id="s1")
        with self.assertRaises(hc.ActiveLeaseError):
            self.store.start(self.project, "codex", "two", ["./a.txt"], session_id="s2")
        self.store.abort(self.project, "claude", "s1", "stop")
        with self.assertRaises(ValueError):
            self.store.start(self.project, "codex", "outside", ["../outside"], session_id="s3")

    def test_naive_timestamp_rejected(self):
        event = {"schema":2,"id":"x","ts":"2026-07-16T12:00:00","kind":"workbench","tool":"x","summary":"x","private":False}
        with self.assertRaises(ValueError): self.store._append(self.store.workbench_path, event)

    def test_doctor_validates_semantic_schema(self):
        self.store.workbench_path.write_text(json.dumps({"schema":2,"id":"x","ts":"2026-07-16T12:00:00Z","kind":"workbench","tool":"x","summary":"x","private":"yes","issues":"bad"})+"\n")
        self.assertTrue(any("invalid event" in x for x in self.store.doctor()))

    def test_archive_retain_must_be_positive(self):
        with self.assertRaises(ValueError): self.store.archive(retain=0)

    def test_scoped_memory_recall_and_supersede(self):
        self.store.remember("codex", "reply-language", "preference", "Use Chinese for operational work")
        self.store.remember("codex", "auth-design", "decision", "Use signed callbacks", project=self.project)

        memories = self.store.recall(project=self.project)
        self.assertEqual({x["memory_key"] for x in memories}, {"reply-language", "auth-design"})
        # Memory API v1 has no `verified` field, so every service memory reads
        # back as recorded rather than verified.
        self.assertFalse(next(x for x in memories if x["memory_key"] == "auth-design")["verified"])
        self.assertEqual([x["memory_key"] for x in self.store.recall()], ["reply-language"])

        # A newer revision of the same key replaces the previous text; v1 has no
        # "superseded" status to set from remember(), and old revisions are only
        # visible through the explicitly authorized history endpoint.
        self.store.remember("codex", "auth-design", "decision", "Replaced by OAuth PKCE", project=self.project)
        memories = self.store.recall(project=self.project)
        self.assertEqual({x["memory_key"] for x in memories}, {"reply-language", "auth-design"})
        self.assertEqual(next(x for x in memories if x["memory_key"] == "auth-design")["summary"],
                         "Replaced by OAuth PKCE")

    def test_private_memory_is_not_recalled_or_rendered(self):
        self.store.remember("codex", "public", "lesson", "Public lesson")
        self.store.remember("codex", "private", "lesson", "Private lesson", private=True)
        self.assertEqual([x["memory_key"] for x in self.store.recall()], ["public"])
        rendered = "".join(self.store.render_memory_index("2026-07-25T01:00:00+08:00").values())
        self.assertNotIn("Private lesson", rendered)

        self.store.remember("codex", "public", "lesson", "Private replacement", private=True)
        self.assertEqual(self.store.recall(), [])
        rendered = "".join(self.store.render_memory_index("2026-07-25T01:00:00+08:00").values())
        self.assertNotIn("Public lesson", rendered)

    def test_memory_fields_and_why_show_supersession_chain(self):
        # `scope`/`source_session`/`confidence`/`status` are rejected by Memory
        # API v1, so the chain here is built from two real revisions.  The old
        # revision is only readable through why()'s explicit history endpoint.
        self.store.remember(
            "codex", "release-flow", "decision", "Use five-section commits",
            expires_at="2027-01-01T00:00:00Z",
        )
        self.store.remember(
            "codex", "release-flow", "decision", "Use six-section commits",
        )
        active = self.store.recall("six-section")[0]
        self.assertEqual(active["memory_status"], "active")
        self.assertEqual(active["summary"], "Use six-section commits")
        self.assertNotIn("expires_at", active)

        chain = self.store.why("release-flow")
        self.assertEqual([entry["memory_status"] for entry in chain["chain"]], ["superseded", "active"])
        self.assertEqual(chain["chain"][0]["summary"], "Use five-section commits")
        self.assertEqual(chain["chain"][1]["summary"], "Use six-section commits")
        self.assertEqual(chain["chain"][1]["revision"], active["revision"])

    def test_why_hides_private_historical_revisions_by_default(self) -> None:
        from baton_memory_port import make_port

        created = self.store.remember("codex", "private-history", "decision", "public original text")
        updated = self.store.remember(
            "codex", "private-history", "decision", "private replacement text", private=True,
        )
        port = make_port(self.store)
        projection = port._get_projection(created["memory_id"])
        self.assertEqual(projection["visibility"], "private")
        republish = port.client.set_visibility(
            created["memory_id"],
            {"visibility": "public", "expected_revision": projection["revision"], "reason": "republish"},
            idempotency_key="idem-republish-why",
        )
        self.assertIn(republish.status_code, (200, 201), republish.body)
        default = self.store.why("private-history")
        self.assertEqual([entry["summary"] for entry in default["chain"]], ["private replacement text"])
        self.assertEqual([entry["private"] for entry in default["chain"]], [False])
        self.assertNotIn("public original text", json.dumps(default, ensure_ascii=False))
        owner = self.store.why("private-history", include_private=True)
        self.assertEqual(
            [entry["summary"] for entry in owner["chain"]],
            ["public original text", "public original text", "private replacement text", "private replacement text"],
        )
        self.assertEqual([entry["private"] for entry in owner["chain"]], [True, True, True, False])
        self.assertEqual(updated["memory_id"], created["memory_id"])

    def test_remember_public_to_private_revises_only_after_privatising(self):
        from baton_memory_port import MemoryPortUnavailable, make_port

        created = self.store.remember("codex", "switch-private", "decision", "old public text")
        port = make_port(self.store)
        revise = port.client.revise_memory
        port.client.revise_memory = mock.Mock(
            side_effect=port._client_module.MemoryUnavailable("simulated timeout"),
        )
        try:
            with self.assertRaises(MemoryPortUnavailable):
                port.remember(
                    "codex", "switch-private", "decision", "new secret text", private=True,
                )
        finally:
            port.client.revise_memory = revise
        projection = port._get_projection(created["memory_id"])
        self.assertEqual(projection["visibility"], "private")
        self.assertEqual(projection["text"], "old public text")
        self.assertEqual(projection["revision"], 2)
        history = port.client.history(created["memory_id"]).body
        self.assertTrue(all(rev["visibility"] == "private" for rev in history["revisions"]))
        self.assertNotIn("new secret text", json.dumps(history, ensure_ascii=False))

    def test_recall_expires_memory_at_boundary(self):
        self.store.remember("codex", "temporary", "lesson", "Temporary note", expires_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.store.recall(), [])

    def test_memory_survives_workbench_archive(self):
        self.store.remember("codex", "durable", "project", "Keep this fact")
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "one"})
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "two"})
        self.store.archive(retain=1)
        self.assertEqual(self.store.recall()[0]["memory_key"], "durable")

    def test_doctor_checks_archived_memory_events(self):
        archive = self.store.root / "archive" / "workbench-20260725010000.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_text("{broken\n")
        self.assertTrue(any("malformed" in problem for problem in self.store.doctor()))

    def test_review_writes_idempotent_obsidian_projection(self):
        vault = self.home / "vault"
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "Updated tool docs", "files": ["/tmp/doc"]})
        self.store.append_event({"kind": "workbench", "tool": "codex", "summary": "Hidden", "private": True})
        self.store.remember("codex", "tool-policy", "decision", "Keep skill updates explicit")

        first = self.store.review_memory(vault, date="today")
        daily = pathlib.Path(first["daily"]).read_text()
        index = pathlib.Path(first["index"]).read_text()
        landing = pathlib.Path(first["landing"]).read_text()
        self.assertIn("Updated tool docs", daily)
        self.assertNotIn("Hidden", daily)
        self.assertIn("永久记忆-全量", index)
        all_page = pathlib.Path(first["pages"][0]).read_text()
        self.assertIn("tool-policy", all_page)
        self.assertIn("Keep skill updates explicit", all_page)
        self.assertIn("[[长期记忆/永久记忆]]", landing)

        second = self.store.review_memory(vault, date="today")
        self.assertEqual(first["daily"], second["daily"])
        self.assertEqual(len(list((vault / "每日复盘").glob("*.md"))), 1)

    def test_progress_md_rendered_at_project_root(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "implement login", ["a.txt"], session_id="s1")
        progress_path = self.project / "PROGRESS.md"
        self.assertTrue(progress_path.exists())
        text = progress_path.read_text(encoding="utf-8")
        self.assertIn("Project Progress & Agent Handover", text)
        self.assertIn("Active Leases", text)
        self.assertIn("claude", text)
        self.assertIn("implement login", text)

        (self.project / "a.txt").write_text("two\n")
        self.store.finish(
            self.project, "claude", "finished auth", "s1",
            issues=[{"id": "oauth", "status": "open", "text": "implement oauth callback"}]
        )
        text_after = progress_path.read_text(encoding="utf-8")
        self.assertIn("[TODO] `oauth` — implement oauth callback", text_after)
        self.assertIn("finished auth", text_after)

    def test_git_sync_commits_with_done_and_todo(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "antigravity", "task1", ["a.txt"], session_id="s1")
        (self.project / "a.txt").write_text("modified\n")
        
        # Finish with open issue -> [TODO]
        event = self.store.finish(
            self.project, "antigravity", "partial feature", "s1",
            issues=[{"id": "test1", "status": "open", "text": "write unit tests"}],
            push=False,
        )
        sync_res = self.store.git_sync(self.project, tool="antigravity", summary="partial feature", push=False)
        self.assertTrue(sync_res["committed"])
        self.assertIsNotNone(sync_res["commit"])

        log = subprocess.check_output(["git", "log", "-n", "1", "--pretty=%B"], cwd=self.project, text=True)
        self.assertIn("[TODO]", log)
        self.assertNotIn("Agent Tool:", log)
        self.assertIn("partial feature", log)
        # 日常 sync-git 默认 auto -> 紧凑分级，待办以「关联事项」形式呈现；五段式仅 --release/tier=full 才出现
        self.assertIn("待办 `test1`: write unit tests", log)

    def test_git_sync_unstages_sensitive_files(self):
        self.store.register_project(self.project)
        # Create sensitive files and safe files
        (self.project / ".env").write_text("DB_PASSWORD=secret\n")
        claude_dir = self.project / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "settings.local.json").write_text("{}\n")
        (self.project / ".env.example").write_text("DB_PASSWORD=example\n")
        (self.project / "safe.py").write_text("print('hello')\n")

        res = self.store.git_sync(self.project, tool="antigravity", summary="add safe.py", push=False)
        self.assertTrue(res["committed"])
        self.assertIn(".env", res["unstaged_sensitive"])
        self.assertIn(".claude/settings.local.json", res["unstaged_sensitive"])

        # Check committed files
        committed_files = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", "HEAD"], cwd=self.project, text=True).splitlines()
        self.assertIn("safe.py", committed_files)
        self.assertIn(".env.example", committed_files)
        self.assertNotIn(".env", committed_files)
        self.assertNotIn(".claude/settings.local.json", committed_files)

    def test_sensitive_rename_is_unstaged_atomically(self):
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        (self.project / ".env").write_text("DB_" + "PASSWORD=value\n")
        subprocess.run(["git", "add", "-f", ".env"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "track env"], cwd=self.project, check=True)
        subprocess.run(["git", "mv", ".env", "config.txt"], cwd=self.project, check=True)
        diff_text = subprocess.run(
            ["git", "diff", "--cached", "--no-color"], cwd=self.project,
            capture_output=True, text=True, check=True,
        ).stdout
        missing = self.store._staged_blobs_missing_from_diff(self.project, env, diff_text)
        self.assertIn("config.txt", missing)
        unstaged = self.store.filter_staged_sensitive_files(self.project, env)
        self.assertEqual(unstaged, [".env"])
        cached = subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=self.project,
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(cached.strip(), "")
        self.assertTrue((self.project / "config.txt").is_file())
        # Renaming an ordinary tracked file onto a sensitive name is unstaged too.
        subprocess.run(["git", "reset", "HEAD"], cwd=self.project, check=True)
        subprocess.run(["git", "checkout", "--", ".env"], cwd=self.project, check=True)
        (self.project / "config.txt").unlink()
        subprocess.run(["git", "mv", "a.txt", ".env.production"], cwd=self.project, check=True)
        unstaged = self.store.filter_staged_sensitive_files(self.project, env)
        self.assertIn(".env.production", unstaged)
        cached = subprocess.run(
            ["git", "diff", "--cached", "--name-only"], cwd=self.project,
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(cached.strip(), "")

    def test_secret_scan_matches_database_url_credentials(self):
        hit = self.store._scan_text_for_secret(
            "DATABASE_URL=postgresql://app:" + "s3cr3tPass" + "@db.internal:5432/app\n"
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit[0], "Database URL with credentials")
        self.assertIsNone(self.store._scan_text_for_secret(
            "reference: postgresql://user:${DB_PASSWORD}@db.internal/app\n"
        ))
        self.assertIsNone(self.store._scan_text_for_secret(
            'DSN = f"postgresql://{PGUSER}:{PGPASSWORD}@127.0.0.1:{PORT}/{DB}"\n'
        ))

    def test_hook_drift_remediation_command_is_valid(self):
        import importlib.machinery
        import importlib.util
        import re as _re

        self.store.register_project(self.project)
        hooks_dir = self.project / ".git" / "hooks"
        for name, req_exec in hc.Store.GIT_HOOK_SPECS:
            src = ROOT / "hooks" / name
            if src.exists():
                shutil.copyfile(src, hooks_dir / name)
                (hooks_dir / name).chmod(0o755 if req_exec else 0o644)
        (hooks_dir / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        msg = self.store._check_project_hooks_sync(self.project, strict=False)
        self.assertIsNotNone(msg)
        match = _re.search(r"`([^`]+)`", msg)
        self.assertIsNotNone(match, msg)
        command = match.group(1)
        self.assertNotIn("--force", command)
        args = shlex.split(command)
        self.assertEqual(args[:2], ["baton", "install-hooks"])
        loader = importlib.machinery.SourceFileLoader("baton_cli_remediation", str(ROOT / "bin" / "baton"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        parsed = module.build_parser().parse_args(args[1:])
        self.assertEqual(parsed.command, "install-hooks")

    def test_checkpoint_and_rollback_lifecycle(self):
        self.store.register_project(self.project)
        (self.project / "feature.py").write_text("def hello(): return 1\n")

        # Create checkpoint (explicit commit mode test)
        cp_res = self.store.checkpoint(self.project, tool="antigravity", summary="add hello function", session_id="s1", mode="commit")
        self.assertTrue(cp_res["committed"])
        self.assertIsNotNone(cp_res["commit"])

        log_subj = subprocess.check_output(["git", "log", "-1", "--pretty=%s"], cwd=self.project, text=True).strip()
        self.assertIn("wip(root): add hello function", log_subj)

        # Rollback
        rb_res = self.store.rollback(self.project, steps=1)
        self.assertTrue(rb_res["rolled_back"])
        self.assertFalse((self.project / "feature.py").exists())

    def test_checkpoint_never_commits_projection_files(self):
        self.store.register_project(self.project)
        (self.project / "PROGRESS.md").write_text("projection\n")
        subprocess.run(["git", "add", "PROGRESS.md"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "track projection"], cwd=self.project, check=True)
        (self.project / "feature.py").write_text("real work\n")
        (self.project / "PROGRESS.md").write_text("new projection\n")

        res = self.store.checkpoint(self.project, tool="codex", summary="feature step", mode="commit")

        self.assertTrue(res["committed"])
        committed = subprocess.check_output(
            ["git", "show", "--name-only", "--pretty=format:", "HEAD"],
            cwd=self.project, text=True,
        ).splitlines()
        self.assertIn("feature.py", committed)
        self.assertNotIn("PROGRESS.md", committed)
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--", "PROGRESS.md"],
            cwd=self.project, text=True,
        )
        self.assertIn("PROGRESS.md", dirty)

    def test_git_sync_squashes_unpushed_wip_checkpoints_on_push(self):
        self.store.register_project(self.project)
        # Create a mock remote
        remote_dir = self.home / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=self.project, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.project, check=True)

        # Make two WIP checkpoint commits
        (self.project / "file1.py").write_text("x = 1\n")
        self.store.checkpoint(self.project, tool="antigravity", summary="step 1", mode="commit")
        (self.project / "file2.py").write_text("y = 2\n")
        self.store.checkpoint(self.project, tool="antigravity", summary="step 2", mode="commit")

        # Assert local is ahead by 2 WIP commits
        unpushed = subprocess.check_output(["git", "log", "origin/main..HEAD", "--oneline"], cwd=self.project, text=True).splitlines()
        self.assertEqual(len(unpushed), 2)

        # Explicit squash -> should auto squash into 1 clean release commit
        res = self.store.git_sync(self.project, tool="antigravity", summary="feat: complete feature [DONE]", push=True, squash=True)
        self.assertTrue(res["committed"])
        self.assertTrue(res["pushed"])

        # Check commits pushed to remote: only 1 new commit beyond init!
        all_commits = subprocess.check_output(["git", "log", "--oneline"], cwd=self.project, text=True).splitlines()
        self.assertEqual(len(all_commits), 2)  # init + squashed release commit
        self.assertIn("feat: complete feature [DONE]", all_commits[0])

    def test_git_sync_preserves_unpushed_wip_commits_by_default(self):
        self.store.register_project(self.project)
        remote_dir = self.home / "remote-preserve.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=self.project, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.project, check=True)

        (self.project / "file1.py").write_text("x = 1\n")
        self.store.checkpoint(self.project, tool="codex", summary="step 1", mode="commit")
        (self.project / "file2.py").write_text("y = 2\n")
        self.store.checkpoint(self.project, tool="codex", summary="step 2", mode="commit")

        res = self.store.git_sync(
            self.project, tool="codex", summary="feat: ship [DONE]", push=True
        )

        self.assertTrue(res["pushed"])
        self.assertFalse(res["committed"])
        published = subprocess.check_output(
            ["git", "log", "origin/main", "--pretty=%s"], cwd=self.project, text=True
        ).splitlines()
        self.assertIn(published[0], ("wip(.agent-baton): step 2", "wip(root): step 2"))
        self.assertIn(published[1], ("wip(.agent-baton): step 1", "wip(root): step 1"))

    def test_list_checkpoints(self):
        self.store.register_project(self.project)
        # Create a mock remote
        remote_dir = self.home / "remote_list.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=self.project, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.project, check=True)

        # Initially 0 checkpoints
        res0 = self.store.list_checkpoints(self.project)
        self.assertEqual(res0["count"], 0)
        self.assertEqual(res0["checkpoints"], [])

        # Make two checkpoints
        (self.project / "a.py").write_text("a=1\n")
        self.store.checkpoint(self.project, tool="antigravity", summary="add a.py", mode="commit")
        (self.project / "b.py").write_text("b=2\n")
        self.store.checkpoint(self.project, tool="antigravity", summary="add b.py", mode="commit")

        res2 = self.store.list_checkpoints(self.project)
        self.assertEqual(res2["count"], 2)
        self.assertEqual(len(res2["checkpoints"]), 2)
        self.assertTrue(res2["checkpoints"][0]["is_head"])
        self.assertIn("add b.py", res2["checkpoints"][0]["summary"])
        self.assertFalse(res2["checkpoints"][1]["is_head"])
        self.assertIn("add a.py", res2["checkpoints"][1]["summary"])

    def test_unregister_project(self):
        self.store.register_project(self.project)
        self.assertIn(self.project, self.store.registered_projects())
        ok = self.store.unregister_project(self.project)
        self.assertTrue(ok)
        self.assertNotIn(self.project, self.store.registered_projects())
        self.assertFalse(self.store.unregister_project(self.project))

    def test_prune_projects(self):
        self.store.register_project(self.project)
        dead_path = self.home / "nonexistent"
        symlink_path = self.home / "repo-symlink"
        symlink_path.symlink_to(self.project)

        projects_file = self.home / ".agent-baton" / "projects.json"
        data = json.loads(projects_file.read_text())
        data[str(dead_path)] = {"path": str(dead_path), "registered_at": "2026-01-01T00:00:00Z"}
        data[str(symlink_path)] = {"path": str(symlink_path), "registered_at": "2026-01-01T00:00:00Z"}
        projects_file.write_text(json.dumps(data))

        res = self.store.prune_projects()
        self.assertIn(str(dead_path), res["pruned_dead"])
        self.assertIn(str(symlink_path), res["pruned_duplicates"])

        # Subsequent prune finds nothing
        res2 = self.store.prune_projects()
        self.assertEqual(res2["pruned_dead"], [])
        self.assertEqual(res2["pruned_duplicates"], [])

    def test_doctor_detects_dead_and_duplicate_projects(self):
        self.store.register_project(self.project)
        dead_path = self.home / "nonexistent"
        symlink_path = self.home / "repo-symlink"
        symlink_path.symlink_to(self.project)

        projects_file = self.home / ".agent-baton" / "projects.json"
        data = json.loads(projects_file.read_text())
        data[str(dead_path)] = {"path": str(dead_path), "registered_at": "2026-01-01T00:00:00Z"}
        data[str(symlink_path)] = {"path": str(symlink_path), "registered_at": "2026-01-01T00:00:00Z"}
        projects_file.write_text(json.dumps(data))

        problems = self.store.doctor()
        self.assertTrue(any("not found on disk" in p and str(dead_path) in p for p in problems))
        self.assertTrue(any("duplicate registered project" in p and str(symlink_path) in p for p in problems))

    def test_rollback_aborts_on_uncommitted_changes_unless_forced(self):
        self.store.register_project(self.project)
        (self.project / "step1.txt").write_text("1")
        self.store.checkpoint(self.project, tool="antigravity", summary="step 1", mode="commit")

        # Dirty worktree without checkpoint
        (self.project / "uncommitted.txt").write_text("dangerous")

        with self.assertRaises(ValueError) as ctx:
            self.store.rollback(self.project, steps=1)
        self.assertIn("working tree has uncommitted changes", str(ctx.exception))

        # Forced rollback succeeds
        rb_res = self.store.rollback(self.project, steps=1, force=True)
        self.assertTrue(rb_res["rolled_back"])

    def test_workbench_debounces_rapid_duplicate_events(self):
        e1 = self.store.append_event({"kind": "workbench", "tool": "test", "summary": "action", "files": ["f.txt"]})
        e2 = self.store.append_event({"kind": "workbench", "tool": "test", "summary": "action", "files": ["f.txt"]})
        self.assertEqual(e1["id"], e2["id"])
        # Different summary is not debounced
        e3 = self.store.append_event({"kind": "workbench", "tool": "test", "summary": "different", "files": ["f.txt"]})
        self.assertNotEqual(e1["id"], e3["id"])

    def test_rollback_file_selective(self):
        self.store.register_project(self.project)
        (self.project / "file1.txt").write_text("v1")
        (self.project / "file2.txt").write_text("v1")
        self.store.checkpoint(self.project, tool="antigravity", summary="checkpoint 1")

        # Update both files
        (self.project / "file1.txt").write_text("v2")
        (self.project / "file2.txt").write_text("v2")
        self.store.checkpoint(self.project, tool="antigravity", summary="checkpoint 2")

        # Selectively roll back file1 only to HEAD~1
        res = self.store.rollback(self.project, steps=1, files=["file1.txt"])
        self.assertTrue(res["rolled_back"])
        self.assertIn("file1.txt", res["files"])
        self.assertEqual((self.project / "file1.txt").read_text(), "v1")
        self.assertEqual((self.project / "file2.txt").read_text(), "v2")

    def test_break_lease(self):
        self.store.register_project(self.project)
        self.store.start(self.project, "toolA", "task A", ["a.txt"], session_id="sess-A")
        active = self.store.active_leases(self.project)
        self.assertEqual(len(active), 1)

        # Break specific lease
        res = self.store.break_lease(self.project, tool="admin", session_id="sess-A")
        self.assertTrue(res["broken"])
        self.assertIn("sess-A", res["cleared_sessions"])
        self.assertEqual(len(self.store.active_leases(self.project)), 0)

    def test_handoff_and_pickup(self):
        self.store.register_project(self.project)
        # Tool A creates handoff
        envelope = self.store.handoff(
            self.project, tool="claude", summary="auth refactor",
            to_tool="codex", context="blocked on jwt signature check", files=["a.txt"]
        )
        self.assertEqual(envelope["status"], "pending")
        self.assertEqual(envelope["to_tool"], "codex")

        # Tool B (unmatched tool) sees no match if filtering, but pickup inspects pending
        res_codex = self.store.pickup(self.project, tool="codex")
        self.assertEqual(len(res_codex), 1)
        self.assertEqual(res_codex[0]["summary"], "auth refactor")

        # Codex accepts handoff
        accepted = self.store.pickup(self.project, tool="codex", accept=True)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["status"], "accepted")
        self.assertEqual(accepted[0]["accepted_by"], "codex")

        # Subsequent pickup has no pending
        self.assertEqual(len(self.store.pickup(self.project, tool="codex")), 0)

    def test_lease_intent_and_workbench_drift_detection(self):
        self.store.start(
            self.project, "claude", "edit", ["a.txt"], session_id="s1", intent="write",
        )
        self.store.append_event({
            "kind": "workbench", "tool": "codex", "summary": "touched a.txt",
            "files": [str(self.project / "a.txt")], "project": str(self.project),
        })
        events = self.store.read_jsonl(self.project / ".agent-baton" / "events.jsonl")
        drift = [event for event in events if event.get("kind") == "lease_drift"]
        self.assertEqual(len(drift), 1)
        self.assertEqual(drift[0]["session_id"], "s1")
        self.assertEqual(drift[0]["files"], ["a.txt"])
        self.assertEqual(drift[0]["intent"], "write")

    def test_handoff_pickup_transfers_lease_ownership(self):
        self.store.start(
            self.project, "claude", "handoff task", ["b.txt"], session_id="s1", intent="write",
        )
        envelope = self.store.handoff(
            self.project, tool="claude", summary="transfer task", to_tool="codex",
            files=["b.txt"], session_id="s1",
        )
        accepted = self.store.pickup(
            self.project, tool="codex", accept=True, session_id="s2",
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["handoff_id"], envelope["handoff_id"])
        active = self.store.active_leases(self.project)
        self.assertEqual([lease["session_id"] for lease in active], ["s2"])
        self.assertEqual(active[0]["tool"], "codex")
        self.assertEqual(active[0]["intent"], "write")

    def test_recall_top_k_and_ranking(self):
        self.store.remember("tool", "jwt-auth-config", "decision", "use RS256 for all jwt tokens")
        self.store.remember("tool", "auth-session-timeout", "plan", "jwt session expires in 2 hours")
        self.store.remember("tool", "database-migration", "lesson", "always run migration in transaction")

        # Recall with top_k
        top1 = self.store.recall("jwt", limit=10, top_k=1)
        self.assertEqual(len(top1), 1)

        # Recall ranking: 'jwt-auth-config' has jwt in its key and text, so it
        # must rank first.  The service's relevance gate narrows a bare token
        # query to the best cluster, so assert the ranking it does guarantee.
        all_jwt = self.store.recall("jwt", limit=10)
        self.assertIn("jwt", all_jwt[0]["memory_key"])
        self.assertEqual(top1[0]["memory_key"], all_jwt[0]["memory_key"])

        # The unfiltered authorized list still returns every active memory.
        everything = self.store.recall("", limit=10)
        self.assertEqual({x["memory_key"] for x in everything},
                         {"jwt-auth-config", "auth-session-timeout", "database-migration"})

    def test_no_squash_preserves_commit_history(self):
        self.store.register_project(self.project)
        # Create an upstream bare remote so push works
        remote_path = self.home / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote_path)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_path)], cwd=self.project, check=True)
        # Initial push to set upstream
        subprocess.run(["git", "push", "-u", "origin", "HEAD:main"], cwd=self.project, check=True)

        # Make two WIP checkpoints
        (self.project / "a.txt").write_text("edit 1")
        self.store.checkpoint(self.project, tool="antigravity", summary="step 1", mode="commit")
        (self.project / "a.txt").write_text("edit 2")
        self.store.checkpoint(self.project, tool="antigravity", summary="step 2", mode="commit")

        # Finish with push and no_squash=True
        self.store.start(self.project, "antigravity", "finish task", ["a.txt"], session_id="sess-fin")
        res = self.store.finish(self.project, "antigravity", "final release", "sess-fin", push=True, no_squash=True)
        self.assertTrue(res["git_sync"]["pushed"])

        # Check git log on project: WIP checkpoints should NOT have been squashed!
        log = subprocess.run(["git", "-C", str(self.project), "log", "--oneline"], capture_output=True, text=True).stdout
        self.assertIn("step 1", log)
        self.assertIn("step 2", log)

    def test_commit_failure_restores_staged_and_squash_no_upstream_and_merge_and_secrets(self):
        self.store.register_project(self.project)
        # 1. checkpoint & git_sync restore pre_staged when commit-msg fails
        hdir = self.project / ".agent-baton" / "hooks"
        hdir.mkdir(parents=True, exist_ok=True)
        cm = hdir / "commit-msg"
        cm.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        cm.chmod(0o755)
        subprocess.run(["git", "-C", str(self.project), "config", "--local", "core.hooksPath", str(hdir)], check=True)
        (self.project / "pre.py").write_text("p=1\n")
        (self.project / "unstaged.py").write_text("u=1\n")
        subprocess.run(["git", "-C", str(self.project), "add", "pre.py"], check=True)
        with self.assertRaises(ValueError):
            self.store.checkpoint(self.project, tool="codex", summary="fail cp", mode="commit")
        self.assertEqual(
            subprocess.run(["git", "-C", str(self.project), "diff", "--cached", "--name-only"], capture_output=True, text=True).stdout.splitlines(),
            ["pre.py"],
        )
        res_fail = self.store.git_sync(self.project, tool="codex", summary="feat(core): x [DONE]", push=False)
        self.assertIn("commit failed", res_fail["push_error"])
        self.assertEqual(
            subprocess.run(["git", "-C", str(self.project), "diff", "--cached", "--name-only"], capture_output=True, text=True).stdout.splitlines(),
            ["pre.py"],
        )

        # 2. squash without upstream squashes leading WIPs onto base commit and attempts push
        cm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "reset", "HEAD"], capture_output=True)
        self.store.checkpoint(self.project, tool="codex", summary="wip 1", mode="commit")
        (self.project / "unstaged.py").write_text("u=2\n")
        self.store.checkpoint(self.project, tool="codex", summary="wip 2", mode="commit")
        remote = self.home / "no-upstream-remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "-C", str(self.project), "remote", "add", "origin", str(remote)], check=True)
        gs_sq = self.store.git_sync(self.project, tool="codex", summary="feat(core): release [DONE]", push=True, squash=True)
        self.assertTrue(gs_sq["committed"], gs_sq)
        self.assertTrue(gs_sq["pushed"], gs_sq)
        self.assertEqual(len(subprocess.run(["git", "-C", str(self.project), "log", "--oneline"], capture_output=True, text=True).stdout.splitlines()), 2)

        # 3. DIFF_SECRET_PATTERNS catches Bearer & JWT
        bearer_tok = "Be" + "arer " + "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9." + "eyJzdWIiOiIxMjM0In0." + "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        (self.project / "jwt.py").write_text(f'TOKEN = "{bearer_tok}"\n')
        subprocess.run(["git", "-C", str(self.project), "add", "jwt.py"], check=True)
        self.assertIsNotNone(self.store.scan_staged_diff_for_secrets(self.project, os.environ))

        # 4. merge_events deduplicates, sorts by ts/seq, normalizes seq, and enforces mem_winners
        merged = hc.Store.merge_events(
            [{"id": "e1", "ts": "2026-11-27T10:00:00Z", "seq": 1, "kind": "workbench"}],
            [{"id": "e1", "ts": "2026-11-27T10:00:00Z", "seq": 1, "kind": "workbench"},
             {"id": "e2", "ts": "2026-11-27T09:00:00Z", "seq": 1, "kind": "memory"}],
        )
        self.assertEqual([e["id"] for e in merged], ["e2", "e1"])
        self.assertEqual([e["seq"] for e in merged], [1, 2])

        mem_merged = hc.Store.merge_events(
            [{"id": "m-win", "ts": "2026-11-27T10:00:00Z", "seq": 1, "kind": "memory",
              "project": "/p", "memory_key": "k1", "memory_version": 5, "summary": "winner"}],
            [{"id": "m-lose", "ts": "2026-11-27T10:00:00Z", "seq": 2, "kind": "memory",
              "project": "/p", "memory_key": "k1", "memory_version": 2, "summary": "loser"}],
        )
        self.assertEqual([e["id"] for e in mem_merged], ["m-lose", "m-win"])

    def test_adversarial_core_regressions(self):
        self.store.register_project(self.project)
        # 1. git_sync --squash abort restores BOTH orig HEAD and partial index staging
        (self.project / "partial.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "partial.py"], check=True)
        subprocess.run(["git", "-C", str(self.project), "commit", "-qm", "base partial"], check=True)
        (self.project / "partial.py").write_text("line1-wip\nline2\nline3\n", encoding="utf-8")
        self.store.checkpoint(self.project, tool="codex", summary="wip A")
        (self.project / "partial.py").write_text("line1-wip\nline2-wip\nline3\n", encoding="utf-8")
        self.store.checkpoint(self.project, tool="codex", summary="wip B")
        orig_head = subprocess.run(["git", "-C", str(self.project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        # Stage a specific version into index, then modify working tree differently
        (self.project / "partial.py").write_text("staged-only-version\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "partial.py"], check=True)
        (self.project / "partial.py").write_text("worktree-extra-version\n", encoding="utf-8")
        # Force commit-msg hook failure during squash
        hdir = self.project / ".agent-baton" / "hooks"
        hdir.mkdir(parents=True, exist_ok=True)
        cm = hdir / "commit-msg"
        cm.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        cm.chmod(0o755)
        subprocess.run(["git", "-C", str(self.project), "config", "--local", "core.hooksPath", str(hdir)], check=True)
        res_abort = self.store.git_sync(self.project, tool="codex", summary="feat(core): release [DONE]", push=False, squash=True)
        self.assertIn("commit failed", res_abort.get("push_error", ""))
        after_head = subprocess.run(["git", "-C", str(self.project), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(after_head, orig_head)
        staged_blob = subprocess.run(["git", "-C", str(self.project), "show", ":partial.py"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(staged_blob, "staged-only-version\n")
        self.assertEqual((self.project / "partial.py").read_text(encoding="utf-8"), "worktree-extra-version\n")

        # 2. rollback(force=False) does NOT treat .agent-baton-notes.txt as baton metadata
        subprocess.run(["git", "-C", str(self.project), "reset", "HEAD"], capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "checkout", "--", "partial.py"], check=True)
        self.store._consume_active_checkpoints_after_commit(self.project, "main", self.store._git_env())
        (self.project / ".agent-baton-notes.txt").write_text("user file\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.rollback(self.project, steps=1, force=False)
        (self.project / ".agent-baton-notes.txt").unlink()

        # 3. security_report catches dangling symlinks and checks index.sqlite3
        dangling = self.store.root / "index.sqlite3"
        dangling.unlink(missing_ok=True)
        os.symlink(self.home / "nonexistent-target", dangling)
        sec = self.store.security_report()
        self.assertTrue(any("symlink" in iss and "index.sqlite3" in iss for iss in sec["issues"]), sec["issues"])
        dangling.unlink()

        # 4. _latest_memories disambiguates same-basename projects
        p_a = (self.home / "org_a" / "app").resolve()
        p_b = (self.home / "org_b" / "app").resolve()
        for p in (p_a, p_b):
            p.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=p, check=True)
            self.store.register_project(p)
        self.store.remember("claude", "same-key", "decision", "fact from org_a", project=p_a)
        self.store.remember("claude", "same-key", "decision", "fact from org_b", project=p_b)
        mems = self.store._latest_memories()
        summaries = {m["summary"] for m in mems.values()}
        self.assertIn("fact from org_a", summaries)
        self.assertIn("fact from org_b", summaries)

    def test_git_sync_squash_with_no_push_still_squashes(self):
        self.store.register_project(self.project)
        remote_dir = self.home / "remote_nopush_sq.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=self.project, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.project, check=True)

        (self.project / "f1.py").write_text("a = 1\n")
        self.store.checkpoint(self.project, tool="codex", summary="wip 1")
        (self.project / "f2.py").write_text("b = 2\n")
        self.store.checkpoint(self.project, tool="codex", summary="wip 2")

        res = self.store.git_sync(self.project, tool="codex", summary="feat: local squash [DONE]", push=False, squash=True)
        self.assertTrue(res["committed"])
        self.assertFalse(res["pushed"])
        commits = subprocess.check_output(["git", "log", "--oneline"], cwd=self.project, text=True).splitlines()
        self.assertEqual(len(commits), 2)
        self.assertIn("feat: local squash [DONE]", commits[0])

    def test_install_project_untracks_preexisting_projection_files(self):
        self.store.register_project(self.project)
        (self.project / "PROGRESS.md").write_text("tracked projection\n")
        subprocess.run(["git", "add", "PROGRESS.md"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "mistakenly track progress"], cwd=self.project, check=True)

        self.store.install_project(self.project, pathlib.Path(__file__).resolve().parents[1])
        tracked = subprocess.check_output(["git", "ls-files", "--", "PROGRESS.md"], cwd=self.project, text=True).strip()
        self.assertEqual(tracked, "")
        self.assertTrue((self.project / "PROGRESS.md").exists())
        self.assertIn("PROGRESS.md", (self.project / ".gitignore").read_text())

    def test_stream4_core_hardening(self):
        from unittest import mock

        # 1. Unborn HEAD in git_facts reports clean/dirty instead of 'unknown'
        unborn = self.home / "unborn-repo"
        unborn.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=unborn, check=True)
        (unborn / "first.py").write_text("print(1)\n", encoding="utf-8")
        uf = self.store.git_facts(unborn)
        self.assertEqual(uf["state"], "dirty")
        self.assertTrue(any(c.get("path") == "first.py" for c in uf["changes"]))

        # 2. redact() does not silently drop >100 files, atomic_write & events tolerate lone surrogates
        many_files = [f"f_{i:03d}.py" for i in range(120)]
        red_many = hc.redact(many_files)
        self.assertEqual(len(red_many), 120)
        hc.atomic_write(self.home / "surr.txt", "ok\ud800end")
        self.assertIn("ok", (self.home / "surr.txt").read_text(encoding="utf-8"))

        # 3. _lease_states canonical tool aliases & break_lease(stale_only=True) with multiple dead PIDs
        self.store.register_project(self.project)
        self.store.start(self.project, "claude", "work a", ["a.py"], session_id="s-alias-1", pid=999991)
        self.store.heartbeat(self.project, "cc", "s-alias-1")
        self.store.finish(self.project, "cc", "done alias", "s-alias-1")
        self.assertEqual(self.store.active_leases(self.project), [])

        with mock.patch("os.kill", side_effect=ProcessLookupError):
            self.store.start(self.project, "claude", "dead 1", ["d1.py"], session_id="s-dead-1", pid=999992)
            self.store.start(self.project, "codex", "dead 2", ["d2.py"], session_id="s-dead-2", pid=999993)
            bk = self.store.break_lease(self.project, tool="codex", stale_only=True)
        self.assertTrue(bk["broken"])
        self.assertEqual(sorted(bk["cleared_sessions"]), ["s-dead-1", "s-dead-2"])

        # 4. Non-ASCII paths in filter_staged_sensitive_files & _extract_git_changes, and bare '<' secret scan
        sub_cjk = self.project / "中文目录"
        sub_cjk.mkdir()
        (sub_cjk / ".env").write_text("API_" + "KEY=real_value_123456\n", encoding="utf-8")
        (sub_cjk / "代码.py").write_text("TOKEN='" + "ghp_" + "abcdefghijklmnopqrstuvwxyz1234' # a < b\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=self.project, check=True)
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        unstaged = self.store.filter_staged_sensitive_files(self.project, env)
        self.assertIn("中文目录/.env", unstaged)
        chg = self.store._extract_git_changes(self.project, env)
        self.assertIn("中文目录/代码.py", [p for _, p in chg["all_files"]])
        violation = self.store.scan_staged_diff_for_secrets(self.project, env)
        self.assertIsNotNone(violation)
        # Code call assignments must NOT false-positive, while unquoted raw tokens still trigger
        (sub_cjk / "代码.py").write_text(
            "secret_violation = self.scan_staged_diff_for_secrets(project, git_env)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", str(sub_cjk / "代码.py")], cwd=self.project, check=True)
        self.assertIsNone(self.store.scan_staged_diff_for_secrets(self.project, env))
        (sub_cjk / "代码.py").write_text("TO" + "KEN=raw_unquoted_token_value_987654\n", encoding="utf-8")
        subprocess.run(["git", "add", str(sub_cjk / "代码.py")], cwd=self.project, check=True)
        self.assertIsNotNone(self.store.scan_staged_diff_for_secrets(self.project, env))
        subprocess.run(["git", "reset", "HEAD"], cwd=self.project, check=True)
        (sub_cjk / "代码.py").write_text("x = 1\n", encoding="utf-8")

        # 5. git_sync(auto_stage=False) secret failure preserves pre-staged files
        (self.project / "good.py").write_text("ok = True\n", encoding="utf-8")
        (self.project / "bad.py").write_text("MY_TO" + "KEN = 'sk-" + "real-secret-abcdef123456'\n", encoding="utf-8")
        subprocess.run(["git", "add", "good.py", "bad.py"], cwd=self.project, check=True)
        gs_bad = self.store.git_sync(self.project, tool="codex", summary="test", push=False, auto_stage=False)
        self.assertTrue(gs_bad.get("push_error"))
        still_staged = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=self.project, text=True).splitlines()
        self.assertEqual(sorted(still_staged), ["bad.py", "good.py"])
        subprocess.run(["git", "reset", "HEAD"], cwd=self.project, check=True)
        (self.project / "bad.py").unlink()
        (self.project / "good.py").unlink()
        (sub_cjk / ".env").unlink()
        (sub_cjk / "代码.py").unlink()

        # 6. Diverged --squash does NOT wipe local base onto non-ancestor origin/main
        remote_div = self.home / "div_remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote_div)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote_div)], cwd=self.project, check=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=self.project, check=True)
        # Create a diverged commit on origin/main from a separate clone
        peer = self.home / "peer_clone"
        subprocess.run(["git", "clone", str(remote_div), str(peer)], check=True)
        subprocess.run(["git", "config", "user.email", "p@example.com"], cwd=peer, check=True)
        subprocess.run(["git", "config", "user.name", "Peer"], cwd=peer, check=True)
        (peer / "remote_only.txt").write_text("r\n", encoding="utf-8")
        subprocess.run(["git", "add", "remote_only.txt"], cwd=peer, check=True)
        subprocess.run(["git", "commit", "-qm", "remote advance"], cwd=peer, check=True)
        subprocess.run(["git", "push", "origin", "main"], cwd=peer, check=True)
        subprocess.run(["git", "fetch", "origin"], cwd=self.project, check=True)

        (self.project / "local_feat.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "local_feat.py"], cwd=self.project, check=True)
        subprocess.run(["git", "commit", "-qm", "wip(core): local work"], cwd=self.project, check=True)
        head_before_div = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.project, text=True).strip()
        (self.project / "local_feat2.py").write_text("v = 2\n", encoding="utf-8")
        gs_div = self.store.git_sync(self.project, tool="codex", summary="feat(core)!: breaking [DONE]", push=False, squash=True)
        self.assertTrue(gs_div["committed"])
        log_subjects = subprocess.check_output(["git", "log", "--format=%s"], cwd=self.project, text=True).splitlines()
        self.assertEqual(log_subjects[0], "feat(core)!: breaking [DONE]")
        self.assertIn("wip(core): local work", log_subjects)

        # 7. Detached HEAD git_sync(push=True) MUST fail closed instead of pushing to main
        subprocess.run(["git", "checkout", "--detach", "HEAD"], cwd=self.project, check=True, capture_output=True)
        (self.project / "det.py").write_text("d = 1\n", encoding="utf-8")
        gs_det = self.store.git_sync(self.project, tool="codex", summary="feat(core): detached", push=True)
        self.assertFalse(gs_det["pushed"])
        self.assertIn("detached HEAD", gs_det.get("push_error", ""))
        subprocess.run(["git", "checkout", "main"], cwd=self.project, check=True, capture_output=True)

        # 8. rollback --file validates all targets before mutating worktree; ref rollback backs up non-ASCII untracked
        (self.project / "local_feat.py").write_text("MODIFIED_DIRTY\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.rollback(self.project, steps=1, files=["local_feat.py", "does_not_exist.py"])
        self.assertEqual((self.project / "local_feat.py").read_text(encoding="utf-8"), "MODIFIED_DIRTY\n")

        (self.project / "ref_snap.py").write_text("ref = 1\n", encoding="utf-8")
        cp_ref = self.store.checkpoint(self.project, tool="codex", summary="ref cp", mode="ref")
        cjk_untracked = self.project / "未跟踪中文.txt"
        cjk_untracked.write_text("important draft\n", encoding="utf-8")
        rb_ref = self.store.rollback(self.project, checkpoint=cp_ref["ref"], tool="codex", force=True)
        self.assertTrue(rb_ref["rolled_back"])
        backup_dir = pathlib.Path(rb_ref["backed_up_untracked"])
        try:
            self.assertEqual((backup_dir / "未跟踪中文.txt").read_text(encoding="utf-8"), "important draft\n")
        finally:
            shutil.rmtree(backup_dir, ignore_errors=True)

        # 9. prune_project_heartbeats refuses if archive.jsonl is malformed, and hooks timeouts are >= 60/20
        arch_path = self.project / ".agent-baton" / "archive.jsonl"
        arch_path.write_text("{corrupt\n", encoding="utf-8")
        self.store.append_project_event(self.project, {"kind": "heartbeat", "tool": "codex", "ts": "2020-01-01T00:00:00Z", "session_id": "old"})
        with self.assertRaises(ValueError):
            self.store.prune_project_heartbeats(self.project, keep_days=1)
        arch_path.unlink()

        root_repo = pathlib.Path(__file__).resolve().parents[1]
        self.store.doctor_fix(self.project, source_root=root_repo)
        hj = json.loads((self.project / ".agent-baton" / "hooks" / "codex" / "hooks.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(hj["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"], 60)
        self.assertGreaterEqual(hj["hooks"]["SessionStart"][0]["hooks"][0]["timeout"], 20)

    def test_doctor_fix_never_rewrites_a_foreign_cli_symlink(self):
        """回归：doctor_fix 不得把用户已切换的 ~/.local/bin/baton 拽回本仓库。

        2026-12-15 的全量测试把 M6 副本的软链改回了生产实现：该用例的 setUp 只隔离了
        Store root，而 doctor_fix 用 pathlib.Path.home() 定位软链。修好隔离之后还要
        堵住第二条路——用户主动切换到另一份 Baton 后，任何人从任意副本执行
        `doctor --fix` 都不许把软链改回去。这里断言的是新契约：目标指向别的现存
        baton 时原地不动，并记一条 warning 指引用户显式 `install --user --force`。
        """
        link = pathlib.Path(os.environ["HOME"]) / ".local" / "bin" / "baton"
        link.parent.mkdir(parents=True, exist_ok=True)
        foreign = pathlib.Path(self.tmp.name) / "foreign-bin" / "baton"
        foreign.parent.mkdir(parents=True, exist_ok=True)
        foreign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        link.symlink_to(foreign)
        self.assertEqual(os.readlink(link), str(foreign))

        source_root = pathlib.Path(self.tmp.name) / "source-root"
        (source_root / "bin").mkdir(parents=True)
        (source_root / "bin" / "baton").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        warnings: List[str] = []
        fixed = self.store.doctor_fix(self.project, source_root=source_root, warnings=warnings)

        # 软链原地不动，仍然指向用户选择的实现。
        self.assertTrue(link.is_symlink())
        self.assertEqual(pathlib.Path(os.readlink(link)), foreign)
        self.assertNotIn("cli_symlink", fixed)
        self.assertTrue(warnings, "foreign cli symlink must be reported as a warning")
        self.assertIn(str(foreign), warnings[0])
        self.assertIn("install --user --force", warnings[0])
        # 关键断言：隔离 HOME 生效，真实 home 的软链从未被这次调用触碰。
        self.assertNotEqual(pathlib.Path(os.readlink(link)), root_repo_bin())

    def test_doctor_fix_repairs_a_dangling_cli_symlink(self):
        """悬空软链是真坏的安装，doctor_fix 必须修，而不是当成“用户的选择”放过。"""
        link = pathlib.Path(os.environ["HOME"]) / ".local" / "bin" / "baton"
        link.parent.mkdir(parents=True, exist_ok=True)
        gone = pathlib.Path(self.tmp.name) / "deleted-bin" / "baton"
        link.symlink_to(gone)
        self.assertFalse(gone.exists())

        source_root = pathlib.Path(self.tmp.name) / "source-root"
        (source_root / "bin").mkdir(parents=True)
        (source_root / "bin" / "baton").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        warnings: List[str] = []
        fixed = self.store.doctor_fix(self.project, source_root=source_root, warnings=warnings)

        self.assertIn("cli_symlink", fixed)
        self.assertEqual(pathlib.Path(os.readlink(link)), source_root / "bin" / "baton")
        self.assertEqual(warnings, [])


def root_repo_bin() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton"


if __name__ == "__main__":
    unittest.main()




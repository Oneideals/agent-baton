"""Comprehensive unit and integration tests for the redesigned Git commit & checkpoint workflow."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLI = ROOT / "bin" / "baton"
PRE_PUSH = ROOT / "hooks" / "pre-push"
COMMIT_MSG = ROOT / "hooks" / "commit-msg"
AGY_HOOK = ROOT / "hooks" / "antigravity-baton-hook.py"
sys.path.insert(0, str(ROOT / "lib"))

import baton_core as bc
import baton_mcp as bm

GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_SYSTEM=os.devnull,
    BATON_TEST="1",
)


def _git(repo: pathlib.Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, errors="replace",
        env=env or GIT_ENV,
    )


class CommitRedesignTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-redesign-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = (self.home / "repo")
        self.repo.mkdir()
        self.repo = self.repo.resolve()
        self.ab_home = self.home / ".agent-baton"
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.ab_home),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            BATON_TEST="1",
        )
        _git(self.repo, "init", "-q", "-b", "main", env=self.env)
        _git(self.repo, "config", "user.email", "dev@example.com", env=self.env)
        _git(self.repo, "config", "user.name", "Dev User", env=self.env)
        (self.repo / "app.py").write_text("v = 1\n", encoding="utf-8")
        _git(self.repo, "add", "app.py", env=self.env)
        _git(self.repo, "commit", "--no-verify", "-qm", "chore(init): seed", env=self.env)
        self.hooks_dir = self.home / "repo-hooks"
        self.hooks_dir.mkdir()
        for hname in (
            "pre-push",
            "prepare-commit-msg",
            "commit_msg_prepare.py",
            "commit-msg",
            "commit_msg_lint.py",
            "post-commit",
            "pre-commit",
        ):
            src_h = ROOT / "hooks" / hname
            if src_h.exists():
                dst_h = self.hooks_dir / hname
                dst_h.write_bytes(src_h.read_bytes())
                dst_h.chmod(0o755)
        _git(self.repo, "config", "--local", "core.hooksPath", str(self.hooks_dir), env=self.env)
        self.store = bc.Store(self.ab_home)
        self.store.register_project(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cli(self, *args: str, cwd: pathlib.Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(CLI), *args],
            cwd=cwd or self.repo,
            env=env or self.env,
            capture_output=True, text=True, errors="replace",
        )

    def test_chained_ref_checkpoints_dedup_step_rollback_undo_and_prune(self):
        (self.repo / "app.py").write_text("v = 2\n", encoding="utf-8")
        cp1 = self.store.checkpoint(self.repo, "codex", "step one")
        self.assertEqual(cp1["mode"], "ref")
        self.assertFalse(cp1.get("deduped"))

        # Identical worktree dedups cleanly without creating another timestamped ref
        cp_dup = self.store.checkpoint(self.repo, "codex", "dup step")
        self.assertTrue(cp_dup.get("deduped"))
        self.assertEqual(cp_dup["commit"], cp1["commit"])

        # Step 2 creates a chained snapshot whose parent in git commit graph is cp1["commit"]
        (self.repo / "app.py").write_text("v = 3\n", encoding="utf-8")
        cp2 = self.store.checkpoint(self.repo, "codex", "step two")
        self.assertEqual(cp2["parent_ref"], cp1["commit"])
        parents = _git(self.repo, "rev-list", "--parents", "-n", "1", cp2["full_commit"], env=self.env).stdout.split()
        self.assertIn(cp1["full_commit"], parents)

        # list_checkpoints marks latest/active refs
        listed = self.store.list_checkpoints(self.repo)
        self.assertEqual(listed["active_ref_count"], 2)
        self.assertTrue(listed["ref_checkpoints"][0]["is_latest"])
        self.assertIn("step two", listed["ref_checkpoints"][0]["summary"])

        # Default rollback steps=1 steps back from step 2 -> step 1 (preserving undo safety ref!)
        (self.repo / "post.txt").write_text("after cp2\n", encoding="utf-8")
        rb = self.store.rollback(self.repo, steps=1, force=True)
        self.assertTrue(rb["rolled_back"])
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "v = 2\n")
        self.assertFalse((self.repo / "post.txt").exists())
        self.assertTrue(rb.get("undo_ref"))

        # Undo rollback restores the state right before rollback (including post.txt & v=3)
        undone = self.store.rollback(self.repo, undo=True, force=True)
        self.assertTrue(undone["rolled_back"])
        self.assertEqual(undone["mode"], "undo")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "v = 3\n")
        self.assertEqual((self.repo / "post.txt").read_text(encoding="utf-8"), "after cp2\n")

        # Once changes are formally committed, superseded ref snapshots become consumed and prunable
        self.store.commit(
            self.repo, tool="codex", commit_type="fix", summary="consume snapshots",
            why="test checkpoint gc after commit", stage_all=True,
        )
        pruned = self.store.prune_checkpoints(self.repo, keep_count=0, consumed_only=True)
        self.assertGreaterEqual(pruned["count"], 1)

    def test_sync_git_squash_only_folds_trailing_wip_and_merges_notes(self):
        remote = self.home / "remote.git"
        _git(self.repo, "init", "--bare", "-q", str(remote), env=self.env)
        _git(self.repo, "remote", "add", "origin", str(remote), env=self.env)
        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            _git(self.repo, "push", "-q", "-u", "origin", "main", env=self.env)

        # Create one formal unpushed commit FIRST
        (self.repo / "keep.py").write_text("keep = 1\n", encoding="utf-8")
        c1 = self.store.commit(
            self.repo, tool="codex", summary="add baseline module",
            commit_type="fix", why="prepare clean baseline",
            verifications=["pytest baseline -> 1 passed"], stage_all=True,
        )
        self.assertTrue(c1["committed"])

        # Now add TWO trailing WIP commits (using explicit commit mode) after the formal commit
        (self.repo / "w1.py").write_text("w = 1\n", encoding="utf-8")
        w1 = self.store.checkpoint(self.repo, "codex", "wip 1", mode="commit")
        self.store._write_baton_note(self.repo, w1["commit"], {"issues": [{"id": "BUG-9", "status": "resolved", "text": "fixed"}]})
        (self.repo / "w2.py").write_text("w = 2\n", encoding="utf-8")
        self.store.checkpoint(self.repo, "codex", "wip 2", mode="commit")

        # Squash during sync-git: MUST preserve c1 AND fold only w1+w2 into final release commit!
        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            res = self.store.git_sync(
                self.repo, tool="codex", squash=True, push=True,
                summary="feat(core): complete feature [DONE]",
                problem="trailing wip", cause="multi-step iteration", solution="consolidate",
                compat="EXPLICIT-COMPAT-SYNC",
                release_notes=["完成新模块发布"],
                verifications=["pytest -> all passed"],
            )
        self.assertTrue(res["committed"], res)
        self.assertTrue(res["pushed"], res)
        subjects = _git(self.repo, "log", "origin/main", "--pretty=format:%s", env=self.env).stdout.splitlines()
        self.assertEqual(len(subjects), 3, subjects)  # init, add baseline module, feat(core): complete feature
        self.assertIn("complete feature", subjects[0])
        self.assertIn("add baseline module", subjects[1])
        note = self.store._read_baton_note(self.repo, "HEAD")
        self.assertIsNotNone(note)
        self.assertTrue(any(i.get("id") == "BUG-9" for i in (note or {}).get("issues", [])))
        self.assertEqual((note or {}).get("problem"), "trailing wip")
        self.assertEqual((note or {}).get("cause"), "multi-step iteration")
        self.assertEqual((note or {}).get("solution"), "consolidate")
        self.assertEqual((note or {}).get("compat"), "EXPLICIT-COMPAT-SYNC")

    def test_pre_push_blocks_unconsolidated_wip_on_main_but_allows_wip_branch(self):
        remote = self.home / "remote-hook.git"
        _git(self.repo, "init", "--bare", "-q", str(remote), env=self.env)
        _git(self.repo, "remote", "add", "origin", str(remote), env=self.env)
        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            _git(self.repo, "push", "-q", "-u", "origin", "main", env=self.env)
        base_sha = _git(self.repo, "rev-parse", "origin/main", env=self.env).stdout.strip()

        (self.repo / "wip_file.py").write_text("x = 1\n", encoding="utf-8")
        self.store.checkpoint(self.repo, "codex", "local wip", mode="commit")
        wip_sha = _git(self.repo, "rev-parse", "HEAD", env=self.env).stdout.strip()

        hook_env = {k: v for k, v in self.env.items() if k != "BATON_TEST"}
        hook_env["USER_APPROVED"] = "1"
        hook_env.pop("ALLOW_WIP_PUSH", None)

        # Pushing WIP commit to main MUST be rejected even with USER_APPROVED=1
        blocked = subprocess.run(
            ["sh", str(PRE_PUSH)],
            cwd=self.repo, env=hook_env,
            input=f"refs/heads/main {wip_sha} refs/heads/main {base_sha}\n",
            capture_output=True, text=True,
        )
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("WIP", blocked.stdout + blocked.stderr)

        # Pushing WIP commit to wip/topic branch IS allowed with USER_APPROVED=1
        zero = "0" * 40
        wip_branch_ok = subprocess.run(
            ["sh", str(PRE_PUSH)],
            cwd=self.repo, env=hook_env,
            input=f"refs/heads/wip/exp {wip_sha} refs/heads/wip/exp {zero}\n",
            capture_output=True, text=True,
        )
        self.assertEqual(wip_branch_ok.returncode, 0, wip_branch_ok.stderr)

        # Explicit ALLOW_WIP_PUSH=1 override on main succeeds
        hook_env["ALLOW_WIP_PUSH"] = "1"
        override_ok = subprocess.run(
            ["sh", str(PRE_PUSH)],
            cwd=self.repo, env=hook_env,
            input=f"refs/heads/main {wip_sha} refs/heads/main {base_sha}\n",
            capture_output=True, text=True,
        )
        self.assertEqual(override_ok.returncode, 0, override_ok.stderr)

    def test_commit_tiers_targeted_staging_manifest_from_context_dry_run_and_lint(self):
        # Install real commit-msg hook in this temp repo WITHOUT BATON_TEST bypass!
        hdir = self.repo / ".githooks"
        hdir.mkdir()
        for name in ("commit-msg", "commit_msg_lint.py"):
            dst = hdir / name
            dst.write_bytes((ROOT / "hooks" / name).read_bytes())
            dst.chmod(0o755)
        _git(self.repo, "config", "--local", "core.hooksPath", str(hdir), env=self.env)
        real_hook_env = {k: v for k, v in self.env.items() if k != "BATON_TEST"}

        # Start lease & create ref checkpoint for --from-context
        self.store.start(self.repo, "codex", "fix parser boundary", ["target.py"], session_id="s-ctx")
        (self.repo / "target.py").write_text("def parse(): return 1\n", encoding="utf-8")
        (self.repo / "other_staged.py").write_text("other = 1\n", encoding="utf-8")
        _git(self.repo, "add", "other_staged.py", env=self.env)
        self.store.checkpoint(self.repo, "codex", "guard empty input")

        # Dry run leaves HEAD & index untouched
        dry = self.store.commit(
            self.repo, tool="codex", commit_type="fix",
            files=["target.py"], from_context=True,
            verifications=["pytest -> ok"], dry_run=True,
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["tier"], "compact")
        self.assertEqual(dry["files"], ["target.py"])
        self.assertEqual(
            _git(self.repo, "diff", "--cached", "--name-only", env=self.env).stdout.splitlines(),
            ["other_staged.py"],
        )

        # Real commit targeting --lease s-ctx commits ONLY target.py and preserves other_staged.py!
        latest_ref_before = _git(
            self.repo, "rev-parse", "--verify", self.store._latest_ref_for_branch("main"), env=self.env,
        ).stdout.strip()
        r_cm = self._run_cli(
            "commit", "--project", str(self.repo), "--tool", "codex",
            "--lease", "s-ctx", "--from-context", "--type", "fix",
            "--verification", "pytest tests/test_parser.py -> 5 passed",
            "--json", env=real_hook_env,
        )
        self.assertEqual(r_cm.returncode, 0, r_cm.stdout + r_cm.stderr)
        cm_data = json.loads(r_cm.stdout)
        self.assertEqual(cm_data["tier"], "compact")
        self.assertEqual(cm_data["files"], ["target.py"])
        self.assertTrue(cm_data["note_written"])
        self.assertIn("other_staged.py", cm_data.get("remaining_dirty_files", []))
        self.assertNotIn("remaining_checkpoint_ref", cm_data)
        # --only leaves the pre-existing safety checkpoint ref untouched.
        latest_ref_after = _git(
            self.repo, "rev-parse", "--verify", self.store._latest_ref_for_branch("main"), env=self.env,
        ).stdout.strip()
        self.assertEqual(latest_ref_after, latest_ref_before)
        self.assertEqual(
            _git(self.repo, "diff", "--cached", "--name-only", env=self.env).stdout.splitlines(),
            ["other_staged.py"],
        )

        # Tier 2 fails fast when [RELEASE] / --release is requested without --release-note / --verification
        with self.assertRaises(ValueError) as ctx_err:
            self.store.commit(
                self.repo, tool="codex", commit_type="feat",
                summary="release milestone [RELEASE]", why="only why",
            )
        self.assertIn("--release-note", str(ctx_err.exception))

        # Tier 2 via --manifest succeeds cleanly through real commit-msg lint with zero placeholders
        manifest_path = self.home / "commit.json"
        manifest_path.write_text(json.dumps({
            "type": "feat",
            "summary": "支持配置文件清单提交",
            "problem": "长参数在 shell 下转义困难",
            "cause": "缺乏结构化 JSON 入口",
            "solution": "新增 --manifest 参数从 JSON 载入提交信息",
            "release_notes": ["新增结构化清单文件提交流程，多行说明与逐文件备注无需手动转义。"],
            "file_notes": {"other_staged.py": "添加配置模块原型"},
            "verifications": ["pytest tests/test_commit_redesign.py -> passed"],
        }, ensure_ascii=False), encoding="utf-8")
        r_mf = self._run_cli(
            "commit", "--project", str(self.repo), "--tool", "codex",
            "--manifest", f"@{manifest_path}", "--json", env=real_hook_env,
        )
        self.assertEqual(r_mf.returncode, 0, r_mf.stdout + r_mf.stderr)
        body = _git(self.repo, "log", "-1", "--pretty=%B", env=self.env).stdout
        self.assertIn("## 2. 根因与决策", body)
        self.assertNotIn("未提供", body)

        # Manifest `"tier": "full"` is NOT shadowed by default CLI `--tier=None`
        (self.repo / "tier_mf.py").write_text("t = 1\n", encoding="utf-8")
        bad_mf = self.home / "tier_full_incomplete.json"
        bad_mf.write_text(json.dumps({
            "type": "fix",
            "tier": "full",
            "summary": "manifest full tier check",
            "why": "only why without release_notes/verifications",
        }, ensure_ascii=False), encoding="utf-8")
        r_bad_mf = self._run_cli(
            "commit", "--project", str(self.repo), "--tool", "codex",
            "--all", "--manifest", f"@{bad_mf}", "--json", env=real_hook_env,
        )
        self.assertNotEqual(r_bad_mf.returncode, 0)
        self.assertIn("--release-note", r_bad_mf.stderr + r_bad_mf.stdout)

    def test_amend_and_trace_and_pushed_guard_and_hook_drift(self):
        # Local unpushed commit + amend merges notes and saves undo backup
        (self.repo / "mod.py").write_text("m = 1\n", encoding="utf-8")
        c1 = self.store.commit(
            self.repo, tool="codex", commit_type="fix", summary="initial fix",
            why="handle nil", verifications=["check 1"], stage_all=True,
        )
        (self.repo / "mod.py").write_text("m = 2\n", encoding="utf-8")
        am = self.store.amend(
            self.repo, tool="codex", stage_all=True,
            verifications=["check 1", "check 2"], file_notes={"mod.py": "strengthen guard"},
        )
        self.assertTrue(am["amended"])
        self.assertNotEqual(am["commit"], c1["commit"])
        self.assertTrue(am["undo_ref"])

        tr = self.store.trace(self.repo, limit=3)
        top_note = tr["commits"][0]["note"]
        self.assertIn(c1["commit_sha"], top_note.get("superseded_commits", []))
        self.assertEqual(top_note.get("verifications"), ["check 1", "check 2"])
        self.assertTrue(tr["undo_refs"])

        # Undo amend restores exact pre-amend commit (c1) while preserving pre-amend worktree edits (m = 2)
        undone = self.store.rollback(self.repo, undo=True, force=True)
        self.assertEqual((self.repo / "mod.py").read_text(encoding="utf-8"), "m = 2\n")
        self.assertEqual(_git(self.repo, "rev-parse", "--short", "HEAD", env=self.env).stdout.strip(), c1["commit"])
        self.assertTrue(undone["rolled_back"])

        # Push HEAD -> amend on pushed HEAD MUST refuse
        remote = self.home / "pushed.git"
        _git(self.repo, "init", "--bare", "-q", str(remote), env=self.env)
        _git(self.repo, "remote", "add", "origin", str(remote), env=self.env)
        with mock.patch.dict(os.environ, {"BATON_TEST": "1"}):
            _git(self.repo, "push", "-q", "-u", "origin", "main", env=self.env)
        with self.assertRaises(ValueError) as pushed_ctx:
            self.store.amend(self.repo, tool="codex", summary="rewrite pushed")
        self.assertIn("already pushed", str(pushed_ctx.exception))

        # Hook drift check emits warning and blocks under strict_hooks=True
        drift_dir = self.repo / ".drifted-hooks"
        drift_dir.mkdir()
        (drift_dir / "pre-push").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        _git(self.repo, "config", "--local", "core.hooksPath", str(drift_dir), env=self.env)
        (self.repo / "mod.py").write_text("m = 3\n", encoding="utf-8")
        dry = self.store.commit(
            self.repo, tool="codex", commit_type="fix", summary="drift warn",
            why="test warning", stage_all=True, dry_run=True,
        )
        self.assertIn("hook_warning", dry)
        with self.assertRaises(ValueError) as drift_err:
            self.store.commit(
                self.repo, tool="codex", commit_type="fix", summary="strict block",
                why="test strict", stage_all=True, strict_hooks=True,
            )
        self.assertIn("drift", str(drift_err.exception))

    def test_amend_preserves_structured_tier2_provenance_and_explicit_compat(self) -> None:
        (self.repo / "parser.py").write_text("def parse():\n    return 1\n", encoding="utf-8")
        c1 = self.store.commit(
            self.repo, tool="codex", commit_type="feat", tier="full",
            summary="feat(parser): release structured provenance",
            problem="PROBLEM-AMEND-MARKER",
            cause="CAUSE-AMEND-MARKER",
            solution="SOLUTION-AMEND-MARKER",
            tradeoff="TRADEOFF-AMEND-MARKER",
            compat="COMPAT-AMEND-MARKER",
            release_notes=["发布说明标记"],
            verifications=["pytest amend -> passed"],
            stage_all=True,
        )
        self.assertTrue(c1["committed"], c1)
        note1 = self.store._read_baton_note(self.repo, "HEAD") or {}
        self.assertEqual(note1.get("problem"), "PROBLEM-AMEND-MARKER")
        self.assertEqual(note1.get("cause"), "CAUSE-AMEND-MARKER")
        self.assertEqual(note1.get("solution"), "SOLUTION-AMEND-MARKER")
        self.assertEqual(note1.get("tradeoff"), "TRADEOFF-AMEND-MARKER")
        self.assertEqual(note1.get("compat"), "COMPAT-AMEND-MARKER")

        # Amending only the summary must keep the original Tier 2 rationale
        # fields and explicit compatibility statement, not reject or collapse.
        amended = self.store.amend(
            self.repo, tool="codex",
            summary="feat(parser): release structured provenance amended",
        )
        self.assertTrue(amended["amended"], amended)
        body = _git(self.repo, "log", "-1", "--pretty=%B", env=self.env).stdout
        for marker in (
            "PROBLEM-AMEND-MARKER", "CAUSE-AMEND-MARKER",
            "SOLUTION-AMEND-MARKER", "TRADEOFF-AMEND-MARKER",
            "COMPAT-AMEND-MARKER",
        ):
            self.assertIn(marker, body)
        self.assertNotIn("兼容既有命令行、配置与数据格式。", body)
        self.assertNotIn("未提供", body)
        note2 = self.store._read_baton_note(self.repo, "HEAD") or {}
        self.assertEqual(note2.get("problem"), "PROBLEM-AMEND-MARKER")
        self.assertEqual(note2.get("compat"), "COMPAT-AMEND-MARKER")

    def test_amend_preserves_structured_root_causes_list(self) -> None:
        (self.repo / "roots.py").write_text("roots = 1\n", encoding="utf-8")
        c1 = self.store.commit(
            self.repo, tool="codex", commit_type="fix", tier="full",
            summary="fix(roots): structured root cause provenance",
            root_causes=[{
                "title": "RC-TITLE-MARKER",
                "symptom": "RC-SYMPTOM-MARKER",
                "cause": "RC-CAUSE-MARKER",
                "fixes": ["RC-FIX-MARKER"],
                "tradeoff": "RC-TRADEOFF-MARKER",
            }],
            compat="RC-COMPAT-MARKER",
            release_notes=["根因说明发布"],
            verifications=["pytest roots -> passed"],
            stage_all=True,
        )
        self.assertTrue(c1["committed"], c1)
        amended = self.store.amend(
            self.repo, tool="codex",
            summary="fix(roots): structured root cause provenance amended",
        )
        self.assertTrue(amended["amended"], amended)
        body = _git(self.repo, "log", "-1", "--pretty=%B", env=self.env).stdout
        for marker in (
            "RC-TITLE-MARKER", "RC-SYMPTOM-MARKER", "RC-CAUSE-MARKER",
            "RC-FIX-MARKER", "RC-TRADEOFF-MARKER", "RC-COMPAT-MARKER",
        ):
            self.assertIn(marker, body)
        self.assertNotIn("兼容既有命令行、配置与数据格式。", body)

    def test_amend_from_context_records_lease_ids_and_checkpoint_refs(self) -> None:
        self.store.start(
            self.repo, "codex", "CTX-AMEND-LEASE-MARKER", ["app.py"], session_id="s-ctx-amend",
        )
        (self.repo / "work.py").write_text("work = 1\n", encoding="utf-8")
        cp = self.store.checkpoint(self.repo, "codex", "CTX-AMEND-CHECKPOINT-MARKER")
        self.assertTrue(cp.get("committed"), cp)
        (self.repo / "work.py").unlink()

        amended = self.store.amend(self.repo, tool="codex", from_context=True)
        self.assertTrue(amended["amended"], amended)
        body = _git(self.repo, "log", "-1", "--pretty=%B", env=self.env).stdout
        self.assertIn("CTX-AMEND-LEASE-MARKER", body)
        note = self.store._read_baton_note(self.repo, "HEAD") or {}
        self.assertIn("s-ctx-amend", note.get("lease_ids", []))
        checkpoints = note.get("checkpoints", [])
        self.assertTrue(checkpoints, note)
        for ref in checkpoints:
            self.assertTrue(
                str(ref).startswith("refs/baton/checkpoints/"),
                f"expected a checkpoint ref, got {ref!r}",
            )
        # The referenced unique checkpoint ref must exist in the repo.
        for ref in checkpoints:
            resolved = _git(self.repo, "rev-parse", "--verify", str(ref), env=self.env)
            self.assertEqual(resolved.returncode, 0, resolved.stderr)

    def test_auto_ref_checkpoint_on_codex_and_antigravity_stop_and_compact_hooks(self):
        # 1) Codex pre_compact hook auto-creates a ref snapshot on dirty worktree
        (self.repo / "unsaved.py").write_text("draft = 1\n", encoding="utf-8")
        codex_env = dict(self.env, BATON_BIN=str(CLI), BATON_TOOL="codex")
        r_pc = subprocess.run(
            ["sh", str(ROOT / "hooks" / "codex" / "pre_compact.sh")],
            cwd=self.repo, env=codex_env,
            input=json.dumps({"cwd": str(self.repo), "session_id": "cx-compact"}),
            capture_output=True, text=True,
        )
        self.assertEqual(r_pc.returncode, 0, r_pc.stderr)
        self.assertIn("auto ref-checkpoint saved", r_pc.stdout)
        refs = _git(self.repo, "for-each-ref", "refs/baton/checkpoints", env=self.env).stdout
        self.assertIn("refs/baton/checkpoints/", refs)

        # 2) Antigravity --stop hook auto-creates ref snapshot on dirty worktree and records in last-anchor.json
        (self.repo / "agy_unsaved.py").write_text("agy = 2\n", encoding="utf-8")
        agy_env = dict(self.env, BATON_BIN=str(CLI))
        r_ag = subprocess.run(
            [sys.executable, str(AGY_HOOK), "--stop"],
            cwd=self.repo, env=agy_env,
            input=json.dumps({"workspaceFolders": [{"uri": str(self.repo)}], "conversationId": "agy-s1"}),
            capture_output=True, text=True,
        )
        self.assertEqual(r_ag.returncode, 0, r_ag.stderr)
        anchor = json.loads((self.repo / ".agent-baton" / "last-anchor.json").read_text(encoding="utf-8"))
        self.assertTrue(anchor.get("auto_checkpoint"))

        # 3) BATON_AUTO_CHECKPOINT=0 disables automatic snapshot creation
        (self.repo / "optout.py").write_text("no_snap = 3\n", encoding="utf-8")
        no_env = dict(self.env, BATON_BIN=str(CLI), BATON_AUTO_CHECKPOINT="0")
        before_cnt = len(_git(self.repo, "for-each-ref", "--format=%(refname)", "refs/baton/checkpoints", env=self.env).stdout.splitlines())
        subprocess.run(
            ["sh", str(ROOT / "hooks" / "codex" / "stop.sh")],
            cwd=self.repo, env=no_env,
            input=json.dumps({"cwd": str(self.repo), "session_id": "cx-stop"}),
            capture_output=True, text=True, check=True,
        )
        after_cnt = len(_git(self.repo, "for-each-ref", "--format=%(refname)", "refs/baton/checkpoints", env=self.env).stdout.splitlines())
        self.assertEqual(before_cnt, after_cnt)

    def test_mcp_commit_amend_trace_and_auto_checkpoint_tools(self):
        tools = bm.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, self.store)["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertTrue({"commit", "amend", "trace"}.issubset(names))

        (self.repo / "mcp_file.py").write_text("m = 10\n", encoding="utf-8")
        cp = bm.handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "checkpoint", "arguments": {
                "project": str(self.repo), "tool": "codex", "auto": True,
            }},
        }, self.store)
        self.assertFalse(cp["result"]["isError"])
        cp_data = json.loads(cp["result"]["content"][0]["text"])
        self.assertEqual(cp_data["mode"], "ref")

        cm = bm.handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "commit", "arguments": {
                "project": str(self.repo), "tool": "codex", "all": True,
                "commit_type": "fix", "summary": "mcp atomic commit",
                "why": "expose commit over MCP", "verifications": ["mcp test ok"],
            }},
        }, self.store)
        self.assertFalse(cm["result"]["isError"], cm)
        cm_data = json.loads(cm["result"]["content"][0]["text"])
        self.assertTrue(cm_data["committed"])

        tr = bm.handle_request({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "trace", "arguments": {"project": str(self.repo), "limit": 2}},
        }, self.store)
        self.assertFalse(tr["result"]["isError"])
        tr_data = json.loads(tr["result"]["content"][0]["text"])
        self.assertTrue(tr_data["commits"][0]["has_note"])

    def test_partial_commit_warns_missed_files_and_reanchors_checkpoint(self):
        (self.repo / "included.py").write_text("a = 1\n", encoding="utf-8")
        (self.repo / "forgotten_new.py").write_text("b = 2\n", encoding="utf-8")
        self.store.checkpoint(self.repo, "codex", "before partial commit")

        res = self.store.commit(
            self.repo, tool="codex", summary="partial commit",
            files=["included.py"], why="only commit included",
        )
        self.assertIn("forgotten_new.py", res.get("remaining_dirty_files", []))
        self.assertTrue(res.get("remaining_checkpoint_ref"))
        listed = self.store.list_checkpoints(self.repo)
        self.assertEqual(listed["active_ref_count"], 1)

        # CLI also warns missed uncommitted files on stderr in non-json mode
        (self.repo / "included.py").write_text("a = 2\n", encoding="utf-8")
        r_cli = self._run_cli(
            "commit", "--project", str(self.repo), "--tool", "codex",
            "--file", "included.py", "--summary", "second partial commit", "--why", "partial via cli",
            env=self.env,
        )
        self.assertEqual(r_cli.returncode, 0, r_cli.stdout + r_cli.stderr)
        self.assertIn("防漏提交提醒", r_cli.stderr)
        self.assertIn("forgotten_new.py", r_cli.stderr)

    def test_post_commit_hook_warns_on_untracked_files_without_failing_commit(self):
        self._run_cli("install", "--project", str(self.repo), env=self.env)
        (self.repo / "committed.py").write_text("c = 1\n", encoding="utf-8")
        (self.repo / "untracked.py").write_text("u = 2\n", encoding="utf-8")
        _git(self.repo, "add", "committed.py", env=self.env)
        non_test_env = dict(self.env, BATON_TEST="")
        non_test_env.pop("BATON_SKIP_PREPARE_MSG", None)
        res = _git(
            self.repo, "commit", "-m",
            "fix(core): commit only one file\n\n变更动机：验证提交后残留脏文件提醒。\n",
            env=non_test_env,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[Baton 防漏提交检查]", res.stderr)
        self.assertIn("untracked.py", res.stderr)

    def test_from_context_hints_include_open_issues_without_lease_or_checkpoint(self):
        self.store.start(self.repo, "codex", "record issue lease", [], session_id="s-issue")
        self.store.finish(
            self.repo, "codex", "record open issue", "s-issue",
            issues=[{"id": "BUG-42", "status": "open", "text": "修复登录超时"}],
        )
        ctx = self.store._collect_commit_context(self.repo)
        self.assertEqual(ctx["summary_hint"], "BUG-42: 修复登录超时")
        self.assertIn("未解决问题：BUG-42: 修复登录超时", ctx["why_hint"])

        (self.repo / "app.py").write_text("v = 2\n", encoding="utf-8")
        dry = self.store.commit(
            self.repo, tool="codex", commit_type="fix", from_context=True,
            stage_all=True, dry_run=True,
        )
        self.assertTrue(dry["dry_run"])
        self.assertIn("BUG-42", dry["subject"])
        self.assertIn("BUG-42", dry["message"])

        amend_dry = self.store.amend(
            self.repo, tool="codex", commit_type="fix", from_context=True,
            dry_run=True,
        )
        self.assertTrue(amend_dry["dry_run"])
        self.assertIn("BUG-42", amend_dry["subject"])
        self.assertIn("BUG-42", amend_dry["message"])

    def test_finish_push_why_only_is_compact_and_partial_full_fields_restore_staging(self):
        # F4 regression: --why alone must stay compact (no placeholder body),
        # and partial Tier 2 fields must fail closed before committing.
        with mock.patch.dict(os.environ):
            os.environ["BATON_TEST"] = ""
            os.environ.pop("GIT_EDITOR", None)
            os.environ.pop("BATON_SKIP_PREPARE_MSG", None)
            self.store.start(self.repo, "codex", "finish why lease", [], session_id="s-why")
            (self.repo / "why.py").write_text("why = 1\n", encoding="utf-8")
            event = self.store.finish(
                self.repo, "codex", "why only finish", "s-why",
                push=True, why="只提供变更动机。",
            )
            sync = event.get("git_sync") or {}
            self.assertTrue(sync.get("committed"), sync)
            self.assertEqual(sync.get("tier"), "compact", sync)
            body = _git(self.repo, "log", "-1", "--format=%B").stdout
            self.assertIn("变更动机：只提供变更动机。", body)
            self.assertNotIn("未提供", body)

            head_before = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
            self.store.start(self.repo, "codex", "finish partial lease", [], session_id="s-partial")
            (self.repo / "partial.py").write_text("p = 1\n", encoding="utf-8")
            _git(self.repo, "add", "partial.py", env=self.env)
            partial = self.store.finish(
                self.repo, "codex", "partial finish fields", "s-partial",
                push=True, why="动机", problem="只提供现象字段",
            )
            psync = partial.get("git_sync") or {}
            self.assertFalse(psync.get("committed"), psync)
            self.assertTrue(psync.get("push_error"), psync)
            self.assertEqual(_git(self.repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            staged = _git(self.repo, "diff", "--cached", "--name-only").stdout.splitlines()
            self.assertIn("partial.py", staged, psync)
            self.assertNotIn("partial.py", _git(self.repo, "log", "-1", "--name-only").stdout.splitlines())

    def test_pre_push_requires_allow_force_push_on_main_rewind_or_delete(self):
        remote = self.home / "main-guard.git"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        _git(self.repo, "remote", "add", "origin", str(remote), env=self.env)
        _git(self.repo, "push", "-q", "-u", "origin", "HEAD:main", env=self.env)
        old_sha = _git(self.repo, "rev-parse", "HEAD", env=self.env).stdout.strip()
        (self.repo / "f2.py").write_text("v2\n", encoding="utf-8")
        _git(self.repo, "add", "f2.py", env=self.env)
        _git(self.repo, "commit", "-qm", "second", env=self.env)
        new_sha = _git(self.repo, "rev-parse", "HEAD", env=self.env).stdout.strip()

        hook = str(ROOT / "hooks" / "pre-push")
        base_env = dict(self.env, GIT_DIR=str(self.repo / ".git"), BATON_TEST="", USER_APPROVED="1")
        base_env.pop("ALLOW_FORCE_PUSH", None)

        # USER_APPROVED=1 without ALLOW_FORCE_PUSH=1 on main rewind -> rejected
        r_rewind = subprocess.run(
            ["sh", hook], cwd=self.repo, env=base_env,
            input=f"refs/heads/main {old_sha} refs/heads/main {new_sha}\n",
            text=True, capture_output=True,
        )
        self.assertNotEqual(r_rewind.returncode, 0)
        self.assertIn("ALLOW_FORCE_PUSH=1", r_rewind.stderr)

        # Remote main deletion without ALLOW_FORCE_PUSH=1 -> rejected
        zero = "0" * 40
        r_del = subprocess.run(
            ["sh", hook], cwd=self.repo, env=base_env,
            input=f"(delete) {zero} refs/heads/main {new_sha}\n",
            text=True, capture_output=True,
        )
        self.assertNotEqual(r_del.returncode, 0)
        self.assertIn("ALLOW_FORCE_PUSH=1", r_del.stderr)

        # With ALLOW_FORCE_PUSH=1 on main rewind -> allowed
        r_allow = subprocess.run(
            ["sh", hook], cwd=self.repo, env=dict(base_env, ALLOW_FORCE_PUSH="1"),
            input=f"refs/heads/main {old_sha} refs/heads/main {new_sha}\n",
            text=True, capture_output=True,
        )
        self.assertEqual(r_allow.returncode, 0, r_allow.stdout + r_allow.stderr)

        # Non-protected feature branch rewind passes with USER_APPROVED=1 alone
        r_feat = subprocess.run(
            ["sh", hook], cwd=self.repo, env=base_env,
            input=f"refs/heads/feat/demo {old_sha} refs/heads/feat/demo {new_sha}\n",
            text=True, capture_output=True,
        )
        self.assertEqual(r_feat.returncode, 0, r_feat.stdout + r_feat.stderr)


    def test_amend_excludes_sensitive_path_present_in_head(self):
        # HEAD introduced a sensitive-named path (content does not match secret regexes).
        (self.repo / ".env").write_text("BATON_MODE=local\n", encoding="utf-8")
        (self.repo / "feature.py").write_text("flag = True\n", encoding="utf-8")
        _git(self.repo, "add", ".env", "feature.py", env=self.env)
        _git(self.repo, "commit", "--no-verify", "-qm", "feat: add feature and env", env=self.env)

        amended = self.store.amend(
            self.repo, tool="codex", summary="feat: add feature without env",
        )
        self.assertTrue(amended["amended"])
        self.assertEqual(amended["unstaged_sensitive"], [".env"])
        committed = _git(self.repo, "ls-tree", "-r", "--name-only", "HEAD", env=self.env).stdout.splitlines()
        self.assertIn("feature.py", committed)
        self.assertNotIn(".env", committed)
        # Worktree copy is preserved; only the index/commit is cleaned.
        self.assertTrue((self.repo / ".env").is_file())
        self.assertEqual((self.repo / ".env").read_text(encoding="utf-8"), "BATON_MODE=local\n")


if __name__ == "__main__":
    unittest.main()

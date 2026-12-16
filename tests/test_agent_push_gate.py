"""Agent-layer safety net tests: zero-popup reversible editing, pre-turn baseline, and pre-destructive backup.

Covers:
1. Multiline commit heredocs, apostrophes, protected config writes (Write/Edit), and ordinary pushes
   pass without blocking or spawning `osascript` popups.
2. Write/Edit tools automatically trigger an idempotent `pre-turn` ref snapshot when the repo is dirty.
3. Destructive workspace commands (`git reset --hard`, `git clean -fd`, `git checkout -- ...`,
   `git restore .`) create a `refs/baton/undo/*` safety backup before allowing execution (exit 0),
   while dry-run (`git clean -fdn`) and stage-only (`git restore --staged`) do NOT create undo backups.
4. Opt-in `BATON_AGENT_BLOCK_PUSH=1` or `{"block_push": true}` enforces strict push blocking
   without `osascript`.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

REPO = pathlib.Path(__file__).resolve().parents[1]
GATE = REPO / "hooks" / "agent_push_gate.py"

sys.path.insert(0, str(REPO / "hooks"))
import agent_push_gate as gate_mod  # noqa: E402


class AgentSafetyNetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-push-gate-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        self.ab_home = self.home / ".agent-baton"
        (self.home / ".config" / "baton").mkdir(parents=True)

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main", ".")
        (self.repo / "a.txt").write_text("x\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "init")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_env(self, extra_env: dict | None = None) -> dict:
        env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.ab_home),
            XDG_CONFIG_HOME=str(self.home / ".xdg"),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@t.t",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@t.t",
            BATON_TEST="",
        )
        env.pop("BATON_AGENT_BLOCK_PUSH", None)
        env.pop("BATON_BIN", None)
        env.pop("USER_APPROVED", None)
        env.pop("ALLOW_PUSH", None)
        if extra_env:
            env.update(extra_env)
        return env

    def _git(self, *args: str, cwd: pathlib.Path | None = None) -> subprocess.CompletedProcess:
        env = self._base_env({"BATON_TEST": "1"})
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )

    def _run_payload(self, payload_obj: dict, extra_env: dict | None = None, host: str = "claude") -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(GATE), "--host", host],
            input=json.dumps(payload_obj),
            text=True,
            capture_output=True,
            env=self._base_env(extra_env),
        )

    def _run(self, command: str, extra_env: dict | None = None) -> int:
        proc = self._run_payload(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.repo)},
            extra_env=extra_env,
        )
        return proc.returncode

    def test_prose_commit_heredocs_and_protected_configs_never_block_or_popup(self):
        # 1) 多行 commit message 含 git push / baton sync-git / 撇号 / 受保护路径名全部放行
        cmds = [
            "git commit -m \"$(cat <<'EOF'\nfix: don't block local commit\n\nRollback: git push origin main or baton sync-git\nTouched: .claude/settings.json and hooks/agent_push_gate.py\nEOF\n)\"",
            "baton commit --all --summary '更新 .codex/hooks.json 与 agent_push_gate.py'",
            "git push origin feat/demo",  # 默认不弹窗不拦截（交由 git pre-push）
            "git config alias.p '!git push'",
            "echo '{}' > ~/.codex/hooks.json",
            "cat hooks/agent_push_gate.py",
        ]
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 0, cmd)

        # 2) Write/Edit 修改 .claude/settings.json、.codex/hooks.json、agent_push_gate.py 等全部放行
        for tool in ("Write", "Edit", "write_to_file", "NotebookEdit"):
            for target in (
                str(self.home / ".claude/settings.json"),
                str(self.home / ".codex/hooks.json"),
                str(self.home / ".gemini/config/hooks.json"),
                str(self.home / ".config/baton/push-gate.json"),
                str(REPO / "hooks/agent_push_gate.py"),
            ):
                with self.subTest(tool=tool, target=target):
                    res = self._run_payload({
                        "tool_name": tool,
                        "tool_input": {"file_path": target, "notebook_path": target, "content": "{}"},
                        "cwd": str(self.repo),
                    })
                    self.assertEqual(res.returncode, 0, res.stderr)

    def test_write_tool_triggers_pre_turn_and_destructive_git_creates_undo_backup(self):
        # Review Focus #5: dry-run clean -fdn 与 restore --staged 不触发 undo；真实 reset --hard / clean -fd 自动留 undo
        (self.repo / "a.txt").write_text("dirty = 'keep-me'\n", encoding="utf-8")
        (self.repo / "untracked_keep.py").write_text("u = 1\n", encoding="utf-8")

        # Write tool 触发 pre-turn 快照
        res_w = self._run_payload({
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.repo / "a.txt")},
            "cwd": str(self.repo),
        })
        self.assertEqual(res_w.returncode, 0, res_w.stderr)
        refs_after_write = self._git("for-each-ref", "refs/baton/checkpoints").stdout
        self.assertIn("refs/baton/checkpoints/", refs_after_write)
        pre_turn_refs = self._git("for-each-ref", "refs/baton/pre-turn").stdout
        self.assertIn("refs/baton/pre-turn/", pre_turn_refs)

        # 只读/暂存区操作与注释文本不写 undo
        for safe_cmd in (
            "git clean -fdn",
            "git clean --dry-run -fx",
            "git restore --staged a.txt",
            "git restore -S a.txt",
            "git commit -m \"$(cat <<'EOF'\nnote: mention git reset --hard and git clean -fd\nEOF\n)\"",
        ):
            with self.subTest(safe_cmd=safe_cmd):
                self.assertEqual(self._run(safe_cmd), 0)
        self.assertEqual(self._git("for-each-ref", "refs/baton/undo").stdout.strip(), "")

        # 毁灭命令自动写 undo 备份并放行 (exit 0)
        for destr_cmd in (
            "git reset --hard HEAD && git clean -fd",
            "git reset --merge HEAD",
            "git checkout -- a.txt",
            "git checkout -f",
            "git restore a.txt",
            "git restore -SW a.txt",
            'sh -c "git clean -fd"',
        ):
            with self.subTest(destr_cmd=destr_cmd):
                # Delete undo refs first so each case verifies fresh backup creation
                for uref in self._git("for-each-ref", "--format=%(refname)", "refs/baton/undo").stdout.splitlines():
                    if uref.strip():
                        self._git("update-ref", "-d", uref.strip())
                self.assertEqual(self._run(destr_cmd), 0)
                undo_refs = self._git("for-each-ref", "refs/baton/undo").stdout.strip()
                self.assertIn("refs/baton/undo/", undo_refs, f"missing undo backup for: {destr_cmd}")

    def test_opt_in_strict_push_block_without_osascript(self):
        # 1) BATON_AGENT_BLOCK_PUSH=1 拦真实推送，放行本地与 --no-push
        for push_cmd in (
            "git push origin main",
            "ls && git push",
            'sh -c "git push origin main"',
            "baton finish --tool claude --session s1 --summary ok --push",
            "baton sync-git . --tool claude --summary 'feat: x'",
            "gh repo sync",
            "git send-pack origin main",
        ):
            with self.subTest(push_cmd=push_cmd):
                proc = self._run_payload(
                    {"tool_name": "Bash", "tool_input": {"command": push_cmd}, "cwd": str(self.repo)},
                    extra_env={"BATON_AGENT_BLOCK_PUSH": "1"},
                )
                self.assertEqual(proc.returncode, 2, f"not blocked: {push_cmd}")
                self.assertNotIn("osascript", proc.stderr)

        for local_cmd in (
            "git status",
            'git commit -m "fix git push message"',
            "baton sync-git . --no-push",
            "baton sync-git --all",
        ):
            with self.subTest(local_cmd=local_cmd):
                self.assertEqual(self._run(local_cmd, extra_env={"BATON_AGENT_BLOCK_PUSH": "1"}), 0)

        # 2) ~/.config/baton/push-gate.json {"block_push": true} 同样生效
        (self.home / ".config" / "baton" / "push-gate.json").write_text('{"block_push": true}\n', encoding="utf-8")
        self.assertEqual(self._run("git push origin main"), 2)

        # 3) Python API 签名兼容与 list-typed command 校验
        self.assertEqual(gate_mod.extract_command({"tool_input": {"command": "git status"}}), "git status")
        self.assertTrue(gate_mod.is_push_like("git push origin main"))
        self.assertFalse(gate_mod.is_push_like('git commit -m "fix git push"'))
        ok_status, _ = gate_mod.check_payload({"tool_name": "Bash", "tool_input": {"command": ["git", "status"]}, "cwd": str(self.repo)})
        self.assertTrue(ok_status)
        with unittest.mock.patch.dict(os.environ, {"BATON_AGENT_BLOCK_PUSH": "1"}):
            ok_push, _ = gate_mod.check_payload({"tool_name": "Bash", "tool_input": {"command": ["git", "push"]}, "cwd": str(self.repo)})
            self.assertFalse(ok_push)
            ok_bad, _ = gate_mod.check_payload({"tool_name": "Bash", "tool_input": {"command": 42}, "cwd": str(self.repo)})
            self.assertFalse(ok_bad)

    def test_multi_write_turn_locks_pre_turn_baseline_for_clean_and_dirty_starts(self):
        sys.path.insert(0, str(REPO / "lib"))
        from baton_core import Store
        store = Store(self.ab_home)
        store.register_project(self.repo)

        # 1) Clean repo -> Write #1 -> edit a.txt -> Write #2 -> create b.txt -> rollback --pre-turn restores clean HEAD!
        self.assertEqual(self._run_payload({
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.repo / "a.txt")},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "a.txt").write_text("turn_edit_1\n", encoding="utf-8")
        self.assertEqual(self._run_payload({
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.repo / "b.txt")},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "b.txt").write_text("turn_edit_2\n", encoding="utf-8")

        rb_clean = store.rollback(self.repo, pre_turn=True)
        self.assertTrue(rb_clean["rolled_back"])
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "x\n")
        self.assertFalse((self.repo / "b.txt").exists())

        # 2) Dirty repo -> Write #1 -> edit a.txt -> Write #2 -> create b.txt -> rollback --pre-turn restores user_dirty!
        (self.repo / "a.txt").write_text("user_dirty\n", encoding="utf-8")
        self.assertEqual(self._run_payload({
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.repo / "a.txt")},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "a.txt").write_text("mid_turn_1\n", encoding="utf-8")
        self.assertEqual(self._run_payload({
            "tool_name": "Edit",
            "tool_input": {"file_path": str(self.repo / "b.txt")},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "b.txt").write_text("mid_turn_2\n", encoding="utf-8")

        rb_dirty = store.rollback(self.repo, pre_turn=True)
        self.assertTrue(rb_dirty["rolled_back"])
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "user_dirty\n")
        self.assertFalse((self.repo / "b.txt").exists())

        # 3) Turn 1 ends (post-turn) -> Turn 2 multi-write locks Turn 2 baseline (without overwriting on Write #2)
        store.checkpoint(self.repo, "claude", "turn 1 post", auto=True, phase="post-turn")
        self.assertEqual(self._run_payload({
            "tool": "write_file",
            "parameters": {"path": "sub/y.py"},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "a.txt").write_text("turn2_edit\n", encoding="utf-8")
        self.assertEqual(self._run_payload({
            "tool": "replace",
            "parameters": {"path": "a.txt"},
            "cwd": str(self.repo),
        }).returncode, 0)
        (self.repo / "c.txt").write_text("turn2_edit_2\n", encoding="utf-8")
        rb_turn2 = store.rollback(self.repo, pre_turn=True)
        self.assertTrue(rb_turn2["rolled_back"])
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "user_dirty\n")
        self.assertFalse((self.repo / "c.txt").exists())

    def test_shell_parser_catches_piped_heredoc_and_bash_c_double_dash(self):
        self.assertTrue(gate_mod.is_destructive_git_command("cat <<'EOF' | sh\ngit reset --hard\nEOF"))
        self.assertTrue(gate_mod.is_push_like("cat <<'EOF' | sh\ngit push origin main\nEOF"))
        self.assertTrue(gate_mod.is_destructive_git_command("env -i sh <<'EOF'\ngit reset --hard\nEOF"))
        self.assertTrue(gate_mod.is_destructive_git_command('bash -c -- "git reset --hard"'))
        self.assertFalse(gate_mod.is_destructive_git_command("git commit -m \"$(cat <<'EOF'\nnote: git reset --hard\nEOF\n)\""))


if __name__ == "__main__":
    unittest.main()

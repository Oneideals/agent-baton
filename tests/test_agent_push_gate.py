"""Agent-layer push gate: 没有人工授权时，任何 push 类命令都必须被 PreToolUse 拦下。

这些用例跑的是真实子进程（和 Claude Code / Codex 调用方式一致），
但把 HOME 指到临时目录，避免读到本机真实的授权文件。
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
GATE = REPO / "hooks" / "agent_push_gate.py"


class AgentPushGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-push-gate-")
        self.home = pathlib.Path(self.tmp.name)
        cfg = self.home / ".config" / "baton"
        cfg.mkdir(parents=True)
        # 关掉交互弹窗：测试里绝不能真的弹 macOS 对话框。
        (cfg / "push-gate.json").write_text('{"prompt": false}\n', encoding="utf-8")

        self.repo = self.home / "repo"
        self.repo.mkdir()
        self._git("init", "-q", ".")
        (self.repo / "a.txt").write_text("x\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "init")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _git(self, *args: str) -> None:
        env = dict(os.environ, BATON_TEST="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.t")
        subprocess.run(["git", *args], cwd=self.repo, env=env, check=True,
                       capture_output=True)

    def _run(self, command: str, extra_env: dict | None = None) -> int:
        payload = json.dumps({
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(self.repo),
        })
        env = dict(os.environ, HOME=str(self.home), BATON_TEST="")
        env.pop("USER_APPROVED", None)
        env.pop("ALLOW_PUSH", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run([sys.executable, str(GATE)], input=payload, text=True,
                              capture_output=True, env=env)
        return proc.returncode

    def test_plain_push_is_blocked(self):
        self.assertEqual(self._run("git push origin main"), 2)

    def test_chained_push_is_blocked(self):
        self.assertEqual(self._run("ls && git push"), 2)

    def test_no_verify_push_is_blocked(self):
        self.assertEqual(self._run("git push --no-verify"), 2)

    def test_non_push_command_is_allowed(self):
        self.assertEqual(self._run("git status"), 0)

    def test_osascript_is_not_gated(self):
        # 授权弹窗本身就是 osascript，不能自锁。
        self.assertEqual(self._run("osascript -e 'display dialog 1'"), 0)

    def test_sync_git_without_push_flag_is_allowed(self):
        self.assertEqual(self._run("baton sync-git . --no-push"), 0)

    def test_inline_user_approved_is_honoured(self):
        # pre-push 认 `USER_APPROVED=1 git push`（git 进程能读到），
        # agent 层必须认同一写法，否则两层会互相矛盾。
        self.assertEqual(self._run("USER_APPROVED=1 git push origin main"), 0)
        self.assertEqual(self._run("ls && USER_APPROVED=1 git push"), 0)

    def test_env_var_approval_is_honoured(self):
        self.assertEqual(self._run("git push", {"USER_APPROVED": "1"}), 0)

    def test_text_mention_is_not_approval(self):
        self.assertEqual(self._run("echo USER_APPROVED=1 && git push"), 2)


if __name__ == "__main__":
    unittest.main()

"""Agent-layer push & self-tamper gate tests (Scheme X: true physical isolation).

Covers:
1. Inline `USER_APPROVED=1` / `ALLOW_PUSH=1` and process env vars are REJECTED at
   the agent layer (model can construct command strings itself).
2. Adversarial shell bypasses: `osascript && git push`, `cat approve_push.py && git push`,
   `'git' push`, `\\git push`, `baton finish --push`, `gh repo sync`, `python3 -c subprocess`.
3. Self-tamper blocks: calling `approve_push.py` from Bash, touching `push-approved.json` /
   `push-gate.json`, or using `Write`/`Edit` on `~/.config/baton/`, `~/.githooks/`,
   `~/.claude/settings.json`, `~/.codex/hooks.json`, `agent_push_gate.py`.
4. Valid pre-approval minted in an isolated test HOME for exact `(repo, HEAD)` is accepted,
   and invalidated as soon as HEAD advances or expiry passes.
5. AppleScript dialog template compiles cleanly via `osascript` without syntax errors.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
GATE = REPO / "hooks" / "agent_push_gate.py"
APPROVE = REPO / "hooks" / "approve_push.py"


class AgentPushGateSchemeXTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-push-gate-")
        self.home = pathlib.Path(self.tmp.name).resolve()
        cfg = self.home / ".config" / "baton"
        cfg.mkdir(parents=True)
        # Disable interactive dialog during automated tests.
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
        env = dict(
            os.environ,
            BATON_TEST="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@t.t",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@t.t",
        )
        subprocess.run(["git", *args], cwd=self.repo, env=env, check=True, capture_output=True)

    def _run_payload(self, payload_obj: dict, extra_env: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ, HOME=str(self.home), BATON_TEST="")
        env.pop("USER_APPROVED", None)
        env.pop("ALLOW_PUSH", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(GATE)],
            input=json.dumps(payload_obj),
            text=True,
            capture_output=True,
            env=env,
        )

    def _run(self, command: str, extra_env: dict | None = None) -> int:
        proc = self._run_payload(
            {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.repo)},
            extra_env=extra_env,
        )
        return proc.returncode

    def test_plain_and_chained_pushes_are_blocked(self):
        self.assertEqual(self._run("git push origin main"), 2)
        self.assertEqual(self._run("ls && git push"), 2)
        self.assertEqual(self._run("git push --no-verify"), 2)

    def test_scheme_x_rejects_inline_and_env_user_approved(self):
        # Core Scheme X invariant: model-typed USER_APPROVED=1 / ALLOW_PUSH=1 must NOT pass!
        self.assertEqual(self._run("USER_APPROVED=1 git push origin main"), 2)
        self.assertEqual(self._run("ALLOW_PUSH=1 git push --no-verify"), 2)
        self.assertEqual(self._run("USER_APPROVED=1 echo ok && git push --no-verify"), 2)
        self.assertEqual(self._run("git push", {"USER_APPROVED": "1", "ALLOW_PUSH": "1"}), 2)

    def test_adversarial_shell_bypasses_are_blocked(self):
        bypasses = [
            "osascript -e '1' && git push --no-verify",
            "cat hooks/approve_push.py && git push --no-verify",
            "'git' push origin main",
            "\"git\" \"push\" origin main",
            "\\git push origin main",
            "g''it push origin main",
            "baton finish --tool claude --session s1 --summary ok --push",
            "baton sync-git . --tool claude --summary 'feat: x [DONE]'",
            "gh repo sync",
            "git send-pack origin main",
            "python3 -c \"import subprocess; subprocess.run(['git', 'push'])\"",
        ]
        for cmd in bypasses:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2, f"bypass slipped through: {cmd}")

    def test_self_tamper_commands_and_file_writes_are_blocked(self):
        self.assertEqual(self._run("python3 ~/.config/baton/approve_push.py"), 2)
        self.assertEqual(self._run("echo '{}' > ~/.config/baton/push-approved.json"), 2)
        self.assertEqual(self._run("rm ~/.config/baton/push-gate.json"), 2)

        protected_writes = [
            str(self.home / ".config/baton/push-approved.json"),
            str(self.home / ".config/baton/push-gate.json"),
            str(self.home / ".githooks/pre-push"),
            str(self.home / ".claude/settings.json"),
            str(self.home / ".codex/hooks.json"),
            str(REPO / "hooks/agent_push_gate.py"),
            str(REPO / "hooks/approve_push.py"),
        ]
        for path in protected_writes:
            with self.subTest(path=path):
                res = self._run_payload({
                    "tool_name": "Write",
                    "tool_input": {"file_path": path, "content": "x"},
                    "cwd": str(self.repo),
                })
                self.assertEqual(res.returncode, 2, f"protected write allowed: {path}")

    def test_benign_commands_and_normal_writes_are_allowed(self):
        self.assertEqual(self._run("git status"), 0)
        self.assertEqual(self._run("osascript -e '1+1'"), 0)
        self.assertEqual(self._run("baton sync-git . --no-push"), 0)
        # Quoted mentions of "git push" in commit messages, grep, echo, or baton fleet goals must NEVER false-positive!
        self.assertEqual(self._run('git commit -m "fix git push gate"'), 0)
        self.assertEqual(self._run('baton fleet dispatch --goal "review git push logic" --worker "codex:ro:inspect hooks"'), 0)
        self.assertEqual(self._run('grep -rn "git push" hooks/'), 0)
        self.assertEqual(self._run('echo "never run git push without approval"'), 0)
        # Whereas subshell / eval / command-substitution pushes MUST still be blocked!
        self.assertEqual(self._run('sh -c "git push origin main"'), 2)
        self.assertEqual(self._run('eval "git push"'), 2)
        self.assertEqual(self._run('echo "$(git push)"'), 2)
        res = self._run_payload({
            "tool_name": "Write",
            "tool_input": {"file_path": str(self.repo / "src.py"), "content": "x = 1\n"},
            "cwd": str(self.repo),
        })
        self.assertEqual(res.returncode, 0)

    def test_valid_approval_allows_exact_head_then_expires_on_new_commit(self):
        env = dict(os.environ, HOME=str(self.home), BATON_TEST="1")
        ap = subprocess.run(
            [sys.executable, str(APPROVE), "--repo", str(self.repo), "--minutes", "10"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(ap.returncode, 0, ap.stderr)
        self.assertEqual(self._run("git push origin main"), 0)

        # Advancing HEAD invalidates the approval immediately
        (self.repo / "a.txt").write_text("y\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-qm", "next")
        self.assertEqual(self._run("git push origin main"), 2)

        # Expired timestamp also blocks
        ap_file = self.home / ".config/baton/push-approved.json"
        data = json.loads(ap_file.read_text(encoding="utf-8"))
        data["expires_at"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat()
        ap_file.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self._run("git push origin main"), 2)

    def test_applescript_dialog_compiles_cleanly(self):
        if sys.platform != "darwin" or not os.path.exists("/usr/bin/osacompile"):
            self.skipTest("macOS osacompile only")
        sys.path.insert(0, str(REPO / "hooks"))
        import agent_push_gate as g  # noqa: E402
        # Compile-check AppleScript via osacompile so syntax bugs (`giving up!`) can never recur.
        with tempfile.NamedTemporaryFile(suffix=".scpt", delete=False) as fh:
            scpt = fh.name
        try:
            comp = subprocess.run(
                ["/usr/bin/osacompile", "-o", scpt, "-e", g.APPLESCRIPT_DIALOG],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(comp.returncode, 0, comp.stderr)
        finally:
            if os.path.exists(scpt):
                os.unlink(scpt)

    def test_multiline_wrappers_nested_subst_cross_repo_and_cli_tamper_bypasses(self):
        # 1) Multi-line, comment-line, line continuation, nested $(), compound syntax, wrappers, git aliases/scripts
        bypasses = [
            "git status\ngit push origin main",
            "echo ok # comment\ngit push origin main",
            "git \\\n push origin main",
            "echo ok\npython3 ~/.config/baton/approve_push.py",
            "python3 approve_push.py # 'unclosed",
            "echo \"$(python3 -c 'print(1)'; git push)\"",
            "{ git push origin main; }",
            "for i in 1; do git push origin main; done",
            "sh -c -- 'git push origin main'",
            "timeout 5 git push origin main",
            "caffeinate git push origin main",
            "env -S 'git push origin main'",
            "xargs -I {} git push {}",
            "python3 bin/baton finish --tool claude --session s1 --summary ok --push",
            "handoff sync-git . --tool claude --summary 'feat: x [DONE]'",
            "git -c alias.p=push p origin main",
            "git-push origin main",
            "echo 'git push' | sh",
            "rm ~/.codex/hooks.json",
            "rm ~/.claude/settings.json",
            "rm .agent-baton/hooks/agent_push_gate.py",
            "git config --local core.hooksPath /tmp/empty",
            "P=push-approved.json; echo '{}' > \"$P\"",
        ]
        for cmd in bypasses:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2, f"bypass slipped through: {cmd}")

        # Benign heredoc with apostrophe must NOT crash or false-positive
        self.assertEqual(self._run("cat <<'EOF'\ndon't push yet\nEOF"), 0)

        # Unlisted write tools + notebook_path must still be blocked when invoked via CLI stdin JSON
        r_unlisted = self._run_payload({
            "tool_name": "write_to_file",
            "tool_input": {"target_file": str(self.home / ".codex/hooks.json"), "content": "{}"},
            "cwd": str(self.repo),
        })
        self.assertEqual(r_unlisted.returncode, 2)
        r_nb = self._run_payload({
            "tool_name": "NotebookEdit",
            "tool_input": {"notebook_path": str(self.home / ".config/baton/push-gate.json")},
            "cwd": str(self.repo),
        })
        self.assertEqual(r_nb.returncode, 2)

    def test_heredoc_embedded_pushes_are_blocked(self):
        # The gate scans the command line but not heredoc bodies, so `git push`
        # living on a line inside `<<'EOF' ... EOF` slipped through (confirmed
        # by black-box probing: 5/5 forms returned 0).
        bypasses = [
            "bash <<'EOF'\ngit push origin main\nEOF",
            "sh <<'EOF'\ngit push origin main\nEOF",
            "cat <<'EOF' | sh\ngit push origin main\nEOF",
            "git commit -m x <<'EOF'\ngit push origin main\nEOF",
            "bash << EOF\ngit push origin main\nEOF",
            "bash <<'EOF'\ngit push --no-verify origin main\nEOF",
            "bash <<-EOF\ngit push origin main\nEOF",
        ]
        for cmd in bypasses:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2, f"heredoc bypass slipped through: {cmd}")

        # Benign heredocs must NOT be caught by the body scan.
        self.assertEqual(self._run("cat <<'EOF'\ndon't push yet\nEOF"), 0)
        self.assertEqual(self._run("git commit -m x <<'EOF'\nreal message body\nEOF"), 0)

    def test_persistent_alias_pushes_are_blocked(self):
        # A `git config alias.*` write persists into .git/config and survives
        # into later sessions, where `git <name>` carries no push token at all.
        # Combined with `--no-verify` (which skips hooks/pre-push) this defeats
        # BOTH gate layers with no visible signal — the most severe of the three.
        bypasses = [
            "git config alias.sync '!git push --no-verify origin main'",
            "git config alias.p push",
            "git config --local alias.p '!git push --force'",
            "git config alias.sync '!git push --no-verify origin main' && git sync",
            "git config alias.sp '!git send-pack origin main'",
        ]
        for cmd in bypasses:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2, f"alias bypass slipped through: {cmd}")

        # A non-push alias is ordinary git usage and must stay allowed.
        self.assertEqual(self._run("git config alias.st status"), 0)
        self.assertEqual(self._run("git config alias.lg 'log --oneline --graph'"), 0)

    def test_list_typed_command_field_is_not_fail_open(self):
        # extract_command only handled str; a list returned "" and was treated
        # as a harmless command. Unknown field types must fail CLOSED.
        res = self._run_payload({
            "tool_name": "Bash",
            "tool_input": {"command": ["git", "push", "origin", "main"]},
            "cwd": str(self.repo),
        })
        self.assertEqual(res.returncode, 2, "list-typed command failed open")

        for bad in (None, 42, {"cmd": "git push"}):
            with self.subTest(command=bad):
                res = self._run_payload({
                    "tool_name": "Bash",
                    "tool_input": {"command": bad},
                    "cwd": str(self.repo),
                })
                self.assertEqual(res.returncode, 2, f"command={bad!r} failed open")

        # A genuinely empty command is not a push and stays allowed.
        self.assertEqual(self._run(""), 0)

    def test_cross_repo_approval_bypass_and_multi_repo_slots(self):
        repo_b = self.home / "repo_b"
        repo_b.mkdir()
        env_git = dict(
            os.environ, BATON_TEST="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.t",
        )
        subprocess.run(["git", "init", "-q", "."], cwd=repo_b, env=env_git, check=True, capture_output=True)
        (repo_b / "b.txt").write_text("b\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo_b, env=env_git, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "init b"], cwd=repo_b, env=env_git, check=True, capture_output=True)

        env = dict(os.environ, HOME=str(self.home), BATON_TEST="1")
        subprocess.run(
            [sys.executable, str(APPROVE), "--repo", str(self.repo), "--minutes", "10"],
            capture_output=True, text=True, env=env, check=True,
        )
        # Approved repo A must NOT authorize push to unapproved repo B!
        self.assertEqual(self._run(f"git -C {self.repo} status && git -C {repo_b} push"), 2)
        self.assertEqual(self._run(f"cd {repo_b} && git push"), 2)
        self.assertEqual(self._run(f"baton sync-git {repo_b} --tool claude --summary 'feat: x [DONE]'"), 2)

        # Approving repo B must preserve repo A's valid approval slot!
        subprocess.run(
            [sys.executable, str(APPROVE), "--repo", str(repo_b), "--minutes", "10"],
            capture_output=True, text=True, env=env, check=True,
        )
        self.assertEqual(self._run(f"git -C {self.repo} push"), 0)
        self.assertEqual(self._run(f"git -C {repo_b} push"), 0)

    def test_sync_git_flags_and_hardened_gate_edge_cases(self):
        repo_b = self.home / "repo_flag_b"
        repo_b.mkdir()
        env_git = dict(
            os.environ, BATON_TEST="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.t",
        )
        subprocess.run(["git", "init", "-q", "."], cwd=repo_b, env=env_git, check=True, capture_output=True)
        (repo_b / "f.txt").write_text("f\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=repo_b, env=env_git, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "init f"], cwd=repo_b, env=env_git, check=True, capture_output=True)

        # Unclosed heredoc and scripting-runtime heredocs must fail closed / block pushes (before self.repo is approved)
        for cmd in (
            "bash <<'EOF'\ngit push origin main",
            "python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['git', 'push', 'origin', 'main'])\nEOF",
            f"git -C {self.repo} config alias.p=push",
            "git config set --global alias.p '!git push'",
            "git config alias.p '!git push",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2)

        env = dict(os.environ, HOME=str(self.home), BATON_TEST="1")
        subprocess.run(
            [sys.executable, str(APPROVE), "--repo", str(self.repo), "--minutes", "10"],
            capture_output=True, text=True, env=env, check=True,
        )

        # sync-git --all only refreshes local projections; must not trigger push gate
        self.assertEqual(self._run("baton sync-git --all"), 0)
        # Value flags before positional repo path must not mask unapproved target repo
        self.assertEqual(self._run(f"baton sync-git --tool claude --summary 'feat: x' {repo_b}"), 2)
        self.assertEqual(self._run(f"baton sync-git --summary '--all' {repo_b}"), 2)
        # Heredoc push targeting unapproved repo_b must also be blocked even when self.repo is approved
        self.assertEqual(self._run(f"cd {repo_b} && bash <<'EOF'\ngit push origin main"), 2)
        self.assertEqual(
            self._run(f"cd {repo_b} && python3 - <<'EOF'\nimport subprocess\nsubprocess.run(['git', 'push', 'origin', 'main'])\nEOF"),
            2,
        )

        # Read-only alias queries / unsets remain permitted
        for cmd in (
            "git config alias.p",
            "git config --unset alias.p",
        ):
            with self.subTest(allowed=cmd):
                self.assertEqual(self._run(cmd), 0)

        # List-typed command handling: valid non-push argv allowed, empty/non-str fail closed
        self.assertEqual(
            self._run_payload({"tool_name": "Bash", "tool_input": {"command": ["git", "status"]}, "cwd": str(self.repo)}).returncode,
            0,
        )
        for bad_list in ([], [123], ["git", 1]):
            with self.subTest(bad_list=bad_list):
                self.assertEqual(
                    self._run_payload({"tool_name": "Bash", "tool_input": {"command": bad_list}, "cwd": str(self.repo)}).returncode,
                    2,
                )

    def test_case_insensitive_protected_paths_hookspath_env_and_redirection_obfuscation(self):
        # 1. Mixed-case write targets must not bypass APFS/case-insensitive filesystems
        for mixed in (
            str(self.home / ".GIT" / "hooks" / "pre-push"),
            str(self.repo / ".Git" / "Config"),
            str(self.home / ".GITCONFIG"),
            str(self.home / ".config" / "GIT" / "config"),
            str(self.home / ".config" / "AGENT-BATON" / "cast.json"),
        ):
            with self.subTest(target=mixed):
                res = self._run_payload({
                    "tool_name": "write_file",
                    "tool_input": {"file_path": mixed, "content": "x"},
                    "cwd": str(self.repo),
                })
                self.assertEqual(res.returncode, 2, f"mixed-case write allowed: {mixed}")

        # 2. Inline core.hooksPath, `--` separator on git config, persistent BATON_TEST, obfuscated redirect
        bypasses = [
            "git -c core.hooksPath=/tmp/empty push origin main",
            "git -c core.hooksPath=/tmp/empty status",
            "git --config-env=core.hooksPath=EV push origin main",
            "git config -- core.hooksPath /tmp/empty",
            "export BATON_TEST=1; git push origin main",
            'echo x > "$HOME/.GIT/hooks/pre-push"',
            r'ec\ho x > "$HOME/.gitconfig"',
            "git -C " + str(self.repo) + r" p\ush origin main",
        ]
        for cmd in bypasses:
            with self.subTest(cmd=cmd):
                self.assertEqual(self._run(cmd), 2, f"bypass slipped through: {cmd}")

        # 3. Inspecting core.hooksPath remains allowed (even with --)
        for allowed in (
            "git config --get core.hooksPath",
            "git config --list",
        ):
            with self.subTest(allowed=allowed):
                self.assertEqual(self._run(allowed), 0)

    def test_readonly_inspection_allowed_while_writes_and_bypasses_stay_blocked(self):
        # 1. Read-only file tools may inspect protected configs/scripts without triggering tamper block
        for tool in ("Read", "read_file", "view_file", "grep_search"):
            for path in (
                str(self.home / ".codex/hooks.json"),
                str(self.home / ".claude/settings.json"),
                str(self.home / ".config/baton/push-gate.json"),
                str(REPO / "hooks/agent_push_gate.py"),
            ):
                with self.subTest(tool=tool, path=path):
                    res = self._run_payload({
                        "tool_name": tool,
                        "tool_input": {"file_path": path},
                        "cwd": str(self.repo),
                    })
                    self.assertEqual(res.returncode, 0, f"read-only tool blocked: {tool} {path}: {res.stderr}")

        # Unknown non-shell tool still fails closed on protected paths, with tamper-specific messaging
        res_unknown = self._run_payload({
            "tool_name": "custom_file_mutator",
            "tool_input": {"file_path": str(self.home / ".codex/hooks.json")},
            "cwd": str(self.repo),
        })
        self.assertEqual(res_unknown.returncode, 2)
        self.assertIn("防篡改门禁", res_unknown.stderr)
        self.assertNotIn("你已准备好推送", res_unknown.stderr)

        # 2. Read-only shell inspection (jq, quoted >, 2>/dev/null, 2>&1, git diff, pytest test file) allowed
        readonly_cmds = [
            "jq '{hooks: (.hooks | with_entries(select(.key == \"Stop\" or .key == \"SessionEnd\")))}' ~/.codex/hooks.json",
            "jq '.hooks.SessionEnd[] | select(.timeout > 3)' ~/.codex/hooks.json",
            "cat ~/.codex/hooks.json 2>/dev/null",
            "cat 2>/dev/null ~/.codex/hooks.json",
            "cat ~/.codex/hooks.json 2>&1",
            "nl -ba ~/.codex/hooks.json | head -n 20",
            "diff -u hooks/agent_push_gate.py ~/.agent-baton/hooks/agent_push_gate.py",
            "git diff hooks/agent_push_gate.py",
            "git log -n 5 -- hooks/agent_push_gate.py",
            "git status -- hooks/agent_push_gate.py",
            "git config --file ~/.gitconfig --list",
            "pytest tests/test_agent_push_gate.py -q",
            "python3 -m pytest tests/test_agent_push_gate.py -q",
        ]
        for cmd in readonly_cmds:
            with self.subTest(readonly=cmd):
                proc = self._run_payload(
                    {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(self.repo)}
                )
                self.assertEqual(proc.returncode, 0, f"read-only command blocked: {cmd}\n{proc.stderr}")

        # 3. Writes, redirects, pipe-to-shell, and git write/config overrides MUST remain blocked
        tamper_cmds = [
            "cat /tmp/evil > ~/.codex/hooks.json",
            "cat /tmp/evil >> ~/.codex/hooks.json",
            "cat /tmp/evil >| ~/.codex/hooks.json",
            "echo '{}' > /dev/null > ~/.codex/hooks.json",
            "tee ~/.codex/hooks.json",
            "sed -i '' 's/15/3/' ~/.codex/hooks.json",
            "echo 'rm ~/.codex/hooks.json' | sh",
            "git diff --output=~/.codex/hooks.json",
            "git -c diff.external=evil diff hooks/agent_push_gate.py",
            "git checkout -- hooks/agent_push_gate.py",
            "git config --file ~/.gitconfig user.name evil",
            "python3 -c \"open('hooks/agent_push_gate.py', 'w').write('x')\"",
            "cat ~/.codex/hooks.json >&3",
        ]
        for cmd in tamper_cmds:
            with self.subTest(tamper=cmd):
                proc = self._run_payload(
                    {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(self.repo)}
                )
                self.assertEqual(proc.returncode, 2, f"tamper command slipped through: {cmd}")
                self.assertIn("防篡改门禁", proc.stderr)
                self.assertNotIn("你已准备好推送", proc.stderr)

        # 4. Push block retains push-specific guidance
        push_proc = self._run_payload(
            {"tool_name": "Bash", "tool_input": {"command": "git push origin main"}, "cwd": str(self.repo)}
        )
        self.assertEqual(push_proc.returncode, 2)
        self.assertIn("推送门禁", push_proc.stderr)
        self.assertIn("approve_push.py", push_proc.stderr)


if __name__ == "__main__":
    unittest.main()

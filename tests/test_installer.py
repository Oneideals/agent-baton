import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
BATON = ROOT / "bin" / "baton"
HOME_DIR = ROOT / "hooks" / "codex"


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-installer-test-")
        self.home = pathlib.Path(self.tmp.name)
        self.repo = self.home / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            AGENT_BATON_HOME=str(self.home / ".agent-baton"),
            BATON_TEST="1",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run(
            [str(BATON), *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True,
        )

    def test_install_user_creates_cli_symlink_and_codes_hooks(self):
        # Preserve unrelated user hooks inside ~/.codex/hooks.json when registering baton hooks
        codex_hooks = self.home / ".codex" / "hooks.json"
        codex_hooks.parent.mkdir(parents=True, exist_ok=True)
        codex_hooks.write_text(json.dumps({
            "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "/usr/local/bin/custom-hook", "timeout": 5}]}]}
        }), encoding="utf-8")

        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertEqual(pathlib.Path(payload["changes"][0]["path"]), self.home / ".local" / "bin" / "baton")
        self.assertEqual(payload["changes"][0]["action"], "linked")
        self.assertTrue((self.home / ".local" / "bin" / "baton").is_symlink())
        self.assertTrue((self.home / ".agent-baton" / "scripts" / "baton_agent_context.py").is_symlink())
        hooks_dir = self.home / ".agent-baton" / "hooks" / "codex"
        for name in ("_common.py", "pre_tool_use.sh", "post_tool_use.sh", "stop.sh"):
            self.assertTrue((hooks_dir / name).exists(), name)
        merged = json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]
        self.assertTrue(any("/usr/local/bin/custom-hook" in json.dumps(e) for e in merged["PreToolUse"]))
        self.assertTrue(any("pre_tool_use.sh" in json.dumps(e) for e in merged["PreToolUse"]))
        self.assertTrue("SessionStart" in merged)
        session_end_hooks = [
            h
            for entry in merged.get("SessionEnd", [])
            for h in entry.get("hooks", [])
            if isinstance(h, dict) and "session_end.sh" in str(h.get("command", ""))
        ]
        self.assertEqual(len(session_end_hooks), 1)
        self.assertLessEqual(session_end_hooks[0]["timeout"], 3)

    def test_install_user_preserves_client_exec_wrapper(self):
        codex_hooks = self.home / ".codex" / "hooks.json"
        codex_hooks.parent.mkdir(parents=True, exist_ok=True)
        wrapper = str(self.home / ".config" / "memory-service" / "bin" / "client-exec")
        wrapper_prefix = json.dumps(wrapper) + " "
        old_command = wrapper_prefix + json.dumps(str(ROOT / "hooks" / "codex" / "pre_tool_use.sh"))
        codex_hooks.write_text(json.dumps({
            "hooks": {
                "PreToolUse": [{"hooks": [{"type": "command", "command": old_command, "timeout": 60}]}]
            }
        }), encoding="utf-8")

        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        merged = json.loads(codex_hooks.read_text(encoding="utf-8"))["hooks"]
        baton_hooks = [
            h
            for entries in merged.values()
            for entry in entries
            for h in entry.get("hooks", [])
            if str(self.home / ".agent-baton") in str(h.get("command", ""))
        ]
        self.assertTrue(baton_hooks)
        for hook in baton_hooks:
            self.assertTrue(hook["command"].startswith(wrapper_prefix), hook["command"])
        pre_tool = [
            h for entry in merged["PreToolUse"] for h in entry.get("hooks", [])
            if "pre_tool_use.sh" in str(h.get("command", ""))
        ]
        self.assertEqual(len(pre_tool), 1)

    def test_install_hooks_antigravity_preserves_client_exec_wrapper(self):
        config = self.home / ".gemini" / "config" / "hooks.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        wrapper = str(self.home / ".config" / "memory-service" / "bin" / "client-exec")
        hook_script = ROOT / "hooks" / "antigravity-baton-hook.py"
        config.write_text(json.dumps({
            "baton": {
                "PreInvocation": [{
                    "type": "command",
                    "command": f"{wrapper} /opt/homebrew/bin/python3 {hook_script}",
                    "timeout": 25,
                }]
            }
        }), encoding="utf-8")

        r = self.run_cli("install-hooks", "--antigravity")
        self.assertEqual(r.returncode, 0, r.stderr)
        baton = json.loads(config.read_text(encoding="utf-8"))["baton"]
        for entries in baton.values():
            for item in entries:
                self.assertTrue(item["command"].startswith(wrapper + " "), item["command"])
        self.assertTrue(baton["Stop"][0]["command"].endswith("--stop"))

    def test_install_project_sets_hooks_path_and_gitignore(self):
        r = self.run_cli("install", "--project")
        self.assertEqual(r.returncode, 0, r.stderr)
        hooks_path = subprocess.run(
            ["git", "config", "--local", "--get", "core.hooksPath"],
            cwd=self.repo, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertTrue(hooks_path)
        ignored = (self.repo / ".gitignore").read_text()
        self.assertIn("PROGRESS.md", ignored)
        self.assertIn(".agent-baton/", ignored)
        self.assertIn(".agent-baton.md", ignored)
        for hname in (
            "pre-push",
            "prepare-commit-msg",
            "commit_msg_prepare.py",
            "commit-msg",
            "commit_msg_lint.py",
            "post-commit",
            "pre-commit",
        ):
            hp = self.repo / ".agent-baton" / "hooks" / hname
            self.assertTrue(hp.exists(), f"missing installed hook {hname}")
            if not hname.endswith(".py"):
                self.assertEqual(hp.stat().st_mode & 0o111, 0o111, f"hook not executable: {hname}")
        self.assertTrue((self.repo / ".agent-baton" / "hooks" / "codex" / "_common.py").exists())
        self.assertTrue((self.repo / ".agent-baton" / "hooks" / "codex" / "pre_tool_use.sh").exists())
        self.assertTrue((self.repo / ".agent-baton" / "hooks" / "codex" / "hooks.json").exists())

    def test_install_does_not_overwrite_without_force(self):
        target = self.home / ".local" / "bin" / "baton"
        target.parent.mkdir(parents=True)
        target.write_text("custom\n")
        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(target.read_text(), "custom\n")
        self.assertIn("refusing to overwrite", r.stderr)
        forced = self.run_cli("install", "--user", "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertTrue(target.is_symlink())
        self.assertTrue(any(".bak" in str(p) for p in target.parent.iterdir()))

    def test_doctor_fix_is_idempotent(self):
        broken = subprocess.run(
            ["git", "config", "--local", "core.hooksPath", ".git/hooks"],
            cwd=self.repo, check=True,
        )
        (self.repo / ".gitignore").unlink(missing_ok=True)
        (self.home / ".local" / "bin" / "baton").unlink(missing_ok=True)
        first = self.run_cli("doctor", "--fix", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((self.home / ".local" / "bin" / "baton").is_symlink())
        second = self.run_cli("doctor", "--fix", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["fixed"], [])
        before = (self.repo / ".gitignore").read_text()
        self.run_cli("doctor", "--fix")
        self.assertEqual((self.repo / ".gitignore").read_text(), before)
        state = json.loads(first.stdout)
        self.assertIn("cli_symlink", state["fixed"])
        self.assertTrue(state["fixed"])
        # .gitignore must remain world-readable (not forced to 0o600)
        self.assertEqual((self.repo / ".gitignore").stat().st_mode & 0o777, 0o644)

    def test_install_codex_hooks_tolerates_malformed_entries(self):
        codex_dir = self.home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "hooks.json").write_text(json.dumps({
            "hooks": {
                "Stop": [{"hooks": ["not-a-dict"]}, {"hooks": "not-a-list"}],
            }
        }), encoding="utf-8")
        r = self.run_cli("install", "--user")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("SessionStart", data["hooks"])

    def test_install_user_with_skills_links_into_agents_and_detected_tools(self):
        (self.home / ".claude").mkdir(parents=True, exist_ok=True)
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True, exist_ok=True)
        r = self.run_cli("install", "--user", "--skills")
        self.assertEqual(r.returncode, 0, r.stderr)
        for base in (
            self.home / ".agents" / "skills",
            self.home / ".claude" / "skills",
            self.home / ".codex" / "skills",
            self.home / ".gemini" / "antigravity-cli" / "skills",
        ):
            for skill in ("baton-handoff", "baton-resume", "baton-memory"):
                link = base / skill
                self.assertTrue(link.is_symlink(), f"missing skill symlink {link}")
                self.assertTrue((link / "SKILL.md").is_file(), f"missing SKILL.md via {link}")
        self.assertFalse((self.home / ".gemini" / "config" / "skills").exists())

        # Re-running is idempotent
        r2 = self.run_cli("install", "--user", "--skills")
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_install_project_with_skills_and_overwrite_guard(self):
        conflict = self.repo / ".agents" / "skills" / "baton-handoff"
        conflict.mkdir(parents=True)
        (conflict / "SKILL.md").write_text("custom\n", encoding="utf-8")

        denied = self.run_cli("install", "--project", "--skills")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("refusing to overwrite", denied.stderr)

        forced = self.run_cli("install", "--project", "--skills", "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        payload = json.loads(forced.stdout)
        self.assertEqual(len(payload["skills"]), 3)
        self.assertTrue((self.repo / ".agents" / "skills" / "baton-handoff").is_symlink())
        self.assertTrue((self.repo / ".agents" / "skills" / "baton-resume").is_symlink())
        self.assertTrue((self.repo / ".agents" / "skills" / "baton-memory").is_symlink())
        self.assertTrue((self.repo / ".agents" / "skills" / "baton-handoff.bak").is_dir())

    def test_install_user_with_skills_cleans_stale_baton_symlink_and_deduplicates_skill_dirs(self):
        cfg_skills = self.home / ".gemini" / "config" / "skills"
        cfg_skills.mkdir(parents=True, exist_ok=True)
        agy_dir = self.home / ".gemini" / "antigravity-cli"
        agy_dir.mkdir(parents=True, exist_ok=True)
        (agy_dir / "skills").symlink_to(cfg_skills)

        claude_skills = self.home / ".claude" / "skills"
        claude_skills.mkdir(parents=True, exist_ok=True)
        stale_link = claude_skills / "baton-removed"
        stale_link.symlink_to(ROOT / "template" / "skills" / "baton-removed")

        foreign_dir = self.home / "custom-skill"
        foreign_dir.mkdir(parents=True, exist_ok=True)
        (foreign_dir / "SKILL.md").write_text("---\nname: custom-skill\n---\n", encoding="utf-8")
        foreign_link = claude_skills / "custom-skill"
        foreign_link.symlink_to(foreign_dir)

        r = self.run_cli("install", "--user", "--skills")
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        self.assertFalse(stale_link.is_symlink() or stale_link.exists())
        self.assertTrue(foreign_link.is_symlink())
        self.assertTrue((agy_dir / "skills").is_symlink())
        self.assertEqual((agy_dir / "skills").resolve(), cfg_skills.resolve())
        self.assertTrue((cfg_skills / "baton-memory").is_symlink())
        skill_paths = [
            pathlib.Path(c["path"]) for c in payload["changes"]
            if c.get("action") in ("linked", "unchanged") and "skills" in c["path"]
        ]
        resolved_paths = [str(p.parent.resolve() / p.name) for p in skill_paths]
        self.assertEqual(len(resolved_paths), len(set(resolved_paths)), resolved_paths)
        self.assertTrue(any(c.get("action") == "removed_stale" and c["path"] == str(stale_link) for c in payload["changes"]))

    def test_install_user_with_extensions_installs_and_upgrades_pi_omp(self):
        home = self.home.resolve()
        env = dict(self.env, HOME=str(home), AGENT_BATON_HOME=str(home / ".agent-baton"))
        for tool in ("pi", "omp"):
            (home / f".{tool}" / "agent").mkdir(parents=True, exist_ok=True)
        wrapper = home / ".config" / "memory-service" / "bin" / "client-exec"
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)

        def run_resolved(*args):
            return subprocess.run(
                [str(BATON), *args], cwd=self.repo, env=env,
                capture_output=True, text=True,
            )

        r = run_resolved("install", "--user", "--extensions")
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(r.stdout)
        for tool in ("pi", "omp"):
            ext = home / f".{tool}" / "agent" / "extensions" / "baton-context.ts"
            self.assertTrue(ext.is_file(), f"missing {ext}")
            self.assertIn(json.dumps(str(wrapper)), ext.read_text(encoding="utf-8"))
        self.assertFalse((home / ".claude").exists())
        self.assertTrue(any(c.get("action") == "installed" and "baton-context.ts" in c["path"] for c in payload["changes"]))

        pi_ext = home / ".pi" / "agent" / "extensions" / "baton-context.ts"
        pi_ext.write_text("// old version\n", encoding="utf-8")
        denied = run_resolved("install", "--user", "--extensions")
        self.assertEqual(denied.returncode, 2)
        self.assertIn("existing extension differs", denied.stderr)

        forced = run_resolved("install", "--user", "--extensions", "--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertIn(json.dumps(str(wrapper)), pi_ext.read_text(encoding="utf-8"))
        self.assertTrue((pi_ext.with_name(pi_ext.name + ".bak")).is_file())

    def test_doctor_fix_removes_stale_skill_symlink_and_is_idempotent(self):
        codex_skills = self.home / ".codex" / "skills"
        codex_skills.mkdir(parents=True, exist_ok=True)
        stale_link = codex_skills / "baton-old"
        stale_link.symlink_to(ROOT / "template" / "skills" / "baton-old")
        foreign_target = self.home / "foreign-skill"
        foreign_target.mkdir(parents=True, exist_ok=True)
        foreign_link = codex_skills / "foreign-skill"
        foreign_link.symlink_to(foreign_target)

        first = self.run_cli("doctor", "--fix", "--json")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertFalse(stale_link.is_symlink() or stale_link.exists())
        self.assertTrue(foreign_link.is_symlink())
        self.assertIn("removed_stale_skill:baton-old", json.loads(first.stdout)["fixed"])

        second = self.run_cli("doctor", "--fix", "--json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads(second.stdout)["fixed"], [])


class AgentsRouterTests(unittest.TestCase):
    def test_agents_template_is_a_compact_router(self):
        content = (ROOT / "template" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLess(len(content), 4000)
        self.assertIn("docs/runbooks/session-start.md", content)
        self.assertIn("docs/runbooks/release.md", content)
        self.assertIn("docs/runbooks/handoff.md", content)
        self.assertNotIn("## 4. 命令参考", content)

    def test_runbooks_exist(self):
        for name in ("session-start.md", "release.md", "handoff.md"):
            path = ROOT / "docs" / "runbooks" / name
            self.assertTrue(path.exists(), f"missing {path}")
            self.assertTrue(len(path.read_text(encoding="utf-8")) > 100)

    def test_slash_skills_exist_and_avoid_handoff_collision(self):
        for name in ("baton-handoff", "baton-resume"):
            skill_md = ROOT / "template" / "skills" / name / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"missing {skill_md}")
            text = skill_md.read_text(encoding="utf-8")
            self.assertIn(f"name: {name}", text)
            self.assertIn("description: Use when", text)


if __name__ == "__main__":
    unittest.main()

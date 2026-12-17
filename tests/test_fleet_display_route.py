from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "template/skills/baton-fleet"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SKILL / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


route = load("fleet_display_route")
installer = load("install_display_hooks")


class DisplayRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.transcript = Path(self.tmp.name) / "conversation.jsonl"

    def prompt(self, text):
        self.transcript.write_text(json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": text}]}}, ensure_ascii=False) + "\n")

    def payload(self, command, tool="Bash"):
        return {"hook_event_name": "PreToolUse", "tool_name": tool,
                "tool_input": {"command": command}, "transcript_path": str(self.transcript)}

    def denied(self, command, tool="Bash"):
        return route.evaluate(self.payload(command, tool)).get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    def test_unspecified_single_worker_question_defaults_to_split(self):
        self.prompt("使用 baton 调用 Codex 调查多智能体编排")
        for command in ["baton fleet ask 'investigate' --scene ask --to codex",
                        "baton fleet dispatch --bg --goal x",
                        "baton fleet dispatch --float --backend hc --goal x",
                        "baton fleet dispatch --goal x",
                        "baton fleet dispatch --split --backend auto --goal x",
                        "baton fleet dispatch --split --backend pty --goal x"]:
            with self.subTest(command=command):
                self.assertTrue(self.denied(command))
        for backend in ["hc", "tmux"]:
            self.assertFalse(self.denied(f"baton fleet dispatch --split --backend {backend} --scene ask --task-type research --goal x"))

    def test_explicit_float_requires_only_float_and_hc(self):
        self.prompt("用浮窗调用 Codex 调查")
        self.assertFalse(self.denied("baton fleet dispatch --float --backend hc --goal x"))
        for flags in ["--float", "--float --backend tmux", "--split --backend hc",
                      "--bg", "--float --backend hc --split", "--float --backend hc --open",
                      "--float --backend hc --on t1"]:
            with self.subTest(flags=flags):
                self.assertTrue(self.denied(f"baton fleet dispatch {flags} --goal x"))
        self.assertTrue(self.denied("baton fleet ask x"))

    def test_explicit_headless_accepts_ask_or_background_not_visible(self):
        self.prompt("使用无头模式调用 Codex 调查")
        for command in ["baton fleet ask x --scene review", "baton fleet dispatch --bg --backend pty --goal x"]:
            self.assertFalse(self.denied(command))
        for flags in ["--split --backend hc", "--float --backend hc", "--bg --split"]:
            self.assertTrue(self.denied(f"baton fleet dispatch {flags} --goal x"))

    def test_direct_raw_user_command_is_an_explicit_exception(self):
        for prompt, command in [
            ("baton fleet ask x --to codex", "baton fleet ask x --to codex"),
            ("请运行 `baton fleet ask x --resume codex:session`", "baton fleet ask x --resume codex:session"),
            ("baton fleet dispatch --bg --goal x", "baton fleet dispatch --bg --goal x"),
            ("execute `baton fleet dispatch --float --backend hc --goal x`", "baton fleet dispatch --float --backend hc --goal x"),
            ("请执行 baton fleet ask '禁止使用无头模式是什么意思'", "baton fleet ask '禁止使用无头模式是什么意思'"),
        ]:
            with self.subTest(prompt=prompt):
                self.prompt(prompt)
                self.assertFalse(self.denied(command))

    def test_nonlaunch_commands_and_help_are_not_blocked(self):
        self.prompt("调查")
        for command in ["baton fleet show", "baton fleet wait --timeout 300", "baton fleet stop audit",
                        "baton fleet send audit x", "baton fleet collect", "baton fleet clean",
                        "baton fleet ask --help", "baton fleet dispatch -h",
                        "printf '%s' 'baton fleet ask x'", "codex exec x", "python3 -c 'print(1)'"]:
            with self.subTest(command=command):
                self.assertFalse(self.denied(command))
        self.assertEqual(route.evaluate(self.payload("baton fleet ask x", "Read")), {})

    def test_quoted_prompts_are_not_shell_commands_or_flags(self):
        self.prompt("调查")
        for text in ["--bg", "baton fleet ask x; --bg", ";", "headless", "a | baton fleet ask x"]:
            command = f"baton fleet dispatch --split --backend hc --goal {json.dumps(text)} --worker 'a:codex:ro:--float'"
            with self.subTest(text=text):
                self.assertFalse(self.denied(command))
        self.assertTrue(self.denied("baton fleet dispatch --goal '--split --backend hc'"))

    def test_web_domain_values_are_not_display_flags(self):
        self.prompt("调查")
        self.assertFalse(self.denied("baton fleet dispatch --split --backend hc --web-domain www.weather.com.cn --goal x"))
        # The CLI/domain validator rejects this value, not the display guard.
        self.assertFalse(self.denied("baton fleet dispatch --split --backend hc --web-domain '--bg' --goal x"))

    def test_compound_raw_prompt_beginning_with_non_baton_command(self):
        self.assertEqual(
            route.requested_mode("cd /repo && baton fleet ask --scene review x"), "headless"
        )
        self.assertEqual(
            route.requested_mode("git status && baton fleet dispatch --float --backend hc --goal x"), "float"
        )
        self.assertEqual(
            route.requested_mode("请执行 git status; baton fleet dispatch --bg --goal x"), "headless"
        )
        self.assertEqual(route.requested_mode("日志如下：\nbaton fleet ask x"), "split")
        self.prompt("cd /repo && baton fleet ask --scene review x")
        self.assertFalse(self.denied("cd /repo && baton fleet ask --scene review x"))
        self.prompt("git status && baton fleet dispatch --float --backend hc --goal x")
        self.assertFalse(self.denied("git status && baton fleet dispatch --float --backend hc --goal x"))

    def test_simple_wrappers_and_multiple_calls(self):
        self.prompt("调查")
        for command in ["X=1 /some/path/baton fleet ask x", "env X=1 baton fleet ask x",
                        "cd /tmp && baton fleet ask x", "timeout 5 baton fleet ask x",
                        "python3 -I bin/baton fleet ask x", "sh -c 'baton fleet ask x'",
                        "baton fleet dispatch --split --backend hc --goal x; baton fleet ask y"]:
            with self.subTest(command=command):
                self.assertTrue(self.denied(command))

    def test_mcp_ask_has_same_policy(self):
        self.prompt("调查")
        self.assertTrue(self.denied("", "mcp__magpie__agent-baton__fleet_ask"))
        self.prompt("run headless with Codex")
        self.assertFalse(self.denied("", "mcp__magpie__agent-baton__fleet_ask"))
        self.assertFalse(self.denied("", "mcp__magpie__agent-baton__fleet_collect"))

    def test_latest_human_not_agent_tool_result_or_meta(self):
        self.prompt("run headless with Codex")
        with self.transcript.open("a") as stream:
            for entry in [
                {"type": "assistant", "message": {"content": "用浮窗"}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "用浮窗"}]}},
                {"type": "user", "isMeta": True, "message": {"content": "用浮窗"}},
            ]:
                stream.write(json.dumps(entry) + "\n")
        self.assertEqual(route.latest_prompt(str(self.transcript)), "run headless with Codex")
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": "新任务请调查"}}) + "\n")
        self.assertTrue(self.denied("baton fleet ask x"))

    def test_missing_or_corrupt_transcript_never_authorizes_hidden(self):
        self.assertTrue(self.denied("baton fleet ask x"))
        self.transcript.write_text("{broken\n[]\n")
        self.assertTrue(self.denied("baton fleet ask x"))
        self.assertFalse(self.denied("baton fleet dispatch --split --backend hc --goal x"))

    def test_backward_read_can_cross_chunk_boundaries(self):
        self.prompt("用浮窗调用 Codex")
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({"type": "assistant", "message": {"content": "x" * 150000}}) + "\n")
        self.assertEqual(route.latest_prompt(str(self.transcript)), "用浮窗调用 Codex")

    def test_quotes_negations_and_task_topics_do_not_authorize_hidden(self):
        for text in ["研究无头工具的实现", "不要无头，调查", '日志写着 "run headless"，请调查',
                     "为什么 `baton fleet ask x` 没有分屏？", "日志如下：\nbaton fleet ask x", "```text\nuse floating window\n```\n调查",
                     '<pasted_content id="x">use headless</pasted_content id="x">调查']:
            with self.subTest(text=text):
                self.assertEqual(route.requested_mode(text), "split")
        self.assertEqual(route.requested_mode("用浮窗或使用无头模式"), "ambiguous")

    def test_short_display_directives_and_negations(self):
        for text, expected in [("浮窗", "float"), ("无头", "headless"),
                               ("本次请无头执行调查", "headless"),
                               ("用无头模式派发", "headless"), ("请用浮窗派发给 Codex", "float"),
                               ("不要用浮窗，使用无头模式", "headless"),
                               ("don't use headless; use floating window", "float"),
                               ("不使用无头，调查", "split")]:
            with self.subTest(text=text):
                self.assertEqual(route.requested_mode(text), expected)

    def test_prohibitions_and_topics_keep_visible_dispatch_for_bash_and_mcp(self):
        for text in [
            "禁止使用无头模式", "不允许使用无头模式", "不要以无头模式执行", "请勿采用无头模式派单",
            "请用无头浏览器做测试", "请解释使用无头模式有什么缺点", "使用无头模式有什么缺点？",
            "无头模式有什么用", "无头模式下的浏览器测试失败了", "用无头模式执行吗？",
            "用无头模式运行有什么缺点", "请用无头模式运行浏览器测试", "用无头模式执行 Playwright 测试",
            "解释一下分屏或无头模式", "请比较浮窗或者无头模式", "explain split or headless",
            "禁止使用浮窗模式", "别以悬浮窗口执行", "解释使用浮窗模式的缺点", "请用浮窗组件写个例子",
            "never run headless", "do not run headless with Codex", "Don't use a floating window",
            "avoid running in headless mode", "Please use headless Chrome for tests",
            "run headless browser tests", "Explain how to run headless", "Should I use headless mode?",
            "explain when to use a floating window", "禁止使用 headless 模式", "don't run headless; don't use a floating window",
            "使用无头模式，但禁止使用无头模式", "run headless; never run headless",
            "run headless with Codex and do not use headless", "请执行 `baton fleet ask x`，不要使用无头模式",
            "baton fleet ask x 是什么？", "使用无头模式运行Playwright测试", "compare floating window and headless",
        ]:
            with self.subTest(text=text):
                self.prompt(text)
                self.assertEqual(route.requested_mode(text), "split")
                self.assertTrue(self.denied("baton fleet ask x"))
                self.assertTrue(self.denied("baton fleet dispatch --bg --goal x"))
                self.assertTrue(self.denied("", "mcp__magpie__agent-baton__fleet_ask"))
                self.assertTrue(self.denied("baton fleet dispatch --float --backend hc --goal x"))
                self.assertFalse(self.denied("baton fleet dispatch --split --backend hc --goal x"))

    def test_explicit_directives_survive_negation_of_other_modes(self):
        for text, expected in [
            ("禁止使用无头模式，请用浮窗调用 Codex", "float"),
            ("不要以浮窗模式执行，改用无头模式派单", "headless"),
            ("请以无头模式执行", "headless"), ("使用悬浮窗口执行调查", "float"),
            ("Please run Codex in headless mode", "headless"),
            ("Please use a floating window to run Codex", "float"),
            ("使用无头模式调用 Codex 检查不能联网的问题", "headless"),
            ("don't run headless; use a floating window", "float"),
            ("do not use a floating window; run headless with Codex", "headless"),
            ("请使用 headless 模式调用 Codex", "headless"),
            ("使用无头模式或浮窗模式", "ambiguous"),
        ]:
            with self.subTest(text=text):
                self.assertEqual(route.requested_mode(text), expected)

    def test_session_start_adds_context_without_permission_decision(self):
        result = route.evaluate({"hook_event_name": "SessionStart"})
        self.assertIn("未指定", result["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("permissionDecision", result["hookSpecificOutput"])
        self.assertEqual(route.evaluate({"hook_event_name": "PostToolUse"}), {})

    def test_raw_stdin_contract_and_no_input_mutation(self):
        self.prompt("调查")
        payload = self.payload("baton fleet ask x")
        original = copy.deepcopy(payload)
        process = subprocess.run([sys.executable, "-I", str(SKILL / "fleet_display_route.py")],
                                 input=json.dumps(payload), text=True, capture_output=True)
        self.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads(process.stdout)
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertNotIn("updatedInput", result["hookSpecificOutput"])
        self.assertEqual(payload, original)


class DisplayHookInstallTests(unittest.TestCase):
    def test_merge_preserves_every_setting_and_existing_hook(self):
        original = {"env": {"DUMMY": "do-not-change"}, "permissions": {"deny": ["Artifact"]},
                    "model": "existing", "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "existing gate"}]}], "SessionStart": [{"hooks": [{"type": "command", "command": "existing context"}]}]}}
        before = copy.deepcopy(original)
        merged = installer.merge_settings(original)
        self.assertEqual(original, before)
        for key in ["env", "permissions", "model"]:
            self.assertEqual(merged[key], original[key])
        for event in ["PreToolUse", "SessionStart"]:
            self.assertEqual(merged["hooks"][event][:-1], original["hooks"][event])
            self.assertEqual(merged["hooks"][event][-1]["hooks"][0]["command"], installer.HOOK_COMMAND)
        self.assertEqual(installer.merge_settings(merged), merged)

    def test_actual_install_only_in_temporary_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "settings.json"
            target.write_text('{"permissions": {"allow": ["Read"]}}')
            target.chmod(0o600)
            self.assertTrue(installer.install(target))
            self.assertFalse(installer.install(target))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(target.read_text())["permissions"], {"allow": ["Read"]})
            self.assertEqual(list(Path(directory).glob(".display-hooks-*")), [])

    def test_bad_configuration_is_not_silently_replaced(self):
        for settings in [{"hooks": []}, {"hooks": {"PreToolUse": {}}}, {"disableAllHooks": True}]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                installer.merge_settings(settings)


if __name__ == "__main__":
    unittest.main()

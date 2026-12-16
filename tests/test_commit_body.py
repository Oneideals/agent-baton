"""五段式提交正文:① 根因复盘 与 ② 发布日志。

这两段承载的是「为什么」与「对用户意味着什么」,从 git diff 里推导不出来,
所以是入参。三条后果:
  1. 不传就整段不出现 —— 老调用方的输出结构不能被动到。
  2. 传了就必须按文档的三元组结构渲染,且排在 📦 统计之前。
  3. ④ 明细在给了 --file-note 时必须用它,而不是退回「更新 `路径`」的报菜名。
"""
import importlib.machinery
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
import baton_core as hc

BATON = pathlib.Path(__file__).resolve().parents[1] / "bin" / "baton"
PROTOCOL = pathlib.Path(__file__).resolve().parents[1] / "PROTOCOL.md"


def _baton_cli():
    """把没有 .py 后缀的 bin/baton 当模块加载，好直接对参数解析器做单元测试。"""
    import importlib.util
    spec = importlib.util.spec_from_loader(
        "baton_cli", importlib.machinery.SourceFileLoader("baton_cli", str(BATON)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(project, *args):
    return subprocess.run(["git", "-C", str(project), *args],
                          capture_output=True, text=True, check=False)


class CommitBodyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="baton-body-test-")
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
        self.home = pathlib.Path(self.tmp.name)
        self.store = hc.Store(self.home / ".agent-baton")
        self.project = self.home / "repo"
        self.project.mkdir()
        git(self.project, "init", "-q")
        git(self.project, "config", "user.email", "test@example.com")
        git(self.project, "config", "user.name", "Test")
        (self.project / "a.txt").write_text("one\n")
        git(self.project, "add", "a.txt")
        git(self.project, "commit", "-qm", "init")
        self.store.register_project(self.project)

    def tearDown(self):
        self.tmp.cleanup()

    def sync(self, **kw):
        """改一个文件后同步,返回提交正文。"""
        (self.project / "panel.py").write_text("print('x')\n")
        self.store.git_sync(self.project, tool="claude", summary="feat(panel): 测试用改动",
                            push=False, **kw)
        return git(self.project, "show", "-s", "--format=%B", "HEAD").stdout

    ROOT_CAUSE = {
        "title": "npm 步骤挂着别家厂商的图标",
        "symptom": "面板上四个 npm 全局包步骤分别显示 OpenAI 纽结与 Gemini 星芒。",
        "cause": "TOOL_DEFS 里复用了 SVGS['codex'] 与 SVGS['gemini'] 占位,从未回填。",
        "fixes": ["三个 npm 前缀统一改用官方 npm 标", "nvm default 改用官方 Node 标"],
    }

    def test_new_five_sections_render_in_exact_order(self):
        body = self.sync(
            root_causes=[self.ROOT_CAUSE],
            release_notes=["用户现在能更快看懂提交目的。"],
            file_notes={"panel.py": "新增示例面板入口"},
            verifications=["pytest -q"],
            risks=["旧脚本需要更新提交模板"],
            rollback="git revert <release-sha>",
        )
        headings = [
            "## 1. 变更摘要",
            "## 2. 根因与决策",
            "## 3. 官网/用户端发布日志",
            "## 4. 实现与验证",
            "## 5. 风险、回滚与待办",
        ]
        positions = [body.index(heading) for heading in headings]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("🔴 问题现象", body)
        self.assertIn("🔍 根本原因", body)
        self.assertIn("💡 解决方案", body)

    def test_new_five_sections_keep_explicit_placeholders(self):
        body = self.sync(tier="full")
        for heading in [
            "## 1. 变更摘要",
            "## 2. 根因与决策",
            "## 3. 官网/用户端发布日志",
            "## 4. 实现与验证",
            "## 5. 风险、回滚与待办",
        ]:
            self.assertIn(heading, body)
        self.assertIn("未提供根因信息", body)
        self.assertIn("未提供用户向发布日志", body)

    def test_release_notes_stay_pure_and_implementation_stays_separate(self):
        body = self.sync(
            root_causes=[self.ROOT_CAUSE],
            release_notes=["用户现在能更快看懂提交目的。"],
            file_notes={"panel.py": "新增示例面板入口"},
            verifications=["pytest -q"],
        )
        section_3 = body.split("## 3. 官网/用户端发布日志", 1)[1].split("## 4. 实现与验证", 1)[0]
        section_4 = body.split("## 4. 实现与验证", 1)[1].split("## 5. 风险、回滚与待办", 1)[0]
        self.assertIn("用户现在能更快看懂提交目的。", section_3)
        for internal_term in ("hooks/commit-msg", "tests/", "lib/baton_core.py", "pytest"):
            self.assertNotIn(internal_term, section_3)
        self.assertIn("panel.py", section_4)
        self.assertIn("新增示例面板入口", section_4)
        self.assertIn("pytest -q", section_4)

    def test_section_five_has_fallback_and_explicit_risk_rollback(self):
        body = self.sync(
            risks=["旧脚本需要更新提交模板"],
            rollback="git revert <release-sha>",
        )
        section_5 = body.split("## 5. 风险、回滚与待办", 1)[1]
        self.assertIn("- 兼容：", section_5)
        self.assertIn("待办：无待办。", section_5)
        self.assertIn("旧脚本需要更新提交模板", section_5)
        self.assertIn("git revert <release-sha>", section_5)

    def test_protocol_documents_new_five_sections(self):
        protocol = PROTOCOL.read_text(encoding="utf-8")
        for heading in [
            "## 1. 变更摘要",
            "## 2. 根因与决策",
            "## 3. 官网/用户端发布日志",
            "## 4. 实现与验证",
            "## 5. 风险、回滚与待办",
        ]:
            self.assertIn(heading, protocol)
        self.assertNotIn("Sections 3-5 are generated from the", protocol)

    # ---- 后果 2:传了就按文档结构渲染 ----

    def test_root_cause_renders_the_full_triplet(self):
        """排除:只渲染标题、把三元组塌成一行、或漏掉多条方案里的某几条。"""
        body = self.sync(root_causes=[self.ROOT_CAUSE])
        self.assertIn("## 2. 根因与决策", body)
        self.assertIn("1. **【npm 步骤挂着别家厂商的图标】**", body)
        self.assertIn("- **🔴 问题现象**：面板上四个 npm 全局包步骤", body)
        self.assertIn("- **🔍 根本原因**：TOOL_DEFS 里复用了", body)
        self.assertIn("- **💡 解决方案**：", body)
        # 夹具喂了两条方案,就该有两条编号 —— 只断言第一条会漏掉截断类缺陷
        self.assertIn("1. 三个 npm 前缀统一改用官方 npm 标", body)
        self.assertIn("2. nvm default 改用官方 Node 标", body)

    def test_single_fix_renders_inline_not_as_a_one_item_list(self):
        rc = dict(self.ROOT_CAUSE, fixes=["只改一处"])
        body = self.sync(root_causes=[rc])
        self.assertIn("- **💡 解决方案**：只改一处", body)

    def test_multiple_root_causes_are_numbered_independently(self):
        """排除:两个问题都编号成 1.,或第二个被丢掉。"""
        second = dict(self.ROOT_CAUSE, title="Grok 显示为禁止符")
        body = self.sync(root_causes=[self.ROOT_CAUSE, second])
        self.assertIn("1. **【npm 步骤挂着别家厂商的图标】**", body)
        self.assertIn("2. **【Grok 显示为禁止符】**", body)

    def test_release_notes_render_with_the_copy_paste_hint(self):
        body = self.sync(release_notes=["🎨 **面板图标换新**：全部工具改用官网原生矢量标。",
                                        "🐛 修复 Grok 图标显示为禁止符。"])
        self.assertIn("## 3. 官网/用户端发布日志", body)
        self.assertIn("> 以下内容可直接复制到官网更新日志。", body)
        self.assertIn("- 🎨 **面板图标换新**：全部工具改用官网原生矢量标。", body)
        self.assertIn("- 🐛 修复 Grok 图标显示为禁止符。", body)

    def test_section_order_matches_the_spec(self):
        """排除:两段渲染出来了但插在 📦 统计之后 —— 顺序错了就不是文档定的五段式。"""
        body = self.sync(root_causes=[self.ROOT_CAUSE], release_notes=["用户向文案"])
        i_rc = body.index("## 2. 根因与决策")
        i_rn = body.index("## 3. 官网/用户端发布日志")
        i_impl = body.index("## 4. 实现与验证")
        i_risk = body.index("## 5. 风险、回滚与待办")
        self.assertLess(i_rc, i_rn)
        self.assertLess(i_rn, i_impl)
        self.assertLess(i_impl, i_risk)

    def test_blank_release_notes_do_not_emit_an_empty_section(self):
        """排除:拿 notes is not None 当判据 —— 空串列表会渲染出一个空段。"""
        body = self.sync(release_notes=["", "   "])
        self.assertIn("未提供用户向发布日志。", body)

    def test_checkpoint_body_has_no_agent_or_session_metadata(self):
        (self.project / "code.py").write_text("print('checkpoint')\n")
        self.store.checkpoint(self.project, tool="codex", summary="snap", session_id="s1")
        body = git(self.project, "show", "-s", "--format=%B", "HEAD").stdout

        self.assertNotIn("Agent Tool:", body)
        self.assertNotIn("Session ID:", body)

    def test_release_body_has_no_agent_or_session_metadata(self):
        body = self.sync()
        self.assertNotIn("Agent Tool:", body)
        self.assertNotIn("Session ID:", body)

    # ---- 后果 3:④ 明细要用调用方给的说明 ----

    def test_file_note_replaces_the_dish_naming_fallback(self):
        """排除:忽略 file_notes,继续吐「更新 `路径`」。

        那串按文件名硬编码的规则只认得 local-monitor 的布局,换个仓库全落到兜底分支。
        """
        body = self.sync(file_notes={"panel.py": "重写图标注册表,改用官网原生矢量"})
        self.assertIn("`panel.py`（重写图标注册表,改用官网原生矢量）", body)
        self.assertNotIn("- 更新 `panel.py`", body)

    def test_file_note_verb_follows_git_status(self):
        """新增的文件说「新增」而不是「修改」—— 动词取自 git 的状态码。"""
        body = self.sync(file_notes={"panel.py": "新建的图标注册表"})
        self.assertIn("新增 `panel.py`", body)

    def test_untouched_files_keep_the_default_rendering(self):
        """排除:给了任一 file_note 就把其他文件的渲染也一起改坏。"""
        (self.project / "panel.py").write_text("print('x')\n")
        (self.project / "other.py").write_text("y\n")
        self.store.git_sync(self.project, tool="claude", summary="feat: 两个文件",
                            push=False, file_notes={"panel.py": "有说明"})
        body = git(self.project, "show", "-s", "--format=%B", "HEAD").stdout
        self.assertIn("`panel.py`（有说明）", body)
        self.assertIn("新增 `other.py`", body)


class CommitBodyCliTests(unittest.TestCase):
    """CLI 边界校验:格式错了要在碰 git 之前失败。"""

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(BATON), *args],
                              capture_output=True, text=True)

    def test_root_cause_rejects_non_json(self):
        r = self.run_cli("sync-git", ".", "--root-cause", "这不是 JSON")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--root-cause", r.stderr)

    def test_root_cause_rejects_object_without_title(self):
        r = self.run_cli("sync-git", ".", "--root-cause", json.dumps({"symptom": "有现象没标题"}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("title", r.stderr)

    def test_root_cause_rejects_fixes_that_is_not_a_list(self):
        r = self.run_cli("sync-git", ".", "--root-cause",
                         json.dumps({"title": "t", "fixes": "应该是数组"}))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("fixes", r.stderr)

    def test_file_note_rejects_missing_separator(self):
        r = self.run_cli("sync-git", ".", "--file-note", "没有等号")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("PATH=", r.stderr)

    def test_root_cause_reads_from_at_file(self):
        """@file 必须真的读到内容。

        不能拿 stderr 里有没有 '--root-cause' 当判据 —— argparse 的 usage 行本来
        就印着这个参数名,那样的断言无论对错都会失败。直接调解析函数。
        """
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                         encoding="utf-8") as fh:
            json.dump({"title": "从文件读的问题", "symptom": "s", "cause": "c",
                       "fixes": ["f"]}, fh, ensure_ascii=False)
            path = fh.name
        got = _baton_cli().root_cause_arg("@" + path)
        self.assertEqual(got["title"], "从文件读的问题")
        self.assertEqual(got["fixes"], ["f"])

    def test_at_file_that_does_not_exist_fails_loudly(self):
        r = self.run_cli("sync-git", ".", "--root-cause", "@/nonexistent/nope.json")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot read", r.stderr)

    # ---- U+FFFD 拦截 ----
    # 替换字符只在编码坏掉时出现。提交信��一旦落盘就永久留在历史里,而且没人会
    # 回头读第二遍 —— 这三条钉的是「在入口拦住」,不是「事后能看出来」。

    def test_root_cause_rejects_replacement_character(self):
        bad = json.dumps({"title": "文� 12.6 标注的是", "symptom": "s"}, ensure_ascii=False)
        r = self.run_cli("sync-git", ".", "--root-cause", bad)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("U+FFFD", r.stderr)

    def test_file_note_rejects_replacement_character(self):
        r = self.run_cli("sync-git", ".", "--file-note", "bin/baton=版本�至 2.3")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("U+FFFD", r.stderr)

    def test_release_note_rejects_replacement_character(self):
        r = self.run_cli("sync-git", ".", "--release-note", "提交信息�级为五段式")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("U+FFFD", r.stderr)

    def test_clean_text_is_not_rejected(self):
        """排除:拦得太狠,把正常的中日韩文字或 emoji 一起挡掉。"""
        cli = _baton_cli()
        self.assertEqual(cli.release_note_arg("🧾 **提交信息升级为五段式**：一切正常。"),
                         "🧾 **提交信息升级为五段式**：一切正常。")
        self.assertEqual(cli.file_note_arg("a/b.py=版本升至 2.3"), ("a/b.py", "版本升至 2.3"))


if __name__ == "__main__":
    unittest.main()

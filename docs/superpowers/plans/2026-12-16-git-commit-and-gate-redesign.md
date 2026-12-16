# Git 提交、双锚点快照与安全门禁重设计 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 退役方案 X 弹窗与配置文件自保护误拦，建立“改前+改后双锚点零污染快照、毁灭命令前置自动备份、`prepare-commit-msg` 无感规范化补全、`post-commit` 防漏提交巡检与轻量 `pre-push` 主干保护”的顺畅 Git 交付闭环。

**Architecture:** 围绕“可逆性边界”重塑四层机制：(1) `lib/baton_core.py` 提供带 `--phase` 的双锚点 `ref` 快照、敏感文件单文件隔离与免 `--force` 的 `rollback [--pre-turn]`；(2) `hooks/agent_push_gate.py` 降维为 ~200 行无弹窗安全网，仅在写文件前触发 `pre-turn` 基线快照、在本地毁灭性清理命令前保存 `undo` 备份；(3) 新增 `prepare-commit-msg` 自动剥离 AI 署名并从暂存区 diff 补全标题前缀与文件级行数明细，将日常全部提交类型归入紧凑校验，五段式仅保留给 `[RELEASE]` / `--release`；(4) `baton commit` 与 `post-commit` 巡检遗漏未提交文件并自动续接新 `HEAD` 快照，`pre-push` 守住远端推送与主干强推。

**Tech Stack:** Python 3.11+（`lib/`、`bin/`），Python 3.9+ 纯标准库与 POSIX `sh`（`hooks/`），Git 底层管道命令（`write-tree`、`commit-tree`、`update-ref`、`diff --cached`），`unittest` / `pytest`。

**Spec:** `docs/superpowers/specs/2026-12-16-git-commit-and-gate-redesign-design.md`

## Global Constraints

- 核心库 `lib/` 与 `bin/` 兼容 Python 3.11+；所有 `hooks/*.py` 与 `hooks/codex/*.py` 必须启用 `from __future__ import annotations` 并保持 Python 3.9+ 纯标准库零第三方依赖。
- `hooks/agent_push_gate.py` 必须保留 `--host {claude,codex}` CLI 入口以及 `check_payload(payload, fallback_cwd=None)`、`check(command, cwd=None)`、`extract_command(payload)`、`is_push_like(command)` 函数签名，兼容本机既有 `~/.claude/settings.json` 与 `hooks/codex/_common.py`。
- `PROGRESS.md`、`.agent-baton/`、`.agent-baton.md` 始终作为本地只读投影，排除在所有提交、快照树与防漏提交告警之外。
- 所有生命周期 Hook 查找 `baton` 可执行文件时，优先级必须为：`BATON_BIN` > 同源相对路径 `../bin/baton`（及 `../../bin/baton`）> `~/.local/bin/baton` > `~/.agent-baton/bin/baton`。
- 新增 CLI 参数（`--phase`、`--pre-turn`、`--release`）与文档示例必须通过 `python3 scripts/lint_docs_cli.py` 与 `python3 bin/baton-eval`。

## Review Focus

1. **未出生 `HEAD`（`unborn HEAD` 空仓库首次提交/快照）**：在尚无任何历史提交的新仓库执行 `prepare-commit-msg`、`post-commit` 或 `baton rollback --pre-turn` 时，`git rev-parse HEAD` 返回非零；钩子与回滚必须兼容空树 diff 与清空工作区（先留 `undo` 备份），不得崩溃（已绑定至 Task 1 与 Task 3 测试）。
2. **`git commit -v` 剪刀线（`# ------------------------ >8 ------------------------`）与 `#` 注释块**：`commit_msg_prepare.py` 严禁把剪刀线下方的 diff 正文或 `#` 注释当作提交正文计数或篡改剪刀线下方内容，且必须保留剪刀线原样供 Git 裁剪（已绑定至 Task 3 测试）。
3. **`git commit --amend` 重复触发 `prepare-commit-msg` 的幂等性**：对已包含自动生成 `改动明细（` 或 `改动文件（` 区块的提交再次 `--amend` 时，必须原位刷新该区块而非重复叠加两份文件列表（已绑定至 Task 3 测试）。
4. **本地 `ref` 快照中所有脏文件均命中真实密钥的退化边界**：当 `isolate_secret_files=True` 剔除敏感文件后临时索引树与基线树（`HEAD^{tree}` 或上一快照树）完全相同时，`checkpoint` 必须干净返回 `committed=False` 及 `excluded_secret_files=[...]`，不得写出空增量快照或抛未捕获异常（已绑定至 Task 1 测试）。
5. **只读预览清理命令与真实毁灭命令的精确区分**：`git clean -fdn` / `--dry-run` 与仅操作暂存区的 `git restore --staged` / `-S` 不得误触发 `pre-destructive` 回收站备份；而 `git clean -fd`、`git restore .`、`git restore -SW .`、`git checkout -- .`、`git reset --hard` 必须先落盘 `undo` 快照再返回 `0`（已绑定至 Task 2 测试）。

---

### Task 1: 双锚点快照阶段（`--phase`）、密钥单文件隔离与直觉化 `rollback [--pre-turn]`

**Files:**
- Modify: `lib/baton_core.py`
- Modify: `bin/baton`
- Modify: `lib/baton_mcp.py`
- Test: `tests/test_checkpoint_ref.py`

**Interfaces:**
- Produces:
  - `Store.CHECKPOINT_PHASES = ("manual", "pre-turn", "post-turn", "pre-destructive")`
  - `Store.checkpoint(..., phase: Optional[str] = None) -> Dict[str, Any]`（返回含 `"phase"`，以及在隔离敏感文件时含 `"excluded_secret_files": List[str]`）
  - `Store._build_worktree_snapshot_tree(..., isolate_secret_files: bool = False) -> Tuple[str, List[str], List[str]]`（或保持兼容返回并附带 `excluded_secret_files`）
  - `Store.save_pre_destructive_backup(project: pathlib.Path, reason: str, tool: str = "agent", timeout: int = 5) -> Dict[str, Any]`
  - `Store.rollback(..., pre_turn: bool = False) -> Dict[str, Any]`
  - CLI: `baton checkpoint --phase {manual,pre-turn,post-turn,pre-destructive}`, `baton rollback --pre-turn`
  - MCP: `checkpoint` 新增可选 `phase: str`，`rollback` 新增可选 `pre_turn: bool`

- [ ] **Step 1: 在 `tests/test_checkpoint_ref.py` 编写失败测试（覆盖 `--phase`、常量误报豁免、真实密钥单文件隔离与全密钥退化边界、未快照脏工作区 `rollback` / `--pre-turn` / `unborn HEAD`）**

```python
def test_secret_false_positive_all_caps_marker_and_single_file_isolation(self):
    # 1) ALL_CAPS_SNAKE_CASE 常量赋值与路径赋值不再误报为 Generic API Token Assignment
    marker_line = "secret_" + 'marker = "SECRET_USER_PROMPT_MARKER"\n'
    path_line = "token_" + 'path = "/Users/dev/project/token_store.json"\n'
    (self.repo / "test_fixture.py").write_text(marker_line + path_line, encoding="utf-8")
    cp_clean = self.store.checkpoint(self.repo, "codex", "fixture constants", phase="pre-turn")
    self.assertTrue(cp_clean["committed"])
    self.assertEqual(cp_clean["phase"], "pre-turn")
    self.assertFalse(cp_clean.get("excluded_secret_files"))

    # 2) 某单个文件含真实 sk-... 密钥时，ref 快照仅剔除该文件并保护其余干净文件
    fake_sk = "sk-" + ("A1b2C3d4" * 4)
    (self.repo / "leaked.py").write_text(f'API_KEY = "{fake_sk}"\n', encoding="utf-8")
    (self.repo / "safe_feature.py").write_text("x = 42\n", encoding="utf-8")
    cp_iso = self.store.checkpoint(self.repo, "codex", "isolate secret file", phase="post-turn")
    self.assertTrue(cp_iso["committed"])
    self.assertIn("leaked.py", cp_iso.get("excluded_secret_files", []))
    tree_files = _git(self.repo, "ls-tree", "--name-only", "-r", cp_iso["full_commit"], env=self.env).stdout.splitlines()
    self.assertIn("safe_feature.py", tree_files)
    self.assertNotIn("leaked.py", tree_files)

    # 3) Review Focus #4: 若唯一新增脏文件是真实密钥，剔除后树与上一快照一致，返回 committed=False 而非崩溃
    cp_all_sec = self.store.checkpoint(self.repo, "codex", "only secret dirty")
    self.assertFalse(cp_all_sec["committed"])
    self.assertIn("leaked.py", cp_all_sec.get("excluded_secret_files", []))

    # 4) 正式 baton commit 面对真实密钥依然严格报错中止
    with self.assertRaises(ValueError):
        self.store.commit(self.repo, tool="codex", summary="must block real secret", stage_all=True)
    (self.repo / "leaked.py").unlink()


def test_pre_turn_and_uncheckpointed_dirty_rollback_plus_unborn_head(self):
    # 工作区原有未提交好代码 -> pre-turn 基线
    (self.repo / "app.py").write_text("v = 'user-dirty-good'\n", encoding="utf-8")
    cp_pre = self.store.checkpoint(self.repo, "antigravity", "auto pre-turn", auto=True, phase="pre-turn")
    self.assertEqual(cp_pre["phase"], "pre-turn")

    # Agent 改到一半改坏文件且未打 post-turn 快照，直接裸跑 rollback(steps=1) 免 force 退回 cp_pre
    (self.repo / "app.py").write_text("v = 'broken-mid-turn'\n", encoding="utf-8")
    (self.repo / "stray.py").write_text("bad\n", encoding="utf-8")
    rb_mid = self.store.rollback(self.repo, steps=1)
    self.assertTrue(rb_mid["rolled_back"])
    self.assertTrue(rb_mid.get("undo_ref"))
    self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "v = 'user-dirty-good'\n")
    self.assertFalse((self.repo / "stray.py").exists())

    # Agent 完整跑完一轮并打了 post-turn 快照，--pre-turn 一步跨过 post-turn 退回 cp_pre
    (self.repo / "app.py").write_text("v = 'turn-finished-wrong'\n", encoding="utf-8")
    self.store.checkpoint(self.repo, "antigravity", "post turn", auto=True, phase="post-turn")
    rb_pre = self.store.rollback(self.repo, pre_turn=True)
    self.assertTrue(rb_pre["rolled_back"])
    self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "v = 'user-dirty-good'\n")

    # Review Focus #1: unborn HEAD 空仓库执行 rollback --pre-turn 先存 undo 再清空工作区
    unborn = self.home / "unborn-rb"
    unborn.mkdir()
    _git(unborn, "init", "-q", "-b", "main", env=self.env)
    self.store.register_project(unborn)
    (unborn / "draft.py").write_text("draft = 1\n", encoding="utf-8")
    rb_unborn = self.store.rollback(unborn, pre_turn=True)
    self.assertTrue(rb_unborn["rolled_back"])
    self.assertFalse((unborn / "draft.py").exists())
    self.store.rollback(unborn, undo=True, force=True)
    self.assertEqual((unborn / "draft.py").read_text(encoding="utf-8"), "draft = 1\n")
```

- [ ] **Step 2: 运行单测确认新用例按预期失败**

Run: `pytest tests/test_checkpoint_ref.py -k "secret_false_positive or pre_turn_and_uncheckpointed" -v`
Expected: FAIL (`TypeError: Store.checkpoint() got an unexpected keyword argument 'phase'`)

- [ ] **Step 3: 在 `lib/baton_core.py`、`bin/baton`、`lib/baton_mcp.py` 实现 `--phase`、密钥误报过滤与单文件隔离、`save_pre_destructive_backup` 及 `rollback(pre_turn=...)`**

实现要点：
1. `lib/baton_core.py`：
   - `_DUMMY_SECRET_MARKERS` 增加 `"marker"`, `"mock"`, `"fixture"`, `"redacted"`, `"secret_user"`, `"token_type"`；在 `_scan_text_for_secret` 中对 `"Generic API Token Assignment"`：若原匹配串右值未带引号且为普通代码标识符/属性链 `re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", raw_rhs)`（例如关键字参数传参），或去引号右值 `value_part` 满足 `re.fullmatch(r"[A-Z][A-Z0-9_]+", value_part)`、`value_part.startswith(("/", "./", "../", "~/"))`、`re.fullmatch(r"[A-Za-z_]+", value_part)`，直接豁免。
   - `_build_worktree_snapshot_tree` 增加 `isolate_secret_files: bool = False`：当开启且 `scan_staged_diff_for_secrets` 命中 `(rule_name, redacted, filepath)` 时，在临时 `GIT_INDEX_FILE` 上循环移除该 `filepath` 并记入 `isolated_paths`（`_checkpoint_ref` 与 `_save_undo_snapshot` 开启此选项；若剔除后树与 `compare_tree` 一致且无前序快照则返回 `committed=False` 并附带已隔离文件列表）。
   - `Store.CHECKPOINT_PHASES = ("manual", "pre-turn", "post-turn", "pre-destructive")`；`_checkpoint_ref` 写入 `Baton-Phase: {resolved_phase}`，并在 `resolved_phase == "pre-turn"` 时（含去重命中 `chain[-1]` 的场景）将 `refs/baton/checkpoints/pre-turn/<branch>` 更新指向该基线 SHA（`_consume_active_checkpoints_after_commit` 时一并清理）；`_read_commit_meta` 与 `list_checkpoints` 解析 `phase`；新增 `Store.save_pre_destructive_backup(project, reason, tool="agent", timeout=5)` 同时保存 `undo` ref 与未跟踪回收站备份。
   - `Store.rollback(..., pre_turn: bool = False)` 与 `_rollback_ref_checkpoint`：
     - `_rollback_ref_checkpoint` 移除未传 `force` 时的 `uncheckpointed changes` 报错（保留手改 `PROGRESS.md` 保护），始终先 `_save_undo_snapshot`。
     - `rollback` 当 `pre_turn=True` 时：优先读取 `refs/baton/checkpoints/pre-turn/<branch>`（若当前工作区已等于该树，则继续在 `chain` 中逆序查找更早的 `phase == "pre-turn"` 快照）；若未找到，目标回落至当前 `HEAD`（或 `UNBORN` 空树），先 `_save_undo_snapshot` 再 `_restore_tree_to_worktree` 并同步更新/清理 `latest` ref，绝不移动 `HEAD`。
     - `rollback` 当 `chain` 非空且 `not sha` 时：移除 `cur_tree != chain[-1]["tree"]` 报错（仅保留手改 `PROGRESS.md` 检查），若 `cur_tree != chain[-1]["tree"]` 则偏移量从 `len(chain)` 起算（`steps=1` 恢复 `chain[-1]`，`steps=len(chain)+1` 恢复 `HEAD`）；若 `cur_tree == chain[-1]["tree"]` 则保持 `target_idx = len(chain) - steps`。
     - `rollback` 当 `chain == []` 且 `not pre_turn` 且 `not checkpoint` 时：保持现有 `HEAD~{steps}` 契约（脏工作区未传 `force=True` 继续抛含 `"working tree has uncommitted changes"` 及 `baton rollback --pre-turn` 指引的 `ValueError`）。
2. `bin/baton` 与 `lib/baton_mcp.py`：为 `checkpoint` 暴露 `--phase` / `phase`，为 `rollback` 暴露 `--pre-turn` / `pre_turn`。

- [ ] **Step 4: 运行快照、核心与 MCP 测试确认通过且零回归**

Run: `pytest tests/test_checkpoint_ref.py tests/test_core.py tests/test_commit_redesign.py tests/test_mcp.py -q`
Expected: PASS

- [ ] **Step 5: 使用 `baton checkpoint` 记录 Task 1 本地快照**

Run: `python3 bin/baton checkpoint --tool antigravity --summary "Task 1: 实现双锚点 phase 快照、密钥单文件隔离与 rollback --pre-turn"`
Expected: 输出新 `refs/baton/checkpoints/*` 快照

---

### Task 2: 退役方案 X 弹窗与自保护，重构 `hooks/agent_push_gate.py` 与全生命周期 `pre-turn` 触发

**Files:**
- Modify: `hooks/agent_push_gate.py`
- Modify: `hooks/codex/_common.py`
- Modify: `hooks/antigravity-baton-hook.py`
- Modify: `hooks/session-context.sh`
- Test: `tests/test_agent_push_gate.py`
- Test: `tests/test_lifecycle_hooks.py`

**Interfaces:**
- Consumes: `baton checkpoint --mode ref --auto --phase pre-turn`, `Store.save_pre_destructive_backup` (or `baton checkpoint --phase pre-destructive`)
- Produces:
  - `hooks/agent_push_gate.py`:
    - `check_payload(payload: Any, fallback_cwd: Optional[str] = None) -> Tuple[bool, str]`
    - `check(command: Any, cwd: Optional[str] = None) -> Tuple[bool, str]`
    - `extract_command(payload: Any) -> str`
    - `is_push_like(command: str) -> bool`
    - `is_destructive_git_command(command: str, base_cwd: str = "") -> Tuple[bool, List[str]]`

- [ ] **Step 1: 重写 `tests/test_agent_push_gate.py` 并扩充 `tests/test_lifecycle_hooks.py` 失败测试**

在 `tests/test_agent_push_gate.py` 中断言新契约：
```python
def test_prose_commit_heredocs_and_protected_configs_never_block_or_popup(self):
    # 1) 多行 commit message 含 git push / baton sync-git / 撇号 / 受保护路径名全部放行
    cmds = [
        "git commit -m \"$(cat <<'EOF'\nfix: don't block local commit\n\nRollback: git push origin main or baton sync-git\nTouched: .claude/settings.json and hooks/agent_push_gate.py\nEOF\n)\"",
        "baton commit --all --summary '更新 .codex/hooks.json 与 agent_push_gate.py'",
        "git push origin feat/demo",  # 默认不弹窗不拦截（交由 git pre-push）
    ]
    for cmd in cmds:
        self.assertEqual(self._run(cmd), 0, cmd)

    # 2) Write/Edit 修改 .claude/settings.json、.codex/hooks.json、agent_push_gate.py 全部放行
    for target in ("~/.claude/settings.json", "~/.codex/hooks.json", str(REPO / "hooks/agent_push_gate.py")):
        rc = self._run_payload({"tool_name": "Edit", "tool_input": {"file_path": target}, "cwd": str(self.repo)}).returncode
        self.assertEqual(rc, 0, target)

def test_write_tool_triggers_pre_turn_and_destructive_git_creates_undo_backup(self):
    # Review Focus #5: dry-run clean -fdn 与 restore --staged 不触发 undo；真实 reset --hard / clean -fd 自动留 undo
    (self.repo / "app.py").write_text("dirty = 'keep-me'\n", encoding="utf-8")
    (self.repo / "untracked_keep.py").write_text("u = 1\n", encoding="utf-8")

    # Write tool 触发 pre-turn 快照
    res_w = self._run_payload({"tool_name": "Write", "tool_input": {"file_path": str(self.repo / "app.py")}, "cwd": str(self.repo)})
    self.assertEqual(res_w.returncode, 0)
    refs_after_write = _git(self.repo, "for-each-ref", "refs/baton/checkpoints", env=self.env).stdout
    self.assertIn("refs/baton/checkpoints/", refs_after_write)

    # 只读/暂存区操作不写 undo
    self.assertEqual(self._run("git clean -fdn"), 0)
    self.assertEqual(self._run("git restore --staged app.py"), 0)
    self.assertEqual(_git(self.repo, "for-each-ref", "refs/baton/undo", env=self.env).stdout.strip(), "")

    # 毁灭命令自动写 undo 备份并放行 (exit 0)
    self.assertEqual(self._run("git reset --hard HEAD && git clean -fd"), 0)
    undo_refs = _git(self.repo, "for-each-ref", "refs/baton/undo", env=self.env).stdout.strip()
    self.assertIn("refs/baton/undo/", undo_refs)

def test_opt_in_strict_push_block_without_osascript(self):
    res = self._run("git push origin main", extra_env={"BATON_AGENT_BLOCK_PUSH": "1"})
    self.assertEqual(res, 2)
```

- [ ] **Step 2: 运行门禁单测确认失败**

Run: `pytest tests/test_agent_push_gate.py -v`
Expected: FAIL（旧门禁仍拦截 `Edit` 受保护路径及 `git push`）

- [ ] **Step 3: 重写 `hooks/agent_push_gate.py` 并更新 `hooks/codex/_common.py`、`hooks/antigravity-baton-hook.py`、`hooks/session-context.sh`**

实现要点：
1. `hooks/agent_push_gate.py`（Python 3.9+ 纯标准库，无 `osascript`）：
   - `_find_baton()` 按 `BATON_BIN` > `here.parents[1] / "bin" / "baton"` > `~/.local/bin/baton` > `~/.agent-baton/bin/baton` 查找。
   - 当 `tool_name in WRITE_TOOL_NAMES`：若目标目录所在 Git 仓库有未提交改动，限时 `2s` 静默调用 `[baton_bin, "checkpoint", "--project", root, "--tool", host, "--mode", "ref", "--auto", "--phase", "pre-turn"]`，始终返回 `(True, "")`。
   - `is_destructive_git_command(command, base_cwd)`：用轻量 `shlex`/语句切分（**不递归扫描 `cat` / `git commit` 的 heredoc 文本**，仅展开 `sh/bash/zsh -c <script>`）检测 `git reset --hard|--merge`、`git clean`（带 `-f`/`--force` 且无 `-n`/`--dry-run`）、`git checkout -- ...` / `git checkout -f`、`git restore`（未仅传 `--staged`/`-S`，或显式含 `--worktree`/`-W`）；命中时对目标仓库执行前置 `undo` 快照与未跟踪文件备份（限时 `3s`），随后返回 `(True, "")`。
   - 仅当 `os.environ.get("BATON_AGENT_BLOCK_PUSH") == "1"` 或 `~/.config/baton/push-gate.json` 中 `block_push is True` 时，对 `is_push_like(command)` 返回 `(False, reason)`（exit 2）；默认放行。
2. `hooks/antigravity-baton-hook.py`、`hooks/codex/_common.py`、`hooks/session-context.sh`：
   - 统一把同源 `../bin/baton`（及 `../../bin/baton`）排在 `~/.local/bin/baton` 之前；
   - `antigravity-baton-hook.py` 在 `PreInvocation`（检测到仓库 dirty 时）与 `session-context.sh` 在 `SessionStart`（检测到 dirty 时）静默触发限时 `2s` 的 `--phase pre-turn` 自动快照；`hooks/codex/_common.py` 在 `run_pre_tool_use` 遇到 `WRITE_TOOLS` 且仓库 dirty 时同样保障 `pre-turn` 快照；`Stop` / `SessionEnd` / `PreCompact` 自动快照明确传 `--phase post-turn`。

- [ ] **Step 4: 运行门禁与生命周期 Hook 测试确认通过**

Run: `pytest tests/test_agent_push_gate.py tests/test_lifecycle_hooks.py tests/test_audit_fixes.py -q`
Expected: PASS（若 `test_audit_fixes.py` 中有专门断言旧版方案 X 自防篡改拦截的旧用例，将其更新为验证新毁灭命令前置备份与 `BATON_AGENT_BLOCK_PUSH=1` 契约）

- [ ] **Step 5: 使用 `baton checkpoint` 记录 Task 2 本地快照**

Run: `python3 bin/baton checkpoint --tool antigravity --summary "Task 2: 退役方案 X 弹窗与自防篡改，完成毁灭命令前置备份与 pre-turn 自动触发"`
Expected: 输出新 `refs/baton/checkpoints/*` 快照

---

### Task 3: 无感规范化提交（`prepare-commit-msg`）与提交分级日常紧凑化

**Files:**
- Create: `hooks/prepare-commit-msg`
- Create: `hooks/commit_msg_prepare.py`
- Modify: `hooks/commit_msg_lint.py`
- Modify: `lib/baton_core.py`
- Modify: `bin/baton`
- Test: `tests/test_prepare_commit_msg.py`
- Modify: `tests/test_commit_msg_lint.py`
- Modify: `tests/test_commit_body.py`
- Modify: `tests/test_optimizations.py`

**Interfaces:**
- Produces:
  - `hooks/prepare-commit-msg`（POSIX `sh` 包装器，调用同目录 `commit_msg_prepare.py "$@"`）
  - `hooks/commit_msg_prepare.py`:
    - `prepare_message(raw_message: str, repo_dir: pathlib.Path, commit_source: str = "") -> str`
    - `main(argv: list[str] | None = None) -> int`
  - `hooks/commit_msg_lint.py`:
    - `COMPACT_TYPES` 覆盖全部日常类型（含 `feat`, `perf`, `revert`）
    - `classify_tier(cleaned_message: str) -> str`（仅 `[RELEASE]`、含 `## [1-5]. ` 标题或非标准格式时走 `"full"`）
  - `bin/baton`: `commit` / `amend` / `sync-git` 新增 `--release`；`Store.git_sync(..., tier: str = "auto")`

- [ ] **Step 1: 创建 `tests/test_prepare_commit_msg.py` 并更新 `tests/test_commit_msg_lint.py`、`tests/test_commit_body.py` 编写失败测试**

`tests/test_prepare_commit_msg.py` 核心断言：
```python
def test_single_line_commit_strips_ai_coauthor_infers_prefix_and_lists_files(tmp_path):
    # 单行中文提交 + Claude 默认 Co-Authored-By + 人类 Co-Authored-By
    # 经 git commit 触发 prepare-commit-msg + commit-msg 后一次成功：
    # 1) 标题自动补齐 fix/feat(<scope>): ...
    # 2) Claude Co-Authored-By 与 Agent Tool 被剥离，人类 Co-Authored-By 保留
    # 3) 正文自动包含 "改动明细（2 个文件" 及每个暂存文件路径与 (+a / -d) 统计
    ...

def test_verbose_scissors_comments_unborn_head_and_amend_idempotency(tmp_path):
    # Review Focus #1: unborn HEAD 首次 git commit 正常生成新增文件统计
    # Review Focus #2: git commit -v 的 `# ------------------------ >8 ------------------------` 下方 diff 原样保留、不误计入正文
    # Review Focus #3: git commit --amend 再次触发 prepare-commit-msg 时刷新文件列表而非重复追加两段 "改动明细（"
    ...
```
并在 `tests/test_commit_msg_lint.py` 断言：`feat(core): 新增双锚点快照\n\n变更动机：支持改前安全回退。\n` 按 Tier 1 紧凑规则返回 `(True, [])`；而 `feat(core): 发版 [RELEASE]\n\n只有一行说明\n` 仍按 Tier 2 五段式拒绝。

- [ ] **Step 2: 运行新提交钩子测试确认失败**

Run: `pytest tests/test_prepare_commit_msg.py tests/test_commit_msg_lint.py -v`
Expected: FAIL（`hooks/commit_msg_prepare.py` 尚不存在，且旧 `commit_msg_lint.py` 拒绝日常紧凑 `feat:`）

- [ ] **Step 3: 实现 `hooks/prepare-commit-msg`、`hooks/commit_msg_prepare.py`，并更新 `hooks/commit_msg_lint.py`、`lib/baton_core.py`、`bin/baton`**

实现要点：
1. `hooks/prepare-commit-msg`：可执行 `#!/bin/sh`，定位同目录 `commit_msg_prepare.py` 并透传 `"$@"`；若 Python 执行异常则保守 `exit 0` 绝不锁死原生 `git commit`。
2. `hooks/commit_msg_prepare.py`（Python 3.9+ 纯标准库）：
   - 若 `os.environ.get("BATON_SKIP_PREPARE_MSG")` 非空，或（`os.environ.get("BATON_TEST")` 非空且未设 `BATON_FORCE_PREPARE_MSG=1`），直接返回 `0`。
   - 将消息按剪刀线 `# -+ >8 -+` 拆分为 `(editable_part, scissors_and_below)`；在 `editable_part` 中分离 `#` 注释行、普通正文行与尾部 trailers；剥离 `META_LINE` 与 `AGENT_COAUTHOR`。
   - 若 `commit_source == "merge"` 或首行匹配 `EXEMPT_FIRST_LINE`，仅写回清洗 AI 元信息后的内容。
   - 用 `git diff --cached --name-status -z` 与 `git diff --cached --numstat -z`（兼容 unborn `HEAD`！）提取暂存文件状态与行数；若首行无 Conventional 前缀则自动推导 `<type>(<scope>): <subject>`。
   - 若去除已有自动生成区块（以 `改动明细（` 或 `改动文件（` 开头至空行结束的块）后有效正文 `< 8` 字符，则生成 `变更动机：<活跃租约摘要或标题描述>` + `改动明细（N 个文件，+X / -Y 行）：` 列表；若已有手写正文且不含 `## [1-5]. ` 或 `改动范围（`，则在正文后、trailers 前幂等写入/替换 `改动文件（N 个，+X / -Y 行）：` 列表，最后拼回 trailers、注释行与 `scissors_and_below`。
3. `hooks/commit_msg_lint.py`：
   - `COMPACT_TYPES` 纳入 `feat`, `perf`, `revert`；`classify_tier` 仅在 `[RELEASE]`、`has_five_section_heading` 或非 Conventional 首行时返回 `"full"`，其余所有 Conventional 类型（含 `!`）返回 `"compact"`；保留 `HINT` 中对 `【5段式提交规范】` 的提示文案（兼容 `baton-eval` `five-section-gate` 场景）。
4. `lib/baton_core.py` & `bin/baton`：
   - `_resolve_commit_tier` 在 `req == "auto"` 时仅当 `TIER2_SUBJECT_TAG_RE.search(header_line)` 或 `has_full_args` 为真时返回 `"full"`，其余一律返回 `"compact"`；
   - `Store.git_sync` 与 `_git_sync_staged` 默认 `tier: str = "auto"`；
   - `bin/baton` 在 `add_commit_targeting_args` 中增加 `--release`（置 `tier="full"`），并将 `sync-git` 的 `default_tier` 设为 `"auto"`；
   - 更新 `tests/test_commit_body.py` 中 `test_new_five_sections_keep_explicit_placeholders` 显式传 `tier="full"`，并更新 `tests/test_optimizations.py` 适配日常 `feat` 紧凑校验。

- [ ] **Step 4: 运行提交消息与正文生成全套测试确认通过**

Run: `pytest tests/test_prepare_commit_msg.py tests/test_commit_msg_lint.py tests/test_commit_body.py tests/test_optimizations.py -q`
Expected: PASS

- [ ] **Step 5: 使用 `baton checkpoint` 记录 Task 3 本地快照**

Run: `python3 bin/baton checkpoint --tool antigravity --summary "Task 3: 新增 prepare-commit-msg 自动整形补全并完成日常提交紧凑化"`
Expected: 输出新 `refs/baton/checkpoints/*` 快照

---

### Task 4: 防漏提交双通道巡检（`baton commit` + `hooks/post-commit`）、`pre-push` 主干强推保护与钩子安装同步

**Files:**
- Create: `hooks/post-commit`
- Modify: `hooks/pre-push`
- Modify: `lib/baton_core.py`
- Modify: `bin/baton`
- Modify: `tests/test_commit_redesign.py`
- Modify: `tests/test_installer.py`
- Modify: `tests/test_hook_drift.py`

**Interfaces:**
- Consumes: `Store._uncommitted_dirty_paths`, `Store._checkpoint_ref`
- Produces:
  - `Store.commit` / `Store.amend` 返回字典新增 `"remaining_dirty_files": List[str]` 与（非空时）`"remaining_checkpoint_ref": str`
  - `hooks/post-commit`（提交后残留脏文件/未跟踪文件非阻塞告警，始终 `exit 0`）
  - `hooks/pre-push`（对 `refs/heads/main` 与 `refs/heads/master` 的强推回退/删分支额外要求 `ALLOW_FORCE_PUSH=1`）
  - 标准 Git 钩子七件套：`("pre-push", "prepare-commit-msg", "commit_msg_prepare.py", "commit-msg", "commit_msg_lint.py", "post-commit", "pre-commit")`

- [ ] **Step 1: 在 `tests/test_commit_redesign.py`、`tests/test_installer.py` 编写防漏提交、主干强推保护与 7 钩子安装测试**

```python
def test_partial_commit_warns_missed_files_and_reanchors_checkpoint(self):
    (self.repo / "included.py").write_text("a = 1\n", encoding="utf-8")
    (self.repo / "forgotten_new.py").write_text("b = 2\n", encoding="utf-8")
    self.store.checkpoint(self.repo, "codex", "before partial commit")

    res = self.store.commit(
        self.repo, tool="codex", summary="partial commit",
        files=["included.py"], why="only commit included",
    )
    self.assertIn("forgotten_new.py", res["remaining_dirty_files"])
    self.assertTrue(res.get("remaining_checkpoint_ref"))
    # 新 HEAD 上依然存在活跃 ref 快照保护遗漏的 forgotten_new.py
    listed = self.store.list_checkpoints(self.repo)
    self.assertEqual(listed["active_ref_count"], 1)

def test_post_commit_hook_warns_on_untracked_files_without_failing_commit(self):
    # 挂载新安装的 7 件套 hooks，关闭 BATON_TEST 后跑 git commit 只提交一个文件，留一个 ?? untracked.py
    # 断言 returncode == 0 且输出包含 "[Baton 防漏提交检查]" 与 "untracked.py"
    ...

def test_pre_push_requires_allow_force_push_on_main_rewind_or_delete(self):
    # USER_APPROVED=1 但无 ALLOW_FORCE_PUSH=1 强推回退 origin/main -> returncode != 0
    # USER_APPROVED=1 ALLOW_FORCE_PUSH=1 -> returncode == 0
    # 非主干 feature 分支 USER_APPROVED=1 强推 -> returncode == 0
    ...
```

- [ ] **Step 2: 运行上述测试确认失败**

Run: `pytest tests/test_commit_redesign.py -k "partial_commit_warns or post_commit_hook or allow_force_push" -v`
Expected: FAIL

- [ ] **Step 3: 实现 `hooks/post-commit`、加固 `hooks/pre-push`，并在 `lib/baton_core.py` 与 `bin/baton` 完成残留脏文件快照续接与 7 钩子同步**

实现要点：
1. `lib/baton_core.py`（`Store.commit` 与 `Store.amend`）：
   - 提交与写 `refs/notes/baton` 完成后，计算 `remaining_dirty = self._uncommitted_dirty_paths(project, git_env, timeout=timeout)`；
   - 始终先清理旧 `latest` 指针 `self._consume_active_checkpoints_after_commit(project, branch, git_env, timeout=timeout)`；
   - 若 `remaining_dirty` 非空，立即在新 `HEAD` 上调用 `rem_cp = self._checkpoint_ref(project, tool, "post-commit remaining dirty files", None, None, git_env, timeout, auto=True, phase="post-turn")`，在返回字典写入 `"remaining_dirty_files": remaining_dirty` 与 `"remaining_checkpoint_ref": rem_cp.get("ref")`；`bin/baton` 在非 `--json` 模式下向 `stderr` 打印 `⚠️ [防漏提交提醒]` 及遗漏文件列表。
2. `hooks/post-commit`（POSIX `sh`，权限 `0755`）：
   - `[ -n "${BATON_TEST:-}" ] && exit 0`；
   - 读取 `git status --porcelain=v1 -uall`，过滤 `PROGRESS.md`、`.agent-baton/`、`.agent-baton.md`；若非空，向 `stderr` 输出 `⚠️ [Baton 防漏提交检查] 本次提交后工作区仍有 N 个未提交文件：` 及前 10 条路径，始终 `exit 0`。
3. `hooks/pre-push`：
   - 当 `remote_ref` 为 `refs/heads/main` 或 `refs/heads/master`，且处于远端删分支（`local_sha` 全 0）或 `NEEDS_APPROVAL="force-rewind"` 时，检查 `[ "${ALLOW_FORCE_PUSH:-}" = "1" ]`，不满足则输出主干强推拦截提示并 `exit 1`。
4. 钩子安装与巡检同步（`lib/baton_core.py` 的 `_canonical_git_hooks`、`_sync_project_hooks_and_gitignore`、`install_user`、`security_report`，以及 `bin/baton` 的 `install-hooks`）：
   - 将 Git 钩子元组统一更新为 `("pre-push", "prepare-commit-msg", "commit_msg_prepare.py", "commit-msg", "commit_msg_lint.py", "post-commit", "pre-commit")`（其中 `.py` 辅助模块 `require_exec=False`，其余入口脚本 `0755`）。

- [ ] **Step 4: 运行提交重设计、安装器与钩子漂移测试确认通过**

Run: `pytest tests/test_commit_redesign.py tests/test_installer.py tests/test_hook_drift.py tests/test_review_fixes.py -q`
Expected: PASS

- [ ] **Step 5: 使用 `baton checkpoint` 记录 Task 4 本地快照**

Run: `python3 bin/baton checkpoint --tool antigravity --summary "Task 4: 完成防漏提交双通道巡检、主干强推保护与 7 钩子安装同步"`
Expected: 输出新 `refs/baton/checkpoints/*` 快照

---

### Task 5: 协议文档、启动注入提示词更新与全量 E2E 回归验收

**Files:**
- Modify: `hooks/antigravity-baton-hook.py`
- Modify: `hooks/session-context.sh`
- Modify: `PROTOCOL.md`
- Modify: `README.md`
- Modify: `bin/baton-eval`
- Test: `tests/test_docs_cli_lint.py`
- Test: `tests/test_eval.py`

**Interfaces:**
- Consumes: Tasks 1–4 全部新增 CLI 参数（`--phase`、`--pre-turn`、`--release`）与钩子机制
- Produces:
  - `bin/baton-eval` 新增端到端评测场景 `auto-commit-and-pre-turn-rollback`（共 10 个 E2E 场景全绿）
  - `scripts/lint_docs_cli.py` 静态校验零错误

- [ ] **Step 1: 在 `bin/baton-eval` 新增 `auto-commit-and-pre-turn-rollback` 场景并检查 `tests/test_docs_cli_lint.py`**

在 `bin/baton-eval` 添加 `scenario_auto_commit_and_pre_turn_rollback`：
1. `baton install --project` 安装完整 7 件套钩子；
2. 模拟用户留有脏文件，触发 `baton checkpoint --auto --phase pre-turn`，随后模拟 Agent 改坏文件，运行 `baton rollback --pre-turn` 验证恢复到用户脏基线；
3. 在开启 `BATON_FORCE_PREPARE_MSG=1`（且移除 `BATON_TEST`）下运行单行 `git commit -m "修复配置加载\n\nCo-Authored-By: Claude <noreply@anthropic.com>"`，验证一次提交成功、AI 署名被自动剥离、标题补齐 Conventional 前缀且正文包含文件级 `改动明细（`。

- [ ] **Step 2: 更新 `hooks/antigravity-baton-hook.py`、`hooks/session-context.sh`、`PROTOCOL.md`、`README.md`**

更新要点：
- 移除“方案 X `osascript` 弹窗 / `approve_push.py` 签票 / 18 类受保护路径锁定”与“日常 `feat` 强制五段式”的旧说明；
- 更新为最新工作流：自动 `pre-turn` + `post-turn` 双锚点 `ref` 快照、毁灭清理命令前置 `undo` 备份、`baton rollback [--pre-turn]`、日常无感规范化提交（`baton commit --all --from-context` 或标准 `git commit -m` 自动清洗署名与补全文件明细 + 防漏提交提醒）、显式 `--release` / `[RELEASE]` 五段式发版，以及 `hooks/pre-push` 的 `USER_APPROVED=1` / 主干 `ALLOW_FORCE_PUSH=1` 保护；
- 在 `README.md` 第 8 节命令速查同步补齐 `--phase`、`--pre-turn`、`--release` 参数。

- [ ] **Step 3: 运行文档静态校验与 E2E 评测脚本**

Run: `python3 scripts/lint_docs_cli.py && python3 bin/baton-eval`
Expected: `lint_docs_cli.py: OK` 且 `baton-eval` 全部场景 `PASS`

- [ ] **Step 4: 运行全仓完整测试套件确认零回归**

Run: `pytest -q tests/`
Expected: 全量通过（0 failed）

- [ ] **Step 5: 生成最终本地快照供用户验收**

Run: `python3 bin/baton checkpoint --tool antigravity --summary "Task 5: 同步协议文档、启动提示词并通过全仓单测与 E2E 评测"`
Expected: 输出最终 `refs/baton/checkpoints/*` 快照

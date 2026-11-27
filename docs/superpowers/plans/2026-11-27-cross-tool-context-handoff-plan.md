# Agent Baton 跨工具/跨账号零遗漏上下文交接实施计划

> **For agentic workers:** 按任务逐项以 TDD 方式落地，使用 checkbox (`- [ ]`) 跟踪进度。每完成一个里程碑运行对应单测与全量回归测试。

**Goal:** 为 `agent-baton` 落地覆盖本机 9 大主力工具（Claude Code、Codex、Antigravity、OpenCode、Alma、OpenBot、Grok、Pi、OMP）的零遗漏跨工具/跨账号上下文交接、Workstream 增量 Delta、突发撞额度离线救援、原文溯源、MCP 工具与生命周期 Hook 自动感知能力。

**Architecture:**
- `events.jsonl` 保持唯一事件真相源（仅写轻量索引，维持 `MAX_FIELD=4000`）；
- 新增 `lib/baton_transcripts.py` 提供纯只读 9 工具本地会话 Adapter、Canonical IR、清洗预算引擎与显式损耗统计；
- 完整交接包落盘至 `<project>/.agent-baton/handoffs/<handoff_id>/`（`HANDOFF.md` + `bundle.json` + `transcript.jsonl`）与 `<project>/.agent-baton/workstreams.json`，彻底消除 4000 字符静默截断；
- 扩展 `lib/baton_core.py`、`bin/baton`、`lib/baton_mcp.py` 及 `hooks/*`，保持 100% 向后兼容。

**Tech Stack:** Python 3.11+ 标准库（`sqlite3`、`json`、`re`、`pathlib`、`hashlib`、`urllib.parse`、`tempfile`）、POSIX shell hooks、`unittest` / `pytest`。

**Spec:** `docs/superpowers/specs/2026-11-27-cross-tool-context-handoff-design.md`

---

## Global Constraints

- 零第三方 Python 运行时依赖。
- 9 个外部工具的本地存储目录**严格只读**（SQLite 必须使用 `mode=ro` URI，遇锁复制临时快照后只读查询并清理）。
- 所有测试使用 `tempfile.TemporaryDirectory` + 环境变量覆盖（`CLAUDE_CONFIG_DIR`、`CODEX_HOME`、`ANTIGRAVITY_HOME`、`OPENCODE_DATA_HOME`、`ALMA_DATA_DIR`、`OPENBOT_DATA_DIR`、`GROK_HOME`、`PI_HOME`、`OMP_HOME`），**绝不读写用户真实工具目录**。
- `.agent-baton/handoffs/` 权限 `0700`、内部文件 `0600`，永不进入 Git 与 Obsidian 复盘。
- 现有全部 181+ 测试与既有 CLI 参数保持 100% 兼容。
- 仍遵守本地 checkpoint → 用户验收 → `USER_APPROVED=1` 五段式正式发版纪律。

---

## Review Focus

- **静默截断防回归**：验证 >20,000 字符的 `--context` 与长会话在 `HANDOFF.md` / `transcript.jsonl` 中完整无截断，同时 `events.jsonl` 索引仍符合 `validate_event`。
- **同工具切账号兼容**：验证 `same tool + different session` 或 `different account` 或 `--allow-same-tool` 可认领并过户租约，且 `same tool + no session + no allow-same-tool` 维持原有防自认领测试通过。
- **SQLite 只读锁回退**：模拟运行中客户端持有 SQLite 写锁时，Adapter 自动走临时快照降级且不残留临时文件。
- **树形会话裁剪**：Pi / OMP 含分支回退时，严格沿活跃叶节点 `parentId` 链路输出，不混入已废弃分支。
- **敏感脱敏完整性**：验证 `Bearer`、JWT、`sk-`、`ghp_`、PEM 私钥在 Bundle 与 `transcript` 输出中 100% 脱敏且保留上下文长度。
- **大文件与坏行保护**：单行超限或 JSON 损坏时跳过并准确记录到 `loss_accounting`，不抛未捕获异常、不 OOM。
- **Hook 绝不阻塞**：`session-context.sh`、`antigravity-baton-hook.py` 与 `hooks/codex/*.sh` 在异常或超时情况下一律安全退出 `0`。

---

## File Structure

- Create: `lib/baton_transcripts.py` — Canonical IR、脱敏器、9 大工具只读 Adapter、清洗预算引擎、损耗账本与原文检索。
- Modify: `lib/baton_core.py` — `redact_unbounded`、无截断 Handoff Bundle 读写、`workstreams.json` 谱系与 Delta、`pickup` 同工具跨会话/账号支持、`resume`（含 `--rescue` 离线救援）、`transcript_query`、`project_status`/`PROGRESS.md`/`current.md` 待交接展示、`doctor` Bundle 校验。
- Modify: `bin/baton` — 新增 `sessions`、`resume`、`transcript` 子命令，扩展 `handoff` / `pickup` 参数与输出。
- Modify: `lib/baton_mcp.py` — 补全 `handoff` / `pickup` 参数，新增 `sessions` / `resume` / `transcript` Tools 与 `baton://handoffs` Resource，更新 `handoff-template` Prompt。
- Modify: `hooks/session-context.sh`、`hooks/antigravity-baton-hook.py`、`hooks/codex/pre_compact.sh`、`hooks/codex/stop.sh`、`hooks/codex/session_end.sh` — 启动自动展示待交接包/断联救援提示，生命周期节点落轻量锚点。
- Modify: `docs/runbooks/handoff.md`、`docs/runbooks/session-start.md`、`template/AGENTS.md`、`PROTOCOL.md`、`README.md` — 更新文档与按需运行手册。
- Create: `tests/test_transcripts.py` — 9 大工具只读 Adapter、路径/worktree 匹配、树形回溯、脱敏、预算与损耗账本测试。
- Create: `tests/test_handoff_bundle.py` — 无截断 Bundle、同工具切账号认领与租约过户、Workstream 多跳 Delta、断联离线救援、`transcript` 原文检索、CLI/MCP/Hook 端到端测试。

---

### Task 1: Canonical IR、无截断脱敏器与 9 工具 Adapter 框架

**Files:**
- Create: `lib/baton_transcripts.py`
- Test: `tests/test_transcripts.py`

**Interfaces:**
- `redact_unbounded(text: str) -> str`
- `SessionDescriptor`（`tool`, `session_id`, `cwd`, `title`, `updated_at`, `source_path`, `match_kind`, `turn_count`, `extra`）
- `CanonicalTurn` / `CanonicalToolCall` / `LossAccounting` / `CanonicalTranscript`
- `normalize_path(p)`、`match_project_path(session_cwd, project_root, worktree_roots)`
- `sqlite_readonly(path)`（含 WAL 锁回退临时快照上下文管理器）
- `discover_sessions(project_root, tools=None, all_projects=False, limit=20)`
- `load_transcript(tool, session_id_or_path, project_root=None, *, since_compact=False, before_user=None, last_n=None)`

- [ ] **Step 1: 编写基础框架与安全单测（RED）**
  在 `tests/test_transcripts.py` 覆盖：
  - `redact_unbounded` 对 `sk-`、`Bearer`、JWT、`ghp_`、PEM 私钥脱敏，且 25,000 字符普通文本不截断；
  - 精确路径、子目录、sibling worktree 匹配优先级；
  - SQLite 只读连接不创建/修改目标文件，遇锁走临时快照并清理临时目录；
  - 单行超限（>1MB）与坏 JSON 行跳过并计入 `loss_accounting`。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_transcripts.py -q`
- [ ] **Step 3: 实现 `lib/baton_transcripts.py` 基础层与注册表**
  实现 Canonical 数据结构、无截断脱敏器、流式 JSONL 读取、SQLite 只读封装、Adapter 基类与注册表（启动断言 9 个 slug 齐全）。
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_transcripts.py -q`

---

### Task 2: 实现 5 个 JSONL 类工具只读 Adapter（Claude Code / Codex / Grok / Pi / OMP）

**Files:**
- Modify: `lib/baton_transcripts.py`
- Test: `tests/test_transcripts.py`

**Details:**
- **Claude Code (`claude`)**：扫描 `$CLAUDE_CONFIG_DIR/projects/**/*.jsonl`（兼容 `~/.claude`），解析 `user`/`assistant`/`toolUseResult`，过滤 `api-request*`/`attachment`，识别 compaction 边界。
- **Codex (`codex`)**：扫描 `$CODEX_HOME/sessions/**/*.jsonl`，解析 `session_meta`、`response_item`、`turn_context`、`event_msg`（含 `turn_aborted` 标记 `source_aborted=True`）。
- **Grok (`grok`)**：读取 `$GROK_HOME/sessions/session_search.sqlite` 索引 + `<encoded-cwd>/<id>/{chat_history.jsonl,summary.json,prompt_context.json,updates.jsonl}`；加密思考块 `encrypted_content` 计入 `loss_accounting.encrypted_reasoning_blocks`。
- **Pi (`pi`)** & **OMP (`omp`)**：共用树形 JSONL 回溯器（从最后有效叶节点沿 `parentId` 还原主干，剔除被放弃分支），识别 `compaction` 锚点与 `toolCall`/`toolResult`；OMP 额外只读查询 `$OMP_HOME/agent/history.db` 补充 `session_titles` 与 `session_recaps`。

- [ ] **Step 1: 为 5 个工具分别编写贴合真实 Schema 的 fixture 与失败测试（RED）**
  覆盖：发现、项目匹配、用户/助手消息、失败 tool call 保留、Pi/OMP 分支回溯、Grok 加密块损耗统计、Codex `turn_aborted` 识别、只读零修改断言。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_transcripts.py -q`
- [ ] **Step 3: 实现 5 个 JSONL Adapter**
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_transcripts.py -q`

---

### Task 3: 实现 4 个 SQLite 类工具只读 Adapter（Antigravity / OpenCode / Alma / OpenBot）

**Files:**
- Modify: `lib/baton_transcripts.py`
- Test: `tests/test_transcripts.py`

**Details:**
- **Antigravity (`antigravity`)**：只读 `$ANTIGRAVITY_HOME/conversation_summaries.db` 的 `conversation_summaries` + `conversations_fts`（`user_body`/`agent_body`），解析 `workspace_uris` 中的 `file://` 路径，可选索引 `brain/<id>/` 产物文件名。
- **OpenCode (`opencode`)**：只读 `$OPENCODE_DATA_HOME/opencode.db` 的 `session` + `message` + `part` + `todo`，从 `data` JSON 解析文本、工具调用及错误状态，对缺失或旧表结构安全降级。
- **Alma (`alma`)**：只读 `$ALMA_DATA_DIR/chat_threads.db` 的 `workspaces` JOIN `chat_threads` + `chat_messages`（解析 `parts` 中的 `text` 与 `tool-*`，过滤 `reasoning` 计入损耗），附带读取 `thread_briefs.brief` 与关联 `agent_handoffs.packet`。
- **OpenBot (`openbot`)**：只读 `$OPENBOT_DATA_DIR/openbot.db` 的 `projection_agents`（解析 `agent_json.workspacePath`）JOIN `projection_threads` + `projection_thread_messages`（区分 `user`/`final_answer`/`commentary`/`plan`/`question_prompt`）+ `projection_turns` + `projection_provider_sessions` 血缘引用。

- [ ] **Step 1: 为 4 个 SQLite 工具构建最小真实 Schema 内存/临时 DB fixture 与失败测试（RED）**
  覆盖：发现、workspace/URI 匹配、消息与失败工具提取、Alma `thread_briefs`/`agent_handoffs` 附加、OpenBot `item_type` 分类与 provider 血缘、只读零写校验。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_transcripts.py -q`
- [ ] **Step 3: 实现 4 个 SQLite Adapter**
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_transcripts.py -q`

---

### Task 4: 清洗预算引擎、切点切片与 `transcript` 检索引擎

**Files:**
- Modify: `lib/baton_transcripts.py`
- Test: `tests/test_transcripts.py`

**Interfaces:**
- `BUDGET_PRESETS = {"minimal", "standard", "verbose", "full"}`
- `distill_transcript(transcript: CanonicalTranscript, *, budget="standard", since_compact=False, before_user=None, last_n=None) -> Dict[str, Any]`
  返回：`user_spine`（全量用户核心指令）、`failures`（所有失败工具调用与报错）、`touched_files`、`recent_turns`、`loss_accounting`、`recap`（若有 Alma/OMP/Grok 原生摘要）。
- `query_transcript(transcript_jsonl_path, *, search=None, turn_range=None, tail=None, user_only=False, failures_only=False) -> List[Dict[str, Any]]`

- [ ] **Step 1: 编写清洗预算、切片与检索测试（RED）**
  覆盖：4 档预算行数/轮次控制、`--since-compact` 只取压缩后轮次、`--before-user N` 截断在第 N 条用户消息前、全量用户指令与失败调用不被裁掉、关键词与轮次区间精确溯源。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_transcripts.py -q`
- [ ] **Step 3: 实现清洗引擎与检索函数**
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_transcripts.py -q`

---

### Task 5: 核心存储升级 — 无截断 Handoff Bundle、同工具切账号与 Workstream Delta

**Files:**
- Modify: `lib/baton_core.py`
- Test: `tests/test_handoff_bundle.py`

**Interfaces:**
- `Store.handoff(...)`：扩展可选参数 `account`, `workstream`, `from_session`, `attach_transcript`, `budget`, `since_compact`, `before_user`, `last_n`, `goal`, `completed`, `breakpoint`, `decisions`, `next_steps`, `verification`, `constraints`, `rollback`, `mode="handoff"`；自动采集 L0+L1+L2，落盘 `.agent-baton/handoffs/<id>/{HANDOFF.md,bundle.json,transcript.jsonl}`（`0700`/`0600`），写入 `workstreams.json`，并在 `events.jsonl` 写入轻量索引事件（带 `bundle_path`、`bundle_sha256`、`workstream`、`from_account`、`mode`）。
- `Store.pickup(...)`：扩展 `account=None`, `allow_same_tool=False`, `handoff_id=None`；修正自认领逻辑（仅拦同一 `source_session`；无 session 时兼容旧行为，除非不同 `account` 或 `allow_same_tool=True`）；自动过户活跃租约并推进 `workstreams.json` cursor。
- `Store.resume(...)`：统一接力与 `--rescue` 离线救援入口；自动计算回归 Delta；无 pending handoff 时检测近 24h 内本机 9 工具活跃会话并给出救援建议。
- `Store.transcript(...)`：按 `handoff_id` 代理查询 `transcript.jsonl`。
- `Store.project_status()` / `render_progress_md()` / `write_project_view()`：增加 `pending_handoffs` 与 `## 🤝 Pending Handoffs` 渲染。
- `Store.doctor()`：增加 `handoffs/` 目录权限、`bundle.json` SHA256 校验与 `--security` 脱敏巡检。

- [ ] **Step 1: 编写 Bundle、切账号、Delta、离线救援与兼容测试（RED）**
  在 `tests/test_handoff_bundle.py` 覆盖：
  - 超 20,000 字符上下文完整保存无截断 + 权限 `0700`/`0600` + `events.jsonl` 仍合法；
  - 同工具切账号（`claude/s1/acct-a` → `claude/s2/acct-b`）认领成功 + 活跃租约自动转移；
  - 旧场景兼容性（同工具无 session 无 account 仍拦截自认领）；
  - 多跳 Workstream（`claude(acct-a) → codex → alma → claude(acct-a)`）增量 Delta 计算准确；
  - 突发断联 `resume(rescue=True)` 离线捞取本地会话生成救援包并输出 `HANDOFF.md`；
  - `project_status` 与 `PROGRESS.md` 展示 `pending_handoffs`；
  - `git status` / `checkpoint` / `sync-git` 确认 `.agent-baton/handoffs/` 与 `workstreams.json` 绝不进入 Git 暂存区。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_handoff_bundle.py -q`
- [ ] **Step 3: 实现 `lib/baton_core.py` 升级**
- [ ] **Step 4: 运行新旧单测确认 GREEN**
  Run: `pytest tests/test_handoff_bundle.py tests/test_core.py tests/test_review_fixes.py -q`

---

### Task 6: CLI 子命令（`sessions` / `handoff` / `pickup` / `resume` / `transcript`）

**Files:**
- Modify: `bin/baton`
- Test: `tests/test_handoff_bundle.py`

**Interfaces:**
- `baton sessions [project] [--tool T] [--all-projects] [--limit N] [--json]`
- `baton handoff ...`（支持结构化 L2 参数、`--account`、`--workstream`、`--from-session`、`--budget`、`--since-compact`、`--before-user`、`--last`、`--no-transcript`，输出缺项告警与 `HANDOFF.md` 路径）
- `baton pickup ...`（新增 `--account`、`--allow-same-tool`、`--handoff-id`，展示 `HANDOFF.md` 路径与损耗提示）
- `baton resume [project] --tool T [--account A] [--session S] [--workstream W] [--handoff-id ID] [--rescue] [--from SRC] [--from-session SID] [--budget B] [--since-compact] [--before-user N] [--no-accept] [--json]`
- `baton transcript <handoff_id> [--project P] [--search Q] [--turn A..B] [--tail N] [--user-only] [--failures] [--json]`

- [ ] **Step 1: 编写 CLI 端到端测试（RED）**
  覆盖 `sessions`、`handoff`（含长 `@file` 与缺项提醒）、`resume`（常规 + `--rescue` + 自动救援提示）、`pickup --allow-same-tool`、`transcript --search/--failures/--user-only`。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_handoff_bundle.py -k cli -q`
- [ ] **Step 3: 实现 `bin/baton` 命令行解析与人类可读/JSON 渲染**
- [ ] **Step 4: 运行 CLI 测试与旧 `test_cli.py` 确认 GREEN**
  Run: `pytest tests/test_handoff_bundle.py tests/test_cli.py -q`

---

### Task 7: MCP Server 全面补齐与扩展

**Files:**
- Modify: `lib/baton_mcp.py`
- Test: `tests/test_mcp.py`

**Interfaces:**
- 升级 Tools：`handoff`、`pickup` 参数与核心对齐；
- 新增 Tools：`sessions`、`resume`、`transcript`；
- 新增 Resource：`baton://handoffs`；
- 升级 Prompt：`handoff-template`。

- [ ] **Step 1: 在 `tests/test_mcp.py` 编写新增/升级 MCP 工具与资源测试（RED）**
  验证：`tools/list` 含新工具、`handoff` 传完整 L2/context/files、`resume`（常规与 rescue）、`sessions`、`transcript` 检索、`baton://handoffs` 资源且不泄露 private/secret。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_mcp.py -q`
- [ ] **Step 3: 实现 `lib/baton_mcp.py` 扩展**
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_mcp.py -q`

---

### Task 8: 启动 Hook 自动感知与生命周期断点锚点

**Files:**
- Modify: `hooks/session-context.sh`
- Modify: `hooks/antigravity-baton-hook.py`
- Modify: `hooks/codex/pre_compact.sh`
- Modify: `hooks/codex/stop.sh`
- Modify: `hooks/codex/session_end.sh`
- Test: `tests/test_lifecycle_hooks.py`

**Details:**
- `hooks/session-context.sh` 与 `hooks/antigravity-baton-hook.py`：在 `[租约与状态]` 后、`[活跃记忆]` 前优先注入 `[待接力任务 (Pending Handoffs)]`（避免 4000 字截断把交接包砍掉）；无 pending handoff 但探测到近 24h 活跃会话 + 脏工作区/未闭租约时注入救援提示；任何异常一律 `exit 0`。
- `hooks/codex/{pre_compact,stop,session_end}.sh`：记录轻量锚点 `.agent-baton/last-anchor.json`（含 `tool`/`event`/`ts`/`git_head`/`dirty_count`），保持非阻塞与原有输出兼容。

- [ ] **Step 1: 在 `tests/test_lifecycle_hooks.py` 编写 Hook 注入与锚点测试（RED）**
  覆盖：存在 pending handoff 时 `session-context.sh` 与 `antigravity-baton-hook.py` 输出包含交接 ID 与 `baton resume` 指令；`pre_compact.sh`/`stop.sh`/`session_end.sh` 写入 `last-anchor.json` 且退出码为 0。
- [ ] **Step 2: 运行单测确认 RED**
  Run: `pytest tests/test_lifecycle_hooks.py -q`
- [ ] **Step 3: 更新 5 个 Hook 脚本**
- [ ] **Step 4: 运行单测确认 GREEN**
  Run: `pytest tests/test_lifecycle_hooks.py -q`

---

### Task 9: 评测场景、文档更新与全量验证

**Files:**
- Modify: `bin/baton-eval`
- Modify: `docs/runbooks/handoff.md`
- Modify: `docs/runbooks/session-start.md`
- Modify: `template/AGENTS.md`
- Modify: `PROTOCOL.md`
- Modify: `README.md`
- Test: `tests/test_eval.py` + 全量 `pytest`

- [ ] **Step 1: 在 `bin/baton-eval` 增加 2 个端到端评测场景**
  - 同工具切账号交接（无截断 + 租约转移）；
  - 突发撞额度离线救援 + 原文按需检索。
- [ ] **Step 2: 更新 `docs/runbooks/handoff.md`、`session-start.md`、`template/AGENTS.md`、`PROTOCOL.md`、`README.md`**
  补充 9 工具覆盖清单、主动交接与 `baton resume --rescue` 流程、`baton transcript` 原文溯源命令。
- [ ] **Step 3: 运行全量测试、eval 评测与本机只读烟雾测试**
  - `pytest -q`（全量测试通过，0 失败）
  - `bin/baton-eval --json`（全部场景通过）
  - 本机只读实测：`bin/baton sessions .` 验证真实读取本机 9 工具不报错、不改任何工具文件。
- [ ] **Step 4: 按 Baton 协议打本地 WIP checkpoint 并释放租约，等待用户验收后决定正式五段式发版**

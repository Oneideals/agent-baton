# Agent Baton 跨工具/跨账号零遗漏上下文交接与离线救援设计

日期：2026-11-27

## 1. 背景与意图

在多 AI 编程客户端与多账号高频切换的实际开发中，最核心的痛点是**账号额度耗尽或工具切换导致的上下文断层**：

- 同一工具切账号（如 Claude Code 账号 A → Claude Code 账号 B，Codex 账号 A → 账号 B）；
- 跨工具接力（如 Claude Code → Codex → Alma → OpenBot → Grok → Pi → OMP → Antigravity → OpenCode，或中途再切回原工具）；
- **突发断联**：账号额度突然触顶，原会话甚至来不及执行任何总结命令就直接中断。

当前 `agent-baton` 虽然已有 `handoff` / `pickup`、租约、checkpoint 与长期记忆，但对照“换账号/换工具上下文不丢不遗漏、进度可接上、开发不中断”的目标，存在 5 个结构性缺口：

1. **同工具切账号被自认领拦截**：`lib/baton_core.py` 的 `pickup(..., accept=True)` 按 `tool` 名称判重，Claude 账号 B 无法认领 Claude 账号 A 的交接信封。
2. **4000 字符静默截断**：`MAX_FIELD = 4000` 与 `redact()` 对所有事件字段做 `[:MAX_FIELD]` 截断且无告警，任何详尽上下文塞进 `handoff --context` 都会丢失尾部。
3. **不采集各工具本地原始会话**：本机 9 大主力工具的完整会话均已持久化在磁盘，但 `baton` 完全没有利用，一旦原账号突然撞额度就无法离线捞取现场。
4. **缺少跨多次切换的 Workstream 谱系与 Delta**：连续多次切换（A → B → C → A）时没有工作流游标，要么漏掉中间步骤，要么反复灌入过期废话。
5. **新会话启动无自动感知，MCP 与生命周期 Hook 未打通**：`project_status`、`PROGRESS.md`、`session-context.sh`、`antigravity-baton-hook.py` 都不展示待交接包或断联救援提示；`lib/baton_mcp.py` 缺失 `context`/`files`/`session` 参数与会话检索能力。

本设计的目标是将 `agent-baton` 升级为**平台无关、只读安全、零外部依赖的跨工具/跨账号上下文接力层**：
- **覆盖全部 9 大本机主力工具**：Claude Code、Codex、Antigravity、OpenCode、Alma、OpenBot、Grok、Pi、OMP；
- **主动交接 + 断联离线救援双通道**：原账号能配合时打包最完整进度，原账号突然撞额度断掉时也能从本地磁盘无损捞回现场；
- **摘要秒开工 + 原文按需零遗漏溯源**：首轮注入高信噪比结构化简报，全量清洗后会话流落盘可查，绝不静默截断。

---

## 2. 行业标杆复核与设计借鉴

设计前横向复核了本机知识库（`BATON记忆工具使用指南`、Cockpit Tools、Memmy）与全网同类开源项目/规范，提炼出 4 类路线并吸取各自长板：

| 对比维度 | 标杆项目/规范 | 借鉴并吸收到本设计的核心点 | 明确不采纳的部分 |
| --- | --- | --- | --- |
| **存储写入策略** | `akitaonrails/ai-memory`、`Unified Agent Session Spec` | 对各工具本地存储**严格只读**，不反向写入客户端私有 DB/JSONL；原生会话留在原工具，`baton` 维护统一中间表示与工作流账本 | 不采纳 `casr`/`showagent` 直接篡改目标客户端私有 DB 的硬转换主路线（OpenCode 2.x、Antigravity、Alma、OpenBot 等均无法安全写回，且抗上游升级脆弱） |
| **多次切换连续性** | `akitaonrails/ai-memory`、`oh-my-pi #1602` | 引入 **Workstream（工作流谱系）+ Cursor 增量 Delta**，A→B→C→A 串联完整链路，切回或续接时精准计算增量 | 不引入独立云服务或后台守护进程 |
| **高信噪比清洗** | `wilbeibi/catchup`、`yigitkonur/cli-continues` | **100% 保留用户原始指令与纠偏 + 失败工具调用与报错堆栈**；折叠成功读取类工具为文件清单；提供 `minimal`/`standard`/`verbose`/`full` 4 档预算与 `--since-compact` 切片 | 不在首轮把几百 KB 原始工具 stdout 整包灌入上下文 |
| **零静默丢失与事实分离** | `Unified Agent Session Spec`、知识库 `Memmy` | **显式 Loss Accounting（损耗统计）**，记录跳过条目、加密思考块、未完成 tool call；简报明确区分**【客观已验证事实】**与**【任务进度/判断演变】** | 彻底废除 `handoff` 上下文走 `MAX_FIELD=4000` 静默截断 |
| **多账号定位与切点切片** | `aytzey/showagent`、`yagyaanshK/context-bridge`、Cockpit Tools | 按 `session_id` 而非仅 `tool` 判重，支持 `--account` 标识与 `--before-user N` / `--last N` 切点；与 Cockpit Tools 职责解耦（切号管凭证，baton 管上下文与代码现场） | 不在 baton 中托管或注入任何云端 OAuth Token / Cookie |

---

## 3. 本机 9 大主力工具本地存储实测清单（只读 Adapter 规格）

全部 9 个工具均已在本机实测验证，均可仅用 Python 3 标准库（`json` + `sqlite3` `file:...?mode=ro&immutable=0` 只读模式）解析，**零第三方依赖**。所有根路径均支持环境变量覆盖以便单测隔离与自定义安装目录。

| # | Tool Slug | 默认本地路径（环境变量覆盖） | 存储格式 | 项目/工作区匹配依据 | 核心抽取内容与特殊处理 |
| --- | --- | --- | --- | --- | --- |
| 1 | `claude` | `~/.claude/projects/<encoded>/*.jsonl` + `~/.claude/history.jsonl` (`CLAUDE_CONFIG_DIR`) | JSONL | 记录内 `cwd`、`gitBranch`、`sessionId` | `type in ("user","assistant")` 消息、`toolUseResult`、错误标记；跳过 `api-request*` / `attachment` 系统噪音；支持识别 compaction 边界 |
| 2 | `codex` | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (`CODEX_HOME`) | JSONL | `session_meta.cwd`、`id`、`git` | `response_item` 对话与工具调用、`turn_context`、`event_msg`（含 `turn_aborted` 检测异常中断） |
| 3 | `antigravity` | `~/.gemini/antigravity-cli/conversation_summaries.db` + `brain/<id>/` (`ANTIGRAVITY_HOME`) | SQLite | `conversation_summaries.workspace_uris`（解析 `file://` URI） | 直接读取 `conversations_fts` 的 `user_body` / `agent_body` 与 `conversation_summaries.title/preview/raw_summary`（无需解码私有 protobuf），可选附带 `brain/<id>` 产物索引 |
| 4 | `opencode` | `~/.local/share/opencode/opencode.db` (`OPENCODE_DATA_HOME`) | SQLite | `session.directory` / `session.path` | 优先探测 2.x/现行表 `session` + `message` + `part` + `todo`（JSON `data` 列）；兼容旧版表缺失时降级跳过并记录 loss |
| 5 | `alma` | `~/Library/Application Support/alma/chat_threads.db` (`ALMA_DATA_DIR`) | SQLite | `workspaces.path` JOIN `chat_threads.workspace_id` | 解析 `chat_messages.message`（JSON `role` + `parts`：`text` / `tool-Bash` / `tool-Edit` / `tool-Write` / `tool-Read` 等，过滤 `reasoning`）；顺带读取 `thread_briefs.brief` 与 `agent_handoffs.packet`（`goal`/`constraints`/`deliverable`/`acceptanceCriteria`/`artifactRefs`） |
| 6 | `openbot` | `~/Library/Application Support/OpenBot/openbot.db` (`OPENBOT_DATA_DIR`) | SQLite | `projection_agents.agent_json.workspacePath` JOIN `projection_threads`；并参考 `projection_provider_sessions` | 读取 `projection_thread_messages`（区分 `user` 与 `assistant` 的 `final_answer`/`commentary`/`plan`/`question_prompt`）及 `projection_turns`、`projection_thread_activities`；若检测到关联的外部 provider session（如 `opencode`/`omp`/`hermes`）在元数据中记录血缘引用 |
| 7 | `grok` | `~/.grok/sessions/session_search.sqlite` + `<url-encoded-cwd>/<session_id>/{chat_history.jsonl,summary.json,prompt_context.json,updates.jsonl}` (`GROK_HOME`) | SQLite + JSONL | `session_docs.cwd` 或 `prompt_context.json.working_directory` 或目录 URL 解码 | 以 `chat_history.jsonl` 为主读取 `user`/`assistant`/tool 记录（显式记录被跳过的 `encrypted_content` 思考块到 loss accounting），辅以 `summary.json.session_summary` 和 `updates.jsonl` 中的末轮未落盘增量 |
| 8 | `pi` | `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl` (`PI_HOME`) | JSONL（树形） | 首行 `type="session"` 的 `cwd` 与 `id` | **沿活跃叶节点回溯 `parentId` 链**剔除已放弃分支；提取 `type="message"`（`user`/`assistant`/`toolResult`、`text`/`toolCall`）与 `type="compaction"` 压缩锚点、`context_edit` |
| 9 | `omp` | `~/.omp/agent/sessions/<encoded-cwd>/*.jsonl` + `~/.omp/agent/history.db` (`OMP_HOME`) | JSONL（树形）+ SQLite | 首行 `type="session"` 的 `cwd` 与 `id`；`history.db.session_recaps.cwd` | 复用树形 `parentId` 回溯器；提取 `message`（`user`/`assistant`/`toolResult`、`text`/`toolCall`）、`title`、`custom_message`，并附加 `history.db` 中对应的 `session_recaps` 与 `session_titles` |

### 3.1 路径匹配与 Worktree 兼容规则
- 规范化所有路径：`Path.expanduser().resolve()`，去除末尾 `/`；兼容 `file://` URI 与 URL 编码目录名。
- 匹配策略（按优先级排序）：
  1. **精确匹配**：`session.cwd == project_root`；
  2. **子目录匹配**：`session.cwd` 位于 `project_root` 内部；
  3. **同仓库 Worktree 匹配**：当 `project_root` 处于 git worktree 时，通过 `git worktree list --porcelain` 识别同仓库兄弟 worktree，标记 `match_kind = "sibling_worktree"`（低优先级但可见）。
- **只读与锁安全**：打开正在运行客户端的 SQLite（如 Alma、OpenBot、Antigravity、OpenCode）时，使用 `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.5)`；若遇 `OperationalError: database is locked`（WAL 瞬时写锁），回退复制到临时只读快照（主文件 + `-wal`/`-shm` 若存在）再查询并立即清理临时文件，确保**永不阻塞原工具、永不因锁失败**。

---

## 4. 核心架构：三层融合 Handoff Bundle + Workstream 账本

```text
<project>/.agent-baton/
├── events.jsonl                     # 唯一事件真相源(轻量索引事件: handoff / pickup / rescue)
├── current.md                       # 现有只读投影(扩展展示 pending handoffs)
├── workstreams.json                 # 项目内跨工具工作流谱系与游标(0600)
└── handoffs/                        # 权限 0700 (全部在 BATON_META_PATHS 内,永不进 Git)
    └── <handoff_id>/
        ├── HANDOFF.md               # 给下一任 Agent 直读的结构化简报(无 4000 字截断)
        ├── bundle.json              # 机器可读全量快照 + 校验和 + 显式 Loss Accounting
        └── transcript.jsonl         # 脱敏后的规范化完整对话流(按需搜索/翻页/溯源)
```

### 4.1 三层上下文模型（L0 + L1 + L2）

1. **L0 — 本地原始会话归档（Canonical IR，`transcript.jsonl`）**
   - 统一消息结构：
     ```json
     {
       "turn": 12,
       "role": "user | assistant | tool | system",
       "ts": "2026-11-27T09:10:00Z",
       "tool_source": "claude",
       "text": "脱敏但不截断的正文",
       "is_compaction": false,
       "tool_calls": [
         {
           "id": "call_1",
           "name": "Bash",
           "input_summary": "pytest tests/test_core.py",
           "files": ["lib/baton_core.py"],
           "status": "ok | error | dangling",
           "exit_code": 1,
           "error_excerpt": "AssertionError: ..."
         }
       ]
     }
     ```
   - **损耗账本（`loss_accounting`）**：记录 `skipped_lines`、`encrypted_reasoning_blocks`、`omitted_attachments`、`dangling_tool_calls`、`truncated_tool_outputs`、`source_aborted`（是否检测到异常中断），显式写入 `bundle.json` 与 `HANDOFF.md`。

2. **L1 — 客观开发现场（自动采集，零依赖模型记忆）**
   - Git 事实：`branch`、`head`、`upstream`、dirty 文件列表、`git diff --stat`、未推送 WIP checkpoints 列表（来自 `Store.list_checkpoints`）；
   - Baton 事实：活跃租约、过期未收尾租约、全部 `[TODO]` open issues、本项目最近相关 active memories（top 8）；
   - 源会话客观活动：涉及读/写/修改的文件集合、所有失败命令及其退出码与关键错误尾行。

3. **L2 — 任务进度契约（主观进度与判断演变）**
   - 结构化槽位（对齐 `docs/runbooks/handoff.md` 与 Alma `agent_handoffs`）：
     - `goal`：当前开发目标；
     - `completed`：已完成项清单；
     - `breakpoint`：精确断点（正在改哪个文件:行号、卡在什么问题）；
     - `decisions_and_dead_ends`：关键决策与**已排除的弯路**（含判断标准演变）；
     - `next_steps`：接手后第一步到第三步的精确动作；
     - `verification`：已跑/待跑的验证命令与结果；
     - `constraints` & `rollback`：硬约束与回滚锚点（checkpoint SHA）。
   - 主动 `baton handoff` 时支持通过 `--goal`、`--done`、`--breakpoint`、`--decision`、`--next`、`--verification`、`--constraint`、`--rollback`、`--context @file` 传入；若缺关键槽位（如 `next_steps` 或 `breakpoint`），打印**非阻断缺项告警**并在 `HANDOFF.md` 标出 `[未显式填写，请结合下方最近对话确认]`。
   - 突发断联 `--rescue` 模式下 L2 槽位为空，自动降级依靠 L1 + L0 末轮对话与失败工具记录补齐现场，并醒目标注 `MODE: RESCUE (原会话未主动交接)`。

### 4.2 `HANDOFF.md` 简报结构（事实与意图分离，可控预算）

简报渲染严格分为 6 个固定区块，顶部带不可信历史边界声明：
1. **交接元信息 & 损耗声明**：`handoff_id`、模式（`HANDOFF` / `RESCUE`）、`workstream`、来源（`tool / account / session_id / transcript_path`）、目标、是否异常中断、`loss_accounting` 摘要；
2. **一、任务进度与判断演变（L2 Intent）**：目标、已完成、精确断点、决策与已排除弯路、下一步精确动作、约束与回滚点；
3. **二、客观开发现场（L1 Verified Facts）**：Git 分支/HEAD/未提交改动/未推 checkpoints、活跃租约、Open Issues、相关长期记忆；
4. **三、全部用户指令与中途纠偏（L0 User Spine）**：按时间顺序保留该工作流/切片内全部用户核心指令，杜绝漏掉早期要求；
5. **四、失败记录与踩坑轨迹（L0 Failures）**：所有失败命令/报错工具调用，防止新账号重踩坑；
6. **五、中断前最近对话（L0 Recent Tail）+ 溯源命令**：按预设档位（`minimal`/`standard`/`verbose`/`full`）渲染最近 N 轮对话，文末给出精确回查命令：
   `baton transcript <handoff_id> --search <词> | --turn <a..b> | --user-only | --failures`

### 4.3 跨多次切换的 Workstream 与增量 Delta

```json
{
  "workstreams": {
    "default": {
      "updated_at": "2026-11-27T09:30:00Z",
      "chain": [
        {
          "handoff_id": "a1b2c3d4",
          "mode": "handoff",
          "from_tool": "claude",
          "from_account": "acct-a",
          "from_session": "s1",
          "source_transcript": "/Users/.../f8bc.jsonl",
          "source_turn_end": 42,
          "git_head": "c146e39...",
          "created_at": "2026-11-27T09:00:00Z",
          "accepted_by": {"tool": "codex", "account": "acct-1", "session": "s2", "ts": "..."}
        }
      ],
      "tool_cursors": {
        "claude:acct-a": {"last_handoff_id": "a1b2c3d4", "last_ts": "..."},
        "codex:acct-1": {"last_handoff_id": "e5f6g7h8", "last_ts": "..."}
      }
    }
  }
}
```

- 当新会话认领交接或回到旧工具继续时，`baton resume` 查 `tool_cursors`：
  - **首次接手的新账号/新工具**：加载完整 `HANDOFF.md`；
  - **回到曾参与过该 workstream 的旧工具/会话**：除最新 `HANDOFF.md` 外，额外生成「**离开期间 Delta 摘要**」（列出 `last_handoff_id` 之后链上新增的所有交接、新增 commits/files、已关闭/新开 issues），避免重复灌入旧上下文，同时确保零遗漏。

---

## 5. 关键机制修正与接口设计

### 5.1 修复同工具切账号自认领拦截

修改 `Store.pickup()`（[lib/baton_core.py:851](/Users/jerrycheng/Documents/Infra/agent-baton/lib/baton_core.py:851)）：
- 保留定向路由语义：`to_tool == "any"` 所有工具可见；`to_tool == "codex"` 仅目标工具（及发起方自查）可见；
- **自认领判定升级**：
  - 若信封记录了非空 `source_session`（`session_id`），且调用方传入了 `session_id`：仅当 `source_session == caller_session` 时禁止自认领；**不同 session（同工具换账号或开新窗口）允许认领**；
  - 若信封与调用方都未传 `session_id` 且未显式指定 `--allow-same-tool` / 不同 `--account`：保持原有防误操作兼容（向后兼容现有 `test_directed_handoff_invisible_to_third_party_and_self_accept_blocked` 测试！）；
  - 传入 `--account <name>` 不同或 `--allow-same-tool` 或不同 `--session` 时放行，并自动完成原活跃租约的 `abort → start` 所有权转移。

### 5.2 安全脱敏但不截断上下文

- 保留 `lib/baton_core.py` 中 `events.jsonl` 的 `MAX_FIELD = 4000` 约束（保障事件流轻量紧凑）；
- 新增 `redact_unbounded(text: str) -> str` 专用于 Bundle 文件（`HANDOFF.md` / `bundle.json` / `transcript.jsonl`）：
  - 扩充脱敏正则：覆盖现有 `SECRET_RE` + `Bearer <jwt/token>` + `ghp_/gho_/github_pat_` + `xox[baprs]-` + `AIza...` + PEM 私钥块（`-----BEGIN ... PRIVATE KEY-----`）+ 常见环境变量密钥赋值；
  - **只替换敏感片段为 `[REDACTED]`，绝不按 4000 字符截断正常开发上下文**。
- `events.jsonl` 中的 `handoff` 事件仅存轻量索引字段（`handoff_id`、`summary`、`to_tool`、`workstream`、`bundle_path`、`bundle_sha256`、`source_session`、`from_account`、`mode`、`files`），彻底兼容现有 `validate_event` 与 `baton doctor`。

### 5.3 CLI 命令面设计（完全向后兼容）

1. **`baton sessions [project]`**（新增）
   - 扫描 9 大本机工具，列出匹配当前项目的最近本地会话（`--tool <name|all>`、`--all-projects`、`--limit 20`、`--json`）。
   - 显示：工具名、Session ID、更新时间、标题/首条用户消息、消息轮次、路径匹配类型（精确/子目录/worktree）。
2. **`baton handoff`**（向后兼容增强）
   - 保留原有全部参数（`--project`、`--tool`、`--summary`、`--to`、`--context`、`--session`、`--file`、`--json`）；
   - 新增参数：
     - `--account <label>`：账号标识（如 `acct-a` / `work`）；
     - `--workstream <name>`：默认 `default`；
     - `--from-session <id|path>` / `--no-transcript`：自动绑定或指定本地源会话（默认自动匹配当前项目最新同工具会话，匹配不到时优雅降级不报错）；
     - `--budget <minimal|standard|verbose|full>`（默认 `standard`）、`--since-compact`、`--before-user <N>`、`--last <N>`；
     - 结构化 L2 参数：`--goal`、`--done`（可重复）、`--breakpoint`、`--decision`（可重复）、`--next`（可重复）、`--verification`（可重复）、`--constraint`（可重复）、`--rollback`。
   - 落盘完整 Bundle 到 `.agent-baton/handoffs/<id>/` 并追加索引事件到 `events.jsonl`。
3. **`baton resume [project]`**（新增，收敛日常接力与断联救援为一条命令）
   - 参数：`--tool <tool>`、`--account <label>`、`--session <id>`、`--workstream <name>`、`--handoff-id <id>`、`--rescue`、`--from <source-tool>`、`--from-session <id>`、`--budget <preset>`、`--since-compact`、`--before-user <N>`、`--no-accept`（只预览）、`--json`。
   - 行为：
     - 默认模式：查找当前 `workstream` 下可见的 pending handoff → 原子认领、转移租约、更新 workstream cursor → 输出 `HANDOFF.md` 完整内容或路径 + Delta 摘要；
     - `--rescue` 模式（突发撞额度离线救援）：不依赖任何 pending handoff，直接扫描 9 大工具本地存储定位该项目最新会话（或按 `--from`/`--from-session` 指定）→ 离线提取 L0+L1 生成 `mode="rescue"` 的 Bundle → 立即认领并输出 `HANDOFF.md`；
     - 自动提示：默认模式下若无 pending handoff，但检测到本机其他工具/会话在最近 24 小时内对该项目有更晚活动，自动提示精准的 `baton resume --rescue --from <tool> --from-session <id>` 命令。
4. **`baton pickup`**（保留完全兼容）
   - 底层同步读取关联 Bundle，在输出中显示 `HANDOFF.md` 路径与损耗提示；新增 `--account`、`--allow-same-tool`、`--handoff-id` 参数。
5. **`baton transcript <handoff_id>`**（新增，零遗漏原文溯源）
   - 参数：`--project .`、`--search <keyword>`、`--turn <start..end>`、`--tail <N>`、`--user-only`、`--failures`、`--json`。
   - 直接检索 `.agent-baton/handoffs/<handoff_id>/transcript.jsonl`，让接力后的新 Agent 随时查清任意一句原始要求或完整报错堆栈。

### 5.4 MCP 与 Hooks 自动打通

1. **MCP Server（[lib/baton_mcp.py](/Users/jerrycheng/Documents/Infra/agent-baton/lib/baton_mcp.py)）**
   - 补全 `handoff` 工具入参：`context`、`files`、`session`、`account`、`workstream`、`goal`、`completed`、`breakpoint`、`decisions`、`next_steps`、`verification`、`constraints`、`rollback`、`budget`、`from_session`；
   - 补全 `pickup` 工具入参：`accept`（支持 bool）、`session`、`account`、`allow_same_tool`、`handoff_id`；
   - 新增 3 个 MCP Tools：
     - `sessions`：列出本机 9 工具中与当前项目相关的本地会话；
     - `resume`：认领交接或执行 `--rescue` 离线救援并返回结构化简报；
     - `transcript`：按关键词/轮次/仅用户/仅失败查询交接包原始对话流；
   - 新增 MCP Resource：`baton://handoffs`（列出项目当前待认领与最近交接索引，不含敏感信息）；
   - 更新 MCP Prompt：`handoff-template` 补全 L2 必填字段引导与 `resume --rescue` 用法。

2. **状态投影与启动 Hook 自动感知**
   - `Store.project_status()` 新增 `pending_handoffs` 字段（列表：`handoff_id`, `tool`, `to_tool`, `workstream`, `mode`, `summary`, `ts`, `bundle_path`）；
   - `PROGRESS.md` 与 `.agent-baton/current.md` 新增 `## 🤝 Pending Handoffs` 区块；
   - [hooks/session-context.sh](/Users/jerrycheng/Documents/Infra/agent-baton/hooks/session-context.sh)（Claude Code / Codex 共用）与 [hooks/antigravity-baton-hook.py](/Users/jerrycheng/Documents/Infra/agent-baton/hooks/antigravity-baton-hook.py)：
     - 启动时若存在 `pending_handoffs`，把高优先级待交接摘要与 `baton resume` 指令排在 `recall` 之前注入（防止被 4000 字截断裁掉）；
     - 若无 pending handoff 但本机 9 工具中存在近 24 小时内的更新会话且工作区有未提交改动/活跃或刚过期租约，注入一行救援提示；
   - 生命周期钩子强化（[hooks/codex/pre_compact.sh](/Users/jerrycheng/Documents/Infra/agent-baton/hooks/codex/pre_compact.sh)、`stop.sh`、`session_end.sh`）：
     - 自动向项目 `.agent-baton/last-anchor.json` 写入轻量断点锚点（`tool`、`session_id`、`event`、`ts`、`git_head`、`dirty_count`），发生异常中断时 `baton resume --rescue` 可精确对齐断点。

---

## 6. 边界条件与约束

1. **零外部依赖**：全部代码仅使用 Python 3.11+ 标准库（`sqlite3`、`json`、`re`、`pathlib`、`hashlib`、`urllib.parse`、`shutil`、`tempfile` 等）。
2. **只读绝对红线**：`lib/baton_transcripts.py` 对 9 个外部工具的数据目录只有读操作，单元测试用只读目录权限或修改时间断言验证零写入。
3. **单文件过大保护**：解析超大 JSONL（如 >50 MB 的 OMP/Claude 历史）采用流式逐行扫描 + 单行字节上限保护（超限行跳过并计入 `loss_accounting.oversized_lines`，不 OOM）。
4. **隐私与隔离**：
   - `.agent-baton/handoffs/` 权限 `0700`，内部文件 `0600`；
   - 不进入 Git（复用 `BATON_META_PATHS`）、不进入 Obsidian 每日复盘；
   - `baton doctor` 新增 `handoffs` 校验（检查 bundle 完整性、权限、校验和匹配）与 `--security` 敏感泄露检查。
5. **向后兼容**：
   - 现有 `baton handoff` / `baton pickup` 命令、返回 JSON 关键字段、全部现有测试（181+ tests）必须 100% 保持通过；
   - 旧 `events.jsonl` 里没有 `bundle_path` 的历史 `handoff` 事件仍可正常查看与认领。

---

## 7. 验收标准

1. **9 工具全覆盖解析**：针对 Claude Code、Codex、Antigravity、OpenCode、Alma、OpenBot、Grok、Pi、OMP 全部 9 个工具构造贴合真实 Schema 的 fixture，验证会话发现、路径匹配、规范化清洗、树形分支裁剪（Pi/OMP）、失败工具保留、加密块损耗统计全部准确通过。
2. **同工具切账号接力**：Claude（session A / acct-a）发起 `handoff` → Claude（session B / acct-b）通过 `baton resume` 或 `baton pickup --accept` 成功认领并自动转移文件租约；同时保留无 session/account 场景下原有防自认领行为兼容。
3. **零静默截断**：超过 20,000 字符的上下文与完整多轮会话落盘到 `.agent-baton/handoffs/<id>/` 后，全文无截断、密钥已脱敏、`baton transcript` 可精确检索任意关键词与轮次。
4. **突发断联离线救援**：无任何主动 `handoff` 事件时，`baton resume --rescue` 可自动发现 9 工具中最新的项目会话并生成完整可接续的 `HANDOFF.md`。
5. **跨多次切换 Workstream Delta**：模拟 `claude(acct-a) → codex → alma → claude(acct-a)` 链路，验证游标推进与回归 Delta 计算准确无遗漏。
6. **Hooks + MCP + 回归**：启动 Hook 自动注入待交接摘要，MCP 全部新增/升级工具与资源通过测试，原有全部测试套件零回归。

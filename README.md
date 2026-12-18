<div align="center">

![Agent Baton Banner](docs/assets/hero-banner.svg)

# Agent Baton (`baton`)

**跨工具 · 跨账号 · 多 CLI 协同调度、零遗漏交接与物理级安全交付基础设施**

[![CI](https://github.com/Oneideals/agent-baton/actions/workflows/ci.yml/badge.svg)](https://github.com/Oneideals/agent-baton/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-v2.4-0EA5E9?style=flat-square)](#)
[![Python](https://img.shields.io/badge/python-3.11%2B%20%7C%20Hooks%203.9%2B-34D399?style=flat-square)](#2-快速安装与-5-分钟上手)
[![Dependencies](https://img.shields.io/badge/dependencies-0%20%7C%20Stdlib%20Only-6366F1?style=flat-square)](#)
[![Rescue](https://img.shields.io/badge/session%20rescue-9%20Local%20CLIs-A78BFA?style=flat-square)](#5-跨工具跨账号零遗漏交接与-9-工具离线救援)
[![MCP](https://img.shields.io/badge/MCP%20server-23%20Tools%20%7C%206%20Resources%20%7C%205%20Prompts-F59E0B?style=flat-square)](#7-长期记忆obsidian-复盘mcp-与全生命周期-hooks)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748B?style=flat-square)](LICENSE)

[核心定位与近期更新](#1-它解决什么问题与能力全景) · [安装与快速上手](#2-快速安装与-5-分钟上手) · [租约与漂移检测](#3-核心机制租约防踩踏与漂移检测) · [零遗漏交接与救援](#5-跨工具跨账号零遗漏交接与-9-工具离线救援) · [快照、安全网与分级提交](#6-双锚点快照安全网与分级提交闭环) · [记忆 / MCP / Hooks](#7-长期记忆obsidian-复盘mcp-与全生命周期-hooks) · [命令速查](#8-完整命令速查) · [参与贡献](#10-开源治理参与贡献与许可)

</div>

---

**Agent Baton** 是一套**零外部依赖、纯 Python 标准库**驱动的多 AI 编程基础设施。它让同一台机器上的本地 AI 编程工具与多账号体系共享统一的文件租约、无截断上下文交接、跨模型协同编排、长期演进记忆以及防模型“未验收抢跑推送”的物理安全门禁。

---

## 1. 它解决什么问题与能力全景

高频混用多种 AI 编程 CLI 与多个订阅账号时，传统单机工作流常会反复踩中六类工程痛点：

| 痛点场景 | 传统行为的风险 | Agent Baton 的工程解法 |
| --- | --- | --- |
| **多工具并发互相踩** | 两个 Agent 同时改同一批文件，等到 Git 冲突才发现 | **建议性可验证租约 (`start` / `lease-drift`)**：动手前登记文件集，重叠即拒；`PostToolUse` 实时检测越界写入 |
| **额度耗尽 / 换号断联** | 换工具或账号耗尽中断后，上下文决策、报错与断点全丢 | **零遗漏交接包与 9 工具只读救援 (`handoff` / `resume --rescue`)**：L0+L1+L2 无截断归档，原生只读捞回现场 |
| **AI 绕过验收抢跑或误删改动** | 弹窗误拦日常提交或缺乏基线锚点导致毁灭清理不可逆 | **双锚点零污染快照 + 轻量安全网 + 传输层强护栏**：`pre-turn`/`post-turn` 零感留档、`undo` 回收站、`prepare-commit-msg` 自动整形与 `pre-push` 远端把关 |
| **排查结论随会话遗失** | 几小时排障换来的经验随聊天窗口关闭而彻底清零 | **按 Key 演进的长期记忆 (`remember` / `recall` / `why`)**：支持中文 bigram 相关度检索、作废链与 Obsidian 复盘 |
| **依赖 Agent“自觉调用”** | 上下文拥挤时模型忘记查询状态、记忆或遵守交付流程 | **MCP (23 工具) + 全生命周期 Hooks**：`SessionStart` / Codex 6 阶段 / Antigravity 自动注入与断点落盘 |

> ### 🆕 近期重点更新（v2.4+ 演进亮点）
>
> - **MCP 服务（23 Tools / 6 Resources / 5 Prompts）**：[`lib/baton_mcp.py`](lib/baton_mcp.py) 提供租约/状态、记忆、会话检索、交接、Hooks 漂移检查等工具，并新增 `conversation_search` 与 `recall-context` / `recent-work` 两个 prompt 模板。多 CLI 编排（fleet）已拆到独立项目 `agent-fleet`。
> - **双锚点快照、无弹窗安全网与自动提交规范化**：废弃弹窗阻塞，在写操作与生命周期入口自动记录 `pre-turn` 基线，毁灭清理命令前落盘 `refs/baton/undo/*` 备份；新增 `prepare-commit-msg` 自动剥离 AI 署名并补齐前缀与逐文件增删行数，日常常规提交统一采用紧凑规范，仅 `--release` / `[RELEASE]` 启用五段式；新增 `post-commit` 防漏提交提醒与 `pre-push` 主干 `main`/`master` 强推 `ALLOW_FORCE_PUSH=1` 守卫。

### 系统架构全景

![系统全景架构](docs/assets/system-architecture.svg)

### 模块能力矩阵

<details open>
<summary><b>点击展开 / 收起完整能力矩阵</b></summary>

| 模块领域 | 核心能力与近期增强 |
| --- | --- |
| **租约与协同** | `start` / `heartbeat` / `finish` / `abort`；4 小时硬过期与 7 天过期回看；`--intent`（`read`/`write`/`delete`/`generate`）、`--pid` 存活探测与 `lease-break --stale`；Codex `PostToolUse` `WRITE_TOOLS` 门控与 `lease-drift` 自动告警 |
| **跨工具 / 跨账号交接** | **L0+L1+L2 无截断交接包** + **9 工具只读本地会话救援 (`sessions` / `resume --rescue`)**；同工具跨账号原子过户；`Workstream Delta` 多跳增量摘要；`baton transcript` 流式溯源；`handoff-dismiss --stale-rescue / --all-pending` |
| **快照、回滚与原子提交** | `pre-turn`/`post-turn` 双锚点 `refs/baton/checkpoints/*` 零污染快照（Tree-SHA 去重、敏感文件单文件隔离、unborn HEAD 支持）；`baton commit` / `amend` / `trace`（日常 Tier 1 紧凑 / `--release` Tier 2 五段式 + `post-commit` 防漏提醒）；`rollback [--pre-turn]` 与 `--undo --force` 安全回滚 |
| **可逆安全网与 Git 7 件套钩子** | [`hooks/agent_push_gate.py`](hooks/agent_push_gate.py) 无弹窗安全网（自动留存 `pre-turn` 基线与毁灭清理 `undo` 备份，支持可选 `BATON_AGENT_BLOCK_PUSH=1`）；[`hooks/prepare-commit-msg`](hooks/prepare-commit-msg) 自动整形剥离 AI 署名；[`hooks/post-commit`](hooks/post-commit) 巡检遗漏文件；[`hooks/pre-push`](hooks/pre-push) 拦截未授权推送及主干 `main`/`master` 强推；[`hooks/pre-commit`](hooks/pre-commit) 密钥扫描 |
| **记忆、MCP 与全机巡检** | 按 Key 演进记忆（`remember` / `recall` / `why`）、`--private` / `--expires-at` / 同 Key 修订历史、中文 bigram 匹配、Obsidian 复盘 (`review`)；`baton-mcp` **23 Tools / 6 Resources / 5 Prompts**；`doctor --hooks / --security / --fix`；`baton eval`（10 场景 E2E）；`scripts/lint_docs_cli.py` 文档与契约检查 |

</details>

---

## 2. 快速安装与 5 分钟上手

### 环境要求与安装

- **运行环境**：**Python 3.11+**（Hooks 兼容 **Python 3.9+**）与 **Git**；**零第三方 Python 运行时依赖**。

```bash
# 1. 克隆开源仓库并链接 CLI
git clone https://github.com/Oneideals/agent-baton.git ~/.agent-baton
ln -s ~/.agent-baton/bin/baton ~/.local/bin/baton

# 2. 健康自检
baton doctor

# 3. 安装用户级 CLI 软链、Codex 6 阶段 Hooks 与斜杠技能 (/baton-handoff, /baton-resume, /baton-memory)
baton install --user --skills

# 4. 为当前 Git 仓库装配防抢跑 Git Hooks 与 Antigravity PreInvocation/Stop Hooks
baton install-hooks --git --antigravity
```

> **默认路径约定**：所有项目作用域命令的项目路径参数（`[项目路径]` / `[--project <路径>]`）在省略时**默认使用当前工作目录**（显式路径与 `.` 均向后兼容）。

### 5 分钟快速上手

```bash
# ── 场景 A：受保护的 Git 开发、链式快照与原子提交 ────────────────────────
# 1) 动手前登记租约（文件重叠会自动拒绝并发工具）
baton start --tool claude --session fix-auth \
  --summary '修复刷新令牌并发覆盖导致的偶发 401' \
  --file src/auth.py --file tests/test_auth.py

# 2) 长任务（>4 小时）定时发心跳续期
baton heartbeat --tool claude --session fix-auth

# 3) 修改完成：写零历史污染的链式快照并释放租约
baton checkpoint --tool claude --summary '为 refresh_token 添加互斥锁与边界单测'
baton finish --tool claude --session fix-auth \
  --summary '已修复并发刷新竞态并通过全部单测' \
  --issue 'retry-backoff:open:重试退避仍是固定间隔，待改为指数退避'

# 4) 如需撤销或形成本地原子提交：
baton rollback                     # 回退最新 1 步快照（自动生成 undo 安全点）
baton rollback --undo --force      # 误回退 / 误 amend 后一键恢复
baton commit --all --from-context --type fix --why '修复刷新令牌竞态条件' --verification 'pytest -> 18 passed'

# 5) 人类验收通过后带授权发布（主分支禁止裸推 WIP；Section 3 对外发布日志严禁内部路径）
USER_APPROVED=1 baton sync-git --tool claude --squash --from-context \
  --summary 'fix(auth): 修复并发刷新令牌偶发失效 [DONE]' \
  --problem '高并发下 refresh_token 偶发返回 401' \
  --cause '并发协程读写同一旧令牌发生覆盖' \
  --solution '引入会话级异步互斥锁' \
  --release-note '修复高并发场景下登录态偶发失效的问题' \
  --file-note 'src/auth.py=为刷新令牌逻辑添加锁保护' \
  --verification 'pytest tests/test_auth.py -> 18 passed' \
  --risk '低风险：仅作用于刷新临界区' \
  --rollback 'git revert <release-sha>'

# ── 场景 C：非 Git 改动台账与长期记忆沉淀 ───────────────────────────────────
baton workbench --tool claude --file ~/.zshrc --summary '调整 PATH 优先级避免全局命令冲突'
baton remember --tool claude --key npm-prefix-collision --category lesson \
  --text 'npm 全局前缀与版本管理器冲突时，全局安装会覆盖本地 bin 软链'
baton recall npm
baton why npm-prefix-collision
```

---

## 3. 核心机制：租约防踩踏与漂移检测

Baton 以每个项目下的只追加日志文件 `.agent-baton/events.jsonl`（权限 `0600`，项目级文件锁）为唯一真相源：

1. **可验证文件租约（Lease & Drift）**：
   - `baton start` 登记目标文件集合（重复 `--file`；不带 `--file` 视为覆盖全项目 `files: all`）。
   - 支持 `--intent read|write|delete|generate` 与 `--pid <pid>` 宿主进程存活绑定。
   - **4 小时硬过期 (`LEASE_HOURS = 4`)**：超期未 `heartbeat` 的租约自动从活跃集移出，并在近 7 天内出现在 `recently-expired-leases` 警示区。
   - **僵死租约精准清理**：宿主进程已退出时 `baton status` 会标出 `[stale: process gone]`，运行 `baton lease-break --stale` 只清理已死租约。
   - **实时漂移告警 (`lease_drift`)**：配合 Codex `PostToolUse` 钩子或 `baton lease-drift`，仅对真实写工具（`WRITE_TOOLS`）检测越界文件修改并记录漂移事件。
2. **只追加不可篡改事件**：项目内事件进 `<project>/.agent-baton/events.jsonl`；系统级与跨项目改配置进 `~/.agent-baton/workbench.jsonl`（5 秒防重，支持 `--private`）。
3. **投影自动刷新与防抖**：`PROGRESS.md` 与 `.agent-baton/current.md` 由内容指纹防抖生成（仅实质状态变更时写入），且始终被 `.gitignore` 隔离，不参与提交。

---

## 5. 跨工具/跨账号零遗漏交接与 9 工具离线救援

当单账号额度归零、跨工具接力，或旧会话**未及总结就突发中断**时，Baton 通过**主动无截断打包 + 9 工具只读离线救援**保障上下文零遗失：

![跨工具与跨账号零遗漏交接及 9 工具离线救援](docs/assets/handoff-rescue-flow.svg)

### 9 大本机工具只读适配器矩阵

[`lib/baton_transcripts.py`](lib/baton_transcripts.py) 全部基于 Python 标准库实现，对源客户端数据库**严格只读**（SQLite `mode=ro` 遇锁回退至 `0600` 权限临时快照，严格 schema 校验防跨工具误识别，默认禁止越出源数据根目录）：

| # | Tool Slug | 别名 | 默认本地存储路径（支持环境变量覆盖） | 存储格式 |
| --- | --- | --- | --- | --- |
| 1 | `claude` | `claude-code`, `cc` | `~/.claude/projects/<encoded>/*.jsonl` (`CLAUDE_CONFIG_DIR`) | JSONL |
| 2 | `codex` | — | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (`CODEX_HOME`) | JSONL |
| 3 | `antigravity` | `agy`, `gemini` | `~/.gemini/antigravity-cli/conversation_summaries.db` + `brain/<id>/` (`ANTIGRAVITY_HOME`) | SQLite |
| 4 | `opencode` | — | `~/.local/share/opencode/opencode.db` (`OPENCODE_DATA_HOME`) | SQLite |
| 5 | `alma` | `alam` | `~/Library/Application Support/alma/chat_threads.db` (`ALMA_DATA_DIR`) | SQLite |
| 6 | `openbot` | — | `~/Library/Application Support/OpenBot/openbot.db` (`OPENBOT_DATA_DIR`) | SQLite |
| 7 | `grok` | — | `~/.grok/sessions/session_search.sqlite` + `chat_history.jsonl` (`GROK_HOME`) | SQLite + JSONL |
| 8 | `pi` | — | `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl` (`PI_HOME`) | 树形 JSONL |
| 9 | `omp` | `oh-my-pi` | `~/.omp/agent/sessions/<encoded-cwd>/*.jsonl` + `history.db` (`OMP_HOME`) | 树形 JSONL + SQLite |

### 主动交接与断联救援工作流

```bash
# ── 方式 A：计划内切换账号 / 换工具 ──────────────────────────────────────
baton checkpoint --tool claude --summary '完成 JWT 验签主体，待补时间戳校验'
baton handoff --tool claude --account acct-a --session s-a \
  --to any --workstream pay-refactor \
  --summary 'JWT 验签重构中' \
  --goal '完成验签并兼容旧版 webhook' \
  --done '已统一 HMAC 提取逻辑' \
  --breakpoint 'src/jwt.py:40 签名格式与旧 header 不匹配' \
  --decision '放弃同步阻塞重试，改用指数退避' \
  --next '修复 timestamp drift 并补全单测' \
  --verification 'pytest tests/test_jwt.py -> ValueError' \
  --constraint '不得破坏 v1 webhook 接口签名' \
  --rollback 'baton rollback' \
  --file src/jwt.py

baton resume --tool claude --account acct-b --session s-b --workstream pay-refactor

# ── 方式 B：突发额度耗尽后的只读离线救援 ──────────────────────────────────
baton sessions --limit 10                          # 扫描 9 工具近期本地会话
baton resume --tool codex --session cx-new --auto  # 优先认领交接，否则自动救援
baton resume --tool codex --session cx-new --rescue --from claude --from-session <id>

# ── 方式 C：流式原文溯源与信封清理 ──────────────────────────────────────────
baton transcript <handoff-id> --failures           # 仅看失败工具调用与报错
baton transcript <handoff-id> --search 'webhook'   # 按关键词搜索规范化对话
baton transcript <handoff-id> --turn 5..15         # 精确翻阅指定轮次
baton handoff-dismiss --stale-rescue               # 清理过期救援预览信封（--all-pending 可全清）
```

> **安全与无截断细节**：交接包落盘于 `.agent-baton/handoffs/<id>/{HANDOFF.md, bundle.json, transcript.jsonl}`（目录 `0700`、文件 `0600`），同时记录 `bundle_sha256`、`handoff_md_sha256` 与 `transcript_sha256` 校验码；线性时间 `O(N)` 凭据脱敏仅将密钥/Bearer/URL/Token 替换为 `[REDACTED]`（不误伤 `input_tokens` 等模型计数），并通过 `loss_accounting` 如实登记超大行或加密思考块。

---

## 6. 双锚点快照、安全网与分级提交闭环

![双锚点快照、安全网与分级提交闭环](docs/assets/delivery-security-gates.svg)

### 零污染双锚点快照、原子提交与可撤销回滚

| 模式 / 命令 | 典型用法 | 工作机制 |
| --- | --- | --- |
| **`ref` 链式快照（默认）** | `baton checkpoint --tool claude --phase pre-turn --summary "改前基线"` *(支持 `--auto`)* | 使用独立临时 `GIT_INDEX_FILE` 将工作区树写入 `refs/baton/checkpoints/<branch>/*`（Tree-SHA 自动去重、敏感文件单文件隔离、兼容未出生 HEAD），写前自动锁定 `pre-turn` 基线，**零污染 `git log`** |
| **`commit` WIP 模式** | `baton checkpoint --mode commit --tool claude --summary "实验存档"` | 创建本地 `wip(<scope>): ...` 提交，自动排除投影与敏感文件，失败无损恢复暂存区 |
| **分级原子提交 (`commit`)** | `baton commit --all --from-context --why "..."` | 日常全部常规类型默认走 Tier 1 紧凑结构，显式 `--release`/`[RELEASE]` 走 Tier 2 五段式；保护无关已暂存文件并在局部提交后继续用 `post-turn` 快照看护剩余未提交文件，向 `refs/notes/baton` 写入溯源 |
| **修正与回退 (`amend`/`trace`/`rollback`)** | `baton amend` / `baton trace` / `baton rollback --pre-turn` | 每次破坏性清理、回退或 amend 前先自动保存 `refs/baton/undo/*` 安全点；默认优先回到最近安全快照或一键 `--pre-turn` 恢复本轮前现场，支持 `baton rollback --undo --force` 撤回误操作 |

```bash
baton checkpoints                                  # 查看活跃 [ref] 快照与未推送 WIP 提交
baton trace                                        # 查看 refs/notes/baton 溯源链与 undo 安全点
baton rollback --pre-turn                          # 一键回退本轮改动，恢复到操作前的脏基线或 HEAD
baton rollback --file src/auth.py                  # 仅回滚单个文件，保留其余工作区改动
```

### 轻量可逆安全网与 Git 7 件套钩子防线

- **Agent 层轻量安全网（[`hooks/agent_push_gate.py`](hooks/agent_push_gate.py)）**：不再弹 `osascript` 确认窗，也不拦截多行提交正文或配置路径编辑；仅在写操作前安静创建 `pre-turn` 基线，并在执行 `git reset --hard`、`git clean -fd`、`git checkout --`、`git restore` 前落盘 `refs/baton/undo/*` 备份。如需在 Agent 层额外阻断推送，可显式开启 `BATON_AGENT_BLOCK_PUSH=1` 或配置 `~/.config/baton/push-gate.json`（`{"block_push": true}`）。
- **Git 本地与传输层 7 件套**：[`hooks/prepare-commit-msg`](hooks/prepare-commit-msg) 自动剥离智能体 `Co-Authored-By:` 与内部元信息（保留人类共同作者）、推导 Conventional 前缀并补全暂存区逐文件行数统计；[`hooks/post-commit`](hooks/post-commit) 在每次提交后非阻塞提醒遗漏修改或未跟踪文件；[`hooks/commit-msg`](hooks/commit-msg) 对日常常规类型按 **Tier 1** 校验，仅对 `--release` / `[RELEASE]` 按 **Tier 2** 五段式校验；[`hooks/pre-push`](hooks/pre-push) 拦截未获 `USER_APPROVED=1` 的代码推送及未追加 `ALLOW_FORCE_PUSH=1` 的 `main`/`master` 强推或删分支。

---

## 7. 长期记忆、Obsidian 复盘、MCP 与全生命周期 Hooks

![长期记忆演进、Obsidian 复盘与 MCP / Hooks](docs/assets/memory-mcp-hooks.svg)

### 按 Key 演进的长期记忆与 Obsidian 复盘

- **6 大记忆分类**：`decision`、`lesson`、`plan`、`project`、`progress`、`preference`，支持 `--private` 私有隔离、`--expires-at <ISO-8601>` 过期时间，同一 `--key` 自动追加修订并保留演进历史。旧字段（`--scope`、`--source-session`、`--confidence`、`--verified`、`--status superseded`、`--superseded-by`、`--file`）会被服务端显式拒绝（rc=2），不会静默丢弃。
- **`baton recall` & `baton why <key>`**：按权重要素排序并自动对中文执行 Bigram 部分匹配；作废历史保留可追溯演进链。
- **项目搬迁后的记忆恢复**：`baton migrate-memory --project /path/to/current --from /path/to/old` 默认只预览，显式 `--apply` 写入当前项目的路径映射，不改写事件；`doctor` 检测未映射身份。见 [项目记忆路径迁移](docs/runbooks/memory-path-migration.md)。
- **`baton review`**：渲染每日复盘与分类永久记忆索引到 Obsidian Vault（或环境变量 `BATON_MEMORY_VAULT`，默认 `~/.agent-baton/memory`）。
- **`baton search`（本地会话全文检索）**：跨本机 9 个 AI 工具的原始会话 transcript 建 FTS5(trigram) 索引（`~/.agent-baton/convo-index.sqlite3`，可丢弃重建）；`--tool`/`--days` 过滤、`--recent` 看最近、`--export` 导出、`--build` 增量刷新；MCP `conversation_search`。

### 本地 Stdio MCP 服务（[`bin/baton-mcp`](bin/baton-mcp)）

零第三方依赖、不监听网络端口的 JSON-RPC 2.0 MCP Server（`SERVER_VERSION = 2.4.0`）：

| 能力面 | 数量 | 暴露清单 |
| --- | --- | --- |
| **Tools** | **23** | `status`, `start`, `heartbeat`, `finish`, `checkpoint`, `remember`, `recall`, `conversation_search`, `why`, `timeline`, `checkpoints`, `rollback`, `commit`, `amend`, `trace`, `doctor`, `handoff`, `pickup`, `sessions`, `resume`, `handoff_dismiss`, `hooks_drift`, `transcript` |
| **Resources** | **6** | `baton://status`, `baton://leases`, `baton://memories`, `baton://checkpoints`, `baton://issues`, `baton://handoffs` |
| **Prompts** | **5** | `session-start`, `pre-release`, `handoff-template`, `recall-context`, `recent-work` |

<details>
<summary><b>展开查看：Claude Code / Codex / 通用 MCP 客户端配置示例</b></summary>

```json
{
  "mcpServers": {
    "agent-baton": {
      "command": "/Users/yourname/.agent-baton/bin/baton-mcp",
      "args": []
    }
  }
}
```

</details>

### 生命周期 Hooks、全机诊断与自动化自检

- **生命周期 Hooks**：[`hooks/session-context.sh`](hooks/session-context.sh) 在 `SessionStart` 注入状态、待认领交接、自动排除当前 `session_id` 的 24h 离线救援提示与高频记忆；[`hooks/codex/*.sh`](hooks/codex/) 覆盖 Codex 6 阶段生命周期并由 `WRITE_TOOLS` 精确门控 `PostToolUse`；[`hooks/antigravity-baton-hook.py`](hooks/antigravity-baton-hook.py) 提供 Antigravity `PreInvocation` 注入与 `Stop` 锚点落盘。
- **只读启动记忆接入**：[`docs/runbooks/agent-startup-context.md`](docs/runbooks/agent-startup-context.md) 说明 Claude / PI / OMP 的只读 `SessionStart` 快照、无查询项目优先选择、链接 worktree 的主仓库记忆 scope，以及供用户本人执行并带备份 / 去重的受保护 Claude settings 合并步骤。
- **全机诊断与自检**：
  - `baton doctor --hooks`：全机检查所有已注册仓库生效钩子哈希，区分 `ok` / `drift` / `missing` / `shadowed(stale)`；
  - `baton doctor --security`：审计事件与交接目录权限、软链安全性、未忽略敏感文件与潜在凭据；
  - `baton doctor --fix`：幂等修复软链、钩子与 `.gitignore`（常规 `baton doctor` 也会给出缺失 Claude Hook、会话索引过期及近 `N` 天 0 条 `remember` 等非致命告警）；
  - `baton eval`（[`bin/baton-eval`](bin/baton-eval)）：内置 **10 个端到端自动化评测场景**；
  - [`scripts/lint_docs_cli.py`](scripts/lint_docs_cli.py)：静态自检文档中的 `baton` 命令参数、相对链接及密钥泄露。

---

## 8. 完整命令速查

> 所有带 `[项目路径]` 或 `[--project <路径>]` 的项目级命令在省略时**默认使用当前工作目录**。

### A. 项目作业、租约与交付

```bash
baton init [项目路径]
baton unregister [项目路径]
baton prune [--json]
baton status [项目路径] [--json]
baton start [--project 路径] --tool T --summary '...' [--file F ...] [--session S] [--pid PID] [--intent read|write|delete|generate]
baton heartbeat [--project 路径] --tool T --session S [--summary '...']
baton finish [--project 路径] --tool T --session S --summary '...' [--issue ID:open|resolved|superseded:TEXT ...] [--remember CATEGORY:KEY:TEXT ...] [--push] [--squash | --no-squash] [--why ...] [--problem ... --cause ... --solution ... --tradeoff ... --compat ...] [--root-cause <JSON|@file> ...] [--release-note <TEXT> ...] [--file-note <PATH=说明> ...] [--verification <TEXT> ...] [--risk <TEXT> ...] [--rollback <TEXT>]
baton abort [--project 路径] --tool T --session S --summary '<原因>'
baton lease-break [--project 路径] [--session S] [-f/--force] [--stale]
baton lease-drift [--project 路径] --tool T --file F [--session S]
baton resolve <issue-id> [--project 路径] --tool T --text '<说明>'
baton checkpoint [--project 路径] [--tool T] --summary '...' [--session S] [--file F ...] [--mode ref|commit] [--auto] [--phase manual|pre-turn|post-turn|pre-destructive]
baton checkpoints [项目路径] [--json]
baton rollback [steps] [--project 路径] [--commit <sha> | --checkpoint <ref> | --pre-turn | --undo] [--file F ...] [-f/--force]
baton commit [--project 路径] --summary '...' [-a/--all] [--file F ...] [--lease S] [--from-context] [--manifest JSON] [--type T] [--tier auto|compact|full] [--release] [--why ...] [--dry-run]
baton amend [--project 路径] [--tool T] [--summary '...'] [-a/--all] [--file F ...] [--lease S] [--from-context] [--manifest JSON] [--type T] [--tier auto|compact|full] [--release] [--strict-hooks] [--issue ID:open|resolved|superseded:TEXT ...] [--why ...] [--problem ... --cause ... --solution ... --tradeoff ... --compat ...] [--root-cause <JSON|@file> ...] [--release-note <TEXT> ...] [--file-note <PATH=说明> ...] [--verification <TEXT> ...] [--risk <TEXT> ...] [--rollback <TEXT>] [--dry-run] [--json]
baton trace [项目路径] [--ref HEAD] [--limit 10] [--json]
baton sync-git [项目路径] [--squash | --no-squash] [--no-push] [--from-context] [--manifest JSON] [--type T] [--tier auto|compact|full] [--release] --summary '<type>(<scope>): ... [DONE]' [--problem <现象> --cause <根因> --solution <方案> | --root-cause <JSON|@file>] [--release-note <TEXT>] [--file-note <PATH=说明>] [--verification <TEXT>] [--risk <TEXT>] [--rollback <TEXT>]
baton sync-git --all
```

### C. 跨工具/跨账号交接与离线救援

```bash
baton sessions [项目路径] [--tool <slug>] [--exclude-session <id>] [--all-projects] [--limit 20] [--json]
baton handoff [--project 路径] --tool T --summary '...' [--account A] [--session S] [--to any|<tool>] [--workstream W] [--from-session <id|path>] [--no-transcript] [--budget minimal|standard|verbose|full] [--since-compact] [--before-user N] [--last N] [--goal ...] [--done ...] [--breakpoint ...] [--decision ...] [--next ...] [--verification ...] [--constraint ...] [--rollback ...] [--context <text|@file>]
baton resume [项目路径] --tool T [--account A] [--session S] [--workstream W] [--handoff-id ID] [--auto] [--rescue] [--from <source-tool>] [--from-session <id|path>] [--budget <preset>] [--since-compact] [--before-user N] [--last N] [--no-accept] [--allow-same-tool] [--json]
baton pickup [--project 路径] --tool T [--accept] [--account A] [--session S] [--allow-same-tool] [--handoff-id ID] [--workstream W]
baton transcript <handoff-id> [--project 路径] [--search Q] [--turn N|A..B] [--tail N] [--user-only] [--failures] [--json]
baton handoff-dismiss [<handoff-id>] [--project 路径] [--stale-rescue] [--all-pending] [--tool T] [--session S] [--json]
```

### D. 记忆、非项目事件、可观测与运维

```bash
baton workbench [--project 路径] --tool T --summary '...' [--file /abs/path ...] [--session S] [--private]
baton remember --tool T --key <key> --category <decision|lesson|plan|preference|progress|project> --text '<事实>' [--project P] [--private] [--expires-at ISO8601]
baton recall [query] [--project P] [--category C] [--limit 20] [--top-k N] [--include-private] [--json]
baton search '<query>' [--limit 12] [--tool T] [--days N] [--recent] [--stats] [--build] [--force] [--export FILE] [--format jsonl|md] [--watch] [--interval 300] [--json]
baton recall-ledger [--days 30] [--json]
baton why <key> [--project P] [--include-private] [--json]
baton review [--date today|yesterday|YYYY-MM-DD] [--vault <path>] [--timezone Asia/Shanghai] [--json]
baton log [project] [--kind K] [--limit 20] [--json]
baton timeline [--project P] [--limit 50] [--include-private] [--json]
baton export [--include-private] [--json]
baton index rebuild [--project 路径]
baton overview
baton install <--user | --project> [--skills] [--force]
baton install-hooks [--project 路径] [--git] [--antigravity] [--hooks-dir <path>]
baton doctor [--fix] [--security] [--hooks] [--json]
baton eval [--only <scenario>] [--json]
baton archive [--retain 500] [--project-keep-days 7]
baton migrate [项目路径]
```

---

## 9. 存储布局、设计取舍与文档索引

```text
~/.agent-baton/                          # 全局注册中心与非项目账本 (0700)
├── projects.json                        # 已注册 Git 项目清单
├── workbench.jsonl                      # 非项目文件事件与全局记忆
├── index.sqlite3                        # 可丢弃重建的全局 SQLite 索引 (0600)
├── convo-index.sqlite3                  # 会话全文 FTS 索引 (baton search --build 重建)
├── views/overview.md                    # 全局只读总览
├── archive/ & backups/ & hooks/         # 归档历史、迁移备份与用户级 hooks

~/.config/baton/                         # 可选严格模式配置
└── push-gate.json                       # 可选策略（如 {"block_push": true} 开启 Agent 层强阻断）

<project>/
├── PROGRESS.md                          # 只读投影（内容防抖，不入 Git）
└── .agent-baton/                        # 本地状态目录（已由 .gitignore 排除）
    ├── events.jsonl                     # 唯一项目事件真相源 (0600)
    ├── current.md                       # 精简状态投影（不含 private 事件）
    ├── index.sqlite3                    # 可重建项目 SQLite 索引 (0600)
    ├── last-anchor.json                 # Stop / Compact 自动写入的断点锚点
    ├── workstreams.json                 # 跨工具接力谱系与增量游标
    ├── handoffs/<handoff_id>/           # 0700：HANDOFF.md + bundle.json + transcript.jsonl
```

- **唯一真相源与可丢弃缓存**：事件均以只追加 JSONL 持久化，`PROGRESS.md`、`current.md`、`overview.md` 与 `index.sqlite3` 均属可再生索引与视图。
- **按需查阅文档**：[`PROTOCOL.md`](PROTOCOL.md)（完整协议）· [`docs/runbooks/session-start.md`](docs/runbooks/session-start.md) · [`docs/runbooks/handoff.md`](docs/runbooks/handoff.md) · [`docs/runbooks/release.md`](docs/runbooks/release.md) · [`docs/runbooks/memory-writing.md`](docs/runbooks/memory-writing.md) · [`template/AGENTS.md`](template/AGENTS.md) · [`bin/handoff`](bin/handoff)（兼容旧入口）。

---

## 10. 开源治理、参与贡献与许可

欢迎提交 Issue 与 Pull Request！

- **贡献指南**：请先阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)，了解零第三方依赖规范、测试与 [`scripts/lint_docs_cli.py`](scripts/lint_docs_cli.py) 验证流程；
- **安全政策**：安全漏洞或门禁绕过风险请遵循 [`SECURITY.md`](SECURITY.md) 通过 GitHub Security Advisories 私密上报；
- **持续集成**：每次推送与 PR 均通过 [CI 工作流](.github/workflows/ci.yml) 在 Linux（Ubuntu）执行静态检查与全量测试（macOS 由本地开发机验证）；
- **开源许可**：[MIT License](LICENSE)



<div align="center">

![Agent Baton Banner](docs/assets/hero-banner.svg)

# Agent Baton (`baton`)

**跨工具 · 跨账号 · 多 CLI 协同调度、零遗漏交接与物理级安全交付基础设施**

[![Version](https://img.shields.io/badge/version-v2.4-0EA5E9?style=flat-square)](#)
[![Python](https://img.shields.io/badge/python-3.11%2B%20%7C%20Hooks%203.9%2B-34D399?style=flat-square)](#2-快速安装与-5-分钟上手)
[![Dependencies](https://img.shields.io/badge/dependencies-0%20%7C%20Stdlib%20Only-6366F1?style=flat-square)](#)
[![Tools](https://img.shields.io/badge/local%20AI%20tools-9%20CLIs-A78BFA?style=flat-square)](#5-跨工具跨账号零遗漏交接与-9-工具离线救援)
[![Fleet](https://img.shields.io/badge/fleet%20orchestration-6%20CLIs%20via%20hc-10B981?style=flat-square)](#4-多-cli-异构舰队编排baton-fleet)
[![MCP](https://img.shields.io/badge/MCP%20server-21%20Tools%20%7C%206%20Resources-F59E0B?style=flat-square)](#7-长期记忆obsidian-复盘mcp-与生命周期-hooks)
[![License](https://img.shields.io/badge/license-MIT-64748B?style=flat-square)](LICENSE)

[核心定位与全景](#1-它解决什么问题与能力全景) · [安装与快速上手](#2-快速安装与-5-分钟上手) · [租约与漂移检测](#3-核心机制租约防踩踏与漂移检测) · [多 CLI 舰队编排](#4-多-cli-异构舰队编排baton-fleet) · [零遗漏交接与救援](#5-跨工具跨账号零遗漏交接与-9-工具离线救援) · [快照与方案 X 门禁](#6-三阶段交付闭环与方案-x-物理隔离门禁) · [记忆 / MCP / Hooks](#7-长期记忆obsidian-复盘mcp-与生命周期-hooks) · [命令速查](#8-完整命令速查)

</div>

---

**Agent Baton** 是一套**零外部依赖、纯 Python 3 标准库**驱动的多 AI 编程基础设施。它让同一台机器上的 **9 大本地 AI 编程工具**（Claude Code、Codex、Antigravity、OpenCode、Alma、OpenBot、Grok、Pi、OMP）及多账号能够共享文件租约、上下文交接、长期记忆、后台多 CLI 并发沙盒以及物理防抢跑推送门禁。

---

## 1. 它解决什么问题与能力全景

当你在同一台机器上高频混用多个 AI CLI、多个订阅账号时，传统开发流程会反复撞上六类工程痛点：

| 痛点场景 | 传统行为的风险 | Agent Baton 的工程解法 |
| --- | --- | --- |
| **多工具并发互相踩** | 两个 Agent 同时修改同一批文件，Git 只在冲突发生后报错 | **建议性可验证租约 (`start` / `lease-drift`)**：动手前登记文件集合，重叠即拒；`PostToolUse` 实时检测越界写入 |
| **额度归零 / 换号断联** | 换工具或账号额度耗尽中断后，决策、弯路与断点全部清零 | **零遗漏交接包与 9 工具离线救援 (`handoff` / `resume --rescue`)**：L0+L1+L2 三层无截断归档，原生只读捞回现场 |
| **单模型死磕 / 并发写冲突** | 多路任务要么只能做无头一次性进程，要么在主工作区互相覆盖 | **多 CLI 异构舰队 (`baton fleet`)**：基于 `hc` 后台真实交互式 PTY 并发调度 6 大 CLI，`:rw:` 走 APFS CoW 零拷贝沙盒 |
| **AI 未经验收抢跑推送** | 模型自己拼凑 `USER_APPROVED=1` 或直接 `git push` 绕过拦截 | **三阶段交付 + 方案 X 物理隔离 (`agent_push_gate.py`)**：双模式本地快照、人类点击弹窗或 TTY 签票方可执行五段式发版 |
| **排查结论随会话消失** | 两小时排障得出的避坑结论随窗口关闭而遗失 | **按 Key 演进的长期记忆 (`remember` / `recall` / `why`)**：支持中文 bigram 检索、置信度/过期/作废链及 Obsidian 复盘 |
| **依赖 Agent “自觉记忆”** | 模型上下文一拥挤就忘记调用记忆和状态检查命令 | **MCP + 全生命周期 Hooks**：`baton-mcp` 暴露 21 工具 + 6 资源；`SessionStart` / Codex 6 阶段 / Antigravity 自动注入 |

### 系统架构全景

![系统全景架构](docs/assets/system-architecture.svg)

### 现有核心能力 × 新增基础设施能力对照

<details open>
<summary><b>点击展开 / 收起完整能力矩阵</b></summary>

| 模块领域 | 既有核心底座 | 新增 / 升级核心能力 |
| --- | --- | --- |
| **租约与协同** | `start` / `heartbeat` / `finish` / `abort`；4 小时硬过期；文件重叠拒签 | `--intent`（`read`/`write`/`delete`/`generate`）、`--pid` 存活探测与 `lease-break --stale`、7 天过期租约回看、`PostToolUse` 自动触发 `lease_drift` 检测 |
| **多 CLI 并发编排** | — | **`baton fleet`**（`dispatch`/`wait`/`collect`/`send`/`attach`/`apply`/`clean`/`list`）+ `/baton-fleet` 技能：支持 **`hc`、`tmux` 与零依赖 Python `pty` 三后端自动适配**，后台交互式 PTY 调度 6 类 CLI，共享 `brief.md`，APFS CoW / `git worktree` 沙盒写隔离 |
| **跨工具 / 跨账号交接** | 基础 `handoff` / `pickup`（受 `MAX_FIELD=4000` 截断、同工具自认领受限） | **L0+L1+L2 无截断交接包**、**9 工具只读本地会话扫描与离线救援 (`sessions`/`resume --rescue`)**、同工具跨账号原子租约过户、`Workstream Delta`、`transcript` 原文溯源、`/baton-handoff` & `/baton-resume` |
| **快照、回滚与发版** | `checkpoint` / `rollback` / `sync-git` / 分级提交校验 | **默认链式 `ref` 零污染快照**（`refs/baton/checkpoints/*` + Stop/PreCompact 自动快照）、`rollback --undo` 安全备份、`baton commit` / `amend` / `trace`（Tier 1/2 + `refs/notes/baton`）、`pre-push` 拦截主干 WIP、`sync-git --squash` 折叠尾随 WIP |
| **物理安全防线** | `pre-push` `USER_APPROVED=1` 门禁、`commit-msg` 校验、密钥扫描 | **方案 X Agent 层门禁 (`agent_push_gate.py` + `approve_push.py`)**：POSIX `shlex` 词法分析消除文档误报、拒信内联授权、防 AI 自篡改、macOS 弹窗确认、`pre-commit` (`gitleaks`)、`doctor --hooks` 全仓一致性巡检 & 提交前漂移告警 |
| **长期记忆与复盘** | Key-Value 记忆、`superseded` 作废、`--private` 隔离、`recall` 中文 bigram、`review` 写 Obsidian | `--scope` / `--source-session` / `--confidence` / `--expires-at` / `--superseded-by`、**`baton why <key>` 演进链溯源**、投影防抖（仅耐久性内容变更才落盘） |
| **接入、可观测与评测** | `status` / `log` / `overview` / `doctor` / `archive` | **`baton-mcp`**（21 Tools / 6 Resources / 3 Prompts）、**Codex 6 阶段 & Antigravity 生命周期 Hooks**、`timeline` / `export` / `index rebuild`、`doctor --fix` / `--security` / `--hooks`、**`baton eval`（9 场景 E2E 评测）** |

</details>

---

## 2. 快速安装与 5 分钟上手

### 环境要求与安装

需要 **Python 3.11+**（核心库与 Git 钩子兼容系统 Python 3.9+）与 **Git**；`baton fleet` 多 CLI 编排支持任意终端与零额外依赖：**`hc`（`herdr-core`）→ `tmux` → 纯 Python 标准库 `pty`** 自动降级适配，无需绑定特定终端或外部二进制。

```bash
# 1. 克隆仓库并链接 CLI
git clone https://github.com/Oneideals/agent-baton.git ~/.agent-baton
ln -s ~/.agent-baton/bin/baton ~/.local/bin/baton

# 2. 一键健康检查
baton doctor

# 3. 推荐：一键安装用户级 CLI 软链、推送门禁、Codex 生命周期 Hooks 与斜杠技能 (/baton-handoff, /baton-resume, /baton-fleet)
baton install --user --skills

# 4. 为当前 Git 仓库装配防抢跑 Git Hooks 与 Antigravity PreInvocation/Stop Hooks
baton install-hooks --git --antigravity
```

> **默认路径约定**：所有项目作用域命令的项目路径参数（`[项目路径]` / `[--project <路径>]`）**省略时默认使用当前工作目录**；跨目录操作时再显式传入目标路径即可（显式 `.` 仍向后兼容）。

### 5 分钟快速上手

```bash
# ── 场景 A：在 Git 项目内受保护地开发与交付 ───────────────────────────
# 1) 动手前登记租约（重叠文件会直接拒绝并发工具）
baton start --tool claude --session fix-auth \
  --summary '修复刷新令牌并发覆盖导致的偶发 401' \
  --file src/auth.py --file tests/test_auth.py

# 2) 超过 4 小时的长任务定期发心跳续期（空 --summary 保持原任务语义）
baton heartbeat --tool claude --session fix-auth

# 3) 每轮修改完成：先打零历史污染的本地链式快照（默认 ref 模式，不污染 git log），再释放租约
baton checkpoint --tool claude --summary '为 refresh_token 添加互斥锁与边界单测'
baton finish --tool claude --session fix-auth \
  --summary '已修复并发刷新竞态并通过全部单测' \
  --issue 'retry-backoff:open:重试退避仍是固定间隔，待改为指数退避'

# 4) 如需撤销或形成原子本地提交：
baton rollback                     # 秒级回退最新快照（自动保存 undo 安全点）
baton rollback --undo --force      # 误回退/误 amend 后一键救回
baton commit --all --from-context --type fix --why '修复刷新令牌竞态条件' --verification 'pytest -> 18 passed'

# 5) 人类实测验收通过并明确授权后，整理推送（主分支禁止推送未合并 WIP）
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

# ── 场景 B：非 Git 项目文件改动与长期记忆沉淀 ──────────────────────────
baton workbench --tool claude --file ~/.zshrc --summary '加 PATH 前缀避免 npm 全局包被覆盖'

baton remember --tool claude --key npm-prefix-collision --category lesson \
  --confidence high --verified \
  --text 'npm 全局前缀与 nvm default 冲突时，postinstall 会抢改 ~/.local/bin 软链'

baton recall npm        # 按相关度检索（支持中文 bigram 部分匹配）
baton why npm-prefix-collision  # 查看该记忆的来源与演进历史
```

---

## 3. 核心机制：租约防踩踏与漂移检测

Baton 在每个项目下以只追加文件 `.agent-baton/events.jsonl`（权限 `0600`，独立项目级文件锁）为唯一真相源，通过三项基础机制协作：

1. **可验证文件租约（Lease & Drift）**：
   - `baton start` 登记目标文件集合（`--file` 可重复；**不带 `--file` 视为覆盖全项目 `files: all`**，会与任何其它请求重叠并拦截）。
   - 支持 `--intent read|write|delete|generate` 声明操作意图，支持 `--pid <pid>` 绑定宿主进程存活状态。
   - **4 小时硬过期 (`LEASE_HOURS = 4`)**：超 4 小时未发 `heartbeat` 的租约会自动从活跃集剔除，并在近 7 天内出现在 `recently-expired-leases` 警示区中。
   - **僵死租约识别与清理**：`baton status` 会对登记进程已消亡的租约标记 `[stale: process gone]`，可直接用 `baton lease-break --stale` 精准清理（不会误杀活跃租约）。
   - **租约漂移检测 (`lease_drift`)**：配合 Codex `PostToolUse` 或 `baton lease-drift`，当实际修改文件超出当前租约范围或被其他工具越界修改时，自动追加 `lease_drift` 告警事件。
2. **只追加不可篡改事件（Event）**：项目内事件进 `<project>/.agent-baton/events.jsonl`，非 Git 文件改动进 `~/.agent-baton/workbench.jsonl`（支持 5 秒防重与 `--private` 标记）。
3. **投影文件自动刷新与防抖（Projection）**：`PROGRESS.md` 与 `.agent-baton/current.md` 由 Baton 自动生成且受内容指纹防抖保护（仅当实质状态变化、忽略时间戳差异时才写盘），**永不进入 Git 提交**。

<details>
<summary><b>示例：<code>baton status</code> 实时状态输出视图</b></summary>

```text
project: /Users/dev/code/myapp
git: dirty branch=feat/auth-lock head=a4c91e28...
  M src/auth.py
active-leases: 1
  claude fix-auth 修复刷新令牌并发覆盖 files=src/auth.py,tests/test_auth.py
recently-expired-leases: 0
open-issues: 1
  retry-backoff: 重试退避仍是固定间隔，待改为指数退避
pending-handoffs: 1
  [HANDOFF] 9f2a1c4e claude/acct-a->any ws=auth-fix 刷新锁已完成待补压测
events: 14
```

</details>

---

## 4. 多 CLI 异构舰队编排（`baton fleet`）

当单一模型难以同时胜任深度排查、红队挑刺与多方案编码赛马时，可用 `baton fleet`（及其斜杠技能 `/baton-fleet`）通过 **`herdr-core` (`hc`)**、**`tmux`** 或 **零依赖纯 Python `pty`** 的后台真实交互式 PTY 并发编排 **6 大编码 CLI**（支持 `--backend auto|hc|tmux|pty` 或环境变量 `BATON_FLEET_BACKEND`）。

![Baton Fleet 多 CLI 编排与写隔离](docs/assets/fleet-orchestration.svg)

### 支持的 6 类异构编码智能体与分工定位

| CLI 标识 | 支持别名 | 启动模板 (`hc`) | 推荐分工定位 |
| --- | --- | --- | --- |
| `codex` | — | `fleet-codex` (`codex --no-daemon ...`) | 深度后端逻辑、并发竞态排查、严格边界验证 |
| `agy` | `antigravity`, `gemini` | `fleet-agy` (`agy --dangerously-skip-permissions`) | 超长上下文跨文件扫描、前端 / UI 链路追踪 |
| `grok` | — | `fleet-grok` (`grok --always-approve`) | 红队对抗审查、反向用例挑刺、替代架构挑战 |
| `pi` | — | `fleet-pi` (`pi`) | 极速外科手术式补丁原型与多方案赛马对比 |
| `omp` | `oh-my-pi` | `fleet-omp` (`omp --auto-approve`) | 并发代码修改、快速实现备选方案并跑测试验证 |
| `claude` | `claude-code`, `cc` | `fleet-claude` (`claude --dangerously-skip-permissions`) | 复杂多模块重构、架构一致性与规格对齐 |

### 典型多路协同工作流

```bash
# 1. 扇出异构成员：:ro: 共享主目录只读侦察，:rw: 自动获得 <100ms APFS CoW 隔离沙盒
baton fleet dispatch \
  --goal "定位并发刷新令牌偶发 401 的根因并产出最小修复方案" \
  --context-file src/auth.py:40-130 \
  --context-file tests/test_auth.py \
  --note "必须向后兼容旧版 token schema" \
  --worker "audit:codex:ro:追踪 refresh_token 加锁顺序与竞态窗口" \
  --worker "redteam:grok:ro:寻找能击穿当前状态机的边界并发反例" \
  --worker "fix-pi:pi:rw:实现最小互斥锁修复并运行 pytest tests/test_auth.py" \
  --worker "fix-omp:omp:rw:实现无锁原子替换备选方案并运行单测"

# 2. 等待汇合（hc 走 OSC 7501 屏障；tmux/pty 走 OSC 7501 流解析 + 原子 .done.json 哨兵）
baton fleet wait --timeout 300        # 可加 --any 在任意成员完成/阻塞时立即唤醒
baton fleet attach audit              # 如需人工接管某活终端，直接交互接入（Ctrl+\ 脱离）

# 3. 汇总有界结果（每个成员仅回传 <=1200 字摘要 + diff stat，防止主上下文膨胀）
baton fleet collect
baton fleet collect --full audit      # 按需调阅某个成员的完整 Markdown 报告
baton fleet collect --diff fix-pi     # 查看 :rw: 沙盒的完整 unified patch

# 4. 跨成员交叉质询：直接向仍在运行的活终端追加指令（零冷启动开销）
baton fleet send audit "redteam 指出第 88 行先解锁后写状态，请对照 src/auth.py 核实" --wait

# 5. 安全采纳胜出方案（先 git apply --check 预检并备份原文件，绝不自动提交）
baton fleet apply --pick fix-pi

# 6. 清理后台终端（hc/tmux/pty）与临时沙盒（workers/*.md 技术详单默认保留；加 --purge 全删）
baton fleet clean
```

> **核心工程设计细节**：
> - **自动清障与防串台**：启动阶段自动识别并确认 Claude / Codex / Grok / AGY 的 `trust this folder` 弹窗；在 linked git worktree 下会自动先创建独立 worktree 再叠加 CoW 文件，避免污染主仓 `.git` 指针。
> - **故障原子回滚**：`dispatch` 中途若任一步失败，自动销毁已创建的 PTY 与沙盒，不留孤儿进程。
> - **只读校验**：`collect` 会校验 `:ro:` 成员运行期间主工作区是否出现意外脏改（`ro_workspace_clean`）。

---

## 5. 跨工具/跨账号零遗漏交接与 9 工具离线救援

当单账号额度见底、需要在不同工具间切换（例如 `Claude → Codex → Antigravity → Claude`），或者旧账号**突然耗尽额度来不及执行总结**时，Baton 提供**主动打包 + 断联离线救援**双通道接力体系。

![跨工具与跨账号零遗漏交接及 9 工具离线救援](docs/assets/handoff-rescue-flow.svg)

### 9 大本机工具只读适配器矩阵

所有适配器**100% 仅用 Python 3 标准库**实现，对源客户端数据库与日志**严格只读**（SQLite `mode=ro` 遇 WAL 写锁自动回退临时副本快照；超大 JSONL 流式扫描并设单行 2 MiB 保护）：

| # | Tool Slug | 别名 | 默认本地存储路径（支持环境变量覆盖） | 存储格式 | 特殊解析与恢复机制 |
| --- | --- | --- | --- | --- | --- |
| 1 | `claude` | `claude-code`, `cc` | `~/.claude/projects/<encoded>/*.jsonl` (`CLAUDE_CONFIG_DIR`) | JSONL | 提取消息、`toolUseResult`、错误与 compaction 边界，跳过系统噪音 |
| 2 | `codex` | — | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (`CODEX_HOME`) | JSONL | 解析 `response_item`、`turn_context` 与 `turn_aborted` 异常中断标记 |
| 3 | `antigravity` | `agy`, `gemini` | `~/.gemini/antigravity-cli/conversation_summaries.db` + `brain/<id>/` (`ANTIGRAVITY_HOME`) | SQLite | 直读 FTS `user_body`/`agent_body` 与摘要，并索引 `brain/<id>/` 产物 |
| 4 | `opencode` | — | `~/.local/share/opencode/opencode.db` (`OPENCODE_DATA_HOME`) | SQLite | 读取 `session` / `message` / `part` / `todo`，兼容旧版表缺省降级 |
| 5 | `alma` | `alam` | `~/Library/Application Support/alma/chat_threads.db` (`ALMA_DATA_DIR`) | SQLite | 解析消息 `parts`（过滤 `reasoning`）及 `thread_briefs` / `agent_handoffs` |
| 6 | `openbot` | — | `~/Library/Application Support/OpenBot/openbot.db` (`OPENBOT_DATA_DIR`) | SQLite | 提取 `projection_thread_messages`、`turns` 及外部 provider 血缘 |
| 7 | `grok` | — | `~/.grok/sessions/session_search.sqlite` + `chat_history.jsonl` (`GROK_HOME`) | SQLite + JSONL | 融合 `summary.json` 与 `updates.jsonl` 末轮增量；加密思考块记入损耗账本 |
| 8 | `pi` | — | `~/.pi/agent/sessions/<encoded-cwd>/*.jsonl` (`PI_HOME`) | 树形 JSONL | 沿活跃叶节点回溯 `parentId` 链自动剔除放弃分支，识别 `compaction` |
| 9 | `omp` | `oh-my-pi` | `~/.omp/agent/sessions/<encoded-cwd>/*.jsonl` + `history.db` (`OMP_HOME`) | 树形 JSONL + SQLite | 复用树形 `parentId` 回溯器，并附加 `history.db` 会话摘要与标题 |

### 主动交接 vs 突发断联一键救援

```bash
# ── 方式 A：计划内切账号 / 换工具（保持租约开启，以便接收方原子过户）─────────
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

# 切换新账号（支持同工具不同 --account/--session）或换工具一键接手：
baton resume --tool claude --account acct-b --session s-b --workstream pay-refactor

# ── 方式 B：额度突然耗尽、未及执行 handoff 的离线救援 ───────────────────
baton sessions --limit 10                          # 只读扫描 9 工具近期本地会话
baton resume --tool codex --session cx-new --auto  # 优先认领有效交接，否则自动只读离线救援
baton resume --tool codex --session cx-new --rescue --from claude --from-session <id>

# ── 方式 C：按需溯源完整对话（不污染首轮上下文窗口）───────────────────────
baton transcript <handoff-id> --failures           # 仅查看所有失败工具调用与报错堆栈
baton transcript <handoff-id> --search 'webhook'   # 按关键词搜索原始对话
baton transcript <handoff-id> --turn 5..15         # 精确翻阅第 5~15 轮
baton handoff-dismiss --stale-rescue               # 清理过期未认领的救援预览信封
```

> **零遗漏与防截断保障**：
> - 交接包落盘于 `.agent-baton/handoffs/<id>/{HANDOFF.md, bundle.json, transcript.jsonl}`（权限 `0700`/`0600`，SHA256 校验，永不入 Git），使用 `redact_unbounded` 只替换敏感凭据为 `[REDACTED]`，**彻底废除 4000 字符静默截断**。
> - **显式损耗账本 (`loss_accounting`)**：凡跳过超大行（`>2 MiB`）、加密思考块、未闭合工具调用或异常中断均如实统计，绝不静默丢失。
> - **多跳 Workstream Delta**：通过 `.agent-baton/workstreams.json` 记录 `A → B → C → A` 交接链游标，切回曾参与过的工具时自动追加「离开期间增量摘要」。

---

## 6. 三阶段交付闭环与方案 X 物理隔离门禁

为彻底杜绝 AI 模型在未经人类实测验收时“抢跑推送”，以及防止模型在命令行自签授权或篡改钩子，Baton 建立了**三阶段交付流程**与**方案 X 四层物理防线**。

![三阶段交付闭环与方案 X 物理隔离门禁](docs/assets/delivery-security-gates.svg)

### 链式零污染快照、分级原子提交与可撤销回滚

| 模式 / 命令 | 命令示例 | 工作机制 | 适用场景 |
| --- | --- | --- | --- |
| **`ref` 模式（默认，零历史污染）** | `baton checkpoint --tool claude --summary "完成锁修复"`<br>*(或 `--auto` / `Stop` & `PreCompact` 自动触发)* | 利用独立临时 `GIT_INDEX_FILE` 将工作区树写入链式 `refs/baton/checkpoints/<branch>/*`（含 Tree-SHA 去重、未出生 HEAD 支持），**完全不污染 `git log` 与暂存区** | **默认推荐**：日常高频迭代、生命周期兜底快照 |
| **`commit` 模式（显式 WIP 提交）** | `baton checkpoint --mode commit --tool claude --summary "实验存档"`<br>*(或设 `BATON_CHECKPOINT_MODE=commit`)* | 创建 `wip(<scope>): ...` 本地快照提交，自动排除敏感文件与投影；失败时**无损还原原暂存区** | 需要显式分支上可见的临时提交或推送 `wip/*` 分支 |
| **分级原子提交 (`baton commit`)** | `baton commit --all --from-context --why "..." --verification "..."`<br>*(支持 `--file` / `--lease` / `--manifest` / `--dry-run`)* | 按类型自动分级（Tier 1 紧凑结构 / Tier 2 五段式），保护无关已暂存文件，同时写入 **`refs/notes/baton` 全链路溯源**并推进活跃快照链 | 需要干净、可查、信息完整的本地 Git 提交历史 |
| **安全修正与溯源 (`amend` / `trace`)** | `baton amend --all --why "..."` / `baton trace` | 仅允许修改未推送 `HEAD`（推送后硬拒绝），合并 `refs/notes/baton` 且事前写入 `refs/baton/undo/*` | 补漏修正未推送提交或按 commit 反查动机、检查点与验证 |

```bash
baton checkpoints                                  # 列出活跃链式 [ref] 快照与未推送 WIP 提交
baton trace                                        # 查看 refs/notes/baton 溯源记录、活跃快照与 undo 安全点
baton rollback                                     # 回退最新 1 步 ref/WIP 快照（操作前自动备份到 refs/baton/undo/*）
baton rollback --undo --force                      # 撤销上一次误回退或误 amend
baton rollback --checkpoint <ref-or-sha> --force   # 恢复指定 ref 模式快照（支持 unborn HEAD 与未跟踪清理备份）
baton rollback --file src/auth.py                  # 仅局部回滚指定文件，保留其他改动
```

> 每轮代码修改结束释放租约后，Agent 必须输出 **【📌 本轮版本快照与回滚卡片】** 方便随时撤销：
> ```markdown
> > [!tip] 📌 本轮版本快照与回滚卡片 (Checkpoint)
> > - **快照 ID (Ref/SHA)**: `a4c91e2`
> > - **本轮摘要**: `为 refresh_token 添加互斥锁与边界单测`
> > - **↩️ 快捷回滚**: 随时回复“回退本轮修改”或在终端运行 `baton rollback`（或 `baton rollback --undo --force` 撤销误回退）
> ```

### 方案 X 物理隔离授权与分级提交 / 推送门禁

在安装了 Agent 层门禁（`hooks/agent_push_gate.py`）的环境中，**Agent 在命令串里自行拼写 `USER_APPROVED=1 git push` 或 `ALLOW_PUSH=1` 不再被信任**，且任何通过 Shell 或 Write/Edit 工具篡改 `~/.config/baton/`、`~/.githooks/`、`~/.claude/settings*.json`、`~/.codex/hooks.json` 或门禁脚本的行为都会被立即硬阻断（`exit 2`）：

1. **人类物理授权二选一**：
   - **方式 1（macOS 系统弹窗）**：AI 发起推送请求时触发 `Baton 推送安全门禁` 原生 `osascript` 对话框，仅当人类物理点击 **「允许」** 后放行（同仓库同 HEAD 缓存 5 分钟）。
   - **方式 2（人类终端预签票据）**：用户在自己的交互式终端运行 `python3 ~/.config/baton/approve_push.py`（默认签发绑定精确仓库路径与 `HEAD` SHA 的 30 分钟票据 `~/.config/baton/push-approved.json`）。
2. **禁止裸推 WIP 到主干 + `--squash` 折叠尾随 WIP**：
   - `hooks/pre-push` 拦截将未合并 `wip:` / `checkpoint:` 提交直接推往 `main` / `master` 及非 `wip/*` / `draft/*` 分支（除非显式设置 `ALLOW_WIP_PUSH=1`）。
   - `baton sync-git --squash` 会智能保留此前已有的正式提交，仅把末尾连续未推送的 WIP 提交折叠成干净正式提交并自动合并 `refs/notes/baton` 溯源，推送完成后自动清理过期 ref 快照。
   - 注意：Phase 2 `finish` 已释放租约，Phase 3 发版必须走 `baton sync-git`（再次 `finish` 会报 `no active lease`）。
3. **分级正文校验（由 `hooks/commit-msg` -> `hooks/commit_msg_lint.py` 强制校验）**：
   - **Tier 1 紧凑提交（`docs`/`test`/`chore`/`style`/`ci`/`build`/`refactor`/`fix`）**：强制 Conventional 标题 + 空行后实质正文（变更动机/范围/验证），拒绝单行无正文提交与 `未提供...` 占位符。
   - **Tier 2 五段式正式提交（`feat`/`perf`/`revert`/`!`/`[RELEASE]` 或显式 5 段式参数）**：必须包含下列 5 个一级小节及非占位真实内容（推荐使用 `--problem`/`--cause`/`--solution` 或 `--why`，无需手拼复杂 JSON）：
  1. `## 1. 变更摘要`（`--summary`）
  2. `## 2. 根因与决策`（`--root-cause`，必须包含 `🔴 问题现象`、`🔍 根本原因`、`💡 解决方案` 三元组）
  3. `## 3. 官网/用户端发布日志`（`--release-note`，**严禁出现 `hooks/`、`tests/`、`lib/`、`bin/`、`PROTOCOL.md`、`pytest` 等内部词汇**，可直接复制到对外更新日志）
  4. `## 4. 实现与验证`（`--file-note` + `--verification` + Git diff 统计）
  5. `## 5. 风险、回滚与待办`（`--risk` + `--rollback` + Baton `[TODO]`，无未决问题时固定写 `待办：无待办。`）
- **编码与署名纯净性**：入口与钩子共同拦截损坏字符 `U+FFFD`，禁止 `Agent Tool:`、`Session ID:` 与任何智能体 `Co-Authored-By:` 署名。

```text
fix(auth): 修复并发刷新令牌偶发失效 [DONE]

## 1. 变更摘要
本次改动：修复并发刷新令牌偶发失效。
- 影响范围：src
- 提交类型：正式发版提交
- 发版方式：默认保留本地提交历史；显式 `--squash` 可压缩为单个发版提交

## 2. 根因与决策
1. **【并发刷新竞态】**
   - **🔴 问题现象**：高并发请求下偶发 401
   - **🔍 根本原因**：多个协程读取旧 refresh_token 后后写覆盖
   - **💡 解决方案**：引入按用户会话粒度的异步互斥锁

## 3. 官网/用户端发布日志
> 以下内容可直接复制到官网更新日志。
- 修复高并发场景下登录态偶发失效的问题。

## 4. 实现与验证
变更规模：共 2 个文件。
- 核心改动明细：
  1. **核心实现与脚本**
     - 修改 `src/auth.py`（为刷新令牌逻辑添加锁保护）
     - 修改 `tests/test_auth.py`（补充并发刷新竞态单测）
- 验证证据：
  - pytest tests/test_auth.py -> 18 passed

## 5. 风险、回滚与待办
- 风险：低风险，仅作用于刷新临界区
- 兼容：完全向后兼容旧版会话结构
- 回滚：git revert <release-sha>
- 待办：
  待办：无待办。
```

</details>

---

## 7. 长期记忆、Obsidian 复盘、MCP 与生命周期 Hooks

![长期记忆演进、Obsidian 复盘与 MCP / Hooks](docs/assets/memory-mcp-hooks.svg)

### 长期记忆与可解释演进链 (`remember` / `recall` / `why`)

- **6 大记忆分类**：`decision`（决策）、`lesson`（经验教训）、`plan`（长期规划）、`project`（项目事实）、`progress`（最新进度）、`preference`（用户偏好）。
- **结构化元数据（新增）**：支持 `--scope`、`--source-session`、`--confidence low|medium|high`、`--expires-at <ISO-8601>`、`--superseded-by <replacement-key>`。
- **不删除只作废**：同 `--key` 再次 `remember` 会覆盖当前有效值；过期或错误的结论用 `--status superseded` 作废，并用 **`baton why <key>`** 查看完整来源与演进链。
- **相关度检索与隐私隔离**：`baton recall` 按 `key(10) > summary(5) > category(3) > files(2) > project/scope/session(1)` 加权排序，对中文查询词自动切分 **Bigram 部分匹配**，支持 `--top-k N`。`--private` 记忆默认对所有视图与标准 `recall` 隐藏，仅 owner 使用 `baton recall --include-private` 可见。

### Obsidian 每日复盘 (`baton review`)

```bash
baton review --date yesterday --vault ~/Obsidian/MyVault --timezone Asia/Shanghai
```

在目标 Vault（或环境变量 `BATON_MEMORY_VAULT`，默认 `~/.agent-baton/memory`）自动生成：
- `每日复盘/YYYY-MM-DD.md`：按项目聚合当日公开事件，自动跳过 `heartbeat` 噪音与 `private` 事件；
- `长期记忆/永久记忆.md` 与按分类拆分的 `永久记忆-{偏好,决策,长期规划,项目事实,最新进度,经验教训,全量}.md`；
- `AI-Agents-Memory.md` 总索引着陆页。

### 本地 Stdio MCP 服务 (`bin/baton-mcp`)

零第三方依赖、不监听任何网络端口的 JSON-RPC 2.0 本地 MCP Server（`SERVER_VERSION = 2.4.0`）：

| 能力面 | 数量 | 暴露清单 |
| --- | --- | --- |
| **Tools** | **21** | `status`, `start`, `heartbeat`, `finish`, `checkpoint`, `checkpoints`, `rollback`, `commit`, `amend`, `trace`, `remember`, `recall`, `why`, `timeline`, `doctor`, `handoff`, `pickup`, `sessions`, `resume`, `handoff_dismiss`, `transcript` |
| **Resources** | **6** | `baton://status`, `baton://leases`, `baton://memories`, `baton://checkpoints`, `baton://issues`, `baton://handoffs` *(支持 `?include_private=true`)* |
| **Prompts** | **3** | `session-start`, `pre-release`, `handoff-template` |

<details>
<summary><b>展开查看：Claude / Codex / 通用 MCP 客户端配置片段</b></summary>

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

### 运行时生命周期 Hooks 与全机诊断 / 端到端评测

- **多宿主运行时 Hooks**：
  - `hooks/session-context.sh`（Claude Code & Codex `SessionStart`）：按 `status -> pending handoffs -> 24h 离线救援提示 -> top 8 记忆` 优先级自动注入上下文。
  - `hooks/codex/*.sh`（Codex 6 阶段）：`PreToolUse`（方案 X 推送门禁 + 租约守卫，设 `BATON_STRICT_LEASE=1` 可在缺失/冲突租约时硬阻断）、`PostToolUse`（自动记 workbench + `lease-drift`）、`PreCompact`/`PostCompact` & `Stop`/`SessionEnd`（维护 `.agent-baton/last-anchor.json` 断点锚点，提醒未收尾租约与未快照改动）。
  - `hooks/antigravity-baton-hook.py`（Antigravity `PreInvocation` + `Stop`）：首轮完整注入上下文与救援提示，后续轮次注入轻量交付纪律提醒防止注意力漂移，`--stop` 落盘断点锚点。
- **紧凑路由 + 按需 Runbooks**：`template/AGENTS.md` 保持精简常驻路由，具体操作规程按需读取 `docs/runbooks/{session-start,handoff,release}.md` 与 `PROTOCOL.md`。
- **可观测性与全机巡检**：
  - `baton timeline` / `baton export` / `baton index rebuild`：可从 JSONL 一键重建指纹校验的 SQLite 加速索引（`index.sqlite3`）。
  - `baton doctor --hooks`：对比本机所有已注册仓库（含 linked worktree 与全局/局部 `core.hooksPath`）的生效钩子哈希，区分 `ok` / `drift` / `missing` 与潜在隐患 `shadowed(stale)`。
  - `baton doctor --security`：审计事件/交接目录权限（`0700`/`0600`）、异常软链、钩子权限、未忽略密钥文件与未脱敏凭据。
  - `baton doctor --fix`：幂等修复 CLI 软链、仓库 Hooks 与 `.gitignore`。
  - `baton eval`（`bin/baton-eval`）：内置 **9 项端到端自动化评测场景**（`conflict`、`recall`、`wip-history`、`ref-checkpoint-and-commit`、`five-section-gate`、`handoff`、`installer-repair`、`cross-account-handoff`、`offline-rescue`）。

---

## 8. 完整命令速查

> 所有带 `[项目路径]` 或 `[--project <路径>]` 的项目级命令在省略路径时**默认使用当前目录**；`log`、`remember`、`recall`、`why`、`timeline` 默认作用域为全局 workbench（需查单项目时传入 `--project` 或项目参数）。

### A. 项目作业、租约与交付

```bash
baton init [项目路径]                           # 显式注册 Git 项目，不改工作树
baton unregister [项目路径]                     # 从注册表移除项目
baton prune [--json]                            # 清理失效/重复注册（自动跳过未挂载的 /Volumes 外部盘）
baton status [项目路径] [--json]                # 查看 git 状态、活跃/过期租约（含 stale 标记）、待交接与 TODO
baton start [--project 路径] --tool T --summary '...' [--file F ...] [--session S] [--pid PID] [--intent read|write|delete|generate]
baton heartbeat [--project 路径] --tool T --session S [--summary '...']
baton finish [--project 路径] --tool T --session S --summary '...' [--issue ID:open|resolved:TEXT]
baton abort [--project 路径] --tool T --session S --summary '<中断原因>'
baton lease-break [--project 路径] [--session S] [-f/--force] [--stale]
baton lease-drift [--project 路径] --tool T --file F [--session S]
baton resolve <issue-id> [--project 路径] --tool T --text '<解决说明>'
baton checkpoint [--project 路径] [--tool T] --summary '...' [--session S] [--file F ...] [--mode ref|commit] [--auto]
baton checkpoints [项目路径] [--json]           # 列出活跃链式 [ref] 快照与未推送 WIP 提交
baton rollback [steps] [--project 路径] [--commit <sha> | --checkpoint <ref> | --undo] [--file F ...] [-f/--force]
baton commit [--project 路径] --summary '...' [-a/--all] [--file F ...] [--lease S] [--from-context] [--manifest JSON] [--type T] [--tier auto|compact|full] [--why ...] [--dry-run]
baton amend [--project 路径] [--summary '...'] [-a/--all] [--file F ...] [--why ...] [--dry-run]
baton trace [项目路径] [--ref HEAD] [--limit 10] [--json]
baton sync-git [项目路径] [--squash | --no-squash] [--no-push] [--from-context] [--manifest JSON] --summary '<type>(<scope>): ... [DONE]' \
  [--problem <现象> --cause <根因> --solution <方案> | --root-cause <JSON|@file>] [--release-note <TEXT>] [--file-note <PATH=说明>] [--verification <TEXT>] [--risk <TEXT>] [--rollback <TEXT>]
baton sync-git --all                            # 批量刷新所有注册项目的本地投影（不提交不推送）
```

### B. 多 CLI 异构舰队 (`baton fleet`)

```bash
baton fleet dispatch [--project 路径] --goal '...' --worker '<cli>:<ro|rw>:<task>' [--worker '<name>:<cli>:<ro|rw>:<task>'] \
  [--context-file path[:lines]] [--note '...'] [--isolation auto|cow|worktree] [--on <machine>] [--split]
baton fleet wait [run_id] [--any] [--timeout 300] [--json]
baton fleet collect [run_id] [--full <worker|all>] [--diff <worker|all>] [--json]
baton fleet send <worker> "<prompt>" [--run-id <id>] [--wait] [--timeout 180]
baton fleet apply [run_id] --pick <worker> [--json]
baton fleet clean [run_id] [--purge] [--json]
baton fleet list [--limit 15] [--json]
```

### C. 跨工具 / 跨账号交接与离线救援

```bash
baton sessions [项目路径] [--tool <slug>] [--exclude-session <id>] [--all-projects] [--limit 20] [--json]
baton handoff [--project 路径] --tool T --summary '...' [--account A] [--session S] [--to any|<tool>] \
  [--workstream W] [--from-session <id|path>] [--no-transcript] [--budget minimal|standard|verbose|full] \
  [--since-compact] [--before-user N] [--last N] [--goal ...] [--done ...] [--breakpoint ...] \
  [--decision ...] [--next ...] [--verification ...] [--constraint ...] [--rollback ...] [--context <text|@file>]
baton resume [项目路径] --tool T [--account A] [--session S] [--workstream W] [--handoff-id ID] \
  [--auto] [--rescue] [--from <source-tool>] [--from-session <id|path>] [--budget <preset>] \
  [--since-compact] [--before-user N] [--last N] [--no-accept] [--allow-same-tool] [--json]
baton pickup [--project 路径] --tool T [--accept] [--account A] [--session S] [--allow-same-tool] [--handoff-id ID] [--workstream W]
baton transcript <handoff-id> [--project 路径] [--search Q] [--turn N|A..B] [--tail N] [--user-only] [--failures] [--json]
baton handoff-dismiss [<handoff-id> | --stale-rescue] [--project 路径]
```

### D. 记忆、非项目事件、可观测与运维

```bash
baton workbench --tool T --summary '...' [--file /abs/path ...] [--session S] [--private]
baton remember --tool T --key <key> --category <decision|lesson|plan|preference|progress|project> --text '<事实>' \
  [--project P] [--file F ...] [--status active|superseded] [--verified] [--private] \
  [--scope S] [--source-session SID] [--confidence low|medium|high] [--expires-at ISO8601] [--superseded-by KEY]
baton recall [query] [--project P] [--category C] [--limit 20] [--top-k N] [--include-private] [--json]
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

## 9. 存储布局、投影契约与设计取舍

### 本地目录结构

```text
~/.agent-baton/                          # 全局注册中心与非项目账本 (0700)
├── projects.json                        # 已注册 Git 项目清单
├── workbench.jsonl                      # 非项目文件事件与全局记忆
├── index.sqlite3                        # 可丢弃重建的全局加速索引 (0600)
├── views/overview.md                    # 全局只读总览
├── archive/                             # 归档的历史 workbench 事件
├── hooks/                               # 用户级运行时 hooks & push gate 副本
└── backups/                             # 迁移备份

~/.config/baton/                         # 方案 X 物理门禁配置与签票（严禁 AI 读写）
├── approve_push.py                      # 人类终端签票辅助脚本
├── push-gate.json                       # 门禁策略配置（如 {"prompt": true}）
└── push-approved.json                   # 绑定 repo + HEAD + TTL 的人工预授权票据

<project>/
├── PROGRESS.md                          # 只读投影（内容防抖，不入 Git）
└── .agent-baton/                        # 本地状态目录（不入 Git，建议加入 .gitignore）
    ├── events.jsonl                     # 唯一项目事件真相源 (0600)
    ├── current.md                       # 精简状态投影（不含 private 事件）
    ├── index.sqlite3                    # 可重建项目 SQLite 索引 (0600)
    ├── last-anchor.json                 # Stop / Compact 自动写入的断点锚点
    ├── workstreams.json                 # 跨工具接力谱系与增量游标
    ├── archive.jsonl                    # 超 N 天心跳过期归档
    ├── handoffs/<handoff_id>/           # 权限 0700：三层无截断交接包
    │   ├── HANDOFF.md                   # 结构化 6 区块交接简报
    │   ├── bundle.json                  # 全量快照 + 损耗账本 + SHA256
    │   └── transcript.jsonl             # 脱敏完整规范化对话流
    └── fleets/<run_id>/                 # baton fleet 运行目录
        ├── brief.md                     # 共享上下文简报
        ├── manifest.json                # 舰队成员与沙盒元数据
        ├── workers/<name>.md            # 各成员完整输出报告
        └── pre-apply-backup-<name>/     # apply 前的原文件备份
```

### 核心设计取舍

- **唯一真相源与可丢弃缓存**：`events.jsonl` 与 `workbench.jsonl` 采用只追加 JSONL；`PROGRESS.md`、`current.md`、`overview.md` 与 `index.sqlite3` 均属可再生视图/索引，可随时从事件流无损重建。
- **可验证建议性租约 vs 操作系统强制文件锁**：Baton 不锁定操作系统文件句柄，不剥夺人类在编辑器直接改码的自由；同时通过 `PreToolUse` 守卫与 `PostToolUse` `lease_drift` 让并发冲突透明可见、可审计。
- **严格只读外部客户端存储**：跨工具救援从不反向修改 Claude、Codex、Antigravity、Alma、OpenCode、OpenBot、Grok、Pi、OMP 的私有数据库或会话文件，彻底隔离上游客户端升级破坏风险。
- **物理防抢跑与人类最终控制权**：AI Agent 永远不具备自行 `git push` 或修改门禁配置文件的权限，确保每一步远端发布都经过人类的真实环境验收与物理确认。

---

## 10. 兼容性、按需文档与许可

- **兼容旧命令入口**：[`bin/handoff`](bin/handoff) / [`bin/handoff-init`](bin/handoff-init)（原 `agent-handoff`）保留用于兼容历史脚本并转发至 `baton`，新接入请一律使用 `baton`。*(注：部分 AI CLI 内置名为 `handoff` 的普通聊天技能，与本项目完全无关。)*
- **完整协议与按需手册**：
  - 完整跨工具协作规范：[`PROTOCOL.md`](PROTOCOL.md)
  - 新会话启动清单：[`docs/runbooks/session-start.md`](docs/runbooks/session-start.md)
  - 跨工具/跨账号交接手册：[`docs/runbooks/handoff.md`](docs/runbooks/handoff.md)
  - 正式发版与五段式清单：[`docs/runbooks/release.md`](docs/runbooks/release.md)
- **开源许可**：[MIT License](LICENSE)

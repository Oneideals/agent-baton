<div align="center">

![Agent Baton Banner](docs/assets/hero-banner.svg)

# Agent Baton (`baton`)

**跨工具 · 跨账号 · 多 CLI 协同调度、零遗漏交接与物理级安全交付基础设施**

[![CI](https://github.com/Oneideals/agent-baton/actions/workflows/ci.yml/badge.svg)](https://github.com/Oneideals/agent-baton/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-v2.4-0EA5E9?style=flat-square)](#)
[![Python](https://img.shields.io/badge/python-3.11%2B%20%7C%20Hooks%20%26%20Cast%203.9%2B-34D399?style=flat-square)](#2-快速安装与-5-分钟上手)
[![Dependencies](https://img.shields.io/badge/dependencies-0%20%7C%20Stdlib%20Only-6366F1?style=flat-square)](#)
[![Rescue](https://img.shields.io/badge/session%20rescue-9%20Local%20CLIs-A78BFA?style=flat-square)](#5-跨工具跨账号零遗漏交接与-9-工具离线救援)
[![Cast & Fleet](https://img.shields.io/badge/multi--CLI-15%20Agents%20%7C%203%20Backends-10B981?style=flat-square)](#4-多-cli-协同双引擎baton-fleet-ask--dispatch)
[![MCP](https://img.shields.io/badge/MCP%20server-39%20Tools%20%7C%206%20Resources%20%7C%203%20Prompts-F59E0B?style=flat-square)](#7-长期记忆obsidian-复盘mcp-与全生命周期-hooks)
[![License: MIT](https://img.shields.io/badge/license-MIT-64748B?style=flat-square)](LICENSE)

[核心定位与近期更新](#1-它解决什么问题与能力全景) · [安装与快速上手](#2-快速安装与-5-分钟上手) · [租约与漂移检测](#3-核心机制租约防踩踏与漂移检测) · [多 CLI 协同双引擎](#4-多-cli-协同双引擎baton-fleet-ask--dispatch) · [零遗漏交接与救援](#5-跨工具跨账号零遗漏交接与-9-工具离线救援) · [快照、安全网与分级提交](#6-双锚点快照安全网与分级提交闭环) · [记忆 / MCP / Hooks](#7-长期记忆obsidian-复盘mcp-与全生命周期-hooks) · [命令速查](#8-完整命令速查) · [参与贡献](#10-开源治理参与贡献与许可)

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
| **轻量问策与并发赛马** | 要么切窗口手动贴 prompt，要么多 Agent 在主工作区互相覆盖 | **协同双引擎 (`baton fleet ask` & `dispatch`)**：15 类 CLI/ACP 一键无头会诊 + `hc`/`tmux`/`pty` 并行 PTY 写隔离沙盒 |
| **AI 绕过验收抢跑或误删改动** | 弹窗误拦日常提交或缺乏基线锚点导致毁灭清理不可逆 | **双锚点零污染快照 + 轻量安全网 + 传输层强护栏**：`pre-turn`/`post-turn` 零感留档、`undo` 回收站、`prepare-commit-msg` 自动整形与 `pre-push` 远端把关 |
| **排查结论随会话遗失** | 几小时排障换来的经验随聊天窗口关闭而彻底清零 | **按 Key 演进的长期记忆 (`remember` / `recall` / `why`)**：支持中文 bigram 相关度检索、作废链与 Obsidian 复盘 |
| **依赖 Agent“自觉调用”** | 上下文拥挤时模型忘记查询状态、记忆或遵守交付流程 | **MCP (`39` 工具) + 全生命周期 Hooks**：`SessionStart` / Codex 6 阶段 / Antigravity 自动注入与断点落盘 |

> ### 🆕 近期重点更新（v2.4+ 演进亮点）
>
> - **Headless 轻量会诊与 ACP 场景引擎 (`baton fleet ask` / `setup` / `show` / `scenes` / `member` / `models` / `set`)**：原生集成 15 类主流编码 CLI 与 ACP Agent（含 Codex、Claude Code、Antigravity、Gemini CLI、Grok、OpenCode、Hermes、OpenClaw、pi、DeepSeek Harness、ZCode、CodeBuddy、Qwen Code、Kimi Code、MiniMax）及 6 套内置工作流场景（`plan`、`critique`、`implement`、`review`、`ask`、`stop-review`），支持 `@file` 提示词、跨轮 `--resume` 与 `--env-file` 凭据隔离。
> - **`baton fleet` 三后端降级与 `racy-git` 零漏检沙盒**：全面支持 **`hc` -> `tmux` -> 零依赖 `pty`** 自动降级适配；沙盒差异采集引入 `git read-tree` 零 stat-cache 基准，彻底根除同长度跨秒修改在 Git diff 中的 `racy-git` 漏检隐患，并补强多轮 `round >= 2` 收敛判断与符号链接逃逸防护。
> - **MCP 服务升级至 39 Tools**：[`lib/baton_mcp.py`](lib/baton_mcp.py) 在 `hooks_drift` 与 `fleet_list` / `fleet_collect` / `fleet_show` / `fleet_ask` 之外，补齐 `fleet_job_start` / `fleet_job_list` / `fleet_job_status` / `fleet_job_result` / `fleet_job_cancel` / `fleet_job_trace` 及 `fleet_wait` / `fleet_send` / `fleet_stop` / `fleet_acknowledge` / `fleet_verify` / `fleet_apply` / `fleet_clean`，主对话无需反复拼装 Shell 命令即可编排舰队任务与巡检钩子漂移。
> - **双锚点快照、无弹窗安全网与自动提交规范化**：废弃弹窗阻塞，在写操作与生命周期入口自动记录 `pre-turn` 基线，毁灭清理命令前落盘 `refs/baton/undo/*` 备份；新增 `prepare-commit-msg` 自动剥离 AI 署名并补齐前缀与逐文件增删行数，日常常规提交统一采用紧凑规范，仅 `--release` / `[RELEASE]` 启用五段式；新增 `post-commit` 防漏提交提醒与 `pre-push` 主干 `main`/`master` 强推 `ALLOW_FORCE_PUSH=1` 守卫。

### 系统架构全景

![系统全景架构](docs/assets/system-architecture.svg)

### 模块能力矩阵

<details open>
<summary><b>点击展开 / 收起完整能力矩阵</b></summary>

| 模块领域 | 核心能力与近期增强 |
| --- | --- |
| **租约与协同** | `start` / `heartbeat` / `finish` / `abort`；4 小时硬过期与 7 天过期回看；`--intent`（`read`/`write`/`delete`/`generate`）、`--pid` 存活探测与 `lease-break --stale`；Codex `PostToolUse` `WRITE_TOOLS` 门控与 `lease-drift` 自动告警 |
| **多 CLI 并发与会诊** | **轻量会诊 (`fleet ask`)**：15 类 CLI/ACP 注册发现、`6` 内置场景 + `~/.config/agent-baton/scenes/` 自定义模板、`--acp` stdio JSON-RPC、敏感字段与递归防环保护。<br>**交互式 PTY 舰队 (`fleet dispatch`)**：`hc` / `tmux` / `pty` 三后端，APFS CoW / `git worktree` 隔离、`git read-tree` 精确 diff、`wait` / `collect` / `send` / `attach` / `apply` / `clean` / `adopt` / `list` |
| **跨工具 / 跨账号交接** | **L0+L1+L2 无截断交接包** + **9 工具只读本地会话救援 (`sessions` / `resume --rescue`)**；同工具跨账号原子过户；`Workstream Delta` 多跳增量摘要；`baton transcript` 流式溯源；`handoff-dismiss --stale-rescue / --all-pending` |
| **快照、回滚与原子提交** | `pre-turn`/`post-turn` 双锚点 `refs/baton/checkpoints/*` 零污染快照（Tree-SHA 去重、敏感文件单文件隔离、unborn HEAD 支持）；`baton commit` / `amend` / `trace`（日常 Tier 1 紧凑 / `--release` Tier 2 五段式 + `post-commit` 防漏提醒）；`rollback [--pre-turn]` 与 `--undo --force` 安全回滚 |
| **可逆安全网与 Git 7 件套钩子** | [`hooks/agent_push_gate.py`](hooks/agent_push_gate.py) 无弹窗安全网（自动留存 `pre-turn` 基线与毁灭清理 `undo` 备份，支持可选 `BATON_AGENT_BLOCK_PUSH=1`）；[`hooks/prepare-commit-msg`](hooks/prepare-commit-msg) 自动整形剥离 AI 署名；[`hooks/post-commit`](hooks/post-commit) 巡检遗漏文件；[`hooks/pre-push`](hooks/pre-push) 拦截未授权推送及主干 `main`/`master` 强推；[`hooks/pre-commit`](hooks/pre-commit) 密钥扫描 |
| **记忆、MCP 与全机巡检** | 按 Key 演进记忆（`remember` / `recall` / `why`）、`--private` / `--expires-at` / 同 Key 修订历史、中文 bigram 匹配、Obsidian 复盘 (`review`)；`baton-mcp` **39 Tools / 6 Resources / 3 Prompts**；`doctor --hooks / --security / --fix`；`baton eval`（10 场景 E2E）；`scripts/lint_docs_cli.py` 文档与契约检查 |

</details>

---

## 2. 快速安装与 5 分钟上手

### 环境要求与安装

- **运行环境**：**Python 3.11+**（Hooks 与 `baton_cast` 兼容 **Python 3.9+**）与 **Git**；**零第三方 Python 运行时依赖**。
- **Fleet 后端支持**：`baton fleet dispatch` 按 **`hc` (`herdr-core`) -> `tmux` -> 纯 Python 标准库 `pty`** 自动适配；`baton fleet ask` 支持本机已安装的任意编码 CLI 或 `--acp` 智能体。

```bash
# 1. 克隆开源仓库并链接 CLI
git clone https://github.com/Oneideals/agent-baton.git ~/.agent-baton
ln -s ~/.agent-baton/bin/baton ~/.local/bin/baton

# 2. 健康自检
baton doctor

# 3. 安装用户级 CLI 软链、Codex 6 阶段 Hooks 与斜杠技能 (/baton-handoff, /baton-resume, /baton-fleet)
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

# ── 场景 B：一键跨模型第二意见 / 代码审查（Headless 同步）───────────────────
baton fleet setup
baton fleet ask "检查当前未提交改动是否存在并发死锁风险" --scene review --diff HEAD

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

## 4. 多 CLI 协同双引擎（`baton fleet ask` & `dispatch`）

Agent Baton 把多智能体协同拆分为**零窗口无头会诊**与**交互式并行 PTY 沙盒**两条互补路径，共用统一的安全策略与场景契约：

![Baton Fleet 多 CLI 编排与写隔离](docs/assets/fleet-orchestration.svg)

### 模式一：Headless 轻量会诊与 ACP 引擎（`baton fleet ask / setup / show / scenes / member / models / set`）

适合"让另一个模型独立出方案 / 审方案 / 审改动 / 随口问一句"场景：单次同步调用、无需启动重型 PTY 面板，底层由 [`lib/baton_cast.py`](lib/baton_cast.py) 与 [`template/agents.json`](template/agents.json) 驱动。

- **开箱支持 15 类 CLI 与 ACP 智能体**：`codex`、`claude`、`antigravity`、`gemini`、`grok`、`opencode`、`hermes`、`openclaw`、`pi`（`pi-acp`）、`dsh`（DeepSeek Harness）、`zcode`、`codebuddy`、`qwen`、`kimi`、`minimax`。
- **6 大内置场景模板（[`template/scenes/`](template/scenes/)）+ 用户扩展（`~/.config/agent-baton/scenes/`）**：
  - `plan`（只读，`read`）：独立各出一份实现方案，对照依据核实；
  - `critique`（只读，`read`，`max_rounds: 2`）：对照方案核查事实出入、高/中/低风险与替代做法；
  - `implement`（可写，`write`）：边界清晰任务交办并要求返回改动/验证清单；
  - `review`（只读、`exec: false`、自动附带 `--diff`）：按轻重与"[查过/推测]"审查代码改动；
  - `ask`（只读，`read`）：卡壳或报错时快速听取第二意见；
  - `stop-review`（只读、`exec: false`、Stop Hook 场景）：可选收尾门禁，复核上一轮回复并输出 `ALLOW` 或 `BLOCK`（默认不启用）。
- **工程与安全保障**：
  - 支持 `@path` 读取长提示词文件，自动过滤 `.env`/密钥等敏感未跟踪文件并限制内联 diff 大小；
  - `--env-file <path>` 在子进程注入专用环境变量并自动清理宿主敏感凭据，密钥不落盘进 `cast.json`；
  - 内置 `max_rounds` 上限、调用冷却、只读场景工作树篡改快照对比（`lstat()`）以及 `ACP` 读写/执行权限精确门禁。

```bash
# 1. 自动扫描本机已安装的编码 CLI / ACP 工具并生成成员配置 (~/.config/agent-baton/cast.json)
baton fleet setup
baton fleet show                       # 查看可用成员、场景与当前默认路由

# 2. 注册自定义成员 / 小号配置（通过 --env-file 传入独立 API Key，不写入 cast.json）
baton fleet member claude-alt claude --env-file ~/.config/agent-baton/alt.env -- claude
baton fleet models codex               # 查询可用模型与推理强度选项
baton fleet set critique --order codex,claude --member codex --effort high

# 3. 发起轻量单轮或连续多轮会诊
baton fleet ask "请对照当前改动核查并发与回滚边界" --scene review --diff HEAD --to codex
baton fleet ask "@brief.md" --scene plan --me claude
baton fleet ask "按第 2 条建议收敛后再复核" --scene critique --resume codex:<session-id>
```

### 模式二：并行多路 PTY 舰队编排（`baton fleet dispatch / wait / collect / send / attach / apply / clean`）

适合"多个异构模型同时独立改代码赛马 + 只读红队并行审计 + 存活终端随时交互追问"场景，支持 **`hc`、`tmux` 与零依赖 `pty`** 三后端：

```bash
# 1. 原生新会话扇出：:ro: 共享目录但任务禁止修改；:rw: 获得 APFS CoW / git worktree 隔离沙盒
baton fleet dispatch \
  --goal "定位并发刷新令牌偶发 401 的根因并产出最小修复方案" \
  --context-file src/auth.py:40-130 \
  --context-file tests/test_auth.py \
  --note "必须向后兼容旧版 token schema" \
  --worker "audit:codex:ro:追踪 refresh_token 加锁顺序与竞态窗口" \
  --worker "redteam:grok:ro:寻找能击穿当前状态机的边界并发反例" \
  --worker "fix-pi:pi:rw:实现最小互斥锁修复并运行 pytest tests/test_auth.py" \
  --worker "fix-omp:omp:rw:实现备选修复并运行单测"

# 2. 等待汇合与交互接管
baton fleet wait --timeout 300        # 可加 --any 任意成员就绪即唤醒
baton fleet attach audit              # 直接接入活终端（pty/hc 下 Ctrl+\ 脱离）

# 3. 汇总有界结果与沙盒补丁
baton fleet collect
baton fleet collect --full audit
baton fleet collect --diff fix-pi

# 4. 向仍在运行的活终端追加指令 / 采纳胜出方案 / 清理现场
baton fleet send audit "redteam 指出第 88 行先解锁后写状态，请核实" --followup --wait
baton fleet apply --pick fix-pi       # 应用前预检符号链接越界与冲突，并保留 pre-apply 备份
baton fleet clean                     # 清理后台进程与沙盒（--purge 连带删除详单）
# 5. 浮窗实时查询（已知任务类别推荐显式 --task-type）
baton fleet dispatch --float --backend hc --task-type lookup \
  --goal "查询今日北京天气" \
  --worker "wx:codex:ro:查询今天北京天气、实时气温并附来源 URL 与查询时间"
```

> **任务类型说明（`--task-type`，默认 `auto`）**：支持 `auto`、`lookup`、`research`、`review`、`implement`、`plan`、`general`。`auto` 为每个 worker 独立走**本地保守规则**（非语义智能、不保证完美）：显式 `--task-type` > 已知 `--scene`（`plan`→`plan`、`review`/`critique`→`review`、`implement`→`implement`；`ask` 与自定义场景继续按任务文本推断）> 明确中英文任务词 > `:rw:` 兜底 `implement`、`:ro:` 兜底 `general`。**已知任务类别时推荐显式传 `--task-type`**，含糊任务使用 `general` 兜底或显式指定；`--task-type` 仅调整提示词与 `brief.md` 自动上下文（全 `lookup` 且无 `--scene` 时跳过 `git_facts` 与项目 `recall`），**不授予读写/执行权限，也不改变 `--scene` 权限与任务合同**。
>
> **显示模式说明（`dispatch`）**：显式 `--split` 需要本机已启动的 Herdr UI 或调用方所在的 `tmux` 会话，不能与 `--bg`、远程 `--on` 或 `pty` 后端组合。直接调用 CLI 且未指定显示方式时，远程、独立 tmux 会话和 PTY 会按 `background` 记录。可见分屏时实时检查主 Agent 的 Herdr tab / `tmux` window。只有主 Agent 自己时，本批 worker 与主 Agent 在同一 tab/window 分屏；只要还有任何其他窗格（哪怕其中的 CLI 已退出），本批就新建只包含本批 worker 的阶段 tab/window，不再挤压主 tab 或重排旧阶段。判断依据是主 tab 的实际窗格，不依赖当前焦点或全局历史；首批窗格全部关闭或移走后，下一批会再次在主 tab 分屏；`--stage <名称>` 可指定阶段标签，省略时使用任务名称＋批次短 ID；`--bg` 仅在后台 PTY 运行而不打开可见窗格；`--float` 仅支持本地 `hc` 后端且 Herdr UI 已运行时，在全部 worker 就绪并投递初始任务后仅对首个 worker 调用一次 `terminal.peek` 弹出悬浮窗（不触发分屏，条件不满足或与 `--bg`/`--split`/`--open`/`--on` 冲突时直接报错，不静默降级）。
>
> **自然语言派单路由**：技能先选择显示方式，再选择任务场景：**未指定时使用 `dispatch --split` 并显式选择 `hc` / `tmux`，明确浮窗用 `dispatch --float --backend hc`，明确无头才用 `fleet ask` 或 `dispatch --bg`**。单 worker、询问、调研、审查以及 `--scene ask` 不改变默认分屏；可见后端不可用时报告前提，不静默退到无头。可选 Claude Code 路由 Hook 的本人终端安装、验证与覆盖边界见[显示路由固化](docs/runbooks/fleet-display-routing.md)。
>
> **原生新会话权限（本地默认）**：`dispatch` 默认 `--permissions native`，为六种交互 CLI（Claude Code、Codex、Antigravity、Grok、pi、omp）启动加载自身账号、配置、MCP、skills/plugins 的新会话，并请求已授权的全权限执行模式；不需要父权限 JSON，不修改全局配置，也不因 `:ro:` 自动禁用 shell 网络或报告写入。`:ro:` 是禁止修改工作区的任务约束，不是强制只读沙箱；`:rw:` 隔离与 scene 合同不变。显式受限需求使用 `--permissions restricted`；远程 `--on` 默认仍受限。旧 `inherit + parent-context` 仅保留兼容。不同 CLI 的工具、父会话临时设置不会自动复制，实际认证、工具可用性、显式 deny/ask、Hook 与系统/组织策略仍适用；`dispatch` 启动阶段会自动确认目录信任与 Codex hooks review 对话框（CLI 自身可能据此持久化信任记录），但运行期显式拒绝与后续审批仍不自动确认，详见[原生会话与兼容权限模式](docs/runbooks/fleet-permission-inheritance.md)。`fleet ask` 是另一执行链，本次不改变。

> **受限模式公开网页读取（显式授权）**：本地 Codex `:ro:` worker 可通过 `--permissions restricted` 和重复 `--web-domain <精确域名>` 获得 GET-only `fetch_public_page` MCP 工具，例如 `--web-domain www.weather.com.cn`。此模式保留 shell 的 `network.enabled=false`，只预批准这一受控工具，不放开浏览器 / CDP，也不修改全局配置。原生模式使用 CLI 自身可用且已授权的网络/MCP 工具，不组合 `--web-domain`。能力合同、边界和历史三种 CLI 实测见[网络与 MCP 权限排查](docs/runbooks/fleet-network-permissions.md)。
>
> **沙盒可靠性保障**：`_run_sandbox_git_diff` 使用 `git read-tree <baseline_sha>` 构建零 stat-cache 临时索引，彻底避免相同字节长度原地修改在跨整数秒边界触发 Git `racy-git` 静默漏检；`:ro:` 成员在 `collect` 时校验工作区防脏改；`dispatch` 中途失败会尝试回滚。若无法确认终端已停止，保留沙箱与报告。清理失败时记录 `cleanup_failed`，可用 `baton fleet clean <run-id>` 重试。`clean` 失败返回退出码 `1`，即使指定 `--purge` 也会保留运行记录。
> 已确认终端 `missing` 视为已停止，hc 的 worker／自建父终端重复清理跳过已确认缺失的对象。通信失败、超时、非零退出或畸形状态不是消失证明，仍保留现场；当前 hc 缺失识别要求成功返回显式 `state=missing`，真实版本的 not-found 回执尚未实测核对。
>
> **应用与回合证据**：`apply` 在提取补丁前检查目标 worker。预检后会重新核对 worker、回合和补丁，并在项目事件锁内检查补丁涉及的路径。与活跃租约重叠时拒绝合并。仅接受已收敛且非工作中的 `done` / `idle` / `exited` 状态；工作中、阻塞、失败或状态不可确认时拒绝应用，先使用对应 run 的 `wait` / `attach` 处理。`collect --json` 新增 `round`、`report_exists`、`report_fresh`、`stale_report`；陈旧报告在摘要中标为 `[STALE]`，仍保留原始报告供查阅，不代表当前回合结论。新鲜度沿用报告时间戳基线，不等于报告质量验收；应用门禁也不是进程冻结或沙盒不可变保证。

> **暖回合存活与显式接管（`--outlive-parent` / `fleet adopt`）**：受监督的本地 `hc` 暖回合默认随协调者结束（die-with-parent，manifest `warm_lifetime=follow_coordinator`）。显式 `--outlive-parent`（需经校验的本地 `hc` 协调者 Agent 会话；场景可设 `outlive_parent: true`）让暖 worker 在协调者结束后继续存活：已投递的在途回合仍按严格证据规则结算，Tier-2 唤醒降级为 Tier-1 收件箱事件，未投递队列暂停为 `paused_coordinator_lost`，全部结算后可标记 `dormant_warm` 而 worker 保持存活；`fleet list/show/status/digest` 被动展示孤立/休眠状态，不自动清理或过期杀进程。协调者身份通过 `controller.json` 中的终端、会话指纹与 600 秒租约确认；只读命令不续租，包装器退回普通 shell 或会话指纹变化会记为 `coordinator_agent_session_ended` 并抑制 Tier-2。恢复时由新的存活协调者 Agent 终端显式执行 `baton fleet adopt [run-id] [--force]`（CAS 重绑、恢复暂停队列；旧租约仍新鲜时需 `--force`），`adopt` 本身不重发、不自动 ACK、不 apply/stop/clean。默认 die-with-parent 仅覆盖本地 `hc`；`tmux`/`pty` 后端可能独立于协调者存活，不在该租约与 Agent 会话校验范围内。
> **本地 tmux/pty 轮询监督（`--require-supervision`）**：本地 `tmux` / `pty` 默认保持传统交互式投递（非暖回合、非受监督）；显式传入 `--require-supervision` 时才启用暖回合轮询观察适配器：Steward 通过进程存活/退出事实、每回合 done sentinel 基线、可选 OSC 7501 状态与屏幕 prompt-ready/阻塞检测进行有界轮询，并把观察结果交给统一 evaluator 结算。能力降级为 `observation_mode=poll`：无事件流与轮次事件、自动投递确认（auto ACK）关闭、Tier-2 唤醒降级为 Tier-1 收件箱、无协调者租约（`fleet adopt` 会拒绝该 run）；发送前重新探测空闲/阻塞并只输入一次，超时或提交确认未知时不自动重发。轮询握手失败时 `--require-supervision` 直接失败并回滚，不静默降级；未传该选项的 tmux/pty 仍是原有 legacy 路径。
> **可选 Stop hook 加速器（`--stop-hook-accelerator`）**：仅用于已进入本地受监督暖回合（`stewarded` 且非 `--on` 远程）的 dispatch，是纯低延迟提示，**绝不作为结算证据，也非正确性必需**。启用时每个本地 worker 分配独立 `workers/<name>.stop-signal.jsonl` 信号路径并通过 `BATON_FLEET_STOP_SIGNAL` 传入环境：Claude Code 通过原本会话级 `--settings` JSON 合并注入 `Stop` hook（不修改用户设置，幂等；禁用了 hooks 或设置不是 JSON 时保持原样并说明原因）；其他本地 CLI 获得同一信号路径与环境变量，由用户自行安装的 Stop hook 调用 `lib/baton_fleet_stop_hook.py`（manifest 记录 `manual_hook_required`）。Steward 仅在一次全新有效记录上提前唤醒轮询睡眠、绕过一次屏幕读取节流并做一次快速跟进采样，同时把 `stop_signal_seen_at` 作为回合簿记持久化；信号缺失、过期、损坏、不可写、hook 注入失败或未启用都不影响观察/结算。manifest `accelerator.stop_hook` 记录 `requested`、`enabled`、`reason`、`mode=best_effort`、`required_for_correctness=false` 与逐 worker 注入结果；非 `stewarded` 或远程请求会显式记为 `enabled=false` 并给出原因，不静默退化。详见[运行、后台任务与故障排查](docs/runbooks/fleet-runtime-jobs.md)。
> **远端 `--on` 暖回合与受限能力降级（P2-E）**：本地 `hc` 协调者可在 dispatch 时以 `hc get` 与本地 `hc events` 快照校验远端 worker 标签；校验失败会回滚，不打开 sidecar、不投递提示。远端回合标为 `report_remote_unreachable=true`、有效 `report_writable=false`、`completion_evidence_policy=report_or_final`，本地绝不读取远端报告路径。`--final-evidence auto`（默认）下远端无本地 transcript 可用：不自动结算、不自动 ACK，记录 Tier-1 建议性 attention（`remote_final_evidence_unavailable`）并把诊断屏幕仅归档到 run 目录（不进入收件箱/digest 提示内容）。显式 `--final-evidence screen` 才通过 `hc read --json` 调用可判 `complete` 的稳定屏幕证据，级联为 `screen_final`（永不自动 ACK；无效/阻塞/报错/关闭后无预捕获则 `no_result_capture` Tier-2）；`strict` 一律要求报告并 `report_required_unwritable` Tier-2。`fleet collect`、MCP `fleet_show` 工具（`show_worker`）与 `fleet settle` 显示来源与警告（`remote_report_unreachable` / `screen_final`；CLI `baton fleet show` 仍是成员/场景指南），`settle` 文本输出包含 `report_absent` 与 `capture_paths`；终态 attention 回合可用 `fleet acknowledge` 显式解除（`attention_resolved`，清除 `paused_attention` 并允许队列推进）；`fleet send` 响应返回 `paused_reason`/`queue_paused_reason`，暂停时不再声称会自动投递；`fleet verify` 仍以命令与沙箱差异为准，不因降级证据自动通过。legacy 历史 run 不回溯、不补捕获。详见[运行、后台任务与故障排查](docs/runbooks/fleet-runtime-jobs.md)。
> **可选宿主看门狗守护进程（`baton fleet daemon`，P2-F）**：可选、非正确性必需；未安装守护进程时，活跃 CLI 命令的 lazy ensure 仍按原路径补建每 run Sentinel。`baton fleet daemon` 周期扫描已登记项目的 `.agent-baton/fleets`、私有 `non-git-fleets/*` 与 `--fleets-dir`，对缺失 Sentinel 的活跃受监督暖回合通过同一 `ensure_supervisor` 路径在 run lock 下补建：逐 run Sentinel 仍是唯一 leader（`steward.lock` flock、epoch/control/tombstone 权威不变），守护进程另持 `AGENT_BATON_HOME/fleet-daemon.lock` 单实例锁并写 `fleet-daemon.json` 心跳与 `fleet-daemon.log`。仅处理 `warm-round-v1` 且 `supervision.mode=stewarded`、有存活暖 worker 的 run，并须通过宿主所有权校验（poll run，或 controller 为 `attached`、租约新鲜、协调者终端经 `coordinator_identity_check` 确认为 Agent 会话且 `session_id` 指纹匹配）；legacy、降级/crash_loop、`closing/closed/provisional` 或缺失 control、tombstone、缺失/过期/异主 controller、包装 shell、全部 worker 已停止或 Sentinel 仍存活时一律跳过，启动前在 run lock 内重新校验。混沌加固：新 leader 持有 flock 后先清理旧死 leader 遗留的 steward 子进程再生成新子进程，steward 子进程发现 sentinel 父进程消失时自行退出；crash-loop（60 秒内重启 >5 次）降级 supervision、暂停队列为 `paused_no_supervisor` 并记录 Tier-2 `crash_loop` 事件与审计，守护进程不会复活降级 run；宿主睡眠/时钟跳变通过 wall/monotonic 差值识别，不误判心跳超时，stale `host_boot_id` 不会被当作存活 leader。用法：`baton fleet daemon --once --json` 单次扫描；`baton fleet daemon --status --json` 只读状态；`baton fleet daemon --print-service launchd|systemd --service-output PATH [--force]` 生成 LaunchAgent plist（`RunAtLoad`、`KeepAlive SuccessfulExit=false`）或 systemd `--user` unit（`Restart=on-failure`），输出文件默认拒绝覆盖且权限 0600；默认长驻循环响应 SIGTERM/SIGINT 干净退出。详见[运行、后台任务与故障排查](docs/runbooks/fleet-runtime-jobs.md)。
>
> **单成员停止与发送超时**：`baton fleet stop <worker> --run-id <id> --reason "<原因>"` 只停止指定 worker，保留沙盒、报告与可获取的终端文本快照；重复调用幂等，不影响其他成员。停止后 `wait` / `collect` 显示 `stopped`，不能再 `send` 或应用取消中的补丁，最终仍用 `clean` 清场。`send --wait --json` 区分 `delivered`、`settled`、`timed_out`：已投递但等待超时返回退出码 `2`，立即保存的回合不会丢失，**不要重复发送**，改用对应 run 的 `wait` / `attach`。提交确认丢失时 `delivered=null`，不推进回合，保存 `last_delivery_unknown=true` 。此时报告和完成标记不能确认本轮已完成，`apply` 和普通重发都会被拒绝。先用 `attach` 核实终端，仅在确认需要重试后使用 `send --force`。该选项也能覆盖场景轮数限制，不能复活已停止成员。

编排路线、开源工具对照、证据限制与后续优化见[多智能体编排调研与优化](docs/runbooks/fleet-orchestration-comparison.md)。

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

### 本地 Stdio MCP 服务（[`bin/baton-mcp`](bin/baton-mcp)）

零第三方依赖、不监听网络端口的 JSON-RPC 2.0 MCP Server（`SERVER_VERSION = 2.4.0`）：

| 能力面 | 数量 | 暴露清单 |
| --- | --- | --- |
| **Tools** | **39** | `status`, `start`, `heartbeat`, `finish`, `checkpoint`, `remember`, `recall`, `why`, `timeline`, `checkpoints`, `rollback`, `commit`, `amend`, `trace`, `doctor`, `handoff`, `pickup`, `sessions`, `resume`, `handoff_dismiss`, `hooks_drift`, `fleet_list`, `fleet_collect`, `fleet_show`, `fleet_ask`, `fleet_job_start`, `fleet_job_list`, `fleet_job_status`, `fleet_job_result`, `fleet_job_cancel`, `fleet_job_trace`, `fleet_wait`, `fleet_send`, `fleet_stop`, `fleet_acknowledge`, `fleet_verify`, `fleet_apply`, `fleet_clean`, `transcript` |
| **Resources** | **6** | `baton://status`, `baton://leases`, `baton://memories`, `baton://checkpoints`, `baton://issues`, `baton://handoffs` |
| **Prompts** | **3** | `session-start`, `pre-release`, `handoff-template` |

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
  - `baton doctor --fix`：幂等修复软链、钩子与 `.gitignore`；
  - `baton eval`（[`bin/baton-eval`](bin/baton-eval)）：内置 **10 个端到端自动化评测场景**；
  - [`scripts/lint_docs_cli.py`](scripts/lint_docs_cli.py)：静态自检文档中的 `baton` 命令参数、相对链接、场景模板、`agents.json` Schema 及密钥泄露。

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
baton finish [--project 路径] --tool T --session S --summary '...' [--issue ID:open|resolved|superseded:TEXT ...] [--push] [--squash | --no-squash] [--why ...] [--problem ... --cause ... --solution ... --tradeoff ... --compat ...] [--root-cause <JSON|@file> ...] [--release-note <TEXT> ...] [--file-note <PATH=说明> ...] [--verification <TEXT> ...] [--risk <TEXT> ...] [--rollback <TEXT>]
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

### B. 多 CLI 协同（`baton fleet`）

```bash
baton fleet setup [--json]
baton fleet show [--me <member>] [--json]
baton fleet scenes [--json]
baton fleet member <name> <kind> [--model M] [--effort E] [--env-file PATH] [--short S] [--label L] [--json] -- <cmd...>
baton fleet models <member> [--json]
baton fleet set <scene> [--order A,B] [--member M] [--model MOD] [--effort E] [--json]
baton fleet ask "<task>" [--project 路径] [--scene <id>] [--to <member>] [--me <member>] [--resume <member:sid>] [--diff <base>] [--model M] [--effort E] [--allow-dirty] [--force] [--allow-nested] [--json]
baton fleet dispatch [--project 路径] --goal '...' --worker '<cli>:<ro|rw>:<task>' [--context-file path[:lines]] [--note '...'] [--isolation auto|cow|worktree] [--backend auto|hc|tmux|pty] [--on <machine>] [--split] [--stage <阶段名称>] [--bg] [--float] [--open] [--scene <scene>] [--task-type auto|lookup|research|review|implement|plan|general] [--web-domain <精确域名>] [--permissions native|restricted|inherit] [--parent-context <私有JSON路径>] [--diff <base>] [--require-supervision] [--outlive-parent] [--stop-hook-accelerator] [--allow-nested] [--json]
baton fleet wait [run_id] [--project 路径] [--any] [--timeout 300] [--json]
baton fleet collect [run_id] [--project 路径] [--full <worker|all>] [--diff <worker|all>] [--json]
baton fleet send <worker> "<prompt>" [--project 路径] [--run-id <id>] [--wait] [--followup] [--force] [--timeout 180] [--json]
baton fleet stop <worker> [--project 路径] [--run-id <id>] [--reason "<原因>"] [--json]
baton fleet adopt [run_id] [--project 路径] [--force] [--json]
baton fleet daemon [--once] [--interval 10] [--status] [--fleets-dir PATH] [--print-service launchd|systemd] [--service-output PATH] [--force] [--json]
baton fleet attach <worker> [--project 路径] [--run-id <id>]
baton fleet apply [run_id] --pick <worker> [--project 路径] [--tool T] [--json]
baton fleet clean [run_id] [--project 路径] [--purge] [--json]
baton fleet list [--project 路径] [--limit 15] [--json]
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
├── views/overview.md                    # 全局只读总览
├── archive/ & backups/ & hooks/         # 归档历史、迁移备份与用户级 hooks

~/.config/agent-baton/                   # Cast / Fleet 成员与场景自定义配置
├── cast.json                            # 已扫描或自定义成员注册表 (0600)
├── cast-state.json                      # 冷却与使用轮次状态
└── scenes/<id>.md                       # 用户自定义场景模板（优先于内置模板）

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
    └── fleets/<run_id>/                 # baton fleet 运行目录、brief、报告与 pre-apply 备份
```

- **唯一真相源与可丢弃缓存**：事件均以只追加 JSONL 持久化，`PROGRESS.md`、`current.md`、`overview.md` 与 `index.sqlite3` 均属可再生索引与视图。
- **按需查阅文档**：[`PROTOCOL.md`](PROTOCOL.md)（完整协议）· [`docs/runbooks/session-start.md`](docs/runbooks/session-start.md) · [`docs/runbooks/handoff.md`](docs/runbooks/handoff.md) · [`docs/runbooks/release.md`](docs/runbooks/release.md) · [`template/AGENTS.md`](template/AGENTS.md) · [`bin/handoff`](bin/handoff)（兼容旧入口）。

---

## 10. 开源治理、参与贡献与许可

欢迎提交 Issue 与 Pull Request！

- **贡献指南**：请先阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)，了解零第三方依赖规范、测试与 [`scripts/lint_docs_cli.py`](scripts/lint_docs_cli.py) 验证流程；
- **安全政策**：安全漏洞或门禁绕过风险请遵循 [`SECURITY.md`](SECURITY.md) 通过 GitHub Security Advisories 私密上报；
- **持续集成**：每次推送与 PR 均通过 [CI 工作流](.github/workflows/ci.yml) 在 Linux（Ubuntu）执行静态检查与全量测试（macOS 由本地开发机验证）；
- **开源许可**：[MIT License](LICENSE)

### Native transport and durable fleet jobs

- `baton fleet ask "<task>" --to <member> --transport auto|cli|native --json` prefers native Codex app-server / Antigravity JSON protocols for real `codex`/`agy` binaries while retaining the CLI path as fallback.
- `baton fleet ask "<task>" --background --json` or `baton fleet job start "<task>" --to <member> --depends-on <job_id> --json` creates a durable background job. Inspect with `baton fleet job status|result|trace|list`; cancel with `baton fleet job cancel`.
- `--output-schema <file-or-json>` enforces structured JSON output; `--verify "<cmd>" --tests "<paths>"` adds a write-scene verification/tamper gate; `baton fleet verify <worker> --verify "<cmd>"` records a verification gate enforced by `baton fleet apply`.
- Full design and lifecycle notes: [Fleet runtime, jobs, schemas and verification](docs/runbooks/fleet-runtime-jobs.md).

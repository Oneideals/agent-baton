# Agent Baton

跨工具、跨账号的作业协调、零遗漏上下文交接与长期记忆，覆盖 **9 个本地 AI 编程工具**（Claude Code、Codex、Antigravity、OpenCode、Alma、OpenBot、Grok、Pi、OMP）及多账号无痛切换。

零外部依赖，纯 Python 3 标准库。

---

## 1. 它解决什么问题

当你在同一台机器上用多个 AI CLI 干活时，会遇到三件事：

**互相踩。** 两个工具同时改同一批文件，谁都不知道对方在动。Git 只在冲突发生后告诉你，不会提前拦。

**上下文不共享。** Codex 里做过的决定，Claude 下次开会话完全不知道。每个工具都从零开始。

**结论会丢。** 排查了两小时得出的结论，写在某次会话里，那次会话关掉就没了。

Baton 用三个机制对应这三件事：

| 机制 | 命令 | 作用 |
| --- | --- | --- |
| **租约（lease）** | `start` / `heartbeat` / `finish` | 动手前登记要改哪些文件；他人重叠时直接拒绝 |
| **事件（event）** | `workbench` / `resolve` | 追加式记录改了什么、为什么；不可篡改 |
| **记忆（memory）** | `remember` / `recall` | 按 key 存可复用结论，跨工具、跨会话检索 |

---

## 2. 安装

```bash
git clone https://github.com/Oneideals/agent-baton.git ~/.agent-baton
ln -s ~/.agent-baton/bin/baton ~/.local/bin/baton
baton doctor
```

需要 Python 3.11+ 与 git。`doctor` 会检查存储可写、锁可用、注册表可解析。

---

## 3. 五分钟上手

```bash
# 在 Git 项目里干活 —— 先登记租约
baton start --project ~/code/myapp --tool claude --session fix-auth \
  --summary '修复登录态过期后的静默失败' \
  --file ~/code/myapp/src/auth.py

# 超过 4 小时的作业必须发心跳续期（见 §5 的坑）
baton heartbeat --project ~/code/myapp --tool claude --session fix-auth

# 收尾，可带未解决问题
baton finish --project ~/code/myapp --tool claude --session fix-auth \
  --summary '根因是刷新令牌被并发请求覆盖；已加互斥' \
  --issue 'retry-backoff:open:重试退避仍是固定间隔'

# 不在 Git 项目里的改动（改 dotfiles、系统脚本等）
baton workbench --tool claude --file ~/.zshrc --summary '加 PATH 前缀避免 npm 全局包被覆盖'

# 存一条可复用结论
baton remember --tool claude --key npm-prefix-collision --category lesson \
  --text 'npm 全局前缀与 nvm default 冲突时，postinstall 会抢改 ~/.local/bin 软链'

# 下次开工先查
baton recall npm
```

---

## 4. 命令参考

### 项目作业

```bash
baton init <project>                     # 显式注册 Git 项目，不改工作树
baton unregister [project]               # 注销已注册的 Git 项目
baton prune                              # 清理已失效或重复的注册项目
baton install-hooks [--git] [--antigravity] # 安装 Git 门禁或注册 Antigravity Hook
baton status <project>                   # 查活跃租约、未决问题、git 事实
baton start --project P --tool T --session S --summary '...' --file F [--file F2 ...]
baton checkpoint --project P --tool T --summary '...' [--session S]  # 本地快照（防后悔，秒回退，不推送）
baton checkpoints [project]                                          # 列出所有待发版的未推送本地快照与回退指令
baton rollback [steps] [--commit <sha>] [--file F] [-f/--force]      # 回退快照（支持 --file 精准局部回滚特定文件）
baton heartbeat --project P --tool T --session S
baton finish --project P --tool T --session S --summary '...'         # 收尾并释放租约（不碰 git;发版见 sync-git）
baton sync-git [project]                  # 显式发版:默认保留每次提交并推送（人主动发起）
baton sync-git [project] --squash         # 显式把所有 WIP 快照压缩成一个发版提交
baton abort --project P --tool T --session S --summary '<中断原因>'
baton lease-break [--session S] [-f/--force] [--stale]              # --stale 只清登记进程已消失的死租约
baton status <project>                    # 输出中 [stale: process gone] 标记进程已消失的租约
baton resolve <issue-id> --project P --tool T --text '<如何解决的>'
baton sync-git [project]                     # 显式单项目:保留提交历史并推送(人主动发起)
baton sync-git --all [--no-push]             # 批量:只刷新本地投影,不提交、不推送投影
```

### 跨工具 / 跨账号零遗漏交接与离线救援 (Handoff, Resume & Rescue)

支持 9 工具只读本地会话发现（`claude` / `codex` / `antigravity` / `opencode` / `alma` / `openbot` / `grok` / `pi` / `omp`），三层无截断交接包（L2 意图 + L1 事实 + L0 高信噪比原始对话蒸馏 + 完整可检索 `transcript.jsonl`），以及同工具跨账号原子租约过户与多跳工作流增量 Delta：

```bash
# 1. 只读发现当前项目在 9 个工具里的近期本地会话
baton sessions . [--tool claude] [--all-projects] [--limit 20] [--json]

# 2. 计划内换账号/换工具前，导出无截断交接包 (.agent-baton/handoffs/<id>/)
baton handoff --project . --tool claude --account acct-a --session s-a \
  --to any --workstream pay-refactor --summary 'JWT 验签重构' \
  --goal '完成验签并兼容旧 webhook' --breakpoint 'src/jwt.py:40 签名格式不匹配' \
  --decision '放弃同步阻塞重试，改用指数退避' --next '修复 timestamp drift 并补单测' \
  --verification 'pytest tests/test_jwt.py -> ValueError' --constraint '不破坏旧接口' \
  --rollback 'baton rollback' --file src/jwt.py

# 3. 切到新账号（支持同工具不同 --account/--session）或新工具，一键认领并载入完整交接上下文
baton resume . --tool claude --account acct-b --session s-b [--workstream pay-refactor]

# 4. 账号额度突然耗尽、来不及执行 handoff 时：直接离线救援最近本地会话（严格只读）
baton resume . --tool codex --session cx-new --rescue [--from claude] [--from-session <id>]

# 5. 按需检索交接包里的完整原始对话（不污染初始上下文窗口）
baton transcript <handoff-id> --project . --search 'webhook'
baton transcript <handoff-id> --project . --failures
baton transcript <handoff-id> --project . --turn 5..15

# 6. 传统查看/认领接口（完全向后兼容，新增 --account / --allow-same-tool / --handoff-id / --workstream）
baton pickup --tool codex                  # 查看待接力信封
baton pickup --tool codex --accept         # 认领接力并载入上下文
```

### 非项目文件

```bash
baton workbench --tool T --file /abs/path --summary '...' [--private]
```

### 长期记忆

```bash
baton remember --tool T --key <稳定key> --category <decision|lesson|plan|preference|progress|project> \
  --text '<事实>' [--project P] [--status superseded] [--verified] [--private]
baton recall [query] [--project P] [--category C] [--limit 20] [--top-k N]  # 检索记忆(相关度排序;top-k;中文按 bigram 部分匹配)
baton recall --include-private                   # owner 通道:私有记忆默认任何 recall 都不返回
```

同 key 再次 `remember` 会覆盖旧值。判定为错误的记忆用 `--status superseded` 作废，而不是删除——作废保留了「曾经这样认为」的记录。

`--private` 的记忆不进入任何视图、任何 `recall` 结果（防泄漏是默认）；主人需要时用 `baton recall --include-private` 显式读取。

### 运维

```bash
baton log [project] [--kind K] [--limit 20]   # 只读事件流(默认全局 workbench;最新在前)
baton overview      # 生成跨项目总览
baton doctor        # 健康检查
baton archive --retain 500 [--project-keep-days 7]   # --project-keep-days 把超 N 天的 heartbeat 移入各项目归档
baton review [--date yesterday] [--vault <path>]   # 渲染每日复盘到 Obsidian
```

---

## 5. 必须知道的行为

### 租约 4 小时后自动过期

`lib/baton_core.py` 顶部 `LEASE_HOURS = 4`。超过该时限且期间**没有 heartbeat 事件**的租约不再计入活跃集。

表现具有欺骗性：`baton start` 正常返回 session id，四小时后 `baton status` 报 `active-leases: 0`，随后 `baton finish` 以 `no active lease` 失败。

**长作业必须周期性发心跳**，否则租约静默失效，你以为受保护实际没有。

过期不再完全静默：`status` 会列出**近 7 天内过期且未收尾的租约**（`recently-expired-leases`，PROGRESS.md 里也有对应小节），崩溃残留可直接 `baton lease-break --stale` 清掉。

### 租约按文件重叠判定

`start` 会拒绝与现有活跃租约有文件交集的请求。**不带 `--file` 的租约视为覆盖整个项目**——任何新的 `start` 都会被它挡住，反之亦然：

```
ERROR: active baton lease overlaps requested files
```

这是设计如此。撞上了应当停下来协调，或改用独立的 git worktree。

### 敏感内容会被拦

`summary` 与记忆文本里禁止出现密钥、token、cookie、完整命令输出与隐藏推理。`sync-git` 在提交前会过滤命中密钥模式的暂存文件。敏感元数据用 `--private` 标记，它不会出现在生成的视图里。门禁钩子的唯一测试旁路是 `BATON_TEST=1` 环境变量。

### PROGRESS.md 是本地只读投影

它由 baton 生成，不要手改——下次同步会被覆盖。它、`.agent-baton/` 与 `.agent-baton.md` 都必须留在本地，不进入 Git 历史；`checkpoint`、`sync-git` 与 `sync-git --all` 都会把它们从暂存区移除。

### 自动同步只刷新本地投影，不提交源码

`sync_all_projects_git`（定时器与 `sync-git --all` 走的路径）只写 `PROGRESS.md` 与 `.agent-baton/`，不创建提交，也不推送。你未完成的源码和你已经暂存的源码都不会被动。

显式的单项目 `baton sync-git <path>` 与 `finish --push` 默认保留每次提交的历史，不在发版时压缩；需要压缩时显式传 `--squash`。已推送的单次提交要回滚，优先使用 `git revert <sha>`，不要用 `baton rollback` 改写公开历史。

正式发版提交使用五段正文：`## 1. 变更摘要`、`## 2. 根因与决策`、`## 3. 官网/用户端发布日志`、`## 4. 实现与验证`、`## 5. 风险、回滚与待办`。第 3 段只写用户可感知的变化，可直接复制到官网更新日志；第 4 段写内部文件、实现细节和验证证据。WIP、`checkpoint(...)`、`chore(baton)`、Merge、fixup 与 squash 提交豁免五段检查。

BATON 生成的提交正文不写 `Agent Tool:`、`Session ID:` 或智能体 `Co-Authored-By:`；协作者只保留 GitHub 账户本人。

---

## 5.1 按需运行手册

- `docs/runbooks/session-start.md`
- `docs/runbooks/release.md`
- `docs/runbooks/handoff.md`

## 6. 存储布局

```
~/.agent-baton/
├── projects.json                    显式项目注册表
├── workbench.jsonl                  非项目文件事件
├── views/overview.md                生成的跨项目总览
├── archive/                         归档的 workbench 事件
└── backups/                         迁移备份

<project>/
├── PROGRESS.md                      只读投影：进度、租约、未决问题
└── .agent-baton/
    ├── events.jsonl                 追加式原始事件（0600）
    └── current.md                   生成的项目状态（不含 private 事件）
```

`events.jsonl` 是唯一的真相源，其余都是可再生的投影。建议把 `.agent-baton/` 与 `PROGRESS.md` 都加进 `.gitignore`——源数据不入库，由它生成的报告也没有理由入库。

---

## 7. 设计取舍

**追加式而非可变。** 事件只追加不修改，所以历史不会被悄悄改写。`current.md` 与 `PROGRESS.md` 随时可从 `events.jsonl` 重建。

**租约是建议性的，不是强制锁。** 它拦不住绕过 baton 直接改文件的工具，目标是让「有人正在改这批文件」这件事可见。

**记忆按 key 而非按时间。** 同一件事的最新认知覆盖旧的，避免 recall 时拿到互相矛盾的多个版本。

---

## 8. 兼容性说明

旧名 `agent-handoff` / `handoff` 的入口仍然存在并转发到 `baton`，仅为兼容历史配置。新代码请一律用 `baton`。

注意：某些 AI CLI 里有个叫 `handoff` 的会话技能（写临时交接文档），与本项目无关。改名正是为了消除这个歧义。

---

## 9. 协议

多 agent 协作的完整约定见 [`PROTOCOL.md`](PROTOCOL.md)——包括何时登记租约、摘要里写什么不写什么、以及跨工具接力的规范。

## 10. 许可

MIT

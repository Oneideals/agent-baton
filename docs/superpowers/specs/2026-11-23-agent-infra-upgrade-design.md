# Agent Baton 多智能体基础设施升级设计

日期：2026-11-23

## 意图

把 `agent-baton` 从“靠 AGENTS.md 提醒 Agent 使用的 CLI”升级为“Agent 运行时天然可见、可验证、可审计的协作基础设施”。升级覆盖 P0–P3：MCP 接入、生命周期 hook、AGENTS 路由化与记忆分层、租约验证、安装修复、可观测性与评测。

## 现状

当前实现已经有：

- 追加式事件流、租约、心跳、handoff/pickup、长期记忆、本地投影；
- Git `commit-msg`、`pre-push` 门禁和五段式正式发版；
- `session-context.sh` 在 SessionStart 注入会话约定；
- 单机零外部依赖的 Python CLI。

主要缺口：

- Agent 必须“记住”调用 CLI，缺少标准工具发现面；
- 生命周期覆盖只有 SessionStart，缺少写入前、压缩前后、停止时等关键节点；
- `AGENTS.md` 与协议说明容易变成规则堆叠，缺少按需加载层次；
- 租约是建议性的，没有“实际改了哪些文件”的验证；
- 安装依赖手工步骤，`doctor` 只能检查不能修复；
- 测试偏单元回归，缺少贴近多 Agent 场景的端到端评测。

## 目标

### P0 MCP 化接入

- 提供本地 stdio MCP server `baton-mcp`。
- Tools 暴露：`start`、`heartbeat`、`finish`、`checkpoint`、`checkpoints`、`rollback`、`remember`、`recall`、`why`、`timeline`、`doctor`、`handoff`、`pickup`、`sessions`、`resume`、`transcript`、`status`。
- Resources 暴露：`baton://status`、`baton://leases`、`baton://memories`、`baton://checkpoints`、`baton://issues`。
- Prompts 暴露：`session-start`、`pre-release`、`handoff-template`。
- MCP 层只封装现有 `Store` 能力，不复制业务逻辑。

### P1 生命周期 hooks

- 支持 Codex 生命周期事件：`PreToolUse`、`PostToolUse`、`PreCompact`、`PostCompact`、`Stop`、`SessionEnd`。
- 保留现有 SessionStart 注入。
- `PreToolUse` 写文件前检查租约重叠，缺租约时输出结构化警告；严格模式可阻断。
- `PostToolUse` 记录 touched files 到当前 session 事件。
- `PreCompact`/`PostCompact` 保存并重新注入关键状态。
- `Stop`/`SessionEnd` 检查未收尾租约和未 checkpoint 改动。

### P1 AGENTS 路由化与记忆分层

- `AGENTS.md` 只保留最小 always-on 契约和按需读取入口。
- `PROTOCOL.md` 继续承载完整协议。
- 新增 `docs/runbooks/*.md`，按需加载具体流程。
- 记忆新增结构字段：`scope`、`source_session`、`confidence`、`expires_at`、`superseded_by`。
- 新增 `baton why <key>` 展示记忆来源与演进链。

### P2 可验证租约与安装修复

- 租约新增 intent：`read`、`write`、`delete`、`generate`。
- `PostToolUse` 的 touched files 与登记文件对比，生成 `lease_drift` 事件。
- `handoff/pickup` 支持租约所有权转移。
- `doctor --fix` 修复 CLI symlink、hooksPath、项目 `.gitignore`。
- `install --user` / `install --project` 提供一键安装。

### P2 可观测性与状态一致性

- 新增 `timeline`、`why`、`export`、`doctor --security`。
- 事件追加增加单调 `seq` 和 `actor`，旧事件兼容。
- SQLite 作为可选索引层，JSONL 仍是唯一真相源。
- 明确远程同步冲突模型：事件追加按 seq/时间戳合并；memory key 采用显式版本或 last-writer-wins。

### P3 评测与 dogfooding

- 新增 `baton eval`，运行一组场景化测试。
- 场景包括：多 Agent 文件冲突、新会话召回、WIP 历史保留、五段式门禁、定向 handoff、安装修复。
- 评测结果输出 JSON 与人类可读摘要。

## 非目标

- 不把租约改成操作系统级文件锁。
- 不自动 push、不绕过 `USER_APPROVED=1`。
- 不重写历史、不改既有 Git 提交。
- 不引入必须安装的三方 Python 依赖；MCP server 若不依赖 SDK，则实现最小 stdio JSON-RPC 兼容层。
- 不删除旧 CLI 命令或破坏现有调用方。

## 关键决策

### 决策 1：MCP server 实现方式

采用“无第三方依赖的 stdio JSON-RPC 最小实现”，先实现 MCP 必需方法 `initialize`、`tools/list`、`tools/call`、`resources/list`、`resources/read`、`prompts/list`、`prompts/get`。如果后续官方 Python SDK 稳定且被项目接受，再替换传输层，不影响 `Store` 接口。

代价：需要自己维护协议兼容细节；收益：符合项目零依赖原则，可立即本地使用。

### 决策 2：hooks 分发而不是替换 session-context

新增独立脚本 `hooks/codex/*.sh`，由安装器注册到 Codex 配置。现有 `session-context.sh` 保持兼容。这样不影响已有会话，也便于逐项启停。

代价：安装配置更复杂；收益：升级风险低，符合 hook 生命周期模型。

### 决策 3：租约是“可验证协议”，不是强制锁

`PreToolUse` 默认只产生结构化警告和事件；严格模式通过配置开启阻断。否则会破坏用户直接在编辑器里修改文件的自由。

代价：仍可绕过；收益：保持 Baton 轻量和非侵入。

### 决策 4：SQLite 是可选索引，不是新真相源

`events.jsonl` 继续是唯一真相源。SQLite 只加速 timeline、recall、overview。索引丢失可重建。

代价：多一层一致性维护；收益：避免迁移风险。

## 架构

```text
Agent / IDE / CLI
  └── MCP server (baton-mcp)
        └── Store (现有核心)
              ├── events.jsonl  (truth)
              ├── leases / memories / handoffs
              ├── projections: PROGRESS.md, current.md, overview.md
              └── optional SQLite index

Codex lifecycle hooks
  ├── SessionStart   -> inject compact context
  ├── PreToolUse     -> lease guard / drift warning
  ├── PostToolUse    -> record touched files
  ├── PreCompact     -> save state
  ├── PostCompact    -> re-inject state
  ├── Stop           -> unfinished work guard
  └── SessionEnd     -> final event / reminder

Git hooks
  ├── commit-msg     -> five-section formal release enforcement
  └── pre-push       -> USER_APPROVED gate
```

## 实施顺序

1. P0：MCP server 与最小 JSON-RPC 协议。
2. P1：生命周期 hooks + AGENTS 路由化 + 记忆字段扩展。
3. P2：租约验证、安装修复、可观测性、SQLite 索引。
4. P3：eval suite 与 dogfooding。

每个阶段独立测试，可单独发版。

## 数据与接口兼容

- 所有新事件字段必须向后兼容；旧事件缺字段时视为默认值。
- CLI 参数只新增，不重命名。
- `AGENTS.md` 生成器若存在，必须保留用户自定义段落。
- `doctor` 默认只读，修复只在 `--fix` 下执行。
- `install` 默认不覆盖已有钩子，除非 `--force`。

## 安全与隐私

- MCP server 只在本地 stdio 运行，不监听网络端口。
- Resources 不返回 private 事件，除非调用方显式使用已有 owner 通道。
- hook 脚本不得把完整命令输出或 secret 写进事件。
- `doctor --security` 检查钩子路径、权限、异常符号链接与疑似密钥文件。
- `export` 默认脱敏；完整导出需显式 `--include-private`，仅 owner 可用。

## 验收标准

- MCP 握手、tools/resources/prompts 列表与调用均有自动化测试。
- 生命周期 hook 对允许、警告、阻断三类路径有测试。
- AGENTS 路由模板与完整协议分离，文档测试通过。
- 记忆新字段可读写，`why` 能展示演进链。
- `doctor --fix`、`install --user/--project` 在临时 HOME/临时仓库中通过测试。
- timeline/export/security 和 SQLite 索引可验证。
- `baton eval` 覆盖至少 6 个核心场景。
- 全量 `pytest -q` 通过，且不引入必须安装的三方依赖。

## 回滚

- 每个阶段独立发版，可用 `git revert <release-sha>`。
- MCP 与 hooks 均通过安装器注册，可单独卸载。
- SQLite 索引可删除后从 JSONL 重建。
- 新事件字段向后兼容，不需要数据迁移回滚。

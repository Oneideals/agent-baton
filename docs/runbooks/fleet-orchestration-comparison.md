# 多智能体编排调研与优化

调研日期：2026-12-12。通过 `baton fleet ask --scene ask --to codex` 获取只读调查报告，协调者随后核查关键代码、补充官方文档证据并实施最小安全改动。

> **结论**：Baton 是面向异构编码 CLI 的进程级编排与隔离层，不是程序内的 Agent 图运行时。应先强化回合证据与补丁应用边界，而不是直接引入完整 Agent 框架或重写现有后端。

## 1. 范围与证据等级

“所有开源工具”无法穷尽。本轮覆盖图运行时、工作流、多 Agent 协作、轻量 SDK、编码平台与 CLI 插件等主要路线。

- **Codex 调查**：外部资料主要来自实时搜索摘要；直接抓取正文失败，不能将摘要称为逐页全文核验。下表是能力层比较，不是版本化 API 或许可证审计。
- **协调者复核**：重点核查本仓库的 `collect`、`apply_worker`、worker 状态判定与现有回合基线；通过 Context7 补充 LangGraph 官方检查点与人工中断文档，并直接读取 Microsoft Agent Framework 仓库页、OpenAI Agents SDK 多 Agent 文档和 CrewAI Flows 官方页面。
- **只读门禁**：Codex 返回了报告，但调查期间主工作区有额外变化，Baton 快照门禁触发，调用退出码为 `3`。只凭快照不能确定变更来源，不据此删除或回滚其他工作。
- **许可证与维护状态**：未全文核验的结论不采纳；不确认任何具体发布日、维护模式或项目更名。源码可见不等于 OSI 开源，商业产品也不纳入开源清单。
- **隔离边界**：图调度、独立对话上下文和操作系统文件权限是不同机制，不能互相替代。

## 2. 代表工具与编排机制

以下来源由 Codex 提供；协调者补充复核了 LangGraph 官方文档片段、Microsoft Agent Framework 仓库页、OpenAI Agents SDK 多 Agent 文档及 CrewAI Flows 页面，其余条目未逐项全文复核。各项目的功能与存储后端随版本变化，需要选型时再验证。

| 工具与来源 | 类型与执行模型 | 状态、依赖与恢复 | 权限与运行边界 |
|---|---|---|---|
| [LangGraph](https://github.com/langchain-ai/langgraph) | 图状态机；并行、分支、循环、主管与交接 | 图状态、检查点、恢复和人工中断 | 图运行时本身不替代执行工具的文件沙箱 |
| [AutoGen](https://github.com/microsoft/autogen) | 事件驱动、多 Agent 消息与群聊 | 会话、消息、状态保存；不等于统一 DAG | 执行器与用户代理提供不同权限边界 |
| [Microsoft Agent Framework](https://github.com/microsoft/agent-framework) | Agent 与工作流；顺序、并行、交接等 | 类型化状态、工作流与恢复机制 | 人工参与与工具运行权限需分别配置 |
| [CrewAI](https://github.com/crewAIInc/crewAI) | Crews 角色协作；Flows 事件工作流 | 任务输出、共享记忆、Flow 状态 | guardrails 与执行工具沙箱是不同层 |
| [OpenAI Agents SDK](https://github.com/openai/openai-agents-python) | 代码优先；handoff、工具和 guardrails | session 历史；不等同于持久化工作流检查点 | 工具审批与 tracing；文件隔离另行实现 |
| [smolagents](https://github.com/huggingface/smolagents) | 单 Agent 为主，可通过 managed agents 委派 | 执行步骤与记忆；不是通用工作流引擎 | 本地或沙箱执行器，取决于配置 |
| [Agno](https://github.com/agno-agi/agno) | Agents、Teams、Workflows；并行与路由 | session、状态与工作流存储 | 人工确认和工具权限需按配置核实 |
| [PydanticAI](https://github.com/pydantic/pydantic-ai) | 类型安全 Agent、委派和图能力 | 消息历史；可集成 durable execution 后端 | 类型验证与工具审批不等于文件沙箱 |
| [Semantic Kernel](https://github.com/microsoft/semantic-kernel) | plugins、Agent 与 Process 编排 | 进程与状态管理；需核实所选组件 | filters、工具执行与人工参与 |
| [LlamaIndex Workflows](https://github.com/run-llama/workflows) | 类型化事件、steps、分支和并发 | Context 与事件驱动状态 | workflow-first，不天然等于多 Agent |
| [MetaGPT](https://github.com/FoundationAgents/MetaGPT) | 角色 SOP 与协作流水线 | 共享消息、角色产物与上下文 | 不应默认其具备通用持久化和隔离保证 |
| [CAMEL](https://github.com/camel-ai/camel) | role-playing、Workforce 与任务分解 | 消息、任务与共享记忆 | 工具配置与人工参与机制需分别核实 |
| [OpenHands](https://github.com/OpenHands/OpenHands) | 编码 Agent 平台与任务委派 | session、runtime 与任务状态 | 沙箱运行环境；不是通用图框架 |
| [oh-my-opencode](https://github.com/code-yeongyu/oh-my-opencode) | OpenCode 相关插件、专用与后台 Agent | 继承宿主会话与项目上下文 | 许可证未复核，仅作生态比较，不断言 OSI 开源 |
| [Gemini CLI](https://geminicli.com/docs/core/subagents/) | 编码 CLI 与子 Agent | 独立上下文、会话 | 子 Agent 具体可用性与权限依版本核实 |
| [OpenCode](https://opencode.ai/docs/agents/) | primary/subagent 与 Task 委派 | session 与独立上下文 | per-agent permissions；本条仅有官方入口，未实时核验正文 |

Claude Code 的 subagents 也可作为编码工具路线的对照，但其商业产品身份不属于本轮开源清单。微软相关项目的后继关系、维护状态与迁移建议需要再查官方全文，本轮不据此做选型决定。

### 2.1 跨工具共同规律

- **执行模型**：图引擎显式表达节点与边；角色框架强调主管、群聊或任务委派；CLI 编排层强调真实进程、会话与工作目录。
- **依赖与数据传递**：类型化 state/events 比自由文本报告更易验证，但要额外设计 schema、版本和失败传播。
- **持久化**：对话历史、终端存活、manifest 和工作流检查点不是同一种恢复保证。
- **人工审批与隔离**：审批是决策门禁；执行器、容器或 CLI 原生沙箱才约束操作范围。
- **失败与预算**：重试、超时、取消和 token/费用预算需要分别核实，不能从“支持多 Agent”推导出来。
- **可观测性**：框架常提供 tracing 或遥测接口；编码 CLI 层通常以终端、日志、hooks 和会话记录为主。

### 2.2 协调者补充核验的官方证据

[检查点文档](https://docs.langchain.com/oss/python/langgraph/checkpointers)明确区分 `exit`、`async`、`sync` 持久化模式，并描述人工参与、时间旅行和故障恢复。不能笼统称所有运行方式都具有相同的崩溃恢复保证。

[人工中断文档](https://docs.langchain.com/oss/python/langgraph/interrupts)要求 checkpointer 和 thread ID，暂停后保存状态并等待恢复。这种机制值得借鉴，但不能用 Baton 的 PTY 会话存活或 JSON manifest 冒充同等的 durable execution。

[Microsoft Agent Framework 仓库页](https://github.com/microsoft/agent-framework)列出 sequential、concurrent、handoff、group collaboration，以及 checkpointing、human-in-the-loop；页面显示 MIT 许可证。README 链接 AutoGen 和 Semantic Kernel 迁移指南，但这不能证明它们已进入某种维护模式，也不能证明特定 GA 日期。

[OpenAI Agents SDK 多 Agent 文档](https://openai.github.io/openai-agents-python/multi_agent/)区分 manager / agents-as-tools 与 handoffs：前者保留主管控制，后者转交当前对话。代码可以通过并行调用降低独立任务的延迟；该页面不承诺持久化执行检查点或进程崩溃后的恢复。

[CrewAI Flows 官方文档](https://docs.crewai.com/en/concepts/flows)描述事件驱动 steps、监听和路由、typed state、`@persist` 与 SQLite 默认存储、`@human_feedback`，也允许步骤调用 Agent 或 Crew。状态快照与检查点的区别仍需按选定运行方式验证，不能泛称所有持久化都具备完整的故障恢复保证。

## 3. Baton 当前实现

| 路径 | 现有机制 | 边界 |
|---|---|---|
| `fleet ask` / `lib/baton_cast.py` | 同步单目标 CLI/ACP；场景、权限策略、diff、会话复用与 RO 快照检查 | 不是并行图调度器 |
| `fleet dispatch` | 并行派单；共享 brief；RW CoW/worktree 沙盒；启动失败回滚 | fan-out + join；没有依赖边或自动跨 worker handoff |
| `fleet wait` | 汇总 settled、阻塞和失败状态 | 默认输出结构化状态，不等于所有 worker 成功 |
| `fleet collect` | 报告、终端回退、沙盒 diff、RO 工作区检测 | 报告内容需要协调者验证；工作区漂移不能直接归因于某个 worker |
| `fleet send` | 向同一 PTY 追问；回合和场景轮数控制 | 发送与等待超时的契约仍需进一步统一 |
| `fleet apply` | 显式采纳 RW 补丁；预检、备份、不自动提交 | 人工采纳命令，不负责自动验收代码质量 |
| `fleet clean` | 显式终止 worker 并清理沙盒，默认保留报告 | 目前不是单 worker 取消接口 |

优势在异构 CLI/ACP 接入、`hc` / `tmux` / 标准库 `pty` 后端、可接管活终端、原生权限与事后 RO 检查、RW 沙盒以及保留主工作区的显式补丁应用。记忆检索与会话复用也减少重复搬运上下文。

一次并行派出实现和审查 worker，不会自动让后者等待并审查前者的新补丁。当前应先等待实现，再显式收集补丁并发起审查，而不是将并行派单描述为带依赖的流水线。

## 4. 本轮实施的最小安全优化

### 4.1 补丁应用前的状态门禁

`FleetManager._check_worker_apply_ready` 复用现有 backend 的状态检测，只检查目标 worker：

1. 必须 `settled=true`、`working=false`、没有 `delivery_failed`。
2. 仅接受 `done`、`idle`、`exited`；阻塞、错误、缺失或未知状态默认拒绝。
3. 在提取补丁前检查一次；补丁预检后、主工作区备份前再检查一次，缩小 worker 开始新回合的竞态窗口。
4. 拒绝时提示对应 run 的 `wait` / `attach`。不自动终止 worker，也不增加绕过门禁的 `--force`。
5. 保留既有 `git apply --check`、符号链接防护、备份与不自动提交的流程。

**限制**：这是状态门禁，不是冻结进程或不可变沙盒快照。两次检测之间及检测后的并发修改仍可能发生；完整一致性需要后续独立设计。

### 4.2 收集结果时标明报告新鲜度

`FleetManager.collect` 复用 `_report_fresh` 的回合时间戳基线，新增 JSON 字段：

| 字段 | 含义 |
|---|---|
| `round` | manifest 记录的当前回合，旧 manifest 默认为 `1` |
| `report_exists` | 报告文件是否存在 |
| `report_fresh` | 按已有时间戳基线判断，是否出现新报告；不表示任务成功或内容通过验收 |
| `stale_report` | 文件存在，但未晚于本回合报告基线 |

陈旧报告在 `summary` 前加 `[STALE: ...]`，JSON 和普通 CLI 输出都能看到；仍保留原内容、原文件和原有 `source`，供人工查阅。缺少报告时仍回退终端输出，不宣称存在新报告。旧 manifest 无基线时沿用既有规则，不追溯推断历史回合。

### 4.3 单 worker 停止

```bash
baton fleet stop audit --reason "终止此成员，保留现场" --json
```

可用 `--run-id` 指定运行。只终止目标 worker，不终止同伴或父终端，不删除沙盒、原始报告和日志；在后端将移除终端时先保存可获取的文本到 `stop_screen_path`。后验检查确认终端退出后才保存 `status=stopped`、`stopped_at`、`stop_reason`；终止异常或仍存活时不伪报停止成功。已退出的目标不重复发送终止信号，已标记停止的目标重复调用幂等。

`wait` 返回 `stopped_workers`，`collect` 显示 `stopped` 与停止原因。没有报告但有停止文本快照时，来源为 `stopped_terminal_snapshot`。这里的 `settled` 是已到终态，不是成功验收；已停止成员拒绝 `send`（包括 `--force`）与 `apply`，不会自动复活。`clean` 仍负责最终删除沙盒和整体清场。

### 4.4 发送与等待分离

三个后端的投递结果均包含 `ok`、`delivered`、`settled`、`timed_out`、`result`。`FleetManager.send_to_worker` 先进行不带等待的发送，确认提交后立即保存回合、`first_message`、`last_delivered_at` 及报告/日志基线，再独立等待。

| 场景 | `delivered` | `settled` | `timed_out` | 行为 |
|---|---|---|---|---|
| 已确认投递，不等待 | `true` | `false` | `false` | 保存新回合，退出码 `0` |
| 等待正常结束 | `true` | 按状态判定 | `false` | 输出状态；阻塞不等于任务成功 |
| 已投递，等待超时 | `true` | `false` | `true` | 保存 `last_wait_timeout=true`，退出码 `2`，不要重发 |
| 已投递，等待出错 | `true` | `false` | `false` | 保留回合，保存 `last_wait_error=true`，退出码 `2` |
| 提交确认丢失 | `null` | `false` | 按已知异常判定 | 不推进回合，保存 `last_delivery_unknown=true`，退出码 `2`，先人工核对 |
| 明确未投递 | `false`（后端结果） | `false` | `false` | 不推进回合，保留原来的异常/退出码 `2` 行为 |

```bash
baton fleet send audit "继续核对" --wait --timeout 5 --json
# 若已投递但等待超时，不重复 send，改为查看对应运行：
baton fleet wait --timeout 60 --json
baton fleet collect --json
```

HC 不再调用组合式 `hc send --wait`，避免原生超时后无法判断投递阶段；tmux 与 PTY 以 Enter 提交确认作为边界。丢失提交 ACK 时不自动补发 Enter，也不自动重发初始任务。`--timeout` 必须为正数，约束等待检查窗口，不是 worker 的执行预算或强制终止时限。明确发送失败保留旧异常行为，并非所有失败都输出 JSON。

`boot_log_size` 随回合基线持久化；等待结束重新读取 manifest，避免覆盖其他进程在等待期间写入的停止状态。这不提供多个并发 `send` / `stop` 命令间的事务或 exactly-once 保证，操作仍应由一个协调者串行调度。

### 4.5 验证

新增测试覆盖不安全状态拒绝、收敛状态无变化兼容、应用前二次状态检查、陈旧/新鲜/缺失报告、旧 manifest，以及 CLI 拒绝后再应用和 JSON/文本陈旧提示。原有符号链接与重命名备份测试仍须真正到达对应安全路径，不用新门禁掩盖旧逻辑。

2026-12-12 第一轮验证：新增契约与 CLI 用例为 **9 passed、12 subtests passed**；当时工作区全量测试为 **693 passed、1181 subtests passed**。文档 CLI/链接/场景/敏感信息检查、Hook Shell 语法与 `git diff --check` 均通过。全量测试结束时有 pytest 旧临时目录清理权限警告，不影响测试退出码；未删除这些非本轮目标文件。全量结果包含工作区既有及同期其他改动，不代表全部用例都由本轮新增。

2026-12-12 第二轮验证：单成员停止与发送契约补充测试 **14 passed**；真实 PTY 用例验证已投递但等待超时的回合持久化、单成员停止后保留沙盒/报告，以及同伴仍能接收追问。当前工作区全量结果为 **711 passed、1196 subtests passed**；文档门禁、Hook 语法和补丁格式检查全部通过。旧临时目录清理权限警告仍存在，未清理非本轮目标文件。

```bash
python3 -m pytest -q tests/test_fleet.py tests/test_fleet_delivery.py tests/test_cast.py
python3 -m pytest -q tests/
python3 scripts/lint_docs_cli.py
```

## 5. 后续路线与未实施项

| 优先级 | 建议 | 本轮边界 |
|---|---|---|
| P0 | 统一 `delivered`、`settled`、`timed_out` 契约；消息已投递但等待超时也持久化回合 | 已实施；三个后端确认与等待分离，丢失 ACK 不自动重发 |
| P1 | 显式单 worker `stop`，保留沙盒与报告、重复调用幂等 | 已实施；后验确认，不自动取消可见终端，`clean` 仍是整体清场 |
| P1 | 可选严格退出码与结构化产物 schema | 未实施；先定义兼容策略 |
| P2 | 显式依赖、上游产物传递与失败传播 | 未实施；仅等待上游不够，还要明确审查的是哪个沙盒/patch |
| P2 | 预算、重试、事件追踪和持久化恢复 | 未实施；避免宣称 CLI 日志等价于完整 trace/checkpoint |

总体路线是：**先可信状态与证据，再可运维取消，再依赖与产物，最后 durable workflow。** 保持零外部运行时依赖和显式人工采纳，不自动提交、不自动推送。

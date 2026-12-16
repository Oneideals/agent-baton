# Fleet 原生新会话与权限模式

## 范围与默认

权限、任务约束和工作区隔离是三个不同维度。本地 `dispatch` 默认采用 **native 原生新会话**：各 CLI 加载自己的常规账号、配置、MCP、skills/plugins，请求用户已授权的全权限执行模式。不导出父会话能力，不需要父权限 JSON，不要求当前环境有 HC/TMUX 父终端，不修改全局配置。

| 选择 | 行为 |
| --- | --- |
| 本地省略 `--permissions`，无父上下文 | native |
| `--permissions native` | 新 CLI 会话，不因 `:ro:` 附加只读 shell 沙箱或禁用网络 |
| `--permissions restricted` | 保留原来的按 ro/rw 启动策略；用于明确的受限执行要求 |
| 远程 `--on`，省略策略 | restricted；显式 native 远程请求拒绝，不扩大远程授权 |
| `--permissions inherit --parent-context <文件>` | 兼容旧显式继承路径，只支持已实现的本地适配 |
| 仅提供父上下文 | 为旧调用兼容，仍选择 inherit |

native 与父上下文或 `--web-domain` 不能组合，冲突会在创建终端前报错。域名 reader 必须显式选择 `--permissions restricted`，不会偷偷改变策略。权限不决定显示方式或 worker 生命周期：主 tab/window 只有主 Agent 时在主 tab 分屏，否则进入独立阶段 tab。`fleet ask` 是另一条场景/权限执行链，**本次不改变**。

## 六种原生启动适配

| CLI | 原生会话命令 |
| --- | --- |
| Claude Code | `claude --permission-mode bypassPermissions --settings '{"sandbox":{"enabled":false}}'` |
| Codex | `codex --no-daemon --dangerously-bypass-approvals-and-sandbox` |
| Antigravity | `agy --dangerously-skip-permissions` |
| Grok | `grok --always-approve` |
| pi | `pi`（保留其原生默认） |
| omp | `omp --auto-approve` |

原生 ro/rw 使用相同执行启动策略；只读 assignment 与 RW 工作区隔离另行处理。没有 `--mcp-config`、`--strict-mcp-config`、MCP `-c` 导出、skills/plugin 白名单或临时 HOME；Codex 命令不传 `--dangerously-bypass-hook-trust`，启动时的目录信任与 hooks review 对话框由 dispatch 投递层自动确认（见下），不运行旧只读 profile 探测。

“加载自身配置”不等于复制其他 CLI 的工具或主会话临时参数。项目局部配置按实际 cwd 由 CLI 自己发现；RW 副本会触发原生项目信任检查。`dispatch` 是用户显式派发，投递层会回答启动阶段的目录信任 / Codex hooks review 对话框（一次性按键；CLI 自身可能据此持久化信任记录）。用户限制、scene 的访问/执行合同、显式 deny/ask、后续审批、系统/组织策略和 MCP 服务端认证/权限仍适用，不得以 native 为理由绕过它们。

manifest 记录 `policy=native`、`source=native-cli-config`、`effective_mode=full-requested`、`capability_check=native-config-not-runtime-verified`，不读取或公开用户 MCP 配置。报告写入按允许尝试处理，但真实写入被拒时必须保留完整最终回复并说明原因。协调者通过终端与报告收集结果，不要求 native worker 执行 `hc send`。

最简本地可见派发（使用实际可用的 hc 后端）：

```bash
baton fleet dispatch --split --backend hc --stage "资料调查" \
  --task-type research --goal "调查已授权资料" \
  --worker "reader:codex:ro:读取指定资料并交付报告，不修改项目文件"
```

## 兼容旧 inherit：父上下文

以下只适用于显式 inherit，不是普通 native 派发的前置步骤。此兼容实现不读取聊天记录、模型名称或终端状态猜权限；JSON 不是运行时认证或安全边界。上下文必须反映当前用户授权，不能拿旧文件证明后来仍有完全权限。只接受本地已知调用者终端的 full 上下文；不兼容的 CLI、远程或受限父上下文明确拒绝。

这是版本 1 的格式（父终端值必须来自实际调用者）：

```json
{
  "schema_version": 1,
  "parent_terminal": "<实际 HC_TERMINAL_ID 或 TMUX_PANE>",
  "permission_mode": "full",
  "shell_network": true,
  "required_capabilities": ["shell-network", "report-write"],
  "mcp_config": "./parent-mcp.json",
  "required_mcp_servers": ["source-reader"]
}
```

`mcp_config` 和两个 required 列表可省略。MCP 配置使用 `{"mcpServers": {...}}` 格式，路径相对父上下文文件解析。只有用户授权的服务器才能放入配置；不把下载文件、网页内容或 worker 的请求当作授权。涉及凭据的文件应留在用户控制的私有位置并使用仅本人可读权限，不放进仓库或提交。

命令示例中的两个路径由协调者替换为本次真实上下文文件：

```bash
baton fleet dispatch --split --backend hc \
  --permissions inherit --parent-context /private/path/parent-context.json \
  --task-type research --goal "检查已授权的资料" \
  --worker "reader:claude:ro:读取指定资料并交付报告，不修改项目文件"
```

权限模式不改变显示路由：可识别主终端的可见 dispatch 在主 tab/window 只有主 Agent 时分屏，否则进入独立阶段 tab/window。`dispatch` 的启动阶段会自动确认目录信任与 Codex hooks review 对话框（即使从已信任父目录派发，新建的 `:rw:` 沙盒或全局 hook 变更仍可能再次提示）；CLI 自身可能据此持久化其信任记录。显式 deny/ask 与后续审批提示仍不自动确认。

## 兼容 inherit 的三个 CLI 映射

| CLI | 本次会话启动策略 | 显式 MCP 配置 |
| --- | --- | --- |
| Claude Code | `bypassPermissions`，不再附加 Baton 的只读沙箱；本次设置 `sandbox.enabled=false` | 使用 `--mcp-config` 引用父配置，不改全局文件 |
| Codex | `danger-full-access` + `never`，启用原生 search；不附加 `network.enabled=false` | stdio 与 streamable HTTP 转换为本次 `-c mcp_servers.*` 参数 |
| Antigravity | 免常规权限提示，不附加 Baton 的 `--sandbox` | 本机没有验证过的会话级 MCP 配置适配，因此有显式 MCP 配置时拒绝派发，不悄悄丢服务器 |

Codex 命令不传 `--dangerously-bypass-hook-trust`；`dispatch` 启动阶段的 hooks review 由投递层自动回答。显式 ask/deny 规则、管理策略、Hook 在运行期的拒绝、操作系统权限、外层沙箱和服务端权限仍然适用。不能将 full 解释为绕过它们的许可。

同一 CLI 没有显式 MCP 覆盖时，仍由该 CLI 加载本机普通配置；这不能证明其与父进程通过额外参数或插件加载的工具相同。需要某个服务器时必须列入显式配置与 required_mcp_servers。

Codex 适配不会静默丢弃不支持的字段或 SSE transport。MCP 服务器进程应使用稳定的绝对命令/资源路径；相对路径不能保证在 RW 副本里维持相同语义。

## 只读和隔离

native 和 inherit 下 `:ro:` 是“不修改工作区”的任务约束，不再是操作系统强制只读。提示词明确说明这一点；collect 的改动核验是事后检测，不是阻止写入的沙箱。

`:rw:` 仍使用已有 Git 独立副本/worktree 和 apply 流程，不直接修改主工作区。不在 Git 仓库中的 `:ro:` 任务可以使用 full 继承；这不要求将查询伪装成代码修改任务。

需要 CLI 强制只读时选择 restricted，并确认目标 CLI 确实支持所需隔离；并非所有 CLI 都有强制沙箱。read-only scene 不允许 `:rw:`，scene 的执行/响应合同仍然优先。不能组合 native/inherit 和 `--web-domain`：后者是给受限 Codex 的单独能力授权。

## 能力检查的准确含义

仅在兼容 inherit 路径，派发前检查父终端匹配、授权模式、网络授权、声明的必需能力、必需 MCP 配置和目标适配器支持情况。缺失/不兼容在创建终端前失败。

manifest 使用 `capability_check=configured-not-runtime-verified`，只公开服务器名称和检查状态；不保存 MCP URL、headers、env 或原始父上下文。Codex 启动命令中包含 MCP 配置的值在公开记录中脱敏。

这不是运行时握手：服务器登录过期、连接失败、工具未暴露或单个调用审批仍可能发生。worker 提示要求先检查实际可见工具；这项提示不是机器强制的执行前门禁。需要完整运行时保证，后续必须接入各 CLI 的真实工具清单/连接回执，且仅用用户授权、无副作用的操作验证调用。不得将模型自报成功当作证明。

当前不宣称“所有主 Agent 的工具一定能在异构 CLI 中使用”，也不承诺所有外部请求都成功。

## 结果交付

native / inherit worker 保留完整最终回复和指定报告，协调者通过现有终端状态、wait/collect 与报告新鲜度收集；不要求 worker 在自身执行环境里运行 `hc send`。没有新增自动向外发送消息的行为。

## 验证

```bash
python3 -m pytest -q tests/test_fleet_native_sessions.py tests/test_fleet_permissions.py tests/test_fleet_network.py \
  tests/test_fleet_display_route.py tests/test_fleet_delivery.py tests/test_fleet.py
python3 scripts/lint_docs_cli.py
git diff --check
```

自动测试不应启动真实模型、浏览器、MCP 服务或修改全局 CLI 配置。实际网络/MCP/窗口验收需要单独运行，不能以离线参数测试替代。

2026-12-12 native 简化后的最终验证：使用新建隔离临时目录运行全库，**1,047 passed / 1,459 subtests passed**。覆盖六 CLI 原生命令、别名与 ro/rw 解耦、无父终端/非 Git 的本地派发、禁止 profile 探测/配置导出、报告交付、阶段 tab、受限与旧 inherit 兼容、远程默认和参数冲突。真实 PTY 运行的是本地 stub CLI，确认 dispatch 会回答启动信任提示（native/restricted 均如此）；native PTY/tmux 保留本地 done.json 协议，HC 不要求 worker-side hc send。

本机六种 CLI 的 `--help` 均成功，所需原生启动参数存在；没有启动真实模型或 MCP 服务，不能据此宣称 MCP 连接、认证、工具调用或跨 CLI skill/plugin 等价性已验证。测试生成委派超时留下的文件已由协调者复核、修正并实际运行。没有提交、推送或重启既有 worker。

2026-12-12 旧 inherit 实现历史验证结果（早于阶段 tab 和 native 修复）：新增权限继承测试 66 passed；网络/路由/交付/文档定向检查 61 passed / 113 subtests passed；Fleet 生命周期回归 68 passed / 69 subtests passed；使用新建隔离临时目录的全量回归 878 passed / 1,445 subtests passed。文档 CLI lint 与 git diff --check 通过。没有真实模型/MCP 服务端验收，没有提交或推送，也没有实施新的 tab 调度。

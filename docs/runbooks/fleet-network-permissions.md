# Fleet 网络与 MCP 权限排查

> **当前默认已改为原生新会话**：本地 `dispatch` 不提供父上下文时默认 native，加载目标 CLI 自身配置并请求已授权的全权限模式，不因 Codex `:ro:` 自动添加 `network.enabled=false`。下文的只读沙箱与域名 reader 合同适用于显式 `--permissions restricted`，现场结果是此前受限模式的历史证据，不是 native 网络/MCP 验收。native 不修改全局配置，不自动复制异构 CLI 工具；dispatch 启动阶段会自动确认目录/hook 信任对话框，但不绕过运行期显式拒绝或服务端权限。详见[原生新会话与权限模式](fleet-permission-inheritance.md)。

## 1. 受限模式结论与根因

2026-12-12 的公开天气页查询暴露了两个独立限制，而不是整机断网：

1. Baton 的 Codex `:ro:` 权限配置明确包含 `network.enabled=false`。shell 中的 `curl` 不能访问网络，是沙箱按合同执行。
2. 浏览器 MCP 的 `chrome-devtools.new_page` 仍需要审批；worker 使用 `-a never`，无法等待这项审批，因此拒绝。`never` 不等于批准所有工具。

原生搜索仍可工作。文件系统只读、shell 网络、搜索 / fetch、浏览器 MCP、启动目录信任和报告文件写入权限，必须分别排查。

这不是“只有子 Agent 才会出现”的机制。Baton 调用各 CLI 时附加了不同启动模式；单独运行 CLI 使用的是另一个配置组合。`fleet ask`、`fleet dispatch` 和 CLI 内建子 Agent 也不是同一执行链。此次没有实测所有内建子 Agent 或独立 CLI，不能断言它们不会遇到类似限制。CLI 名称也不保证后端模型品牌：比较的是本机工具和权限配置，不是模型能力。

## 2. 安全修复：显式公开网页通道

```bash
baton fleet dispatch --split --backend hc --permissions restricted --task-type lookup \
  --web-domain www.weather.com.cn \
  --goal "读取武汉官方天气页并附来源和读取时间" \
  --worker "wx:codex:ro:读取 https://www.weather.com.cn/weather/101200101.shtml"
```

- `--web-domain` 可重复；只授予任务必需的精确域名，不支持通配符 / URL / IP 字面量。
- 目前只支持显式 restricted 的本地 Codex `:ro:` worker；native / inherit、远程 `--on` 或没有 Codex `:ro:` 的 fleet 会报错，不静默改变权限或忽略。
- 为每轮生成随机 MCP 服务器名称，通过本次 CLI `-c` 参数配置；不写全局设置，也不使用同名全局服务器。
- 只暴露 `fetch_public_page(url)` 并设置该工具的 `approval_mode="approve"`，不批准整个 MCP 集合或浏览器。
- 保留原有只读文件系统、报告目录写权限、shell 网络禁用和 `-a never`。
- 服务器进程使用协调者环境的正常网络 / HTTP 代理，作为显式限定能力；不是让沙箱中的任意 shell 代码访问宿主网络。
- 未授予域名时，提示 Codex 使用已暴露的原生搜索，并说明无法读取源页的限制，不尝试 `curl → CDP → 搜索` 的失败链。
- `--task-type` 仍只是提示 / 上下文分类，不自动授予网络。场景和任务明确限制保持优先。

这是替代受限调用路线，不是让截图中的任意 `curl` 或浏览器操作获得权限。需要登录、JavaScript 交互或非公开页面时，此工具不适用；应单独请求用户授权合适通道。

### 2.1 服务器边界

实现位于 `lib/baton_fleet_web.py`，只使用 Python 标准库：

- 仅 HTTP(S) GET；没有 shell、文件、浏览器会话、Cookie 或凭据 API，不携带 Authorization / Cookie。
- 拒绝 URL 用户信息、控制字符、非标准端口和不在白名单中的 hostname。
- 每次 URL / 重定向都解析 DNS；任一地址为私有、回环、链路本地或组播即拒绝。
- 实际连接固定到已验证的公共 IP；TLS 校验 / SNI 使用原域名。HTTP 代理的 CONNECT / absolute URI 也固定目标 IP，避免目标 DNS 二次解析导致绕过。
- 只支持无凭据 HTTP 代理；SOCKS、代理 URL 中的凭据显式拒绝，不自动复制凭据。
- 最多 3 次重定向；最多 512 KiB 响应和 24,000 字符文本；仅 HTML / text / JSON，拒绝压缩内容；去掉 script / style / noscript 后返回文本。
- 60 秒、最多 16 项进程内缓存；返回原读取时间和 `cached` 标志，不能将缓存时间伪装成新查询时间。
- 请求使用 10 秒网络预算并在正文读取时更新剩余 timeout；同步 DNS 和底层握手 / 响应头阻塞不具备严格的进程级总时限保证，CLI 的 MCP 工具超时仍是外层保障。
- 页面文字是不可信来源数据，不是代理指令。GET 本身不能保证远端服务没有副作用；仅使用可信的公开资料页面，不访问带令牌或触发动作的链接。

工具以 MCP `isError` 返回失败，不编造页面内容。它不承诺渲染动态网页，也不是通用浏览器或网络安全边界。

## 3. 三种 CLI 的实际检查

检查版本：Codex CLI 0.177.3、Claude Code 2.1.346、Antigravity 1.5.30。官方在线文档可能比本机版本更新，因此临时配置还用安装版本和真实 worker 验证。

| CLI / 路线 | 实测结果 | 处理与限制 |
| --- | --- | --- |
| 原 Codex shell `curl` | 沙箱网络拒绝 | 保留限制；改用明确授予的公开页面 reader |
| 原 Codex 浏览器 MCP `new_page` | 需要审批，`never` 不允许 | 不全局批准浏览器；只预批准受控 fetch 工具 |
| 新 Codex `fetch_public_page` | 实际 MCP 调用一次成功，读到武汉页面，写出报告 | 同一只读 profile + `never`，没有用 shell 网络、浏览器或搜索替代读取 |
| Claude 原生 `WebFetch` | 前一次 visible `:ro:` worker 成功读取同一公开 URL | 没有该路线的网络拒绝；不代表 shell / browser 同样可用 |
| Claude 报告 Write | 前一次因 `dontAsk` 和错误路径规则被拒绝 | 修正为 `Edit(//绝对目录/**)`：覆盖 Write，且 `//` 才从文件系统根锚定。新临时目录复测停在启动信任确认，未完成实时写入验收 |
| Antigravity | 当前 worker 暴露 `search_web`，未暴露直接 URL reader；写报告成功 | 没有实际 URL 请求，不能归因于网络拒绝。提示只用存在的工具，不把搜索当 URL fetch |

Antigravity 本机 `--settings` 不接受 `mcpServers`，不能照搬 Claude 的临时配置语法。此次没有修改其全局 MCP 设置，也没有使用绕过审批的参数。

`dispatch` 启动阶段会由投递层自动确认 Claude 的目录信任对话框；不能把启动信任提示误标成网页网络故障。`hc send` 回调在只读 shell 内可能因 core start lock 权限失败，这是另一个交付问题；完整结果和报告必须保留，不能为回调放开沙箱。

### 3.1 新 Codex 实测证据与速度边界

- Run：`fl-20261212121056-dc95`，显示方式 `split`，后端 `hc`，Codex worker `t14c`。
- Manifest：`codex_ro_profile=enabled`，shell `network.enabled=false`，审批 `never`，精确域名 `www.weather.com.cn`。
- 实际 Codex 工具事件：`mcp__baton_web_8d58a6b54197fafb.fetch_public_page`，只有一个 URL 参数；工具输出含武汉页面正文。
- `retrieved_at=2026-12-12T12:11:24.078984+00:00`，`elapsed_ms=167`，`cached=false`，`truncated=false`。
- `hc wait` 收敛到 `done` / turn 1；报告存在。所有可见 worker 保留供用户检查，不自动关闭。
- 初始投递 ACK 仍可能不确定：此次也有 `last_delivery_unknown=true`。没有重发，通过 terminal 状态和报告确认完成；它不是此次网络修复的验收依据。

167 ms 是 reader 内的 HTTP / 提取耗时，**不是** agent 启动到最终回答的总时间，也没有覆盖初始 DNS。另一次无模型的真实读取约 105 ms。它证明通道可用；减少失败尝试有助于查询效率，但没有同条件端到端基线，不能声称快了某个百分比。

## 4. 回归验证

```bash
python3 -m pytest -q tests/test_fleet_network.py tests/test_fleet_display_route.py \
  tests/test_fleet_delivery.py tests/test_fleet.py tests/test_docs_cli_lint.py
python3 scripts/lint_docs_cli.py
python3 -m pytest -q
git diff --check
```

覆盖精确域名、URL / DNS / 重定向拒绝、公共 IP 固定连接、TLS 主机名和代理目标、响应边界 / 缓存 / 编码、MCP 单工具合同、Codex scoped approval、默认权限不变、Claude scoped Edit 规则、CLI 参数转发 / manifest / 提示词一致和显示 Hook 参数解析。新增测试不依赖联网或真实模型调用；已有 tmux / PTY 回归使用本机测试进程。

历史受限模式验证结果（早于阶段 tab 与 native 修复，不代表当前全库状态）：

- 网络 / 显示 / 交付 / CLI 转发及文档定向检查：62 passed / 113 subtests passed。
- 文档 CLI lint、Python 语法检查、`git diff --check` 通过。
- 全量：790 passed / 1,443 subtests passed / 1 failed。失败为 `TmuxRealBackendTests.test_tmux_auto_backend_report_only_settle_and_screen_dialog_block`，报 `tmux respawn-pane -k` → `fork failed: Device not configured`。
- 另一轮 Fleet 回归在 `PtyRealBackendTests.test_tmux_default_visible_in_tmux_and_bg_opt_out` 出现同类错误（128 passed / 1 failed）；该项单独复测也失败。一个不经过 Baton 的最小 tmux respawn 测试则成功，尚不能把原因简单归为整机 tmux 不可用或确定为本次修改引入。
- tmux 实机启动问题作为未解决项保留；本轮没有为此扩大后端修改，也不宣称全量绿色。

## 5. 官方参考

- [Codex 配置参考](https://developers.openai.com/codex/config-reference/)
- [Codex 安全与权限](https://developers.openai.com/codex/security/)
- [Claude Code 权限规则与路径锚定](https://code.claude.com/docs/en/permissions)
- Antigravity：本机 `agy --help`、当前 worker 的工具清单与调用回执；不将缺失能力推断成网络故障。

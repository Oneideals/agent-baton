# Fleet 显示路由固化

## 1. 路由合同

先选择显示方式，再选择引擎、场景和任务类型。即使只有一个 worker，询问、调研或审查也不自动意味着无头。

| 用户请求 | 执行路线 |
| --- | --- |
| 没有指定，或指定分屏 | `baton fleet dispatch --split --backend <hc\|tmux>` |
| 指定浮窗 / 悬浮窗口 | `baton fleet dispatch --float --backend hc` |
| 指定无头 / headless | 单次调用用 `baton fleet ask`；需要 PTY fleet 时用 `baton fleet dispatch --bg` |

`--scene ask`、`--task-type research`、“问 Codex”“调用 Codex 调查”只描述任务，不授权无头。主协调者使用 Bash `run_in_background` 也不等于创建了 agent 分屏或浮窗。

默认分屏在每次可见 `dispatch` 时实时检查主 Agent 的 Herdr tab / tmux window：只有主 Agent 自己时，本批 worker 与主 Agent 在同一 tab/window 分屏；只要还有任何其他窗格，本批就新建只包含本批 worker 的阶段 tab/window，不再挤压主 tab 或重排旧阶段。判断依据是主 tab 的实际窗格，在布局锁内读取，不依赖当前焦点或全局历史，也没有持久化的“首批标记”：主 tab 的 worker 窗格全部关闭或移走后，下一批会再次在主 tab 分屏。CLI 进程已退出但窗格仍在（例如 tmux `remain-on-exit`）仍算窗格存在。无法识别 HC 调用者时只新建 tab，不猜测主 pane；tmux 内缺少调用者 pane 则报错。`--stage <名称>` 是批次标签，在主 tab 分屏时不重命名用户主 tab；新 tab 使用任务名称＋批次短 ID。同阶段追问使用 `fleet send --followup`。放置失败直接报错，不回退到其他 tab 或无头模式。

默认分屏需要显式选择可见的 `hc` 或 `tmux` 后端，避免 `auto` 回退为 stdlib `pty`。浮窗需要本地 `hc` 和已运行的 Herdr UI；缺少前提时报告原因，不改用另一显示方式。任务完成后保留可见窗格供用户查看，不自动停止成员。

### Herdr 同一 tab 内的布局

主 Agent 单独占用 tab 时，按本批 worker 数量规划整张 tab，主栏始终全高在左。下表的比例以扣除窗格间距后的可用宽度为准，允许终端字符取整误差。

| worker 数 | 从左到右的目标布局 |
| --- | --- |
| 1 | 主栏 50%，W1 50% |
| 2 | 三个全高竖栏：主栏 40%，W1、W2 各 30% |
| 3 | 四个全高竖栏，各 25% |
| 4 | 主栏 25%，右侧两列各 37.5%，上下分别为 W1/W3、W2/W4 |
| 5 | 四列各 25%：主栏、W1、W2/W3、W4/W5 |
| 6 | 四列各 25%：主栏、W1/W4、W2/W5、W3/W6 |
| 7 及以上 | 主栏 25%，右侧按行铺满网格 |

在首次分割前根据布局树规划分割方向、顺序和尺寸。Herdr 逐个挂载终端，不支持整棵窗格树原子提交；每次先调整当前区域，再细分，等分时无需额外调宽。完成后将焦点还给主 Agent。独立阶段 tab 则用整个区域排布 worker，不预留主栏。

## 2. 两层固化

1. **技能层**：`template/skills/baton-fleet/SKILL.md` 的描述与首要路由表默认分屏；已安装技能若链接到模板，修改立即反映在后续技能加载中。
2. **可选 Claude Code Hook 层**：随技能提供 `fleet_display_route.py`。`SessionStart` 注入简短规则；`PreToolUse` 检查直接 Bash Baton 调用和 MCP `fleet_ask`、`fleet_job_start`。不匹配时返回 `permissionDecision=deny`，由协调者修正命令；不自动改写、启动、重发、停止或授权任何工具调用。

Hook 保留所有其他安全门禁与权限要求。它不返回 `allow`，也不修改 Baton CLI 的通用合同：用户直接在本人终端执行 `fleet ask` 仍是有效的显式无头调用。

## 3. 本人终端启用

全局设置受防篡改门禁保护，AI 不应绕过门禁修改。用户本人执行以下命令，安装器只合并两个 Hook，保留现有设置、权限和所有既有 Hook；重复运行幂等。需要已经安装完整的 `baton-fleet` 技能，且 `~/.claude/settings.json` 已存在。

```bash
python3 ~/.claude/skills/baton-fleet/install_display_hooks.py
```

在 Claude Code 输入框可使用 `! python3 ~/.claude/skills/baton-fleet/install_display_hooks.py`，使执行结果回到当前会话。然后打开 `/hooks` 一次或重启 Claude Code，检查新增项。不要仅凭文件存在声称运行中的会话已加载 Hook。

安装器添加的配置如下；其他配置不变：

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|mcp__.*__fleet_ask|mcp__.*__fleet_job_start",
        "hooks": [
          {
            "type": "command",
            "command": "python3 -I \"$HOME/.claude/skills/baton-fleet/fleet_display_route.py\"",
            "timeout": 5
          }
        ]
      }
    ],
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "python3 -I \"$HOME/.claude/skills/baton-fleet/fleet_display_route.py\"",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

这是**新增项示意，不是完整设置文件**，不要用它覆盖已有配置。若已有 `disableAllHooks=true`，安装器报错而非隐式解除禁用。

## 4. 覆盖边界与验证

- Hook 只从当前会话本地 transcript 读取最近一条非 meta 人类文本，忽略 assistant、tool result 和 meta 注入；有界向后扫描，不记录或发送会话内容。
- 明确要求执行原始 `baton fleet ask` 命令算无头意图；日志、引用示例和任务材料中的提及不算。前一个无头任务不授权新任务继续无头。
- 自然语言采用保守的中英文显示指令识别，不是语义模型。复杂否定、多个候选方式、引用范围或证据缺失可能无法确认；无法确认时不授权隐藏执行。技能仍负责理解完整任务并解释不匹配。
- Bash 覆盖直接调用、简单环境变量、`command` / `exec` / `timeout`、Python 启动 `bin/baton` 及 `sh -c` 包装。任意脚本、alias、动态替换、复杂 shell 语法及其他 harness 不在保证范围内；这是防误路由 Hook，不是安全隔离边界。
- Hook 不检查后端健康或制造 UI；实际创建分屏/浮窗仍由 Baton 与后端执行。通过 Hook 也不等于 UI 已成功显示，应检查派单回执和现场。

离线回归：

```bash
python3 -m pytest -q tests/test_fleet_display_route.py
python3 -m pytest -q tests/test_fleet.py -k 'float or split'
python3 scripts/lint_docs_cli.py
```

测试使用临时 transcript、临时设置文件及既有显示后端 fixture，不启动真实 Codex，不修改用户全局设置。全局 Hook 是否已启用须由本人安装后的 `/hooks` 或实际调用验证。

## 5. 历史验证：全部新阶段 tab（2026-12-12，已被首批同 tab 修正取代）

以下是修正首批行为之前的记录，不代表当前首批合同：

- 当时每次可见 `dispatch` 都创建新阶段，包括第一阶段；这一点与用户要求不同，已修正为首批同主 tab 分屏。`--stage` 仍只是标签，不是 tab 复用键。
- HC 使用有状态 Herdr fixture 验证连续派发、旧阶段不变、放置失败不回退；针对终端注册延迟，仅明确的“尚无运行终端”负回执可有界重试。确认丢失时先观察实际放置，不盲目重发。
- 真实 HC 冒烟测试创建两批短时 shell（2 个＋1 个），确认它们进入不同 tab，第一阶段保留，所有原有终端的 space/tab/pane 映射不变，主窗尺寸保持 **209×54**。结束只移除并停止测试创建的 shell，恢复原焦点；不清理既有 Agent。
- 真实 tmux 回归验证两次派发创建独立 window，主 window 几何尺寸不变，清理各测试批次后主 session/window 仍保留。
- 最终全库回归在新建隔离临时目录执行：**903 passed，1,457 subtests passed**。这些结果验证布局及程序合同，不代表真实模型、MCP 连接、认证或 skill/plugin 等价性已验证。

阶段专用回归：

```bash
python3 -m pytest -q tests/test_fleet_stage_tabs.py
```

## 6. 历史验证：首批同 tab＋持久首批标记（2026-12-12，已被第 7 节取代）

以下是“主 tab 一次性标记”方案下的记录。该方案在首批 worker 全部关闭后仍把后续批次放进新 tab，与用户要求不符，现已改为按主 tab 实际窗格实时判断；本节数字只证明当时的布局与原生会话结果：

- 当时合同：首批只分裂主 pane 一次，余下 worker 在右侧区域分屏；后续批次新建 worker-only tab/window，主 tab 不重命名。HC label / tmux pane option 的首批标记绑定主终端。**该持久标记已移除。**
- 定向回归：**24 passed，31 subtests passed**。初次运行有两处 fixture 断言仍期望删除模拟主终端，已改为验证回滚只清理测试 worker、保留主终端。
- 真实首批 `fl-20261212153811-f06c`：Claude Code `t14t` 与 Codex `t14v` 都进入主 Agent `t14g` 所在 tab。主 pane 从 **209×54** 变为 **103×54**，两个 worker 各 **103×25**。
- 真实第二批 `fl-20261212153820-9533`：Codex `t14w` 进入独立 tab；主 pane 仍为 **103×54**，首批 worker 仍各 **103×25**。所有已有终端的 space/tab/pane 映射保留，第一批没有再次重排。
- 本次复用当前主会话的实际任务目录，而不是新建空测试工作区。三份报告已直接读取；三份真实 CLI 会话日志均有 `pwd` 工具调用、成功输出以及报告写入证据。两批 collect 的 `ro_workspace_clean` 均为 true。没有出现目录信任拦截，没有自动确认信任或修改全局权限/信任配置；新目录仍可能需要各 CLI 自己的确认。
- 三次初始投递 ACK 均丢失，但真实终端和报告确认任务已收到，因此没有重发。现有可见 worker 保留，不自动停止或关闭。先前验证会话的退出通知仅记录为退出，不擅自推断原因或重新启动。
- 当时的全库回归：**1,052 passed，1,459 subtests passed**，耗时 **383.02 秒**，退出码 0。
- 本次没有重新测试网络/MCP；上述证据验证分屏、原生 shell 和报告写入，不代表全部原生能力已经逐项连通。
- 实测证据保存在 `/private/tmp/baton-first-stage-live-8wv9n2xg/`，包含阶段回执、布局/尺寸断言、collect 与过滤后的真实工具日志。

## 7. 主 tab 实时窗格判断与真实 CLI 验证（2026-12-12）

- 当前合同：每次可见 `dispatch` 在布局锁内读取主 tab/window 的实际窗格。HC 以 `herdr ls` 中带 pane 的终端为准，tmux 以 `list-panes`（含 `remain-on-exit` 死窗格）为准；只有主 Agent 自己时在主 tab 分屏，否则新建 worker-only tab/window。HC 不再读取主 tab 内终端的 `baton_fleet` label，tmux 不再读取 pane option；持久首批标记已全部移除。
- 定向回归：**25 passed，33 subtests passed**。新增用例覆盖：首批窗格全部关闭后再次主 tab 分屏、CLI 已退出但窗格仍在时新开 tab、窗格移出主 tab 后主 tab 可再次使用、真实 tmux 四次派发序列。首次运行时新增用例自身有一处错误（跨两次派发复用了同一个布局上下文，导致计数累加），修正用例后通过；生产代码未因此改动。
- 全库回归：**1,053 passed，1,461 subtests passed**，耗时 **393.05 秒**，退出码 0。Python 编译、文档 CLI lint、`git diff --check` 通过，源码与文档中已无残留的持久首批标记。
- 真实 HC 验证使用独立测试主终端 `t14z`（tab `tb2b0475…`），不触碰用户主 tab `tbfe3c27…` 内保留的 `t14t`、`t14v`：

| 步骤 | 派发前主 tab 窗格 | 实际落点 | 结果 |
| --- | --- | --- | --- |
| A | 仅 `t14z` | worker `t150` 进入主 tab | 符合 |
| B | `t14z`＋`t150` | worker `t151` 进入新 tab `tb6f2cd6…` | 符合 |
| C | 仅 `t14z`（`t150` 已 `terminal.park`，终端仍 live） | worker `t152` 再次进入主 tab | 符合 |
| D | 仅 `t14z`（`t152` 已 `hc kill`） | worker `t153` 再次进入主 tab | 符合 |

- 派发前后所有既有终端的 space/tab/pane 映射不变，用户主 pane 仍为 **103×54**，焦点已恢复为主 Agent。四次初始投递 ACK 均丢失，没有重发。
- A、B、D 三个 Codex worker 的报告已落盘并读取。`t152` 被测试脚本在任务刚开始时 `hc kill`，因此没有报告；D 的落点判断只依赖窗格，不依赖任务完成。
- HC 与 tmux 的行为差异：HC 在终端结束后窗格随之消失；tmux 在 `remain-on-exit on` 下会保留死窗格，按规则仍算“窗格存在”，只有真正 `kill-pane` 或移走才释放主 tab。
- 第一次真实验证失败在测试脚本自身：测试主终端刚创建、Herdr 尚未注册时即尝试放置（`no running terminal`）。该无窗格 `sleep` 终端已删除，脚本加有界重试后通过；派发逻辑未改动。
- 实测证据保存在 `/private/tmp/baton-main-reuse-live-psq1y60m/`，包含步骤回执、布局断言与 worker 屏幕/报告证据。本次仍只验证分屏与原生 shell/报告写入，没有重新测试网络/MCP，也没有自动确认任何信任提示。

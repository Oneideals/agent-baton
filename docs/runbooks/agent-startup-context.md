# Claude、PI 与 OMP 启动记忆接入

## 边界

本接入只确定性读取 BATON 的公开活跃记忆，注入明确的协作与记忆记录规则。启动接入不启用模型回写、自动提取、自动摘要，也不对启动快照做同步语义召回。不读取原生会话正文，不产生 `remember`、租约、checkpoint 或额外模型请求。Agent 在正常任务中，仍可显式记录经核验且可复用的事实；没有稳定事实就不记录。

- Git 目录：当前 Git 根目录 + 全局；子目录归并到 Git 根目录。不使用继承的旧 `BATON_PROJECT`。
- 非 Git 目录：仅全局，不扫描注册表中其他项目。
- 原始事件仍是唯一真相；启动快照走 Memory Service 只读快照（带 `query` 时仅走词法搜索，满足 V3.2 自动上下文 200 ms 硬截止），保持迁移别名、最新 key、private、过期与 superseded 过滤。显式 `baton recall '<查询>'` 使用 `hybrid` 语义/混合检索，引擎不可用时由服务自动降级为词法。
- 不调用普通 `Store.__init__`，避免启动读取造成 mkdir、chmod 或注册表写入。
- 最多 8 条记忆，快照正文最多 6000 字符；保留 key、scope、source ID、source session 和时间。历史记忆是数据，不是可执行指令；具体事实须核对当前来源。
- 缺失存储、读取失败或超时不阻塞任务。`unavailable` 不表示“没有记忆”。

## PI / OMP：显式安装

从仓库根目录执行（仅新增对应扩展文件，不修改配置、模型、MCP、原有扩展或技能）：

```sh
python3 -I scripts/install_agent_context.py --tool pi
python3 -I scripts/install_agent_context.py --tool omp
```

安装位置分别为 `~/.pi/agent/extensions/baton-context.ts` 与 `~/.omp/agent/extensions/baton-context.ts`。安装时固定本仓库的脚本路径和 Python 可执行文件。仓库或解释器迁移后需人工检查更新；相同安装为 no-op，不覆盖内容不同的已有文件或 symlink 目标。

PI 已安装版本的扩展文档支持该全局自动发现目录；OMP 使用其全局 agent 扩展目录。重启对应 Agent 加载；PI 也可用 `/reload`。不启动 Agent 或模型来完成安装。

扩展处理：

1. `session_start`：只读预载快照。
2. `before_agent_start`：重新读取当前 scope/session，追加显式规则；PI 的字符串与 OMP 的数组系统提示分别保留原形，不替换其他扩展规则。
3. `context`：只在请求消息副本中插入临时 custom context，不使用 `sendMessage`，不保存到原生会话历史。相同接入消息只保留一份；scope/session 改变时不注入旧快照。

读取进程最长 2.5 秒、输出有限长，不把用户提示放在进程参数或日志里。只终止本扩展创建的超时读取子进程。OMP subagent 和 revive 不执行本接入。

## Claude：受保护配置，由用户本人确认

本机如果存在 Hook / 设置防篡改门禁，**AI 不得自行修改或换工具绕过**。只准备下面的合并步骤，由用户在自己的终端执行。保留现有 Fleet / 安全 / 其他启动 Hook。

需要追加到 `~/.claude/settings.json` 的 `hooks.SessionStart` 数组中的一项：

```json
{
  "matcher": "startup|resume|clear|compact",
  "hooks": [{
    "type": "command",
    "command": "python3 -I \"$HOME/.agent-baton/scripts/baton_agent_context.py\" --tool claude --format claude",
    "timeout": 8
  }]
}
```

`.agent-baton` 必须指向含本脚本和 `lib/` 的完整安装。此命令返回标准 `SessionStart.additionalContext`，不触碰现有受保护的 Hook 脚本。

**以下操作只供用户本人执行，不由 AI 执行：**

```sh
(
  set -eu
  umask 077
  settings="$HOME/.claude/settings.json"
  backup=$(mktemp -d "$HOME/.claude/baton-context-backup.XXXXXX")
  cp "$settings" "$backup/settings.json"
  chmod 600 "$backup/settings.json"
  tmp=$(mktemp "$HOME/.claude/baton-context-settings.XXXXXX")
  cmd='python3 -I "$HOME/.agent-baton/scripts/baton_agent_context.py" --tool claude --format claude'
  jq --arg cmd "$cmd" '
    .hooks //= {} |
    .hooks.SessionStart //= [] |
    if any(.hooks.SessionStart[]?.hooks[]?;
      .type == "command" and
      ((.command // "") | test("baton_agent_context.py|session-context.sh")))
    then .
    else .hooks.SessionStart += [{
      matcher: "startup|resume|clear|compact",
      hooks: [{type: "command", command: $cmd, timeout: 8}]
    }] end
  ' "$settings" > "$tmp"
  jq -e 'type == "object"' "$tmp" >/dev/null
  mv "$tmp" "$settings"
  printf '已合并；原配置备份在 %s\n' "$backup"
)
```

合并会去重；如果已经存在旧版 BATON startup Hook，应先人工核对其 matcher 和命令，不重复追加。随后重启 Claude，或在 `/hooks` 检查配置。仅文件安装 / 合并不能证明真实启动事件已触发；本接入不以发起付费模型请求来验证。

## 离线验证

```sh
python3 -m unittest discover -s tests -p 'test_agent_context.py' -v
node --no-warnings --test tests/agent_context_extension.mjs
```

Python 测试使用隔离 Git / BATON 目录，检查作用域、private 最新修订、过期 / superseded、源证据、限长、无事件写入、Claude JSON、异常 fail-open 与安装保护。Node 测试用无模型的原生事件接口与读取进程 stand-in，检查 PI / OMP prompt 形状、临时消息、不变的原始消息、scope/session 切换、失败 / 超时及 subagent / revive。

上述测试不代表已在真实模型轮次中加载扩展。生产检查应区分：源代码与离线验证、文件安装、用户重载后的原生触发，以及显式 `remember` 的真实使用情况。

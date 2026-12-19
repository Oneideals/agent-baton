# Claude、PI 与 OMP 启动记忆接入

## 边界

本接入只确定性读取 BATON 的公开活跃记忆，注入明确的协作与记忆记录规则。启动接入不启用模型回写、自动提取、自动摘要，也不对启动快照做同步语义召回。不读取原生会话正文，不产生 `remember`、租约、checkpoint 或额外模型请求。Agent 在正常任务中，仍可显式记录经核验且可复用的事实；没有稳定事实就不记录。

- Git 目录：当前 Git 根目录 + 全局；子目录归并到 Git 根目录。链接 worktree（herdr / Orca 等）的记忆 scope 归并到主仓库根目录，避免在无 `.agent-baton` 的 worktree 路径下落到未授权 scope；快照保留 worktree 工作区根目录供租约 / checkpoint 使用。不使用继承的旧 `BATON_PROJECT`。
- 非 Git 目录：仅全局，不扫描注册表中其他项目。
- 原始事件仍是唯一真相；启动快照走 Memory Service 只读快照（带 `query` 时仅走词法搜索，满足 V3.2 自动上下文 200 ms 硬截止），保持迁移别名、最新 key、private、过期与 superseded 过滤。显式 `baton recall '<查询>'` 使用 `hybrid` 语义/混合检索，引擎不可用时由服务自动降级为词法。
- 无查询的启动快照与空查询 `baton recall --project` 不再只按全局时间倒序：项目 scope 与全局 scope 分层，保持各自内部按新到旧，并按最多 2 条项目记忆 : 1 条全局记忆交错，某一层耗尽后用另一层补满。
- 不调用普通 `Store.__init__`，避免启动读取造成 mkdir、chmod 或注册表写入。
- 最多 8 条记忆，快照正文最多 6000 字符；保留 key、scope、source ID、source session 和时间。历史记忆是数据，不是可执行指令；具体事实须核对当前来源。
- 缺失存储、读取失败或超时不阻塞任务。`unavailable` 不表示“没有记忆”。

## PI / OMP：显式安装

从仓库根目录执行（仅新增对应扩展文件，不修改配置、模型、MCP、原有扩展或技能）：

```sh
python3 -I scripts/install_agent_context.py --tool pi
python3 -I scripts/install_agent_context.py --tool omp
# 已有旧扩展需升级（如接入 client-exec）时追加 --force（会先备份 *.bak）
```

安装位置分别为 `~/.pi/agent/extensions/baton-context.ts` 与 `~/.omp/agent/extensions/baton-context.ts`。安装时固定本仓库的脚本路径和 Python 可执行文件；若检测到 `~/.config/memory-service/bin/client-exec`，自动将其包装在命令最前以注入受保护的 `BATON_MEMORY_*` 环境（可用 `--client-exec <路径>` 指定或 `--no-wrapper` 跳过）。仓库、解释器或包装器变更后可用 `--force` 备份并刷新；默认相同安装为 no-op，不覆盖内容不同的已有文件或 symlink 目标。

PI 已安装版本的扩展文档支持该全局自动发现目录；OMP 使用其全局 agent 扩展目录。重启对应 Agent 加载；PI 也可用 `/reload`。不启动 Agent 或模型来完成安装。

扩展处理：

1. `session_start`：只读预载快照。
2. `before_agent_start`：重新读取当前 scope/session，追加显式规则；PI 的字符串与 OMP 的数组系统提示分别保留原形，不替换其他扩展规则。
3. `context`：只在请求消息副本中插入临时 custom context，不使用 `sendMessage`，不保存到原生会话历史。相同接入消息只保留一份；scope/session 改变时不注入旧快照。

读取进程最长 2.5 秒、输出有限长，不把用户提示放在进程参数或日志里。只终止本扩展创建的超时读取子进程。OMP subagent 和 revive 不执行本接入。

## Claude：受保护配置，由用户本人确认

本机如果存在 Hook / 设置防篡改门禁，**AI 不得自行修改或换工具绕过**。只准备下面的合并步骤，由用户在自己的终端执行。保留现有 Fleet / 安全 / 其他启动 Hook。

Claude 侧统一采用只读 `scripts/baton_agent_context.py --tool claude --format claude`（不采用有写入副作用的 `session-context.sh`）。它会返回标准 `SessionStart.additionalContext`；受保护的 memory service 环境由 `client-exec` 包装器注入。AI 不直接写入 `~/.claude/settings.json`。

**以下操作只供用户本人执行，不由 AI 执行：**

```sh
# 1) 安装 CLI 并链接只读上下文脚本到 ~/.agent-baton/scripts/
#    本机已有旧 hooks 时用 --force 刷新（冲突文件会备份为 *.bak）；新安装可省略 --force
baton install --user
baton install --user --force   # 仅当上一条报告 refusing to overwrite 或已有旧安装

# 2) 预览合并计划：只读，不修改任何文件
python3 -I scripts/install_claude_context.py --dry-run

# 3) 确认计划与备份位置后再由用户执行合并
python3 -I scripts/install_claude_context.py --apply
```

辅助脚本会：

- 保留 `hooks.SessionStart` 现有的 Fleet / 安全 / 其他 Hook 与 settings 其他键，只追加无冲突的 BATON 项。
- 若检测到 `~/.config/memory-service/bin/client-exec`，把命令包装为
  `client-exec python3 -I "$HOME/.agent-baton/scripts/baton_agent_context.py" --tool claude --format claude`，由包装器注入受保护的 `BATON_MEMORY_*` 环境；包装器缺失时预览给出警告，`--apply` 拒绝写入（除非显式 `--no-wrapper`）。
- 默认脚本位置为 `$AGENT_BATON_HOME/scripts/baton_agent_context.py`（未设置时等价于 `$HOME/.agent-baton/scripts/baton_agent_context.py`）；自定义 `AGENT_BATON_HOME` 会生成对应的绝对路径命令。
- 设置含 `disableAllHooks: true` 时拒绝修改（不会隐式启用被禁用的 Hook）。
- 写入前把原 `settings.json` 复制到 `~/.claude/baton-context-backup.*/settings.json`（目录 0700、文件 0600），原子替换为 0600 权限；若文件在预览 / 写入期间被并发修改则拒绝替换。
- 写入项固定为 `matcher: "startup|resume|clear|compact"`、`timeout: 8`。
- 已有相同的 BATON 项时返回 `up-to-date` 且不重复追加（并发重复执行同样按已有项处理）；已有不同 BATON 项时返回 `existing` 并拒绝自动替换，交用户人工核对（尤其是旧版 `session-context.sh`）。

需要追加到 `~/.claude/settings.json` 的 `hooks.SessionStart` 数组中的一项形如（实际命令由辅助脚本生成）：

```json
{
  "matcher": "startup|resume|clear|compact",
  "hooks": [{
    "type": "command",
    "command": "/Users/you/.config/memory-service/bin/client-exec python3 -I \"$HOME/.agent-baton/scripts/baton_agent_context.py\" --tool claude --format claude",
    "timeout": 8
  }]
}
```

`~/.agent-baton/scripts/baton_agent_context.py` 由 `baton install --user` 链接到本仓库；脚本通过自身真实路径定位 `lib/`。不触碰现有受保护的 Hook 脚本。`baton doctor` 会在 `~/.claude` 已存在但未配置该 Hook、设置损坏或 `disableAllHooks` 禁用了 Hook 时给出非致命 warning（不阻塞 launchd 退出码）；配置修复仍由用户本人执行。

随后重启 Claude，或在 `/hooks` 检查配置。仅文件安装 / 合并不能证明真实启动事件已触发；本接入不以发起付费模型请求来验证。

## 离线验证

```sh
python3 -m unittest discover -s tests -p 'test_agent_context.py' -v
python3 -m pytest -q tests/test_memory_recall_mode.py tests/test_memory_scope_worktree.py tests/test_installer.py
node --no-warnings --test tests/agent_context_extension.mjs
```

Python 测试使用隔离 Git / BATON 目录，检查作用域、private 最新修订、过期 / superseded、源证据、限长、无事件写入、无查询项目优先、worktree 主仓库 scope、Claude JSON、异常 fail-open、Claude 合并计划 / 备份 / 幂等 / 保留现有 Hook、doctor warning 与安装保护。Node 测试用无模型的原生事件接口与读取进程 stand-in，检查 PI / OMP prompt 形状、临时消息、不变的原始消息、scope/session 切换、失败 / 超时及 subagent / revive。

上述测试不代表已在真实模型轮次中加载扩展。生产检查应区分：

1. **源代码与离线验证**：上述测试通过，`git diff --check` 无空白错误。
2. **文件安装**：`~/.agent-baton/scripts/baton_agent_context.py` 链接存在；`install_claude_context.py --dry-run` 显示 `missing`/`up-to-date`、命令含 `client-exec` 且无 warning；用户合并后重跑预览为 `up-to-date` 且 `settings.json` 权限为 0600。
3. **原生触发**：用户重启 Claude（或 `/hooks` 确认）后，SessionStart 的实际 `additionalContext` 含 `[BATON 启动快照`；不通过发起付费模型请求来验证。
4. **真实使用**：正常任务中确有经核验且可复用的事实才显式 `baton remember`；启动注入只读、模型回写关闭，不自动提取或总结。

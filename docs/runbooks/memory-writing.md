# 长期记忆写入规则（Runbook 索引）

面向 Agent 的完整长期记忆写入判据（三问门控、`category` 边界、非记忆内容分流、`key`/`scope`/`private` 约束与写后核验）以单一真相源维护在：

- [`template/skills/baton-memory/writing-rules.md`](../../template/skills/baton-memory/writing-rules.md)（配合 [`SKILL.md`](../../template/skills/baton-memory/SKILL.md)）

## 跨项目分发与运行时指针

- **跨工具/跨仓库分发**：执行 `baton install --user --skills` 或 `baton install --project --skills` 时，会把 `template/skills/baton-memory/` 目录软链到各本地 AI 工具的 skills 目录，使所有工作区中的 Agent 都能直接读取同级 `writing-rules.md`。
- **运行时提示指针**：
  - 只读启动上下文（Claude / PI / OMP）：[`lib/baton_agent_context.py`](../../lib/baton_agent_context.py)（设计边界见 [`agent-startup-context.md`](agent-startup-context.md)）
  - Codex / Shell 启动 Hook：[`hooks/session-context.sh`](../../hooks/session-context.sh)
  - Antigravity PreInvocation Hook：[`hooks/antigravity-baton-hook.py`](../../hooks/antigravity-baton-hook.py)
  - MCP `remember` 工具描述：[`lib/baton_mcp.py`](../../lib/baton_mcp.py)
  - `baton finish` 收尾提示与 `--remember` 参数：`bin/baton`

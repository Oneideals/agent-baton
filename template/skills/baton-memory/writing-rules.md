# Agent 长期记忆写入规则（`baton remember`）

面向所有在工作区中运行的 Agent（CLI / MCP）。长期记忆是**高信噪比、跨会话可复用的已核验事实库**，不是工作日志或对话缓存。

## 1. 写入前门控：三问全过才写

收尾前或会话中出现重大结论时，依次检查以下三问；**任一为否即跳过写入**（没有稳定事实时写 0 条是正确行为，禁止凑数）：

1. **跨会话必要性**：下周的自己或其他工具里的 Agent 不知道它，会不会走错路、重踩同一个坑、或推翻已定方案重做一遍？
2. **不可自查性**：仅看当前代码、`git log`、项目文档或 `baton search`（原始对话检索），是否**难以直接拿到**或必须重新推理才能得出？
3. **已核验确定性**：是否已被用户拍板、测试实测、根因定位或契约确认，而非“可能是 / 看起来像”的未证实推断？

- **单轮上限**：常规任务收尾精选 **0–3 条**；一条记忆只写一个独立事实（结论 + 依据或边界）。

## 2. Category 选择表（仅限 6 个枚举值）

| `--category` | 适用内容 | 写什么（含依据/边界） |
| --- | --- | --- |
| `decision` | 架构/方案选型与取舍 | 选了哪条路、为什么选、明确否决了哪个备选 |
| `lesson` | 踩坑根因与避坑法 | 触发条件、真实根因、下次可直接执行的规避/修复动作 |
| `preference` | 用户长期工作偏好 | 语言、格式、交付/审批/评审口径等跨任务习惯 |
| `project` | 项目稳定背景与边界 | 模块职责边界、外部依赖约束、领域不变量（代码里不易看全的上下文） |
| `plan` | 已拍板的后续阶段计划 | 用户已确认、跨越当前会话的下一步方向（非单轮临时 todo） |
| `progress` | 重要阶段里程碑收口 | 仅大版本或阶段节点（如“M0–M6 迁移完成”）；日常改动不写 |

## 3. 分流路由：不进长期记忆的内容去哪里

| 内容类型 | 正确去向 |
| --- | --- |
| 今天改了什么、单轮流水账 | 留在原文与 Git 提交里，回查用 `baton search --recent` 或 `baton timeline` |
| 对话原文、报错长输出、命令过程 | 原文已入本地索引，检索用 `baton search '<关键词>'`（MCP `conversation_search`） |
| 未完成事项、待修复缺陷 | 用 `baton finish --issue '<id>:open:<说明>'` 记 issue，完成后用 `baton resolve` 关闭 |
| 代码里一眼可见的实现细节 | 读源码或 `grep`，不重复抄入记忆 |
| 里程碑进度文件 | 严禁手改自动生成的 `PROGRESS.md`；需要项目内文档时写 `docs/milestones.md` |
| 未核验猜测、临时调试标记、凭据/Token/Cookie | 丢弃；严禁写入任何记忆、摘要或提交说明 |

## 4. Key、Scope、隐私与接口硬约束

违反以下契约会直接触发服务端 `409 Conflict` 或 `422 Unprocessable Entity` 报错：

- **同一事实复用同一 `--key`**：`--key` 限 1–200 字符，用稳定语义短标识（如 `kebab-case`）。同 scope 下重复使用同一 `key` 会自动追加修订并保留演进链，禁止换个说法新造重复 `key`。写前先查 `baton recall '<关键词>' --project <root>`（不传 `--project` 查全局）。
- **`category` 不可变（409）**：已存在的 `key` 不能通过 `remember` 改换 `category`；确需改变含义时应启用新 `key`。
- **`private` 粘性保护（409）**：已标为 `--private` 的 `key` 再次写入时必须继续带 `--private`（公开条目补充 `--private` 收紧为私有是允许的）。
- **Scope 判定**：项目相关的 `decision` / `lesson` / `project` / `plan` / `progress` **必须**传 `--project <root>`（Git 链接 worktree 会自动归并到主仓库根目录，无需手动拼接路径）；**只有**跨项目通用的个人偏好或通用工具教训才省略 `--project` 写入全局。
- **隐私与时效**：含敏感/仅本人可见上下文加 `--private`（启动快照与默认 `recall` 会隐藏，需 `--include-private` 读取）；有过期时间的约定加 `--expires-at '<ISO-8601 带时区>'`（如 `2026-12-31T23:59:59+08:00`）。
- **只传受支持字段（422 防护）**：Memory API v1 仅支持 `--tool`、`--key`、`--category`、`--text`、`--project`、`--private`、`--expires-at`（MCP 对应工具 `remember` 的同名字段）。不要传已废弃参数：`--file`、`--status`、`--verified`、`--scope`、`--source-session`、`--confidence`、`--superseded-by`。

## 5. 写入时机、命令与写后核验

1. **写入时机**：
   - **会话收尾（主路径）**：释放租约时可用 `--remember` 一步完成（可重复，格式错或写入失败只打印 `remember-warning:` 到 stderr，不阻断释放租约）：
     ```bash
     baton finish --project <root> --tool <tool> --session <sid> --summary '<summary>' \
       --remember '<category>:<key>:<verified fact>'
     ```
   - **会话中当场写入**：用户明确要求“记住这个/以后都这样”，或刚刚拍板重大决策/定位关键根因时，立即调用：
     ```bash
     baton remember --tool <tool> --key '<stable-key>' --category <category> --text '<verified fact>' --project <root>
     ```
     （仅跨项目全局事实省略 `--project <root>`。）
2. **写后核验**：关键条目写完后，执行 `baton recall '<关键词>' --project <root>` 确认可命中（全局条目不加 `--project`）；需要核对来源与修订历史时执行 `baton why '<stable-key>' --project <root>`。

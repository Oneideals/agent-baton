# 项目记忆路径迁移

项目移动后，`events.jsonl` 中历史 memory 事件的 `project` 仍是旧绝对路径。注册新路径不会改写旧事件，严格项目检索会排除这些来源。本功能用显式、宿主绑定的本地映射恢复身份，**不自动按项目名、Git remote 或父目录替换合并**。

## 1. 预览与应用

```bash
# 路径必须逐一明确指定；旧身份必须存在于当前项目的事件文件中
baton migrate-memory --project /path/to/current --from /path/to/old --json

# 检查预览、备份事件与已有映射后，显式写入
baton migrate-memory --project /path/to/current --from /path/to/old --apply --json
baton recall --project /path/to/current --json
baton why memory_key --project /path/to/current --json
baton doctor --json
```

默认 dry-run 只读，不改事件、注册表或映射，也不创建或写入锁文件。预览包含来源事件数、Key 数、与当前已承认身份共用的 Key 数；不是有效公开记忆数。重复应用同一个映射幂等。多次搬迁、多个旧身份必须分别指定，不接受通配符或隐式传递映射。

映射保存在当前项目 `.agent-baton/memory-scopes.json`，权限 `0600`，包含版本、精确宿主路径及旧路径列表。不要提交该运行时文件或事件日志。已注册目标的应用不修改 `projects.json`；未注册目标在显式应用时补充当前路径注册，使全项目检索、`why` 和 `doctor` 也能发现它，旧注册条目不自动删除。不会自动启动服务。

### 1.1 第二次搬迁：显式重新绑定宿主

假设 A 的历史事件已在 B 中显式映射，再把整个 B 移至 C，文件里的宿主仍记录 B。**注册 C、Recall 或 doctor 都不会自动接受这个旧宿主，也不会继承 B 的旧身份列表。** 只有显式迁移允许检查并重新绑定：记录的宿主路径必须在文件系统中不存在，或其精确解析结果就是 C；若仍指向另一目录（即使未注册、同名或同 remote），拒绝操作。悬空或循环软链也不能作为“不存在”的证明。

```bash
# 在 C 预览：重新绑定 B -> C，并清空旧映射，只承认本次指定的 A
baton migrate-memory --project /path/to/C --from /path/to/A --json
baton migrate-memory --project /path/to/C --from /path/to/A --apply --json

# 若 C 的原始事件中也包含 B 的 memory，再单独明确承认 B
baton migrate-memory --project /path/to/C --from /path/to/B --apply --json
```

也可以先指定 B、再指定 A；每个来源都必须确实存在于 C 的原始事件文件中。第一次成功应用会把宿主改为 C，旧映射列表重置为**仅本次请求的来源**；即使 A 曾在 B 中映射，这次仍不是 `already_mapped`。后续同宿主的显式调用才追加其他来源，不自动继承任何旧身份。旧列表中的所有条目仍须完整通过格式、唯一性、数量和路径安全检查；不能借重置绕过损坏或冲突的元数据。

JSON 报告同时用于 dry-run 和 apply：

| 字段 | 含义 |
| --- | --- |
| `rehosting` | 本次计划是否重新绑定宿主；仅 `applied=true` 表示已应用 |
| `previous_project` | 检查时元数据记录的宿主（无元数据时为当前宿主） |
| `aliases_reset` | 重新绑定时丢弃的旧映射列表；不重新绑定时为空 |
| `aliases_after` | 本次成功应用后的精确映射列表 |
| `already_mapped` | 本次来源是否已被当前宿主承认；重新绑定时为 false |
| `shared_keys` | 与重置后仍承认的当前身份共用的 Key 数；被丢弃的旧别名不计入 |

预览仅在内存中规划，不改元数据、事件或注册表，不创建或打开写锁。未知来源、歧义、锁错误或发布前失败都不能让重新绑定生效；注册行为和发布后的持久化警告沿用原契约。目标注册先于映射发布，后者失败时新增注册可能保留，但不会因此接受旧宿主映射。复制到仍存活的其他宿主的映射不能通过此入口重新绑定。仅凭本地路径无法区分“真正移动”和“复制后原宿主已删除”，因此显式请求与私有备份仍是必要的人工确认。

## 2. 真相、覆盖与权限

- `events.jsonl` 原文保持不变；只对**当前宿主事件文件里的 memory** 构造规范化读取结果：`project` 为当前路径，`original_project` 保留历史路径。原始导出、其他事件和附件不改写。
- 先按规范化的 `(project, memory_key)` 选择最后更新，再处理 active、private、TTL 和 category，避免旧公开版本因新私有/过期/作废版本被过滤而复活。同时间戳保持原事件文件的追加顺序。
- 全局查询不会获得项目来源；其他项目不会获得该映射；工作台或其他宿主文件中的同名旧 scope 不会借此取得当前身份。
- 旧路径仍存在于不同根目录时拒绝合并；已存在的路径仅在其精确解析结果等于当前根时允许，例如同根软链别名。不同项目名相同、同 remote 不能作为依据。
- 若同一旧身份也存在于另一个已注册项目的 memory 事件或有效映射中，管理操作拒绝，要求人工核对副本。
- 读取不会接受不同宿主的映射；必须经上述显式安全检查重新绑定。损坏、过大、软链/硬链映射文件、事件或状态目录软链，都不能授予历史来源规范化身份；当前路径事件仍按原有规则读取。旧路径重新出现为另一目录或别名被重定向后同样关闭旧身份，`doctor` 报告原因。

## 3. 语义增强与诊断

CLI、MCP 和 Hooks 的 Recall 共用当前来源快照。映射生效后，可选语义检索也只能使用规范化后的当前公开有效来源；旧索引与来源指纹不一致时降级，不放行旧向量结果。需要继续使用增强时，在原有项目授权下显式重新同步。

**语义增强仍默认关闭。** 本迁移不配置 embedding、不上传任何来源、不触发 worker、不提炼会话、不赋予新的检索权限。持续运行 BATON 也不意味着操作事件自动成为长期 memory。

`doctor` 会报告当前项目事件里未映射的非当前 memory scope，以及无效映射；`doctor --fix` 不自动选择或应用迁移。JSON 诊断沿用现有 CLI 退出码契约。

发布映射是提交点：若映射已可见但后续目录持久化确认失败，返回 `applied=true` 与 `publication_warning=true`，而不是声称回滚。文本 CLI 显示警告。

## 4. 备份与回退

真实迁移前自行保留原事件、注册表和已有映射的私有备份。应用仅写映射，不改事件，因此回退时恢复原映射（首次应用则移走新增映射）即可恢复原检索身份；先检查目标文件，不要删除事件历史。已生成的派生索引需按原有授权和清理规则重新核对。

```bash
python3 -I -m unittest discover -s tests -p test_memory_migration.py
python3 -I -m unittest discover -s tests -p test_core.py
python3 -I scripts/lint_docs_cli.py
```

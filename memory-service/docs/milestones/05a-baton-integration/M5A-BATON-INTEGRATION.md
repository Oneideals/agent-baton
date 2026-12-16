# M5a 隔离 BATON 副本接入（M5A-BATON-INTEGRATION）

**状态**：M5a 隔离副本接入实现完成；首轮独立复验发现的 2 项 P1、1 项 P2 与第二轮残留 P1-3 均已修复并通过回归复验，并已由用户验收（2026-12-15；未 commit/push）。  
**日期**：2026-12-15  
**范围**：在 `m5a/baton-dev-copy/` 隔离副本中，将 BATON 的长期记忆入口切换到 Memory Service：`MemoryPort`、Store 内存方法、CLI/MCP、`baton://memories`、启动上下文与 SessionStart Hook、Fleet 简报、日报/索引导出、迁移别名作用域身份、失败与只读隔离。  
**真实数据**：未触碰生产 BATON、真实仓库运行态、`~/.agent-baton`、真实记忆、凭据或日志；所有验收只使用合成项目、临时目录、临时 `AGENT_BATON_HOME` 与 loopback 服务；未修改 `m0/baton-dev-copy`、冻结评测集 `eval/v4`、`eval/shared` 或生产命令链接。

## 1. 核心结论

> [!important]
> M5a 隔离副本运行期仅支持 Memory Service：Store 的 `remember / active_memories / recall / why` 保留旧调用签名与旧 JSON 类型，但统一转交 `MemoryPort` 与 memory-service 轻客户端；旧 JSONL 实现只保留在 M0 隔离参考副本 `m0/baton-dev-copy`，不参与 M5a 运行时分支。

- **服务不可用失败关闭**：服务缺失、超时、冲突、越权均返回显式错误；普通 `recall` 不会返回伪造的空列表，CLI/MCP 错误可见；M5a 不因服务故障回写旧 JSONL。
- **既有类型不破坏**：普通 `baton recall --json` 仍是记忆对象列表；增强模式（`--evidence` 等）仍返回 `{memories, retrieval}`；`why --json` 仍为 `{key, chain, count}`；MCP 工具参数与 `tools/list` 与 M0 参考副本逐字节快照一致。
- **作用域与隐私优先**：`baton://memories` 只枚举当前身份获准范围，`include_private` 开关不能授予范围或私有权限；默认输出隐藏 private，只有具备权限且显式请求时才可见；当前上下文只读公开有效版本，`why`/历史需要显式历史调用。
- **旧公开版本隔离**：修订后的旧公开版本仅能在 `why` 历史链中看到，不进入普通检索、启动上下文、日报/索引当前分区，也不进入时间线、导出或日志服务路径。
- **派生页面可追溯**：日报任务事件仍来自 BATON 本地事件；记忆分区来自 Memory Service 快照并按 `source_id` 去重；索引保留来源、`memory_id`、`revision` 与重建/限制说明；自动脚本与手动 `baton review` 在任一必需来源损坏或缺失时均失败且不覆盖既有日报；模型与自动回写始终关闭。
- **零新增依赖**：`MemoryPort` 与 M5a 工具仅使用 Python 标准库与既有 memory-service 轻客户端；未安装包或模型。
- **未进入 M5b/M6**：真实导入、维护窗口与真实迁移尚未开始，需要单独授权。

## 2. 架构与范围

### 2.1 隔离副本与变更文件

M5a 以 `m0/baton-dev-copy` 为底稿复制到 `m5a/baton-dev-copy`（177 个源码文件）；只修改以下文件：

| 文件 | 变更 |
|---|---|
| `lib/baton_memory_port.py`（新增） | `MemoryPort` 适配器：`remember / recall / list_active / why / context / snapshot / status`，错误分类、重试与幂等、作用域授权、私有过滤、快照分页、旧事件类型转换、稳定项目作用域绑定；显式拒绝 API v1 无法持久化的旧元字段（`files`/`verified`/`scope`/`source_session`/`confidence`） |
| `lib/baton_core.py` | Store 内存方法只转交 `MemoryPort`；日报记忆分区改为服务快照并按来源 ID 去重；仅读 BATON 业务事件的加载器及其缺失/损坏失败关闭；手动 `review_memory` 与自动脚本统一严格读取；`all_events` / `timeline` / `export_events` 改为 BATON 业务事件 + 受权服务活跃记忆，绕过旧 JSONL 记忆事件与旧索引；`render_overview` 过滤 `workbench.jsonl` 中旧 `kind=memory` 行（保留 BATON 业务事件） |
| `bin/baton` | `log` 在服务模式下不再输出残留本地 JSONL 记忆事件（仅保留 BATON 本地业务事件） |
| `lib/baton_agent_context.py` | 启动上下文改用 200ms 短超时公开上下文；显式区分超时/缺失/无命中；声明历史数据非指令；禁写回；不使用旧本地索引缓存 |
| `hooks/session-context.sh` | Git 与非 Git 启动 Hook 均使用短超时服务读取；区分无命中、超时、缺失/未配置、暂不可用；不自动写入 |
| `lib/baton_fleet.py` | Fleet 简报记忆读取失败只跳过记忆段，不阻断简报、派发、等待与权限判断 |
| `lib/baton_memory_migration.py` | 元数据增加可选稳定 `scope_id`（`proj_[0-9a-f]{24}`）；首次成功服务写入后绑定；搬迁保留稳定 ID；校验非法/含糊映射 |
| `m5a/baton-copy-changes.json`（证据） | 与 M0 副本的差异清单与 SHA-256 |

其他 `lib/baton_mcp.py`、`lib/baton_semantic.py`、`scripts/baton_daily_review.py` 未改源码，但通过 Store/Port 接入服务模式并由验收覆盖。

### 2.2 MemoryPort 与错误语义

- 运行配置通过环境变量提供：`BATON_MEMORY_URL` / `MEMORY_URL`、`BATON_MEMORY_TOKEN` / `MEMORY_TOKEN`、`BATON_MEMORY_TENANT`（默认 `local`）、`BATON_MEMORY_GLOBAL_SCOPE`（默认 `global`）、`BATON_MEMORY_SCOPES`（允许的 scope 白名单）、`BATON_MEMORY_PAGE_SIZE`（1–5000）、`BATON_MEMORY_TIMEOUT_MS`（默认 10000）、`BATON_MEMORY_CONTEXT_TIMEOUT_MS`（默认 200）、`BATON_MEMORY_RETRIES`（默认 2）、`BATON_MEMORY_SERVICE_ROOT`。
- `BATON_MEMORY_BACKEND` 在 M5a 运行期仅接受 `service`（默认）；显式设为其它值会明确报错，不会回到旧实现。
- 写操作在首次写请求前生成操作 ID（`memp_<uuid>`），超时/可重试错误沿用同一 Idempotency-Key 重试；服务端回执重放不产生重复记忆（验收含“先落库后丢响应”模拟）。
- 按旧业务键更新时定位当前 active 记忆，校验分类、可见性迁移与预期修订；错误修订、分类变化、private→public 隐式变更均返回显式 `MemoryPortConflict`；服务端 409 `revision_conflict` 等错误不降级为空结果。
- 读取结果通过 `GET /v1/memories/{id}` 投影确认 `scope_id` 与可见性：只接受请求范围内条目；private 默认过滤；即使令牌有私有权限，调用方未显式 `include_private` 时也不返回。
- 快照分页循环合并到 `complete=true`；检测不前进的游标并报错；`snapshot` / `status` 均属于 MemoryPort 最小覆盖面。

### 2.3 历史输出与兼容差异

> [!important]
> 首轮独立复验发现的历史输出与兼容性缺口已按 P1 → P2 顺序修复；以下旧行为与 M5a 预期变化均有回归验收覆盖。

| 旧行为 / 入口 | M5a 服务模式行为 |
|---|---|
| `timeline` / `export` / `log` 直接输出本地 JSONL 记忆事件 | `timeline` / `export` 仅输出 BATON 本地业务事件 + 当前身份获准的 Memory Service 活跃记忆；不再读取旧 JSONL `kind=memory` 或旧本地 SQLite 时间线索引；旧公开修订只能在显式受权 `why` 历史链中查看。`log` 仅保留 BATON 本地业务事件，不再输出残留本地记忆事件。服务不可用或越权时显式报错，不回退读取本地旧记忆 |
| `baton remember --verified/--file/--source-session/--confidence/--scope` 保存元字段 | API v1 不能持久化这些字段，`MemoryPort` 在任何写请求前显式返回 `unsupported_field`（CLI rc=2），不静默丢弃、不伪造成功；`files=[]` 等默认值仍可用 |
| `baton remember --status superseded --superseded-by ...` | 显式拒绝 `non-active memory status` / `unsupported_field`；更新同一业务键通过修订新版本实现 |
| 修改类别、private→public 隐式变化 | 显式 `conflict`，要求先显式处理可见性或保持类别不变 |
| `BATON_MEMORY_BACKEND=legacy` | M5a 运行期拒绝，旧实现只在 `m0/baton-dev-copy` 对照 |
| `baton review` 与自动日报脚本 | 两者均严格读取；本地项目事件损坏/缺失、归档缺少 live workbench、服务不可用均失败且不覆盖既有日报/索引；仅含 `memory-scopes.json` 的新服务项目仍允许无本地任务事件 |
| 旧本地 JSONL 记忆事件混入日报/索引 | 日报与索引只从 BATON 业务事件 + Memory Service 快照/受权活跃记忆生成；旧本地记忆事件不进入公开分区 |
| `overview` / MCP `baton://status` 输出 workbench 旧记忆 | `render_overview` 不再渲染 `workbench.jsonl` 中的旧 `kind=memory` 行，只保留 BATON 本地业务事件；不绕过服务作用域/私有/撤销状态。`views/overview.md` 为可重建派生页，运行期不读取旧文件，`baton overview` 原子覆盖为新内容；存量旧页在 M6 切换时重建或删除 |

## 3. 入口覆盖与验收对照

| 计划入口 | M5a 行为 | 验收证据（`m5a/baton-integration.json`） |
|---|---|---|
| Store `remember / active_memories / recall / why` | 保留签名与旧事件类型，统一经 `MemoryPort`；空查询返回受权活跃列表；旧实现只在 M0 参考副本 | `memory_port_contracts`、`cli_contracts_and_snapshots` |
| CLI/MCP 参数与旧 JSON 类型 | 普通 `recall --json` 列表；增强 `memories/retrieval`；`why` 对象；不可用显式错误；参数/工具列表与 M0 快照一致 | `cli_contracts_and_snapshots`、`failure_no_writeback_and_isolation` |
| `baton://memories` | 仅枚举身份获准范围；私有开关不授权；`BATON_MEMORY_PAGE_SIZE=1` 分页完整；越权显式 403/跳过非授权范围 | `mcp_tools_and_resource`、`memory_port_contracts` |
| 启动上下文/Hooks | 短超时公开上下文，最多 8 条、总长受限、声明历史数据非指令；超时/缺失/无命中分别展示；无自动回写 | `startup_context_and_hook` |
| Fleet 简报 | 最多 5 条；非 Git 仅全局；纯 lookup 不读；失败只跳过记忆段；派发/等待/权限路径不读取记忆服务 | `fleet_brief` |
| 日报/索引/导出 | 业务事件来自 BATON；记忆分区来自服务快照并按 `source_id` 去重；自动脚本与手动 `baton review` 缺源/损坏均失败且不覆盖既有页面/不推进游标；模型与自动回写关闭；索引保留来源、`memory_id`、`revision` 与重建说明 | `daily_review_index_export`、`cli_contracts_and_snapshots` |
| 迁移别名与身份 | 显式搬迁保留稳定项目 ID；拒绝非法 scope id 与含糊/多项目映射；不继承额外跨项目权限 | `migration_scope_identity` |
| 服务离线与隔离 | 无旧 JSONL 回写；CLI/MCP/timeline 显式错误；M5a 副本无运行态、无实际本机路径、Port 仅 stdlib | `failure_no_writeback_and_isolation`、`cli_contracts_and_snapshots` |

补充行为：

- 当前上下文仅公开有效版本；将某键先公开后私有化/修订时，旧公开版本不会进入普通检索和启动上下文；`why` 历史链仍可显式查看修订历史。
- `recall --semantic` 在未启用语义索引时按 V3.2 保持可诊断降级（`retrieval.reason=semantic_disabled`，仍返回 `memories/retrieval`），不会伪造空结果；不授予旧语义缓存绕过权限的能力。
- 日报/索引导出页保持“派生页可重建、模型回写关闭”的既有约束，并显式提示修订/撤销/私有化/权限变化后需重建。

## 4. 验收结果

运行：`python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json`

- **8/8 场景通过**（`m5a/baton-integration.json`，仅合成数据/临时目录/loopback）；场景已加入针对首轮复验与 P1-3 的新检查：手动 `baton review` 损坏/缺失源不覆盖页面、`timeline/export/log` 仅服务受权活跃记忆且拒绝越权/不可用、旧 remember 元字段与非 active 状态显式拒绝、`overview` 与 MCP `baton://status` 不输出旧 workbench 记忆且重建旧 overview 文件。
- **全套测试 322 项通过**（318 项既有 + 4 项新增 `tests/test_m5a_baton_integration.py`）：`python3 -B -m unittest discover -s tests -q`。
- **M5a 专项测试 4 项通过**（Port 契约、CLI 契约与快照、失败无回写/隔离、副本隔离与服务-only）。
- **导入边界**：`python3 -I -B tools/check_import_boundary.py --json` → `ok=true`（39 文件，0 违规）；M5a `baton_memory_port.py` AST 扫描仅标准库与本地模块。
- **副本差异**：`m5a/baton-copy-changes.json` 记录相对 M0 副本改动 6 个文件（含新增 `bin/baton`）+ 新增 1 个文件，未包含 `.agent-baton` 运行态、数据库、日志或实际宿主路径；`lib/baton_core.py` 哈希已按 P1-3 修复更新。
- **约束复核**：未读写 `~/.agent-baton`/生产 BATON/真实记忆/凭据/日志；未修改 `m0/baton-dev-copy`、`eval/v4`、`eval/shared`；未安装依赖/模型；未 commit/push。

## 5. 未验证项与边界

1. **M5b/M6 未开始**：一次性导入器、对账演练、维护窗口停写、真实数据迁移、真实项目切换均不在 M5a 范围，需后续单独授权。
2. **旧实现回归参考位置**：M5a 运行时为 service-only；M0 副本 `m0/baton-dev-copy` 保留为旧 JSONL 行为对照。未要求 M5a 副本通过 M0 的 legacy 存储测试。
3. **语义/模型能力**：M5a 未启用 Hindsight 语义检索、付费模型、自动抽取/观察/Reflect；`--semantic` 仅验证默认关闭时的显式降级诊断。
4. **迁移别名**：验收覆盖元数据稳定 `scope_id`、搬迁、含糊映射拒绝与跨权限隔离；真实生产旧事件导入与 M5b 对账仍由后续里程碑覆盖。
5. **真实服务部署**：验收使用 loopback 临时 Memory Service；未启动或改动任何真实 Hindsight/Postgres 实例。
6. **快照跨页一致性（P3 残余）**：`_snapshot_payload` 依赖服务 `/v1/snapshots` 分页；服务每页生成不同 `snapshot_id`、水位对并发插入不一定变化，跨页并发删除/修订缺少可检测的失败关闭（首轮复验 P3-1）。M5a 仅在本地按身份去重，未修改已验收 M2 服务快照语义，记为残余限制。
7. **首轮独立复验 P3-2 覆盖缺口已补**：`tools/m5a_acceptance.py` 现覆盖手动 `baton review`、`timeline/export/log`、旧 `remember` 元字段拒绝与旧公开版本不进入服务历史输出的回归检查。

## 6. 复现命令

```bash
cd <memory-service>

# M5a 合成验收（临时目录 + loopback；不读写真实 BATON）
python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json

# M5a 专项与全套测试
python3 -B -m unittest tests.test_m5a_baton_integration -q
python3 -B -m unittest discover -s tests -q

# 导入边界
python3 -I -B tools/check_import_boundary.py --json
```

## 7. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 创建 M5a 隔离副本 `m5a/baton-dev-copy`，实现 `MemoryPort` 与 Store/CLI/MCP/启动上下文/Hook/Fleet/日报/迁移身份接入；新增 8 场景合成验收与 4 项专项测试，全套 322 项通过 |
| 2026-12-15 | 按首轮独立复验 P1-1/P1-2/P2-1 修复：手动 `baton review` 严格失败关闭；`timeline/export/log` 接入受权服务活跃记忆并排除旧本地记忆事件；旧 remember 元字段显式拒绝并补充兼容差异表；补验收回归，全套 322 项与 8/8 场景通过 |
| 2026-12-15 | 按第二轮独立复验 P1-3 修复：`render_overview` 过滤 workbench 旧 `kind=memory` 行，保留本地业务事件；`baton overview` 原子重建派生页、MCP `baton://status` 实时渲染均不再泄漏旧记忆；补 CLI/MCP 验收回归，全套 322 项、8/8 场景与导入边界通过 |

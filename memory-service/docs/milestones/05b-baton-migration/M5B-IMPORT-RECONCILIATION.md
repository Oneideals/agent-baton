# M5b 一次性导入与对账设计

> 状态：独立复验发现的 P1/P2 问题及第二轮复验发现的 P1-5 服务启动账本与 P2-1 中间目录符号链接残留均已修复并完成本地复验，用户已验收（2026-12-15；未 commit/push）。2026-12-15 按 M6 T2 发现修订空 `project_events` 规则：注册项目空的 `events.jsonl` 视为零事件项目，全局空来源仍失败关闭；修订及回归验收见 `m5b/M5B-EMPTY-PROJECT-EVENTS-AMENDMENT.md`，用户已于 2026-12-15 接受该修订。M5b 只使用临时目录、合成数据和 loopback 服务，没有读取或写入真实 BATON 记忆、生产配置或凭据。

## 1. 范围与边界

M5b 交付一次性只读导入器、对账报告与维护窗口操作清单，为 M6 正式迁移提供可复核的工具和演练证据。导入对象仅为旧 BATON 的原始 `kind=memory` 事件；任务、租约、Git、Fleet、交接记录、原始会话与非记忆事件保留在旧系统，不删除、不改写、不自动转成长期记忆。旧向量、索引、模型缓存和派生页面不导入，索引由新服务对当前获准内容重建。

隔离边界：

- 只在临时 `AGENT_BATON_HOME`、合成 Git 项目、临时 `MEMORY_HOME` 和 loopback Memory Service 上运行。
- 不读取 `~/.agent-baton` 或真实记忆；不修改生产 BATON；不启动隔离 Hindsight API/Postgres；不新增第三方依赖。
- 原始来源只读：快照在旧文件锁保护下复制，来源文件内容与摘要保持不变。

## 2. 模块

| 模块 | 职责 |
|---|---|
| `migration/baton/common.py` | 稳定错误码、UTC 时间解析、规范化 JSON 摘要、原子写入、路径/类型校验 |
| `migration/baton/source.py` | 发现来源、共享非阻塞锁、冻结只读快照、严格校验事件、清单与摘要、备份还原校验、来源漂移检查 |
| `migration/baton/plan.py` | 从已校验快照生成无原文摘要的迁移计划：流、修订顺序、重复单列、事件到修订映射、隐私/状态判定 |
| `migration/baton/importer.py` | 通过 Memory API v1 的幂等写入导入：创建、追加修订、终态隐藏（撤销）、历史核验、批次状态与断点重跑 |
| `migration/baton/reconcile.py` | 同一核对时刻比较新旧有效集合与全部历史；强制公开客户端、治理库只读审计与 API 检查，支持 `time_intent`/`timezone` 边界 |
| `migration/baton/window.py` | 持久化维护窗口状态机、受保护转换校验、切换前就绪检查、写入闸门、事故暂停与核验恢复、开放前中止、开放后故障决策 |
| `migration/baton/fallback.py` | 服务进程不可用时的只读兼容回退：令牌/主体授权、账本一致性校验、作用域/私有权限与 `valid_to`/`recorded_at` 双模式过滤，拒绝写入与旧 JSONL |
| `migration/baton/cli.py`、`__main__.py` | `python3 -m migration.baton` 命令行入口 |

## 3. 来源发现与快照

### 3.1 来源范围

1. 全局 `workbench.jsonl` 与 `archive/workbench-*.jsonl` 一并读取，归档按文件名排序，读取顺序与旧端一致（归档在前、实时 workbench 在后）。
2. `projects.json` 注册表：每个注册路径必须是存在的规范目录；缺失路径停止（不把未挂载或不可用项目当作空项目）。存在 `.agent-baton` 时要求 `events.jsonl` 存在；该文件允许为空或仅空白（表示已初始化但零事件的注册项目），仍按普通来源文件记入清单（`events=0`），不伪造事件或记忆。
3. 项目 `.agent-baton/memory-scopes.json` 可选，必须是宿主绑定的版本 1 元数据：`project == 当前宿主规范路径`，`old_projects` 是不存在且唯一的绝对路径别名，`scope_id` 匹配 `proj_[0-9a-f]{24}`；缺少时使用宿主路径派生的稳定 `scope_id`。
4. 每个项目文件中的记忆事件必须显式属于宿主或已声明别名；不能按同名路径、remote 或 `scope` 标签推断归属。全局事件携带非空 `project`、项目事件缺少/使用未映射 `project` 均停止。

### 3.2 锁与一致副本

- 全局来源在 `<source_root>/.lock` 上取得非阻塞共享锁；项目 `.agent-baton/.lock` 存在时同样取得共享锁。锁被占用返回 `source_busy`。
- 读取所有来源字节后再次在锁内复核摘要；读取期间发生变化返回 `source_changed`。
- 快照目录只能为空；复制文件设为只读 `0400`，清单 `manifest.json` 记录所有摘要与规范身份。
- `verify_snapshot` 重新计算摘要并核对每个文件摘要/字节数，拒绝符号链接或非普通文件；可选 `restore_dir` 必须为空，清单与全部来源文件先还原到临时目录并逐一核对摘要，全部通过后原子替换目标目录，还原结果可独立再次校验、漂移检查与生成计划。

### 3.3 清单字段与摘要

清单包含：

- 来源文件：来源标识、角色、原始路径、快照路径、文件 SHA-256、字节数、事件/记忆/非记忆计数、所属项目。
- 项目：注册路径、宿主路径、稳定 `scope_id`、显式旧路径别名、元数据/事件存在标记。
- 记录：事件 ID、完整事件内容哈希、`scope_id`/类型/宿主、原始 `project` 字段、记忆键、旧端读取序号 `read_order`、来源标识、文件摘要、源内行号、原 `seq`（缺失时保留为空）、事件时间与解析时间、除 `summary` 外的全部原始字段 `legacy_fields`、原文摘要与长度。
- 重复组：相同事件 ID 且完整内容相同（包括 `seq` 等全部字段）的重复出现位置；第一次出现作为规范记录，其余列入 `duplicate_locations`，不生成额外修订。
- `batch_id = "mig_" + snapshot_digest[:24]`；摘要覆盖文件身份、项目身份、全部记录字段摘要与重复组，篡改清单重复组也会使 `verify_snapshot` 失败。

### 3.4 严格校验与失败关闭

以下情况停止且不产生快照或计划：

- 来源缺失（根、注册项目、`workbench.jsonl`、项目 `events.jsonl`）、JSON 损坏、UTF-8 错误、元数据无效/宿主不匹配。
- 符号链接或非普通文件/目录、来源锁忙、锁内复核发现变化。
- 非记忆事件（`kind != memory`）不符合严格旧端形状（合法 `kind`、版本、必填字段、`tool`/`summary` 长度上限、`private`、`files`、`issues`、会话 ID 要求等），或全局事件文件（`workbench.jsonl`/`archive/workbench-*.jsonl`）为空/全空白（按 `source_corrupt` 处理，避免纯空白全局来源被当作空数据成功快照）。注册项目的 `events.jsonl` 为空或全空白视为零事件项目，不触发 `source_corrupt`；缺失、损坏 JSON/UTF-8、非普通文件仍停止。
- 同一事件 ID 内容冲突（`same_id_content_conflict`）或跨项目身份冲突（`same_id_identity_conflict`）。
- 同一文件内重复 `seq`（`sequence_ambiguous`）；`seq` 存在时必须是合法非负整数，缺失时按源内行号与旧读取顺序确定顺序。
- 项目身份不明确、别名仍存在于磁盘、别名冲突（`project_identity_ambiguous`）、两个项目声明相同显式 `scope_id` 或与全局作用域 ID 冲突、未映射项目归属（`unmapped_project_scope`）。
- 私有历史版本后面出现公开版本（`private_public_transition`）：拒绝把旧私有内容在导入后重新公开。

## 4. 迁移计划与字段映射

### 4.1 当前版本与顺序

- 按 `(scope_id, memory_key)` 分组；项目别名事件归并到宿主稳定项目 ID，原始路径保留在清单 `original_project` 与 `legacy_fields`。
- 每组按 `(事件时间瞬时值, 原始时间字符串, read_order)` 排序，等价于旧端 `ts_sort_key` 的稳定顺序；相同时间戳保持旧端实际读取顺序并保留原 `seq`，不按时间戳去重。
- 最终状态由完整身份下的最新事件决定：最新 `memory_status=active` 为有效；最新 `memory_status=superseded` 在服务中创建后再撤销，隐藏整条记忆。过期由 `expires_at` 映射为 `valid_to`，由服务在查询/快照时按时刻复核。
- 可见性收紧：组内任一历史版本为 `private`，整条服务器记忆按 `private` 导入（公开版本不会因导入变公开）；服务修订继承可见性，因此所有修订均为私有。随后发生的“私有→公开”历史直接停止。

### 4.2 旧字段到新服务字段

| 旧事件字段 | 新服务字段 | 说明 |
|---|---|---|
| `id` | `source_id` / `origin_event_id`（每个修订） | 修订请求新增可选 `source` 透传，保持每个历史事件到新修订的来源映射 |
| `summary` | `text` | 原文逐字保留 |
| `memory_key` | `key` | 同作用域唯一 |
| `category` | 记忆/修订类别 | 创建与每次修订携带该事件类别，历史接口按修订返回各自 `category`；同键历史类别变化不再丢失 |
| `memory_status` | 修订状态与终态撤销 | 历史修订 `superseded`；最新 `superseded` 触发 `revoke` 并隐藏，最新 `active` 保持有效 |
| `private` | `visibility` | 按组收紧：任一私有则私有 |
| `ts` | `event_time`/`occurred_start`、来源 `captured_at` | 原始事件时间；服务 `valid_from`/`recorded_at` 表示导入记录时间，M5a 隔离副本读取时优先使用 `occurred_start` 作为旧语义 `ts` |
| `expires_at` | `expires_at`（创建）/`valid_to`（修订） | 每次修订按自身事件值设置，缺失表示无过期 |
| `files`、`source_session`、`verified`、`confidence`、`superseded_by`、`scope` 标签、原 `project` | 修订 `legacy_metadata` 与历史扁平字段 | 创建/修订请求携带可选 `legacy_metadata`，存入 Schema v5 的 `revisions.legacy_metadata_json`；历史接口返回 `category`、`visibility` 与 `files`、`verified`、`confidence`、`source_session`、`superseded_by`、`legacy_status`、`legacy_private`、`legacy_scope_label`、`legacy_original_project`；清单与计划仍完整保留逐事件字段 |

### 4.3 事件到修订映射

计划输出 `event_revision_mapping`：每个唯一事件 ID 映射到 `(scope_id, key, revision)`；导入结果与 `batch-state.json` 的 `streams[*].event_revision_map` 记录实际 `memory_id` 与修订号。重复记录单独列出，不新增修订；重跑使用相同批次和确定性幂等键，返回重放回执且不增加修订。

## 5. 一次性导入器

- 仅通过 Memory API v1 写入，治理库始终是唯一写入点；不直接改库、不接触旧 JSONL。
- 每个操作使用由 `batch_id + 操作 + scope_id + key + event_id + 预期修订` 派生的确定性 `Idempotency-Key`，包括创建、追加修订和撤销。
- 创建/修订载荷发送每修订 `category` 与 `legacy_metadata`；历史核验同时核对类别、可见性与全部旧元数据字段。
- 每步完成立即原子保存 `batch-state.json`（批次、快照摘要、租户、操作记录、流映射、状态）。`max_operations` 可在指定操作数后中断，状态记为 `interrupted`；同快照、同工作目录重跑会从服务重放已接受操作并继续，不产生重复修订。
- 服务响应丢失时，该操作保持中断状态；重试使用同一幂等键获取重放回执并完成。若快照改变，必须换用新工作目录或重新冻结快照，批次状态不匹配直接拒绝。
- 每条流完成后读取 `history` 核对修订数、状态、来源 ID、原文、发生时间、有效截止与 `supersedes` 链，再标记流完成。
- 确定性摘要包含全部旧字段，任何内容变化都会改变 `snapshot_digest`/`batch_id`。

## 6. 对账规则与报告

`reconcile_snapshot` 强制要求 `public_client` 与 `service_db`（CLI 对应 `--public-token`、`--service-db` 必填，缺失直接返回 `invalid_request`），在一次调用中固定 `as_of`（缺省为当前 UTC 时刻）与 `time_intent`（`instant` 默认 / `date`，可选 `timezone`），在同一时刻比较：

1. 快照完整性、计划计数、重复组、全文事件 ID 映射。
2. 每条流所有者视角投影：最新状态、类别、修订、文本、来源、可见性、有效截止；撤销流必须返回 `empty/memory_revoked`。
3. 每条流全部历史修订：修订号、状态、来源 ID、原文、发生时间、`valid_to`、`supersedes`、逐修订 `category`、`visibility` 与全部旧元数据字段。
4. 公开令牌能力：私有记忆不可按 ID 寻址（404）；公开记忆可读；公开快照/有效集合不包含私有、过期、已撤销或已删除版本。
5. 必选只读治理库审计（`sqlite3 mode=ro` + `query_only`）：完整性检查、作用域类型、记忆行、全部修订字段（含每修订 `category`、`visibility` 与 `legacy_metadata_json`）、每修订唯一来源行、`projection_map` 状态、投影任务授权。私有修订不得处于可索引状态；撤销流所有投影必须 `deleted`；活动公开流只允许 `pending`/`indexed`；索引任务不得指向私有/撤销/删除或非公开修订。
6. 所有者与公开视角的有效集合以 `as_of` 与 `time_intent` 复核过期和权限（`instant` 包含 `valid_to` 当刻，`date` 取该时区日初并排除 `valid_to` 边界），返回未解释差异列表；只有差异数为 0 时 `ok=true`。

报告不包含记忆原文，只包含计数、ID、键、作用域、摘要、重复组、来源映射与差异代码；保存为 `m5b/migration-rehearsal.json` 的导入/对账证据。

### 6.1 兼容性与持久化说明

- M5b 将 Schema 从 v4 增量升级到 v5：`revisions` 新增可空 `legacy_metadata_json`，旧库迁移幂等且向后兼容；`m4/hindsight-dependency-lock.json` 保留 M4 历史 v4 记录，不表示 M5b 运行时版本。每修订 `category`、`visibility` 与旧元数据通过 API 历史接口返回，并在导入核验、对账 API 检查与治理库审计三处核对。
- 旧端“私有历史后出现公开”历史会被停止；旧端“公开历史后收紧为私有”整条按私有导入，属于隐私收紧。
- 新服务修订的 `valid_from`/`recorded_at` 是导入时刻，原始事件时间保存在 `event_time`/`occurred_start`；M5a 隔离副本已调整为读取时优先使用 `occurred_start`，避免 CLI/`why` 把导入时间误显示为旧事件时间。
- 只读回退是服务不可用时的兼容降级读取，不是完整写服务；它校验删除/撤销/私有化账本与数据库一致（账本未落库或校验失败关闭），按令牌主体与作用域授权过滤，并保留旧端权重字段与中文 bigram 匹配。

## 7. 命令行

```bash
# 冻结来源并生成只读快照
python3 -B -m migration.baton snapshot --source <legacy-home> --out <snapshot-dir>
python3 -B -m migration.baton verify-snapshot --snapshot <snapshot-dir> --restore-dir <empty-restore-dir>
python3 -B -m migration.baton check-drift --snapshot <snapshot-dir> --source <legacy-home>
python3 -B -m migration.baton plan --snapshot <snapshot-dir> --out <plan-summary.json>

# 导入、对账（令牌通过隔离配置传入，不写入仓库）
python3 -B -m migration.baton import --snapshot <snapshot-dir> --base-url http://127.0.0.1:<port> \
  --token <owner-token> --workdir <import-work>
python3 -B -m migration.baton reconcile --snapshot <snapshot-dir> --base-url http://127.0.0.1:<port> \
  --token <owner-token> --public-token <public-token> --service-db <governance.sqlite3> \
  --batch-state <import-work>/batch-state.json --as-of <ISO8601> \
  --time-intent instant|date --timezone <IANA-zone> --out <reconcile-report.json>

# 服务端可选维护写闸门（M6 与客户端 GatedMemoryClient 叠加使用）
python3 -B -m service.api.server --home <service-home> --token-file <tokens.json> \
  --write-gate <window-dir>/write-gate.json

# 维护窗口状态与受保护操作
python3 -B -m migration.baton window-create --dir <window-dir> --snapshot <snapshot-dir>
python3 -B -m migration.baton window-transition --dir <window-dir> --target reconciled
python3 -B -m migration.baton window-check-ready --dir <window-dir> --drift <drift-report.json> \
  --old-writes-stopped --backup-verified --recovery-ready \
  --clients-ready --authorization-valid
python3 -B -m migration.baton window-record-switch --dir <window-dir> --note <note>
python3 -B -m migration.baton window-open --dir <window-dir>
python3 -B -m migration.baton window-record-incident --dir <window-dir> --reason <reason>
python3 -B -m migration.baton window-record-recovery --dir <window-dir> \
  --check integrity=true --check backup_verified=true
python3 -B -m migration.baton window-failure-decision --phase after_open --kind service
python3 -B -m migration.baton window-status --dir <window-dir>
python3 -B -m migration.baton fallback --db <governance.sqlite3> --token-file <tokens.json> \
  --token <token> --mode list --limit 50
```

## 8. 演练证据

`python3 -I -B tools/m5b_acceptance.py` 产出 `m5b/migration-rehearsal.json`（14 个场景全部通过，含快照/还原、失败关闭、空 `project_events` 零事件项目、中断重跑、响应丢失重试、对账、切换前中止、来源漂移、服务端/客户端写入闸门与 CLI 读取、开放后写入/重试/修订/撤销/删除/权限、引擎降级词法回退、备份恢复与增量重放、只读回退、故障边界决策）。空 `project_events` 规则修订后 M5b 回归测试 25 项、全套 347 项通过；最近一次演练 14/14、约 2.11 秒、磁盘峰值 3,736,492 字节（约 3.563 MiB），证据 SHA-256 `107fa8bd29b6e30381d37db07f5242c76ebe888b4940171c46c125f58818e9a3`（`generated_at=2026-12-15T04:58:46.332Z`）。维护窗口步骤与证据映射见 `m5b/M5B-MAINTENANCE-WINDOW.md`。

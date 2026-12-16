# M5b 独立验收复验

**状态**：原始独立审查（2026-12-15）结论为**暂不建议验收 M5b**。现有 334 项测试、13/13 合成演练与导入边界均通过，但审查时独立合成探针确认 **5 项 P1 阻断问题**（来源损坏 fail-open、重复项目 `scope_id` 合并、维护窗口就绪/切换绕过、对账跳过必检项仍报绿、回退忽略删除/私有化权威账本），另有若干 P2 语义与覆盖差异。**后续复验更新**：审查列出的 P1/P2 已按顺序修复并通过本地复验；第二轮独立复验发现 P1-5 服务启动账本残留与 P2-1 中间目录符号链接残留，已再次修复并通过复验（见 `m5b/M5B-REACCEPTANCE-REVIEW.md` §6），现等待用户验收；首轮修复映射见 §6。原始审查未修改运行时代码，修复阶段未 commit/push。  
**复验日期**：2026-12-15  
**复验范围**：计划 §7 的 M5b 全部要求：只读来源快照、身份/顺序冲突停止、隐私收紧、逐事件字段保存、幂等导入与中断重跑、同一时刻对账、维护窗口写闸门与中止、开放后故障边界与只读兼容回退，以及文档/验收证据。  
**约束遵守**：仅使用合成数据、临时目录与隔离服务；未读取或写入 `~/.agent-baton`、真实记忆、凭据、生产 BATON 或日志；未修改 `m0/`、`eval/`、`m5a/baton-dev-copy` 的运行时代码；探针脚本仅位于 `/tmp`；未修改 M5b 运行时代码。

## 1. 复验结论

> [!warning]
> **结论：暂不建议验收 M5b。** 现有验收覆盖的主路径通过，但以下 5 个 P1 都在“失败应关闭”或“权威记录必须一致”的边界上 fail-open。尤其是来源文件为空/损坏时快照仍成功，之后对账只比较同一份有缺陷的快照，无法发现记忆丢失；窗口通用 `window-transition` 可绕过就绪与 `open_writes` 闸门；删除/私有化账本已落盘但 DB 尚未提交时，只读回退仍会返回该记忆。

### 1.1 基线核对（均通过，但不能覆盖下列探针）

| 检查项 | 结果 | 证据 |
|---|---|---|
| 全套单元/集成测试 | 334 tests OK | `python3 -B -m unittest discover -s tests -q` |
| M5b 合成演练 | 13/13 场景 `ok=true`，约 1.94 秒 | `m5b/migration-rehearsal.json`、`tools/m5b_acceptance.py` |
| 导入边界 | `ok=true`，49 文件 0 违规 | `tools/check_import_boundary.py --json` |
| M5b 现有 12 项测试 | 覆盖快照/恢复/重复记录/篡改/漂移/锁忙/中断重跑/丢失响应/对账篡改/窗口中止/回退过滤 | `tests/test_m5b_migration.py` |
| 文档与证据 | 快照、导入/对账清单、维护窗口与故障边界文档齐全 | `m5b/M5B-IMPORT-RECONCILIATION.md`、`m5b/M5B-MAINTENANCE-WINDOW.md` |

### 1.2 已核对通过的主路径

- 只读快照按旧读取顺序排列归档、live workbench 与注册项目，非记忆事件保留在快照但不进入计划；原始项目路径与稳定 `scope_id` 显式记录，缺失未挂载项目、别名冲突、同 ID 内容冲突、重复 `seq`、私有→公开历史等主路径失败关闭。
- 相同时间戳按 `(epoch, raw_ts, read_order)` 排序；相同事件 ID 且内容相同的重复记录单列，不按时间戳去重。
- 计划对同一流保留逐事件旧字段与顺序；任何私有历史使整条流按私有导入；逐事件 `source` 通过可选 API 字段映射到服务修订来源。
- 导入使用确定性幂等键和批次状态，合成演练的中断继续、整批重跑和响应丢失重试未新增修订。
- 同一 `as_of` 的 API 对账能发现文本、来源、历史修订、公开/私有视图与记忆行篡改（但见 P1-4 的缺省跳过路径）。
- `GatedMemoryClient` 包装的五类写操作在窗口未开放时拒绝写入；窗口中止写入恢复动作；故障边界决策表可输出回退/暂停/恢复方向。
- 只读回退默认过滤私有、撤销、删除、未生效与已过期记忆，拒绝写入且不读旧 JSONL（边界与账本问题见 P1-5、P2-2）。

## 2. P1 阻断发现

### 2.1 P1-1 来源事件文件为空/空白或非记忆记录损坏时快照仍成功（fail-open）

**位置**：`migration/baton/source.py:455-527`（`_parse_file` 跳过空白行、仅对 `kind == "memory"` 调用 `_validate_memory_event`，不要求事件文件至少有一条记录，也不校验非记忆记录）；对照旧严格读取 `m5a/baton-dev-copy/lib/baton_core.py:617-645` 的 `read_jsonl(strict=True)` 对空文件抛出 `empty memory source`，以及 `:4331-4369` 对全部事件执行 `validate_event`。

**观察**：以下合成变体均被 `create_source_snapshot` **接受**并正常生成快照/批次，而不是返回 `source_corrupt`/`source_missing`：

```text
empty_workbench        ACCEPTED  counts: events_total=4  memory_events=3  projects=2
blank_workbench        ACCEPTED  counts: events_total=4  memory_events=3  projects=2
empty_archive          ACCEPTED  counts: events_total=13 memory_events=11 projects=2
empty_project_events   ACCEPTED  counts: events_total=13 memory_events=12 projects=2
```

同时 `_parse_file` 对 `kind != "memory"` 的记录只检查 JSON 对象与 `seq` 类型，不执行旧端严格 `validate_event`（测试夹具中的非记忆事件缺少 `tool` 字段也被接受）。如果一行记忆事件因损坏丢失 `kind` 或把值写成其它字符串，会被当作非记忆事件静默跳过。

**影响**：直接违反计划 §7“来源缺失、损坏时中止”和“不得把来源缺损当作空历史”。更严重的是，被截断或清空的历史文件会被冻结为合法快照，后续导入与对账都基于同一份有缺陷的快照，差异归零无法暴露缺失记忆；对账通过后再切换将造成静默记忆丢失。非记忆记录损坏或 `kind` 被破坏时同样静默丢失事件。

**最小修复方向**：
1. 对每个已发现的事件流文件（全局归档、live workbench、存在 `.agent-baton` 的项目 `events.jsonl`）保持与旧严格读取一致的非空要求；空白/仅元数据文件视为 `source_corrupt`。
2. 对全部事件记录（含非记忆）执行与旧端严格模式一致的 `validate_event` 语义，至少校验必要结构、`kind`、`tool`、`ts`、`id`、`summary` 与 `seq`；无法判定为合法非记忆事件时失败关闭，不能静默跳过。
3. 增加空的/仅空白的 workbench、归档、项目事件文件，以及缺 `kind`、拼错 `kind`、损坏非记忆记录的失败用例，断言快照、计划、导入均不产生批次。

### 2.2 P1-2 两个项目声明同一显式 `scope_id` 被接受，计划把跨项目事件合并为一个作用域

**位置**：`migration/baton/source.py:280-325`（逐项目读取 `memory-scopes.json` 的 `scope_id` 并写入 `projects`，未检查项目之间 `scope_id` 唯一性，也未检查其与当前全局 `scope_id` 冲突）；`migration/baton/plan.py:54,80-87`（按 `(scope_id, key)` 分组，`scope_meta[record["scope_id"]]` 后写覆盖前者）。

**观察**：合成源中两个不同注册项目均声明 `"scope_id": "proj_0123456789abcdef01234567"`。`create_source_snapshot` 返回成功：

```text
DUP_SCOPE_ACCEPTED ['proj_0123456789abcdef01234567', 'proj_0123456789abcdef01234567'] 13
```

`manifest.projects` 中出现两个不同宿主项目对应同一 `scope_id`；构建计划时两者的事件按 `(scope_id, key)` 落入同一流，`scope_meta` 只保留后一个项目的类型与宿主信息。

**影响**：违反计划 §7“项目身份必须明确、不得合并跨项目作用域/不得增加跨项目权限”。两个项目的记忆可能按同一键串成修订历史、互相覆盖当前版本，或使一个项目的私有/公开与类别元数据被另一个项目覆盖；`same_id_identity_conflict` 也无法识别，因为检查看到的是相同 `scope_id`。

**最小修复方向**：
1. 在 `_discover` 收集项目后检查所有项目 `scope_id` 唯一；重复时返回 `project_identity_ambiguous` 并列出冲突项目。
2. 同时拒绝项目显式 `scope_id` 与 `global_scope_id` 相同的情况，或在快照入口约束 `global_scope_id` 不落入 `proj_` 稳定项目 ID 空间。
3. 增加重复显式 `scope_id`、派生 `scope_id` 与显式冲突、项目与全局冲突的失败用例。

### 2.3 P1-3 维护窗口就绪检查与通用状态转换可绕过就绪/开放闸门，事件恢复后还能重新打开旧写闸门

**位置**：`migration/baton/window.py:150`（`if record["state"] not in ("imported", "reconciled")` 允许导入完成但尚未对账时写入 `switch_readiness`）；`window.py:94-131`（`transition` 允许任意 `ALLOWED_NEXT` 转换，目标为 `open` 时直接设置 `writes_open=True`）；`window.py:199-208`（`record_switch` 只检查就绪证据存在与状态为 `reconciled`）；`window.py:231-268`（`open_writes` 才写 `write-gate.json`）；`migration/baton/cli.py:185-190`（`window-transition --target` 暴露通用 `transition`，包括 `switched`/`open`）。

**观察**（合成窗口探针）：

```text
IMPORTED_READY_OK True []                 # 状态仍为 imported，check_switch_ready 成功
SWITCHED_NO_READINESS switched readiness=False writes_open=False
                                         # reconciled -> switch without readiness succeeds
OPEN_NO_GATE open True writes_are_open=False gate_exists=False
                                         # switched -> open succeeds without open_writes
OPEN_WRITES_AGAIN_FAIL open_not_ready    # 状态已是 open，无法再补建写闸门
```

另外，正常 `open_writes` 写入 `write-gate.json` 后，若记录 `post_open_incident` 再经 `recovered` 通过通用 `window-transition --target open`，`transition` 会再次设置 `state=open`、`writes_open=True`，而原有 `write-gate.json` 仍为 `writes_open=true`，`writes_are_open` 会在没有恢复核验的情况下重新返回真；`open_writes` 本身又要求状态必须为 `switched`，无法用于事故后的重新开放。

**影响**：违反计划 §7 维护窗口“缺失任一就绪/对账/漂移检查时切换被阻止”“开放前写闸门关闭”“开放后核验后再开放”。可从导入状态提前记录就绪，再经通用转换跳过对账/就绪进入 `switched`/`open`；状态与闸门文件可能不一致（服务状态称 open 但 `writes_are_open` 为假，或事故后无核验重新放行写入）。

**最小修复方向**：
1. `check_switch_ready` 仅允许 `reconciled` 状态；`record_switch` 必须重新校验当前状态、就绪证据为真且无 blocker，而不是只看证据键存在。
2. CLI 与库接口不得允许通用 `transition` 直接进入 `switched`/`open`/恢复后的 `open`；这些受保护转换只能经 `record_switch`、`open_writes` 或专门的“事故恢复后重新开放”核验入口，并且必须与 `write-gate.json` 原子一致。
3. 事故状态必须使写闸门关闭；`post_open_incident`/`recovered` 后的重新开放要求恢复核验证据（或在未核验前只能保持关闭）。
4. 增加 `imported` 提前就绪、跳过 `record_switch` 直接 transition、跳过 `open_writes` 直接 open、事故后直接 reopen 的失败用例。

### 2.4 P1-4 对账可省略公开令牌与治理库审计并仍返回 `ok=true`

**位置**：`migration/baton/reconcile.py:423-428`（`public_client` 与 `service_db` 均为可选参数）；`:442-443,493-501`（未提供时跳过公开视图比较与数据库审计，仅返回 `db_audit={"checked": false}`）；`:504` 起（`ok: not differences` 不要求两项已检查）；`migration/baton/cli.py:168-177`（CLI 同样把 `--public-token`、`--service-db` 设为可选）。

**观察**（合成探针）：

```text
RECONCILE_NO_PUBLIC_DB True {'checked': False} 0
RECONCILE_NO_DB_AFTER_CORRUPTION True 0 {'checked': False}
```

第一行只传 owner 客户端和批次状态，不传公开令牌、数据库，返回 `ok=true`、差异 0；第二行在隔离治理库中把 `projection_map` 状态篡改为 `failed` 后仍以相同缺省方式对账，依旧 `ok=true`、差异 0。现有演练只覆盖显式传入公开令牌与数据库的路径。

**影响**：计划 §7 对账要求逐来源核对公开授权、来源映射、投影/清理状态；但 M5b 的“通过”报告在跳过公开视图、访问控制、SQLite 行/来源/投影任务审计时仍给出 `ok=true`。若 M6 操作者遗漏命令行可选参数或调用方只传 owner，`difference_count=0` 会产生虚假的切换就绪依据，无法发现私有泄漏、投影残留或来源映射缺失。

**最小修复方向**：
1. 完整对账必须要求公开客户端与治理库路径；缺失时要么直接报错，要么返回 `ok=false` 且带有 `incomplete_checks`，不得进入可切换的绿色报告。
2. CLI 在正常维护窗口模式把两项设为必填；如需诊断性部分对账，输出明确标记“不完整、不可用于切换”。
3. 增加缺省参数、只读库篡改投影状态、私有版本公开可见等场景，断言对账失败或明确不完整，窗口就绪检查拒绝使用该报告。

### 2.5 P1-5 只读回退不校验删除/私有化/撤销权威账本，账本已落盘而数据库未提交时仍返回敏感内容

**位置**：`migration/baton/fallback.py:44-100`（直接查询 `governance.sqlite3` 的 `memories`/`revisions`，不读取或校验 `deletion-ledger.jsonl` 及其 `.head`，也不检查账本序号与数据库审计/删除表的对应关系）；`service/domain/governance.py:385-450`（撤销、删除、私有化先将意图 fsync 到独立账本，再修改治理库）；`service/storage/ledger.py:1-13`（账本被定义为删除/私有化意图的权威记录，恢复时必须先校验重放）。

**观察**（合成探针：创建公开记忆后，模拟服务在账本 fsync 成功、数据库事务尚未提交时崩溃，然后重启服务并调用只读回退）：

```text
created mem_f3253d970c0142c6a0c44a4453100e3d 201
public_fallback_keys_after_pending_privatize ['k_secret']
public_fallback_texts_after_pending_privatize ['synthetic secret value']
```

账本中已有 `action=privatize`、`revision=2` 的完整哈希链记录，但 `fallback_query` 仍把该记忆作为公开项返回完整原文。删除/撤销在同一崩溃窗口下同理（数据库仍标记 active/未删除，账本已记录删除/撤销）。此外当前服务重启入口 `Governance.startup()` 只校验账本完整性，未在启动时自动重放待处理意图，因此回退程序也没有可依赖的“数据库已反映账本”的保证。

**影响**：直接违反 V3.2 “删除/撤销/私有化先写权威账本”和 M5b 故障边界“服务异常时只读回退仍遵守私有化/删除/撤销”。服务在隐私操作中途崩溃后，回退程序会把已请求私有化或删除的内容重新暴露给公开读取，属于隐私回退（resurrection）问题；仅靠数据库 `deleted_at/visibility` 无法覆盖账本领先于数据库的合法崩溃窗口。

**最小修复方向**：
1. 回退查询必须接收并校验删除账本（路径与 `.head`），至少验证账本哈希链与 `.head`，并确认账本中每条 delete/revoke/privatize 意图是否已被治理库的对应状态完全反映；存在未反映意图时失败关闭（拒绝回退查询），而不是用旧数据库行继续服务。
2. 或在打开服务/回退前提供严格只读投影核对，明确账本最大序号与数据库持久化审计/删除表的对应范围；不能确认一致时拒绝服务。
3. 增加“账本追加后数据库未提交”的 delete/revoke/privatize 三类崩溃探针，断言回退公开读取不可见或拒绝查询，绝不返回原文。
4. 同时复核服务启动是否需要在正常重启路径重放账本意图，确保回退依赖的不变量成立。

## 3. P2 发现

### 3.1 P2-1 `verify_snapshot(..., restore_dir=...)` 还原结果缺少 `manifest.json`，不能作为可验证/可导入快照使用

**位置**：`migration/baton/source.py:789-875`（只还原 `manifest["files"]` 中的快照文件，不复制 `manifest.json`；也不校验快照文件本身非符号链接；还原过程逐文件写入，后续失败会留下部分目录）。

**观察**：

```text
RESTORE_REPORT True manifest_exists=False
files = ['files/global/archive/workbench-20260101.jsonl', 'files/global/workbench.jsonl',
         'files/projects/0000/events.jsonl', 'files/projects/0000/memory-scopes.json',
         'files/registry/projects.json']
RESTORE_PLAN_FAIL snapshot_missing
```

`verify_snapshot` 声称还原成功，但还原目录没有 `manifest.json`，随后无法 `verify_snapshot`/`build_plan`。若中途某个文件摘要错误，目录会残留已写入的部分文件且再次还原因非空被拒绝。

**最小修复方向**：将清单与来源文件一起原子还原到临时目录，全部校验成功后整体替换目标；明确还原目标可作为独立只读快照验证/构建计划；校验快照文件为非符号链接且位于快照目录内。

### 3.2 P2-2 对账与回退的 `valid_to` 边界语义和服务检索不一致

**位置**：`migration/baton/reconcile.py:358-368`（`_expected_effective` 用 `parsed <= as_of` 排除边界）；`migration/baton/fallback.py:97-99`（`valid_to <= as_of_dt` 视为不可见）；对照服务即时检索 `service/retrieval/lexical.py::_revision_time_visible`（`instant` 语义在 `as_of <= valid_to` 时包含边界，`date` 模式才排除边界）。

**观察**（合成探针，`valid_to = 2099-01-01T00:00:00Z`）：

```text
RECONCILE_EXPIRY_BOUNDARY False 2
  unexpected_visible_item owner  mem_46fe4b...
  unexpected_visible_item public mem_46fe4b...
FALLBACK_ASOF 2098-12-31T23:59:59Z True  ['k_eq', 'k_future', 'k_proj', 'k_pub']
FALLBACK_ASOF 2099-01-01T00:00:00Z False ['k_eq', 'k_proj', 'k_pub']
FALLBACK_ASOF 2099-01-01T00:00:01Z False ['k_eq', 'k_proj', 'k_pub']
```

在恰好等于 `valid_to` 的核对时刻，服务即时检索仍返回该项，但对账预期集合排除它并报告差异；回退也在该边界隐藏它。另回退未应用服务检索的 `recorded_at <= as_of` 约束，也没有类别过滤与旧端中文 bigram 查询兼容。

**最小修复方向**：统一即时（instant）与日期（date）模式边界规则，对账/回退按服务同一模式使用相同包含关系；为 exact `valid_from`、`valid_to`、`recorded_at` 边界增加对账与回退测试；回退补充 `recorded_at` 与类别等兼容过滤。

### 3.3 P2-3 旧事件元数据只保存在快照/计划，未进入治理库修订历史

**位置**：`migration/baton/reconcile.py:558-567`（报告自行声明服务 API v1 限制：修订历史不返回每修订 `category`/`visibility`/`files`/`verified`/`confidence`/`source_session`/`superseded_by`，同键类别变化使用最新类别）；`contracts/schemas.py` 的历史修订结构与 `service/domain/governance.py` 修订写入；`migration/baton/importer.py` 只通过 API 可接受字段导入。

**观察**：`files`、`source_session`、`verified`、`confidence`、`superseded_by`、逐事件旧 `category`/隐私状态与旧状态映射关系保留在冻结快照和迁移计划中，但治理库的新修订与 API 历史不保存这些旧字段；`importer` 也无法把这些字段写入服务。对账只能按 `source` 来源映射和文本/时间/有效截止核对，无法核对上述旧字段在切换后的可读性。

**影响**：计划 §7.1 明确要求迁移保留这些字段；M5b 通过“保存在快照清单”满足了迁移过程不丢原始证据，但正式切换后客户端通过 Memory Service 读取将丢失旧元数据。M5a 已把 API v1 字段限制记录为已知差异，但这不是 M5b 单方面能默认忽略的事项；M6 前需要用户明确接受该长期兼容限制，或扩展服务契约/历史返回结构。

**最小修复方向**：在 M6 前明确决策：要么扩展修订/历史契约保存并返回这些字段并让对账核对；要么把“仅快照保留、服务长期不返回”的差异写入验收决策并获得用户确认。

### 3.4 P2-4 只读回退没有令牌/主体授权边界，私有开关仅是本机 CLI 参数

**位置**：`migration/baton/fallback.py:44-56,92-95`（`fallback_query` 接收 `tenant_id`、可选 `scope_ids`、布尔 `include_private`，没有调用者身份、令牌或作用域授权校验；`scope_ids=None` 时返回该租户所有公开作用域）；`fallback.py:160-181`（CLI `--include-private` 无认证）。

**观察**：任何能执行回退命令的调用方都可以传 `--include-private` 读取全部私有记忆，或省略 `--scope` 读取所有项目公开记忆；没有服务侧已存在的令牌作用域约束。虽然回退按设计是本机只读程序且数据库文件本身可被本机读取，但把它作为“兼容程序”交付给客户端/Hooks 时，授权边界不应只靠调用方自觉。

**最小修复方向**：明确回退的部署信任边界；如对客户端暴露，必须要求并校验服务令牌/主体与作用域授权（或限制为本机受控运维通道并在文档中写清），默认隐藏私有与未授权项目范围，并增加越权探针。

### 3.5 P2-5 写闸门只是客户端包装，服务端 owner 令牌在窗口暂停期间仍可写

**位置**：`migration/baton/window.py:270+`（`GatedMemoryClient` 仅拦截名称固定的五个写方法）；`service/api/` 没有维护窗口模式或全局写阻断；`m5b/M5B-MAINTENANCE-WINDOW.md` 已知限制第 5 条也承认这一点。

**观察**：同一隔离服务在使用 owner 令牌时，绕过 `GatedMemoryClient` 直接发起 HTTP 写入（或调用未包装的新写方法）不会被窗口状态阻止；导入器本身在暂停期间也使用 owner 令牌。现有演练只验证包装客户端拒绝写入，不验证原始 HTTP 写被拒。

**影响**：正式 M6 切换时若仅依赖本模块的客户端闸门，不能保证“旧写入口已停用、新端开放前不接受业务写”。文档已要求由部署层在 M6 保证，但验收前需要明确该防护不是在 M5b 代码中强制。

**最小修复方向**：M6 部署清单强制写清网络/进程隔离与令牌范围（例如导入阶段只允许导入器进程访问服务、业务客户端网络不可达或使用无写权限凭据），并加入演练验证原始 HTTP 写被部署层拒绝；或由服务端提供维护模式写阻断与强制测试。

## 4. P3 / 已记录限制与待确认项

- **快照锁文件不存在时的并发写入**：`migration/baton/source.py:63-75` 对不存在的 `.lock` 直接跳过，`:731-741` 的二次校验只重读已发现文件，不重新发现归档目录中新增文件；若旧端写入者尚未创建锁文件或同时轮转出新归档文件，快照可能缺少新文件。建议锁定文件不存在时按并发风险处理或快照前后各发现一次并比较文件集合。
- **服务 API 文档未同步可选 `source` 字段**：`contracts/schemas.py` 已允许 `REVISION_REQUEST.source`，但 `contracts/api_v1.md` 未描述该扩展；属文档一致性问题。
- **写闸门崩溃一致性**：`open_writes` 先保存 `open` 状态再写 `write-gate.json`；两步之间崩溃会留下状态 open、闸门缺失且 `open_writes` 因状态不再 switched 无法重试的状态。建议原子化或提供可验证修复步骤。
- **回退兼容性降级边界**：回退查询是简单空白分词/子串命中，未复现旧端中文 bigram 与排序语义；文档需明确其为只读兼容降级而非完全等价检索。

## 5. 验收建议

1. **先修复 P1-1 至 P1-5 并补充对应合成探针/回归测试**，再重新运行全套测试、13 场景演练与导入边界。
2. 复验建议新增至少以下测试场景：
   - 空/空白来源文件、损坏非记忆记录、缺/错 `kind` 记录失败关闭；
   - 重复显式 `scope_id` 冲突；
   - `imported` 提前就绪、通用 `window-transition` 绕过 `record_switch`/`open_writes`、事故后无核验重开；
   - 对账省略 `--public-token`/`--service-db`、投影状态被篡改；
   - 删除/撤销/私有化账本 fsync 后数据库未提交时的只读回退；
   - `valid_to` 恰好边界对账与回退。
3. 明确确认 P2-3（旧元数据长期只保留在快照/计划，不进入服务历史）是接受为已知兼容限制，还是需要扩展 Memory Service 历史契约。
4. 修复完成前**不建议验收 M5b**，也不进入 M6 真实迁移窗口。


## 6. P1/P2 修复与复验记录

> 说明：本节记录原独立审查之后的修复结果，不覆盖 §1–§5 的原始发现；修复阶段仍只使用合成数据、临时目录与 loopback 服务，未读取真实 BATON 记忆、凭据或生产状态，未 commit/push。

### 6.1 修复映射

| 发现 | 修复内容 | 回归证据 |
|---|---|---|
| P1-1 来源损坏 fail-open | `migration/baton/source.py` 对非记忆事件执行严格旧端形状校验；全局/项目事件文件为空或全空白按 `source_corrupt` 失败关闭 | `SourceSnapshotTests.test_empty_blank_sources_and_invalid_non_memory_rejected`；演练 `fail_closed_sources` |
| P1-2 重复项目 `scope_id` 合并 | 发现阶段记录 `scope_id` 归属，拒绝重复显式 `scope_id` 及与全局作用域 ID 冲突 | `SourceSnapshotTests.test_duplicate_explicit_scope_id_rejected` |
| P1-3 维护窗口绕过 | `window.py` 将 `switched`/`open`/`post_open_incident`/`recovered` 设为受保护转换；`check_switch_ready` 要求 `reconciled`；`record_switch` 校验就绪证据；新增 `record_incident` 关闭闸门、`record_recovery` 校验全部检查项且保持关闭；`open_writes` 校验证据并支持崩溃后补写闸门 | `WindowAndFallbackTests.test_window_protected_transitions_and_incident_recovery`；演练 `pre_switch_abort`、`switch_gated_reads` |
| P1-4 对账跳过必检项 | `reconcile.py` 强制 `public_client` 与 `service_db`；CLI 将 `--public-token`、`--service-db` 设为必填；始终执行公开视角与只读治理库审计 | `ImportReconcileTests.test_reconcile_requires_public_client_and_service_db`、`test_reconcile_detects_introduced_difference` |
| P1-5 回退忽略权威账本 | `fallback.py` 校验账本哈希链与 `.head`，逐条确认删除/撤销/私有化已在数据库反映；未落库或账本损坏/缺失即 `FallbackUnavailable` 失败关闭 | `WindowAndFallbackTests.test_fallback_ledger_auth_and_time_boundaries`（delete/revoke/privatize 未落库与缺失 `.head` 探针） |
| P2-1 快照还原不完整 | `verify_snapshot` 拒绝符号链接/非普通文件，先完整还原清单与来源文件到临时目录核对摘要，再原子替换目标 | `SourceSnapshotTests.test_restore_is_complete_verifiable_and_rejects_symlinks` |
| P2-2 时间边界与回退语义 | 对账与回退统一 `instant`/`date` 的 `valid_to` 包含关系；回退支持 `time_intent`/`timezone`/`as_of`/`recorded_at` 与 `category` 过滤，保留旧权重字段与中文 bigram 匹配；对账报告记录 `time_intent` | `ImportReconcileTests.test_legacy_metadata_history_and_time_boundaries`、`WindowAndFallbackTests.test_fallback_ledger_auth_and_time_boundaries` |
| P2-3 旧元数据未进入历史 | Schema v5 增加 `revisions.legacy_metadata_json`；契约支持 `legacy_metadata` 与逐修订 `category`；创建/修订保存，历史返回 `category`、`visibility` 与全部旧字段；导入、对账 API/DB 审计均核对 | `ImportReconcileTests.test_legacy_metadata_history_and_time_boundaries`；全套契约与迁移测试 |
| P2-4 回退缺少授权边界 | `fallback.py` 要求令牌文件与令牌（或已认证 `Viewer`），按租户/作用域/私有权限过滤，拒绝未授权作用域请求，移除 CLI `--include-private` 开关 | `WindowAndFallbackTests.test_fallback_ledger_auth_and_time_boundaries` |
| P2-5 写闸门仅在客户端 | `MemoryAPI`/`build_server`/服务 CLI 新增可选 `write_gate_path`/`--write-gate`；闸门关闭时拦截公开 `POST`/`DELETE` 返回 `403 forbidden`，仅放行 `can_import=true` 且 `Idempotency-Key` 以 `mig_` 开头的导入器写入；缺失/不可读闸门 fail-closed | `ImportReconcileTests.test_server_write_gate_blocks_raw_http_and_allows_importer`；演练 `switch_gated_reads` 增加原始 HTTP 写阻断检查 |

### 6.2 复验结果（2026-12-15）

- `python3 -B -m unittest tests.test_m5b_migration -q`：20 项通过。
- `python3 -B -m unittest discover -s tests -q`：342 项通过。
- `python3 -I -B tools/m5b_acceptance.py --out m5b/migration-rehearsal.json`：13/13 场景 `ok=true`；约 1.93 秒、磁盘峰值 3,654,139 字节（约 3.49 MiB）。
- `python3 -I -B tools/check_import_boundary.py --json`：`ok=true`，49 文件 0 违规。
- `python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json`：Schema v5 增量迁移后 8/8 通过。
- 文档已同步：`contracts/api_v1.md`、`m5b/M5B-IMPORT-RECONCILIATION.md`、`m5b/M5B-MAINTENANCE-WINDOW.md`、`m5b/M5B-ACCEPTANCE-REVIEW.md`、`README.md`。

### 6.3 仍保留的 P3/前置项

- 旧端尚未创建 `.lock` 时归档目录新增文件可能漏进快照的并发窗口仍未在代码中消除；M6 正式窗口须在确认旧写入方全部停止后再执行快照与漂移核对。
- `m4/hindsight-dependency-lock.json` 保留已验收 M4 的历史 `schema_version_governance_db=4`；M5b 运行时为增量 Schema v5。
- 服务端写闸门是可选的内建防线，M6 仍须叠加网络/进程隔离与最小化令牌权限；真实数据迁移仍未执行，须单独授权。

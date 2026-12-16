# M5a 隔离 BATON 副本接入独立复验

**状态**：首轮独立复验发现的 **2 项 P1、1 项 P2** 与第二轮发现的 **P1-3** 均已修复；第三轮独立复验未发现新增阻断项，322 项测试、8/8 合成验收与导入边界全部通过，**建议验收**；用户已于 2026-12-15 验收（第 11 节）。未 commit/push。  
**复验日期**：2026-12-15  
**复验范围**：计划第 6 节全部入口（Store/MemoryPort、CLI/MCP、`baton://memories`、启动上下文/Hooks、Fleet 简报、日报/索引/统一事件导出、迁移别名）及服务离线行为、证据与文档。  
**约束遵守**：复验仅使用合成数据、临时目录、临时 `AGENT_BATON_HOME` 与 loopback 服务；未读取或写入生产 BATON、`~/.agent-baton`、真实记忆/凭据/日志；未修改 `eval/v4`、`eval/shared`；未修改 `agent-baton` 工作树；复验探针全部在临时目录运行；未改动 M5a 运行时代码。

## 1. 复验结论

> [!warning]
> **第二轮复验结论**：首轮 P1/P2 修复经复核已生效，322 项测试、8/8 合成验收与导入边界仍通过；但发现残留 P1-3：`render_overview()` 仍直接输出 `workbench.jsonl` 中的旧 `kind=memory` 事件，`baton overview` 写出的 `views/overview.md` 与 MCP `baton://status` 在任意令牌下都能读到未受服务授权/撤销约束的旧记忆摘要，且不展示服务记忆。详见第 9 节。

- 通过项：`Python3 -B -m unittest discover -s tests -q` → **322 tests OK**；`tools/m5a_acceptance.py` → **8/8 场景通过**；`tools/check_import_boundary.py --json` → `ok=true`，39 文件 0 违规；M5a 副本无运行态与真实路径。
- 复验发现见第 3–5 节；P1 复现均在临时目录、仅合成数据下成立。

## 2. 复验通过/已核对项

| 检查项 | 结果 | 证据 |
|---|---|---|
| 全套回归 | 322 tests OK | `python3 -B -m unittest discover -s tests -q` |
| M5a 合成验收 | 8/8 场景通过 | `m5a/baton-integration.json`、复跑 `/tmp` 输出 |
| 导入边界 | 39 文件 0 违规 | `tools/check_import_boundary.py --json` |
| 服务-only 与失败显式 | 默认 service，显式 legacy 拒绝；死端口下 recall/remember/MCP 报错且不写旧 JSONL | 场景 `memory_port_contracts`、`failure_no_writeback_and_isolation`；复验复核 |
| CLI/MCP 基本类型与零漂移 | 普通 recall 列表、增强 `memories/retrieval`、why 对象；CLI 参数与 MCP `tools/list` 与 M0 参考副本一致 | 场景 `cli_contracts_and_snapshots` |
| `baton://memories` 授权与分页 | 默认隐藏 private；`include_private` 不越权；page_size=1 完整；global-only 不泄露项目 | 场景 `mcp_tools_and_resource` |
| 启动上下文/Hooks | 200ms 超时、最多 8 条、长度限制、历史非指令声明、超时/缺失/无命中区分、无自动写回 | 场景 `startup_context_and_hook` |
| Fleet 简报 | 最多 5 条、非 Git 仅全局、lookup 不读、失败仅跳过记忆段、记忆读取限定于 brief | 场景 `fleet_brief` |
| 自动日报脚本 | strict 读取；服务不可用/缺源不覆盖状态与页面；快照 source_id 去重；模型回写关闭 | 场景 `daily_review_index_export`、`scripts/baton_daily_review.py` |
| 迁移身份 | 稳定 `scope_id`、搬迁保留、非法/含糊映射拒绝、无额外跨项目权限 | 场景 `migration_scope_identity` |
| `why` 历史隔离 | 旧公开修订仅在 why 链中出现，不进入搜索/上下文；历史查询走服务 history 端点并受 scope/private 约束 | 场景 `memory_port_contracts`；代码核对 `governance.history` |

## 3. P1 发现

### 3.1 P1-1 CLI `baton review` 在本地业务来源缺失/损坏时静默丢失业务事件并覆盖既有日报

**位置**：`m5a/baton-dev-copy/lib/baton_core.py:4784`（`review_memory`）、`:4792`（`render_daily_review(day, zone)` 未传 `strict=True`）、`:4497/4562-4564`（`_business_events_service(strict=False)` 捕获来源错误后返回 `[]`）。

**观察**：自动日报脚本 `scripts/baton_daily_review.py` 以 `strict=True` 调用，因此服务不可用/缺源会失败且不写页；但用户手动执行 `baton review` 走 `Store.review_memory()`，`render_daily_review` 与 `render_memory_index` 仍使用默认 `strict=False`。本地项目 `events.jsonl` 损坏或缺失时，`_business_events_service` 吞掉错误返回空业务事件列表，记忆分区仍由服务快照生成，随后正常写入并覆盖既有日报页面，退出码为 0。

**复现**（合成临时项目 + loopback 服务）：

```text
1) 创建服务记忆 REVIEW SERVICE MEMORY；
2) 记录业务事件 REVIEW BUSINESS EVENT（当天）；
3) 执行 baton review --vault <tmp> --date <today> --timezone Asia/Shanghai
   => 日报含业务事件与记忆；
4) 向项目 .agent-baton/events.jsonl 追加一行损坏 JSON（或移走 events.jsonl）；
5) 再次执行同一 baton review 命令
   => rc=0；既有日报被覆盖；REVIEW BUSINESS EVENT 消失；
      记忆分区仍渲染 REVIEW SERVICE MEMORY；页面称“当天没有可公开整理的 BATON 业务事件”。
```

**影响**：直接违反计划第 6 节“缺任一必需来源时不覆盖既有日报，不推进游标”。自动脚本已 fail-closed，但同一产物的手动 CLI 入口 fail-open，来源损坏/缺失时静默生成不含业务事件的日报并覆盖已有审计页。当前 8 场景验收仅覆盖 `baton_daily_review.py` 与直接 `render_daily_review(..., strict=True)`，未覆盖 `baton review` CLI。

**最小修复方向**：
1. `review_memory` 对所有日报/索引渲染传递 `strict=True`（或将该服务模式路径的默认改为严格），在写入任何页面前完成来源校验。
2. 保持错误显式非零退出，不覆盖既有日报/索引。
3. 增加合成验收：损坏 `events.jsonl`、缺少 live workbench、来源不可读时，`baton review` 失败且已有日报字节不变。

### 3.2 P1-2 `timeline` / `export` / `log` 仍直接读取本地旧 JSONL 记忆事件，绕过服务作用域与历史授权，且不显示服务记忆

**位置**：`m5a/baton-dev-copy/lib/baton_core.py:4310`（`all_events` 仍读 `archive/workbench` 与各项目 `events.jsonl`）、`:5309`（`timeline` 直接读本地 JSONL/索引）、`:5351`（`export_events` 调 `all_events`）；`m5a/baton-dev-copy/bin/baton:1663` 的 `log` 直接读本地事件文件。计划第 6 节相关行区间包含 `timeline/export_events`，并明确“why、时间线和历史导出需要单独的历史授权”。

**观察**：M5a 只把 `why` 接到服务历史端点；`timeline`、`export`（CLI 历史导出）与 `log` 未接服务，也不检查当前服务身份/项目作用域。写入服务的新记忆不会出现在这些输出中，而历史项目 JSONL 中残留的旧记忆事件（包括旧公开版本）仍原样输出。全局只读 token 执行 `timeline --project <project>` 也能读到项目旧记忆事件，因为没有向服务请求授权。

**复现**（合成临时项目 + loopback 服务）：

```text
1) 通过服务 remember 写入 TIMELINE SERVICE MEMORY（项目作用域）；
2) 向项目 .agent-baton/events.jsonl 追加一条 kind=memory 的旧本地事件 OLD LOCAL SECRETISH；
3) 使用 owner token 执行：
   baton timeline --project <project> --json   => 含 OLD LOCAL SECRETISH，不含 TIMELINE SERVICE MEMORY
   baton export --json                         => 含 OLD LOCAL SECRETISH，不含 TIMELINE SERVICE MEMORY
   baton log <project> --json                  => 含 OLD LOCAL SECRETISH，不含 TIMELINE SERVICE MEMORY
4) 使用仅有 global scope 的 token 执行：
   baton timeline --project <project> --json   => rc=0，仍输出项目旧记忆 OLD LOCAL SECRETISH
```

**影响**：违反“时间线和历史导出需要单独的历史授权”及“旧缓存/旧历史不得绕过当前权限”。受限身份可通过本地历史路径读取未获授权的项目旧记忆；同时运维/审计看到的历史时间线与导出不反映 Memory Service 当前权威记录，存在新旧事实不一致。

**最小修复方向**：
1. Service 模式下 `timeline`/`export`/`log` 不再直接输出本地 JSONL 中 `kind=memory` 的未授权事件；记忆历史从服务受权历史端点获取，或在没有显式历史授权能力时 fail-closed 并给出明确不支持/需授权错误。
2. 保留业务事件仍从 BATON 本地读取；旧公开修订只在显式历史授权下可见，不影响普通检索/自动上下文。
3. 增加验收场景覆盖 timeline/export/log：owner 可见受权范围、受限 token 不可见未授权项目历史、服务不可用时不伪造空历史、普通 recall/context 仍不返回旧公开修订。

## 4. P2 发现

### 4.1 P2-1 旧 `remember` 元数据被静默丢弃，兼容差异未记录

**位置**：`m5a/baton-dev-copy/lib/baton_memory_port.py:289-323`（`_to_event` 固定 `"verified": False`、`"files": []`，未输出 `source_session`/`confidence`/`scope`）、`:824-870`（`_event_from_result` 仅在写回执临时返回这些字段）、`:696-702`（非 active `status` 与 `superseded_by` 直接拒绝）、`m5a/M5A-BATON-INTEGRATION.md`（未列兼容性差异章节）。

**观察**：旧 `Store.remember` 签名接受 `files`、`verified`、`scope`、`source_session`、`confidence`、`status=superseded`、`superseded_by`。M5a 保留签名并通过校验后，`--verified`、`--file`、`--source-session`、`--confidence`、`--scope` 在写回执对象中存在，但随后通过 `recall` 读取时全部丢失（`verified=false`、`files=[]`、无 session/confidence/scope 字段）；`--status superseded` 则报错退出。Memory API v1 创建请求不包含这些字段，且 `additionalProperties: false`，因此不能简单透传，但应把旧行为与预期变化明确记录，不能静默成功。

**复现**（合成临时项目 + loopback 服务）：

```text
baton remember --tool claude --key metakey --category decision --text "META TEST" \
  --project <project> --file a.py --verified --source-session sess-1 --confidence high --scope customscope
=> rc=0

baton recall --project <project> "META TEST" --json
=> verified=false, files=[], 无 source_session/confidence/scope

baton remember --tool claude --key supkey --category decision --text SUP \
  --project <project> --status superseded --superseded-by metakey
=> rc=2 "ERROR: non-active memory status is not supported by Memory API v1"
```

**影响**：计划要求“兼容测试分别记录旧行为与预期变化”。当前静默接受 `--verified` 等参数但读取时丢失，会让调用方误以为验证状态、关联文件与来源会话已保存；同时 M5A 文档未列明不可映射字段、非 active 状态拒绝、类别不可变、私有转公开需显式操作等变化，验收/迁移决策缺少依据。

**最小修复方向**：
1. 对 API v1 无法保存的非默认参数明确拒绝并在错误中说明（或提供经确认的映射策略），不要在成功回执中假装已保留。
2. 在 `M5A-BATON-INTEGRATION.md` 新增“旧行为与预期变化/兼容差异”表，覆盖元字段、非 active 状态、类别/可见性迁移、旧本地历史路径等。
3. 增加兼容快照测试：字段输入 → 行为/错误 → recall 返回，作为 M5b 导入器依据。

## 5. P3 风险与未覆盖

- **P3-1 快照跨页一致性未被验证**：`lib/baton_memory_port.py:_snapshot_payload` 逐页调用服务 `/v1/snapshots` 后合并；服务每页生成不同 `snapshot_id`，`watermark` 在并发插入试验中未变化；复验探针在分页中途插入新记忆时，端口仍返回 `complete=true`，原始页出现重复项（`_enrich` 按身份去重掩盖重复），但跨页删除/修订等并发变化没有一致性校验或失败关闭。该风险根因部分在已验收 M2 快照 API 语义，M5a 至少应记录限制或在分页前后校验可检测的水位并失败重试。
- **P3-2 验收覆盖缺口**：`tools/m5a_acceptance.py` 未覆盖 `baton review` CLI、`timeline/export/log`、`remember` 旧元字段往返、旧公开版本经时间线/导出路径的权限边界；修复 P1/P2 后应一并补充场景，避免只覆盖自动脚本与正常路径。
- 既有未验证项（非本次缺陷）：M5b 一次性导入/对账演练与 M6 真实迁移未开始；真实生产 BATON/真实记忆未触碰；真实语义/模型后端未启用。

## 6. 复验命令

```bash
cd <memory-service>

# 复跑全套与 M5a 合成验收（临时目录 + loopback）
python3 -B -m unittest discover -s tests -q
python3 -I -B tools/m5a_acceptance.py --output /tmp/m5a-verify.json
python3 -I -B tools/check_import_boundary.py --json
```

## 7. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 完成 M5a 首轮独立复验：确认 8/8 场景与 322 项测试通过；发现 P1-1（CLI review 缺源覆盖）、P1-2（timeline/export/log 绕过服务授权并漏服务记忆）、P2-1（旧 remember 元数据静默丢失与兼容差异未记录）及 P3 风险，暂不建议验收 |

## 8. 修复与回归复验（2026-12-15）

> [!important]
> 首轮发现的 P1-1、P1-2、P2-1 已按 P1 → P2 顺序修复；修复后全套 322 项测试、8/8 合成验收（含新增回归检查）与导入边界检查全部通过，等待用户验收/复验。P3-1（快照跨页一致性）保留为残余限制，P3-2 测试缺口已补。

### 8.1 修复内容

| 发现 | 修复位置 | 修复行为 |
|---|---|---|
| P1-1 手动 `baton review` 缺源覆盖日报 | `lib/baton_core.py` `review_memory`、`_business_events_service` | `review_memory` 对 `render_daily_review` 与 `render_memory_index` 均传 `strict=True`；先完成两份渲染再写页。项目 `events.jsonl` 缺失时，若 `.agent-baton` 中只有新服务项目所需的 `memory-scopes.json` 则允许无本地任务事件；若残存 `.lock`/`current.md`/其他 BATON 产物则判定必需来源缺失，严格模式失败且不覆盖页面 |
| P1-2 `timeline/export/log` 绕过授权并遗漏服务记忆 | `lib/baton_core.py` `all_events`/`timeline`/`export_events`，`bin/baton` `log` | 服务模式下 `all_events`/`timeline`/`export` 组合 BATON 本地业务事件（不含 `kind=memory`）与 `MemoryPort` 返回的当前身份获准活跃服务记忆；绕过旧本地 SQLite 时间线索引与旧 JSONL 记忆事件；`timeline --project` 使用项目作用域授权并保持项目范围过滤；`log` 过滤本地记忆事件仅保留 BATON 业务事件。服务不可用或越权均显式非零错误，不回退本地旧记忆 |
| P2-1 旧 remember 元数据静默丢失与兼容差异未记录 | `lib/baton_memory_port.py` `remember`、`m5a/M5A-BATON-INTEGRATION.md` §2.3 | 对 API v1 无法持久化的非默认 `files`、`verified`、`scope`、`source_session`、`confidence` 在首次写请求前显式返回 `unsupported_field`（CLI rc=2），不再静默接受后丢弃；保持 `status=superseded`/`superseded_by` 显式拒绝；文档新增旧行为与预期变化兼容表 |

说明：`bin/baton` 因此成为相对 M0 副本的变更文件（`m5a/baton-copy-changes.json` 已更新为 6 个改动文件 + 1 个新增文件）。未修改 M2/M3/M4 服务核心、冻结评测集或 M0 参考副本。

### 8.2 新增回归覆盖

`tools/m5a_acceptance.py` 在既有 8 个场景中增加检查，场景总数保持 8：

- `cli_contracts_and_snapshots`：旧 remember 元字段被拒绝且不落库；非 active 状态显式拒绝；owner `timeline`/`export` 展示服务记忆 `NEWCLIBETAUNIQUE` 且不含旧本地记忆或旧公开修订 `OLDCLIALPHAUNIQUE`；`log` 不含旧本地记忆；global-only token `timeline --project` 非零且不泄露旧本地记忆；服务不可用时 `timeline` 显式失败且不回退本地。
- `daily_review_index_export`：手动 `baton review` 有效运行生成页面；向项目 `events.jsonl` 追加损坏 JSON 或移走文件后再次运行，命令非零、既有日报字节不变、错误为 `memory_source_unavailable`；纯服务项目（仅有 `memory-scopes.json`、无本地任务事件）仍可正常生成日报。

### 8.3 修复后验证结果

- `python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json` → **ok=true，8/8 场景通过**（`m5a/baton-integration.json` 已更新）。
- `python3 -B -m unittest discover -s tests -q` → **Ran 322 tests in 29.127s, OK**。
- `python3 -I -B tools/check_import_boundary.py --json` → `ok=true`，39 文件，0 违规。
- 修复探针：损坏/缺失源手动 review 均 rc=2 且页面未变；`timeline`/`export` 含服务记忆且不含旧本地历史；limited token `timeline --project` rc=2 且不泄露；旧元字段 remember rc=2 且 recall 无记录；纯服务项目 review rc=0。
- `m5a/baton-dev-copy` 无 `__pycache__`、无 `.agent-baton` 运行态；`m5a/baton-copy-changes.json` 已更新哈希。未 commit/push。

### 8.4 残余项

- **P3-1 未修改**：快照跨页并发一致性仍依赖已验收 M2 `/v1/snapshots` 语义，`MemoryPort` 仅做跨页合并与身份去重；该风险已在 `M5A-BATON-INTEGRATION.md` 限制项中记录，未扩大 M5a 修改范围到 M2 服务核心。
- M5b 一次性导入/对账演练与 M6 真实迁移仍需用户后续单独授权；生产 BATON、真实记忆、`~/.agent-baton` 与凭据日志未触碰。

## 9. 第二轮独立复验（2026-12-15）

**范围**：复核首轮 P1-1/P1-2/P2-1 修复及回归覆盖；继续检查服务模式下仍直接读取本地事件并输出内容的路径。仅使用合成数据、临时目录、隔离副本与 loopback 服务；**本轮未修改任何运行时代码**。

### 9.1 已验证通过项

- `python3 -B -m unittest discover -s tests -q` → **Ran 322 tests in 29.210s, OK**。
- `python3 -I -B tools/m5a_acceptance.py --output /tmp/m5a-review2-acceptance.json` → **ok=true，8/8 场景通过**。
- `python3 -I -B tools/check_import_boundary.py --json` → **ok=true，39 文件，0 违规**。
- `m5a/baton-dev-copy` 无 `__pycache__`、无 `.agent-baton` 运行态；`baton.log`/`timeline`/`export` 的旧本地记忆隔离与 `review` 缺源/损坏失败关闭探针仍成立。

### 9.2 P1-3（残留 P1-2 同类）`overview` 与 MCP `baton://status` 仍泄漏本地 workbench 旧记忆并绕过服务授权

**位置**：`m5a/baton-dev-copy/lib/baton_core.py:4856-4869`（`render_overview` 遍历 `self.read_jsonl(self.workbench_path)[-20:]`，仅跳过 `private`/`_malformed`，未排除 `kind == "memory"`）；调用入口 `m5a/baton-dev-copy/bin/baton:1707-1708`（`overview` 写 `views/overview.md`）与 `m5a/baton-dev-copy/lib/baton_mcp.py:875-881`（资源 `baton://status`）。旧 BATON 全局记忆正存放在 `workbench.jsonl`（`m0/baton-dev-copy/lib/baton_core.py:4351`/`4433`），因此这是现存旧数据的真实路径，而非仅构造场景。

**复现**（合成临时 `AGENT_BATON_HOME` + loopback 服务）：

```text
1) 通过服务写入 SERVICE GLOBAL MEMORY；
2) 向临时 workbench.jsonl 追加一条旧本地 kind=memory 事件 summary="OLD WORKBENCH MEMORY SECRET"；
3) 使用 owner/public/global_only 任意令牌执行：
   baton overview                         => rc=0；views/overview.md 含 OLD WORKBENCH MEMORY SECRET，不含 SERVICE GLOBAL MEMORY
   MCP resources/read baton://status      => 返回 OLD WORKBENCH MEMORY SECRET，不含 SERVICE GLOBAL MEMORY
   baton log --json                       => 不含旧本地记忆（修复有效）
   baton timeline --json / export --json  => 含 SERVICE GLOBAL MEMORY，不含旧本地记忆（修复有效）
```

**影响**：同一类“旧本地 JSONL 记忆绕过当前服务权限与权威记录”的问题仍存在于 overview/status 派生视图。服务中已撤销、私有化、修订或从未获权的旧记忆仍可通过 `workbench.jsonl` 的摘要行泄漏；同时该视图不反映服务当前权威活跃记忆，违反计划“旧缓存不能绕过当前权限”及“日报、交接简报、搜索索引和已有导出副本应保留来源，列明失效、重建或限制访问的处理方式”。

**最小修复方向**：
1. 服务模式下 `render_overview` 不再输出本地 `workbench.jsonl` 中 `kind == "memory"` 的旧摘要（或从服务受权活跃列表生成记忆段并保留来源）；本地业务事件仍可保留。
2. 明确已生成的 `views/overview.md` 在服务模式下的重建/失效策略，避免旧文件继续暴露旧记忆。
3. 在 `tools/m5a_acceptance.py` 增加合成检查：注入旧 `workbench.jsonl` 记忆事件后，`baton overview` 文件与 MCP `baton://status` 均不含旧记忆；如展示服务记忆，需符合当前令牌范围且不展示私有/未授权项。

### 9.3 更新记录（第二轮）

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 第二轮独立复验：复核首轮修复与回归（322 tests、8/8 场景、导入边界通过）；发现残留 P1-3（`overview`/`baton://status` 输出 workbench 旧记忆），暂不建议验收；未修改运行时代码 |

## 10. P1-3 修复与回归复验（2026-12-15）

> [!important]
> P1-3 已修复：`render_overview` 在服务模式下过滤 `workbench.jsonl` 中旧 `kind=memory` 行，只保留 BATON 本地业务事件；`baton overview` 原子重建 `views/overview.md`，MCP `baton://status` 实时渲染同样不再泄漏旧记忆。修复后全套 322 项测试、8/8 合成验收与导入边界检查通过；等待用户验收/复验。

### 10.1 修复内容

| 发现 | 修复位置 | 修复行为 |
|---|---|---|
| P1-3 overview/status 泄漏 workbench 旧记忆 | `m5a/baton-dev-copy/lib/baton_core.py` `render_overview` | 遍历 `workbench.jsonl` 时额外跳过 `kind == "memory"` 行，不再输出旧记忆摘要；`private`/`_malformed` 过滤与本地 BATON 业务事件展示保持不变。`baton overview` 仍通过 `write_overview` 原子覆盖 `views/overview.md`；MCP `baton://status` 每次调用实时调用 `render_overview`，不读取旧文件，因此旧记忆不会通过这两个入口泄漏 |

`views/overview.md` 定位为可重建派生页：运行期不读取已有文件；`baton overview` 覆盖重建；M6 切换时对存量旧页重建或删除，避免旧文件继续保留旧记忆。文档已同步写入 `m5a/M5A-BATON-INTEGRATION.md` §2.3。

### 10.2 新增验收覆盖

- `tools/m5a_acceptance.py` 的 `cli_contracts_and_snapshots`：注入旧 `workbench.jsonl` `kind=memory` 行与 BATON 业务事件，并预置含旧内容的 `views/overview.md`；执行 `baton overview` 后检查文件已重建、旧记忆与旧页内容不存在、业务事件保留。
- `tools/m5a_acceptance.py` 的 `mcp_tools_and_resource`：注入旧 workbench 记忆后调用 MCP `resources/read baton://status`（受限令牌 `public`），检查旧记忆摘要不存在、业务事件保留。
- 独立探针：owner/public/global_only 三种令牌下，`baton overview` 文件与 MCP `baton://status` 均不含 `OLD WORKBENCH MEMORY SECRET`，且保留 `BIZ EVENT`。

### 10.3 修复后验证结果

- `python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json` → **ok=true，8/8 场景通过**（`cli_contracts_and_snapshots` 17 项检查、`mcp_tools_and_resource` 12 项检查；报告已更新）。
- `python3 -B -m unittest discover -s tests -q` → **Ran 322 tests in 29.026s, OK**。
- `python3 -B -m unittest tests.test_m5a_baton_integration -q` → **Ran 4 tests in 8.911s, OK**。
- `python3 -I -B tools/check_import_boundary.py --json` → **ok=true，39 文件，0 违规**。
- `m5a/baton-copy-changes.json` 已更新，仍为 6 个改动文件 + 1 个新增文件，`lib/baton_core.py` 新哈希已记录；`m5a/baton-dev-copy` 无 `__pycache__`、无 `.agent-baton` 运行态。
- 未修改 M2/M3/M4 服务核心、冻结评测集、`m0/baton-dev-copy`；未触碰生产 BATON、真实记忆、`~/.agent-baton` 或凭据日志；未 commit/push。

### 10.4 更新记录（P1-3 修复）

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 修复 P1-3：`render_overview` 过滤旧 workbench 记忆行，补充 overview/status 验收与派生页重建说明；322 tests、8/8 场景、导入边界通过，等待用户验收复验 |

## 11. 第三轮独立复验（2026-12-15）

**结论**：**复验通过，未发现新增 P1/P2 阻断项，建议用户验收 M5a。** 本轮仅复核与探针验证，未修改任何运行时代码。

### 11.1 验证结果

- `python3 -B -m unittest discover -s tests -q` → **Ran 322 tests in 29.307s, OK**。
- `python3 -I -B tools/m5a_acceptance.py --output /tmp/m5a-r3-acceptance.json` → **ok=true，8/8 场景通过**；检查项：`memory_port_contracts` 22、`cli_contracts_and_snapshots` 17、`mcp_tools_and_resource` 12、`startup_context_and_hook` 13、`fleet_brief` 6、`daily_review_index_export` 14、`migration_scope_identity` 8、`failure_no_writeback_and_isolation` 8。
- `python3 -I -B tools/check_import_boundary.py --json` → **ok=true，39 文件，0 违规**。
- `m5a/baton-copy-changes.json` 的文件树哈希与 `m5a/baton-dev-copy` 实际内容一致：6 个改动文件 + 1 个新增文件（`lib/baton_memory_port.py`），无 `.agent-baton`、无 `__pycache__`；未出现真实宿主路径或运行态。
- 约束复核：仅合成数据、临时目录、临时 `AGENT_BATON_HOME` 与 loopback 服务；未读写生产 BATON、`~/.agent-baton`、真实记忆/凭据/日志；未修改 `m0/baton-dev-copy`、`eval/v4`、`eval/shared`；未 commit/push。

### 11.2 修复项独立探针复核

| 项目 | 独立探针结果 |
|---|---|
| P1-1 手动 `baton review` 缺源/损坏 | 验收回归通过；损坏 JSON 或缺失 `events.jsonl` 时命令非零、既有日报字节不变，业务事件不被覆盖，纯服务项目仍可生成日报 |
| P1-2 `timeline/export/log` 权限与权威来源 | `timeline`/`export` 含服务记忆 `SERVICE VISIBLE`、不含旧本地记忆 `OLD LOCAL SECRET`；`log` 不含旧本地记忆；受限令牌与服务离线显式失败且不泄漏旧本地记忆 |
| P1-3 `overview` / MCP `baton://status` 旧 workbench 记忆 | `baton overview` 生成的 `views/overview.md` 与 MCP `baton://status` 均不含 `OLD WORKBENCH SECRET`，保留本地业务事件 `KEEP BIZ`；旧 `views/overview.md` 被原子重建；代码复核确认过滤 `kind == "memory"` |
| P2-1 旧 `remember` 元字段 | `--verified` 等非默认旧字段显式失败（rc!=0，提示 `cannot persist legacy remember field`），不落库、不伪造回执 |
| 其余计划入口 | Store/MemoryPort 契约、CLI/MCP 类型与快照、`baton://memories` 作用域/私有/分页、启动短超时与 Hook、Fleet 隔离、日报/索引/快照去重、迁移稳定 `scope_id`、服务离线无回写均由 8 场景通过覆盖 |

### 11.3 残余项（非阻断）

- **P3-1 快照跨页一致性**：仍依赖已验收 M2 `/v1/snapshots` 语义；`MemoryPort` 做分页合并与按身份去重，跨页并发删除/修订缺少可检测失败关闭，已在集成文档记录为残余限制。
- **overview 展示范围**：`render_overview` 修复后仅渲染本地 BATON 业务事件，不展示服务记忆；服务记忆通过受权 `recall`/`timeline`/`export`/`baton://memories` 获取。该行为避免绕过服务权限，已在集成文档 §2.3 说明。
- **后续阶段**：M5b 一次性导入/对账演练与 M6 真实迁移尚未开始，需用户单独授权。

### 11.4 更新记录（第三轮）

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 第三轮独立复验：P1-1/P1-2/P1-3/P2-1 全部复核通过，322 tests、8/8 场景、导入边界通过，无新增阻断项，建议用户验收 M5a |

# M5b 修复后独立复验报告

**复验日期**：2026-12-15  
**复验对象**：`m5b/M5B-INDEPENDENT-REVIEW.md` 所列 P1/P2 修复后的 M5b 实现  
**复验结论**：**原复验暂不建议验收 M5b**（发现 P1-5 服务重启账本残留与 P2-1 中间目录符号链接残留）；**2026-12-15 后续更新**：两项残留已修复并通过回归测试与独立探针复验，等待用户验收，修复映射与证据见 §6。原始复验发现保留于 §3–§5。  
**约束遵守**：仅使用合成数据、临时目录与 loopback 隔离服务；未读取或写入 `~/.agent-baton`、真实记忆、凭据、生产 BATON 或日志；未修改 M5b 运行时代码、`m0/`、`eval/`、`m5a/` 或生产状态；未 commit/push。本次复验仅新增本报告及 `/tmp` 探针脚本与输出。

## 1. 结论摘要

| 项目 | 结果 | 说明 |
|---|---|---|
| P1-1 空/空白来源与损坏非记忆事件 | 通过 | 空白 workbench/archive/project events 与 10 类损坏非记忆事件形状均失败关闭 |
| P1-2 重复显式 `scope_id` 与全局冲突 | 通过 | 均返回 `project_identity_ambiguous` |
| P1-3 维护窗口受保护转换/事故/恢复/崩闸门修复 | 通过 | 提前就绪被阻断；受保护转换被拒绝；事故关闭闸门；恢复核验后仍需显式 `open_writes`；缺失闸门可核验补写 |
| P1-4 对账必填公开客户端与治理库 | 通过 | 库接口缺参报 `invalid_request`；CLI 缺参退出码 2；正常对账绿、元数据篡改红 |
| P1-5 账本一致性 | **部分通过 / P1 残留** | 回退对未落账 delete/revoke/privatize 均 `FallbackUnavailable`；但**服务重启不重放/不校验账本领先 DB**，三类场景均可重新公开读取 |
| P2-1 快照完整原子还原与符号链接拒绝 | **部分通过 / P2 残留** | 完整还原、摘要篡改不残留目标、文件级符号链接拒绝均通过；**中间目录符号链接可逃逸快照根** |
| P2-2 时间边界与回退兼容 | 通过（有 P3 观察） | 回退与服务在 5 组 `as_of`/`time_intent`/`timezone` + 2021 过去时刻结果集合完全一致；对账过去时刻存在 false-red 观察项 |
| P2-3 旧元数据进入历史与数据库 | 通过 | 历史返回逐修订类别/可见性与全部旧字段；篡改 `legacy_metadata_json` 被 API 历史与 DB 审计同时检出 |
| P2-4 回退令牌/作用域授权 | 通过 | 无令牌/错令牌失败关闭；受限作用域仅见 global；越权作用域 `forbidden` |
| P2-5 服务端写闸门 | 通过（有 P3 观察） | 原始 HTTP 写 403；`can_import + mig_` 创建放行；状态与闸门不一致 403；导入令牌可在关闭期执行 visibility/delete（观察项） |
| 回归基线 | 通过 | 342 测试 OK；M5b 20 测试 OK；13/13 演练；导入边界 49 文件 0 违规 |

## 2. 基线与独立探针证据

### 2.1 基线命令

| 检查 | 结果 |
|---|---|
| `python3 -B -m unittest tests.test_m5b_migration -q` | `Ran 20 tests ... OK` |
| `python3 -B -m unittest discover -s tests -q` | `Ran 342 tests ... OK` |
| `python3 -I -B tools/m5b_acceptance.py --out /tmp/m5b-reaccept-rehearsal.json` | `ok=true`，13/13 场景 `ok=true`，`total_duration_ms=1933.16`，`space.peak_bytes=3654145`（3.485 MiB） |
| `python3 -I -B tools/check_import_boundary.py --json` | `{"ok": true, "files_scanned": 49, "violations": []}` |

### 2.2 独立探针

独立编写并运行两个 `/tmp` 脚本：`/tmp/m5b_reaccept_probe.py`、`/tmp/m5b_reaccept_focus.py`，使用合成夹具、临时目录与 loopback 服务；未复用被测修复逻辑作为断言依据。关键原始输出：

```text
PASS P1-1 blank sources + strict non-memory event shapes rejected all rejected
PASS P1-2 duplicate explicit scope and global collision rejected dup=project_identity_ambiguous global=project_identity_ambiguous
PASS P1-3 protected transitions, evidence, incident/recovery, crash gate repair
     premature=False ready=True gates=True/False/True/False/False/True abort_late=abort_not_pre_open
PASS P1-4/P2-3 reconcile mandatory params/CLI and legacy-metadata DB tamper detection
     missing=invalid_request/invalid_request cli_rc=2 clean=True tampered_codes=['history_mismatch','revision_row_mismatch']
PASS P2-2 fallback/service time sets identical for all tested instants/timezones mismatch=[] 2021_fb=[] 2021_svc=[]
PASS P2-5 server gate blocks raw HTTP writes, allows mig importer, fails closed on state mismatch
     owner403=403,public403=403,switch403=403,mig_create=201,open=201,state_mismatch=403
FAIL P1-5 residual restart after ledger-ahead crash (delete)
     fallback=FallbackUnavailable public_GET=200/ok snapshot_keys=['k_eq','k_future','k_pub','k_secret'] history_status=200
FAIL P1-5 residual restart after ledger-ahead crash (revoke)
     fallback=FallbackUnavailable public_GET=200/ok snapshot_keys=['k_eq','k_future','k_pub','k_secret'] history_status=200
FAIL P1-5 residual restart after ledger-ahead crash (privatize)
     fallback=FallbackUnavailable public_GET=200/ok snapshot_keys=['k_eq','k_future','k_pub','k_secret'] history_status=200
```

## 3. 新发现 / 残留问题

### 3.1 P1-5 残留（P1）：账本领先数据库时，服务重启仍会暴露已请求删除/撤销/私有化的内容

**位置**：
- `service/domain/governance.py:69-79`：`Governance.startup()` 仅检查数据库完整性与账本哈希链，不比较账本与数据库状态，也不重放未落库意图；
- `service/domain/service.py:32`：服务打开时调用 `governance.startup()`；
- `service/domain/governance.py:586-592`：`replay_deletion_ledger()` 存在但只在 M4 恢复路径 `service/domain/recovery.py:705,711` 调用。

**复验观察**：对已完成导入的隔离服务，在停止后复制其 home 目录，模拟“账本已 fsync、数据库事务尚未提交”的崩溃窗口：向有效 `deletion-ledger.jsonl` 追加一条合法 `delete` / `revoke` / `privatize` 意图，数据库保持不变。此时：

- 只读回退 `fallback_query` 对三类场景均返回 `FallbackUnavailable`（P1-5 的回退侧修复有效）；
- 使用同一 home 与同一令牌文件重新启动服务后，`GET /v1/memories/<id>` 返回 `200` 且 `status=ok`，公开快照仍包含 `k_secret`，`history` 返回 `200`。也就是说，服务崩溃重启后会把已请求私有化/撤销/删除的内容重新暴露（privacy resurrection）。

**影响**：直接违反 V3.2“删除/撤销/私有化先写权威账本”和 M5b 开放后服务异常边界。原独立审查 P1-5 的最小修复方向第 4 条已要求复核服务启动是否需要在正常重启路径重放账本意图；当前实现未覆盖该路径，且 `m5b/M5B-INDEPENDENT-REVIEW.md` §6.1 声称 P1-5 为“修复”并列为通过，与实际行为不符。

**修复建议**：
1. 在 `Governance.startup()` 校验账本哈希链后，确保账本中的删除/撤销/私有化意图已反映到数据库：要么按事务幂等重放账本（复用 `replay_deletion_ledger()`，注意避免每次重启重复入队投影任务，可记录已应用序号或只重放尚未反映的条目），要么在检测到账本领先数据库时失败关闭拒绝服务；不能只验证哈希链后继续服务。
2. 为 `delete` / `revoke` / `privatize` 三类“账本落盘后数据库未提交”的崩溃重启路径增加回归测试，断言服务重启后内容不可见或拒绝启动，并核对账本/索引/投影状态一致。
3. 同步更新 M5b 文档与 M1/M4 服务启动说明，明确启动重放或失败关闭语义。

### 3.2 P2-1 残留（P2）：`verify_snapshot` 只检查文件本身，中间目录符号链接可逃逸快照根

**位置**：`migration/baton/source.py:903-910`。当前仅校验 `manifest["files"][*].snapshot_path` 不含绝对路径/`..`，并对最终文件 `source` 调用 `is_regular_non_symlink`；未检查 `snapshot_dir` 到该文件之间的每一级目录是否为非符号链接目录，也未确认解析后路径位于快照根内。

**复验观察**：将合法快照中的 `files/projects/0000` 目录移出快照根并用同名符号链接指向外部目录，快照文件内容与摘要保持不变；`verify_snapshot(snapshot_dir)` 仍返回成功（探针输出 `dir_symlink=ACCEPTED`）。还原时会读取该外部文件并复制到还原目录；若整份快照及清单摘要由外部构造，可借中间目录符号链接读取快照根之外的文件。

**影响**：违反 P2-1“校验快照文件为非符号链接且位于快照目录内”的修复目标，属于快照边界校验绕过；对正常生成的本地快照影响有限，但作为验证/还原入口应拒绝。属于 P2 残留（非 P1：需要被验证快照自身包含符号链接目录及可匹配摘要的清单）。

**修复建议**：遍历 `rel.parts` 的每一级路径，使用 `lstat` 要求所有父目录为真实目录且非符号链接，或用 `source.resolve(strict=True)` 检查 `is_relative_to(snapshot_dir.resolve(strict=True))` 并仍拒绝路径链上的任何符号链接；增加“父目录为符号链接但目标文件摘要匹配”应报 `snapshot_corrupt` 的回归测试。

## 4. P3 / 非阻断观察项

1. **对账 `as_of` 早于导入 `recorded_at` 时 false-red**：`migration/baton/reconcile.py:404` 的 `_expected_effective` 只按 `valid_to` 过滤，未检查当前修订 `recorded_at`/`valid_from`。探针以 `as_of=2021-01-01T00:00:00Z` 对账时，服务快照为空，而预期集合仍有 6 条，报告 `ok=false`、10 条 `missing_visible_item`。这是失败关闭方向，不会产生虚假绿灯，但如宣称“对账与检索遵循同一时刻语义”，应补齐这两个时间过滤或明确 `as_of` 必须晚于导入完成时刻。
2. **回退 `mode=search` 空查询返回全部**：服务 `POST /v1/search` 契约要求 `query` 非空（`contracts/schemas.py:258-261`），而 `fallback_query(mode="search", query="")` 返回全部有效项（探针 `count=6`）。若希望兼容严格契约，可对 `search`/`context` 空查询返回 `invalid_request`，或在文档明确回退的空查询等价于 list。
3. **`record_recovery` 接受任意真值检查名**：`record_recovery(checks={"x": True})` 即被接受并可用于再次开放；若恢复核验需要固定检查集合，建议校验允许的检查项名称，避免仅以任意布尔字典满足。当前属运维 API 证据自证，非外部权限绕过。
4. **服务端写闸门对导入令牌的放行范围较宽**：闸门关闭时，`can_import=True` 令牌携带任意 `mig_` 前缀幂等键的 ``POST``/``DELETE`` 均绕过闸门；探针确认关闭期 `set_visibility` 返回 200、创建返回 201。建议仅在导入阶段放行导入所需路由（如 create/revise）并核对目标流/批次，或将 `can_import` 限制在专用导入令牌。
5. **非记忆 `start` 的 `session_id` 仅校验为字符串**：空字符串 `session_id: ""` 被接受；如旧端严格模式要求非空，应补齐。该事件不进入迁移计划，仅属来源严格校验细节。
6. **既有 P3 未消除**：旧写入方未创建 `.lock` 时归档轮转新文件可能漏进快照的并发窗口仍存在，M6 正式窗口须按文档确保旧写入方全部停止后再执行快照与漂移核对；服务端写闸门仍需叠加 M6 网络/进程隔离与最小令牌权限；`m4/hindsight-dependency-lock.json` 仍保留历史 `schema_version_governance_db=4`（Schema v5 为运行时增量）。

## 5. 建议

1. 先修复 **3.1 P1-5 服务启动路径** 并补充 `delete`/`revoke`/`privatize` 崩溃重启回归测试；该问题涉及隐私内容复活，建议在验收 M5b 前解决，或由用户明确决定是否作为既有服务层缺陷另立案并接受风险。
2. 修复 **3.2 P2-1 中间目录符号链接** 并补充回归测试。
3. 处理 §4 的 P3 项或明确接受，再重新运行 342 项测试、13/13 合成演练与导入边界检查。
4. 在上述两项修复/决策完成前，**暂不建议验收 M5b，也不进入 M6 真实迁移窗口**。

## 6. P1-5 / P2-1 修复与复验记录（2026-12-15）

> 说明：本节记录本报告 §3 两项残留问题的修复结果，保留 §3–§5 原始发现与 P3 观察项。修复阶段仍仅使用合成数据、临时目录与 loopback 服务；未读取或写入真实记忆/凭据/生产 BATON，未 commit/push。

### 6.1 修复内容

| 问题 | 修复内容 | 代码位置 |
|---|---|---|
| P1-5 服务重启账本一致性 | `Governance.startup()` 在数据库完整性与账本哈希链校验通过后，先执行 `_replay_ledger_entries()` 再开始提供服务；新增保守的 `_ledger_entry_reflected()` 判断，仅当删除/撤销/私有化状态及其文本清理、修订状态、投影清理与删除记录均可证明已反映时跳过，否则在事务中重放；未知/畸形动作失败关闭；重复重启不重复增加 `projection_version` 或发件箱事件；`replay_deletion_ledger()` 复用同一逻辑 | `service/domain/governance.py` |
| P2-1 中间目录符号链接逃逸 | `verify_snapshot()` 对清单中每个 `snapshot_path` 逐级使用 `lstat` 检查：拒绝绝对路径、`..`、空路径/NUL、任意级符号链接、中间非目录组件及最终非普通文件；所有校验在读取/还原前完成 | `migration/baton/source.py` |

### 6.2 新增回归测试

- `tests/test_m5b_migration.py::SourceSnapshotTests.test_restore_is_complete_verifiable_and_rejects_symlinks`：新增“中间目录为符号链接但目标文件摘要匹配”应返回 `snapshot_corrupt` 的断言。
- `tests/test_m5b_migration.py::WindowAndFallbackTests.test_fallback_ledger_auth_and_time_boundaries`：对 delete/revoke/privatize 三类“账本已 append、数据库未提交”副本，确认回退先失败关闭；随后 `MemoryService.open` 重启会重放意图并清理对应状态/文本/投影，第二次重启幂等（`projection_version` 与发件箱事件数不增加），回退在状态反映后可读取且不再返回 `k_future`。

### 6.3 复验结果

| 检查 | 结果 |
|---|---|
| `python3 -B -m unittest tests.test_m5b_migration -q` | 20 项通过 |
| `python3 -B -m unittest discover -s tests -q` | 342 项通过 |
| `python3 -I -B tools/m5b_acceptance.py --out m5b/migration-rehearsal.json` | 13/13 场景通过；`total_duration_ms=2070.04`，磁盘峰值 `3,654,141` 字节（约 3.485 MiB） |
| `python3 -I -B tools/check_import_boundary.py --json` | `ok=true`，49 文件 0 违规 |
| `python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json` | 8/8 场景通过 |
| 独立探针 `/tmp/m5b_reaccept_probe.py`、`/tmp/m5b_reaccept_focus.py` | P1-1 至 P2-5 全部探针通过；P2-1 中间目录符号链接返回 `snapshot_corrupt`；P1-5 三类账本领先崩溃重启后公开快照不含 `k_secret`，delete/revoke 公开读取为 `200/empty`，privatize 公开读取为 `404`，重启后回退返回 `ok` 且隐藏该键 |

**结论**：**P1-5 与 P2-1 残留问题已修复并通过回归与独立探针复验，当前无新增 P1/P2 阻断项；建议验收 M5b。** §4 的 P3/观察项继续作为非阻断跟踪项与 M6 前置检查。

# M4 升级与恢复独立复验

**状态**：初验（实现方自检）通过；首轮独立复验发现 **4 项 P1、3 项 P2** 与 3 项 P3，已修复并完成第一轮回归复验（见第 8 节）；第二轮独立复验发现 **1 项 P1（P1-5）与 1 项 P2（P2-4）** 残留（见第 9 节），已修复并完成第二轮回归复验（见第 10 节）；**第三轮独立复验通过，无新增 P1/P2，建议验收**（见第 11 节）；用户已于 2026-12-15 确认验收 M4。未 commit/push。  
**复验日期**：2026-12-15  
**复验范围**：Schema v4/迁移、升级控制面与清单、多目标投影与水位、备份恢复与增量、API 路由/权限并发保护、R1–R7 合成演练、100k 基准、测试/边界/依赖锁与文档。  
**约束遵守**：仅使用合成数据、临时 `MEMORY_HOME` 与 loopback；未读取或写入生产 BATON、`~/.agent-baton`、真实记忆/凭据/日志；未安装依赖；未修改 `eval/v4`、`eval/shared`；未改动生产源码（仅复验探针）。

## 1. 首轮复验结论（已由第 8 节修复复验）

> [!warning]
> **首轮复验（修复前）结论**：已实现的机制主体完整，初验 9/9 场景与 307 项测试通过；但恢复链路仍有“未证明恢复点仍标记 verified”“增量遗漏持久幂等与撤销清理”“实时私有化历史泄露”等隐私/正确性缺陷，当时证据不足以通过 M4 验收。上述问题已按第 8 节完成修复与复验。

- 初验结果：`m4/upgrade-recovery.json` 9/9 场景通过，100k 治理面基准 5.142 s；307 项测试通过；导入边界 0 违规；依赖锁 40 源码文件；源码指纹 `5d169a4e9d18c559daa9029f682da52387cf6d18765d8cf45fcd915609c99ae4`。
- 独立复验发现的问题均可用合成数据在临时目录复现（见第 3、4 节）。
- 未验证项（非代码缺陷但需验收决策）：真实跨版本升级、真实 Hindsight/ONNX 100k 重建、M4 源码上的 M3 v4/shared 评测重跑。

## 2. 复验通过/已核对项

| 检查项 | 结果 | 证据 |
|---|---|---|
| 全量测试 | 307 tests OK | `python3 -B -m unittest discover -s tests -q` |
| M4 专项测试 | 15 tests OK；对账测试重复 200 次无抖动 | `tests/test_m4_upgrade_recovery.py` |
| M4 合成验收 | 9/9 场景 + benchmark ok | `m4/upgrade-recovery.json` |
| 导入边界 | 0 违规（39 文件） | `tools/check_import_boundary.py --json` |
| 依赖锁/源码指纹 | 40 文件，stdlib-only，196 隔离引擎包只读；报告源码锁一致 | `m4/hindsight-dependency-lock.json`、`m4/upgrade-recovery.json` |
| 清单校验与隔离 | 冲突清单、非法路径/凭据/正文、storage 隔离、跨版本未批准阻断均生效 | 场景 `manifest_isolation` |
| 路由 epoch 与旧请求 | 切换/权限收紧期间旧请求 `409 stale_route`，无正文泄露；受限视图重试无泄露 | 场景 `r4_old_request_and_permission`、单测 |
| 水位空洞与回退 | A 在 102 删除未完成时水位停在 3，回退被阻止；追平后可回退且 Z 幂等一次 | 场景 `r1_switch_hole_late_write_rollback`、单测 |
| 候选中断/资源保护 | R2 A 不受影响；R6 四类原因暂停候选且 loopback HTTP 搜索 P95 0.93 ms、写入 1.05 ms | 场景 `r2_*`、`r6_resource_guard` |
| 来源策略重建/删除阻断 | 仅批准来源重建、未批准不重发、删除后候选召回 0 命中 | 场景 `r5_*` |
| 重启/睡眠恢复 | 重开 2.74 ms，确认写入与删除状态保留，过期租约 attempt=2 回收 | 场景 `restart_sleep_recovery` |
| 篡改/损坏失败关闭 | 篡改账本 `ledger_rejected`、损坏包 `bundle_rejected`、未验证发布 `restore_not_verified` | 场景 `r7_*`、单测 |

## 3. P1 发现

### 3.1 P1-1 恢复点在缺少当前账本或增量时仍标记 verified 并允许发布

**位置**：`service/domain/recovery.py:558`（`restore_to_staging`）、`579`（`ledger_path is not None` 分支）；`service/domain/recovery.py:380`（`apply_increments`）。

**观察**：`restore_to_staging(bundle, staging)` 的 `ledger_path` 与 `increments` 均为可选。不传当前账本时只重放备份包内的旧账本，仍返回 `verified: true` 并写 `VERIFIED.json`，`publish_restored` 可发布；不传增量时备份后的新写入不会有任何提示地丢失，同样标记 verified。

**复现**（合成数据）：

```text
1) 创建 alpha "alpha should stay deleted"，创建备份 bundle；
2) 删除 alpha（当前 deletion-ledger 增加 delete 记录）；
3) restore_to_staging(bundle, staging)  # 不传 ledger_path
   => verified=True, ledger_replayed=0
   MemoryService.open(staging).get_memory(alpha) => status=ok, text="alpha should stay deleted"
```

**影响**：直接违反 R7「先重放现有删除清单、权限变化和有效增量再开放读取；无法证明恢复点时保持关闭」。管理员漏传当前账本即可静默复活已删除内容；漏传增量则静默回退备份后的确认写入。发布后服务读取即开放，属于擦除/恢复正确性问题。

**最小修复方向**：
1. verified 恢复必须要求显式证明当前账本（或当前账本缺失时保持未验证/关闭，不能返回 `verified: true`）。
2. 验证当前账本序号/头哈希与备份包关系，无法证明恢复点时输出拒绝原因；若需要灾备场景允许“只恢复备份包”，应提供明确的非 verified 模式或强制审计声明，禁止直接 `publish_restored`。
3. 增量同样必须有明确基线证明（或要求与当前账本一起提供）；补充“漏账本/漏增量不得发布”的测试与 R7 验收场景。

### 3.2 P1-2 增量未包含持久化幂等回执，恢复后重放已确认写入/删除失败

**位置**：`service/domain/recovery.py:146`（`_snapshot_memory` 仅快照 scopes/memories/revisions/sources/claims/deletions/conflicts/conflict_claims）、`304`（`_apply_snapshot`）、`380`（`apply_increments`）；`service/domain/governance.py` 的 `idempotency` 表不在增量范围。

**观察**：备份后的 create/revise/delete 在实时库写入 `idempotency` 记录；增量只恢复 memory 相关表并补审计行，不恢复 `idempotency`。恢复后客户端用原 `Idempotency-Key` 重试同一请求：

**复现**（合成数据）：

```text
备份 -> 创建 new（key=idem-create）-> 删除 base（key=idem-delete）
-> export_increments + restore_to_staging(... increments=...)
-> 重启恢复库并重试：
  create key=idem-create => 409 revision_conflict（期望 replayed 201）
  delete key=idem-delete => 404 not_found（期望 replayed 200）
  idempotency 表还把原 key 写成了 409/404
```

**影响**：违反 M1/M2 的持久幂等契约，也违反 R7「有效增量」和「验证已确认写入及删除状态」。客户端在恢复后重试已成功请求会收到冲突/404，且原成功回执被覆盖污染，可能引发误判重复创建或手工介入。

**最小修复方向**：增量快照纳入变更请求对应的 `idempotency` 行（按新增/变更 key 导出并在恢复时按主键 upsert），或提供等价的可验证回执重建；恢复后原 key 重放必须返回相同状态码/响应且 `replayed=true`；补充 create/revise/delete/visibility 恢复后幂等重放测试。

### 3.3 P1-3 恢复含撤销增量后投影映射未标记删除，引擎清理任务不生成

**位置**：`service/domain/governance.py:375`（`_revoke` 不写删除账本，只改内存/修订与 `_mark_projections_deleted`）；`service/domain/recovery.py:304`（`_apply_snapshot` 不更新 `projection_map`）、`344`（`_enqueue_recovery_projection_event` 仅入队 `memory.revoked`）；`service/domain/projection.py:291`（`_delete_jobs_for_memory` 只扫描 `pm.status IN ('deleted','failed')`）。

**观察**：备份时内存已有 `projection_map.status=indexed`；备份后执行 revoke（无删除账本记录）；增量恢复把 memories 置为 revoked 并入队 `memory.revoked`，但备份里的 `projection_map` 仍为 `indexed`。`materialize` 处理 `memory.revoked` 时按 `status IN ('deleted','failed')` 找不到行，**不创建任何 delete_document 任务**。

**复现**（合成数据）：

```text
创建 alpha（projection_map 置 indexed）-> 备份
-> revoke alpha -> export_increments -> restore_to_staging(..., ledger_path=当前账本, increments=...)
=> restored memories: revoked（读取为 empty/memory_revoked）
=> restored projection_map: status=indexed（未标记 deleted）
=> ProjectionSync(...).materialize() => jobs_created=0；delete_document 任务数=0
```

**影响**：R7 恢复后引擎侧仍保留已撤销内容且无清理任务，违反“撤销/删除先治理库再异步清理引擎”的隐私清理闭环；同时 `_reconcile_tx` 只检查 `cleanup_pending`（已存在的清理任务）而不检查 deleted map 行缺少任务，目标可能被判 ready 而放行切换/回退。与 P1-1 叠加时风险更高。

**最小修复方向**：在恢复应用增量/入队恢复事件时同步把 revoked/deleted/private 的映射标记为 deleted（或让 `_delete_jobs_for_memory` 通过内存状态识别所有非活动 map 坐标）；`_reconcile_tx` 增加“已删除/撤销/私有化 map 行必须有已完成清理或待处理清理，不能缺失清理任务”的检查；补恢复后撤销清理与 reconcile 测试。

### 3.4 P1-4 实时私有化后旧公开修订仍留在历史接口，受限查看者可读到原文

**位置**：`service/domain/governance.py:423`（`_set_visibility` 只把当前修订置 superseded 并插入新的 private 修订，未把同 memory 旧修订 visibility 改为 private）、`479`（`history` 仅过滤 `visibility == 'private'` 行）。

**观察**：这是 M4 复验 R4/R7「权限收紧」时暴露的现存治理缺陷；M4 的恢复账本重放路径（`_apply_ledger_entry` 第 582 行）已经把全部修订置为 private，但实时私有化路径没有同步，导致同一权限变化在实时与恢复后表现不一致。

**复现**：

```text
创建 alpha 公开文本 "alpha original secret" -> set_visibility(private, expected_revision=1)
revisions: rev1 superseded/public(text=alpha original secret), rev2 active/private
history(alpha, can_read_private=False)
=> 返回 rev1/public 原文 "alpha original secret"
```

**影响**：没有私有读取权限的查看者可通过历史接口读到私有化前内容，违反权限收紧/私有化语义，且与 M4 R4/R7 所需权限视图不一致；属于隐私泄露 P1。

**最小修复方向**：`_set_visibility(private)` 在事务内将同一 memory 的历史修订 visibility 全部置为 private（或让历史/检索在所有入口按“当前或任一私有修订阻止旧公开历史”的规则处理），并保持 M3 检索证据门禁；补实时私有化后 history/search/context/snapshot 对受限查看者的回归测试。

## 4. P2 发现

### 4.1 P2-1 resweep_cleanup 无法修复 dead_letter 清理任务，目标永久卡在不可切换

**位置**：`service/domain/upgrade.py:1135`（`resweep_cleanup`）、`1168`（只跳过 pending/in_flight）、`service/domain/upgrade.py:510-550`（水位与 `projection_jobs_unsettled` 统计 failed/dead_letter）。

**复现**：将某个删除清理任务置为 `dead_letter`（模拟引擎不可用重试耗尽）后调用 `resweep_cleanup`：新建了 1 个 cleanup job，但旧 `dead_letter` 仍留在当前 generation；新任务完成后 `watermark().dead_letter_jobs == 1`、`cleanup_pending == 1`，`switch_active` 返回 `watermark_not_caught_up`。

**影响**：R6/R1 场景中清理重试耗尽后，运维调用 repair sweep 无法恢复，必须整体 full_rebuild 提升 generation 才能清除；与“资源耗尽后恢复/回退”目标不符。

**建议**：resweep 检查并处理已有 failed/dead_letter 删除任务（例如重新激活/复用以保留审计或标记 cancelled 并让水位仅看当前有效任务），并对 repair 后状态补测试。

### 4.2 P2-2 switch_active 不传 upgrade_id 时可绕过兼容探针与升级状态

**位置**：`service/domain/upgrade.py:1100`（`switch_active`，`run_state = ("verified",) if upgrade_id else None`）、`_switch_tx` 913–1100（仅在 upgrade_id 非空时校验 upgrade 状态）。

**复现**：注册候选 release（上游版本 `9.9.9`，清单声明 `cross_version_approved=true`）并注册候选 target，只构建/排空/水位追平，不创建 upgrade run、不调用 `verify_candidate` 和兼容探针，直接 `switch_active(..., lease_id, expected_epoch=0)` → 成功切到 B（epoch 1）。

**影响**：内部管理接口若直接调用 `switch_active` 可绕过 R3 的必需字段/时间格式/未知状态兼容门禁和验证审计；虽然当前未暴露 HTTP 端点，控制面契约仍应默认要求升级验证。

**建议**：对 role=candidate 的 target 强制要求 `upgrade_id` 且 state=verified（或提供显式 emergency 参数并留审计）。

### 4.3 P2-3 U0 备份证据仅凭调用方自述，未绑定真实备份包/账本

**位置**：`service/domain/upgrade.py:823-880`（`create_upgrade` 只检查 `integrity_ok is True` 与整数 `ledger_seq`，`sha256` 可为任意值；验收基准本身传入全零摘要）。

**影响**：升级创建前提（U0 已验证备份）可被伪造或使用与当前状态不一致的陈旧证据；无法证明升级前存在可恢复备份。建议接入 `RecoveryManager.verify_bundle` 的验证结果/摘要，或至少校验摘要格式与账本序号，并拒绝自述证据。

## 5. P3/文档与未验证项

1. **Schema v3→v4 迁移并非事务原子**：`service/storage/database.py:105-170` 通过多条 autocommit DDL 与 `executescript` 迁移，文档中“迁移在事务中完成”的描述不准确；中途崩溃可能留下部分迁移状态（当前未发现旧库数据损坏，但应补迁移中断测试/事务包裹）。
2. **M4 依赖锁 smoke 未导入新模块**：`tools/m4_dependency_lock.py` 复用 M3 的 `isolated_venv_smoke`，其 smoke import 不包含 `service.domain.upgrade`/`recovery`；建议扩展 smoke 覆盖 M4 新模块以证明仍为 stdlib-only。
3. **100k 基准与 R1–R7 为协议桩**：报告已如实标注 `real_hindsight_100k_verified=false` 与 `real_cross_version_verified=false`；100k 完成阶段是批量 SQL 模拟，真实 Hindsight/ONNX 与真实跨版本仍需后续验证。
4. **M3 冻结评测未在 M4 源码重跑**：`tools/eval_m3.py` 的 v4/shared 证据仍为 M3 验收源码指纹；M4 未改排序/门禁，但 `intelligent.py`/`governance.py` 有改动，如验收要求应重启隔离引擎重跑并更新报告。
5. **恢复后 FTS 修复依赖下次 `MemoryService.open` 的 sync 检查**：本次探针确认重新打开后 FTS 会修复；但 `restore_to_staging` 在关闭前没有显式重建 FTS/校验同步，建议恢复内显式校验，避免未来打开路径变化导致遗漏。

## 6. 需求核对（首轮复验状态；修复后见第 8 节）

| 要求 | 当前状态 |
|---|---|
| R1 切换/水位空洞/迟到写入/切回幂等 | 通过（合成桩）；resweep 死信修复缺口见 P2-1 |
| R2 候选中断不影响 A | 通过 |
| R3 不兼容新版阻止提升 | 通过验证流程；直接 switch 绕过见 P2-2 |
| R4 权限收紧/旧请求不返回失效数据 | API 并发路径通过；实时私有化历史泄露见 P1-4 |
| R5 来源策略重建与删除阻断 | 通过 |
| R6 资源耗尽暂停与生产不受影响 | 通过；死信恢复见 P2-1 |
| R7 恢复账本/权限/增量/失败关闭 | 基础失败关闭通过；漏账本/漏增量、幂等、撤销清理缺陷见 P1-1/P1-2/P1-3 |
| 清单/隔离/回退/备份/资源/重启睡眠 | 通过（含备份证据自述问题 P2-3） |
| 真实跨版本与真实 100k 重建 | 未验证（需验收决策/后续里程碑） |

## 7. 下一步

1. 修复 P1-1 → P1-4，并复验；重点新增漏账本/漏增量不得发布、恢复后幂等重放、恢复后撤销清理/对账、实时私有化历史接口回归。
2. 修复 P2-1 → P2-3，补 resweep 死信修复、强制升级验证、备份证据绑定测试。
3. 更新 M4 文档与证据（重新运行 `tools/m4_acceptance.py`、`tools/m4_dependency_lock.py`、全量测试与边界检查），确认源码指纹一致后再请求用户验收。

## 8. 修复与复验结果（2026-12-15）

已按 P1 → P2 → P3 完成修复，所有新增/更新回归测试与验收重跑通过。原始发现保留在第 3–5 节作为记录。

| 编号 | 修复内容 | 代码位置 | 回归证据 |
|---|---|---|---|
| P1-1 | `restore_to_staging` 强制要求当前账本与增量；缺少时分别返回 `ledger_required` / `increments_required` 且不写 `VERIFIED.json`；恢复关闭前显式校验/重建 FTS；备份 audit 游标改为读取备份快照文件 | `service/domain/recovery.py` | 测试 `test_restore_requires_current_ledger_and_increments`；验收 R7 `fail_closed_codes` 含 `ledger_required` / `increments_required` 且 `unverified_staging_open=false` |
| P1-2 | 增量导出/校验/应用携带受影响请求的 `idempotency` 行；恢复后原 key 重放返回原成功回执 | `service/domain/recovery.py` | 测试 `test_restore_preserves_idempotency_receipts`；验收 R7 `idempotency_rows=4`、`idempotency_replay_ok=true` |
| P1-3 | `revoke` 先写独立账本；账本重放支持 `revoke`；恢复快照将 deleted/revoked/private 映射标记 `deleted`；对账新增 `cleanup_missing` 未生成清理任务阻断 | `service/domain/governance.py`、`service/domain/recovery.py`、`service/domain/upgrade.py` | 测试 `test_restore_revoke_cleans_engine_projection`（恢复后 map deleted、materialize 生成 delete job、缺任务时 reconcile 不 ready） |
| P1-4 | 实时私有化将同一 memory 的全部历史修订置为 private | `service/domain/governance.py` | 测试 `test_live_privatise_hides_old_revision_from_limited_history`；验收 R4 `limited_history_status_after_privatise=404`、`limited_history_leaked=false` |
| P2-1 | `resweep_cleanup` 将 failed/dead_letter 清理任务重置为 pending（`cleanup_jobs_requeued`），并保留迟到写入新 sweep | `service/domain/upgrade.py` | 测试 `test_resweep_requeues_dead_letter_cleanup_and_unblocks_switch` |
| P2-2 | `switch_active` 强制 `upgrade_id` 且状态 `verified`；`_switch_tx` 对 candidate 目标阻止无升级 run 直接切换 | `service/domain/upgrade.py` | 测试 `test_direct_switch_without_upgrade_id_rejected`（跨版本 9.9.9 候选被 `upgrade_required` 阻止） |
| P2-3 | `create_upgrade` 通过 `RecoveryManager.verify_bundle` 独立校验真实备份包、sha256、ledger_seq、manifest_sha256、当前账本超集与 audit 游标 | `service/domain/upgrade.py` | 测试 `test_create_upgrade_rejects_fabricated_backup_evidence`；验收 helper/100k 基准均改用真实备份包 |
| P3-1 | v3→v4 迁移改为显式 `BEGIN IMMEDIATE` 单事务 + 语句拆分执行 + `foreign_key_check`，失败整体回滚 | `service/storage/database.py` | 测试 `test_v4_migration_rolls_back_schema_on_failure` |
| P3-2 | 隔离 venv smoke 扩展为导入 `service.domain.upgrade` / `recovery` | `tools/m3_dependency_lock.py`、`tools/m4_dependency_lock.py` | `hindsight-dependency-lock.json` 中 `smoke_import_ok=true` |
| P3-5 | 恢复关闭前校验 FTS 同步，不同步则重建，仍不同步则 `restore_failed` | `service/domain/recovery.py` | 测试/验收 R7 `deleted_fts_rows=0` 且恢复后检索可用 |
| P3-3/4 | 真实跨版本升级、真实 Hindsight/ONNX 100k 重建、M3 v4/shared 重跑仍为未验证项 | — | 报告中继续如实标注 `real_cross_version_verified=false`、`real_hindsight_100k_verified=false` |

### 8.1 复验证据

- 全量测试：`python3 -B -m unittest discover -s tests -q` → **315 tests OK**（M4 专项 23 项，新增 8 项回归测试覆盖 P1/P2/P3）。
- 验收重跑：`python3 -I -B tools/m4_acceptance.py --output m4/upgrade-recovery.json` → **9/9 场景通过 + benchmark ok**；R4 历史接口泄露 0；R7 缺账本/缺增量失败码正确、幂等重放通过；R7 恢复 5.87 ms；100k 治理面 5.087 s，`real_hindsight_100k_verified=false`。
- 依赖边界：`python3 -I -B tools/check_import_boundary.py --json` → `ok=true`（39 文件，0 违规）。
- 依赖锁：`python3 -I -B tools/m4_dependency_lock.py` → 40 运行时源码文件，stdlib-only，隔离 smoke 导入 M4 模块成功，隔离引擎 196 包只读；`source_lock_sha256 = 9d12c0713699efdf41e217c5767e13f58da47c27cdbe9cabe50223437fec25a2`，与 `m4/upgrade-recovery.json` 一致。
- 约束复核：仅使用合成数据与临时目录/loopback；未读写真实 BATON、`~/.agent-baton`、真实记忆/凭据/日志；未改冻结 `eval/v4`、`eval/shared`；未安装依赖；未 commit/push。

## 9. 第二轮独立复验（2026-12-15）

第一轮修复的 P1/P2/P3 主路径均已生效，315 项测试、9/9 验收场景与依赖锁指纹一致；但再次独立探测发现 **1 项 P1、1 项 P2 残留**，均可用合成数据在临时目录复现。

### 9.1 P1-5 私有化后重新公开的确认状态在恢复时被账本重放覆盖为私有，且引擎不会索引

**位置**：`service/domain/governance.py:618-625`（`_apply_ledger_entry` 的 `privatize` 分支无条件 `UPDATE revisions SET visibility='private' WHERE memory_id=?` 并删除该 memory 全部投影映射）；`service/domain/recovery.py:673-677`（恢复流程依次 replay 账本 → 应用增量 → 再 replay 一次账本）。

**复现**（合成数据）：

```text
1) 创建 public rev1 "alpha original secret"；
2) 备份 bundle；
3) set_visibility(private, expected_revision=1) -> rev2 private；
4) set_visibility(public, expected_revision=2) -> rev3 public；
   live = get_memory => status=ok, visibility=public, text 保留
5) export_increments(base=备份游标)；
6) restore_to_staging(bundle, ledger_path=当前账本, increments=增量)
   => verified=True, ledger_replayed=2
   restored get_memory => status=ok, visibility=private
   restored revisions => rev1/rev2/rev3 全部 private（rev3 active）
   materialize(target=hindsight-primary) => 仅生成 rev1 delete_document 任务；
                                             active rev3 无 index_revision 任务，无 public 映射
```

**影响**：备份后“先私有化、后重新公开”是合法的确认权限变更；恢复后却被旧账本的 `privatize` 条目再次无条件覆盖为私有，当前公开修订不再进入引擎索引，重启后公开检索/共享视图缺失该记忆。恢复仍返回 `verified=true`，违反 R7“有效增量与权限变化重放后与确认状态一致”。公开内容变为私有虽非隐私泄露，但属于已确认权限状态静默丢失与可用性回归，阻断验收。

**最小修复方向**：
1. 对 `privatize` 账本重放按条目序号/修订范围生效，不得覆盖在该条目之后由增量确认的公开修订（例如只影响 `revision <= entry.revision`，并保留增量中更高 revision 的 visibility/status）；或把“取消私有化/重新公开”也作为独立账本事件并严格按 ledger 顺序与增量合并。
2. 删除投影映射同样应按受影响修订/版本范围处理，不能删除后续增量产生的公开修订映射；恢复后验证 active public revision 能生成 `index_revision` 任务。
3. 新增回归：备份 → 私有化 → 重新公开 → 带当前账本+增量恢复，断言 restored visibility=public、rev3 active/public、`materialize` 生成 rev3 索引任务；同时覆盖备份在私有化之后、之后重新公开的场景。

### 9.2 P2-4 增量新鲜度仍无法证明：陈旧/空增量恢复仍标记 verified 并静默丢失后续确认写入

**位置**：`service/domain/recovery.py:662-677`（只检查 `increments is not None`，增量 `base_audit_rowid` 与恢复库当前游标一致即可；不校验增量 `final_audit_rowid` 是否覆盖源端最新已确认状态）。

**复现**（合成数据）：

```text
1) 创建记忆并备份 bundle；
2) 在备份后立刻 export_increments(since=bundle_cursor) 得到空增量（final=base）；
3) 之后 create 新记忆 "write after stale increment"（已确认 201）；
4) 用第 2 步的旧空增量 restore_to_staging(bundle, ledger, increments=旧增量)
   => verified=True；restored get_memory(新记忆) => status=empty
```

**影响**：第一轮修复强制要求显式增量后，“完全不传增量”会失败关闭，但传入导出时刻早于后续写入的合法旧增量仍会在 `verified=true` 下静默回退该写入。若验收要求 R7“有效增量”必须证明覆盖当前确认状态，则需要额外的新鲜度证明；若设计上允许运维选择任意历史恢复点，则应在文档/接口中明确“增量即所选恢复点”并禁止称其为当前状态验证。

**建议**：明确恢复点契约；如需失败关闭，增加由源端当前状态提供的不可混淆游标/摘要证明（例如要求与当前账本/源 audit 游标匹配的 `expected_final_audit_rowid` 或恢复协调器序列化证明），并在缺失/不匹配时保持关闭；或明确记录该限制并调整验收口径。

### 9.3 第二轮复验核对结果

| 检查项 | 结果 |
|---|---|
| M4 专项测试 | 23 tests OK |
| 全量测试 | 315 tests OK |
| M4 合成验收 | 9/9 场景 + benchmark ok；`source_lock_sha256 = 9d12c0713699efdf41e217c5767e13f58da47c27cdbe9cabe50223437fec25a2`，依赖锁/验收/当前源码指纹一致 |
| 首轮 P1/P2 主路径 | P1-1/P1-2/P1-3/P1-4、P2-1/P2-2/P2-3 复现均通过；保留第 8 节证据 |
| 新发现 | P1-5 权限重新公开恢复状态错误（P1）；P2-4 增量新鲜度不可证明（P2） |
| 当前结论 | **暂不建议验收，待修复 P1-5 与明确/修复 P2-4 后复验** |


## 10. 第二轮发现修复与复验结果（2026-12-15）

已按 P1 → P2 顺序修复第 9 节两项发现，全部回归与验收重跑通过；第 9 节保留修复前复现记录。

| 编号 | 修复内容 | 代码位置 | 回归证据 |
|---|---|---|---|
| P1-5 | `_apply_ledger_entry` 的 `privatize` 分支按账本条目 `revision` 边界生效：仅更新 `revision <= entry.revision` 的修订为 private，仅删除该范围的 `projection_map`；若恢复库当前修订已高于该条目（后续增量确认了重新公开），跳过 FTS 移除与权限变化事件，保留高版本公开 visibility/status、FTS 与投影清理能力 | `service/domain/governance.py` | 新增测试 `test_restore_preserves_republish_after_privatise`（备份在私有化前）与 `test_restore_preserves_republish_when_backup_after_privatise`（备份在私有化后）：restored `visibility=public`、rev1/rev2 private superseded、rev3 public active、FTS/材料化生成 rev3 `index_revision` 任务 |
| P2-4 | 恢复强制要求调用方提供源端当前 audit 游标证明 `expected_final_audit_rowid`；缺失返回 `source_cursor_required` 且不写 `VERIFIED.json`；`apply_increments` 校验增量 `final_audit_rowid` 必须等于该游标，否则在事务提交前返回 `increment_stale`，防止陈旧/空增量静默丢失备份后的确认写入 | `service/domain/recovery.py` | 新增测试 `test_restore_rejects_stale_increments_missing_post_backup_write`（旧空增量被拒、新导出增量恢复后续写入）与 `test_restore_requires_current_ledger_and_increments`（缺源游标证明被拒）；验收 R7 `fail_closed_codes` 新增 `stale_increments=increment_stale`、`missing_source_cursor=source_cursor_required`，且 `unverified_staging_open=false` |

### 10.1 复验证据

- 全量测试：`python3 -B -m unittest discover -s tests -q` → **318 tests OK**（M4 专项 **26 tests OK**，新增 3 项 P1-5/P2-4 回归）。
- 验收重跑：`python3 -I -B tools/m4_acceptance.py --output m4/upgrade-recovery.json` → **9/9 场景通过 + benchmark ok**；R7 恢复 6.54 ms、幂等重放通过、陈旧增量/缺源游标证明均失败关闭；100k 治理面 4.962 s，`real_hindsight_100k_verified=false`、`real_cross_version_verified=false`。
- 依赖边界：`python3 -I -B tools/check_import_boundary.py --json` → `ok=true`（39 文件，0 违规）。
- 依赖锁：`python3 -I -B tools/m4_dependency_lock.py` → 40 个运行期源码文件，stdlib-only，隔离引擎 196 包只读，`smoke_import_ok=true`；`source_lock_sha256 = 3bc8305165c11b3e16e85928ab450e26ae474c7e3b43ff76876c11c14ddaecd7`，与 `m4/upgrade-recovery.json` 一致。
- 约束复核：仅使用合成数据、临时目录与 loopback；未读写真实 BATON、`~/.agent-baton`、真实记忆/凭据/日志；未修改冻结 `eval/v4`、`eval/shared`；未安装依赖；未修改生产 BATON；未 commit/push。
- 当前结论：第 9 节 P1-5/P2-4 均已关闭；用户已于 2026-12-15 确认验收 M4。


## 11. 第三轮独立复验（验收复核，2026-12-15）

本轮仅以合成数据、临时目录和 loopback 独立复验，不修改运行时代码；范围覆盖 M4 验收交付物、P1-5/P2-4 关闭证据以及 P1-1–P1-4、P2-1–P2-3 回归。

### 11.1 自动化与交付物核对

| 检查项 | 独立复跑结果 | 证据/说明 |
|---|---|---|
| 全量测试 | **318 tests OK** | `python3 -B -m unittest discover -s tests -q` |
| M4 专项测试 | **26 tests OK** | `python3 -B -m unittest tests.test_m4_upgrade_recovery -q` |
| M4 合成验收 | **9/9 场景通过 + benchmark ok** | 独立输出到临时文件：`m4_acceptance.py --output <tmp>`；R7 `fail_closed_codes` 含 `stale_increments=increment_stale`、`missing_source_cursor=source_cursor_required`，`unverified_staging_open=false` |
| 100k 合成基准 | **通过**（独立复跑治理面 5.221 s；存档报告 4.962 s） | 均为协议桩/批量 SQL 模拟，`real_hindsight_100k_verified=false` 保持如实标注 |
| 导入边界 | **ok=true**（39 文件，0 违规） | `python3 -I -B tools/check_import_boundary.py --json` |
| 依赖锁与源码指纹 | **40 文件，stdlib-only，smoke=true，196 引擎包只读**；`source_lock_sha256 = 3bc8305165c11b3e16e85928ab450e26ae474c7e3b43ff76876c11c14ddaecd7` | 独立输出到临时文件，与 `m4/hindsight-dependency-lock.json`、`m4/upgrade-recovery.json` 一致 |
| 文档与状态 | 第 10 节修复记录、M4 设计文档、README 与证据文件一致 | 真实跨版本、真实引擎 100k、M3 冻结评测未重跑仍明确列为未验证项 |

### 11.2 针对残余问题的独立探针

1. **P1-5 关闭验证**：独立构造并恢复以下合成场景——
   - 备份在私有化前 → 私有化 → 重新公开；
   - 备份在私有化后 → 重新公开；
   - 私有化 → 重新公开 → 修订正文（rev4）；
   - 私有化 → 重新公开 → 再次私有化（rev4 private）；
   - 私有化 → 重新公开后再备份（账本仍含旧 `privatize`）并用空增量恢复。
   - 发现：备份在私有化前/后以及后续修订场景中，restored `visibility=public`、历史 `rev1/rev2=private`、当前公开修订 active/public、`revision_fts` 仅含当前公开修订，`materialize` 生成当前修订 `index_revision` 任务（并有旧版本 `delete_document` 清理）；再次私有化保持全部私有且无 FTS；备份在重新公开之后用空增量恢复仍保持 public，未被旧账本覆盖。删除/撤销终态仍 `empty/memory_deleted` / `memory_revoked`，FTS 0，均生成清理任务（撤销正文保留按 M1 治理语义由 `delete` 清除）。
2. **P2-4 关闭验证**：备份后导出空/陈旧增量，随后新增确认写入，使用源端当前 audit 游标调用恢复 → `increment_stale` 且无 `VERIFIED.json`；导出到源端当前游标但省略 `expected_final_audit_rowid` → `source_cursor_required` 且无 `VERIFIED.json`；传入 `True`、`-1`、`"5"`、`1.0` 等非法游标 → `invalid_cursor` 且无 `VERIFIED.json`；重新导出到当前游标的增量可成功验证并恢复后续写入。
3. **恢复证据回归**：验收 R7 与全量测试覆盖缺当前账本/缺增量/篡改账本/损坏包/篡改增量链/错误 base/未验证发布/幂等重放/撤销清理/实时私有化历史收紧/resweep 死信/候选强制验证/备份证据校验/迁移事务回滚，均通过。

### 11.3 限制与结论

- `expected_final_audit_rowid` 是调用方从源端当前状态（同一序列化边界）获取并传入的恢复点证明；隔离恢复无法自行读取源端在线状态。文档已明确该契约，满足第 9.2 节给出的失败关闭修复方向；调用方传错游标属于调用方契约违反，不属于静默接受陈旧增量的缺陷。
- 真实跨版本升级、真实 Hindsight/ONNX 100k 重建与 M4 源码上的 M3 v4/shared 评测重跑仍为未验证项（原报告已明确标注，非本轮新增代码缺陷），需后续单独授权/里程碑覆盖。
- **结论：未发现新增 P1/P2 阻断项；P1-5 与 P2-4 已关闭，M4 交付物与合成验收证据一致，建议用户验收。**

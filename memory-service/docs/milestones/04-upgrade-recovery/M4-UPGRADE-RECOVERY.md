# M4 升级与恢复（M4-UPGRADE-RECOVERY）

**状态**：两轮独立复验发现的 P1/P2/P3 已全部修复并通过回归复验（合成范围）；用户已于 2026-12-15 确认验收（未 commit/push）。  
**日期**：2026-12-15  
**范围**：版本清单、独立引擎目标代次、升级切换与服务回退、备份恢复与增量重放、资源保护、服务中断/重启/睡眠唤醒恢复、100k 重建基准与依赖锁。  
**真实数据**：未触碰 `~/.agent-baton`、生产 BATON、真实记忆、凭据或日志；所有演练均为合成数据、临时 `MEMORY_HOME` 与 loopback。

## 1. 核心结论

> [!important]
> M4 把“升级/恢复”做成可验证、失败关闭的控制面：治理库仍是唯一权威；只有通过清单校验、兼容探针、水位追平与对账的候选目标才能接管路由；恢复必须在隔离 staging 中先验证包、重放删除账本、应用增量并通过校验标记后才允许发布。

- **默认关闭**：跨版本升级默认关闭，只有发布清单显式标注 `validation.cross_version_approved: true` 且满足其他提升条件时才允许创建跨版本升级；LLM 抽取、观察、Reflect、私有语义索引继续保持关闭。
- **同版双实例与真实跨版区分**：本次演练的是同版 Hindsight 1.3.2 的 A/B 双实例协议桩；真实跨版本升级因未批准/未安装候选版本而**未验证**，报告明确记录 `real_cross_version_verified: false`。
- **不新增依赖**：运行期仍为 Python 标准库；M4 未安装任何包或模型，隔离 Hindsight venv/ONNX 资产只读复用。
- **服务回退有前提**：回退/切换前要求目标水位 `caught_up`、当前代无未完成/失败投影任务与清理任务、且对账 `ready`；路由 epoch 每次切换/回退递增，旧请求与权限收紧通过 `409 stale_route` 保护。

## 2. 架构与数据模型

### 2.1 Schema v4

实现：`service/storage/schema.sql`、`service/storage/database.py`。

- `projection_map` 主键扩展为 `(memory_id, revision, engine, target_id)`，记录每个目标独立的 bank/document/status/索引时间，支持多目标并存与旧目标清理。
- `engine_targets` 增加 `status`、`release_id`、`role`、`storage_id`、`endpoint_id`、`data_policy_json`、`created_at`。
- `projection_jobs` 增加 `source_event_id`，用于删除/清理事件与任务关联及水位阻断。
- 新增表：`release_manifests`（发布清单与规范化摘要）、`engine_routing`（全局路由与单调 epoch）、`target_watermarks`（每目标 baseline/重建/水位）、`upgrade_runs`（升级状态机与审计详情）、`upgrade_leases`（控制面租约）。
- 迁移在单个 `BEGIN IMMEDIATE` 事务中完成 v3 → v4 重建、补列、索引与 `_post_migrate_v4` baseline 补齐，失败整体回滚（不再使用会隐式提交的 `executescript`）；迁移提交前执行 `PRAGMA foreign_key_check`。

### 2.2 发布清单与隔离目标

实现：`service/domain/upgrade.py`。

- `validate_manifest` 校验 `release_id`、`engine`、`upstream_version`、`upstream_commit`、`artifact_sha256`、`adapter_contract`、`models`、`created_at`；拒绝凭据字段、正文内容、绝对路径、文件 URL 与 `site-packages`。
- `register_release` 对同一 `release_id` 的不同内容返回 `release_conflict`；清单以规范化 JSON 的 SHA-256 记录于 `release_manifests.manifest_sha256`，切换前重新校验存储清单完整性。
- `attach_target` / `register_candidate` 强制候选与基线 target、`storage_id`、`endpoint_id` 隔离；候选默认 `baseline_complete = 0`，不能直接服务生产读。
- `create_upgrade` 先通过 `RecoveryManager.verify_bundle` 独立校验备份包（要求 `bundle_path`，核对 `sha256`/`ledger_seq`/`manifest_sha256`、当前账本超集关系与 audit 游标），再校验跨版本审批并注册候选；跨版本未审批返回 `cross_version_not_approved`；自述/伪造/陈旧备份证据返回 `backup_required`。详情记录 `upgrade_kind`、清单摘要、已验证备份摘要与最大延迟回归阈值。
- `switch_active` 强制要求 `upgrade_id` 且升级状态为 `verified`；`_switch_tx` 对 `role=candidate` 目标二次阻止无升级 run 的直接切换，防止绕过兼容探针与验证审计。

### 2.3 水位、对账与兼容提升

- **水位** `_watermark_tx`：从 `baseline_seq` 沿 outbox rowid 连续扫描，要求 `delivery(event, target) = done` 且不存在阻塞任务（同一 `event_id` 或 `source_event_id` 的 pending/in_flight/failed/dead_letter）。重建代次要求 `rebuild:*` / `rebuild_cleanup:*` 任务全部结束才视为 baseline 完成。返回 `pending_jobs`、`in_flight_jobs`、`failed_jobs`、`dead_letter_jobs`、`cleanup_pending` 与 `caught_up`。
- **对账** `_reconcile_tx`：从授权治理库计算期望的公共有效修订集合与来源策略过滤结果，对照目标 `projection_map` 与当前 generation 的 `projection_jobs`，报告 missing、mismatch（bank/document/job_missing/content_hash/source）、stale_live、pending/failed/cleanup、`cleanup_missing`（被删除/撤销/私有化映射缺少清理任务）、未知操作与权限变更计数，并输出授权/目标摘要。
- **兼容探针** `check_compatibility`：缺少必需字段、协议/版本不一致、时间格式变化、必需能力不为 true、未知或缺少必需任务状态等均返回错误；`verify_candidate` 通过后才进入 `verified`。
- **资源保护** `assess_resources`：预算耗尽、模型不可用、磁盘低、候选积压触发保护；只暂停候选/非活动目标，活动目标禁止暂停（`cannot_pause_active`），暂停目标 claim 返回 `target_paused`。
- **升级状态机**：`prepared → built → verified → switched → rolled_back`，验证/对账失败进入 `blocked`；状态与审计事务提交。

### 2.4 多目标投影与清理

实现：`service/domain/projection.py`。

- `ProjectionSync(service, target_id=...)` 为每目标维护独立 delivery、任务与映射；claim/heartbeat/complete/fail 绑定目标、generation 与租约。
- `_finalize_event` 只有在全部非 retired 目标均已 delivery done 时才关闭 outbox；`full_rebuild(source_filter=...)` 支持按来源策略跳过未批准记录（映射标记 `skipped` / `source_policy_excluded`）。
- `UpgradeController.resweep_cleanup` 对已删除/撤销/私有化但映射为 deleted 的行重新生成幂等 `delete_document` 清理任务；若存在 failed/dead_letter 清理任务则重置为 pending（`cleanup_jobs_requeued`），避免旧失败任务永久卡住水位/切换，并继续支持迟到旧写入的重新清理。
- M4 保持 M3 的迟到完成拒绝、旧 generation 拒绝、清理幂等 404 成功等约束。

### 2.5 备份恢复与增量重放

实现：`service/domain/recovery.py`。

- **备份包**：`manifest.json`（备份摘要/字节、schema 版本、账本序号与头哈希、完成到的 audit rowid；audit 游标直接读取备份快照文件，避免并发写入导致游标超出备份）、`manifest.sha256`、`governance.sqlite3`、`deletion-ledger.jsonl`、`deletion-ledger.jsonl.head`。
- **校验**：`verify_bundle` 检查文件齐全、清单摘要、SQLite 完整性与必需表、账本校验、账本序号/头哈希与清单一致；`inspect_database_file` 只读打开。
- **隔离恢复**：`restore_to_staging` 要求 staging 为空，并强制提供当前账本、增量与源端当前 audit 游标证明（`ledger_path` / `increments` / `expected_final_audit_rowid`；缺失时分别返回 `ledger_required` / `increments_required` / `source_cursor_required`，不写 `VERIFIED.json`）；当前账本必须是备份账本的合法超集。复制后先 `replay_deletion_ledger()`，再应用哈希链增量（快照 + 审计行 + 变更请求的 `idempotency` 回执），再重放删除/撤销/私有化账本确保隐私意图优先；增量要求 `base_audit_rowid` 与恢复库当前 audit 游标一致，最终游标匹配 `final_audit_rowid` 且等于调用方提供的源端当前游标（不匹配返回 `increment_stale`，防止陈旧或空增量静默丢失备份后的确认写入），链头与 payload 摘要校验失败则拒绝。恢复关闭前显式校验/重建 FTS 同步。
- **幂等与清理一致性**：增量携带受影响请求的 `idempotency` 行，恢复后原 key 重放 create/revise/delete/visibility 返回原成功回执（`replayed=true`）而非 409/404；`revoke` 与 delete/privatize 一样先写独立账本，恢复快照会把 deleted/revoked/private 映射标记为 `deleted`，使 `materialize` 生成 `delete_document` 清理任务。
- **失败关闭**：任一步失败写 `FAILED.json` 且不写 `VERIFIED.json`；`publish_restored` 要求 `VERIFIED.json`、恢复库摘要匹配且账本校验通过，目标目录为空时才 `os.replace` 发布。
- **账本重放与恢复事件**：`governance.py` 的账本重放对 delete 清空修订/claim 正文、移除 FTS/索引并标记映射删除；对 revoke 标记撤销、移除 FTS/投影并写入 `memory.revoked`；对 privatize 按条目 `revision` 边界生效（仅将 `revision <= entry.revision` 的历史修订与投影映射置为 private/deleted），不会覆盖其后由增量确认的更高公开修订，若当前修订已高于该私有化条目则跳过 FTS 移除与权限事件；恢复增量后入队 `recovery: true` 投影事件供目标重新同步。实时 `set_visibility(private)` 同样将同一 memory 的所有历史修订置为 private，受限查看者历史接口不再泄露旧公开修订。

### 2.6 API 路由代次守卫与并发权限保护

实现：`service/api/app.py`、`service/retrieval/intelligent.py`。

- 非 internal 请求在认证后检查请求头 `X-Route-Epoch`（若提供且不匹配当前 epoch → `409 stale_route`）。
- 请求处理期间记录路由 `(active_target, epoch)` 与账本序号；dispatch 结束后若路由变化，或读请求期间账本序号变化，返回 `409 stale_route`，响应体不包含旧数据；成功响应附加 `X-Route-Epoch` 与 `X-Active-Target`。
- `/v1/status` 保持冻结 `STATUS_RESPONSE` schema 不变（不新增 route 字段，避免破坏兼容契约）。
- `IntelligentRetriever` 在语义/混合引擎调用释放 API 锁之后重新读取治理库有效记录，防止并发私有化/撤销/删除在引擎调用期间返回旧内容。

## 3. 验收证据

生成命令：

```bash
python3 -I -B tools/m4_dependency_lock.py
python3 -I -B tools/m4_acceptance.py --output m4/upgrade-recovery.json
python3 -B -m unittest discover -s tests -q
python3 -I -B tools/check_import_boundary.py --json
```

| 项目 | 结果 | 证据 |
|---|---|---|
| 合成验收场景 | **9/9 通过**，含 R1–R7、清单隔离与重启/睡眠 | `m4/upgrade-recovery.json` |
| 100k 重建基准 | **通过** | `m4/upgrade-recovery.json` → `benchmark_100k_rebuild` |
| 单元测试 | **318 项通过**（含 26 项 M4 测试） | `python3 -B -m unittest discover -s tests -q` |
| 依赖边界 | **0 违规**（39 文件） | `python3 -I -B tools/check_import_boundary.py --json` |
| 依赖锁 | **40 个运行期源码文件**，stdlib-only，隔离引擎 196 包只读记录 | `m4/hindsight-dependency-lock.json` |
| 源码指纹 | `source_lock_sha256 = 3bc8305165c11b3e16e85928ab450e26ae474c7e3b43ff76876c11c14ddaecd7` | 依赖锁与验收报告一致；隔离 smoke 已导入 M4 upgrade/recovery 模块 |

### 3.1 R1–R7 演练摘要

| 编号 | 场景 | 结果与关键观测 |
|---|---|---|
| R1 | 切换后新写入与撤销、水位空洞、迟到旧写入、重试与回退 | X/Y 初始索引完成；切换 B（epoch 1）后暂停 A，写入 X 第 2 版、删除 Y、新增 Z（outbox seq 3/4/5）；仅查询治理库时 X 显示第 2 版、Y `empty`、Z 可读；A 仅完成 101/103 而 102 删除 Y 仍在处理时水位 `applied_seq=3 < head=5`、`caught_up=false`，回退被 `watermark_not_caught_up` 阻止；租约过期后完成清理，水位追平；模拟迟到 Y 旧文档后 `resweep_cleanup` 建 1 个清理任务并删除，检索/快照/上下文均无泄露；对账 `ready=true`（3/3），回退 A（epoch 2），Z 原幂等键重放 `replayed=true` 且仅 1 条；切换 0.29 ms、回退 0.49 ms、场景总 1231.05 ms（含 1.15 s 租约等待）。 |
| R2 | 候选 B 迁移中断 | B retain 失败 1 个任务并进入 failed，B 写入 0 文档；A 文档、A 响应（忽略 request_id）、路由均不变；中断期间新业务写入成功并由 A 索引。 |
| R3 | 新版缺字段/改时间格式/未知任务状态 | 三类探针均 `verification_failed`，run 进入 `blocked`；切换被 `invalid_upgrade_state` 拒绝，活动目标仍为 A（epoch 0）；旧协议消费者词法搜索与 `/v1/status` 均 200。 |
| R4 | 切换时旧请求与权限收紧 | 旧 hybrid 搜索在引擎调用中被切换，返回 `409 stale_route` 且无原文泄露；另一次旧请求期间将 α 私有化，同样 `409 stale_route` 无泄露；受限视图重试 `200` 且无泄露；私有化后受限历史接口返回 `404` 且无泄露。 |
| R5 | 清空候选索引重建、来源覆盖、删除阻断 | 批准策略 `approved_source_types=["import"]`：仅 import 来源发送（1 job/1 命中），human 来源被跳过且未重发；清空候选文档/map/jobs 后重建仍仅 1 个批准记录；删除批准记忆后候选文档清空，recall 0 命中。 |
| R6 | 资源耗尽/模型不可用/磁盘低/候选积压 | 四类原因全部触发并暂停候选；候选 claim 返回 `target_paused`；活动目标不可暂停；暂停期间 loopback HTTP 生产搜索 10/10 200、写入 201、状态 200，搜索 P95 1.25 ms、写入 0.91 ms；恢复候选成功。 |
| R7 | 隔离恢复旧备份 + 删除清单/权限/增量重放 | 备份后修订 α、删除 β、新增 γ、私有化 α；恢复 staging 重放账本 4 次并应用 3 条增量（含 4 条 idempotency 回执）；β 状态 `empty`、修订正文 0 字符、FTS 0 行；α 私有，γ 保留；发布后重放 γ 创建（201）与 β 删除（200）均 `replayed=true`；篡改账本/损坏包/缺当前账本/缺增量/陈旧增量/缺源游标证明/未验证发布分别失败关闭为 `ledger_rejected` / `bundle_rejected` / `ledger_required` / `increments_required` / `increment_stale` / `source_cursor_required` / `restore_not_verified`，无 `VERIFIED.json`；恢复耗时 6.54 ms。新增单测覆盖“备份→私有化→重新公开”在备份早于/晚于私有化两种情况下均恢复 public 并生成 rev3 索引任务。 |
| — | 清单与隔离 | 冲突清单拒绝、非法路径/凭据/正文清单拒绝、候选与基线 storage 隔离强制、跨版本未批准拒绝、候选 baseline 未完成。 |
| — | 服务中断/重启/睡眠唤醒 | 关闭并重新打开服务耗时 1.63 ms；已确认写入保留、删除状态保留、删除幂等重放成功；模拟时钟前进 3600s 后过期租约被回收，attempt 变为 2，睡眠前写入可见。 |

### 3.2 100k 合成重建基准

- 合成数据：100,000 条 synthetic memories/revisions/sources，临时 `MEMORY_HOME`。
- 治理库与控制面：seed 1184.30 ms；候选重建任务生成 2700.13 ms（100,000 jobs）；并行完成阶段以批量 SQLite 更新模拟 840.51 ms；reconcile + watermark 1421.02 ms；治理面合计 **4.962 s**，显著低于 3.65 小时（13140 s）RTO 基线与 3600 s 并行/热数据目标。
- 协议桩 Worker 吞吐样本：200 个任务通过 loopback 服务与 stub 引擎完成，761.65 jobs/s；按 4 Worker 线性外推 100k 约 32.82 s。
- **声明**：100k 完成阶段是 SQLite 批量模拟，不包含真实 Hindsight/ONNX 的计算与网络耗时；`real_hindsight_100k_verified = false`。真实引擎历史 M3 单版评测见 `m3/v4-eval.json`。

## 4. 未覆盖项与限制

1. **真实跨版本升级未验证**：当前没有获批的新版本候选制品/模型；M4 仅验证同版本双实例隔离、清单/探针/阻断与路由切换。跨版本提升在未显式审批的清单下继续被拒绝；后续需按 `docs/runbooks/hindsight-upgrade.md` 用真实新版制品重跑 R1–R7 及质量对比。
2. **R1–R7 与 100k 使用本地协议桩**：不是官方 Hindsight 1.3.2 实测；官方 1.3.2 的契约/质量证据仍为 M3 冻结评测。M4 源指纹变化后未重跑 `tools/eval_m3.py`（v4/shared）——M4 未改检索排序与证据门禁，且需要单独启动隔离引擎；如验收要求，应恢复隔离引擎后重跑并更新报告。
3. **迟到旧写入依赖清理动作**：`resweep_cleanup` 提供显式重新清理；切换/回退前的水位与对账会阻断未完成的清理任务，但系统不会凭空知道外部旧 Worker 已写入垃圾文档，实际运维需在恢复/回退流程调用 sweep 或等价巡检。
4. **M3 历史报告为冻结快照**：`m3/*.json` 记录 M3 验收时源码指纹 `62071701…`；M4 新增/修改运行时代码后当前源码指纹为 `3bc83051…`，M4 的依赖锁与验收报告使用当前指纹。M4 回归由 318 项全量测试覆盖。
5. **修复覆盖**：两轮独立复验发现的 5 项 P1（含 P1-5 私有化后重新公开恢复）、4 项 P2（含 P2-4 增量新鲜度游标证明）与迁移事务/依赖锁 smoke/FTS 同步 P3 已修复并通过专项测试；真实跨版本升级、真实引擎 100k 重建与 M3 冻结评测重跑仍为未验证项，需验收决策。

## 5. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-15 | 初始 M4 升级与恢复实现、Schema v4、`m4_acceptance.py`、`m4_dependency_lock.py` 与合成验收证据 |
| 2026-12-15 | 按独立复验 P1→P2→P3 修复：恢复强制账本/增量证明、增量携带幂等回执、撤销入账本与恢复清理、实时私有化历史收紧、resweep 死信重置、候选切换强制验证、备份证据独立校验、迁移事务化、M4 smoke 导入、FTS 同步校验；315 项测试与 9/9 验收复验通过 |
| 2026-12-15 | 用户确认验收 M4（第三轮独立复验无新增阻断项） |
| 2026-12-15 | 第二轮复验 P1-5/P2-4 修复：privatize 账本重放按 revision 边界生效并保留后续重新公开修订/映射/索引任务；恢复强制 `expected_final_audit_rowid` 源游标证明并拒绝陈旧/空增量（`increment_stale`/`source_cursor_required`）；318 项测试（26 项 M4）、9/9 验收与依赖锁复验通过，源码指纹 `3bc8305165c11b3e16e85928ab450e26ae474c7e3b43ff76876c11c14ddaecd7` |

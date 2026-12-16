# M5b 最终独立验收复核

**复核日期**：2026-12-15  
**复核对象**：`P1-5`（服务启动账本重放）与 `P2-1`（快照路径中间目录符号链接）修复后的 M5b 实现、文档与证据  
**复核结论**：**通过，建议用户验收 M5b**。**用户验收**：2026-12-15 用户确认接受 M5b。未发现新增 P1/P2 阻断项；此前独立审查的 P1/P2 及第二轮复验的 P1-5/P2-1 残留均已复验通过。下列 P3/观察项与 M6 前置条件保持非阻断跟踪。  
**约束遵守**：仅使用合成数据、临时目录与 loopback 隔离服务；未读取或写入 `~/.agent-baton`、真实记忆、凭据、生产 BATON 或日志；未修改运行时代码、`m0/`、`eval/`、`m5a/baton-dev-copy/` 或生产状态；未 commit/push。

## 1. 结论摘要

| 复核项 | 结果 | 依据 |
|---|---|---|
| P1-5 服务启动账本一致性 | 通过 | 账本已落盘、数据库未提交的模拟崩溃重启后，delete/revoke/privatize 均不再公开暴露；重复重启幂等；回退一致失败关闭并在反映后隐藏 |
| P2-1 快照符号链接边界 | 通过 | 文件级与中间目录符号链接均返回 `snapshot_corrupt` |
| 既有 P1/P2 修复 | 通过 | 复跑独立探针全部通过（P1-1、P1-2、P1-3、P1-4、P2-2、P2-3、P2-4、P2-5） |
| 自动化回归 | 通过 | M5b 20 项通过；全套 342 项通过；M5a 8/8；导入边界 49 文件 0 违规 |
| 合成演练 | 通过 | 临时输出重跑 13/13 场景 `ok=true`；仓库证据 `13/13`，约 2.07 秒、峰值 3,654,141 字节 |
| 文档与证据 | 基本一致 | 设计、维护窗口清单、验收说明与演练证据齐全；存在一处非阻断的磁盘峰值四舍五入描述差异（见 §4.7） |

## 2. 复核基线与证据

| 检查 | 结果 |
|---|---|
| `python3 -B -m unittest tests.test_m5b_migration -q` | `Ran 20 tests ... OK` |
| `python3 -B -m unittest discover -s tests -q` | `Ran 342 tests ... OK` |
| `python3 -I -B tools/m5b_acceptance.py --out /tmp/m5b-final-rehearsal.json` | `ok=true`，13/13 场景全部 `ok=true`，`total_duration_ms=1973.92`，`peak_space_bytes=3654145` |
| 仓库证据 `m5b/migration-rehearsal.json` | `ok=true`，13/13 场景全部 `ok=true`，`total_duration_ms=2070.04`，`space.peak_bytes=3654141`（3.485 MiB） |
| `python3 -I -B tools/check_import_boundary.py --json` | `{"ok": true, "files_scanned": 49, "violations": []}` |
| `python3 -I -B tools/m5a_acceptance.py --output /tmp/m5a-final-integration.json` | `ok=true`，8/8 场景通过，与 `m5a/baton-integration.json` 场景结果一致 |
| 独立探针 `/tmp/m5b_reaccept_probe.py`、`/tmp/m5b_reaccept_focus.py` | 全部 PASS，覆盖既有 P1/P2、账本领先崩溃重启三类操作与中间目录符号链接 |

两次演练的差异仅在 `generated_at`、步骤耗时与少量字节统计；全部场景结果均为通过。

## 3. 重点修复复核

### 3.1 P1-5 服务启动账本重放

- 代码复核：`service/domain/governance.py:69` 的 `startup()` 在数据库完整性与账本哈希链校验通过后调用 `_replay_ledger_entries()`；`_ledger_entry_reflected()`（`:594`）保守判断账本意图是否已完整反映到数据库，未反映的条目在事务内重放；未知动作或缺失 `memory_id` 抛出 `DependencyUnavailable` 失败关闭；重复启动不会重复增加 `projection_version` 或发件箱记录（`:685`）。
- 回归测试复核：`tests/test_m5b_migration.py::WindowAndFallbackTests.test_fallback_ledger_auth_and_time_boundaries` 对 delete/revoke/privatize 分别构造账本领先数据库的副本，断言回退先失败关闭、`MemoryService.open` 重启后状态反映、第二次重启幂等、回退不再返回 `k_future`。
- 独立探针复核：三类崩溃重启后，公开读取均不再暴露内容（delete/revoke 公开快照不含 `k_secret`；privatize 公开读取 `404`），历史接口正常返回已删除/撤销/私有化元数据；回退在重启反映后可读且隐藏该键。

### 3.2 P2-1 快照路径组件符号链接拒绝

- 代码复核：`migration/baton/source.py:870` 对 `snapshot_path` 做非空、无 NUL、非绝对路径、无 `..` 校验，并逐级 `lstat` 检查每个组件；任意级符号链接、中间非目录组件及最终非普通文件均返回 `snapshot_corrupt`。
- 回归测试复核：`SourceSnapshotTests.test_restore_is_complete_verifiable_and_rejects_symlinks` 新增中间目录符号链接逃逸用例。
- 独立探针复核：文件级符号链接与中间目录符号链接均被拒绝，返回 `snapshot_corrupt`；完整还原后的快照可再次校验、生成计划。

### 3.3 既有回归面

- M1/M4 恢复与账本重放相关测试包含在全套 342 项中，全部通过。
- `tools/m5b_acceptance.py` 的 13 个场景覆盖快照/还原、来源失败关闭、中断重跑、响应丢失重试、对账、切换前中止、来源漂移、客户端与服务端写闸门、开放后操作、引擎词法降级、备份增量恢复、只读回退、故障边界与隔离/退役输入。
- `tools/m5a_acceptance.py` 8/8 场景在 Schema v5 增量后复跑通过；导入边界扫描 49 个文件无违规。

## 4. 非阻断 P3 / 观察项

1. **对账 `as_of` 早于导入 `recorded_at` 时 false-red**：探针确认对过去时刻（2021）对账返回 `ok=false`、10 条 `missing_visible_item`。这是失败关闭方向，不会产生虚假绿灯；M6 应将 `as_of` 设为导入完成后的核对时刻，或后续补齐 `recorded_at`/`valid_from` 过滤。
2. **回退 `mode=search` 空查询返回全部有效项**：服务端 `POST /v1/search` 要求非空查询，回退空查询等价于列表。属于兼容观察项，若需严格对齐应在回退入口拒绝空查询或在文档明确语义。
3. **`record_recovery` 接受任意真值检查名**：恢复核验使用任意键名且值为真的字典即可满足；属运维 API 自证边界，不是外部权限绕过，建议后续固定恢复检查项集合。
4. **服务端写闸门对 `can_import + mig_` 放行范围**：关闭期间该令牌可执行任意 `mig_` 前缀 `POST`/`DELETE`（包括可见性/删除类路径）。M6 须使用专用导入令牌、最小权限与网络/进程隔离叠加，并避免向业务令牌授予 `can_import`。
5. **非记忆 `start` 事件空 `session_id` 被接受**：该事件不进入迁移计划，仅来源严格校验细节；不影响 M5b 迁移范围。
6. **旧写入方未创建 `.lock` 时的归档轮转窗口**：仍作为 M6 正式窗口前置条件，须先停止全部旧写入方，再取得快照并执行漂移核对；`m4/hindsight-dependency-lock.json` 保留历史 `schema_version_governance_db=4`，M5b 运行时为 Schema v5 增量。
7. **文档轻微四舍五入差异**：`m5b/M5B-MAINTENANCE-WINDOW.md` 第 17 行写约 3.45 MiB，而第 125 行及 `m5b/migration-rehearsal.json` 为 3.485 MiB（3,654,141 字节）；不影响验收，可在下线文档整理时统一。

## 5. 验收建议

1. **建议验收 M5b**：当前无新增 P1/P2 阻断项，P1-5 与 P2-1 修复已由代码评审、回归测试、独立探针和合成演练共同验证。
2. 上述 §4 的 P3/观察项继续作为非阻断跟踪项；M6 正式迁移必须单独授权，并按维护窗口清单落实旧写入方停写、专用导入令牌、网络/进程隔离、真实规模耗时与磁盘估算，以及开放前逐项复验。
3. 本次复核未修改 M5b 运行时代码，仅新增本报告并同步 README 状态说明；未 commit/push。

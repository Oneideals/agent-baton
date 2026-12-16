# M1 治理核心独立复验

状态：**复验发现 2 个 P1、3 个 P2；M1.1 已修复并复验通过（全套 211 项测试、27 项治理测试、9/9 场景），建议接受 M1 并进入 M2。**
复核日期：2026-12-14
复核范围：`service/` 治理核心、`tests/test_governance_core.py`、`tools/m1_acceptance.py`、`m1/governance-core.json`；只用合成数据与临时 `MEMORY_HOME`，未读写生产 BATON、真实记忆或凭据。

## 1. 结论

M1 兑现了计划的核心退出条件：无引擎完成写入、查询、更正、私有化、撤销、删除与历史核对；单写者、持久化幂等、outbox/audit 同事务、删除/私有化账本恢复与 fail-closed 启动均已实现并有测试。全套 **211 项**测试通过（初验时 205 项），`check_import_boundary` 0 违规，`m1/governance-core.json` **9/9** 场景通过。

但复验发现两处需要先修复的语义/启动缺陷（均已在 M1.1 修复，见第 5 节）：

1. **P1-1 撤销后可复活**：`revoke` 之后调用 `revise` 或 `set_visibility` 会把记忆重新变为 `active`，并把历史中的 `revoked` 改写为 `superseded`，违反 V3.2 §3「撤销立即阻断、不可复活」。
2. **P1-2 启动未做 `PRAGMA integrity_check`**：V3.2 §4.4 要求启动时治理库完整性检查必须为 `ok`，原 `Governance.startup()` 未执行；损坏文件只是碰巧在打开阶段抛 `sqlite3.DatabaseError`，属未受控失败。

其余为 P2：持久化幂等 `in_progress` 分支在单写者事务下不可自然触发、`delete` 重复请求语义与死代码、`sources` 主键与 M0.7 逻辑模型偏差。

## 2. 复验通过项

| 项目 | 结果 | 证据 |
|---|---|---|
| 全套测试 | **211 项通过**（原 184 + M1 27；初验时 205 项 / M1 21） | `python3 -B -m unittest discover -s tests -q` |
| 依赖边界 | **0 违规**（22 文件） | `python3 -I -B tools/check_import_boundary.py --json` |
| M1 验收场景 | **9/9 通过** | `m1/governance-core.json` |
| 同键 100 次重放 | 1 修订 / 1 outbox / 1 audit，响应体一致 | 探针脚本 |
| 缺 `Idempotency-Key` | 四个写端点均拒绝（422 `invalid_request`） | 探针脚本 |
| 创建旧字段兼容 | body-only `idempotency_key` 可创建；头与 body 不一致拒绝 | 探针脚本 + 单测 |
| 跨租户同键 | 允许（作用域 `(tenant_id, key)`） | 探针脚本 |
| 重启后回执 | 创建/删除回执重放一致（`replayed=True`、body 相等） | 探针脚本 |
| 错误响应 schema | `ERROR_RESPONSE` 校验通过 | 探针脚本 |
| 账本恢复 | 旧备份重放后删除文本清空、不复活；篡改/缺失拒绝启动 | 单测 + 工具 |
| 损坏库 | 打开失败（但见 P1-2） | 探针脚本 |

## 3. 发现

### 3.1 P1-1 撤销后可通过修订/改可见性复活

**观察**：`Governance._revise` 与 `_set_visibility` 只检查 `deleted_at`，不检查 `projection_status == 'revoked'`；且都会把 `memories.projection_status` 写回 `active`，并把上一修订状态从 `revoked` 覆盖为 `superseded`。

**复现**（合成数据）：

```text
create → revoke(expected=1)              => 200，get_memory: status=empty, reason=memory_revoked
revise(expected=1)                       => 201 revision=2，get_memory: status=ok, text=resurrected
set_visibility(private, expected=1)      => 200，get_memory: status=ok
```

**影响**：撤销不再具有终态语义；历史核对会把已撤销修订显示为普通被替代修订；可能违反隐私/纠错预期。

**最小修复**：在 `_revise`、`_revoke`、`_set_visibility` 入口检查 `mem["projection_status"] == "revoked"`，返回确定性 `409 revision_conflict`（仍保存回执）；`delete` 保留可用以清除已撤销内容。

### 3.2 P1-2 启动未执行 `PRAGMA integrity_check`

**观察**：V3.2 §4 启动检查第 4 条要求治理库 `PRAGMA integrity_check` 为 `ok`，否则拒绝服务并进入恢复流程。`Governance.startup()` 只校验删除账本；`Database.open()` 只做迁移与 PRAGMA 设置。

**复现**：把 `governance.sqlite3` 写成非数据库字节后打开，确实抛 `sqlite3.DatabaseError: file is not a database`，但这是迁移阶段的偶然失败；若文件可打开但页结构损坏，当前流程不会显式拒绝。

**最小修复**：`Governance.startup()` 在账本校验前调用 `db.integrity_check()`，失败抛 `DependencyUnavailable`（受控拒绝），并补测试。

### 3.3 P2-1 持久化幂等 `in_progress` 分支在 SQLite 单写者下不可自然触发

**观察**：`PersistentIdempotency.begin` 实现了 `IN_PROGRESS` 分支，但 `BEGIN IMMEDIATE` 使同库并发写串行化：第二个请求会等待首个提交后看到 `committed` 并重放；同一连接内不能并发开启事务。M0.7.3 §7 条件 4「首请求进行中返回 409 `idempotency_in_progress`」只在内存参考实现中验证，未在持久化路径验证。

**影响**：M1 单写者下不会双重执行，风险低；但 M2 HTTP 的该错误码行为未获保证，需要明确策略（等待并重放 / 返回 in_progress 超时）并写入文档或补人工构造 `in_progress` 行的测试。

### 3.4 P2-2 `delete` 已删除分支为死代码，不同键重复删除返回 404

**观察**：`_delete` 先调用 `_fetch_memory`，后者在 `deleted_at` 非空时直接抛 `NotFound`，因此 `_delete` 内 `if mem["deleted_at"] is not None` 分支不可达。同键重试因幂等回执返回原 200；换新键再次 `DELETE` 返回 `404 not_found`（“memory ... is deleted”）。

**建议**：删除死代码，并在文档/测试中明确“重复删除用新键返回 404”或改为幂等 200 `deleted=true` 的既定语义。

### 3.5 P2-3 `sources` 主键与冻结逻辑模型不一致

**观察**：`m0/M0.7-DATA-MODEL.md` §3.4 定义 `sources.source_id` 为主键；实现使用复合主键 `(memory_id, revision, source_id)`，允许同一 `source_id` 支撑多个修订/记忆（测试中两个记忆复用 `src-0001` 依赖此点）。

**建议**：这是可用的实现选择，但需在 M1/M2 文档中登记为对冻结模型的偏离，或在 M2 迁移中统一为“来源表 + 关联表”。

### 3.6 其他小项（P3）

- `status().version` 为 `0.1.0`，`pyproject.toml` 为 `0.1.0.dev0`，建议一致。
- `content_hash` 在 `revise` 与 `set_visibility` 中覆盖字段集合不同（后者未含有效期/事件时间）。
- 私有化后允许 `set_visibility(public)` 直接重新公开；有审计与新修订，但是否需要额外策略由 M2 安全设计确认。
- V3.2 §4 的符号链接检查、备份空间检查属 M2/M4，M1 未实现，符合当前范围。

## 4. 建议修复顺序

1. **P1-1**：撤销成为终态（`_revise`/`_revoke`/`_set_visibility` 拒绝 `revoked` 记忆）。
2. **P1-2**：`Governance.startup()` 增加 `integrity_check()` 受控拒绝。
3. **P2-2**：清理 `delete` 死分支并明确重复删除语义。
4. **P2-1 / P2-3 / P3**：补文档与针对性测试（人工构造 `in_progress` 行；来源主键偏离说明；版本号一致）。

修复后重新运行 `205+` 项测试、`tools/m1_acceptance.py` 与边界检查，即可接受 M1 并进入 M2。

## 5. M1.1 修复复验

| 编号 | 修复 | 复验证据 |
|---|---|---|
| P1-1 | `_revise` / `_revoke` / `_set_visibility` 对 `projection_status == 'revoked'` 返回确定性 `409 revision_conflict`；`delete` 仍允许用于清除 | `revise`/`set_visibility` 撤销后均返回 409；历史保持 `revoked`；新增单测 `test_revoked_memory_cannot_be_revived`、`test_repeat_delete_with_new_key_is_not_found` |
| P1-2 | `Governance.startup()` 先执行 `db.integrity_check()`，失败抛 `DependencyUnavailable` | 新增单测 `test_startup_runs_integrity_check`（mock 失败路径）；损坏文件仍拒绝打开 |
| P2-1 | 人工构造 `in_progress` 幂等行验证 409 分支；文档说明单写者并发语义 | 新增单测 `test_in_progress_row_returns_in_progress` |
| P2-2 | 删除 `_delete` 不可达分支；明确“同键重放 200、新键重复删除 404” | 新增单测 `test_repeat_delete_with_new_key_is_not_found` |
| P2-3 | 在 `m1/M1-GOVERNANCE-CORE.md` 登记 `sources` 复合主键偏离与后续统一计划 | 文档更新 |
| P3 | `status().version` 与 `pyproject` 对齐为 `0.1.0.dev0`；`set_visibility` 的 `content_hash` 字段集合与 `revise` 对齐；补 body-only 旧字段与 100 次重放测试 | 新增单测 `test_body_only_legacy_key_is_accepted`、`test_hundred_replays_do_not_duplicate` |

最终验证：

- `python3 -B -m unittest discover -s tests -q` → **211 项通过**（原 184 + M1 27）
- `python3 -I -B tools/check_import_boundary.py --json` → `ok, 22 files, 0 violations`
- `python3 -I -B tools/m1_acceptance.py` → `ok: true, scenarios: 9`

**最终建议：接受 M1 治理核心，进入 M2 独立服务。**

## 6. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-14 | M1 治理核心独立复验：主体通过；记录 2 个 P1、3 个 P2、若干 P3 及修复顺序 |
| 2026-12-14 | M1.1 修复复验：P1-1、P1-2、P2 与 P3 修复；211 项测试、9 场景通过；建议接受 M1 |

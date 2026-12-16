# M1 治理核心（Memory Service）

状态：**M1 治理核心实现完成；复验发现的 2 个 P1 已修复（M1.1）。27 项治理测试、全套 211 项测试与 9 个验收场景通过（2026-12-14）。**
范围：仅治理库与领域规则；不含检索引擎、HTTP 服务与 Worker（属 M2/M3/M4）。
数据：全部为合成数据，测试使用临时 `MEMORY_HOME`；未接触生产 BATON、真实记忆或凭据。

## 1. 交付物

| 模块 | 文件 | 职责 |
|---|---|---|
| 存储 | `service/storage/schema.sql` | 治理库 DDL（scopes/memories/revisions/sources/claims/conflicts/outbox/delivery/projection_map/idempotency/audit/deletions） |
| 存储 | `service/storage/database.py` | 单写者 `flock` 锁、WAL + `synchronous=FULL`、迁移、事务、在线备份 + 完整性校验 |
| 存储 | `service/storage/ledger.py` | 独立追加式删除/私有化账本 + 头部锚点，缺失/空/截断/篡改 fail-closed |
| 领域 | `service/domain/idempotency_store.py` | 持久化 `Idempotency-Key` 状态机（与业务写同事务） |
| 领域 | `service/domain/governance.py` | 创建/修订/私有化/撤销/删除/历史/查询/状态 |
| 领域 | `service/domain/service.py` | `MemoryService.open(home)` 按 V3.2 §4 装配数据目录 |
| 错误 | `service/errors.py` | 映射 `contracts.api_v1` 错误码与 HTTP 状态 |
| 工具 | `tools/m1_acceptance.py` | 9 个合成验收场景，产出 `m1/governance-core.json` |
| 测试 | `tests/test_governance_core.py` | 27 项治理核心测试 |

## 2. 数据模型

按 `m0/M0.7-DATA-MODEL.md` 落地：

- **Memory** 身份唯一 `(tenant_id, scope_id, key)`；`memory_id` 不复用。
- **Revision** `(memory_id, revision)` 主键，从 1 连续，只追加；`supersedes` 唯一且必须指向同 Memory 的更小修订号。
- **Source** `(memory_id, revision, source_id)` 复合主键，同一来源可支撑多个修订（对 M0.7 逻辑模型 `source_id` 单列主键的有意偏离，已登记于复验 P2-3）。
- **Claim** 每条修订一条（M1 人工抽取），供投影/冲突/证据统一落点。
- **outbox / projection_map** 与修订同事务写入；私有修订投影状态 `skipped`，不进入共享索引。
- **idempotency** `(tenant_id, key)` 主键，保存操作、请求哈希、状态与逐字节回执。
- **audit** 只追加，与业务写同事务。
- **deletions** 墓碑 + 独立账本条目（`action=delete|privatize`）。

## 3. 写路径与幂等

每个写请求在**一个 `BEGIN IMMEDIATE` 事务**内完成：`idempotency.begin` → 业务校验与写入 → outbox/audit → `idempotency.commit`。

- 首次请求插入 `in_progress`；成功或确定性 4xx 写回执后提交。
- 可重试失败（未预期异常/依赖不可用）整体回滚，`in_progress` 行随之消失，同键可重试。
- 同键同哈希已提交 → 原状态 + 原响应体，`replayed=True`。
- 同键不同哈希/端点 → `409 idempotency_conflict`，不执行写。
- 修订冲突 `409 revision_conflict` 作为确定性回执保存，重试返回同一 409，不自动推进版本。

删除与私有化额外满足“账本先行”：先 `fsync` 独立账本并更新头部锚点，再做数据库更新；恢复旧备份后先校验并重放账本，再开放查询。

终态与重复语义：

- **撤销是终态**：`revoked` 记忆拒绝 `revise` / `revoke` / `set_visibility`（确定性 `409 revision_conflict`，仍写回执），历史状态保持 `revoked`；只允许 `delete` 清除内容。
- **重复删除**：同键重试重放原 `200` 回执；已删除记忆用新键再次删除返回 `404 not_found`。
- **本版语义**：`in_progress` 幂等分支已实现并用人工构造行验证；SQLite 单写者事务下并发重复会等待后重放已提交回执，不会双重执行。

## 4. 单写者与启动校验

- 主进程通过 `service.lock` 的 `flock(LOCK_EX|LOCK_NB)` 持有唯一写锁；第二个实例启动即 `AlreadyRunning`。
- 启动时：治理库 `integrity_check` 必须为 `ok`；非空库必须存在且通过校验的删除账本，否则拒绝服务。空库首次启动创建显式 genesis 账本（`seq=0`），绝不把“缺失”当作“无删除”。

## 5. 状态映射

| 投影状态 | API `status` |
|---|---|
| `active` | `ok` |
| `conflict` | `conflict`（附冲突候选） |
| `revoked` / `deleted` / `empty` | `empty`（带 `reason`） |
| 权威读不可用 | 由 M2 映射 `unavailable`，不得伪装成 `empty` |

## 6. 验收场景（`m1/governance-core.json`）

| 场景 | 结果 |
|---|---|
| `write_query_revise` 写入→查询→更正，历史 1..2 连续 | 通过 |
| `idempotent_replay` 同键重放：1 修订、1 outbox、1 audit、回执一致 | 通过 |
| `stale_revision_conflict_replayed` 旧版本 409 且重放同一 409 | 通过 |
| `privatise_ledger_projection` 私有化写账本、撤销共享投影 | 通过 |
| `revoke_hides_current` 撤销后当前不可见 | 通过 |
| `delete_purges_text` 删除清空原文、写墓碑与账本 | 通过 |
| `stale_backup_replay_purges` 旧备份重放后不复活删除内容 | 通过 |
| `single_writer_refused` 第二写实例被拒 | 通过 |
| `tampered_ledger_refused` 账本篡改后拒绝启动 | 通过 |

复现：`python3 -I -B tools/m1_acceptance.py`（默认写 `m1/governance-core.json`）。

## 7. 与后续里程碑的边界

- **M2**：HTTP 绑定（loopback + 本地令牌 + `Idempotency-Key`）、轻客户端/CLI/MCP、词法检索、上下文、快照、`/v1/status`；隔离 venv 依赖锁。
- **M3**：抽取、观察、整合（默认关闭）。
- **M4/M5**：独立 Worker 按租约/epoch 消费 outbox、真实引擎投影、故障注入与断电演练、真实迁移演练。

## 8. 已知限制

- M1 为单进程单连接；多线程/多进程并发由“单写者锁 + 预期修订号”保证不丢修订，未做进程级并发压测。
- 未实现冲突自动判定算法；`conflict` 表与状态映射已就绪，判定留给 M2/M3。
- 未实现 outbox 消费者与引擎投影执行；`projection_map` 仅记录 `pending/skipped/deleted` 状态。
- 私有化后仍允许显式 `set_visibility(public)` 重新公开（产生新修订与审计）；是否收紧由 M2 安全设计决定。
- `sources` 使用复合主键，偏离 M0.7 逻辑模型的 `source_id` 单列主键（复验 P2-3）；M2 迁移时统一。
- 备份为本机在线快照；异机副本、断电演练属 M4。

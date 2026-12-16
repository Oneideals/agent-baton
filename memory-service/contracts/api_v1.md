# Memory API v1 契约（M0.2 冻结）

> 状态：M0.7 兼容性基线，已按 V3.2 草案补充统一幂等与 `time_intent`；待用户验收后冻结。
> 机器可读定义：`contracts/api_v1.py`、`contracts/schemas.py`、`contracts/validate.py`、`contracts/semantics.py`。
> 冻结样本：`contracts/samples/*.json`（17 个）。

## 1. 核心原则

1. **治理数据库是唯一事实源。** 搜索结果的每一条都必须带 `memory_id`、`revision`、`source_id` 与 `evidence`，能回指权威修订。
2. **引擎只作加速层。** 检索引擎的答案不是证据本身；引擎故障必须映射为 `unavailable` 或 `degraded`，绝不能映射为 `empty`。
3. **失败与空结果分离。** `empty` 表示权威库确认不存在；`insufficient_evidence` 表示存在候选但证据不足；`unavailable` 表示依赖不可用。
4. **写操作幂等且可审计。** 所有写操作必须带 `Idempotency-Key` 请求头；修订、撤销、删除必须带 `expected_revision`，冲突返回 `409`。同键同请求重放同一回执，同键不同请求返回 `idempotency_conflict`。
5. **删除必须传播。** 删除返回 `physical_cleanup` 状态；引擎与缓存清理未完成时不得声称已彻底删除。

## 2. 端点

| 方法 | 路径 | 请求 | 成功响应 |
|---|---|---|---|
| `POST` | `/v1/memories` | `CREATE_MEMORY_REQUEST` + `Idempotency-Key` | `CREATE_MEMORY_RESPONSE` |
| `POST` | `/v1/memories/{id}/revisions` | `REVISION_REQUEST` + `Idempotency-Key` | `CREATE_MEMORY_RESPONSE` |
| `POST` | `/v1/memories/{id}/revoke` | `REVOKE_REQUEST` + `Idempotency-Key` | `REVOKE_RESPONSE` |
| `DELETE` | `/v1/memories/{id}` | `expected_revision` 查询参数 + `Idempotency-Key` | `DELETE_MEMORY_RESPONSE` |
| `POST` | `/v1/search` | `SEARCH_REQUEST` | `SEARCH_RESPONSE` |
| `GET` | `/v1/memories/{id}/history` | — | `HISTORY_RESPONSE` |
| `POST` | `/v1/snapshots` | 作用域与水位 | `SNAPSHOT_RESPONSE` |
| `POST` | `/v1/context` | 作用域、预算、查询 | `CONTEXT_RESPONSE` |
| `GET` | `/v1/status` | — | `STATUS_RESPONSE` |

## 3. 搜索状态

| `status` | 含义 | 约束 |
|---|---|---|
| `ok` | 有权威证据的答案 | `items` 非空 |
| `empty` | 权威库确认范围内无记忆 | `items` 必须为空 |
| `insufficient_evidence` | 有候选，但不足以回答 | 不得把候选放进 `items` 冒充答案 |
| `conflict` | 同一 key 存在互相矛盾的有效修订 | `conflicts` 必须列出候选 |
| `degraded` | 部分能力不可用，但仍返回可验证结果 | 必须带 `reason` |
| `unavailable` | 权威读或必要依赖不可用 | 必须带 `reason`，不得伪装成 `empty` |

`retrieval` 取值：`lexical`、`semantic`、`hybrid`、`none`。`coverage` 取值：`full`、`partial`、`none`。

## 4. 错误映射

| `code` | HTTP | 可重试 |
|---|---|---|
| `invalid_request` | 422 | 否 |
| `not_found` | 404 | 否 |
| `forbidden` | 403 | 否 |
| `revision_conflict` | 409 | 否 |
| `idempotency_conflict` | 409 | 否 |
| `idempotency_in_progress` | 409 | 是 |
| `stale_route` | 409 | 否 |
| `rate_limited` | 429 | 是 |
| `dependency_unavailable` | 503 | 是 |
| `engine_unavailable` | 503 | 否 |

### 4.1 幂等语义

所有写端点必须带 `Idempotency-Key` 请求头（1..300 字符），作用域为
`(tenant_id, key)`。请求哈希绑定方法、路径、租户和规范化请求体，排除幂等键本身。

| 情况 | 结果 |
|---|---|
| 首次请求 | 执行写事务；成功或确定性 4xx 后保存回执 |
| 同键、同请求哈希、已提交 | 返回原 HTTP 状态与响应体；响应头 `Idempotent-Replayed: true` |
| 同键、不同请求哈希或不同端点 | `409 idempotency_conflict`，不得执行写 |
| 同键、首请求仍在进行 | `409 idempotency_in_progress`，`Retry-After: 1` |
| 可重试的 5xx/依赖失败 | 不保存回执；同键可重新尝试 |
| 修订冲突 409 | 作为确定性回执保存；同键重试返回同一 409，不自动重试 |

创建请求的旧 `idempotency_key` 字段保留兼容：请求头缺失时可作为键；两者同时存在
必须一致，否则 `422 invalid_request`。M2 起客户端统一只发请求头。

删除的 `expected_revision` 仍放在查询参数；修订/撤销的 `expected_revision` 放在请求体。
删除、撤销、修订的成功响应都带 `receipt`，与幂等记录对应。

## 5. 数据与可见性

- `visibility`：`public`、`private`。`private` 内容不得进入共享缓存、共享引擎命名空间或跨用户结果。
- `revision.status`：`active`、`superseded`、`revoked`、`deleted`。
- `source.content_hash` 使用 `sha256:<64 hex>`；用于重建、去重与迁移核对。
- 所有时间字段使用带时区的 ISO 8601；`as_of` 查询按记录时间与有效期共同判断。
- `time_intent` 取 `instant`（默认）或 `date`。`instant` 查询包含 `valid_to` 当刻（`valid_from <= as_of <= valid_to`）；`date` 查询把 `as_of` 当作该时区日历日的起点，排除 `valid_to` 边界（`as_of < valid_to`），因此后继修订若尚未记录，结果可以是 `empty`。两种语义都由结构化字段决定，不从查询文本推断。
- M5b 增量兼容字段：`CREATE_MEMORY_REQUEST` 与 `REVISION_REQUEST` 接受可选 `legacy_metadata` 对象（`files`、`verified`、`confidence`、`source_session`、`superseded_by`、`legacy_status`、`legacy_private`、`legacy_scope_label`、`legacy_original_project`）；`REVISION_REQUEST` 接受可选 `category`，用于逐修订保留旧记忆类别；`REVISION_REQUEST.source` 可选字段用于逐修订来源透传。`HISTORY_RESPONSE.revisions[*]` 返回每修订 `category`、`visibility` 以及已保存的上述旧元数据字段（仅在存在时出现）。旧客户端忽略新增字段即可保持兼容。
- 维护窗口写闸门（M5b 部署可选）：服务以 `--write-gate <write-gate.json|window-dir>` 启动时，闸门关闭会拒绝公开写端点 `POST`/`DELETE` 返回 `403 forbidden`（读端点、`GET /v1/status` 与 `/internal/*` 不受影响）；仅当令牌带 `can_import=true` 且 `Idempotency-Key` 以 `mig_` 开头时放行导入器写入。闸门文件缺失或不可读按关闭处理。

## 6. 版本策略

- v1 只允许**向后兼容的增量字段**；删除字段、改变语义或改变枚举必须发布 v2。
- 每个 PR 修改响应形状时，必须同步更新 `SAMPLE_SCHEMAS` 与样本；测试会检查样本目录与注册表一一对应。
- 样本是冻结的兼容性证据，不允许在未更新 `api_v1.md` 的情况下静默修改。

## 7. 引擎协议

`adapters/hindsight/protocol.py` 定义 `InternalEngine`：

- `capabilities()`、`retain()`、`operation_status()`、`recall()`、`read_document()`、`remove_document()`、`reflect()`。
- 所有返回都带 `EngineStatus`；失败带 `EngineError(code, message, retryable)`。
- `EmptyEngine` 永远返回 `UNAVAILABLE`，用于没有配置引擎的 basic 模式。
- 只有 `adapters/` 可以导入上游 Hindsight、模型运行时与 pgvector；业务层由 `tools/check_import_boundary.py` 强制检查。

## 8. 更新记录

| 日期 | 版本 | 变更 |
|---|---|---|
| 2026-12-14 | v1 M0.2 | 冻结状态语义、错误映射、17 个兼容样本与空引擎协议 |
| 2026-12-14 | v1 M0.7.3 | 所有写端点统一 `Idempotency-Key`；同键重放/冲突/进行中语义；撤销响应增加 `receipt` |
| 2026-12-14 | v1 M0.7.5 | 搜索请求增加可选 `time_intent`（`instant` 默认 / `date`）；明确 `valid_to` 边界语义 |
| 2026-12-14 | v1 M2 | 契约校验器支持 `default` 关键字（`time_intent` 默认值）；写入端点校验时间字段为带时区 ISO 8601（非法返回 422 `invalid_request`） |
| 2026-12-15 | v1 M5b | 修订历史增加 `category`、`visibility` 与旧元数据字段；创建/修订可选 `legacy_metadata` 与逐修订 `category`，修订继续支持可选 `source`；补充可选服务端维护写闸门行为 |

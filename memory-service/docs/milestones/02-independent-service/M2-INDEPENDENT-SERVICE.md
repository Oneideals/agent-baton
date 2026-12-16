# M2 独立服务（Memory Service）

状态：**M2 独立服务已由用户于 2026-12-14 验收通过。** 37 项 M2 测试、全套 248 项测试、10 个验收场景、依赖锁与边界检查均通过。
范围：Memory API v1（loopback HTTP）、只读词法/键路径检索、上下文、完整快照、状态、轻客户端、独立 CLI、stdlib MCP、隔离依赖锁。
边界：不含真实 Hindsight 适配器、语义召回、多跳、证据判定、Reflect/观察、Worker、真实迁移（属 M3～M6）。
数据：全部为合成数据；测试与验收使用临时 `MEMORY_HOME`、loopback 随机端口与临时令牌文件；未接触生产 BATON、真实记忆或凭据。

## 1. 交付物

| 模块 | 文件 | 职责 |
|---|---|---|
| API 分发 | `service/api/app.py` | 路由、鉴权（Bearer 令牌）、租户/作用域授权、`Idempotency-Key` 请求头、`Idempotent-Replayed`、错误映射、`/v1/status` |
| HTTP 传输 | `service/api/server.py` | 仅 loopback 的 stdlib `ThreadingHTTPServer`；令牌文件 `0600`；请求体上限 2 MB；日志仅请求 ID/方法/路径/状态 |
| 检索 | `service/retrieval/lexical.py` | 键路径 + SQLite FTS5 trigram/BM25 词法检索、LIKE 回退、时间语义、可见性/治理过滤、冲突状态、`min_receipt`、上下文、完整快照 |
| 查看者 | `service/domain/viewer.py` | 认证后的 `tenant_id`、`can_read_private`、允许作用域与 actor |
| 索引维护 | `service/storage/database.py`、`service/domain/governance.py` | FTS5 虚拟表迁移/回填；创建/修订/私有化/撤销/删除同步索引；历史按权限过滤 |
| 轻客户端 | `clients/memory_client.py` | stdlib `urllib` 客户端；写操作只发 `Idempotency-Key` 头；不可达抛 `MemoryUnavailable` |
| 独立 CLI | `clients/cli.py` | `status/create/revise/revoke/delete/visibility/get/history/search/context/snapshot`，JSON 输出 |
| MCP | `clients/mcp_server.py` | stdio newline JSON-RPC：`initialize`、`ping`、`tools/list`、`tools/call`，11 个记忆工具 |
| 契约修正 | `contracts/validate.py` | 允许 schema 元数据关键字 `default`（`SEARCH_REQUEST.time_intent` 已含该关键字）；不改动任何字段或语义 |
| 验收工具 | `tools/m2_acceptance.py`、`tools/m2_dependency_lock.py` | 10 个端到端验收场景；stdlib-only 隔离 venv 与源码哈希锁 |
| 测试 | `tests/test_m2_service.py` | 37 项检索/API/HTTP/客户端/CLI/MCP/迁移与复验修复测试 |

## 2. 端点

| 方法 | 路径 | 请求 | 成功响应 |
|---|---|---|---|
| `POST` | `/v1/memories` | `CREATE_MEMORY_REQUEST` + `Idempotency-Key` | `201 CREATE_MEMORY_RESPONSE` |
| `POST` | `/v1/memories/{id}/revisions` | `REVISION_REQUEST` + `Idempotency-Key` | `201 CREATE_MEMORY_RESPONSE` |
| `POST` | `/v1/memories/{id}/revoke` | `REVOKE_REQUEST` + `Idempotency-Key` | `200 REVOKE_RESPONSE` |
| `POST` | `/v1/memories/{id}/visibility` | `{visibility, expected_revision, reason}` + `Idempotency-Key` | `200 {memory_id, revision, visibility, receipt}` |
| `DELETE` | `/v1/memories/{id}?expected_revision=N[&reason=...]` | 查询参数 + `Idempotency-Key` | `200 DELETE_MEMORY_RESPONSE` |
| `GET` | `/v1/memories/{id}` | — | `200` 当前投影（`status: ok/empty/conflict`） |
| `GET` | `/v1/memories/{id}/history` | — | `200 HISTORY_RESPONSE`（按权限过滤私有修订） |
| `POST` | `/v1/search` | `SEARCH_REQUEST` | `200 SEARCH_RESPONSE` |
| `POST` | `/v1/snapshots` | `{scopes, as_of?, timezone?, time_intent?, category?, limit?, cursor?}` | `200 SNAPSHOT_RESPONSE` |
| `POST` | `/v1/context` | `{scopes, query?, limit?, max_chars?, category?, as_of?, timezone?, time_intent?}` | `200 CONTEXT_RESPONSE` |
| `GET` | `/v1/status` | — | `200 STATUS_RESPONSE` |

- 所有写端点均要求 `Idempotency-Key` 请求头；缺键 422。同键同请求重放原状态/响应体并带 `Idempotent-Replayed: true`；同键不同请求 409 `idempotency_conflict`；修订冲突 409 作为确定性回执保存。
- 错误体均符合冻结 `ERROR_RESPONSE`；`dependency_unavailable`（503）与 `idempotency_in_progress`（409）附 `Retry-After: 1`。
- `/v1/reflect` 与 `/v1/operations/{id}` 不在 M2 范围（分别依赖 M3 引擎与 M4 Worker 租约），未实现。

## 3. 鉴权与安全

- 服务拒绝绑定非 loopback 地址（`127.0.0.1`/`localhost`/`::1`）；`MemoryHTTPServer` 与 `build_server` 双重检查。
- 令牌配置为本地 JSON：`{"tokens": [{"token", "tenant_id", "can_read_private", "scopes", "actor"}]}`。文件必须存在且权限为 `0600`（缺失、无法读取、JSON 非法或任何 group/other 位都会以 `TokenConfigError` 拒绝启动）；`can_read_private` 必须为 JSON 布尔值，类型错误拒绝启动；令牌至少 16 字符；比较使用 `hmac.compare_digest`。
- 请求需 `Authorization: Bearer <token>`；缺失/错误令牌 403 `forbidden`。
- 租户：创建时 `scope.tenant_id` 必须等于令牌租户；跨租户资源读取/修订/撤销/删除返回 404 `not_found`（避免枚举）。
- 作用域：令牌可带 `scopes` 白名单，越界读写 403 `forbidden`。
- 私有记忆：默认不索引到 FTS；仅在 `can_read_private=true` 时可被搜索、快照、上下文、历史与读取；历史会过滤私有修订；无私有权限的 `GET` 对私有记忆（含已删除/已撤销）统一返回 404。
- 日志仅输出 `request_id`、方法、路径（不含查询串）与状态；不记录请求体、记忆原文或令牌。请求体最大 2 MB；超限、非法 `Content-Length` 或 `Transfer-Encoding` 请求返回 422 并真正关闭连接。

## 4. 检索、时间与状态

- **候选来源**：精确键路径（`key == query`，得分 1.0，优先）；SQLite FTS5 `trigram` + `bm25`（仅当前公开且 active 的修订）；短查询（<3 字符）、私有可见者与 FTS 查询失败时回退 `LIKE` 子串扫描；`min_receipt` 定向加入对应记忆。
- **权威复核**：每个候选都回读治理库，要求：未删除、`projection_status=active`、当前修订且 `status=active`、文本非空、作用域匹配、类别匹配、可见性允许、`recorded_at <= as_of`、`valid_from <= as_of`、`valid_to` 按时间语义判定；冲突候选同样执行治理/时间/作用域/类别/可见性复核。存储时间缺失或非法时报 503 `dependency_unavailable`，不静默跳过。
- **时间语义**：写入路径要求 `event_time`/`expires_at`/`valid_from`/`valid_to`/`occurred_start`/`occurred_end` 为带时区 ISO 8601（非法 422 `invalid_request` 并写回执；`valid_to >= valid_from`）；所有时间按带时区 ISO 8601 解析比较；`instant` 使用 `valid_from <= as_of <= valid_to`；`date` 先按 `timezone`（缺省为 `as_of` 自身时区）折叠到当日 00:00，再要求 `as_of < valid_to`。`recorded_at > as_of` 永不可见。
- **状态映射**：

| 状态 | 触发条件 | 约束 |
|---|---|---|
| `ok` | 有通过权威复核的条目 | `items` 非空 |
| `empty` | 词法/键路径确认无匹配 | `items=[]` |
| `conflict` | 匹配的键存在 `conflicts.status='open'` 记录 | `items=[]`，`conflicts` 列候选 |
| `degraded` | `mode=semantic/hybrid` 且引擎不可用（`EmptyEngine`）时回退词法 | 必带 `reason`；`retrieval=lexical`；无结果时仍为 `degraded` 而非 `empty` |
| `insufficient_evidence` | M2 不产生（留给 M3 候选到证据判定） | — |
| `unavailable` | 治理库不可用以 HTTP 503 `dependency_unavailable` 错误体报告 | 不伪装成 `empty` |

- **快照**：导出指定作用域内全部当前可见修订（含允许的私有记忆），按 `key, memory_id` 排序；`watermark = pv<max_projection_version>.ledger<ledger_seq>`；`limit` 分页，`complete`/`next_page` 表示是否完整。引擎离线时快照仍然完整。
- **上下文**：无生成模型（`generated_by: "none"`）；支持 `limit`（≤20）与 `max_chars` 预算，超限时截断并置 `truncated: true`；有 `query` 时复用词法检索，否则按作用域列举当前可见修订。

## 5. 客户端、CLI 与 MCP

```bash
# 启动服务（仅 loopback；令牌文件权限须 0600）
python3 -B -m service.api.server --home /tmp/mem-home --token-file /tmp/mem-tokens.json --port 8787

# 独立 CLI（也可用 MEMORY_URL / MEMORY_TOKEN 环境变量）
python3 -B -m clients.cli --url http://127.0.0.1:8787 --token "$TOKEN" status
python3 -B -m clients.cli --url http://127.0.0.1:8787 --token "$TOKEN" \
  create --scope tenant-a:proj-atlas:project --key project.db --category decision \
  --text "Use SQLite" --source-id src-1 --idempotency-key create-1
python3 -B -m clients.cli --url http://127.0.0.1:8787 --token "$TOKEN" \
  search "SQLite" --scope tenant-a:proj-atlas:project

# MCP stdio server
MEMORY_URL=http://127.0.0.1:8787 MEMORY_TOKEN="$TOKEN" python3 -B -m clients.mcp_server
```

- `MemoryClient` 连接失败或响应非 JSON 时抛出 `MemoryUnavailable`，调用方据此报告不可用而非空结果。
- MCP 工具：`memory_status`、`memory_search`、`memory_context`、`memory_snapshot`、`memory_create`、`memory_revise`、`memory_revoke`、`memory_delete`、`memory_visibility`、`memory_get`、`memory_history`。
- 客户端、CLI、MCP 均只依赖标准库与 `contracts/`，不导入 BATON 运行时代码。

## 6. 依赖锁

- M2 运行时代码仅依赖 Python 标准库（`pyproject.toml` `dependencies = []`）；未安装、未导入 FastAPI/Uvicorn/Pydantic 或任何第三方包。
- `m2/dependency-lock.json` 记录解释器与平台、声明依赖、32 个运行时源/DDL 文件（31 个 `*.py` + `service/storage/schema.sql`）的 SHA-256 锁（`source_lock_sha256`），以及使用 `python3 -m venv --without-pip` 创建的隔离 venv 冒烟：venv 内无 fastapi/uvicorn/pydantic/hindsight/onnxruntime，且能导入 `service.api.server` 与 `clients.memory_client`。
- FastAPI/Uvicorn/Pydantic 在 M0 仅为全局观察值；按规则新增任何第三方依赖需用户显式授权，并补充带 wheel 哈希的锁定清单。M3 接入 Hindsight 时再锁其完整依赖。

## 7. 验收场景（`m2/independent-service.json`）

| 场景 | 结果 |
|---|---|
| `http_write_query_revise` 经 HTTP 创建→词法检索→修订→旧词空/新词修订 2→历史 | 通过 |
| `idempotent_replay_over_http` 同键重放同响应体且 `Idempotent-Replayed`，仅 1 修订 | 通过 |
| `time_semantics_instant_date` `instant` 含边界、`date` 排除边界、`recorded_at` 之后不可见 | 通过 |
| `privacy_visibility_and_index` 私有不入 FTS、受限令牌不可见、私有化后共享检索不可见而所有者可见 | 通过 |
| `engine_offline_degraded_and_snapshot` 引擎离线 hybrid 降级带原因且返回词法结果；语义空命中仍 degraded；快照完整 | 通过 |
| `snapshot_pagination` `limit` 分页 `complete`/`next_page` 拼合完整 | 通过 |
| `context_budget` `max_chars` 截断、`truncated=true`、`generated_by=none` | 通过 |
| `governance_unavailable_503` 治理库关闭后返回 503 `dependency_unavailable`，非空结果 | 通过 |
| `client_cli_mcp` 客户端、CLI 创建/检索、MCP initialize/list/search 可用 | 通过 |
| `security_guards` 0644 令牌文件拒绝、非 loopback 绑定拒绝、缺令牌 403、跨租户 404 | 通过 |

验证结果（2026-12-14）：

- `python3 -B -m unittest discover -s tests -q` → **248 tests OK**（含 M2 37 项）。
- `python3 -I -B tools/m2_acceptance.py` → `ok: true, scenarios: 10`。
- `python3 -I -B tools/m2_dependency_lock.py` → `ok: true, source_files: 32`。
- `python3 -I -B tools/check_import_boundary.py --json` → `ok: true, files_scanned: 31, violations: []`。

## 8. 已知限制与后续边界

- 单进程单连接：HTTP 线程通过 API `RLock` 串行访问同一 SQLite 连接；未做并发压测，Worker 与多进程只读池属 M4。
- 检索仅覆盖每个记忆的当前修订；不支持按 `as_of` 重建已被取代的历史修订（`valid_to` 边界与 `recorded_at` 规则已生效）。
- 冲突检测只读取 `conflicts` 表中的 `open` 记录；M2 不自动判定冲突（属 M3）。
- 快照分页为偏移分页，跨页期间若发生写入不保证同一 MVCC 视图；单页内 `watermark` 一致。
- 未实现限流（`rate_limited` 429 保留）、令牌轮换、审计查询接口与 `/v1/reflect`、`/v1/operations/{id}`。
- 令牌文件校验权限位，但不校验文件所有者；本地单用户部署假设。
- 无生成式上下文（`generated_by: "none"`）；抽取、观察、Reflect、语义/多跳/证据/弃答属 M3。
- 未修改生产 BATON，也未提交或推送任何变更；提交须用户明确授权。

## 9. 复现

```bash
cd memory-service
python3 -B -m unittest discover -s tests -q
python3 -I -B tools/m2_acceptance.py
python3 -I -B tools/m2_dependency_lock.py
python3 -I -B tools/check_import_boundary.py --json
```

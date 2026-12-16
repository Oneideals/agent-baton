# M2 独立服务独立复验

状态：**复验发现 3 个 P1、2 个 P2 与若干 P3；已按 P1 → P2 → P3 修复并完成修复复验与验收复核（2026-12-14），验收复核通过，建议接受 M2，等待用户最终确认。** 复验修复见 §6，验收复核见 §8。
复核日期：2026-12-14
复核范围：`service/api/`、`service/retrieval/`、`service/domain/viewer.py`、`service/domain/governance.py`、`service/storage/database.py`、`clients/`、`m2/` 证据、`tests/test_m2_service.py`；只用合成数据、临时 `MEMORY_HOME` 与 loopback 随机端口，未读写生产 BATON、真实记忆或凭据。

## 1. 结论

M2 已实现计划要求的独立服务能力：Memory API v1（loopback + Bearer 令牌 + `Idempotency-Key`）、键路径/FTS5 trigram 词法检索、`instant`/`date` 时间语义、上下文、完整快照、状态、客户端、CLI、MCP 与 stdlib-only 依赖锁。当前验证全部通过：

- 全套测试 **239 项通过**（含 28 项 M2 测试）。
- `m2/independent-service.json` **10/10** 场景通过；`m1/governance-core.json` 9/9 通过。
- `check_import_boundary` **0 违规**（31 文件）。
- `m2/dependency-lock.json` 隔离 venv 冒烟通过，venv 内无第三方包。

但独立探针发现 3 个影响治理语义或“失败不得伪装为空”原则的缺陷，以及 2 个安全/传输层缺陷：

1. **P1-1 冲突响应可暴露已撤销/过期/非当前修订文本**，绕过撤销终态与时间/作用域/类别/可见性过滤。
2. **P1-2 写入接受非法时间字符串后，该记忆被静默隐藏**，检索/快照/上下文返回 `empty` 而不是拒绝写入或报错。
3. **P1-3 `user_version=2` 的库丢失 FTS 表时被重建为空表且不回填**，公开记忆词法检索静默返回 `empty`。
4. **P2-1 令牌文件 `can_read_private: "false"` 被 `bool()` 转成 `True`**，配置类型笔误可意外授予私有读取权限。
5. **P2-2 HTTP 超限/非法 `Content-Length` 分支只发送 `Connection: close` 头，未真正关闭连接**，未读请求体可能被当作下一请求解析。

其余为 P3：令牌文件缺失异常类型、`::1` 绑定声明与实现不符、依赖锁未覆盖 `schema.sql`、私有已删/已撤销记忆 `GET` 存在性泄露、`min_receipt` 匹配硬化、契约文档更新记录遗漏。

## 2. 复验通过项

| 项目 | 结果 | 证据 |
|---|---|---|
| 全套测试 | **239 项通过** | `python3 -B -m unittest discover -s tests -q` |
| 依赖边界 | **0 违规**（31 文件） | `python3 -I -B tools/check_import_boundary.py --json` |
| M2 验收场景 | **10/10 通过** | `m2/independent-service.json` |
| M1 回归场景 | **9/9 通过** | `m1/governance-core.json` |
| 依赖锁 | stdlib-only，隔离 venv 冒烟通过 | `m2/dependency-lock.json` |
| HTTP 写入/重放 | 缺键 422、同键重放同响应体并带 `Idempotent-Replayed` | 单测 + 验收场景 |
| 跨租户/越权作用域 | 跨租户 404、越界作用域 403、私有限制生效 | 单测 + 验收场景 |
| 时间边界 | `instant` 含 `valid_to`，`date` 排除；`recorded_at > as_of` 不可见 | 单测 + 验收场景 |
| 引擎离线 | `hybrid`/`semantic` 降级带原因，不伪装 `empty`；快照完整 | 单测 + 验收场景 |
| 治理库离线 | 关闭库后 503 `dependency_unavailable`，非空结果 | 单测 + 验收场景 |
| 客户端/CLI/MCP | HTTP 往返、CLI 创建/检索、MCP 初始化/工具调用通过 | 单测 + 验收场景 |
| 旧库迁移 | `user_version=1` 且无 FTS 表时回填成功（但见 P1-3 的 `user_version=2` 盲区） | 单测 |

## 3. 发现

### 3.1 P1-1 冲突响应绕过撤销/时间/作用域/类别/可见性治理过滤

**位置**：`service/retrieval/lexical.py:286-324`（`_conflicts`）。

**观察**：`_conflicts` 直接读取 `conflicts` 与 `conflict_claims JOIN revisions` 的原文并返回候选，只过滤了“文本非空”和 `visibility == private` 且无私有权限。它没有检查候选对应 Memory 是否已删除/已撤销、`projection_status` 是否为 `active`、修订是否为当前有效修订、`recorded_at/valid_from/valid_to` 是否在 `as_of` 可见、候选 Memory 是否属于请求作用域、类别是否匹配请求 `category`。

**复现**（合成数据，精确复现）：

```text
create key=conf.key text="SECRET REVOKED VALUE" (rev1)
手工写入 open conflict c1 + conflict_claims(c1, memA, rev1)
revoke(memA, expected=1)                 => 200，记忆进入终态 revoked
POST /v1/search {"query":"conf.key", ...} => status=conflict
  conflicts[0].candidates[0] = {"memory_id": memA, "revision": 1,
                                 "source_id": "src", "text": "SECRET REVOKED VALUE"}
```

**影响**：撤销后的原文可经冲突响应重新暴露，违反 V3.2 硬规则“撤销不可复活”；同样可暴露已过期或 `valid_to` 之外、非当前/被取代、类别不匹配或本应被时间过滤的修订，且可能跨出候选 Memory 的授权作用域。

**最小修复**：`_conflicts` 接收 `as_of`、`time_intent`、`requested scopes`、`category`、`viewer`，对每个候选执行与 `_visible_item` 等价的权威校验（Memory 未删除、`projection_status == 'active'`、修订为当前 `active` 修订、作用域属于请求/冲突作用域、类别匹配、可见性允许、`recorded_at/valid_from/valid_to` 时间语义通过）；过滤后无候选的冲突不返回。补“撤销/过期/类别不匹配/跨作用域冲突候选被过滤”测试。

### 3.2 P1-2 非法时间字符串写入被接受，并导致记忆被静默隐藏为 `empty`

**位置**：`service/retrieval/lexical.py:40-49, 254-266`；写入校验仅来自 `contracts/schemas.py` 的 `"type": "string"`（`valid_from`/`valid_to`/`event_time`/`expires_at`/`occurred_start`），`service/domain/governance.py` 未做时间格式校验。

**观察**：`_stored_time` 对无法解析的值返回 `None`；`_visible_item` 把 `valid_from is None` 当作不可见直接返回 `None`（`recorded is None` 同理）。写入路径接受任意字符串，于是 API 返回 `201` 创建/修订成功，但该记忆之后从检索、快照与上下文中永久消失，响应是 `empty`。

**复现**（合成数据）：

```text
create key=k text="alpha beta gamma" (201)
revise(mid, {expected_revision:1, text:"alpha beta delta", reason:"x",
             valid_from:"not-a-time"}, Idempotency-Key=r) => 201, revision=2
POST /v1/search {"query":"alpha beta", ...}            => status=empty, items=0
```

同样适用于 `create.expires_at:"bad"`、`revise.valid_to:"bad"`、`occurred_start:"bad"` 等；`event_time` 只影响输出，但同样会被接受。

**影响**：已确认写入的数据变成不可检索且无任何错误提示；把数据损坏/输入错误伪装成权威 `empty`，违反“失败与空结果分离”。已有 M1 库中若含非法时间字符串，同样会被静默隐藏。

**最小修复**：
1. 在治理写路径（`create` 的 `event_time`/`expires_at`，`revise` 的 `valid_from`/`valid_to`/`occurred_start`/`occurred_end`）校验带时区 ISO 8601，非法返回确定性 `422 invalid_request` 并写回执；建议顺带校验 `valid_to >= valid_from`。
2. 检索读取已存时间时，非法值不得返回 `None` 后跳过条目，应抛出 `DependencyUnavailable`（受控 503）或启动时完整性检查拒绝，避免静默 `empty`。
3. 补非法时间写入 422、损坏存储时间返回受控不可用的测试。

### 3.3 P1-3 `user_version=2` 时重建空 FTS 表不回填，公开检索静默 `empty`

**位置**：`service/storage/database.py:_migrate_fts`（`CREATE VIRTUAL TABLE IF NOT EXISTS` 后仅在 `previous < 2` 时 `rebuild_fts`）。

**观察**：若数据库 `user_version` 已是 2，但 `revision_fts` 虚表被删除/丢失（恢复不完整、误操作、迁移中断），下次打开时 `CREATE VIRTUAL TABLE IF NOT EXISTS` 会新建一个空表；因 `previous == 2` 不再调用 `rebuild_fts`。`fts_available` 为真，查询返回空集合 `{}` 而不是 `None`，`LexicalRetriever` 不会回退 `LIKE`，公开记忆检索稳定返回 `empty`。

**复现**（合成数据）：

```text
create text="unique postgres lexicon"
close; sqlite: DROP TABLE revision_fts; PRAGMA user_version = 2;
reopen
POST /v1/search {"query":"postgres lexicon", ...} => status=empty, items=0
SELECT COUNT(*) FROM revision_fts                    => 0
```

**影响**：公共索引缺失时权威读静默返回 `empty`，违反“索引/依赖失败不得伪装空结果”，且无自愈或降级。现有迁移测试只覆盖 `user_version=1`，未覆盖该场景。

**最小修复**：
1. 在创建 FTS 表前检测表是否已存在；若不存在或 `previous < 2`，创建后立即 `rebuild_fts`。
2. 启动/迁移时对 FTS 行集合与应索引集合做一致性检查（数量或 `(memory_id, revision)` 集合不一致即重建）；无法重建时标记 `_fts_available = False` 让检索回退 `LIKE`，或让启动 fail-closed。
3. 补 `user_version=2` 删除 FTS 表、以及空/残缺 FTS 表的自愈测试。

### 3.4 P2-1 令牌文件 `can_read_private: "false"` 被转换为 `True`

**位置**：`service/api/app.py:96`：`can_read_private=bool(item.get("can_read_private", False))`。

**观察**：JSON 字符串 `"false"` 非空，`bool("false")` 为 `True`；配置中类型写错会把“不可读私有”变成“可读私有”。探针确认 `TokenRegistry.from_file` 读取 `"can_read_private": "false"` 后条目为 `True`。

**影响**：配置类型错误导致权限扩大，且无启动拒绝。

**最小修复**：若字段存在必须为 `bool`，否则抛 `TokenConfigError`；`TokenEntry` 构造时也校验 bool 类型。补类型错误拒绝测试。

### 3.5 P2-2 HTTP 超限请求分支未真正关闭连接

**位置**：`service/api/server.py:36-42, 63-86`。

**观察**：`Content-Length` 非法或超过 2 MB 时，处理器直接发送 422 并附带 `Connection: close` 响应头，但没有设置 `self.close_connection = True`，也没有读取/丢弃请求体。`BaseHTTPRequestHandler` 依据 `self.close_connection` 决定是否继续 `handle_one_request` 循环；当前连接仍会被继续复用读取，客户端可能已发送的请求体字节可被当作下一条请求解析。

**复现**（原始 socket）：声明 `Content-Length: 3000000` 后不发请求体，收到 `422` 与 `Connection: close` 头，但服务端仍在等待/可继续读取连接，并未在处理器内主动关闭。

**影响**：仅 loopback，但属于 HTTP 请求走私/连接状态不同步风险，也可能让客户端挂起。

**最小修复**：超限/非法长度分支设置 `self.close_connection = True`（并可在 `finish` 前不读取 body 直接关闭写端/连接）；补原始 socket 断言服务端关闭连接的测试。另建议对 `Transfer-Encoding: chunked` 明确返回 422 而非按 0 长度处理。

### 3.6 P3 其他小项

- **令牌文件不存在异常类型**：`TokenRegistry.from_file` 的 `path.stat()` 在 `try` 之外，缺失文件抛 `FileNotFoundError` 而非 `TokenConfigError`（`server.main` 能捕获 OSError，但类契约不一致）。
- **`::1` 声明可用但无法绑定**：`LOOPBACK_HOSTS` 含 `"::1"`，但 `ThreadingHTTPServer` 默认 `AF_INET`，`MemoryHTTPServer(("::1", 0), ...)` 实测 `gaierror`。应支持 `AF_INET6`（并在客户端 URL 用 `[::1]`）或从允许集合移除并文档化仅 IPv4。
- **依赖锁遗漏运行期 DDL**：`tools/m2_dependency_lock.py` 只哈希 `*.py`，31 个文件不含 `service/storage/schema.sql`；`source_lock_sha256` 应覆盖所有运行期源/DDL 文件。
- **私有已删/已撤销记忆的 `GET` 存在性泄露**：`_get_memory` 仅在 `projection.status == "ok"` 时检查 `visibility == "private"`；已删除/已撤销的私有记忆对无私有权限的观察者返回 `200 {"status":"empty","reason":"memory_deleted"}`，而非 404。
- **`min_receipt` 匹配硬化**：`_receipt_memory` 使用未转义 `LIKE` 与 `receipt in response_json` 子串判断；当前因响应 JSON 字段受限未发现可利用绕过，但应解析 JSON 后比较 `body["receipt"] == receipt`，避免未来响应字段扩展引入误匹配。
- **契约文档同步**：`contracts/validate.py` 已允许 schema 元数据关键字 `default`（修复 `time_intent` 合法请求被 422 的正确性问题），但 `contracts/api_v1.md` 更新记录未登记；建议补一行说明。

## 4. 测试与验收覆盖缺口

以下路径现有 28 项 M2 测试与 10 个验收场景均未覆盖，修复时应补：

- 冲突候选的撤销/过期/类别/作用域过滤（P1-1）。
- 非法时间写入 422 与损坏存储时间的受控不可用（P1-2）。
- `user_version=2` 缺失/空/残缺 FTS 表自愈或降级（P1-3）。
- 令牌配置字段类型校验（P2-1）。
- 超限请求体连接关闭与 chunked 请求（P2-2）。
- `::1` 绑定、缺失令牌文件、私有已删记忆 `GET`（P3）。

## 5. 建议修复顺序

1. **P1-1**：冲突候选纳入治理/时间/作用域/可见性过滤，禁止暴露撤销与过期文本。
2. **P1-2**：写入校验时间字段；读取遇到损坏时间 fail-closed（受控不可用），不静默 `empty`。
3. **P1-3**：FTS 迁移/启动检测表存在性与行集合一致性，必要时重建或降级 `LIKE`。
4. **P2-1**：`can_read_private` 严格布尔校验。
5. **P2-2**：超限分支真正关闭连接；补 chunked 处理。
6. **P3**：异常类型、`::1`、依赖锁覆盖 `schema.sql`、私有 `GET` 泄露、`min_receipt` 精确解析、契约更新记录。

修复后重跑：全套测试、`tools/m2_acceptance.py`、`tools/m1_acceptance.py`、`tools/m2_dependency_lock.py`、`tools/check_import_boundary.py --json`，并在本文件追加修复复验表。

## 6. M2.1 修复复验

| 编号 | 修复 | 复验证据 |
|---|---|---|
| P1-1 | `LexicalRetriever._conflicts` 对每个冲突候选重新读取 `memories`/`revisions`，要求未删除、`projection_status='active'`、候选修订为当前 active 修订、租户/作用域与冲突一致、类别匹配、私有权限允许，并复用 `_revision_time_visible` 执行 `recorded_at/valid_from/valid_to` 时间语义；过滤后无候选的冲突不返回 | 新增 `test_conflict_filters_revoked_deleted_and_invisible_claims`：撤销候选后仅保留有效候选且响应不含撤销文本；删除最后一个候选后不再返回 `conflict` |
| P1-2 | 治理写路径新增 `_validate_time_fields`：`create` 校验 `event_time`/`expires_at`，`revise` 校验 `valid_from`/`valid_to`/`occurred_start`/`occurred_end` 为带时区 ISO 8601，并要求 `valid_to >= valid_from`；非法返回确定性 `422 invalid_request` 并写入幂等回执。读取侧 `_stored_time` 对缺失/非法存储时间抛 `DependencyUnavailable`（503），不再静默跳过成 `empty` | 新增 `test_invalid_time_fields_rejected_with_422_and_receipt`（含同键重放同回执、无时区拒绝、修订非法与倒置区间）、`test_corrupt_stored_time_reports_unavailable_not_empty`（原始 SQL 损坏存储时间后检索返回 503 `dependency_unavailable`） |
| P1-3 | `Database._migrate_fts` 创建前检测 `revision_fts` 是否存在，并用 `_fts_in_sync` 比较期望的 `(memory_id, current_revision)` 集合与实际索引；`previous < 2`、表缺失或集合不一致时重建，重建异常则置 `_fts_available=False` 让检索回退 `LIKE` | 新增 `test_v2_missing_or_empty_fts_is_rebuilt_on_open`：分别在 `user_version=2` 下 `DROP TABLE revision_fts` 与 `DELETE FROM revision_fts` 后重开，索引行恢复且检索 `ok` |
| P2-1 | `TokenRegistry.from_file` 不再使用 `bool()`：`can_read_private` 字段存在时必须为 JSON 布尔值，否则 `TokenConfigError`；`TokenRegistry.__init__` 也校验 `TokenEntry.can_read_private` 为 `bool` | 新增 `test_token_file_rejects_non_boolean_can_read_private`（`"false"`、`1`、`null` 均拒绝启动） |
| P2-2 | `MemoryRequestHandler` 的超限/非法 `Content-Length` 分支设置 `self.close_connection = True` 再发送 422 与 `Connection: close`；存在 `Transfer-Encoding`（含 chunked）时明确 422 并关闭连接 | 新增 `test_oversized_or_chunked_request_is_rejected_and_connection_closed`：原始 socket 断言三种请求均返回 422 且服务端关闭连接（读取至 EOF） |
| P3 | 令牌文件 `stat()` 纳入异常转换使缺失文件抛 `TokenConfigError`；`MemoryHTTPServer` 对 `::1` 使用 `AF_INET6` 并在启动输出格式化 `[::1]` URL；`tools/m2_dependency_lock.py` 同时锁定 `*.py` 与 `*.sql`（纳入 `service/storage/schema.sql`，运行期源/DDL 共 32 个文件）；`_get_memory` 对私有记忆无论 `ok`/已删/已撤销均按权限返回 404；`_receipt_memory` 使用转义 `LIKE` 并解析 `response_json` 精确比较 `receipt`；`contracts/api_v1.md` 补记 `default` 校验修复与写入时间校验 | 新增 `test_token_file_missing_raises_config_error`、`test_ipv6_loopback_binding`（IPv6 loopback 实际绑定并 HTTP 请求成功）、`test_private_deleted_or_revoked_memory_hidden_from_limited_token`；`test_min_receipt_adds_directly_readable_revision` 增加前缀/通配符不解析断言；`m2/dependency-lock.json` 含 `service/storage/schema.sql` |

最终验证：

- `python3 -B -m unittest discover -s tests -q` → **248 项通过**（原 239 + 新增 9 项 M2 测试，M2 共 37 项）
- `python3 -I -B tools/m2_acceptance.py` → `ok: true, scenarios: 10`
- `python3 -B tools/m1_acceptance.py` → `ok: true, scenarios: 9`
- `python3 -I -B tools/m2_dependency_lock.py` → `ok: true, source_files: 32`
- `python3 -B tools/check_import_boundary.py --json` → `ok: true, files_scanned: 31, violations: []`

**最终建议：修复复验通过，建议接受 M2 独立服务；最终验收等待用户确认。**

## 7. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-14 | M2 独立复验：记录 3 个 P1、2 个 P2 与 6 个 P3 及修复顺序 |
| 2026-12-14 | M2.1 修复复验：P1-1/P1-2/P1-3、P2-1/P2-2 与 P3 全部修复；248 项测试、10+9 场景、32 文件依赖锁、31 文件边界检查通过；建议接受 M2 |

## 8. M2 验收复核（2026-12-14）

重新执行全部验收门禁，结果如下：

| 项目 | 结果 | 证据 |
|---|---|---|
| 全套测试 | **248 项通过**（M2 共 37 项） | `python3 -B -m unittest discover -s tests` |
| M2 端到端验收 | **10/10 通过** | `m2/independent-service.json` 已重新生成 |
| M1 回归验收 | **9/9 通过** | `m1/governance-core.json` 已重新生成 |
| 依赖锁与隔离 venv | `ok: true, source_files: 32`；32 个文件 SHA-256 与当前源码逐一相符；venv 内无第三方包，`smoke_import_ok: true` | `m2/dependency-lock.json` 已重新生成 |
| 导入边界 | `ok: true, files_scanned: 31, violations: []` | `tools/check_import_boundary.py --json` |
| 文档与证据一致性 | `M2-INDEPENDENT-SERVICE.md`、`README.md` 与主计划计数（37 / 248 / 32 / 31）一致；未发现残留“待复验”状态 | 文本核对 |

验收结论：

- M2 退出标准全部满足：Memory API v1（loopback + Bearer 令牌 + `Idempotency-Key`）、词法/键路径检索与时间语义、上下文、完整快照、状态、轻客户端/CLI/MCP、stdlib 依赖锁。
- 初检发现的 3 个 P1、2 个 P2 和全部 P3 均已修复并被新增测试覆盖；未发现新的阻塞问题。
- 验证仅使用合成数据、临时 `MEMORY_HOME` 与 loopback 随机端口，未读写生产 BATON、真实记忆或凭据；未 commit/push。

**建议：接受 M2 独立服务。** 用户确认后可将 M2 标记为已验收并进入 M3 智能记忆。

## 9. 用户验收

2026-12-14：用户明确“接受 M2，开始 M3 智能记忆”，M2 独立服务验收通过。后续变更不修改 M2 冻结契约，M3 变更记录在 `m3/`。

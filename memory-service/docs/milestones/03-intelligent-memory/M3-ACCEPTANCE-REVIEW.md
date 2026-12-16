# M3 智能记忆独立复验

状态：**已按 P1 → P2 → P3 完成全部修复并复验通过（2026-12-15）；原始发现保留为审计记录，用户已于 2026-12-15 接受 M3；未 commit/push。**
复核日期：2026-12-14
修复复验日期：2026-12-15
复核范围：`service/retrieval/intelligent.py`、`service/domain/projection.py`、`service/api/app.py`、`adapters/hindsight/http_engine.py`、`workers/projection_worker.py`、`tools/eval_m3.py`、`tools/m3_acceptance.py`、`m3/` 证据与 `tests/test_m3_memory.py`；只用合成数据、临时目录与 loopback 端口，未读写生产 BATON、真实记忆或凭据。

## 1. 结论

> 说明：第 1–8 节保留修复前初验原文作为审计记录；P1/P2/P3 修复状态与 2026-12-15 最终复验证据见第 9 节。

M3 已实现智能检索主路径、投影同步与内部 Worker 协议、Hindsight HTTP 适配器、M3 验收场景以及 v4/shared 评测工具，现有证据表面通过：

- 全套测试 **272 项通过**（含 24 项 M3 测试）。
- `tools/m3_acceptance.py` **6/6** 场景通过。
- `check_import_boundary` **0 违规**（37 文件）。
- `m3/v4-eval.json` 320/320 行契约、状态、硬条件通过；230 个可答案例 Hit@1/Hit@5/证据指标通过；报告行与聚合数一致。
- `m3/hindsight-dependency-lock.json` 38 个运行期源码文件 SHA-256 与当前源码全部匹配。
- 默认关闭项（Reflect、LLM 抽取/观察、私有语义索引、跨版本升级）状态符合文档。

但独立探针发现多处破坏 V3.2 硬规则或隐私清理承诺的缺陷，主要集中在三个面：

1. **投影任务收尾失败**：`cleanup:*` 与 `rebuild:*` 合成任务的 `event_id` 不在 `outbox`，完成后写 `delivery` 触发外键异常并回滚，导致 full rebuild 无法完成、迟到/撤销清理无法收尾。
2. **full rebuild 旧代文档失联**：`projection_map` 不保存旧 generation 的 bank/document 坐标，重建后旧 bank 文档永久残留，后续 revoke/delete 只清当前 generation。
3. **多跳与证据门禁算法缺陷**：连通分量无跳数上限、桥接来源不覆盖路径、答案方向可通过“补充查询缺失词”反转并返回不含所问属性的 `ok` 项；词法/降级路径还绕过硬标识符与多跳门禁。

此外，适配器存在环境代理/重定向脱离 loopback、错误归一化与版本锁缺口；Worker `api_url` 无 loopback 校验；评测器硬条件/阈值实现与 SPEC 不一致；两份大评测证据生成时间早于最终代码字节。

## 2. 复验通过项

| 项目 | 结果 | 证据 |
|---|---|---|
| 全套测试 | **272 项通过** | `python3 -B -m unittest discover -s tests -q` |
| 依赖边界 | **0 违规**（37 文件） | `python3 -I -B tools/check_import_boundary.py --json` |
| M3 验收场景 | **6/6 通过** | `m3/intelligent-memory.json` 与临时输出复跑一致 |
| v4 冻结评测 | 320/320 契约/状态/硬条件，230/230 命中与证据 | `m3/v4-eval.json` |
| 冻结数据完整性 | 清单文件 SHA-256 全部匹配 | `m3/v4-manifest.json` 核对 |
| 依赖锁 | 38 源码文件哈希匹配，stdlib-only | `m3/hindsight-dependency-lock.json` |
| 精确键/回执/冲突 | 单测与 v4 `exact_fact`、`revision_conflict` 通过 | `tests/test_m3_memory.py`、`m3/v4-eval.json` |
| 普通投影路径 | claim/complete/fail、lease/退避/dead_letter、404 delete 幂等有覆盖 | `tests/test_m3_memory.py` |
| 默认关闭 | `/v1/status` 中 reflect/llm_extraction/private_semantic 为 false；`/v1/context` 走词法 | 单测 + 验收场景 |
| shared 诊断 | 320 契约全过、无禁止/禁句引用；失败由跨 copy 同 bank 结构性并列解释 | `m3/shared-eval.json` |

> 说明：v4 报告 `generated_at` 为 22:55:32、运行结束约 23:06:21；`tools/eval_m3.py` 于 23:02:06 修改；shared 于 23:06:30 启动并于 23:19:05 结束；`adapters/hindsight/http_engine.py` 与 `tests/test_m3_memory.py` 于 23:09:58 修改。两份报告都不是由最终源码字节完整跑出的（见 P2-6）。

## 3. P1 发现

### 3.1 P1-1 合成事件任务完成触发 `delivery` 外键失败，清理与重建无法收尾

**位置**：`service/domain/projection.py:226-249`（`_finalize_event`）、`439-466`（`_cleanup_job`）、`661-716`（`full_rebuild`）。

**观察**：`_cleanup_job` 生成 `event_id = f"cleanup:{source_job['job_id']}"`，`full_rebuild` 生成 `event_id = f"rebuild:{generation}:{memory_id}:{revision}"`，两者只写入 `projection_jobs`，没有对应 `outbox.event_id`。但 `_finalize_event` 对任何 job 的 `event_id` 都执行 `INSERT INTO delivery (... event_id ...)`，而 `delivery.event_id` 外键引用 `outbox(event_id)`。因此 Worker 完成 cleanup delete 或 rebuild index 后调用 `complete` 时必然抛出 `sqlite3.IntegrityError: FOREIGN KEY constraint failed`，整个完成事务回滚。

**复现**（合成数据）：

```text
1) create -> index complete -> revoke -> late sync.complete(old index, OK)
   -> materialize() 产生 cleanup:<job_id> 删除任务
   -> worker 删除 stub 文档成功 -> sync.complete(cleanup, status="deleted")
   => sqlite3.IntegrityError: FOREIGN KEY constraint failed
2) sync.full_rebuild() -> 产生 rebuild:2:<memory>:<rev> 任务
   -> worker 建新文档成功 -> sync.complete(rebuild job, status="indexed")
   => sqlite3.IntegrityError: FOREIGN KEY constraint failed
```

现有测试 `test_late_completion_after_revoke_cancels_and_cleans_up`、`test_out_of_order_revoked_index_is_cancelled_with_cleanup` 只在 materialize 后检查 cleanup 处于 pending/in_flight，从未调用 `complete`；`test_full_rebuild_and_stale_epoch` 与 `tools/m3_acceptance.py` 也只 claim 新任务，未 complete。

**影响**：
- `full_rebuild` 的所有新索引任务都无法完成，语义索引在新 generation 永远不 ready，达到重试上限后进入 dead_letter。
- 撤销/删除竞态产生的 `cleanup:*` 删除任务在引擎删除已执行后数据库完成事务失败；任务会持续重试或进入终态失败状态，与引擎实际状态不一致。
- 迟到完成后的引擎清理链路不可依赖，违背“删除/撤销先账本与治理库，再异步清理引擎”的闭环承诺。

**最小修复**：
1. 让合成事件的收尾不写 `delivery`：`_finalize_event` 仅在存在 `outbox` 对应行时写/更新 `delivery` 与 `outbox.done_at`；或为合成任务写入受约束标记并跳过外键消费者记录。需同步处理 `fail` 路径中任何相同写入。
2. 重新审视 cleanup/rebuild 的账本语义：是复用 outbox 还是明确 synthetic event 类型，保证 `complete`/`fail` 对 synthetic 与 outbox 事件都原子且可重入。
3. 补“cleanup complete 成功并标记 deleted”“full_rebuild 所有任务 complete 成功”“cleanup/rebuild fail 重试和 dead_letter”测试，并让 `tools/m3_acceptance.py` 走完整 complete 流程。

### 3.2 P1-2 `full_rebuild` 后旧 generation 引擎文档无跟踪、无清理路径

**位置**：`service/domain/projection.py:661-716`（`full_rebuild` 更新 `projection_map`）、`service/storage/schema.sql`（`projection_map` 主键仅 `(memory_id, revision, engine)`，无 generation 多代映射）。

**观察**：`full_rebuild` 为所有有效修订在 `ms-v<new_generation>-<scope>` 建新 bank 并更新 `projection_map` 到新 bank/document_id，旧 generation 的 pending/in_flight job 被取消，旧 `outbox` 被全部标 done，但旧 generation 的引擎文档没有 delete 任务。由于 `projection_map` 只保存当前单个 bank/document_id，后续 revoke/delete 生成的 `_delete_jobs_for_memory` 只删除当前 generation 的那份文档。

**复现**（在临时合成库中人工插入 synthetic outbox 行绕过 P1-1 后观察）：

```text
gen1 文档写入 stub bank ms-<scope> -> full_rebuild -> gen2 文档写入 ms-v2-<scope>
stub 中同时存在 gen1 与 gen2 文档
revoke(memory) -> materialize cleanup -> worker 删除 gen2 文档
=> gen1 文档仍留在 stub.docs 中，且 projection_map 已无其坐标
```

**影响**：rebuild 后旧副本永久残留在 Hindsight，包含已撤销/已过期/已修改修订的旧文本；撤销或删除无法清理旧 bank，隐私删除承诺不成立。多次 rebuild 还会累积多个不可追踪副本。

**最小修复**：
1. 在 `full_rebuild` 事务内为每个旧文档生成显式 delete job（目标为旧 bank/document_id，事件与 job 带旧 generation）或保留旧 generation 映射表以便删除遍历；至少保证 delete 任务在切换新 map 前可见且可重试。
2. 为 `projection_map` 增加多 generation 映射或独立历史表（schema 变更需同步依赖锁与迁移测试），记录旧 bank/document_id 直到删除完成。
3. 补“rebuild 后 revoke/delete 清理两个 generation 文档”“多次 rebuild 后旧 bank 为空”测试，并核查 full_rebuild 中途失败时的回滚/重试策略（例如地图是否在全部新索引成功后才切换，或至少旧代清理任务不可丢失）。

### 3.3 P1-3 多跳组件无跳数上限，桥接来源不覆盖实际路径

**位置**：`service/retrieval/intelligent.py:522-563`（`_build_components`，仅按共享实体/Jaccard 做无向传递闭包）、`565-586`（`_bridge_partner`）、`588-`（`_resolve_multihop`）、`718` 起 `search`。

**观察**：`_build_components` 对全部 matched 记录构建无向连通分量，没有边数/跳数上限；`_resolve_multihop` 把整个分量当作可达集合，从中选“覆盖查询缺失词最多”的记录作为答案；`_bridge_partner` 只在分量中找任意共享实体的另一条记录，不保证该记录位于从锚点到答案的路径，也不保证路径来源齐全。于是三跳以上链式关系会被当作可答，且证据只拼少量伙伴来源。

**复现**（合成数据，`mode=lexical` 与 `mode=hybrid` 均验证）：

```text
m1 key=service.orion text="service orion routes alpha"        source=src-m1
m2 key=component.alpha text="component alpha connects beta"   source=src-m2
m3 key=component.beta  text="component beta connects gamma"   source=src-m3
m4 key=component.gamma text="component gamma schedule is 09:00" source=src-m4
query "orion schedule"
lexical => ok, items=[m1(src-m1), m4(src-m4)]（m4 无桥接来源）
hybrid  => ok, items=[m4] evidence=[src-m4, src-m3]（缺 src-m1/src-m2，路径为 3 条边）
```

**影响**：
- 违反 V3.2“多跳最多两跳，且答案必须带 `required_source_ids` 桥接来源，缺失则弃答”硬规则。
- 证据不覆盖锚点与完整路径，用户无法核验推导；三跳及以上关系被错误接受，且可能把同分量中词面最匹配但与问题关系无关的记录当答案。

**最小修复**：
1. 改为有向/带边类型的两跳受限扩展：以锚点记录为第 0 跳，沿 entity/bridge 关系最多扩展 2 跳；生成候选答案时记录实际路径（边 + 每条记录及其来源）。
2. 答案只允许来自路径可达终结点，并强校验查询锚点谓词与答案属性方向；缺桥接来源时输出 `insufficient`/弃答。
3. 证据合并必须覆盖路径上锚点记录、桥接记录与答案记录的全部来源，并按 V3.2 `required_source_ids` 校验。
4. 补两跳命中、三跳弃答、缺少任一桥接来源弃答、环/多分量/无关高词面记录不被误答测试。

### 3.4 P1-4 多跳答案方向反转，返回不含所问属性的错误 `ok` 项

**位置**：`service/retrieval/intelligent.py:588-`（`_resolve_multihop` 选 seed 后计算 seed 缺失词，再从整个分量选覆盖缺失词最多的记录）。

**观察**：当 seed 是桥接记录而非锚点、或 seed 缺少查询中的实体词时，算法把“查询中 seed 缺失的词”当作答案应补的属性，于是反选包含该词的记录。方向对称导致返回锚点记录，而不是被问的属性所在记录。

**复现**（2 记录链，lexical 与 hybrid 同现）：

```text
m1 key=service.link       text="service orion delegates rotation to key-rotator." source=src-m1
m2 key=component.schedule text="component key-rotator schedule is 09:00."      source=src-m2
query "orion schedule"
=> status=ok, item.key=service.link, text 为 m1（文本不含 schedule）
   evidence=[src-m1, src-m2]（预期答案为 component.schedule / m2）
```

**影响**：返回 `ok` 但答案文本并非所问属性，属于“有结果但答错”的硬失败；违反 V3.2“引擎/候选排名不可直接作为答案，必须权威复核并满足证据门禁”。现有 v4 未覆盖这种桥接记录排名高于锚点的对抗样本。

**最小修复**：
1. 先根据精确键/hard anchor/词法命中确定查询锚点（seed 必须在锚点集合内，而不是按综合分从分量任选）。
2. 从锚点出发按有向关系扩展，答案必须携带查询所问属性/谓词；不得通过“补 seed 缺失词”反向把锚点当答案。
3. 无合法两跳路径或属性不在目标记录时返回 `insufficient`，不输出 `ok`。
4. 补 seed 排名/内容排序在高分桥接记录时的方向回归测试。

### 3.5 P1-5 词法/降级路径绕过证据门禁与桥接，返回无依据 `ok`/降级结果

**位置**：`service/retrieval/intelligent.py:891` 起 degraded 分支、`946`/`1010` 硬标识符与谓词门禁、`718` 起 `search`。

**观察**：
- `mode=lexical` 的组件只基于 `matched` 记录构建，桥接伙伴若未词法命中则不会进入分量；同时硬标识符/谓词门禁对缺属性问句不触发，锚点记录被直接作为 `ok` 返回。
- `mode=hybrid` 在引擎不可用（`degraded_reason`）时直接返回 degraded items，跳过 `_resolve_multihop`、硬标识符校验与谓词证据门禁；因此包含不存在硬标识符的查询仍返回不匹配记录，甚至是无关记录。

**复现**（合成数据）：

```text
A) lexical: m1 key=service.orion text="service orion routes alpha" source=src-m1
   query "orion 的值是什么？"
   => status=ok item=m1（无组件、非硬锚点谓词门禁未触发，返回无属性答案）

B) engine unavailable, mode=hybrid:
   m1 text="atlas api port is 8001." source=src-m1
   query "atlas api port 9999"
   => status=degraded, items=[m1]（硬标识符 9999 未匹配仍返回 8001）
   query "zeta-service-99 port"
   => status=degraded, items=[m1]（无关项被返回）
```

**影响**：
- 默认 API 检索路径包含词法模式，问句缺属性或桥接要求时仍标 `ok`，违反“有结果不等于 ok/缺失来源则弃答”。
- 降级模式把硬标识符冲突或无匹配项包装成 `degraded` 建议结果；客户端可能把 items 当候选证据直接消费。V3.2 允许降级但要求来源与事实门禁不能被跳过，至少不确定/冲突时不得给出误导性 items。

**最小修复**：
1. 统一检索管线：先在完整可见记录集上构建多跳关系并确定锚点/路径，再分别使用引擎候选 + 词法评分；词法模式也应执行两跳与证据门禁，不能仅以 matched 子集建图。
2. 将硬标识符（精确数字/版本/ID）与谓词证据门禁移到 degraded 分支之前；引擎不可用只影响语义候选召回与 `degraded` 标志，不跳过权威证据校验；硬标识符不匹配或无关查询返回 `insufficient`/空候选并保留 degraded reason。
3. 补 lexical 缺属性弃答、无引擎硬标识符冲突弃答、无引擎无关查询弃答、词法不在 matched 的桥接伙伴仍可参与两跳测试。

## 4. P2 发现

### 4.1 P2-1 适配器受环境代理影响，并被 GET 3xx 重定向带离配置地址

**位置**：`adapters/hindsight/http_engine.py:119-148`（`urllib.request.urlopen`）。

**观察**：默认 `urlopen` 会读取 `HTTP_PROXY`/`HTTPS_PROXY` 环境变量，并自动跟随 3xx。`__init__` 的 loopback guard 只检查 base URL，不能约束实际连接目标与重定向目标。

**复现**：
- 子进程设置 `HTTP_PROXY=http://127.0.0.1:1` 后请求本地 loopback engine `/version`，返回 `unavailable/version unreachable`，说明本地请求被交给代理。
- 本地测试服务器对 GET `/version` 返回 302 到另一本地捕获端口，捕获端收到 `/leaked`；307 POST/PUT 未跟随（返回 307 被归一为 `engine_rejected`）。

**影响**：本地记忆内容、Worker 任务与令牌/请求头可能被发送到外部代理；GET 可跳到任意 URL，绕过“只允许配置的 loopback 地址”。即使当前 loopback 场景，代理环境变量（系统代理）也会导致健康误报或流量外泄。

**最小修复**：使用显式 `urllib.request.build_opener(ProxyHandler({}), HTTPRedirectHandler 子类禁用重定向)`，或改用 `http.client` 直连；对每个连接目标与响应 Location 做 loopback/同源校验，禁止跨 host/port/scheme 重定向；补代理环境、302/301/307 不跟随与拒绝测试。

### 4.2 P2-2 `retain` 缺失元数据抛出未归一化 `ValueError`

**位置**：`adapters/hindsight/http_engine.py:207-213`。

**观察**：`bank_for_scope(metadata.get("tenant_id", ""), ...)` 在 `try` 外执行，缺少 `tenant_id`/`scope_id` 时直接抛原始 `ValueError: tenant_id and scope_id are required`，而不是按适配器契约返回 `EngineOperation.failed(...)` 或统一 `EngineError`、也不映射为 retryable=false 的可报告失败。

**复现**：以空 metadata 调用 `HindsightHTTPEngine.retain(document)`，抛出 `ValueError`。

**影响**：Worker 只捕获 `EngineError`/`EngineOperation`，未预期异常会使任务流程崩溃，重试/失败账本记录不一致；调用方无法得到统一错误码。

**最小修复**：将校验与 bank 解析纳入统一 `try` 并归一化为 `EngineOperation(status=ERROR/UNAVAILABLE, code="invalid_metadata", retryable=False)` 或 `EngineError`；补缺失/非法 tenant_id、scope_id、bank 测试。

### 4.3 P2-3 `/version` 不匹配参考版本时仍宣告全部能力可用

**位置**：`adapters/hindsight/http_engine.py:180-205`，`service/api/app.py:494` 附近 `/v1/status`。

**观察**：`capabilities()` 对 `/version` 返回 `api_version != 1.3.2` 只把 `notes` 改为 unexpected，`capabilities` dict 仍将 health/config/retain/operation_status/recall/document 全部设为 True；`_engine_available()` 因此仍为真，`/v1/status` 的 `semantic` 也为 true。默认“官方 Hindsight 1.3.2 + ONNX rerank 保留，未验收跨版本升级保持关闭”的策略未被运行时执行。

**复现**：stub `/version` 返回 `{"api_version":"2.0.0", ...}`；`engine.capabilities()` 显示全 True，仅 notes 提示 unexpected；`/v1/status` semantic=true。

**影响**：连接到不兼容版本时仍向检索器宣告语义可用，可能产生协议错误或不兼容调用，而不是 fail-closed 降级。

**最小修复**：版本不匹配时（除明确的兼容白名单外）将 capabilities 置为最小 fail-closed 集合（检索相关 false，或 enabled=false），notes/status 记录 `engine_version_mismatch`，并让 `/v1/status` 反映 semantic=false/降级原因；增加版本不匹配测试。

### 4.4 P2-4 Worker `api_url` 无 loopback 安全校验

**位置**：`workers/projection_worker.py:83-100`（`ProjectionWorker.__init__`）。

**观察**：Worker 接受任意 `api_url`；探针传入 `http://example.invalid:9999` 构造成功。与 API server 和 adapter 的 loopback-only 约束不一致，Worker 随后会把 Bearer worker token、任务元数据与记忆文本发往远端。

**影响**：配置错误或恶意环境变量可造成令牌与记忆内容外泄，并让 Worker 声称连接本地服务失败/被劫持。

**最小修复**：与 `service/api/server.py`、`adapters/hindsight/http_engine.py` 共用 loopback URL 校验（只允许 http://127.0.0.1/localhost/[::1]，禁止 userinfo 与 query/path 越界），校验失败抛配置错误；补非 loopback、伪 loopback（如 127.0.0.1.evil.com）、userinfo 测试。

### 4.5 P2-5 评测器硬条件/阈值未完全执行 SPEC，冲突候选未校验来源与禁句

**位置**：`tools/eval_m3.py:310-450`（`score_service_case`）、`516-560`（`check_thresholds`）。

**观察**：
- `required_missing` 只计算而不加入 `violations`；`evidence_ok=False` 与 `answer_text_ok=False` 不使 `hard_ok` 失败，也不进入多数类别的 thresholds 判定（只剩 multi_hop 的 `required_missing_cases` 阈值兜底部分情况）。一个正确配对但文本缺少 `required_phrases`、或漏掉必需来源的回答可能仍以 hard_ok 通过并被计为成功。
- `status == conflict` 分支只检查候选配对，不检查冲突候选的 `source_id` 是否在 allowed、是否命中 prohibited/forbidden 文本。
- `check_thresholds` 的 `if denominator != total: pass` 是空语句，分母不一致（如缺行/多行）被静默放过；阈值比较直接用 `actual >= passed`，未按 SPEC 中分母语义核对（例如 hit5 需以可答案数为分母）。
- 当前 v4 数据实际 `evidence_ok=320/320`、`answer_text_ok=230/230`、prohibited/forbidden 为 0，所以本次分数结论未翻转；但 harness 无法防止后续回归。

**影响**：评测工具会放过违反 SPEC 硬条件的结果，后续调参/回归可能以不真实的高分通过验收；冲突候选的禁止文本泄漏也不会被硬失败。

**最小修复**：
1. 明确将 `required_missing`、`evidence_ok=False`、`answer_text_ok=False`、冲突候选来源非法/禁止文本/禁句纳入 `violations` 与 `hard_ok`；阈值按 SPEC 各类别逐条实现并校验分母与总数。
2. 冲突候选执行与 items 相同的 allowed/prohibited/forbidden 校验。
3. 增加 harness 自测：构造缺 required 来源、缺 required phrase、冲突候选含禁止来源/禁句、分母不一致案例，断言均硬失败或门槛失败；重跑 v4/shared 并记录源码 SHA 与生成时间。

### 4.6 P2-6 大评测证据不是由最终源码字节生成，报告缺少源码指纹

**位置**：`m3/v4-eval.json`、`m3/shared-eval.json`、`adapters/hindsight/http_engine.py`、`tools/eval_m3.py`、`tests/test_m3_memory.py` 的文件时间。

**观察**：v4 于 22:55:32 启动、约 23:06:21 结束；`tools/eval_m3.py` 于 23:02:06 修改；shared 于 23:06:30 启动、23:19:05 结束；`adapters/hindsight/http_engine.py` 与 `tests/test_m3_memory.py` 于 23:09:58 修改。Python 进程启动时加载的文件字节与这些修改前的版本一致，因此 v4/shared 证据不是当前字节的产物（尽管 23:09 改动为 loopback guard 加固、对已跑结果影响可能有限）。报告仅记录 `generated_at`/`elapsed_seconds`，未记录 `source_lock_sha256` 或源码清单哈希；依赖锁在 23:19:45 才生成且与当前源码匹配。

**影响**：严格溯源下，验收证据与交付源码不一致；修复 P1 后本来也必须重跑，但若不建立源码指纹，未来仍会出现“报告旧于代码”的假通过。

**最小修复**：
1. 所有 P1/P2 修复完成后，用最终源码重新运行 M3 单测、boundary、acceptance、v4 与 shared（隔离 Hindsight loopback，合成数据），重写 `m3/*.json`。
2. 在 v4/shared/acceptance 报告中加入 `source_lock_sha256`（与依赖锁同算法）和关键文件 SHA，并在验收报告记录运行前后哈希一致。
3. M3 文档复现命令增加哈希核对步骤。

## 5. P3 发现

- **`mode=lexical` 与 hybrid 降级未覆盖非命中桥接伙伴**（与 P1-5 同源）：例如三记录链查询缺属性时 lexical 返回 `ok m1` 无组件；修复 P1-5 时一并保证完整记录集建图。
- **混合 private/public 同 key/同 memory 双 active 修订**：同 memory rev1 active public、rev2 active private 时，`can_read_private=False` 返回 `ok m1 rev1`，`True` 返回 conflict 双方。无私有权限视图静默把公开项当唯一答案，隐藏了冲突存在性；正常 API 写入不会产生同 memory 双 active，仅直接种子/迁移数据可见。建议定义视图内冲突语义（返回 conflict 并只展示可见候选，或显式过滤后重算冲突），补测试。
- **异步 retain 轮询超时被误判为不可重试终态**：`workers/projection_worker.py:231-300` 中 `_wait_operation` 超时返回 `PENDING` 操作，随后 `error=None`、`retryable=False` 落入失败分支，任务终态 failed 而非按租约/退避重试。默认 `async_retain=False` 暂未触发，建议超时或 PENDING 返回可重试错误并补测试。
- **投影边界状态收尾不足**：`ProjectionSync.claim` 对租约过期达到 `max_attempts` 的 dead_letter 路径未同步更新 `projection_map` 为 failed；`_delete_jobs_for_memory` 只按当前 map `status='deleted'` 选择，历史失败/未知文档可能无清理入口；重复 revoke/delete 可能为已删除映射重复创建 cleanup。需结合 P1-1/P1-2 设计统一账本清理收尾并测试。
- **API 全局锁可能阻塞 200ms 上下文路径**：`service/api/app.py:176` 用 `self._lock` 包裹整个 `handle`，包含同步 `retriever.search` 的引擎 recall（可达数百毫秒到 0.8s）；并发 `/v1/context` 与检索会互相阻塞。建议缩窄锁范围到账本/幂等写入或按请求隔离，避免语义召回阻塞自动上下文。
- **shared 评测阈值检查失效**：`tools/eval_m3.py:516-560` 按 manifest `classes` 名称查 `by_type`，而 shared 的 `by_type` 键为 `shared-*`，导致 shared 报告 thresholds 全部 `missing type`；修复 P2-5 时统一命名并断言阈值对象非空且覆盖全部类别。
- **代码清理小项**：`adapters/hindsight/http_engine.py` 对 `_document_banks[document_id]` 重复赋值（约 260 行）；`_call` 捕获 `BaseException` 会吞掉 `KeyboardInterrupt/SystemExit`，应改 `Exception`；`intelligent.py` 存在重复条件分支/未用参数与局部变量（如 `_explicit_conflicts` 的 `rev_map`、`_resolve_multihop` 部分参数）；`tools/eval_m3.py` `check_thresholds` 的空 `pass` 分支应删除或改为显式失败；`m3_acceptance.py` 的 rebuild 场景只 claim 不 complete，应随 P1-1 更新。

## 6. 测试覆盖缺口

现有 272 项测试没有覆盖以下路径，导致本次 P1 在“全绿”下漏过：

1. cleanup delete 任务与 full_rebuild 任务的 `complete` / `fail` / 重试 / dead_letter 全流程。
2. full_rebuild 后旧 generation 文档清理、连续两次 rebuild、rebuild 中途失败与撤销竞态。
3. 多跳两跳边界（两跳命中、三跳弃答）、桥接来源缺失弃答、锚点/桥接排名反转方向、多分量与无关高词面记录。
4. `mode=lexical` 与引擎不可用 `degraded` 的硬标识符冲突、缺属性问句、无关查询、词法未命中桥接伙伴。
5. 适配器环境代理、301/302/307 重定向、缺失 metadata、`/version` 不匹配、非 loopback Worker URL。
6. 评测 harness 的 required 来源/短语、冲突候选 allowed/prohibited/forbidden、阈值分母与 shared 键名自测。
7. 混合可见性双 active 冲突视图、异步 retain 超时重试、租约 dead_letter 的 projection_map 收尾。

## 7. 建议修复顺序

1. **先修 P1-1 → P1-2**：修正合成事件收尾与 delivery 外键；建立旧 generation 映射/清理任务；补 complete/fail/rebuild/revoke 全流程测试与验收场景。
2. **再修 P1-3 → P1-4 → P1-5**：按“锚点定向、最多两跳、完整路径来源、属性存在才 ok”重写多跳与证据门禁；统一 lexical/degraded 管线；补对抗样本与回归。
3. **修 P2**：适配器禁用代理/重定向、错误归一化、版本 fail-closed、Worker loopback guard；评测器按 SPEC 硬化并加自测；加源码指纹。
4. **修 P3 与文档**：清理边界状态、缩窄 API 锁、整合 shared 阈值、清理死代码；更新 `m3/M3-INTELLIGENT-MEMORY.md` 与证据。
5. **最终复验**：全套单测、boundary、m3_acceptance、隔离 Hindsight 重跑 v4（320 冻结样本不得调参）与 shared，记录最终源码 SHA；再出验收复核结论，等待用户接受 M3。未获验收前不 commit/push。

## 8. 更新记录

| 日期 | 变更 |
|---|---|
| 2026-12-14 | 初版：完成 M3 独立复验，记录 5 P1、6 P2、P3 发现与修复建议；结论为暂不建议接受 M3，待修复复验。 |
| 2026-12-15 | 完成 P1 → P2 → P3 全部修复并通过最终复验：292 项单测、9/9 合成验收、37 文件边界 0 违规、冻结 v4 320/320 契约/状态/硬条件与 230/230 Hit@1/5、源码指纹一致；结论更新为建议接受 M3。 |

## 9. 修复与最终复验（2026-12-15）

按用户指令“按 P1 → P2 → P3 顺序开始修复并复验”，以下逐项记录修复、测试与最终证据；第 3–5 节的原始发现保留作审计记录。

### 9.1 P1 修复

| 编号 | 修复内容 | 代码位置 | 回归验证 |
|---|---|---|---|
| P1-1 | `_finalize_event` 仅在 `outbox` 存在对应 `event_id` 时写 `delivery`/`outbox.done_at`；`fail` 终态同样以 `_outbox_exists` 守卫。`cleanup:*` 与 `rebuild:*` 合成任务 complete/fail 原子可重入，不再触发 delivery 外键异常。 | `service/domain/projection.py` | `ProjectionTest` 全量、`WorkerProtocolTest.test_deleted_memory_cleanup_job_and_idempotent_404_worker`、`test_full_rebuild_and_stale_epoch`、`tools/m3_acceptance.py` 的 `projection_recovery`/`worker_rebuild_cleanup` 完整 complete 流程 |
| P1-2 | `full_rebuild` 在切换 generation 前遍历旧 `projection_map`（覆盖 indexed/pending/deleted/failed），为每个旧 bank/document 坐标创建 `rebuild_cleanup:{generation}:{memory}:{revision}` delete job（`preserve_map=1`）；cleanup 完成不覆盖新代 map 或取消新代 pending 索引；worker 连续两次 rebuild 后旧 bank 文档被清空，revoke 清理新代文档。清理/删除任务按 bank/document 去重，dead_letter 时 map 标记 failed。 | `service/domain/projection.py`、`workers/projection_worker.py` | `ProjectionTest.test_full_rebuild_and_stale_epoch`、`test_retry_backoff_and_dead_letter`、`WorkerProtocolTest.test_full_rebuild_worker_cleans_old_bank_then_revoke_deletes_new`、验收 `projection_recovery`/`worker_rebuild_cleanup` |
| P1-3 / P1-4 | 多跳改为有向、最多两跳的受限路径（`_bounded_paths(max_hops=2)`）；seed 必须本身命中查询锚点，路径目标必须覆盖 seed 缺失的全部请求谓词；按实际路径合并锚点/桥接/答案证据来源，路径方向反转不再成立；直接并列候选成组返回，三跳链与缺少桥接谓词弃答。 | `service/retrieval/intelligent.py` | `IntelligentRetrievalTest.test_multihop_bridge_evidence_and_insufficient`、`test_multihop_two_hop_bound_and_path_evidence`、`test_multihop_three_hops_abstains`、验收 `multihop_abstain_privacy_conflict`/`multihop_bounds_and_evidence` |
| P1-5 | lexical/hybrid/degraded 统一进入数字冲突、硬标识符、谓词与 observation 门禁；降级失败保留 `degraded` 状态与原因但 `items=[]`；硬标识符严格字面复核；主句谓词覆盖 `<0.30` 对语义候选同样生效（防止语义命中伪造缺失属性）；括号副问题不参与主句桥接；CJK 单字/跨词 bigram 处理；无硬标识符时允许通用中文属性短语映射到结构化 key 段；多跳图使用完整权威记录集（含未词法命中的桥接伙伴）；混合私有/公开 active 视图隐藏冲突存在性。 | `service/retrieval/intelligent.py` | `IntelligentRetrievalTest.test_hard_identifier_mismatch_and_predicate_insufficient`、`test_lexical_and_degraded_evidence_gates`、`test_mixed_private_public_active_conflict_view`、`test_multihop_*`、验收 `lexical_degraded_evidence_gates`/`multihop_bounds_and_evidence`；冻结 v4 320/320 状态与硬条件通过 |

### 9.2 P2 修复

- **P2-1**：`HindsightHttpEngine` 使用 `ProxyHandler({})` 显式忽略环境代理与自定义 `_NoRedirectHandler` 拒绝 301/302/303/307/308（`engine_redirect_rejected`），base URL 拒绝 path/query/fragment；测试覆盖代理环境变量、重定向错误关闭。
- **P2-2**：`retain` 的 tenant/scope/bank 元数据解析纳入归一化错误处理，返回 `invalid_metadata`（retryable=false）而非裸 `ValueError`；补非法/缺失 metadata 测试。
- **P2-3**：`/version` 与锁定 1.3.2 不一致时 capabilities fail-closed（全部能力 false 并记录 `engine_version_mismatch`），`/v1/status` 反映不可用；补版本不匹配测试。
- **P2-4**：`ProjectionWorker` 校验 `api_url` 仅 http loopback、无 userinfo/path/query/fragment；禁用代理与重定向；异步 retain 轮询仍 PENDING 时以 `operation_pending_timeout` 可重试失败上报。补非 loopback、重定向、pending 超时测试。
- **P2-5**：`tools/eval_m3.py` 将 `required_missing`、`answer_item_missing`、`required_phrase_missing`、`answer_evidence_missing/invalid`、冲突候选非法来源/禁止文本/禁句纳入硬条件 `violations` 与 `hard_ok`；`check_thresholds` 严格校验案例数、分母等于适用总数、按 SPEC 逐类阈值比较、空 aggregate/缺类失败并支持 shared 前缀键；新增 `tests/test_m3_eval_harness.py` 9 项自测。
- **P2-6**：v4/shared/acceptance 报告新增 `source_lock_sha256`、`source_file_count`、`eval_tool_sha256`/`m3_acceptance_sha256`，与依赖锁同算法；本轮报告均由最终源码重新生成并核对一致。

### 9.3 P3 修复

- 词法与降级多跳使用完整权威记录集构图，非词法命中的桥接伙伴可参与两跳。
- 混合可见性同 memory 双 active 冲突视图按可见候选判断并隐藏不可见候选存在性。
- 异步 retain 仍 PENDING 归为可重试失败。
- `claim` dead_letter 更新 `projection_map` 为 failed；`_delete_jobs_for_memory` 覆盖 `deleted`/`failed` 映射并避免已删除同 bank/document 重复 cleanup；`_cleanup_job` 匹配 bank/document。
- API 全局锁在同步语义引擎 recall 期间临时释放（`engine_call_guard`），上下文路径不被阻塞；补并发上下文测试。
- shared 阈值键名统一为 `type_name` / `shared-{type}`，空结果显式失败。
- 清理重复赋值、`BaseException` 捕获、未用 `rev_map`/参数/局部变量、空 `pass` 分支与验收 rebuild 场景仅 claim 不 complete 的缺口。

### 9.4 最终复验证据（2026-12-15，均使用最终源码字节）

| 检查项 | 结果 | 证据 |
|---|---|---|
| 全套单元测试 | **292 项通过**（M3 35 项 + 评测 harness 9 项） | `python3 -B -m unittest discover -s tests -q` → `Ran 292 tests ... OK` |
| 合成验收 | **9/9 场景通过** | `python3 -I -B tools/m3_acceptance.py --output m3/intelligent-memory.json` |
| 导入边界 | **37 文件，0 违规** | `python3 -I -B tools/check_import_boundary.py --json` |
| 依赖锁与源码 | **38 个运行时源码文件**；`source_lock_sha256 = 62071701f52b15ce64ead037c64b70c1f1e37516f796536ac750fc5c3467264a` | `python3 -I -B tools/m3_dependency_lock.py` → `m3/hindsight-dependency-lock.json` |
| 冻结 v4 端到端 | **320/320 契约/状态/硬条件**；Hit@1/5 230/230，evidence_hit 230/230，evidence_ok 320/320，answer_text_ok 230/230，abstain_clean 80/80，conflict_ok 10/10；hard/status/required/prohibited/forbidden 均为 0；`thresholds.ok=true`；耗时 73.47s | `m3/v4-eval.json`（隔离 Hindsight 1.3.2 `m3_eval`、临时 `MEMORY_HOME`、ONNX rerank，未修改冻结集） |
| 共享压力集诊断 | 契约 320/320；状态 270/320；Hit@1 90/230、Hit@5 150/230；证据命中 90/230、150/230；hard 121/320；abstain_clean 75/80；prohibited 0；forbidden_revived 10；conflict_ok 0/10；耗时 250.63s | `m3/shared-eval.json`（复制语料结构导致并列/跨 case 冲突候选命中，作为诊断信号，不替代 v4 验收） |
| 报告源码指纹 | 三份报告 `source_lock_sha256` 均等于依赖锁与当前源码哈希 | `m3/intelligent-memory.json`、`m3/v4-eval.json`、`m3/shared-eval.json` 与 `m3/hindsight-dependency-lock.json` 核对均为 true |
| 隔离与收尾 | 仅使用合成数据、临时目录、`m3_eval` 隔离库与 loopback；未触碰 `~/.agent-baton`/真实记忆/生产 BATON；评测后已停止隔离 API 与 PostgreSQL | 运行记录与进程检查 |

**结论**：P1/P2/P3 全部闭环，冻结 v4 保持 320/320 与 230/230 命中阈值，证据与最终源码指纹一致。用户已于 2026-12-15 接受 M3；在未获明确提交授权前不 commit、不 push。


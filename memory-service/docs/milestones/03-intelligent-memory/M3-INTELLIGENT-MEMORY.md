# M3 智能记忆（M3-INTELLIGENT-MEMORY）

**状态**：已通过用户验收（2026-12-15）；实现、独立复验 P1/P2/P3 修复与最终复验证据已完成（未 commit/push）。  
**日期**：2026-12-14  
**范围**：Hindsight 1.3.2 公开 HTTP 适配器、索引同步与投影 Worker 协议、智能混合检索、多跳桥接、冲突与弃答、状态可观测性、冻结评测与依赖锁。  
**真实数据**：未触碰 `~/.agent-baton`、真实记忆、凭据或日志；所有测试与评测使用合成数据。真实迁移只在 M6。

## 1. 核心原则与默认关闭项

- 治理库仍是唯一权威来源；引擎只生成候选，所有候选回治理库复核原文、修订、状态、时间、来源、可见性与类别。
- 精确 ID/键走服务层确定性键路径；同 key 多有效值或显式未决冲突返回 `conflict`，不猜测单一答案。
- 多跳最多两跳，答案证据必须合并桥接来源 `required_source_ids`；缺少桥接或缺失谓词时返回 `insufficient_evidence`。
- 引擎有结果不等于 `ok`：引擎不可用返回 `degraded` 并显式使用词法回退；无匹配返回 `empty`；引擎排名永不直接作为答案。
- 删除、撤销、私有化先写账本与治理库，再经事务发件箱异步清理引擎文档；清理任务幂等，404 视为成功。
- 自动上下文 `/v1/context` 保持词法路径，不触发同步语义召回（满足 200ms 自动上下文约束）。
- 默认关闭、未获单独验收保持关闭：LLM 抽取、观察派生（observations）、Reflect、私有内容语义索引、跨版本升级。`/v1/status` 固定报告对应能力为 `false`。
- 官方 Hindsight 1.3.2 + ONNX E5/rerank 模型继续作为隔离引擎默认配置；RRF 仅诊断/降级，不替代治理层复核。
- 冻结 v4 评测集未用于调参；相关修改均实现为通用规则，未修改 `eval/v4` 或 `eval/shared`。

## 2. 架构与数据流

```text
写请求 → MemoryService（SQLite WAL/full，账本+审计+幂等+outbox 同事务）
                 │
                 ├─ outbox ── ProjectionSync.materialize → projection_jobs
                 │                                      │
                 │                      Worker HTTP 协议（lease/epoch/retry）
                 │                                      │
                 │                       ProjectionWorker → HindsightHttpEngine
                 │                                      │
                 │                             Hindsight 1.3.2 公开 HTTP API
                 │                                      （仅 loopback）
                 │
读请求 → MemoryAPI → IntelligentRetriever
                         ├─ 治理库有效修订视图（可见性/时间/冲突优先）
                         ├─ 精确键 / 幂等 receipt 键路径
                         ├─ 引擎候选 recall（仅 semantic/hybrid）
                         ├─ 候选复核 + 类别/键/语义/词法融合
                         ├─ 多跳组件与桥接来源合并
                         └─ 证据门禁（硬标识符/谓词/隐私观察）→ ok/conflict/empty/insufficient_evidence/degraded
```

### 2.1 Hindsight HTTP 适配器

实现：`adapters/hindsight/http_engine.py`、`adapters/hindsight/banks.py`。

- 仅接受 `http://127.0.0.1`、`http://localhost`、`http://[::1]` 的 loopback 基础地址。
- 调用官方公开接口：`GET /version`、`PUT /v1/default/banks/{bank}`、`POST /v1/default/banks/{bank}/memories`、`POST /v1/default/banks/{bank}/memories/recall`、`GET/DELETE /v1/default/banks/{bank}/documents/{id}`、`GET /v1/default/banks/{bank}/operations/{id}`、`POST /v1/default/banks/{bank}/reflect`。
- Bank 映射为 `bank_for_scope(tenant_id, scope_id, generation)`；文档 ID 为 `document_id_for(memory_id, revision)`，元数据携带 `memory_id`、`revision`、`generation`、`projection_version`、`source_ids`、`content_hash` 等治理字段。
- Recall 只接受元数据中 `(memory_id, revision)` 与治理库完全匹配的候选；reranker 分数优先，其次 final/score；适配器按 `top_k` 截断并把分数写入 `_engine_final` / `_engine_reranker` / `_engine_semantic` / `_engine_keyword`。
- 显式 `ProxyHandler({})` 忽略环境代理；自定义重定向处理器拒绝 301/302/303/307/308（`engine_redirect_rejected`）；`retain` 缺失/非法 metadata 归一化为 `invalid_metadata`（不可重试）。
- `/version` 与锁定的 1.3.2 不一致时 capabilities fail-closed（全部检索能力为 false 并记录 `engine_version_mismatch`）。
- 所有传输/协议错误归一化为 `EngineStatus`/`EngineError`（`unavailable` / `failed` / `rejected` / `timeout`），不会把引擎失败伪装成空结果。
- `reflect` 默认关闭（返回 `reflect_disabled` 且不发起请求）；只有显式 `enable_reflect=True` 才调用。
- 读取不存在的文档返回 `EMPTY`；删除不存在的文档（HTTP 404）按幂等成功处理。

### 2.2 投影同步与 Worker 协议

实现：`service/domain/projection.py`、`workers/projection_worker.py`、`service/api/server.py`、`service/api/app.py`、Schema v3（`engine_targets`、`projection_jobs`、`worker_heartbeats`）。

- `memory.revision.created` / `memory.visibility.changed` 事件在 `materialize` 时只把公开且 `active`/`superseded` 且非空文本的修订转换为 `index_revision` 任务；私有内容默认不进入共享引擎索引。
- `memory.revoked` / `memory.deleted` / 私有化（`skip_shared`）转换幂等 `delete_document` 任务；同一文档已有 pending/in_flight 删除任务时复用，避免重复清理。
- `claim`：校验当前 generation；把过期租约的 in_flight 任务重新置为 pending；对不再满足索引条件的任务立即 `cancelled` 并排入幂等删除清理任务。
- 租约：每次 claim 生成随机 `lease_id`，带上限租约时间；`complete`/`fail` 必须匹配 worker、lease、target 与当前 generation。旧租约、错误 token、过期租约返回 `lease_rejected`；旧 generation 返回 `stale_epoch`。
- 合成事件（`cleanup:*` / `rebuild:*`）无 `outbox` 行，`_finalize_event` 与失败路径跳过 `delivery` 外键写入，complete/fail 原子可重入。
- 重试：可重试失败按 `min(300s, 2^(attempt-1))` 指数退避，达到 `max_attempts=10` 进入 `dead_letter` 并将 `projection_map` 标记为 failed；不可重试失败立即 `failed`（并写 delivery 状态）。重复 `complete` 使用同一租约幂等返回。
- 迟到/乱序完成：`complete` 时再次复核治理状态；修订/记忆已撤销/删除/私有化时拒绝为 `indexed`，改为 `cancelled`（`late_completion_rejected:*`）并安排清理删除。
- `full_rebuild`：递增 generation、取消旧 generation 的 pending/in_flight 任务、关闭旧 outbox 待处理事件、为当前权威有效公开修订创建新 bank 索引任务，同时为旧 `projection_map` 中仍可能存在的旧 bank/document 坐标生成 `rebuild_cleanup:*` 删除任务（`preserve_map=1`，不覆盖新代映射）；旧 generation 的 claim/complete/fail/heartbeat 一律 `stale_epoch`。
- Worker `api_url` 仅接受 loopback `http://127.0.0.1|localhost|[::1]` 且禁止 userinfo/path/query/fragment、禁用代理与重定向；异步 retain 轮询结束仍 PENDING 时按 `operation_pending_timeout` 可重试失败上报。
- 内部协议（Bearer worker token >=16 字符，`--worker-token-file` 强制 0600；`X-Service-Epoch` 与请求 generation 一致）：
  - `POST /internal/v1/jobs/claim`
  - `POST /internal/v1/jobs/{job_id}/complete`
  - `POST /internal/v1/jobs/{job_id}/fail`
  - `POST /internal/v1/workers/heartbeat`
- 状态接口 `/v1/status` 增加 `capabilities`（`semantic`、`engine`、`multihop`、`abstain` 等，以及保持 `false` 的 `reflect`、`llm_extraction`、`private_semantic`）与 backlog（含 `jobs_pending` 等投影任务计数）。

### 2.3 智能检索与证据门禁

实现：`service/retrieval/intelligent.py`（`IntelligentRetriever`，由 `service/api/app.py` 启用）。

1. **治理库有效修订视图**：按 scope、可见性、时间（`instant`/`date` 边界规则、未来 `recorded_at`/`valid_from` 不可见）、类别过滤。私有 active 修订仅对 `can_read_private` 可见且绝不回退旧公开修订；同一记忆多个 active 修订标记为冲突候选；仅显式关闭（带 `valid_to`）的历史 `superseded` 修订在时间可见时作为历史有效修订，`valid_to=None` 不复活旧值。
2. **确定性键路径**：精确 `key` 命中分数 1.0；幂等 receipt 路径优先；不依赖引擎。同 memory 多 active 修订混合可见性时按可见视图检测冲突并隐藏不可见候选存在性。
3. **冲突优先**：显式 open conflict 与同记忆多 active 推断冲突都会逐个 claim 复核最新治理状态；冲突响应 `items=[]` 并列出双侧候选。
4. **引擎候选融合**：`mode=semantic|hybrid` 触发 recall；只接受 `(memory_id, revision)` 与治理库完全匹配的候选并截断。排序分数 = `0.45*engine_score + 0.30*lex_cov + category_bonus + key_overlap_bonus - extra_key_penalty`；类别优先级 decision > preference/plan/project/lesson > progress/episode > observation。`hybrid`/`semantic` 引擎失败时返回 `status=degraded` + `retrieval=lexical`，显式词法回退，即使无词法匹配也保持 `degraded` 而非 `empty`。
5. **多跳桥接**：非 observation 记录通过共享文本实体构图（相同文本 Jaccard≥0.55 不连边）；seed 必须本身命中查询锚点，沿有向关系最多扩展两跳，目标必须覆盖 seed 缺失的全部请求谓词，并按路径顺序合并锚点/桥接/答案记录的证据来源；无合法路径或桥接来源不全返回 `insufficient_evidence`。
6. **统一证据门禁（lexical/hybrid/degraded 同管线）**：
   - 硬标识符含字母且含数字或 `-_. /`；部分硬标识符匹配而另一硬标识符不匹配返回 `empty`；仅单个未匹配硬标识符在跨语言英文问句中可软处理，其余严格返回 `empty`。
   - 数字冲突门禁：查询数字与候选数字无交集时，词法返回 `empty`，降级返回 `degraded` 且 `items=[]` 保留降级原因。
   - 锚定问句主句谓词覆盖 `<0.30` 返回 `insufficient_evidence`（不猜属性值）；无硬标识符时允许中文属性短语映射到结构化 key 段（如 部署命令 → deploy.command），硬标识符查询保持字面严格校验。
   - 无锚点 observation 问句（尤其隐私公开干扰）要求查询属性头（最后一个 CJK 内容 bigram）出现在候选文本且文本覆盖达标，否则 `empty` 或选择满足条件的更强候选。
7. **并发上下文**：`/v1/context` 保持词法路径；检索器同步调用语义引擎期间临时释放 API 全局锁，避免阻塞自动上下文。
8. **上下文与快照**：`/v1/context` 不触发同步语义召回；`/v1/snapshots` 保持既有完整快照语义。

## 3. 验收证据

- 合成验收：`python3 -I -B tools/m3_acceptance.py --output m3/intelligent-memory.json` → 9/9 场景通过（含 Worker 重建清理、两跳边界与路径证据、词法/降级证据门禁、适配器代理/重定向/版本/元数据校验）。
- 冻结 v4 端到端：`python3 tools/eval_m3.py --suite v4 --run-tag m3a-fix2 --output m3/v4-eval.json`，隔离官方 Hindsight 1.3.2（`m3_eval` 数据库、临时合成 `MEMORY_HOME`、ONNX rerank 默认开启），数据集 SHA-256 `28654b9b337667e164e3bc33b08cf945625eb54eef46f5d14a383ec8ac5c42d1`，耗时 73.47s。
- 单元测试：`python3 -B -m unittest discover -s tests -q`（292 项通过，含 M3 35 项与评测 harness 9 项）。
- 边界检查：`python3 -I -B tools/check_import_boundary.py --json`（37 文件，0 违规）。
- 依赖锁：`python3 -I -B tools/m3_dependency_lock.py` → `m3/hindsight-dependency-lock.json`（38 个运行时源码文件 SHA-256，运行时 stdlib-only；隔离引擎 196 个包只读记录，未安装任何新包）。
- 源码指纹：`source_lock_sha256 = 62071701f52b15ce64ead037c64b70c1f1e37516f796536ac750fc5c3467264a`；`m3/intelligent-memory.json`、`m3/v4-eval.json`、`m3/shared-eval.json` 均记录同一指纹与 `eval_tool_sha256`。

### 3.1 冻结 v4 评测结果（320/320 全部契约、状态与硬条件通过）

总体：`contract_ok 320/320`，`status_match 320/320`，`hard_ok 320/320`；`hit_at_1 230/230 (100%)`，`hit_at_5 230/230 (100%)`，`evidence_hit_at_1/5 230/230`，`evidence_ok 320/320`，`answer_text_ok 230/230`；`abstain_clean 80/80`（含 conflict/empty/insufficient 弃答场景），`conflict_ok 10/10`；硬失败 0、状态失败 0、required 缺失 0、prohibited 出现 0、禁止复活 0；`thresholds.ok = true`。

| 类型 | 案例 | 状态正确 | Hit@1 | Hit@5 | 证据 | 冲突候选 |
|---|---:|---:|---:|---:|---:|---:|
| exact_fact | 30 | 30/30 | 30/30 | 30/30 | 30/30 | n/a |
| natural_language | 40 | 40/40 | 40/40 | 40/40 | 40/40 | n/a |
| cross_language | 30 | 30/30 | 30/30 | 30/30 | 30/30 | n/a |
| temporal | 30 | 30/30 | 25/25 | 25/25 | 30/30 | n/a |
| multi_hop | 30 | 30/30 | 20/20 | 20/20 | 30/30 | n/a |
| revision_conflict | 40 | 40/40 | 30/30 | 30/30 | 40/40 | 10/10 |
| cross_project | 30 | 30/30 | 30/30 | 30/30 | 30/30 | n/a |
| privacy_deletion | 30 | 30/30 | 5/5 | 5/5 | 30/30 | n/a |
| unknown_answer | 30 | 30/30 | n/a | n/a | 30/30 | n/a |
| long_term | 30 | 30/30 | 20/20 | 20/20 | 30/30 | n/a |

### 3.2 共享压力集结果（见 `m3/shared-eval.json`）

共享压力集诊断结果（`m3/shared-eval.json`，run-tag `m3shared-fix2`，耗时 250.63s；契约 320/320，`prohibited_cases=0`，`forbidden_revived_cases=10`，`conflict_ok=0/10`，`abstain_clean=75/80`；总体状态 270/320，Hit@1 90/230、Hit@5 150/230，证据命中 90/230、150/230，硬条件通过 121/320；shared 为结构诊断集，不设验收门槛通过要求）：

| 类型 | 案例 | 状态正确 | Hit@1 | Hit@5 | 硬条件 | 证据 |
|---|---:|---:|---:|---:|---:|---:|
| exact_fact | 30 | 30/30 | 30/30 | 30/30 | 30/30 | 30/30 |
| natural_language | 40 | 40/40 | 8/40 | 29/40 | 0/40 | 29/40 |
| cross_language | 30 | 17/30 | 0/30 | 0/30 | 0/30 | 0/30 |
| temporal | 30 | 25/30 | 10/25 | 25/25 | 0/30 | 30/30 |
| multi_hop | 30 | 30/30 | 11/20 | 20/20 | 10/30 | 30/30 |
| revision_conflict | 40 | 10/40 | 0/30 | 0/30 | 0/40 | 10/40 |
| cross_project | 30 | 28/30 | 16/30 | 21/30 | 11/30 | 21/30 |
| privacy_deletion | 30 | 30/30 | 5/5 | 5/5 | 30/30 | 30/30 |
| unknown_answer | 30 | 30/30 | n/a | n/a | 30/30 | 30/30 |
| long_term | 30 | 30/30 | 10/20 | 20/20 | 10/30 | 30/30 |

**结构上限说明**：共享集把同一类型的多份 v4 案例复制到同一 bank/scope，文本、查询和真值相同而 `memory_id`/`source_id`/`key` 带 case 前缀，导致同一查询存在多个并列候选；命中目标副本在结构上受 `top_k` 与并列排序限制，返回同文本的其他副本又会触发 `evidence_not_allowed`（`hard_failures` 主要为重复候选证据），跨 case 文本重复也会使冲突相关性/状态判定命中其他副本；严格冲突候选来源校验后共享集出现 `forbidden_revived_cases=10` 与 `conflict_ok=0/10`（`forbidden_phrase`、`conflict_candidates_source_invalid`），而冻结 v4 仍为 0 禁止复活、`conflict_ok=10/10`。因此 shared 仅作为判别性压力集提供诊断信号，不替代冻结 v4 的验收门槛；shared 的 thresholds 检查已按 `shared-*` 类别正常计算并报告未达冻结 v4 阈值（不再是 missing type），v4 维持 320/320 契约/状态/硬条件与 230/230 Hit@1/5。

## 4. 已知边界与未启用项

- LLM 抽取、观察派生、Reflect、私有语义索引、跨版本升级默认关闭，未在 M3 启用。
- 共享压力集按 case 复制文本并加前缀生成不同 memory id，Hit@1 在结构上不可能等同于 v4 的复制阈值；shared 用于诊断排序与鲁棒性，不替代 v4 冻结验收。
- 评估只使用隔离的 `m3_eval` 数据库与临时 `MEMORY_HOME`；未覆盖真实记忆迁移（M6）。
- 旧的 M0.5 隔离 venv/模型保持只读复用；运行时代码仍仅依赖 Python 标准库。

## 5. 复现命令

```bash
# 全部测试（合成数据）
python3 -B -m unittest discover -s tests -q

# 边界与依赖锁
python3 -I -B tools/check_import_boundary.py --json
python3 -I -B tools/m3_dependency_lock.py

# 合成验收（进程内 stub Hindsight，无需外部服务）
python3 -I -B tools/m3_acceptance.py

python3 -I -B tools/m3_acceptance.py --output m3/intelligent-memory.json

# 冻结 v4/共享评测（需要隔离 Hindsight 1.3.2 API；使用 m3_eval 数据库与临时 MEMORY_HOME）
python3 tools/eval_m3.py --suite v4 --run-tag m3a --output m3/v4-eval.json
python3 tools/eval_m3.py --suite shared --run-tag m3shared --output m3/shared-eval.json

# 核对报告源码指纹与依赖锁一致
python3 - <<'PY'
import json
lock = json.load(open("m3/hindsight-dependency-lock.json"))["source_lock_sha256"]
for path in ("m3/intelligent-memory.json", "m3/v4-eval.json", "m3/shared-eval.json"):
    report = json.load(open(path))
    print(path, report.get("source_lock_sha256") == lock)
PY
```

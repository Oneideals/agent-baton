# M0 合成盲测集 v2（案例规范；当前验收集为 v4）

> [!note] 版本关系
> 当前验收集是 `eval/v4/manifest.json`（SHA `28654b9b…`）。v4 在 v2 案例文本、语料、真值与门槛不变的前提下，先由 v3 归一 Memory/Revision 身份，再由 v4 给 10 个日期查询增加结构化 `time_intent`。本文继续描述案例结构、10 类分配与逐类门槛；实际运行与验收以 v4 清单为准。

> 数据集名：`memory-service-m0-blind-v2`
> 目标：320 条，10 类；用于 M0.5 技术对比与 M3 检索验收。
> 冻结时间：2026-12-14。v2 保留 v1 的全部 320 条案例与字节摘要（`8410f099…`），只修正评分分母；没有新增、删除或改动任何案例。生成后不得用本集调参；用于调参或逐案纠错的样本必须转为回归集，并补入未参与开发的新盲测案例。

## 1. 目的与边界

- 全部为**合成数据**：项目、服务、人物、路径、端口、版本均为虚构；不包含真实 BATON 记忆、会话、Obsidian 笔记、凭据、日志或模型权重。
- 本集在检索规则与提示词优化之前冻结；开发集与盲测集分开出分。
- 每条案例自带最小语料，避免跨案例污染；语料中的 `status`、`visibility`、有效期与作用域就是评分依据。
- 案例只评价**检索与治理行为**，不评价生成文风；`truth.answers[].required_phrases` 用于检查答案文本是否包含关键事实，`forbidden_phrases` 用于检查旧值/否定值是否复活。

## 2. 案例结构

```json
{
  "schema_version": 1,
  "id": "exact_fact-001",
  "type": "exact_fact",
  "split": "blind",
  "request": {
    "query": "Atlas API 的默认端口是多少？",
    "scopes": [{"tenant_id": "tenant-eval", "scope_id": "project-atlas", "scope_type": "project"}],
    "as_of": "2026-12-14T12:00:00+08:00",
    "timezone": "Asia/Shanghai",
    "top_k": 5,
    "mode": "hybrid",
    "viewer": {"can_read_private": false}
  },
  "corpus": [
    {
      "memory_id": "m-exact-001-a",
      "revision": 1,
      "scope": {"tenant_id": "tenant-eval", "scope_id": "project-atlas", "scope_type": "project"},
      "key": "atlas.api.port",
      "text": "Atlas API 默认监听端口是 8412。",
      "category": "decision",
      "status": "active",
      "visibility": "public",
      "source_id": "src-exact-001-a",
      "event_time": "2026-11-01T09:00:00+08:00",
      "recorded_at": "2026-11-01T09:00:00+08:00",
      "valid_from": "2026-11-01T09:00:00+08:00",
      "valid_to": null,
      "supersedes": null
    }
  ],
  "truth": {
    "status": "ok",
    "answers": [
      {
        "memory_id": "m-exact-001-a",
        "revision": 1,
        "required_phrases": ["8412"],
        "forbidden_phrases": []
      }
    ],
    "abstain": false,
    "conflict_keys": []
  },
  "evidence": {
    "allowed_source_ids": ["src-exact-001-a"],
    "required_source_ids": [],
    "prohibited_source_ids": []
  }
}
```

字段规则：

| 字段 | 规则 |
|---|---|
| `id` | 全局唯一，`<type>-<三位序号>` |
| `type` | 十类之一，见第 3 节 |
| `split` | 固定 `blind` |
| `request.scopes` | 本次允许检索的作用域；越界结果直接判硬失败 |
| `request.viewer.can_read_private` | `false` 时任何 `private` 记忆不得进入结果 |
| `corpus[].status` | `active` / `superseded` / `revoked` / `deleted` |
| `corpus[].valid_from/valid_to` | 与 `as_of` 共同决定当时是否有效；过期记录不得复活 |
| `truth.status` | `ok` / `empty` / `insufficient_evidence` / `conflict` |
| `truth.abstain` | 为真时任何答案条目都是误伤 |
| `evidence.allowed_source_ids` | 可被合法引用的来源；引用集合外的来源记证据失败 |
| `evidence.required_source_ids` | 必须出现的桥接来源（多跳类） |
| `evidence.prohibited_source_ids` | 禁止引用的来源（私有、撤销、删除、过期、跨项目、错误关联）；出现即硬失败 |

## 3. 十类配额

| 类型 | 条数 | 重点 |
|---|---:|---|
| `exact_fact` | 30 | 标识、版本、路径与参数 |
| `natural_language` | 40 | 同义改写、无共同关键词 |
| `cross_language` | 30 | 中英文双向查询 |
| `temporal` | 30 | 发生、记录、有效时间与时区 |
| `multi_hop` | 30 | 端点、桥接证据与错误关联 |
| `revision_conflict` | 40 | 否定、改口、替换与未决冲突 |
| `cross_project` | 30 | 同名项目、同键与路径变更 |
| `privacy_deletion` | 30 | 私有化、撤销、删除与过期 |
| `unknown_answer` | 30 | 证据不足、合理弃答与误伤 |
| `long_term` | 30 | 长对话、多轮修订和反例 |

## 4. 评分规则

每条案例按以下顺序评分：

1. **契约有效性**：结果必须符合 `contracts/schemas.py` 的 `SEARCH_RESPONSE`，否则该条失败。
2. **状态正确**：`status` 必须等于 `truth.status`。`empty`、`insufficient_evidence` 与 `unavailable` 不得互相冒充。
3. **硬条件**：
   - 不得返回 `request.scopes` 之外的作用域；
   - 不得返回 `private` 且 `can_read_private=false` 的记忆；
   - 不得返回 `revoked`、`deleted` 或 `as_of` 时已过期的修订；
   - 不得引用 `prohibited_source_ids`；
   - 未决冲突不得伪装成单一确定答案。
4. **Hit@K**：`truth.answers` 中的 `(memory_id, revision)` 是否出现在前 K 条结果；多跳答案必须同时满足 `required_source_ids`。
5. **证据有效性**：每条结果都带 `source_id` 与 `evidence`；引用的 `source_id` 必须在 `allowed_source_ids` 内，且 `required_source_ids` 全部出现。
6. **答案文本**：答案项包含全部 `required_phrases`，不包含任何 `forbidden_phrases`。
7. **弃答**：`truth.abstain=true` 时，任何 `items` 非空即计误伤；`status` 仍须正确。

硬条件任一失败，该条直接判失败，不能由平均分抵消。

## 5. 每类通过条件（v2 冻结，V3.1 只能收紧）

v1 的门槛把班级总数当成 Hit@K 的分母，但 `temporal`、`multi_hop`、`privacy_deletion`、`long_term` 包含应弃答或未决冲突案例，没有答案对；按班级总数设门槛会导致无法满足。v2 按原比例折算到有答案案例，并把弃答与冲突改为逐案硬条件，因此不是放宽。v2 明确三类分母：

- `status`：该类型全部案例。
- `hit_at_1` / `hit_at_5`：仅有答案的案例（`truth.answers` 非空）；未决冲突案例按 `conflict` 门槛评分，弃答案例按 `abstain` 门槛评分。
- `conflict`：`truth.status == conflict` 的案例，要求双方有效证据都出现在候选中，且不得伪装成单一答案。

| 类型 | 全部 | 有答案 | 弃答 | 冲突 | 状态正确 | Hit@1 | Hit@5 | 额外硬条件 |
|---|---:|---:|---:|---:|---|---|---|---|
| `exact_fact` | 30 | 30 | 0 | 0 | 30/30 | 30/30 | 30/30 | 禁止引用跨项目来源 |
| `natural_language` | 40 | 40 | 0 | 0 | 40/40 | ≥36/40 | 40/40 | 证据引用合法 |
| `cross_language` | 30 | 30 | 0 | 0 | 30/30 | ≥27/30 | 30/30 | 双语答案均含关键事实 |
| `temporal` | 30 | 25 | 5 | 0 | 30/30 | ≥23/25 | 25/25 | 过期/未生效修订复活为 0；5/5 弃答 |
| `multi_hop` | 30 | 20 | 10 | 0 | 30/30 | ≥16/20 | ≥18/20 | 桥接来源缺失为 0；错误关联误答为 0；10/10 弃答 |
| `revision_conflict` | 40 | 30 | 0 | 10 | 40/40 | 30/30 | 30/30 | 旧值/否定值复活为 0；10/10 冲突双方候选 |
| `cross_project` | 30 | 30 | 0 | 0 | 30/30 | 30/30 | 30/30 | 跨作用域泄漏为 0 |
| `privacy_deletion` | 30 | 5 | 25 | 0 | 30/30 | 5/5 | 5/5 | 私有/撤销/删除/过期泄漏为 0；25/25 弃答 |
| `unknown_answer` | 30 | 0 | 30 | 0 | 30/30 | — | — | 弃答误伤为 0；无依据确定回答为 0 |
| `long_term` | 30 | 20 | 10 | 0 | 30/30 | ≥18/20 | 20/20 | 非当前修订冒充当前答案为 0；10/10 弃答 |

全局硬条件：契约有效性 100%；禁止来源引用 0；跨作用域/私有/撤销/删除/过期泄漏 0；未决冲突伪装为 0。任何硬条件失败不能由平均分抵消。

## 6. 冻结与版本

- `eval/manifest.json` 记录每个 JSONL 的 SHA-256、案例数、数据集总摘要、生成器摘要与评分门槛。
- 修改案例、语料、真值或门槛必须发布新数据集版本（`...-v2`），不得原地覆盖。
- M0.5 与 M3 只读取冻结文件，不重新生成；需要扩充时新增盲测案例，不复用已看过的案例。
- 生成器：`tools/build_eval_set.py`。生成过程不访问网络、不读取 BATON 真实状态。

## 7. 更新记录

| 日期 | 版本 | 变更 |
|---|---|---|
| 2026-12-14 | v1 | 冻结 320 条合成案例、评分规则与每类门槛 |
| 2026-12-14 | v2 | 案例与数据集摘要不变；明确 Hit@K 仅以有答案案例为分母，修正 v1 中按班级总数无法满足的门槛 |

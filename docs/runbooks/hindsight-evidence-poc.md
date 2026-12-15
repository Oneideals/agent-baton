# Hindsight 数值证据充分性 PoC

## 1. 结论与边界

已实现可选的、确定性原文检查层：**相关不等于有答案，排序分数不能证明具体值存在。** 首批只覆盖随机种子、重试次数上限与超时时长。不会调用 LLM，不修改生产 `Store.recall`、MCP、Fleet 或 Hooks，也不默认启用前一轮未通过验收的分数阈值。

在本地 Hindsight **1.3.2**、无 LLM 模式、纯合成记忆上，19 条数值查询取得：

| 检查项 | 未加证据门禁的融合召回 | 加证据门禁后 |
| --- | --- | --- |
| 有答案查询正确来源 Recall@5 | 9/9 | 9/9 |
| 有答案查询值、单位、来源全部正确 | 未提供值证明，不能作此声明 | 9/9 |
| 无答案查询非空候选 / 非空答案来源 | 10/10 | 0/10 |
| 后端回退 | 0 | 0 |

前一列表示非空检索候选，不表示模型实际生成过错误答案。本实验没有生成回答；门禁后的输出是能够支持数值的记忆与证明片段。

**合成集通过不等于生产就绪。** 该数据集是针对已知缺陷编写的回归集，不是未见过的生产基准。本页记录首批数值实验；后续已扩展 [文件路径证据 PoC](hindsight-path-evidence-poc.md)。算法、版本以及任意自然语言实体消歧仍未覆盖，前一轮通用拒答策略的 `accepted=false` 结论仍然有效。

## 2. 实现与证据契约

- 识别器：[baton_evidence.py](../../scripts/baton_evidence.py)。只依赖 Python 标准库。
- 检索接入：[hindsight_recall_poc.py](../../scripts/hindsight_recall_poc.py)，显式开启 `--require-evidence`。
- 数值评估：[hindsight_evidence_poc.py](../../scripts/hindsight_evidence_poc.py)。复用原始合成记忆，追加数值与生命周期样本。
- 数据集：[hindsight_evidence.json](../../tests/fixtures/hindsight_evidence.json)，9 个正例、10 个负例。

每个证明包含：`source_id`、`memory_key`、`attribute`、`value`、`unit`、`quote`、`start`、`end`。`value` 是规范化十进制字符串；`quote` 必须严格等于原文 `summary[start:end]`。偏移是 Python 字符串字符位置，不是 UTF-8 字节位置。

| 属性 | 首批明确写法示例 | 规范单位 |
| --- | --- | --- |
| `random_seed` | `RNG seed=0`、`随机种子固定为42`、`ingest_seed=42` | `integer` |
| `retry_limit` | `max_retries=4`、`重试次数上限为两次`、重试来源中的 `上限三次` | `integer` |
| `timeout` | `超时为500毫秒`、`timeout is 2 minutes` | `seconds` |

支持阿拉伯整数、有限十进制时长与一部分规范中文数字；时长使用 `Decimal` 精确换算，500 毫秒输出 `0.5` 秒。零是有效值，不当作缺失。种子允许有符号整数；重试次数和时长不能为负。缺单位的时长、非整数种子 / 次数、范围、复合时长、千分位等不支持的写法保守拒绝，而不是截断成另一个数。

询问词覆盖“多少、几次、多长、多久、具体值、数值”及 `what / which / how many / how long / value`，再结合上述属性词识别。明确要求 `具体值 / 数值 / value` 但属性不认识时返回 `unsupported_value`。不是本次数值询问的普通 Recall 返回 `not_applicable`，保持原检索行为；不能把这种状态理解成答案证据充分。

## 3. 防误答规则

### 3.1 原文和作用域

1. 只认 BATON 当前有效、公开、当前项目或全局作用域的规范 `summary`。Hindsight 返回的文字永远不能补出值。
2. 仍先选择同 Key 最新事件，再排除 private、过期、superseded 等状态；不能复活旧公开版本。
3. **所有当前作用域的有效记忆参与冲突检查**，不是只看后端 top-k。因此低排名或漏召回的矛盾值也会触发 `conflicting`。
4. 通过证据检查不等于自动召回：只能返回原本已被语义或关键词检索取到的候选。无候选时为 `filtered_by_retrieval`，不会凭扫描结果伪造语义检索成功。

### 3.2 属性与主体绑定

- 相邻的线程数、重试次数不能当作种子。历史“已重试 3 次”不能当作配置的重试上限。
- backtick 引用和 snake_case 主体必须绑定到同一证明子句，或无其他命名主体的单事实 Key。`ingest_seed` 不能使用 `export_seed` 的值；`refresh_token` 不能借用另一条网络重试规则的上限。
- 普通自然语言主体没有通用实体解析；本实现不提供任意“哪个任务的哪个参数”的正确性保证。
- 同一属性出现不同值就拒答，排名高低不解决矛盾。单位换算后相同的时长不算矛盾。
- 多属性查询要求一条来源同时给出全部属性，不拼接多条部分事实。
- 未知、未配置、示例、旧配置、可能、否定等限定词会使当前子句不可作为证明。逗号不切断限定词，防止把 `seed=42, example only` 截成事实。

### 3.3 检索与回退

门禁同时过滤语义分支、RRF 的关键词分支以及显式 Key 救援；关键词命中不能绕过缺失证据。后端异常时仍对当前来源进行检查，仅能返回有证明的规范 baseline；`fallback=true` 始终保留，不能计为成功的 Hindsight 评估。

`related` 单独记录未经数值门禁的相关记忆。它是背景资料，不是答案来源，不能自动作为可回答的证据。`proofs` 仅包含实际返回的来源。

状态包括：`supported`、`missing`、`conflicting`、`unsupported_value`、`filtered_by_retrieval`、`not_applicable`。

## 4. 本轮验证

原失败问题“网络重试使用的 jitter 随机数生成器种子是多少”：未加门禁时仍召回 `retry-policy` 等相关记忆；加门禁后为 **`missing`、空答案、无证明**，不会使用“上限三次”回答种子。

其余验证覆盖：合法零值种子、中英文查询、具名种子、毫秒换算、中文上限、冲突值、缺失主体、private / expired / 示例数值、错误项目、全局隔离以及未知数值属性。独立协议测试还覆盖后端伪造数值、词法绕过、隐藏冲突、异常回退、精确片段偏移和普通 Recall 不变。

原始 16 条非数值 Recall 回归在同一候选上开启门禁前后完全一致：融合正例 Recall@5 仍为 12/14，原始两个非数值无答案问题仍有 2/2 非空候选。因此本轮没有解决所有无答案检索问题。

首轮真实运行的中位增强耗时约 85 毫秒，p95 约 179 毫秒；重复运行约 96 / 269 和 111 / 238 毫秒，均与全仓测试并行。这些只是观测值，不是受控性能基准。耗时包含本机 HTTP、每作用域请求和当前来源扫描；没有将它与之前不同语料的实验作性能对照，未验证大型记忆库扫描成本。

## 5. 复现

按 [Recall PoC 指南](hindsight-recall-poc.md) 启动仅监听本机回环的无 LLM 服务。不要导入真实记忆，不要把 bank ID 当作认证。

```bash
# 离线语法 / 生命周期检查：扫描全部当前合成来源，不声称检索增强
python3 scripts/hindsight_evidence_poc.py

# 实际检索：同一批候选上对比无门禁融合与数值证据门禁
python3 scripts/hindsight_evidence_poc.py --live --timeout 30 \
  --output /tmp/hindsight-evidence-results.json

# 原始检索 PoC 中显式启用数值门禁，仍不默认设分数阈值
python3 scripts/hindsight_recall_poc.py --live --require-evidence

# CI 不需要 Hindsight 或模型依赖
python3 -m pytest -q tests/test_baton_evidence.py \
  tests/test_hindsight_evidence_poc.py tests/test_hindsight_recall_poc.py \
  tests/test_hindsight_abstention_poc.py
```

输出文件拒绝覆盖。数值评估退出码：`0` 为离线完成或本轮合成集通过；`1` 为执行异常 / 任何 live 回退；`2` 为完整执行但未满足合成集的 9/9 精确值与 0/10 非空负例门槛。离线报告的 live 指标和采用结论为 `null`，`production_ready` 始终为 `false`。

后续建议是增加独立数值验证集和主体消歧，再另做文件路径 / 算法证据类型；不是把本轮结果直接接入自动上下文注入。

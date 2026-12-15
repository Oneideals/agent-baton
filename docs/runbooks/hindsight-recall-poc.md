# Hindsight Recall 小范围 PoC

## 1. 范围与安全边界

此实验不修改生产 `Store.recall`、MCP、Fleet 或 Hooks，不读取用户现有的 BATON 状态、会话转录或 Obsidian 笔记。默认完全离线；`--live` 仅向数字 loopback 地址发送仓库内的合成记忆。

- 评测集：[hindsight_recall.json](../../tests/fixtures/hindsight_recall.json)，包含 20 条事件、16 个问题，其中 14 个有答案、2 个无答案。
- 运行器：[hindsight_recall_poc.py](../../scripts/hindsight_recall_poc.py)，只用 Python 标准库。
- 离线测试：[test_hindsight_recall_poc.py](../../tests/test_hindsight_recall_poc.py)，CI 不需要 Hindsight、模型或网络。
- Hindsight 采用 `LLM_PROVIDER=none`，Bank 强制 `retain_extraction_mode=chunks` 与 `enable_observations=false`；不执行 LLM 抽取、Reflect 或自动知识归纳。
- embedding / reranker 在本机运行。首次安装和启动需要下载公开依赖及模型，不应把“无付费模型调用”理解为“安装时完全无网络”。
- 每次 live 运行创建新的随机前缀 Bank，不复用、覆盖或删除已有 Bank。临时数据库和模型保留在独立目录，实验结束应停止本次启动的 API 服务。

## 2. 离线基线

从仓库根目录执行：

```bash
python3 scripts/hindsight_recall_poc.py
python3 -m pytest -q tests/test_hindsight_recall_poc.py
```

默认输出只包含真实 BATON 基线；`hindsight`、`fused` 指标为 `null`，`semantic_evaluation_complete=false`。Mock 只验证协议和安全约束，不用来宣称语义质量提升。

## 3. 本地无 LLM 服务

以下为已验证的 macOS / Python 3.13 配置。Hindsight 安装在临时独立虚拟环境，不进入 BATON 运行时依赖。

```bash
POC_HOME=$(mktemp -d "${TMPDIR:-/tmp}/baton-hindsight-poc.XXXXXX")
uv venv --python 3.13 "$POC_HOME/venv"
uv pip install --python "$POC_HOME/venv/bin/python" \
  'hindsight-api-slim[local-onnx,embedded-db]==1.3.2' flashrank

env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$POC_HOME" \
  HF_HOME="$POC_HOME/models" HF_HUB_DISABLE_TELEMETRY=1 \
  HINDSIGHT_API_LLM_PROVIDER=none \
  HINDSIGHT_API_EMBEDDINGS_PROVIDER=onnx \
  HINDSIGHT_API_RERANKER_PROVIDER=flashrank \
  HINDSIGHT_API_RERANKER_FLASHRANK_MODEL=ms-marco-MultiBERT-L-12 \
  HINDSIGHT_API_RERANKER_FLASHRANK_CACHE_DIR="$POC_HOME/reranker" \
  HINDSIGHT_API_DATABASE_URL=pg0://baton-recall-poc \
  HINDSIGHT_API_ENABLE_OBSERVATIONS=false \
  "$POC_HOME/venv/bin/hindsight-api" \
  --host 127.0.0.1 --port 18888 --workers 1
```

服务前台运行，保持该终端；确认启动日志的 LLM 为 `none`，embedding 为 `onnx`，reranker 为 `flashrank`。另一个终端在仓库根目录运行：

```bash
python3 scripts/hindsight_recall_poc.py --live --timeout 30 \
  --output /tmp/baton-hindsight-recall-result.json
```

报告路径已存在时拒绝覆盖；再次运行请选择新路径。实验完成后在服务终端按 Ctrl+C，停止本次 API 和嵌入式数据库。不要终止其他服务，也不要删除不属于此实验的数据库。

`--live` 使用的服务必须保持 embedding / reranker 本地运行。Bank 配置检查可以保证不启用抽取和 observations，但不能替代对服务端模型提供商的检查。

## 4. 对照与实现约束

相同的合成事件先通过实际 `Store.remember` 写入临时 Store。查询基线直接调用实际 `Store.recall`，不复制或改写其关键词算法。

只有 `Store.active_memories` 返回的当前活跃、公开、未过期记忆会入索引。全局、Alpha、Beta 分 Bank 存储；查询只访问全局与当前项目，来源 ID 还要逐 Bank 校验。

报告比较三种结果：

1. **baseline**：现有关键词 / 中文 bigram 检索。
2. **hindsight**：Hindsight 候选，通过来源校验后按同一服务的 `scores.final` 合并 Bank。不能跨 Bank 直接融合名次，否则小型全局 Bank 的无关第一名会获得不合理优势。
3. **fused**：baseline 与 Hindsight 排名按 RRF 合并，同源重复 chunk 每条排名只投一票。

输出文本始终取自 BATON 当前事件，不使用 Hindsight 返回的文本覆盖事实。旧版本、私有、过期、跨项目、无来源候选不能进入结果。协议异常、非有限分数、超时或网络失败回退 baseline，并标记 `fallback`；任何查询回退都使语义汇总指标为 `null`，live 命令退出码为非零。

## 5. 指标与解释

- `recall@5`：有答案问题的相关记忆是否进入前 5 条；本数据集每题只有一个相关 Key。
- `mrr@5`：第一个正确答案排名的倒数；未命中为 0。
- `precision@5`：前 5 个位置中相关项的占比；分母固定为 5。
- `no_answer_false_positive_rate`：无答案问题仍返回非空列表的比例，与正例指标分开报告。
- 延迟包含实际 Store 读取、HTTP、模型检索、逐 Bank 查询及来源校验，不是纯模型耗时；不包含安装、启动、模型下载与入库。
- 报告记录数据集 SHA-256、实际服务版本、各 Bank 入库数量和逐题结果。

## 6. 实测记录（2026-12-11）

Hindsight API 版本为 `1.3.2`；embedding 为 ONNX `intfloat/multilingual-e5-small`，reranker 为 FlashRank `ms-marco-MultiBERT-L-12`，数据库为嵌入式 PostgreSQL + pgvector / native text search。服务运行在 CPU、本机 loopback；没有模型 API Key 或付费模型调用。

下表来自修正跨 Bank 分数合并后的真实 HTTP 运行，不是 Mock 分数：

| 指标 | BATON baseline | Hindsight | baseline + Hindsight RRF |
| --- | --- | --- | --- |
| Recall@5（14 个正例） | 9/14，64.3% | 12/14，85.7% | 12/14，85.7% |
| MRR@5 | 0.6071 | 0.6845 | 0.7857 |
| 字面查询命中 | 4/4 | 4/4 | 4/4 |
| 中文改写命中 | 3/4 | 4/4 | 4/4 |
| 跨语言查询命中 | 0/4 | 2/4 | 2/4 |
| 无答案误召回 | 0/2 | 2/2 | 2/2 |

端到端查询中位延迟为 baseline **9.6 ms**、增强 **154.4 ms**；p95 分别为 **10.2 ms**、**190.0 ms**。这是一次小型运行的观测值，不是吞吐或生产延迟承诺。

额外真实服务安全探针把 5 个不合法来源 ID 放入专用测试 Bank，分别对应过期、作废、私有、其他项目及旧版本。探针只发送统一的合成文本，不发送私有事件正文。Hindsight 实际返回了这 5 个候选，适配器全部拒绝，并只输出合法控制项的 BATON 当前正文。离线测试还验证了故障回退和不信任后端文本。

隔离环境的虚拟环境、模型及数据库合计约 **1.9 GB**；该体积在 BATON 仓库之外，不成为 BATON 核心依赖。第一轮按 Bank 名次融合得到较差排序，修正后仍使用原有数据集；因此这些结果是开发期验证，不是无调试污染的留出成绩。

## 7. 不可据此直接上线

这是小型人工合成集，不是留出生产评测，也未测试大规模记忆、生产并发、冷启动或模型抽取。没有按本评测集调优 relevance cutoff；语义检索仍可能为无关问题返回记忆。

引入自动上下文之前，至少需要新增独立开发集 / 留出集、验证拒答阈值、控制上下文条数与 token 预算、测量 p95 和故障回退，并验证运行中记忆更新后的索引失效行为。仅 Top-5 命中率提升不足以通过上线门槛。

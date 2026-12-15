# Hindsight 长度感知重排分批 PoC

## 1. 边界

在 [主题门禁与延迟 PoC](hindsight-topic-poc.md) 后，固定来源、问题、门禁、模型、线程和 batch 上限，先验证改变 query 内候选分批顺序的延迟收益，再检查并修复量化模型的批次耦合。长度分批与候选独立评分是两个不同的实验模式，不能混称为排序等价优化。

生产 Recall、MCP、Fleet、Hooks 和安装包均不修改。仓库新增的 `scripts/baton_rerank_batches.py` 只使用 Python 标准库；实际服务适配器保留在私有隔离环境，第三方依赖不进入 BATON runtime。

## 2. 算法

1. 使用已配置 FlashRank tokenizer 编码完整 query / passage 对；保留原来的截断长度，不缩短正文。
2. 用 `sum(attention_mask)` 取得有效 token 长度。不能用已 padding 的 `len(input_ids)`，否则所有长度可能相同。
3. 按完全相同的 query 分组，组内按 `(token_length, original_index)` 稳定排序。
4. 按原 batch 上限切分，把相近长度的 passage 放在同一 batch。
5. 调用原 FlashRank 重排实现，再以原始位置恢复分数；一个候选也不丢弃或复制。

标准库 planner 的 `attention_units = Σ(batch_count × max_length²)` 和 `padded_tokens = Σ(batch_count × max_length)` 是 padding 成本代理，不是实际耗时、显存或 FLOPs 的测量。

```python
from baton_rerank_batches import plan, restore

pairs = [("q", "long"), ("q", "short"), ("q", "medium")]
lengths = [512, 32, 128]  # 示例；实际服务必须从原 tokenizer 获取
p = plan(pairs, lengths, batch_size=2)
ordered_pairs = [pairs[i] for i in p["order"]]
# ordered_scores = original_predict(ordered_pairs)
# scores = restore(p["order"], ordered_scores)
```

## 3. 隔离服务适配

已核对 Hindsight 1.3.2 的 `FlashRankCrossEncoder._predict_sync` 与 FlashRank `Ranker.rerank`：原实现按 query 分组、按输入顺序分批，内部将 batch-local ID 映射回位置。私有适配器在调用原实现之前排序，返回后恢复位置；不替换 tokenizer、ONNX 模型或评分公式。

适配仅在本次服务进程内生效。启动前核对原方法源码 SHA-256；版本或实现变更即拒绝启动。停止服务后恢复原行为，安装文件哈希应保持不变。

控制组也执行同样的长度统计，但不改变传给原方法的顺序，避免把额外 tokenization 成本藏在实验组外。取消请求在 tokenization 前后检查，原批处理的取消逻辑继续保留。

仅保存数值统计：候选数量、query 组数、长度上下界、padding 成本代理和耗时。不得保存 query、候选正文、embedding 或真实记忆 Key。

## 4. 验证要求

```bash
python3 -m pytest -q tests/test_baton_rerank_batches.py \
  tests/test_baton_topic.py tests/test_hindsight_topic_poc.py
```

离线测试验证空输入、稳定同长排序、多个 query 交错输入、候选位置恢复、随机形状、batch 上限、非法长度／分数与缺失结果；私有适配器测试验证有效 attention 长度、控制组原顺序、取消和诊断不泄露文本。

真实回放必须使用冻结标签与新建的 run-owned bank，在 finally 删除；任何回退、源日志变化或清理失败都使语义评价失效。

必须同时报告逐题相关来源命中、Recall@5、MRR、精确词、无答案非空、全部问题与仅正例延迟。分批改变可能产生数值／排序差异，不能只检查平均延迟或总命中数。结果和生产资格另行记录，不能把估算的 padding 降幅称为实测加速。

## 5. 排序损失的根因与候选独立评分

已检查的缓存量化 ONNX 模型含 50 个 `DynamicQuantizeLinear` 节点。动态逐张量量化按输入张量计算尺度；同批其他 passage 会改变激活范围，因此相同 query / passage 的评分并不天然独立于批次组合。

合成探针确认：非 padding token ID 完全相同，仅改变同批候选组合，最大评分漂移约 0.302363；原批次重复运行漂移为 0。位置恢复没有丢弃或错配候选，但不能消除模型内部的量化耦合。以上是该缓存模型的实测，不代表所有 ONNX 模型。

修复候选模式使用标准库 `independent_scores`：

1. 每个模型请求只包含一个原始 query / passage 对，不改正文、模型权重、评分公式、标签或融合权重。
2. 由共享且有限的 `ThreadPoolExecutor` 控制活动推理数；按有效长度从长到短调度，仅调度顺序改变，不形成多候选模型 batch。
3. 按原始位置返回所有分数，保留零值；非法分数、缺失结果和身份不符必须失败，不返回部分结果。
4. 取消或失败时取消待运行任务，并等待活动任务结束，然后才统一释放推理内存。不能对每个候选调用带内存回收的原批处理方法。
5. 单例模型调用复用已核对的 FlashRank `RerankRequest` / `rerank` 接口；依赖仍只在私有服务进程，不进入 BATON runtime，也不编辑安装包。

独立评分合成探针在不同调度顺序下的最大漂移为 0。它消除了本次探针的批次组合依赖，**不保证与原固定批次逐分数／逐排序一致，也不自动保证检索质量或延迟**。必须用冻结的原题集与追加验证集重新评价；MRR 应至少恢复到固定批次对照水平，而非仅超过较差的长度分批结果。并发推理的耗时、线程争用和峰值资源使用也不能从 padding 代理推导。

离线回归另覆盖单对请求、有限活动并发、不同调度顺序、完整位置映射、零分数、非法输入、取消和错误后的活动任务排空。真实回放结果与各次失败／未达延迟目标的运行一并保留在私有报告，生产默认保持关闭。

## 6. 本次冻结回放结果

不改问题或相关性标签，候选独立评分已恢复原题集 MRR：固定 batch 对照为 0.657407，长度分批为 0.601852，独立评分为 0.657407。Recall@5 保持 0.638889。追加集 Recall@5 为 0.750000、MRR 为 0.666667，均不变。每轮精确词命中 4/4、无答案非空 0/20；逐题相关来源命中集与固定 batch 对照一致。原题集仍有 1 题完整排名不同，不能声称逐排名或逐分数完全恢复。

单例评分保留原 10 线程设置时，2 并发首轮两套题集 P95 约 739 / 623 ms；4 并发的三轮仍有多轮超过 500 ms。增加并发本身不足以保证延迟。

最终候选为 4 个活动评分 worker、每次推理 2 个线程：

| 冻结题集 | 各轮 P95（ms） | 合并 P95（ms） | 仅正例合并 P95（ms） |
|---|---|---:|---:|
| 原题集 | 318.8 / 284.2 / 352.2 | 352.1 | 352.2 |
| 追加集 | 308.1 / 309.5 / 359.7 | 354.5 | 359.7 |

三轮完整排名各自一致、MRR 均保持恢复水平。全局线程设置可能同时影响 embedding，未单独测量各组件的线程效应，端到端延迟改善不能全部归因于 reranker；本次结果只支持小样本热启动回放，不能推广为冷启动、并发请求或大索引的生产 SLO。全部 14 次新回放与未达标配置均保留，未启用生产默认。

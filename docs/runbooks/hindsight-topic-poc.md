# Hindsight 主题拒答与延迟 PoC

## 1. 范围与结论

这是默认关闭的实验能力，不修改生产 Recall、MCP、Fleet 或 Hooks，也不增加 BATON 的第三方运行依赖。

此前的分数阈值／margin 实验仍是 `accepted=false`，见 [阈值实验](hindsight-abstention-poc.md)。本阶段新增标准库主题门禁，并与 [具体值证据](hindsight-evidence-poc.md)、[路径证据](hindsight-path-evidence-poc.md) 求交集。

> 主题相关不等于足以回答。这里是保守的跨主题过滤与有限主语绑定，不是通用问题答案充分性证明。

真实项目记忆、问题、项目名和源事件清单不进入仓库。私有回放报告单独交付；仓库只保留合成数据与离线测试。

## 2. 门禁与安全路径

`scripts/baton_topic.py` 仅检查 BATON 当前来源正文和 Key，不读取或相信后端返回文本。

- 中文使用连续双字锚点；常见疑问／功能词不提供主题支持。
- 英文使用完整 ASCII token 和固定的通用技术双语词表，不包含试点来源 ID、Key 或项目专属别名。
- 引用的标识符、带数字的技术 token、非通用词表中的大写主语必须由同一来源支持；`git` 不匹配 `github`。
- 有限中文所有格属性、短英文主语需要由同一来源支持；不能把某个宽泛主题当作缺失属性的证据。
- 每个候选单独检查，不能用多个来源拼出引用标识符或属性主语。
- `related_topic` 始终带 `answer_sufficient=false`。未知同义词可能被误拒；共享词也可能让无答案查询通过。

初版整句覆盖策略误拒较多，未被采用；保留的 `coverage` 模式只供诊断，默认实验策略为 `anchor`。这不是重新校准 reranker 分数阈值。

`scripts/hindsight_recall_poc.py --require-topic` 将门禁应用于语义候选、词法／RRF、Key rescue 及错误回退。任一适用门禁没有允许的当前来源时，可以在 HTTP 前拒答，标记 `backend_skipped=true`；此时 `ungated_fused=null`，不能捏造未发出的语义请求结果。

后端故障仍标记 `fallback=true`，不能计为语义评测成功；回退必须重新使用当前合法 BATON 正文并通过相同门禁。默认不传 `--require-topic` 时，原实验行为保持不变。

## 3. 合成验证与复现

新增 `tests/fixtures/hindsight_topic_verify.json`：12 个正例、12 个无答案问题，问题和标签在第一次运行前固定。这是同作者、同来源语料上的新增人工问题，不是盲测或实际用户流量。

Hindsight API 1.3.2，本地 no-LLM、ONNX multilingual-e5-small、FlashRank ms-marco-MultiBERT-L-12 的实际 HTTP 结果：

| 集合 | 正例 Recall@5 | 无答案非空 | 备注 |
| --- | --- | --- | --- |
| 原合成回归集 | 10 / 14，71.4% | 0 / 2 | 精确词 4 / 4 |
| 新增合成验证集 | 10 / 12，83.3% | 0 / 12 | 不依据该标签再调规则 |

原无门禁合成融合曾达到 12 / 14；当前门禁有召回损失，不能只报告零误召回。验证集仍有正例未命中，有限双语词表不覆盖任意改写。

```bash
# 离线：不请求模型／服务，不宣称验证通过
python3 -I scripts/hindsight_topic_poc.py

# 在线：仅向已启动的本地隔离服务发送合成数据
python3 -I scripts/hindsight_topic_poc.py --live --output topic-results.json

# 现有单集实验：显式开启主题与证据门禁
python3 scripts/hindsight_recall_poc.py --live --require-topic --require-evidence

python3 -m pytest -q tests/test_baton_topic.py tests/test_hindsight_topic_poc.py \
  tests/test_hindsight_recall_poc.py tests/test_baton_evidence.py \
  tests/test_baton_path_evidence.py
```

`scripts/hindsight_topic_poc.py` 为两组各创建新 UUID bank，在 `finally` 删除本次 bank。任何清理失败都会使语义指标失效。脚本成功门槛为回归 Recall@5 ≥ 0.60、验证 ≥ 0.75、两组无答案均为空、回归精确词全命中；`production_ready` 始终为 false。报告输出拒绝覆盖；退出 1 表示执行错误，2 表示质量未通过。

## 4. 延迟诊断与受控优化

先固定门禁，再优化后端；不要通过关闭重排、减少有效来源或回退来伪造延迟改善。

已核对安装的 Hindsight 1.3.2 支持 Recall `trace=true`。诊断阶段可发送：

```json
{"query":"synthetic diagnostic query","budget":"low","max_tokens":4096,"trace":true}
```

取 `trace.summary.phase_metrics` 中的阶段名和 `duration_seconds`。原始 trace 含查询、embedding 和完整候选，不能直接分享真实项目的 trace；私有 runner 只保存阶段数字。嵌套 `store_recall`／`retrieval_*` 不应与父阶段求和。正式延迟对照关闭 trace，以客户端墙钟为准。

在 CPU 上可分别实测以下启动设置，保持模型、来源、问题和门禁不变：

```bash
# 是实验参数，不是 BATON 的生产默认设置
OMP_NUM_THREADS=10
HINDSIGHT_API_RERANKER_FLASHRANK_BATCH_SIZE=8
```

线程更少不保证更快；重排 batch 更小可减少长候选导致的 padding，但结果排序也可能变化。每次改配置都必须检查逐题相关来源命中、精确词、无答案非空率、MRR 和 P95，不能只看平均耗时。

未采用更小模型、关闭图／时间／文本检索或关闭重排来换取速度。单项目串行延迟不能推导生产吞吐、冷启动、并发或其他机器的最佳参数。

后续 [长度感知重排分批 PoC](hindsight-length-batching-poc.md) 固定这些设置，只调整候选分批顺序，并恢复每个候选的原始分数位置。它仍是隔离实验，不改变本阶段的历史结果或生产默认。

## 5. 下一阶段限制

- 仍需真实用户查询、独立标注和人工有用性评分。
- 仍需覆盖主题相同但问题细节缺失的更多自然语言形态。
- 仍需生产索引的更新、私密化、过期、删除与重建管理。
- 默认 Recall 与自动上下文采用保持关闭。当前来源可信身份、主题相关性和答案充分性是三个不同问题。

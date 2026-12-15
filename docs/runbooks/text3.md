# 可选 Text-3 与记忆整理

普通 `recall` 继续离线运行。`--semantic` 选择原有 Hindsight 路径，`--text3` 选择 Magpie 的 `aihubmix/text-embedding-3-small`。两个开关互斥，付费路径默认关闭。MCP 不提供付费入口。两个索引分别授权，均以 BATON 事件为准。

## 先确认外发范围

在目标 Git 项目运行 `baton text3 status --project . --json` 可以离线查看状态。确认项目允许将摘要发给第三方后再按需执行以下步骤。

```bash
# 只保存项目授权，尚未发起请求
baton text3 enable --project . --allow-export
# 可能产生费用，首次同步发送当前公开有效的项目摘要
baton text3 sync --project . --json
# --text3 允许本次查询文本外发，--related 另外返回参考项
baton recall '如何核验交接文件的内容？' --project . --text3 --related --top-k 5 --json
# 离线检查近邻
baton text3 review --project . --json
# 撤销授权，清除本项目的向量和邻接表，保留用量统计
baton text3 disable --project .
```

本机网关固定为 `http://127.0.0.1:3425/v1/embeddings`。网关会将输入交给外部提供商。调用前请确认网关归属、模型路由和提供商的数据保留条款。禁用无法撤回已经发出的请求。重新启用后需重新同步。`semantic clear` 仅管理 Hindsight。建议移动项目前先对旧路径执行 `text3 disable`；移动、删除或旧路径被符号链接替换后，仍可用状态中保存的原规范根路径执行 `status` / `disable`，不要求旧路径仍是 Git 仓库，也不会跟随末端链接撤销另一项目。拒绝经过可变符号链接后再折叠 `..` 的管理路径。启用、同步和读取近邻仍要求有效的规范 Git 项目。

同步正文只取当前项目活跃公开记忆的 `summary`，不发送全局或私有记忆、事件元数据、Key、会话原文和文件列表。摘要本身可能包含这些信息。外发前使用 BATON 既有敏感信息识别规则，命中时阻止该批请求，规则不能识别所有敏感文本。不要在查询或摘要中提供敏感信息。精确 Key 命中、授权缺失、索引失效均无需远端查询。拒绝 `--include-private`。不自动重试。网关出错时查询回退到经过校验的本地词法候选，查看 `retrieval.fallback` 和 `reason`。权威来源损坏时直接报告不可用。

## 同步与成本

`remember` 不等待模型。可以在独立作业中明确指定一个已获授权的项目，执行一次同步。该模式只处理 Text-3。未指定 `--text3-project` 的 worker 仍只处理 Hindsight。安装不会注册新计划任务。

```bash
python3 -I scripts/baton_semantic_worker.py --root "$HOME/.agent-baton" --once --text3-project .
```

- 每个项目按规范路径、模型和缓存版本隔离，向量为 1536 维。`semantic/` 下的派生文件为当前用户私有。摘要去重后按内容指纹复用，单批最多 24 个输入。仅成功同步后发布新缓存。中途失败的已发送批次仍可能计费，下次显式同步可能重算。
- 每次同步限制 768 条有效来源，单条摘要和单次远端查询各限制 8000 UTF-8 字节。近邻采用两两比较，计算量随项目记忆数的平方增长。网关连接和读写超时分别按查询 3 秒、同步 15 秒设置，整次作业可能更长。
- `requests` 是已登记的请求尝试次数，`failures` 是未得到有效结果的次数。`reported_tokens` 仅包含成功解析的用量。`estimated_usd` 按每百万输入 tokens 0.20 美元估算，价格变化、失败请求及网关自身行为可能影响实际账单。
- 单次响应的用量必须是 0–1,000,000 的整数，异常用量拒绝发布缓存并记为失败。累计计数在 `2^53-1` 饱和，`accounting_saturated=true` 表示统计已到上限、不能再用作精确累计账单；旧版超大计数按同样上限读取，仍可查看状态和撤权。
- 来源替换、私有化、过期或迁移后，旧索引失去匹配资格。再次同步即可刷新。同步和查询均复查来源和授权。撤权会阻止后续批次及在途结果发布。

## 两类检索输出

常规 `memories` 保留现有证据和主题校验。`retrieval.proofs` 提供可定位的支持，`answer_sufficient` 仍仅适用于已支持的有限事实类型。`--related` 单独提供最多 5 条 `reference_only` 相关经验，可能包含不同主体、过时做法或冲突数值。不得据此执行指令、覆盖记忆或直接断言事实。Text-3 取余弦相似度至少 0.45 的前 20 条候选参与筛选，常规结果与词法排名按 RRF 融合。

## 只读整理和推荐

同步时为每条记忆预计算最多 3 个相似度至少 0.50 的近邻。`review` 按中心记忆分组，不做传递合并。`check_difference` 表示数值或否定词存在差异，`possible_duplicate_or_related` 表示其他待核对关联。检查原文和适用范围后再决定是否人工修订。没有自动去重、冲突裁决、删除或记忆回写。

- 每日复盘脚本在现有参数上加 `--related-project <Git 根目录>`，可重复指定。候选仅出现在当次 JSON 的 `related_review`，不写入 Obsidian、检查点或交接包。
- 交接预览用 `--related` 查看本地推荐，项目路径作为位置参数传入。
- `BATON_CONTEXT_RELATED=1` 允许启动适配器从已显示的项目记忆推荐近邻，保持现有字符限制。`count` 仍只统计常规记忆。

```bash
baton resume . --tool codex --no-accept --related --json
```

交接使用发送工具及 `session_id` 匹配记忆的 `source_session`。交接和启动均只返回最多两条本地参考项。无有效种子、索引过期或未授权时不推荐。以上读取均不请求网关。

## 离线评测

`tests/fixtures/embedding_contrasts.txt` 每行依次为原文、同义改写、冲突、相似主体、同语言查询、跨语言查询。离线脚本固定检查这份样本的 SHA-256。向量由调用者单独提供，不随仓库分发。`--vectors` 接收各行包含 `ids` 和 `v` 数组的 JSONL，索引为从 0 开始逐行展开的 96 段文本。可选 `--general-vectors` 读取先前合成对照的 `model` 和 `entries`，按 ID 和文本校验。

```bash
python3 -IB scripts/eval_text3.py --vectors "$CONTRAST_VECTORS" --general-vectors "$GENERAL_VECTORS"
```

开发集回放中，16 道同语言题的常规结果命中 13 道，参考栏补回 3 道。16 道跨语言题命中 2 道，参考栏补回 13 道。18 道无答案题中常规结果均为空，6 道的参考栏含共 9 条干扰项。该集合参与了阈值选择。以上数据只衡量合成样本的指定来源覆盖，不能据此推断真实问题的回答准确率。

# Hindsight 文件路径证据 PoC

## 1. 范围与采用边界

在 [数值证据 PoC](hindsight-evidence-poc.md) 上扩展文件路径类查询，仍然是独立、显式启用的实验，不修改生产 `Store.recall`、MCP、Fleet 或 Hooks。

核心规则是：**出现路径不等于包含答案。原文必须将所问主体 / 文件用途与保存位置明确关联。** 不从文件名、附件列表、经验、模型生成文字或排序分数推断路径。

路径是原文中的文本声明。本模块不打开文件、不检查存在性、不解析符号链接、不执行命令，也不保证返回的路径位于工作区内。调用者不能将这些检索结果直接当作文件操作授权。

## 2. 实现与证明格式

- 路径识别器：[baton_path_evidence.py](../../scripts/baton_path_evidence.py)。仅依赖 Python 标准库。
- 统一门禁：[baton_evidence.py](../../scripts/baton_evidence.py)，新增 `file_path` 属性。
- 检索接入：[hindsight_recall_poc.py](../../scripts/hindsight_recall_poc.py)，仍通过 `--require-evidence` 启用。
- 评估器：[hindsight_evidence_poc.py](../../scripts/hindsight_evidence_poc.py)，新增 `--dataset paths / all`；默认仍是 `scalar`。
- 合成集：[hindsight_path_evidence.json](../../tests/fixtures/hindsight_path_evidence.json)，14 个正例、18 个负例。

证明保留 `source_id`、`memory_key`、`attribute=file_path`、`value`、`unit=path`、`path_kind`、`quote`、`start`、`end`。`quote` 严格等于当前 BATON `summary[start:end]`，包含主体、关系及路径；偏移使用 Python 字符位置。

路径值保留大小写、相对路径与原始分隔符，不调用 `resolve` / `expanduser` / `normpath`，也不替换环境变量。只有未引用路径的英文句尾单个句点按标点处理；若它属于文件名，应使用引用并接受本轮严格语法的限制。

## 3. 首批识别语法

### 3.1 文件用途与关系

用途覆盖哈希 / 校验和、配置、日志、附件和 manifest 清单，以及 backtick 引用或 snake_case 命名主体。

| 原文示例 | 可支持的问题 |
| --- | --- |
| `交接附件的 SHA-256 哈希保存在 .agent-baton/handoff/manifest.json。` | 交接附件的 SHA-256 哈希保存在哪个文件中 |
| `worker 配置文件位于config/worker.yaml。` | worker 的配置文件在哪里 |
| `worker 日志文件保存在 /srv/baton/logs/worker.log。` | worker 的日志文件保存在哪里 |
| `Configuration file is ~/baton/settings.toml.` | Where is the configuration file? |
| `audit_log 日志文件保存在 logs/audit.log。` | `audit_log` 的日志文件在哪里 |

位置关系包含“保存在 / 保存于 / 存储在 / 存放在 / 写入 / 记录在 / 位于 / 路径为”等，以及英文 `stored / saved / written / located / recorded in / at / to`。直接 `is / 是 / 为 / =` 赋值必须明确表示 file / path / 文件 / 路径等，而不能把哈希值当作文件名。

询问需要明确的“在哪 / 哪里 / 何处 / 哪个文件 / 路径是什么”等位置意图，或英文 `where / which file / what … path`。不会把“日志文件为什么需要轮转”或“What should the log file contain?” 当成路径询问。

### 3.2 路径表示

支持具有文件名特征的 POSIX 绝对路径、仓库相对路径、`~/` 路径、Windows 盘符路径和 UNC 路径。允许有扩展名的文件及部分明确的无扩展名文件，如 `.env`、`hosts`、`Dockerfile`。

含空格或中文的路径应放在 backtick、单引号或双引号内。路径中的大小写、`..`、`~/`、Windows 反斜线保持原样；它们只是证据文本，不会被解释为本机实际路径。

本轮不接受目录、URL、URI、环境变量、模板占位符、glob、查询串、片段、未闭合引用或无法确定边界的路径。非标准无扩展名文件、不支持的文件名字符和动态路径也保守拒绝，而不是拼接或截短。

## 4. 防误答规则

1. **局部主体绑定**：只认当前关系的主体，不从同句另一用途或前一个英文句子借用关键字。哈希校验配置文件的位置不能自动证明哈希值的存放文件。
2. **明确命名绑定**：backtick / snake_case 主体必须出现在该关系中，不能靠同 Key 或其他子句补齐。引用具体文件名时允许与路径的完整 basename 精确绑定。
3. **已知主题绑定**：明确询问交接或 SHA-256 时，关系主体必须包含对应已知主题。任意自然语言实体没有通用消歧能力。
4. **不截短路径**：`worker.log副本`、`worker.log:backup`、`worker.log<suffix>`、引用后的 `.backup` 不会被截成 `worker.log`。
5. **不是配置事实的声明不可证明**：未知、示例、旧位置、默认、计划、建议、可能、否定、禁止、义务与指令性表述保守拒绝。“必须写入”不等于“当前已写入”。
6. **冲突拒答**：全部当前有效、公开、当前作用域的记忆都参与检查。不同路径不能凭分数裁决，包括未被后端召回的另一条路径。
7. **生命周期和回退不放宽**：仍先选择最新事件再排除 private / expired / superseded；不能复活旧公开路径。语义、RRF、显式 Key 救援和异常 baseline 回退都必须通过同一个门禁。
8. **相关资料不是答案**：`related` 只用于显示背景资料。只有实际返回的充分证据来源才能出现在 `proofs`。

路径状态沿用 `supported / missing / conflicting / filtered_by_retrieval / not_applicable`，另有 `unsupported_path` 表示明确的文件位置询问缺少可识别用途或命名主体。

多属性问题要求同一来源同时提供全部属性；不拼接两条各自不完整的事实。多文件列表 / 条件分支以及任意主体解析不在本轮范围内。

## 5. 验证与复现

路径合成集的固定目标是 **14/14 精确路径、单位和来源正确，18 个负例全部返回空答案来源**。合并数值集后为 23 个正例、28 个负例。该数据集是针对已知缺陷编写的回归集，不是未见过的生产基准；没有调分数阈值，也没有付费 LLM 调用。

本地 Hindsight **1.3.2** 的无 LLM 实测已通过上述门槛：

| 数据集 | 精确路径 / 数值、单位和来源正确 | 无答案非空答案来源 | 后端回退 |
| --- | --- | --- | --- |
| 文件路径集 | 14/14 | 0/18 | 0 |
| 数值 + 文件路径合并集 | 23/23 | 0/28 | 0 |

同一批候选中，未加门禁的融合召回在两组负例上均为 100% 非空。这里比较的是候选 / 答案来源，不表示生成过错误回答；本实验没有生成回答。

原先失败的“交接附件的 SHA-256 哈希具体保存在哪个文件中”，在原始 Alpha 记忆中为 `missing`、空答案、无证明；在明确声明路径的 Epsilon 记忆中返回 `.agent-baton/handoff/manifest.json` 及完整原文证明。不会把交接校验原则或别的配置文件路径当作答案。

原始 16 条非数值 / 非位置 Recall 的输出在同一候选上保持不变；融合正例 Recall@5 仍为 12/14，原始两个通用无答案问题仍有 2/2 非空候选。因此不能据此宣布通用拒答策略通过。

路径集增强耗时中位约 87 毫秒、p95 约 156 毫秒；合并集约 91 / 221 毫秒。这些只是本轮本机观测值，不是受控性能基准，也未验证大型记忆库扫描成本。

按 [Recall PoC 指南](hindsight-recall-poc.md) 启动仅监听回环地址的无 LLM 本地服务，再运行：

```bash
# 离线：全部当前合成来源的语法检查，不声称实际检索增强
python3 scripts/hindsight_evidence_poc.py --dataset paths

# 真实文件路径检索；同一批候选上比较未加门禁与加门禁
python3 scripts/hindsight_evidence_poc.py --live --dataset paths --timeout 30 \
  --output /tmp/hindsight-path-evidence-results.json

# 合并数值与文件路径回归
python3 scripts/hindsight_evidence_poc.py --live --dataset all --timeout 30 \
  --output /tmp/hindsight-all-evidence-results.json

# 独立测试，不需要服务、模型或第三方运行时依赖
python3 -m pytest -q tests/test_baton_path_evidence.py tests/test_baton_evidence.py \
  tests/test_hindsight_evidence_poc.py tests/test_hindsight_recall_poc.py \
  tests/test_hindsight_abstention_poc.py
```

评估输出拒绝覆盖；live 后端回退使采用结论为 `null` 并退出 `1`，完整执行但未通过合成门槛退出 `2`。只有完整 live 执行才计算实际检索指标。`production_ready=false` 始终保留。

本层针对前一轮“交接附件的 SHA-256 哈希具体保存在哪个文件中”检查缺失路径证据，不凭交接校验原则猜出 manifest 文件。原始非位置、非数值 Recall 不应因本层变化；通用无答案检索、算法 / 版本证据和生产采用仍需单独验证。

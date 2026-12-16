# M5b 实现核查与待验收说明

> 状态：独立复验发现的 P1/P2 问题及第二轮复验发现的 P1-5 服务启动账本与 P2-1 中间目录符号链接残留均已修复并完成本地复验，**等待用户验收**（2026-12-15；未 commit/push）。本文件是自查与复验记录，不代表用户验收结论；独立审查与复验发现分别保留在 `m5b/M5B-INDEPENDENT-REVIEW.md`、`m5b/M5B-REACCEPTANCE-REVIEW.md`。

## 1. 交付物

| 交付物 | 位置 |
|---|---|
| 一次性只读导入器、快照/计划/对账/窗口/只读回退模块 | `migration/baton/` |
| 命令行入口 | `python3 -B -m migration.baton`（`migration/baton/cli.py`、`__main__.py`） |
| 导入与对账设计 | `m5b/M5B-IMPORT-RECONCILIATION.md` |
| 维护窗口操作清单与故障边界 | `m5b/M5B-MAINTENANCE-WINDOW.md` |
| 合成演练脚本与证据 | `tools/m5b_acceptance.py`、`m5b/migration-rehearsal.json`（13/13 场景） |
| 单元/集成测试 | `tests/test_m5b_migration.py`（20 项，含 P1/P2 回归探针） |
| 服务契约与存储扩展 | `contracts/schemas.py`：`REVISION_REQUEST.source`/`category`/`legacy_metadata`、`CREATE_MEMORY_REQUEST.legacy_metadata`、`HISTORY_REVISION` 返回逐修订类别/可见性与旧元数据；Schema v5 新增可空 `revisions.legacy_metadata_json`；`service/api/app.py` 支持可选 `--write-gate` 服务端维护写闸门与 `can_import` 导入器能力 |
| M5a 隔离副本时间对齐 | `m5a/baton-dev-copy/lib/baton_memory_port.py` 读取事件时优先 `occurred_start`，历史链时间优先 `occurred_start` |
| 文档更新 | `README.md`、本文件 |

## 2. 需求对照

| 计划 §7 要求 | 实现与证据 |
|---|---|
| 全局 workbench + archive、项目注册表/events/别名一并读取；仅 `kind=memory` 进入迁移 | `source.py` 发现与读取；合成快照计数 `source_files=5`、`memory_events_occurrences=13`、`non_memory_events=2`；非记忆事件保留在来源快照且不进入计划 |
| 绑定稳定项目 ID、保留原始路径；不得按同名/remote/scope 标签推断 | `source.py` 校验注册路径规范且存在、元数据宿主绑定、别名不存在且唯一、事件 `project` 必须显式属于宿主/别名；`manifest.projects[*].scope_id` 与 `legacy_fields`/`original_project` 保留原路径；失败用例 `unmapped_project_scope`、`project_identity_ambiguous` |
| 保留来源 ID、原文、顺序、时间、类别、隐私、状态、files、source_session、verified、confidence、expires_at、superseded_by | 清单记录全部原始字段与内容/摘要哈希；计划保留逐事件字段；服务创建/修订写入逐修订 `category`、`legacy_metadata` 与来源 `source`；历史接口返回类别、可见性与全部旧字段；导入核验、对账 API 检查与治理库审计三处核对；隐私收紧、状态映射、时间映射、过期映射见设计文档 |
| 缺少授权阻止切换，避免旧公开版本重新可见 | 计划拒绝 `private_public_transition`；混合历史整体按私有导入；对账强制公开令牌与治理库只读审计并检查私有/过期/撤销/删除不可见；公开快照断言仅含授权有效集合 |
| 非记忆事件不删除/改写；原始会话不自动转换 | 快照只读复制且不写来源；`non_memory_events` 保留；计划/导入只处理 `kind=memory`；演练结束来源摘要与初始一致 |
| 不导入旧向量/索引/缓存/派生页面；按当前授权内容建索引 | 导入只写治理库 API；对账审计 `projection_map` 与任务授权：私有跳索引、撤销标记删除、无未授权索引任务 |
| 清单记录来源标识、文件摘要、事件 ID、源内位置、字段摘要 | `manifest.json` 文件/记录/字段摘要/位置/读取序/重复组；摘要覆盖完整清单身份（含重复组与 `legacy_fields`），篡改可被 `verify_snapshot` 检出 |
| 相同时间戳保持旧读取顺序、保留原 seq、不按时间戳去重 | 计划排序 `(epoch, raw ts, read_order)`；等时跨归档/workbench 用例断言归档在前；`seq` 存在时保留、缺失保留为空；重复只合并完全同事件 ID 且内容相同记录并单列 |
| 同 ID 内容冲突、顺序不明、身份不明确停止 | `same_id_content_conflict`、`same_id_identity_conflict`、`sequence_ambiguous`、`unmapped_project_scope`、`project_identity_ambiguous`、`project_private_public`、空/空白来源与非记忆事件形状损坏、重复显式 `scope_id` 与全局作用域冲突失败路径均有测试/演练 |
| 先按完整身份确定当前版本，再判断可见性、状态、TTL；同一核对时刻比较；开放前复核过期/权限 | 计划按完整事件身份分组并排序后确定最新状态与隐私；对账固定 `as_of` 与 `time_intent` 比较有效集合与历史；快照/检索/回退按时刻复核 `valid_to` 与可见性 |
| 导入中断重跑、同快照安全重跑不新增修订 | 确定性幂等键 + `batch-state.json`；演练中断后继续、重复整批重跑、响应丢失重试，均核对修订总数 12 不增加 |
| 逐来源核对事件/去重/修订顺序/字段/权限/项目身份/有效集合/来源映射/清理状态，差异归零 | `reconcile.py` 强制公开客户端与治理库，API + 只读 DB 审计（含 `legacy_metadata_json` 与逐修订类别/可见性），输出差异代码列表；演练两轮对账均 `difference_count=0`；篡改测试可检出可见集合、记忆行、历史元数据与投影差异 |
| 维护窗口 1–7 清单与开放前中止 | `M5B-MAINTENANCE-WINDOW.md`；`window.py` 状态机、受保护转换、就绪检查、事故暂停/核验恢复、写闸门、`pre_open_abort`；服务端 `--write-gate` 拦截原始 HTTP 写；演练 `pre_switch_abort`、`switch_gated_reads` |
| 开放后故障边界（引擎词法回退、服务兼容回退、禁止切回旧库；治理不确定暂停+独立备份恢复+重放） | `window.failure_decision` 四类决策；`fallback.py` 令牌鉴权、账本一致性校验与双模式时间边界只读新治理库；演练引擎降级 `degraded/lexical`、服务停止只读回退、M4 备份+增量+恢复库核对后续修订/删除/可见性；`post_switch_backup_restore`、`post_switch_fallback`、`failure_boundary_decisions`；未认证/越权/账本未落库或篡改由回归测试覆盖 |
| 记录各步耗时与空间峰值 | `migration-rehearsal.json` 的 `total_duration_ms`、`steps_ms`、`space.peak_bytes/samples` |

## 3. 验证结果（P1/P2 修复后复验）

- `python3 -B -m unittest discover -s tests -q`：全部通过（342 项；含 M5b 20 项、M5a 回归）。
- `python3 -I -B tools/m5b_acceptance.py --out m5b/migration-rehearsal.json`：13/13 场景通过；最近一次约 2.07 秒、磁盘峰值 3,654,141 字节（约 3.485 MiB）。
- `python3 -I -B tools/check_import_boundary.py --json`：`ok=true`，49 个文件无违规。
- `python3 -I -B tools/m5a_acceptance.py --output m5a/baton-integration.json`：Schema v5 增量迁移后复跑 8/8 通过。
- P1/P2 回归探针覆盖：空/空白来源与损坏非记忆记录、重复显式 `scope_id`、还原完整性与符号链接（含中间目录符号链接）拒绝、受保护窗口转换与事故/恢复闸门、对账必填参数与时间边界、旧元数据历史与数据库一致性、服务端原始 HTTP 写闸门与 `mig_` 导入器放行、回退令牌/作用域/私有权限与账本未落库/篡改失败关闭、服务重启对账本领先数据库的 delete/revoke/privatize 幂等重放与失败关闭、`recorded_at`/类别/中文 bigram 与 `valid_to` 双模式边界。

## 4. 已知限制与需审查关注点

1. **Schema v5 增量扩展**：`revisions.legacy_metadata_json` 与历史返回字段是向后兼容增量；`m4/hindsight-dependency-lock.json` 仍记录 M4 历史 `schema_version_governance_db=4`，未改写已验收 M4 证据。旧库通过事务性幂等迁移升级到 v5，全套测试与 M5a 验收已复跑。
2. **混合隐私历史**：公开→私有的历史整条按私有导入（收紧）；私有→公开历史停止等待人工处理。旧元数据中的 `legacy_private` 可保留原始逐事件隐私标记，而服务修订可见性按整条收紧后的策略执行。
3. **只读回退与启动账本边界**：`fallback.py` 需要有效的令牌文件与令牌（或显式已认证 `Viewer`），校验删除/撤销/私有化账本与数据库一致；服务正常启动也会在完整性与账本哈希校验后幂等重放尚未反映到数据库的账本意图，避免崩溃重启复活内容。回退是服务不可用时的兼容降级读取，不是完整写服务，服务故障期间业务写入按设计暂停，不自动回写旧库。旧端中文 bigram 与权重字段已保留用于兼容匹配，但不承诺与旧端所有排序细节完全等价。
4. **入口验证范围**：M5b 演练在写闸门关闭时实际执行了隔离 M5a CLI `recall` 读取导入数据并检查原始时间；MCP/启动简报/Fleet/交接/日报预览由 M5a 合成验收覆盖，M6 正式切换窗口仍需按清单逐项复验。
5. **维护窗口机制**：服务端已支持可选 `--write-gate` 拦截原始写请求（仅 `can_import` 令牌 + `mig_` 幂等键放行），并与客户端 `GatedMemoryClient` 叠加；M6 仍须在部署层保证开放前业务客户端网络/进程不可达且令牌权限最小化。
6. **源锁边界遗留**：独立复验 P3 指出的“旧端尚未创建锁文件时归档目录新增文件可能漏进快照”仍作为 M6 正式窗口前置检查项，由 M6 运维流程确保旧写入方全部停止并在取得窗口后再执行快照。
7. **真实迁移未执行**：没有读取或迁移任何真实 BATON 记忆，所有证据均为合成数据；顶层隔离与 M6 条件仍按计划单独确认。

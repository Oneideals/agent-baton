# memory-service

> **M6 私有档案说明**：M6 正式迁移的授权/预检/窗口记录、6 份在本机执行的 runbooks 与 `M6-*.json` 冻结证据含个人身份信息，按 `docs/private/README.md` 的约定不随公开仓库分发；它们归档在 `/Volumes/External/memory-service-m6-backup/merge-prep-20261217-010654/memory-service-private-records.tar.gz`（包内路径为 `docs/private/m6-formal-migration/`、`docs/private/runbooks/` 与 `docs/private/M6-*.json`）。下文出现的 `docs/milestones/06-formal-migration/...`、`runbooks/...` 与 `eval/acceptance/M6-*.json` 路径均指该归档中的记录，不在本仓库工作树内。

独立长期记忆系统（M0.7 已验收，M1 治理核心完成，M2 独立服务已验收，M3 智能记忆已验收，M4 升级与恢复已验收，M5a 隔离副本接入已由用户验收（第三轮独立复验无新增阻断项），M5b 一次性只读迁移、对账与维护窗口已完成独立复验 P1/P2 及第二轮复验 P1-5/P2-1 残留修复，并完成最终独立验收复核（通过，用户已验收 2026-12-15；见 `docs/milestones/05b-baton-migration/M5B-FINAL-ACCEPTANCE-REVIEW.md`）。M0.7.9 于 2026-12-14 通过用户验收，V3.2 技术基线冻结。M1 实现单写者治理库、修订/来源/审计/事务发件箱、持久化幂等、删除/私有化账本与基础备份；M2 已交付 Memory API v1（loopback HTTP + 本地令牌）、词法/键路径检索、上下文、完整快照、状态、轻客户端、独立 CLI、MCP 与 stdlib 依赖锁；M3 接入 Hindsight 公开接口适配器、索引同步与智能检索；M4 实现版本清单、独立目标代次、升级切换/回退、备份恢复与增量重放、资源保护及 R1–R7 合成演练；M5b 新增只读旧源快照/清单、确定性导入计划、幂等恢复导入、开放前逐项对账、维护窗口写闸门与故障边界、只读回退核验；M6 正式迁移方案与预检清单草案已起草并完成审阅补正（见 `docs/milestones/06-formal-migration/M6-PLAN-REVIEW.md`），受保护窗口操作 CLI 子命令已补齐并经用户于 2026-12-15 验收（见 `docs/milestones/06-formal-migration/M6-CLI-ACCEPTANCE-REVIEW.md`）；已完成合成数据预检桌面演练（16/16 场景通过，见 `docs/milestones/06-formal-migration/M6-PREFLIGHT-REHEARSAL.md`；OBS-1 已按方案 B 决策：窗口内保持引擎/Worker 关闭、接受词法降级并受控记录积压；该决策写入经复核发现 3 项 P2 文档/门禁口径缺口，已按序补正并复验通过、建议用户验收，见 `docs/milestones/06-formal-migration/M6-DECISION-ACCEPTANCE-REVIEW.md`）；G1 真实数据只读访问授权已由授权人<授权人>于 2026-12-15 对话内明确授权（授权记录 `M6-AUTH-20261215-01`）；G3/G5/G7/G9 已在确认清单中确认（操作者/独立复核者、目标环境与备份位置、生产 BATON 只读边界与 M5a 副本部署、客户端部署与回滚），§4 支持项 P1–P8 已确认；G2 维护窗口已确定为 2026-12-15 12:50–2026-12-15 15:50 Asia/Shanghai（T-ABORT 2026-12-15 15:05，T8 目标 15:20；2026-12-15 授权人对话内重新确认）；§5 最终迁移授权已于 2026-12-15 由授权人<授权人>对话内确认；真实预检准备已于 2026-12-15 完成窗口前阶段：已创建执行版预检清单 `docs/milestones/06-formal-migration/m6-preflight-run-20261219.md`、空目录与 0600 角色令牌/派生服务注册表、T-1 合成演练证据 `/Volumes/External/memory-service-m6-backup/evidence/window-cli-rehearsal.json` 及来源元数据基线（未读取记忆正文）；预检发现的 G9 实际配置位点——Magpie MCP `~/.config/magpie/library.json`、Codex hooks `~/.codex/hooks.json` + `~/.agent-baton/hooks/`、`.zshrc` 的 `BATON_BIN` 与旧 `~/.agent-baton/bin/baton`——已由授权人<授权人>于 2026-12-15 补充确认，受保护环境包装器 `~/.config/memory-service-m6/bin/m6-client-exec` 已安装并合成测试通过，完整部署/备份/切换/回滚步骤见 `runbooks/M6-G9-DEPLOYMENT-RUNBOOK.md`，原 G9 硬性阻断已关闭；合成 CLI 启动/写闸门验证通过（`eval/acceptance/M6-PREFLIGHT-SYNTHETIC-STARTUP-20261215.json`）；窗口前无未关闭硬性阻断，S5/S8/D9–D12 与 W/F 项待窗口内执行；尚未进入真实窗口，尚未迁移真实数据。

**2026-12-16 运行状态**：旧版记忆已停用并迁移至新服务；Hindsight 1.3.2 引擎与投影 Worker 已按用户单独授权「启用 hindsight 引擎」启用并常驻运行，Memory Service 的 `/v1/search` 语义/混合检索可用；同日按用户指示「把 BATON 召回切换到语义/混合模式」将 BATON 显式召回切到 `hybrid`（自动启动上下文与精确键查询仍为 `lexical`）；启用过程、重排候选上限、召回切换与回滚方案见 `runbooks/M6-HINDSIGHT-ENABLEMENT-20261216.md`。同日完成真实项目全流程 E2E 测试：生命周期/投影/删除清理通过，跨语言 hybrid 在全局+项目 scope 下因多跳普通英文锚点碰撞全部 `insufficient_evidence`，详见 `docs/milestones/06-formal-migration/M6-REAL-PROJECT-E2E-20261216.md`；随后按用户「按建议执行」修复多跳锚点并完成回归：全量 381 tests OK、隔离 v4 320/320、源码锁已刷新（`local_drift()==[]`）、生产服务已重启，修复后真实 E2E 仅项目 scope hybrid 16/16、全局+项目 15/16（跨语言不再假性弃答），详见 `docs/milestones/06-formal-migration/M6-RETRIEVAL-ANCHOR-FIX-20261216.md`。同日新增用户级日志轮转 LaunchAgent `com.<user>.memory-service-logs-m6`（每小时检查、5 MiB 阈值、保留 3 份 0600 gzip，覆盖 service/worker/hindsight 六个日志），并归档截断旧 14M 服务错误日志，详见 `runbooks/M6-LOG-ROTATION-20261216.md`。

主实施计划：合并布局（`memory-service/` 位于 `agent-baton` 仓库内）下位于 `../docs/superpowers/plans/2026-12-14-independent-memory-system.md`；独立布局下位于同级 `agent-baton` 仓库的 `../agent-baton/docs/superpowers/plans/2026-12-14-independent-memory-system.md`。

## 当前进度

| 任务 | 状态 | 证据 |
|---|---|---|
| M0.1 环境隔离 | 完成 | `tests/fixtures/baton-dev-copy/`、`tests/fixtures/baton-source-manifest.json`、`eval/acceptance/isolation-report.json`（13/13） |
| M0.2 契约与兼容基线 | 完成 | `contracts/`、17 个冻结样本、`adapters/hindsight/` 空引擎 |
| M0.3 复现资产 | 完成 | `tests/fixtures/p0-assets.json`、`tests/fixtures/upstream-hindsight/`（固定提交 `a37f1f3`，MIT） |
| M0.4 冻结评测集 | 完成（v4 时间意图） | `eval/SPEC.md`、`eval/v4/`（320 条，SHA `28654b9b…`）；v3 稳定身份 SHA `9b0afc35…` |
| M0.5 技术对比 | 核心完成，可选能力关闭 | 数据库三轮通过；Hindsight 1.3.2 + E5/rerank ONNX 检索实测完成（`docs/milestones/00-foundation-baseline/M0.5-ENGINE-RESULTS.md`）；共享集 ONNX 候选 Hit@5 186/230、证据完整 182/230；抽取/容器/跨版未验证 |
| M0.6 验证报告与 V3.1 | 历史，已被 M0.7 取代 | `docs/milestones/00-foundation-baseline/M0.6-VALIDATION-REPORT.md`、`docs/milestones/00-foundation-baseline/V3.1-TECHNICAL-BASELINE.md` |
| M0.7 修订与 V3.2 | 完成 M0.7.9 修复并通过验收；V3.2 已冻结 | `docs/milestones/00-foundation-baseline/M0.7-VALIDATION-REPORT.md`、`docs/architecture/V3.2-TECHNICAL-BASELINE.md`、`docs/milestones/00-foundation-baseline/M0.7-ACCEPTANCE-REVIEW.md`；全套 184 项通过 |
| M1 治理核心 | 完成并复验通过 | `service/`（storage/domain/api）、`docs/milestones/01-governance-core/M1-GOVERNANCE-CORE.md`、`docs/milestones/01-governance-core/M1-ACCEPTANCE-REVIEW.md`、`eval/acceptance/governance-core.json`（9 场景）；27 项治理测试，全套 211 项通过 |
| M2 独立服务 | 已验收（2026-12-14） | `service/api/`、`service/retrieval/`、`clients/`、`docs/milestones/02-independent-service/M2-INDEPENDENT-SERVICE.md`、`docs/milestones/02-independent-service/M2-ACCEPTANCE-REVIEW.md`、`eval/acceptance/independent-service.json`（10 场景）、`locks/history/m2-dependency-lock.json`；37 项 M2 测试，全套 248 项通过 |
| M3 智能记忆 | 已验收（2026-12-15） | `adapters/hindsight/http_engine.py`、`service/domain/projection.py`、`workers/projection_worker.py`、`service/retrieval/intelligent.py`、`docs/milestones/03-intelligent-memory/M3-INTELLIGENT-MEMORY.md`、`docs/milestones/03-intelligent-memory/M3-ACCEPTANCE-REVIEW.md`、`eval/reports/m3-intelligent/v4-eval.json`（320/320 契约/状态/硬条件，Hit@1/5 230/230）、`eval/reports/m3-intelligent/shared-eval.json`、`eval/acceptance/intelligent-memory.json`（9/9 场景）、`locks/history/m3-hindsight-dependency-lock.json`；44 项 M3 测试（含 9 项 harness 自测），全套 292 项通过 |
| M4 升级与恢复 | 已验收（2026-12-15） | `service/domain/upgrade.py`、`service/domain/recovery.py`、Schema v4、多目标投影、`docs/milestones/04-upgrade-recovery/M4-UPGRADE-RECOVERY.md`、`docs/milestones/04-upgrade-recovery/M4-ACCEPTANCE-REVIEW.md`、`eval/acceptance/upgrade-recovery.json`（9/9 场景，R1–R7 + 100k 基准 4.96s）、`locks/history/m4-hindsight-dependency-lock.json`；26 项 M4 测试，全套 318 项通过；真实跨版本未验证 |
| M5a 隔离 BATON 副本接入 | 首轮 2 项 P1 + 1 项 P2 与第二轮 P1-3 已修复；第三轮独立复验通过、无新增阻断项，用户已验收（2026-12-15） | `tests/fixtures/baton-service-copy/`、`docs/milestones/05a-baton-integration/M5A-BATON-INTEGRATION.md`、`docs/milestones/05a-baton-integration/M5A-ACCEPTANCE-REVIEW.md`、`eval/acceptance/baton-integration.json`（8/8 场景，含新增回归检查）、`tests/fixtures/baton-copy-changes.json`；全套 322 项通过；运行期仅 Memory Service，服务不可用显式失败且不回写旧 JSONL，手动 review 与时间线/导出/日志受权/失败关闭，overview/baton://status 不输出旧 workbench 记忆 |
| M5b 一次性迁移与维护窗口 | 独立复验 P1/P2 及第二轮复验 P1-5/P2-1 残留已修复，最终独立验收复核通过，用户已验收（2026-12-15） | `migration/baton/`、Schema v5 增量旧元数据列、`docs/milestones/05b-baton-migration/M5B-IMPORT-RECONCILIATION.md`、`docs/milestones/05b-baton-migration/M5B-MAINTENANCE-WINDOW.md`、`docs/milestones/05b-baton-migration/M5B-ACCEPTANCE-REVIEW.md`、`docs/milestones/05b-baton-migration/M5B-INDEPENDENT-REVIEW.md`、`docs/milestones/05b-baton-migration/M5B-REACCEPTANCE-REVIEW.md`、`docs/milestones/05b-baton-migration/M5B-FINAL-ACCEPTANCE-REVIEW.md`、`eval/acceptance/migration-rehearsal.json`（13/13 场景）、`tools/m5b_acceptance.py`；20 项 M5b 测试，全套 342 项通过；M5a 复跑 8/8；仅合成数据与临时目录，未迁移真实数据 |
| M6 正式迁移 | 方案与预检清单草案已起草并完成审阅补正，受保护窗口操作 CLI 子命令已补齐并经用户验收（2026-12-15），合成数据预检桌面演练 16/16 场景通过（2026-12-15，OBS-1 已按方案 B 决策：引擎/Worker 关闭、词法降级、积压受控记录）；决策写入复核发现 3 项 P2 文档/门禁口径缺口，已按序补正并复验通过，等待用户验收（见 `docs/milestones/06-formal-migration/M6-DECISION-ACCEPTANCE-REVIEW.md`）；真实迁移授权与生产输入确认清单 G1–G9 门禁及 P1–P8 已全部确认（见 `docs/milestones/06-formal-migration/M6-AUTHORIZATION-CONFIRMATION.md`）；G1 已完成本机来源核对，6 个来源阻断点已修复并通过只读发现校验（见 `docs/milestones/06-formal-migration/G1-SOURCE-BLOCKER-FIX.md`）；G1 真实数据只读访问已由授权人<授权人>于 2026-12-15 对话内明确授权（授权记录 `M6-AUTH-20261215-01`，见 `docs/milestones/06-formal-migration/M6-AUTHORIZATION-RECORD.md`）；G1 已授权；G3/G5/G7/G9 已确认（操作者/独立复核者、目标环境与备份、生产 BATON 只读边界与 M5a 副本部署、客户端部署与回滚），§4 P1–P8 已确认；G2 窗口为 2026-12-15 12:50–2026-12-15 15:50 Asia/Shanghai（T-ABORT 15:05，T8 目标 15:20；2026-12-15 重新确认）；§5 最终迁移授权已由<授权人>于 2026-12-15 对话内确认；真实预检准备已于 2026-12-15 完成窗口前阶段（执行版预检清单、空目录/令牌、T-1 演练证据、来源元数据基线、受保护环境包装器与合成启动验证）；G9 实际配置位点已由授权人<授权人>于 2026-12-15 补充确认并写入 `runbooks/M6-G9-DEPLOYMENT-RUNBOOK.md`，原 G9 硬性阻断已关闭，窗口前无未关闭硬性阻断；S5/S8/D9–D12 与 W/F 项待窗口内执行；尚未进入真实窗口，未迁移真实数据 | `runbooks/M6-MIGRATION-PLAN.md`、`runbooks/M6-PREFLIGHT-CHECKLIST.md`、`docs/milestones/06-formal-migration/m6-preflight-run-20261219.md`、`eval/acceptance/M6-PREFLIGHT-PREP-20261215.json`、`eval/acceptance/M6-PREFLIGHT-SYNTHETIC-STARTUP-20261215.json`、`runbooks/M6-G9-DEPLOYMENT-RUNBOOK.md`、`deployment/client_exec.py`、`docs/milestones/06-formal-migration/M6-AUTHORIZATION-CONFIRMATION.md`、`docs/milestones/06-formal-migration/M6-PLAN-REVIEW.md`、`docs/milestones/06-formal-migration/M6-CLI-ACCEPTANCE-REVIEW.md`、`docs/milestones/06-formal-migration/M6-PREFLIGHT-REHEARSAL.md`、`docs/milestones/06-formal-migration/M6-DECISION-ACCEPTANCE-REVIEW.md`、`tools/m6_preflight_rehearsal.py`、`eval/acceptance/preflight-rehearsal.json`；CLI 新增 `window-check-ready`、`window-record-switch`、`window-record-incident`、`window-record-recovery`、`window-failure-decision` |

## 目录

- `service/`：M1 治理核心与 M2 独立服务。`storage/` 为 SQLite 库、FTS5 trigram 索引、迁移、单写者锁与删除账本；`domain/` 为修订/来源/幂等/审计/生命周期规则；`retrieval/` 为词法/键路径检索、上下文与快照；`api/` 为 Memory API v1 分发器与仅 loopback 的 HTTP 服务。人读设计见 `docs/milestones/01-governance-core/M1-GOVERNANCE-CORE.md` 与 `docs/milestones/02-independent-service/M2-INDEPENDENT-SERVICE.md`。
- `clients/`：stdlib 轻客户端（`memory_client.py`）、独立 CLI（`cli.py`）与 MCP stdio server（`mcp_server.py`），不依赖 BATON。
- `contracts/`：Memory API v1、字段 schema、错误语义、17 个兼容样本与空引擎协议。人读版见 `contracts/api_v1.md`。
- `adapters/hindsight/`：内部引擎协议、固定版本信息、`EmptyEngine` 与 Hindsight 1.3.2 公开 HTTP 适配器；业务层不得直接导入上游。
- `workers/`：投影 Worker，经内部 HTTP 协议消费投影任务，驱动 Hindsight retain/delete、租约心跳与清理。
- `migration/baton/`：M5b 旧 BATON 源只读快照/清单校验与原子还原、确定性导入计划、断点续跑导入（含逐修订类别与旧元数据持久化）、固定时刻对账（强制公开令牌与治理库审计）、维护窗口受保护状态机/服务端与客户端写闸门/事故恢复/故障边界、带令牌鉴权与账本校验的只读 SQLite 回退查询与 CLI（`python3 -B -m migration.baton`；含受保护窗口操作 `window-check-ready`、`window-record-switch`、`window-record-incident`、`window-record-recovery`、`window-failure-decision`）。
- `deployment/`：部署与 LaunchAgent 配置（`com.<user>.*.plist`、`run-hindsight-api.sh`、`rotate-logs.sh`、`client_exec.py`）；客户端入口为 `~/.config/memory-service/bin/client-exec`。
- `eval/`：M0 合成盲测集与冻结规范；v4 在 v3 稳定身份上增加结构化 `time_intent`，生成器为 `tools/build_eval_set.py`、`tools/normalize_eval_identity.py`、`tools/annotate_eval_time_intent.py`。
- `docs/milestones/00-foundation-baseline/M0.7-VALIDATION-REPORT.md`：M0.7 实测、修订、未测项与 M1 进入条件。
- `docs/milestones/00-foundation-baseline/M0.7-ACCEPTANCE-REVIEW.md`：独立验收复核、P0/P1 修复与复验记录。
- `docs/architecture/V3.2-TECHNICAL-BASELINE.md`：M0.7 技术基线（V3.2，2026-12-14 已冻结）。
- `tools/snapshot_baton.py`：从 BATON 工作树生成排除运行数据的源码副本与清单。
- `tools/verify_isolation.py`：在临时 HOME、临时 `AGENT_BATON_HOME` 和合成 Git 项目中运行源码副本。
- `tools/check_import_boundary.py`：禁止业务层耦合上游 SDK、模型框架、数据库扩展和本机绝对路径。
- `tools/fetch_upstream_assets.py`：按固定提交只读获取官方 system-tests、system-evals 与 LICENSE。
- `tools/audit_p0_assets.py`：清点 P0 自有资产、许可、摘要、缺失项与敏感内容。
- `tools/build_eval_set.py`：确定性生成并校验 320 条合成盲测案例。
- `tools/bench_database.py`：SQLite/PostgreSQL 隔离基准（写入、版本竞争、幂等、备份、崩溃/重启）。
- `tools/summarize_db_bench.py`：聚合多轮基准并按键值判定通过/失败。
- `tools/preflight_hindsight.py`：安装前检查目标目录、磁盘、Python、固定 PyPI 版本与模型快照体积；不下载权重。
- `tools/bench_hindsight.py`：在冻结 v4 案例上实测 Hindsight 的召回、Hit@1/Hit@5、证据与延迟。
- `tools/build_shared_eval.py`、`tools/bench_shared.py`：共享语料判别性压力集与 first_k/lexical 控制。
- `tools/crash_durability.py`、`tools/backup_recovery.py`、`tools/single_writer.py`、`tools/bench_capacity.py`：崩溃、备份/删除账本、单写者与容量证据。
- `tools/m1_acceptance.py`：在临时 `MEMORY_HOME` 上运行 M1 治理核心 9 个合成验收场景，产出 `eval/acceptance/governance-core.json`。
- `tools/m2_acceptance.py`：启动临时 loopback 服务，运行 M2 独立服务 10 个合成验收场景，产出 `eval/acceptance/independent-service.json`。
- `tools/m2_dependency_lock.py`：记录 stdlib-only 运行时依赖锁、源码 SHA-256 与隔离 venv 冒烟，产出 `locks/history/m2-dependency-lock.json`。
- `tools/eval_m3.py`：在冻结 v4 与共享压力集上端到端评测智能记忆服务（合成语料、临时 `MEMORY_HOME`、隔离 Hindsight 1.3.2）。
- `tools/m3_acceptance.py`：合成验收 9 个 M3 场景（适配器协议、投影恢复、Worker HTTP 往返、Worker 重建清理、混合排序/降级、多跳/弃答/隐私/冲突、两跳边界与路径证据、词法/降级证据门禁、状态默认关闭），产出 `eval/acceptance/intelligent-memory.json`。
- `tools/m3_dependency_lock.py`：记录 M3 stdlib-only 运行时依赖锁、源码 SHA-256 与隔离引擎只读包清单，产出 `locks/history/m3-hindsight-dependency-lock.json`。
- `docs/architecture/`：现行技术基线与规范（V3.2、M0.7-DATA-MODEL / IDEMPOTENCY / RECOVERY / WORKER-PROTOCOL / CAPACITY / DEPENDENCIES / SHARED-EVAL）。
- `docs/milestones/`：历史里程碑文档（`00-foundation-baseline`、`01-governance-core`、`02-independent-service`、`03-intelligent-memory`、`04-upgrade-recovery`、`05a-baton-integration`、`05b-baton-migration`；`06-formal-migration/` 为 M6 私有档案，见文首说明，不在工作树内）；历史文档保留原文与旧路径引用，新旧对照见 `docs/README.md`。
- `eval/acceptance/`：各阶段验收证据 JSON（`governance-core.json`、`independent-service.json`、`intelligent-memory.json`、`upgrade-recovery.json`、`baton-integration.json`、`migration-rehearsal.json`、`preflight-rehearsal.json`、`isolation-report.json` 等；`M6-PREFLIGHT-*` 属于 M6 私有档案，见文首说明）。
- `eval/reports/`：基准、评测与回归报告（`m0-baseline/`、`m3-intelligent/`、`m6-regression/`）。
- `locks/`：当前有效锁（`hindsight-lock.json`、`source-lock.json`）与 `locks/history/` 历史依赖锁（M2–M4）。
- `tests/fixtures/`：本地测试夹具（`baton-dev-copy/`、`baton-service-copy/`、`upstream-hindsight/`、`p0-assets.json`、`baton-source-manifest.json`、`baton-copy-changes.json`）；大体积/第三方副本被 `.gitignore` 忽略。
- `runbooks/`：M6 在役运维手册（`M6-G9-DEPLOYMENT-RUNBOOK.md`、`M6-HINDSIGHT-ENABLEMENT-20261216.md`、`M6-LOG-ROTATION-20261216.md`、`M6-MIGRATION-PLAN.md`、`M6-PREFLIGHT-CHECKLIST.md`、`M6-TMINUS1-READONLY-RECHECK-COMMANDS.md`）属于 M6 私有档案，不在公开仓库内，归档见文首说明。
- `<infra>/memory-service-hindsight-formal/`（代码仓外；合并布局下从 `memory-service/` 看是 `../../memory-service-hindsight-formal/`，独立布局下是 `../memory-service-hindsight-formal/`，由 `tools/paths.py::engine_home()` 统一解析）：在役 Hindsight 运行态，`venv/`（Hindsight 1.3.2，embedded-db + local-onnx）、`models/`（E5 + hs-rerank ONNX 锁定模型）、`home/`（`hindsight-m6` 嵌入式 PostgreSQL 数据与运行缓存）。
- `tools/m4_acceptance.py`：在临时 `MEMORY_HOME` 与 loopback 协议桩上演练 M4 清单隔离、R1–R7、重启/睡眠恢复和 100k 合成重建基准，产出 `eval/acceptance/upgrade-recovery.json`。
- `tools/m4_dependency_lock.py`：记录 M4 stdlib-only 运行时依赖锁、源码 SHA-256 与隔离引擎只读清单，产出 `locks/history/m4-hindsight-dependency-lock.json`。
- `tools/m5a_acceptance.py`：在临时 `AGENT_BATON_HOME`、合成 Git 项目与 loopback Memory Service 上验证 M5a 隔离副本第 6 节全部入口及离线失败行为，产出 `eval/acceptance/baton-integration.json`。
- `tools/m5b_acceptance.py`：在临时目录、合成旧源与隔离 Memory Service 上演练 M5b 快照恢复/篡改、源失败停止、导入中断续跑/幂等/响应丢失、对账与差异检出、维护窗口中止/就绪/客户端与服务端写闸门、开放后故障边界、M4 备份增量恢复、带令牌只读回退与隔离，产出 `eval/acceptance/migration-rehearsal.json`。

## 复现命令

```bash
# 全部测试（包含隔离复验与评测集冻结检查）
python3 -B -m unittest discover -s tests -v

# 边界检查
python3 -I -B tools/check_import_boundary.py --json

# 隔离复验
python3 -I -B tools/verify_isolation.py \
  --copy tests/fixtures/baton-dev-copy \
  --manifest tests/fixtures/baton-source-manifest.json \
  --report eval/acceptance/isolation-report.json

# 固定提交获取上游样本（只读，不执行）
python3 -I -B tools/fetch_upstream_assets.py

# 重建 P0 清单
# 合并布局（memory-service/ 位于 agent-baton 仓库内）使用 --baton-root ..；
# 独立布局（memory-service 与 agent-baton 同级）改为 --baton-root ../agent-baton。
python3 -I -B tools/audit_p0_assets.py \
  --baton-root .. \
  --upstream-dir tests/fixtures/upstream-hindsight \
  --upstream-license tests/fixtures/upstream-hindsight/LICENSE \
  --output tests/fixtures/p0-assets.json

# 校验评测集与生成器一致
python3 -I -B tools/build_eval_set.py --check

# 数据库基准（需要 Docker；三轮独立运行）
python3 -B tools/bench_database.py --backend both --output eval/reports/m0-baseline/db-run-1.json
python3 -B tools/bench_database.py --backend both --output eval/reports/m0-baseline/db-run-2.json
python3 -B tools/bench_database.py --backend both --output eval/reports/m0-baseline/db-run-3.json
python3 -I -B tools/summarize_db_bench.py \
  eval/reports/m0-baseline/db-run-1.json eval/reports/m0-baseline/db-run-2.json eval/reports/m0-baseline/db-run-3.json \
  --output eval/reports/m0-baseline/db-comparison-summary.json

# 安装前检查（只读元数据，不下载权重）
python3 -I -B tools/preflight_hindsight.py

# 引擎检索实测（先启动 Hindsight；生产环境使用 deployment/run-hindsight-api.sh）
python3 -I -B tools/bench_hindsight.py \
  --eval-dir eval/v4 \
  --budgets low,mid,high \
  --output eval/reports/m0-baseline/hindsight-retrieval-v4.json

# 共享语料控制与引擎判别（ONNX 默认）
python3 -I -B tools/bench_shared.py --eval-dir eval/shared --controls-only
python3 -I -B tools/bench_shared.py --eval-dir eval/shared --output eval/reports/m0-baseline/shared-retrieval-v4-onnx.json

# M1 治理核心验收（合成数据，临时 MEMORY_HOME，无需引擎）
python3 -I -B tools/m1_acceptance.py

# M2 独立服务验收与依赖锁（临时 MEMORY_HOME + loopback 随机端口）
python3 -I -B tools/m2_acceptance.py
python3 -I -B tools/m2_dependency_lock.py

# M5a 隔离 BATON 副本接入验收（合成数据、临时目录与 loopback 服务）
python3 -I -B tools/m5a_acceptance.py --output eval/acceptance/baton-integration.json
python3 -B -m unittest tests.test_m5a_baton_integration -q

# M5b 导入对账与维护窗口验收（合成旧源、临时目录与 loopback 服务）
python3 -I -B tools/m5b_acceptance.py --out eval/acceptance/migration-rehearsal.json
python3 -B -m unittest tests.test_m5b_migration -q

# M4 升级与恢复验收与依赖锁（合成数据 + loopback 协议桩，无需真实引擎）
python3 -I -B tools/m4_acceptance.py --output eval/acceptance/upgrade-recovery.json
python3 -I -B tools/m4_dependency_lock.py

# M3 智能记忆验收、依赖锁与冻结评测（评测需先启动隔离 Hindsight 1.3.2 API）
python3 -I -B tools/m3_acceptance.py --output eval/acceptance/intelligent-memory.json
python3 -I -B tools/m3_dependency_lock.py
python3 tools/eval_m3.py --suite v4 --run-tag m3a --output eval/reports/m3-intelligent/v4-eval.json
python3 tools/eval_m3.py --suite shared --run-tag m3shared --output eval/reports/m3-intelligent/shared-eval.json
# 核对报告源码指纹与依赖锁 source_lock_sha256 一致
python3 - <<'PY'
import json
lock = json.load(open("locks/history/m3-hindsight-dependency-lock.json"))["source_lock_sha256"]
for path in ("eval/acceptance/intelligent-memory.json", "eval/reports/m3-intelligent/v4-eval.json", "eval/reports/m3-intelligent/shared-eval.json"):
    report = json.load(open(path))
    print(path, report.get("source_lock_sha256") == lock)
PY
```

## 规则

- 运行时代码默认只依赖 Python 标准库；新增依赖必须在 M0 报告中记录理由和版本。
- 测试与验证一律使用临时目录、合成项目和合成记忆，不读取 `~/.agent-baton`。
- 不在本工程启动、升级或迁移真实 Hindsight 实例；M0.5 对比使用隔离环境并单独授权。
- 评测集冻结后不得用于调参；调参样本必须转为回归集并新增盲测案例。
- 冻结 v4 是验收评测集；共享压力集是复制语料导致并列候选的诊断压力集（结构上 Hit@1 不可等同 v4 阈值），不替代 v4 验收。
- 提交与推送须用户明确授权；M0.7.9 验收后当前工作树仍未提交。

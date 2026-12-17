# 文档与证据目录导览

`memory-service/` 顶层只保留代码包、工具、测试与少量运行/文档入口。原先按施工阶段编号平铺的 `m0/`–`m6/` 已按“代码 / 文档 / 证据 / 报告 / 锁 / 夹具 / 运行手册”重新归位（阶段 1，2026-12-16）。

## 顶层结构

- 运行时代码：`service/`、`clients/`、`contracts/`、`adapters/`、`workers/`、`migration/`、`deployment/`
- 开发与验收：`tools/`、`tests/`（夹具在 `tests/fixtures/`）、`eval/`（冻结评测集 + `eval/acceptance/` 验收证据 + `eval/reports/` 基准/评测/回归报告）
- 锁与密钥无关的版本指纹：`locks/`（当前有效锁）与 `locks/history/`（历史依赖锁）
- 文档：`docs/architecture/`（现行基线）、`docs/milestones/`（各阶段历史设计、验收复核与审计记录）
- 运维：`runbooks/`（M6 在役手册；属于 M6 私有档案，不在公开仓库内，归档见下文「移出代码仓的本机资料」；历史冻结版本保留旧路径引用）、`runbooks/changelog/`（首次自动升级成功后创建）
- 代码仓外运行态：`<infra>/memory-service-hindsight-formal/{venv,models,home}`（合并布局下从 `memory-service/` 看是 `../../memory-service-hindsight-formal/`，由 `tools/paths.py::engine_home()` 统一解析）—— Hindsight 1.3.2 venv、锁定 ONNX 模型与 `hindsight-m6` 嵌入式 PostgreSQL 数据（`m0/` 已移除）。

> M6 私有档案：`docs/milestones/06-formal-migration/`、`runbooks/` 与 `eval/acceptance/M6-*.json` 含个人身份信息，不随公开仓库分发，归档在 `/Volumes/External/memory-service-m6-backup/merge-prep-20261217-010654/memory-service-private-records.tar.gz`（包内路径 `docs/private/m6-formal-migration/`、`docs/private/runbooks/`、`docs/private/M6-*.json`）。下文与 README 中这些路径均指该归档。

> 测试夹具：`tests/fixtures/{baton-dev-copy,baton-service-copy,upstream-hindsight}` 为本地/第三方大副本，已由 `.gitignore` 排除，不随仓库分发；缺失时相关测试会跳过。`upstream-hindsight` 可由 `tools/fetch_upstream_assets.py` 重新获取。

## 里程碑编号说明（原 m0–m6）

| 原目录 | 含义 | 历史文档 | 证据/报告 |
|---|---|---|---|
| `m0` | 前置验证与基线：环境隔离、契约、评测集、Hindsight 选型、V3.2 冻结 | `docs/architecture/`（V3.2、M0.7-* 规范）、`docs/milestones/00-foundation-baseline/`（M0.5/M0.6/M0.7 验证与验收） | `eval/acceptance/isolation-report.json`、`eval/reports/m0-baseline/` |
| `m1` | 治理核心：SQLite 存储、修订、幂等、审计、删除账本 | `docs/milestones/01-governance-core/` | `eval/acceptance/governance-core.json` |
| `m2` | 独立服务：Memory API v1、loopback HTTP、检索、客户端/CLI/MCP | `docs/milestones/02-independent-service/` | `eval/acceptance/independent-service.json`、`locks/history/m2-dependency-lock.json` |
| `m3` | 智能记忆：Hindsight 适配器、投影 Worker、语义/混合检索 | `docs/milestones/03-intelligent-memory/` | `eval/acceptance/intelligent-memory.json`、`eval/reports/m3-intelligent/`、`locks/history/m3-hindsight-dependency-lock.json` |
| `m4` | 升级与恢复：版本清单、升级/回退、备份恢复 | `docs/milestones/04-upgrade-recovery/` | `eval/acceptance/upgrade-recovery.json`、`locks/history/m4-hindsight-dependency-lock.json` |
| `m5a` | 与 BATON 隔离副本接入 | `docs/milestones/05a-baton-integration/` | `eval/acceptance/baton-integration.json`、`tests/fixtures/baton-service-copy/`、`tests/fixtures/baton-dev-copy/` |
| `m5b` | 一次性只读迁移、对账与维护窗口 | `docs/milestones/05b-baton-migration/` | `eval/acceptance/migration-rehearsal.json` |
| `m6` | 正式迁移、切换、旧版停用及后续启用/修复 | 私有档案：`runbooks/`（在役手册）、`docs/milestones/06-formal-migration/`（其他审计与复核） | `eval/reports/m6-regression/`、`locks/source-lock.json`；preflight/freeze JSON 属私有档案 |

## 旧路径 → 新路径

- `m0/<文档>.md` → `docs/architecture/<文档>.md`（仅 V3.2 与 M0.7 规范）或 `docs/milestones/00-foundation-baseline/<文档>.md`
- `m0/<报告>.json` → `eval/reports/m0-baseline/<报告>.json`
- `m0/hindsight-lock.json` → `locks/hindsight-lock.json`
- `m0/hindsight-auto-update.json` → `~/.local/state/memory-service/hindsight-auto-update/hindsight-auto-update.json`
- `m0/baton-dev-copy/`、`m0/baton-source-manifest.json`、`m0/p0-assets.json`、`m0/upstream-hindsight/` → `tests/fixtures/` 同名
- `m0/isolation-report.json` → `eval/acceptance/isolation-report.json`
- `m1/*.md`、`m2/*.md`、`m3/*.md`、`m4/*.md`、`m5a/*.md`、`m5b/*.md`、`m6/*.md` → `docs/milestones/<阶段目录>/`（其中 6 个 M6 手册与 `06-formal-migration/` 属私有档案，归档于外部私有记录包）
- `m1/governance-core.json`、`m2/independent-service.json`、`m3/intelligent-memory.json`、`m4/upgrade-recovery.json`、`m5a/baton-integration.json`、`m5b/migration-rehearsal.json`、`m6/preflight-rehearsal.json` → `eval/acceptance/`（`M6-PREFLIGHT-*.json`、`M6-TEMPLATE-FREEZE-*.json` 属私有档案）
- `m2/dependency-lock.json`、`m3/hindsight-dependency-lock.json`、`m4/hindsight-dependency-lock.json` → `locks/history/m2-dependency-lock.json`、`locks/history/m3-hindsight-dependency-lock.json`、`locks/history/m4-hindsight-dependency-lock.json`
- `m3/v4-eval.json`、`m3/shared-eval.json` → `eval/reports/m3-intelligent/`
- `m5a/baton-dev-copy/` → `tests/fixtures/baton-service-copy/`
- `m5a/baton-copy-changes.json` → `tests/fixtures/baton-copy-changes.json`
- `m6/M6-SOURCE-LOCK.json` → `locks/source-lock.json`
- `m6/{m3-acceptance-retrieval-fix-*,v4-eval-retrieval-fix-*,real-project-e2e-*}.json` → `eval/reports/m6-regression/`

## 移出代码仓的本机资料

- 迁移个人/配置备份与授权打印件移到了 `/Volumes/External/memory-service-m6-backup/records/m6/`：
  `g1-fix-backup-20261215/`、`g1-source-inventory.tsv`、`M6-AUTHORIZATION-RECORD-PRINT.pdf`、`M6-AUTHORIZATION-RECORD-PRINT.html`。
- 已废弃的 M0.5 实验运行态移到了 `/Volumes/External/memory-service-m6-backup/m0-lab-archive/`：
  `pgdata/`、`home/`、`hindsight-api*.log`、`hindsight-install.log`、`hindsight-api.pid`、`run-hindsight-api.sh`。
- 迁移前快照：`/Volumes/External/memory-service-m6-backup/pre-reorg/memory-service-pre-reorg-20261216.tar.gz`。
- M6 私有记录（`docs/private/m6-formal-migration/`、`docs/private/runbooks/`、`docs/private/M6-*.json`）：`/Volumes/External/memory-service-m6-backup/merge-prep-20261217-010654/memory-service-private-records.tar.gz`；公开仓库只保留 `docs/private/README.md`。
- 阶段 2 退役的旧 venv：`/Volumes/External/memory-service-m6-backup/phase2-retired/hindsight-venv/`（归档副本内的 shebang/activate/pyvenv.cfg 已改指归档路径，挂载该卷时可作应急回退环境；新环境位于 `<infra>/memory-service-hindsight-formal/venv`，合并布局下为 `../../memory-service-hindsight-formal/venv`）。

> 历史文档与 M6 冻结记录保留原文（包括其中的旧 `m0/`–`m6/` 路径引用），以便审计哈希与原文一致；`runbooks/` 下的现行手册链接已按新目录更新。查找对应新位置请以上表为准。

## 2026-12-16 去 `-m6` 改名

系统已正式运行，`-m6` 只是 M6 迁移阶段的部署标签，现已统一去掉（历史文档与 M6 冻结记录保留原文）：

| 旧名 | 新名 |
|---|---|
| `com.<user>.memory-service-m6` | `com.<user>.memory-service` |
| `com.<user>.hindsight-api-m6` | `com.<user>.hindsight-api` |
| `com.<user>.memory-projection-worker-m6` | `com.<user>.memory-projection-worker` |
| `com.<user>.memory-service-logs-m6` | `com.<user>.memory-service-logs` |
| `com.<user>.baton-daily-review-m6` | `com.<user>.baton-daily-review` |
| `~/.config/memory-service-m6/` | `~/.config/memory-service/` |
| `~/.config/memory-service-m6/bin/m6-client-exec` | `~/.config/memory-service/bin/client-exec` |
| `deployment/run-hindsight-api-m6.sh` | `deployment/run-hindsight-api.sh` |
| `deployment/rotate-logs-m6.sh` | `deployment/rotate-logs.sh` |
| `deployment/m6_client_exec.py` | `deployment/client_exec.py` |
| `--worker-id memory-projection-m6` | `--worker-id memory-projection` |
| `~/.local/state/agent-baton/daily-review-m6.*` | `~/.local/state/agent-baton/daily-review.*` |

未改名（保留 `-m6`）：`/Volumes/External/memory-service-m6-backup/` 归档目录、`pg0://hindsight-m6` 嵌入式数据库名，以及历史文档中的原文引用。

`agent-baton-m6` 与只读发布树 `agent-baton-prod` 已于 2026-12-16 退役（提交 `ed19606`）：生产客户端、`BATON_BIN` 与部署脚本统一运行当前工作检出（`<checkout>/bin/baton`），`deployment/client_exec.py` 与 `deployment/install.py` 从内容标记解析工作检出，不再固定发布目录。退役决策原文见私有归档 `docs/private/m6-formal-migration/M6-REBASELINE-20261216.md`。

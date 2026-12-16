# M5b 空 `project_events` 规则修订与回归验收（2026-12-15）

> 状态：规则已修订，本地回归验收通过，**用户已于 2026-12-15 接受本次修订**。仅使用仓库与合成/临时数据；未读取真实记忆正文，未修改生产 BATON，未启动真实服务或引擎/Worker，未 commit/push。

## 1. 触发与根因

- 触发：M6 窗口 T2（2026-12-15 12:53 CST）执行真实 `snapshot` 时返回 `source_corrupt: empty event source: events.jsonl`，`source_id=project_990430739bc4_events`，`role=project_events`。
- 根因：G1 来源阻断修复时为 3 个原本缺少事件文件的已注册项目创建了 0 字节 `events.jsonl`（`companion-demo`、`game-companion-miniprogram`、`interior-ai-platform`），而 M5b `migration/baton/source.py` 的 `_parse_file` 把 `project_events` 与全局来源一并要求至少 1 条事件，导致规则冲突。
- 处置：按 F2 中止 T2 并回滚旧端（见 `/Volumes/External/memory-service-m6-backup/evidence/t2-abort-20261215.json`）；用户随后指示“调整 M5b 空 project_events 规则并回归验收”。

## 2. 规则修订

- 全局事件来源保持失败关闭：`workbench.jsonl` 与 `archive/workbench-*.jsonl` 为空或全空白仍返回 `source_corrupt`。
- 注册项目 `events.jsonl`：
  - 缺少文件：仍返回 `source_missing`（存在 `.agent-baton` 时）。
  - 存在但为空（0 字节）或仅空白：视为合法的零事件项目，不报 `source_corrupt`，不伪造任何事件或记忆。
  - 清单仍记录该来源文件（`role=project_events`、实际字节数、`events=0`、`memory_events=0`、`non_memory_events=0`），`projects` 条目保持 `events_present=true` 与 `events_source_id`；计划包含该项目的 `events_present=true` 元数据但不生成流。
  - 非法 UTF-8/JSON、非记忆事件形状损坏、符号链接/非普通文件、锁忙、快照期间变化仍按原规则失败关闭。
- 代码位置：`migration/baton/source.py` `_parse_file` 的失败关闭条件由 `("global_archive", "global_workbench", "project_events")` 收窄为 `("global_archive", "global_workbench")`，并补充注释。

## 3. 变更文件

| 文件 | 变更 |
|---|---|
| `migration/baton/source.py` | 空/空白 `project_events` 按零事件项目接受；全局空来源保持失败关闭 |
| `tests/test_m5b_migration.py` | 空/空白项目事件快照/校验/还原/计划用例；缺失项目事件文件仍失败用例；零事件项目导入与对账用例；原拒绝用例保留全局空/空白 archive/workbench 与损坏非记忆事件，新增空白 archive |
| `tools/m5b_acceptance.py` | 新增 `empty_project_events_allowed` 场景并纳入全场景 `ok` |
| `m5b/M5B-IMPORT-RECONCILIATION.md` | 更新 §3.1、§3.4 与 §8 口径/证据 |
| `m6/M6-SOURCE-LOCK.json` | 更新迁移源码指纹（`source.py` 46526 字节，SHA-256 `922aa3881bc44607c1752d27ef1f558cba54c7c09cd5606a1620f7e8533eb7e8`；`migration_source_lock_sha256=48c32be12701062a9aeb5678fafa2fa2b183a21cbc9c5510c8e29c3c8f4007fb`；lock SHA-256 `27ba1daea10a2bdb43ed26bae78fb890cb4d9d2baf9840e7172d86a52cf33adf`） |

## 4. 回归验收结果

| 检查 | 命令 | 结果 |
|---|---|---|
| M5b 单测 | `python3 -B -m unittest tests.test_m5b_migration -v` | **25 项通过**（新增 `test_empty_and_blank_project_events_are_zero_event_projects`、`test_registered_project_state_requires_events_file`、`test_import_and_reconcile_with_zero_event_project`） |
| 全量单测 | `python3 -B -m unittest discover -q` | **347 项通过**（38.186 秒） |
| M5b 合成演练 | `python3 -B -I tools/m5b_acceptance.py` | **ok=true，14/14 场景通过**；`empty_project_events_allowed=true`；失败关闭场景全部保持；耗时约 2.11 秒；峰值 3,736,492 字节（3.563 MiB） |
| M6 合成预检 | `python3 -B -I tools/m6_preflight_rehearsal.py --out /tmp/m6-preflight-after-empty-project-rule.json` | **ok=true，16/16 场景通过**（仅写入 `/tmp`，未覆盖冻结证据） |

- M5b 演练证据：`m5b/migration-rehearsal.json`（SHA-256 `107fa8bd29b6e30381d37db07f5242c76ebe888b4940171c46c125f58818e9a3`，`generated_at=2026-12-15T04:58:46.332Z`）。
- 新场景验证：零事件项目加入后 `source_files=6`、`projects=3`，`events_total=15`/`unique_memory_events=12` 不变，`verify_ok=true`、`drift_ok=true`、计划 `streams=9`/`revisions=12`，来源未改变。

## 5. 与 M6 窗口的关系

- 本次修订仅修复迁移工具与验收测试，不重启已中止的 M6 窗口，也不复用任何旧快照批次。
- `m6/M6-SOURCE-LOCK.json` 已更新；此前基于旧迁移锁的 M6 授权确认、预检 prep、T-1 清单与模板冻结文件（其中记录旧锁 SHA-256 `a68cce02...`）须在新窗口前重新生成/重新冻结，不能直接沿用。
- 3 个真实项目的 0 字节 `events.jsonl` 保持不变；下一次 M6 窗口须重新授权、重新执行 T-1 与 T0/T1，并重新取快照。

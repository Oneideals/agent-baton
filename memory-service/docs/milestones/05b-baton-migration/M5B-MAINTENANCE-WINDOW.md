# M5b 维护窗口操作清单与故障边界

> 状态：独立复验 P1/P2 问题及第二轮复验发现的 P1-5 服务启动账本与 P2-1 中间目录符号链接残留均已修复并完成本地复验，用户已验收（2026-12-15；未 commit/push）。本清单供 M6 经单独授权后的正式迁移执行；M5b 只在隔离副本使用合成数据演练，不读取真实记忆、不修改生产 BATON。

## 1. 核心原则

> [!important]
> 以“开放新端写入”为唯一分界。开放前任一检查失败或超出窗口：保持新端关闭、隔离导入批次、恢复旧端客户端与任务、验证旧端读写后结束维护，原始来源不变。开放后新服务或引擎异常：新治理库是唯一写入点，引擎故障先用词法检索，服务故障回退只读兼容程序，禁止切回迁移前旧库。治理库损坏或写入状态不确定：暂停不确定读写，按已开放处理，从独立备份恢复并重放后续变更、删除与权限记录，核验后再开放。

## 2. 正式窗口步骤（M6 执行，M5b 演练对应）

### 2.1 确认窗口

- [ ] 核对 M5b 演练报告（`m5b/migration-rehearsal.json`）、预计各步耗时、磁盘空间峰值、授权范围、备份位置和中止时点。
- [ ] 确认全部所需磁盘已连接；不得把未挂载或不可用项目当作空项目（快照器对缺失注册路径直接返回 `source_missing`）。
- [ ] 确认未经授权不复制真实数据、不发送给模型；只启用已批准配置，LLM 抽取/观测/Reflect/私有语义索引/跨版本升级保持默认关闭。
- [ ] 演练记录（合成）：预计耗时约 2 秒，磁盘峰值约 3.45 MiB（见 `m5b/migration-rehearsal.json` 的 `steps_ms` 与 `space`；真实数据需在 M6 前重新评估）。

### 2.2 暂停旧写入

- [ ] 停止或隔离旧 CLI、长驻 MCP、Hook、Worker 的记忆写入，等在途操作完成。
- [ ] 暂停 `scripts/sync_agent_memory.py` 等可能轮转归档、重写来源或刷新旧视图的任务，并防止自动重启。
- [ ] 窗口内旧端新请求明确返回维护状态，不报告虚假成功；不留下仍在写来源的进程。

### 2.3 固定并备份来源

- [ ] 核对全局、归档、项目注册表、项目 `.agent-baton` 与显式别名清单。
- [ ] 在旧文件锁保护下取得一致只读快照：

```bash
python3 -B -m migration.baton snapshot --source <legacy-home> --out <snapshot-dir>
```

- [ ] 验证备份可读、摘要一致、能还原：

```bash
python3 -B -m migration.baton verify-snapshot \
  --snapshot <snapshot-dir> --restore-dir <empty-restore-dir>
```

- [ ] 来源缺失、损坏、锁忙、快照期间变化、身份/顺序冲突或 `private_public_transition` 时中止；不得绕过检查。
- [ ] 保存可恢复的运行配置与代码版本；原始来源文件不改写。

### 2.4 全量导入

- [ ] 保持新服务对外业务停写（双层写闸门）：客户端使用 `migration/baton/window.py` 的 `GatedMemoryClient`；服务端启动时附加 `--write-gate <window-dir>/write-gate.json`，在闸门关闭时对公开 `POST`/`DELETE` 返回 `403 forbidden`，仅允许带 `can_import=true` 的令牌且 `Idempotency-Key` 前缀为 `mig_` 的导入器写入。服务端闸门与网络/进程隔离、最小令牌权限叠加使用，M6 部署仍须限制业务客户端在开放前不可达或无权写入。
- [ ] 从只读快照导入新治理库，记录本次批次与事件到修订映射：

```bash
python3 -B -m migration.baton import \
  --snapshot <snapshot-dir> --base-url http://127.0.0.1:<port> \
  --token <owner-token> --workdir <import-work>
```

- [ ] 中断后只在相同快照、相同工作目录安全重跑；确定性幂等键不新增修订。
- [ ] 若恢复过旧端写入，丢弃旧批次并重新取得完整新快照，不复用旧批次状态。

### 2.5 对账并建立索引

- [ ] 在同一核对时刻比较新旧有效集合和全部历史修订、重复记录、顺序、字段、权限、项目身份与来源映射：

```bash
python3 -B -m migration.baton reconcile \
  --snapshot <snapshot-dir> --base-url http://127.0.0.1:<port> \
  --token <owner-token> --public-token <public-token> \
  --service-db <governance.sqlite3> \
  --batch-state <import-work>/batch-state.json --out <reconcile-report.json>
```

- [ ] `--public-token` 与 `--service-db` 为必填项；同一时刻与 `--time-intent`/`--timezone`（默认 `instant`）语义由对账与回退共同遵循。未解释差异必须归零（`ok=true`、`difference_count=0`）；保存差异报告。
- [ ] 核对 `projection_map`/投影任务：只向引擎投递获准处理的有效公开版本；私有、过期、已撤销、已删除版本不进入普通检索；来源映射与清理状态一致。
- [ ] 开放前用当前时间再次复核过期和权限。

### 2.6 统一切换

- [ ] 再次核实来源未漂移（`check-drift`），旧写入口已停用，授权与备份就绪；缺失时切换被阻止：

```bash
python3 -B -m migration.baton check-drift --snapshot <snapshot-dir> --source <legacy-home>
```

- [ ] 完成对账后先推进到 `reconciled`，再执行 `window-check-ready` 记录切换前就绪证据（对应 `window.check_switch_ready`：来源漂移、旧写入停止、备份验证、恢复机制就绪、客户端就绪、授权有效）；`imported` 阶段提前检查会返回阻断项。
- [ ] 记录统一切换（`window-record-switch`，对应 `window.record_switch`，要求已验证的就绪证据）；通用 `window-transition` 禁止直接写入 `switched`/`open`/`post_open_incident`/`recovered` 等受保护状态。在 `window-open`/`window.open_writes` 之前新端业务写入保持关闭。
- [ ] 更新并重启所有客户端与长驻进程；在新端仍禁止业务写入时验证 CLI、MCP、启动简报、Fleet、交接及日报预览。M5b 演练用隔离 M5a 副本在写入闸门关闭时对已导入项目执行 CLI `recall`，确认读取成功、原始事件时间保留且治理库记忆/修订数不变；MCP、启动简报、Fleet、交接、日报预览的入口契约由 M5a 合成验收（`m5a/baton-integration.json` 8/8 场景）覆盖，M6 窗口仍需逐项复核。
- [ ] 验证新库备份与后续变更恢复机制就绪（M4 `RecoveryManager` 备份、验证、暂存恢复、增量导出/重放）。
- [ ] 保存切换状态与回执后开放新端写入（`window.open_writes` 先持久化 `open` 状态再写出 `write-gate.json`；若两步之间崩溃，重启后再次调用 `open_writes` 会在核验原开启证据后补写闸门，崩溃窗口期间保持失败关闭）；仅此后允许业务写入。

### 2.7 验证与退役

- [ ] 用获准的测试范围检查写入、回读、同一操作重试（相同幂等键重放）、修订、可见性变更、撤销与删除；确认新治理库为唯一写入点。
- [ ] 确认旧记忆路径无新增写入（比对旧来源摘要、确认旧任务未恢复写记忆）；仅恢复已适配的常规任务。
- [ ] 开放后若发生事故：执行 `window-record-incident`（对应 `window.record_incident`）将状态转为 `post_open_incident` 并关闭写入闸门；排查后以 `window-record-recovery`（对应 `window.record_recovery(checks={...})`）逐项传入检查（全部为 true）记录恢复（状态 `recovered`，闸门仍关闭）；仅在核验证据完整时允许再次 `window-open`/`window.open_writes` 恢复写入。通用 `window-transition` 无法绕过这些入口。
- [ ] 服务重启进入正常启动路径时，在数据库完整性与账本哈希校验后幂等重放尚未反映到治理库的 delete/revoke/privatize 账本意图，再开始提供服务；避免账本已落盘、数据库事务未提交的崩溃重启复活内容。
- [ ] 旧记忆实现退出服务；保留受控只读备份与迁移报告，按留存规则处置；BATON 继续负责任务与交接。

## 3. 故障边界与恢复动作

| 时点 | 触发 | 规范动作 | 代码/回退支持 |
|---|---|---|---|
| 开放前 | 任一检查失败、超出窗口、来源漂移、导入/对账失败 | 保持新端关闭；隔离导入批次；恢复旧客户端与任务；验证旧端读写；原始文件保持不变 | `window.pre_open_abort` 记录 `aborted` 与恢复动作；`failure_decision(before_open)` 返回 `abort_and_restore_old` |
| 开放后 | 新服务进程异常 | 保留新治理库为唯一写入点；禁止切回旧库；回退只读兼容程序读取新治理库 | `failure_decision(after_open, service)` 返回兼容回退；`migration/baton/fallback.py` 要求令牌文件与令牌（或已认证 `Viewer`），只读 `governance.sqlite3`（`mode=ro`、`query_only`），校验删除/撤销/私有化权威账本与数据库状态一致（未落库或篡改/缺失即失败关闭），遵守租户/作用域/公开私有、`valid_to`/`recorded_at` 双模式边界与类别过滤，保留旧端权重字段与中文 bigram 匹配，拒绝写入且不读取旧 JSONL |
| 开放后 | 检索/投影引擎异常 | 新治理库保持唯一写入点；先用词法检索降级返回结果，不回写旧库 | 服务在无引擎/引擎故障时 `search` 返回 `degraded` + 词法结果；`failure_decision(after_open, engine)` 标记 `lexical_fallback` |
| 开放后或写入状态不明 | 治理库损坏、切换中断、不能排除已接受新写入 | 暂停不确定读写；核对持久化切换记录与业务回执；按已开放处理；从独立备份恢复并重放后续变更、删除、权限记录；核验后再开放 | `failure_decision(governance/uncertain)` 返回 `pause_uncertain_reads_and_writes`、`assume_post_open_if_writes_possible`、`restore_from=independent_backup`、重放列表与 `verify_before_reopen`；M4 恢复流程提供备份校验、增量链、账本重放与暂存验证发布 |

## 4. M5b 合成演练覆盖

`python3 -I -B tools/m5b_acceptance.py` 产出 `m5b/migration-rehearsal.json`。每个场景与步骤对应如下：

| 演练场景 | 覆盖的清单步骤 / 要求 | 结果 |
|---|---|---|
| `snapshot_verify_plan` | 2.3 快照、还原验证、来源完整性；相同时间戳旧读取顺序；重复记录单列；非记忆事件保留；计划摘要不含原文 | 通过 |
| `fail_closed_sources` | 2.3 缺失/未挂载项目、损坏 JSON、重复 seq、未映射项目、同 ID 内容冲突、私人→公开历史、锁忙、来源漂移 | 通过 |
| `import_interrupted` / `import_resume_rerun_reconcile` / `lost_response_retry` | 2.4 中断重跑、相同快照安全重跑不新增修订、响应丢失幂等重试、事件到修订映射、2.5 同一时刻对账零差异 | 通过 |
| `pre_switch_abort` | 2.6 切换前证据不足/漂移阻止切换；开放前中止恢复动作；旧来源摘要不变 | 通过 |
| `switch_gated_reads` | 2.6 记录切换后新写入仍关闭；客户端写闸门与服务端原始 HTTP 写拦截均生效且治理库计数不变；导入器 `mig_` 幂等键放行；CLI `recall` 读取导入数据成功并保留原始事件时间 | 通过 |
| `post_open_operations` | 2.7 开放后写入、回读、同操作重试、修订、可见性变更、撤销、删除、历史版本验证 | 通过 |
| `engine_failure_lexical_fallback` | 3 引擎异常时词法降级返回有效结果且新写入点不变 | 通过 |
| `post_switch_backup_restore` | 2.6/3 新库备份、增量导出、暂存恢复、删除账本重放、后续变更/删除/权限在恢复库中存在 | 通过 |
| `post_switch_fallback` | 3 服务停止后只读回退程序与 CLI 使用令牌读取新库：公开有效集合正确，私有/过期/撤销/删除均隐藏，所有者授权可见私有，拒绝写入且未使用旧来源；未认证/越权/账本未落库或篡改失败关闭另由 `tests/test_m5b_migration.py` 回归测试覆盖 | 通过 |
| `failure_boundary_decisions` | 3 开放前/开放后服务/引擎/治理不确定四类决策 | 通过 |
| `isolation_and_retirement_inputs` | 1 仅临时目录与 loopback、旧来源未被修改、旧实现退役输入 | 通过 |

## 5. 演练耗时与空间（合成规模）

来源：`m5b/migration-rehearsal.json`（合成数据 5 个来源文件、13 次记忆事件出现、9 条流、12 个修订）。最近一次运行总计约 2.07 秒，磁盘峰值约 3.485 MiB（3,654,141 字节，`space.peak_mib=3.485`）；各步骤耗时见报告 `steps_ms`，分步空间采样见 `space.samples`。这些数字仅代表合成演练规模，M6 正式迁移前必须按真实数据量重新估算窗口、磁盘和备份空间。

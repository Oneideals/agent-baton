# Agent Baton Git 提交、双锚点快照与安全门禁重设计

日期：2026-12-16

## 1. 意图与背景

Agent Baton 设计 Git 提交与快照机制的四个核心初衷始终不变：

1. **方便提交**：每次 Agent 修改完代码后，能够顺畅、低阻力地完成本地提交；
2. **零漏提交**：确保 Agent 新建或修改的文件不会因为漏 `git add` 或部分暂存而被遗漏丢失；
3. **按轮回滚**：每一轮 Agent 修改代码后（甚至改到一半出错时），都能一键精确退回到修改前的干净状态；
4. **GitHub 历史清晰可读**：规范提交说明格式，在 GitHub Commits 页面浏览历史时，无需逐一点开庞大 diff 就能看清每次提交的改动目的与具体涉及的文件明细。

在实际高频使用与本次现场排查中，旧版“方案 X 物理隔离门禁 + 日常强制五段式检验”暴露出五项严重阻碍正常开发的缺陷：

1. **多行提交正文被误作 Shell 脚本解析（误拦）**：Claude Code / Codex 标准多行提交写法 `git commit -m "$(cat <<'EOF' ... EOF)"` 会被 `hooks/agent_push_gate.py` 递归提取 heredoc 正文并当作 Shell 命令分析；只要提交说明中出现 `git push`、`baton sync-git` 示例或英文撇号（触发引号解析回退），纯本地 `git commit` 就会误触发推送拦截或系统弹窗。
2. **18 类受保护路径的“连坐式”误保护**：`agent_push_gate.py` 锁死了 `.claude/settings.json`、`.codex/hooks.json`、`cast.json`、`.gitconfig`、`.githooks`、`agent_push_gate.py` 等 18 类路径，且 `git add`、`git commit`、`baton start`、`baton commit` 均不在其只读白名单中——不仅正常维护配置和 Baton 自身被拦死，连提交摘要中提到这些文件名都会触发 `[Baton 防篡改门禁]`。
3. **`osascript` 弹窗信息真空**：弹窗仅展示仓库路径与 7 位短 SHA，无分支、无目标远端、无改动摘要，且误报时照弹不误，点击“允许”失去实际判断价值。
4. **全局惩罚式 `commit-msg` 阻碍顺手提交**：Claude Code 默认追加的 `Co-Authored-By: Claude...` 被直接报错打回；日常 `feat:` 提交一律被强制要求撰写“五段式发版长文 + 禁含内部路径的官网发布日志”，迫使 Agent 反复碰壁重试。
5. **单向快照盲区与密钥误报连坐（现场实测发现）**：
   - 旧快照仅在回合结束（`Stop`）或手动调用时触发，缺少**改前基线（`pre-turn`）**；若工作区原有未提交改动，新一轮 Agent 直接改坏文件后无法只回退本轮增量；
   - `DIFF_SECRET_PATTERNS` 中的 `Generic API Token Assignment` 会将测试代码里的全大写标记常量（如 `SECRET_USER_PROMPT_MARKER` 常量赋值）误判为真实密钥，并直接**中止整棵工作树的本地 `ref` 快照**，导致同工作区其余 20+ 个正常代码文件全部失去自动快照保护；
   - `baton commit` 在部分文件提交后无条件删除分支 `latest` 快照指针，且缺少原生 `git commit` 后的残留未提交文件提醒。

同时，对照 GitHub 同类开源项目（**Entire CLI**、**GitButler** `oplog`、**Aider** `--dirty-commits`、**ProvenRail / Cline Shadow Git**、**git-ai**、**cc-safety-net**）的成熟实践，行业共识非常明确：**本地可逆操作（改文件、改配置、本地提交）应完全零弹窗零拦截，依靠“改前+改后自动树快照”兜底；提交规范应通过 `prepare-commit-msg` 自动洗净与自动补全实现，而非打回报错；护栏只针对“抹除未提交工作区的毁灭命令”和“远端共享历史推送/强推”。**

---

## 2. 目标、非目标与反目标

### 目标（Goals）

- **本地开发与提交全程 0 弹窗、0 误保护**：彻底下线 `agent_push_gate.py` 的 `osascript` 系统弹窗、人工签票依赖（`approve_push.py` / `push-approved.json`）及 18 类本地配置文件写封锁。
- **双锚点自动快照（`pre-turn` + `post-turn`）与防连坐容错**：在每轮 Agent 动手前自动为已有脏工作区建立 `pre-turn` 基线 `ref` 快照，在回合结束建立 `post-turn` 快照；修复通用密钥正则误报，且本地 `ref` 快照遇到疑似敏感文件时仅剔除该文件并警告，绝不连坐放弃其余正常代码文件的快照。
- **任意状态下的一键直觉回滚**：无论工作区刚打完快照，还是 Agent 改到一半留下未快照的损坏文件，`baton rollback`（以及新增 `baton rollback --pre-turn`）均自动保存 `undo` 备份并一步退回动手前的安全基线，无需手工先打快照或盲加 `--force` 跳过基线。
- **无感规范化提交（GitHub 一眼可读）**：新增 `prepare-commit-msg` 自动剥离 AI `Co-Authored-By:` 等元信息、自动补齐缺失的 Conventional Commit 标题前缀，并为单行或缺少文件明细的提交自动从暂存区 diff 生成「变更动机 + 按状态标记的文件清单与增删行数统计」；日常 `feat`/`perf`/`revert` 等全部提交类型统一默认采用紧凑规范格式，五段式仅在显式 `[RELEASE]` / `--release` / `--tier full` 发版提交时启用。
- **防漏提交双通道巡检**：`baton commit` 与新增 `hooks/post-commit` 在提交完成后自动扫描工作区残留的修改文件与新建未跟踪文件（`??`），立即向 Agent 输出遗漏文件清单提醒，并为剩余脏文件在新 `HEAD` 上自动续接 `ref` 快照。
- **轻量远端传输层保护**：保留 Git `hooks/pre-push` 拦截未经 `USER_APPROVED=1` 授权的远端推送与非草稿分支 WIP 推送，并对 `main`/`master` 的强推回退与删分支额外要求显式 `ALLOW_FORCE_PUSH=1`。

### 非目标（Non-Goals）

- 不修改或重写仓库任何既有 Git 历史记录。
- 不改变默认“迭代快照用 `ref`（零历史污染）、正式节点用 `git commit` / `baton commit`”的节奏（不强制每轮对话自动生成真 Git Commit 污染主分支 `git log`）。
- 不废除 `baton sync-git --release` / `--tier full` 生成完整五段式发版说明的能力（仅将其从“所有 `feat` 日常提交强制要求”降为“显式发版模式启用”）。
- 不删除 `hooks/pre-commit` 的 `gitleaks` 暂存区真实密钥拦截。

### 反目标（Anti-Goals）

- **绝不再解析提交说明正文中的自然语言当作 Shell 脚本**。
- **绝不在本地改代码、改配置或本地 `git commit` 过程中弹出阻塞式系统对话框**。
- **绝不因为单个文件命中敏感模式而导致整轮其余干净代码文件失去本地安全快照**。

---

## 3. 约束条件

- **运行时与零依赖**：核心库 `lib/` 与 CLI `bin/` 兼容 Python 3.11+；所有 Git Hooks 与 Agent 生命周期 Hooks（`hooks/*.py`、`hooks/codex/*.py`）必须保持 **Python 3.9+ 纯标准库兼容**（启用 `from __future__ import annotations`，零第三方依赖）。
- **向后兼容现有入口路径**：用户本机 `~/.claude/settings.json` 与 `hooks/codex/_common.py` 已指向 `hooks/agent_push_gate.py`（含 `check_payload`、`check`、`--host claude|codex` 接口），重设计必须就地演进该文件并保持函数签名兼容，无需用户手工拆改外部宿主 JSON 配置即可立即消除误拦。
- **本地投影隔离**：`PROGRESS.md`、`.agent-baton/`、`.agent-baton.md` 始终排除在任何 Git 提交、快照树与未提交遗漏提醒之外。
- **文档与 CLI 静态校验**：任何新增 CLI 参数（如 `--phase`、`--pre-turn`、`--release`）必须同步通过 `python3 scripts/lint_docs_cli.py` 与 `bin/baton-eval` 自检。

---

## 4. 已考虑方案与选型

1. **方案 A（采用）：双锚点 `ref` 自动快照 + `prepare-commit-msg` 无感自动补全 + 极薄毁灭命令前置备份网 + `pre-push` 远端护栏**
   - *优势*：彻底根除误拦、误保护与无意义弹窗；Agent 无论调用原生 `git commit` 还是 `baton commit` 都能一次成功并在 GitHub 留下清晰的文件级改动记录；改前/改后以及误跑 `git reset --hard` 均有 Git 对象级快照兜底。
   - *取舍*：放弃在 Agent Shell 层防御“AI 故意篡改 `.git/config` 绕过本地钩子强推远端”的极端对抗假设（该假设属于 OS/容器级沙箱职责，在共享用户态用词法规则实现必然误伤日常工作）。
2. **方案 B：保留 `agent_push_gate.py` 1900 行词法防火墙，仅继续打补丁加白名单**
   - *放弃原因*：Shell 语法、heredoc、内联 Python 脚本与自然语言提交说明交织在一起，每修一个绕过就会引入新的误伤，且自防篡改天生阻碍用户让 Agent 维护配置与 Baton 自身。
3. **方案 C：每轮对话结束直接在当前分支自动执行真 `git commit`**
   - *放弃原因*：多轮试错会在分支留下大量碎提交，且当多 Agent 共享工作区或存在半成品改动时容易把未验证代码混入正式历史；采用零污染 `ref` 快照链承接每轮自动存档、按功能节点执行规范化 commit 更干净。

---

## 5. 详细设计

### 5.1 退役方案 X 弹窗与自保护，降维为“可逆优先”极薄安全网（`hooks/agent_push_gate.py`）

重写 `hooks/agent_push_gate.py`（规模控制在 ~220 行以内），保留 CLI 参数 `--host {claude,codex}` 及 Python API `check_payload(payload, fallback_cwd=None) -> Tuple[bool, str]`、`check(command, cwd=None) -> Tuple[bool, str]`、`extract_command(payload) -> str`、`is_push_like(command) -> bool`：

1. **完全移除的旧逻辑**：
   - 移除 `osascript` / `APPLESCRIPT_DIALOG`、`confirm_with_human`、`push-approved.json` 票据校验与缓存；
   - 移除 `PROTECTED_REL_PREFIXES`、`PROTECTED_REPO_SUFFIXES`、`PROTECTED_SCRIPT_NAMES`、`PROTECTED_SHELL_FRAGMENTS`、`is_protected_write_target`、`is_self_tamper_command`（所有 `Write` / `Edit` / MCP 文件工具调用直接返回 `(True, "")`）；
   - 移除对 `cat`/`git commit` 等非 Shell 解释器 heredoc 正文的递归命令扫描。
2. **核心职责一：写工具改前基线快照 + 本地毁灭性清理命令前置备份（零阻塞放行）**：
   - **（工程决策）写工具 `pre-turn` 自动基线**：当 `PreToolUse` 载荷的 `tool_name` 属于写文件工具（`Write`/`Edit`/`MultiEdit`/`apply_patch` 等）且目标 Git 仓库当前存在未提交脏改动时，`agent_push_gate.py` 静默触发一次幂等 Tree 去重的 `pre-turn` `ref` 快照（限时 `2s`），随后立即返回 `(True, "")`。这样 Claude Code 仅凭现有的 `PreToolUse (*) -> agent_push_gate.py --host claude` 配置即可直接获得 `pre-turn` 改前基线保护，无需改动 `~/.claude/settings.json`。
   - **本地毁灭命令前置备份**：词法识别单条或多段 Shell 命令（`;`、`&&`、`||`、换行、`sh -c`）中会直接抹除未提交工作区改动的 Git 命令：
     - `git reset --hard` / `git reset --merge`
     - `git clean`（含 `-f` / `--force` 且不含 `-n` / `--dry-run`）
     - `git checkout -- <path...>` 或 `git checkout <rev> -- <path...>` / `git checkout -f`
     - `git restore`（未仅指定 `--staged` / `-S`，即会覆盖工作区文件，或含 `--worktree` / `-W`）
   - 命中上述命令时，定位目标 Git 仓库根目录（支持 `cd <dir> && git ...` 与 `git -C <dir> ...`），在放行前**静默调用一次前置安全备份**（保存 `refs/baton/checkpoints/*` `phase=pre-destructive` 与 `refs/baton/undo/<branch>/*` 快照，同时备份将被清理的未跟踪文件到 `~/.local/state/baton-rollback-trash/`）。
   - 备份限时 `3s`，无论成功或超时（例如非 Git 目录）均**返回允许（exit 0）**，不阻断用户明确要求的重置操作，同时确保误操作后随时可通过 `baton rollback --undo --force` 100% 恢复。
3. **核心职责二：默认不拦截本地命令与推送（可选严格无弹窗拦 Push 模式）**：
   - 默认情况下（无额外配置），`agent_push_gate.py` 不在 Agent 层拦截 `git push` 或 `baton sync-git`（远端推送统一由真正发生网络传输时才触发的 Git `hooks/pre-push` 校验 `USER_APPROVED=1`，彻底杜绝本地命令误判）。
   - 若用户显式设置环境变量 `BATON_AGENT_BLOCK_PUSH=1` 或 `~/.config/baton/push-gate.json` 中 `{"block_push": true}`，则仅对真实 `git push` / `baton sync-git`（不含 `--no-push`）返回 `(False, reason)` 文字提示（不弹 `osascript` 窗），供无头无人值守沙箱按需开启。

### 5.2 双锚点自动快照、密钥误报隔离与直觉化回滚（`lib/baton_core.py` & 生命周期 Hooks）

1. **快照阶段标记（`--phase`）**：
   - `Store.checkpoint(..., phase: Optional[str] = None)` 与 `bin/baton checkpoint`、MCP `checkpoint` 新增 `--phase {manual,pre-turn,post-turn,pre-destructive}`（省略时：`auto=True` 默认为 `"post-turn"`，`auto=False` 默认为 `"manual"`）。
   - `_checkpoint_ref` 在 commit object 正文写入 `Baton-Phase: <phase>` trailer；`_read_commit_meta`、`events.jsonl` 与 `list_checkpoints` 解析并暴露 `phase` 字段。
   - 若工作区 Tree-SHA 与上一活跃快照（或无活跃链时的 `HEAD^{tree}`）完全一致：
     - 普通去重仍不重复创建快照 commit 对象；
     - **特例升级**：当请求显式为 `phase="pre-turn"` 时（无论是新建快照还是命中上一轮 `post-turn` 快照去重），同步更新分支改前锚点引用 `refs/baton/checkpoints/pre-turn/<branch>` 指向该基线 commit SHA（正式 `commit`/`amend` 消费快照链时一并清理该引用），以零额外对象开销精确锁定“本轮动手前”基线。
2. **改前基线（`pre-turn`）自动触发点**：
   - `hooks/antigravity-baton-hook.py`：在 `PreInvocation` 阶段（包括首轮 `invocation_num == 1`），若仓库工作区存在未提交改动（`dirty`），静默执行一次 `--mode ref --auto --phase pre-turn`（限时 `2.0s`），确保上一会话遗留或用户手改的未提交代码在当前 Agent 动手前已落入快照链。
   - `hooks/codex/_common.py`（`run_pre_tool_use`）、`hooks/agent_push_gate.py` 与 `hooks/session-context.sh`：`SessionStart` 检测到 dirty 工作区时，以及 `PreToolUse` 首次调用 `WRITE_TOOLS` 写文件前，若工作区 dirty 则静默执行一次 tree 去重的 `--phase pre-turn` 快照（耗时 `<50ms`，同树自动幂等跳过）。
   - **（工程决策）Hook 同源 `baton` 二进制解析优先级**：所有生命周期 Hook（`agent_push_gate.py`、`antigravity-baton-hook.py`、`session-context.sh`、`hooks/codex/_common.py`）查找 `baton` CLI 时，统一按 `BATON_BIN` > **同源仓库相对路径 `../bin/baton`（或 `../../bin/baton`）** > `~/.local/bin/baton` > `~/.agent-baton/bin/baton` 顺序解析，避免全局软链指向旧版本二进制时因不识别 `--phase` 参数导致快照静默失败。
3. **密钥扫描防误报与 `ref` 快照单文件隔离**：
   - 在 `lib/baton_core.py` 中优化 `_scan_text_for_secret` 对 `Generic API Token Assignment` 的判定：
     - `_DUMMY_SECRET_MARKERS` 扩充 `"marker"`, `"mock"`, `"fixture"`, `"redacted"`, `"secret_user"`, `"token_type"`；
     - 若提取出的赋值右值（去引号后）满足以下任一特征，直接视为代码标识符/路径而非真实密钥：
       1. 纯大写蛇形常量名 `^[A-Z][A-Z0-9_]+$`（例如 `"SECRET_USER_PROMPT_MARKER"`）；
       2. 文件系统路径（以 `/`、`./`、`../`、`~/` 开头）；
       3. 不含任何数字且不含 `+`/`/`/`=`/`-` 的纯字母下划线普通英文词组。
   - 在 `_build_worktree_snapshot_tree(..., isolate_secret_files: bool = False)` 中：
     - `_checkpoint_ref` 与 `_save_undo_snapshot` 传入 `isolate_secret_files=True`：当暂存树扫描命中疑似密钥文件（最多循环剥离全部命中路径）时，仅从**临时快照索引**中 `git reset` / `git rm --cached` 移除命中的敏感文件（记入返回列表 `excluded_secret_files` 并在 `checkpoint` 结果中附带 `excluded_secret_files` 告警字段），**其余所有干净文件的快照树照常写入 `refs/baton/checkpoints/*`**。
     - `Store.commit`、`Store.amend`、`Store.git_sync` 保持严格模式：暂存区包含真实密钥时立即报错中止提交，绝不让密钥进入正式 Git Commit。
4. **直觉化 `baton rollback`（含 `--pre-turn`）**：
   - 在 `Store.rollback(..., pre_turn: bool = False)` 与 `bin/baton rollback [--pre-turn]`、MCP `rollback` 中：
     - **活跃 `ref` 快照链存在时（或指定 `--checkpoint <ref>` 时），自动先存 `undo`、免 `--force` 回退未快照脏工作区**：当 `chain` 非空（或传入 `checkpoint=<ref>`）且工作区在最新快照之后又有未打快照的新改动（`cur_tree != chain[-1]["tree"]`）时，不再抛 `uncheckpointed changes` 错误阻拦用户（仅当 `PROGRESS.md` 被人工手改时保留保护）；而是先调用 `_save_undo_snapshot` 将当前脏工作区完整存入 `refs/baton/undo/<branch>/*`（连同未跟踪文件备份），然后：
       - 若 `cur_tree != chain[-1]["tree"]`：`steps=1` 的第 1 步目标即为 `chain[-1]`（把刚改乱的未快照脏改动恢复到最新快照，例如本轮 `pre-turn` 基线！），`steps=k` 目标索引为 `len(chain) - k`（即 `k == len(chain) + 1` 时回到 `HEAD`）；
       - 若 `cur_tree == chain[-1]["tree"]`（回合已结束并生成了 `post-turn` 快照）：保持现有语义，`steps=1` 从 `chain[-1]` 退回一步到 `chain[-2]`（或 `len(chain)==1` 时退回 `HEAD`）。
     - **`--pre-turn` 模式**：优先查找当前活跃链中最后一个 `phase == "pre-turn"` 的快照（若当前工作区已经等于该快照且链中还有更早的 `pre-turn`，则退向上一个 `pre-turn`；若活跃链为空或无 `pre-turn` 快照——说明本轮开始时工作区就是干净 `HEAD`——则先保存当前脏工作区的 `undo` 快照与未跟踪备份，再将工作区安全恢复到 `HEAD`，绝不向后回退 `HEAD~1` 历史提交）。
     - **（工程决策）`chain == []` 且未传 `--pre-turn`/`--checkpoint` 时的历史提交回退保护**：当没有任何活跃 `ref` 快照链（例如使用旧 `--mode commit` 或干净 `HEAD` 上要回退已提交历史 `HEAD~1`）且未指定 `--pre-turn` 时，保留既有 `HEAD~{steps}` 提交回退契约——若工作区有未提交脏文件且 `force=False`，继续抛出 `ValueError`（防止误将“撤销工作区改动”执行成 `git reset --hard HEAD~1` 抹掉上一条正式提交），并在报错消息中明确提示“若仅需丢弃未提交改动回到 `HEAD` 请使用 `baton rollback --pre-turn`”。

### 5.3 无感规范化提交与防漏提交巡检

1. **新增 `hooks/prepare-commit-msg` 与 `hooks/commit_msg_prepare.py`（Python 3.9+ 纯标准库）**：
   - 接收 Git 标准参数 `<commit-msg-file> [commit-source] [commit-sha]`。
   - **豁免与开关**：
     - 当 `BATON_TEST` 非空且未显式设置 `BATON_FORCE_PREPARE_MSG=1` 时直接 `exit 0`（兼容既有单元测试夹具）；当 `BATON_SKIP_PREPARE_MSG=1` 时直接 `exit 0`；
     - 当 `commit_source == "merge"` 或首行匹配 `EXEMPT_FIRST_LINE`（`Merge`、`fixup!`、`squash!`、`wip:`、`checkpoint:`、`chore(baton):`）时，**仅执行 AI 元信息清洗**，不改写标题与正文结构；
     - 当 `commit_source == "commit"`（即 `git commit --amend` / `-c` / `-C` 已有历史提交消息）且正文中已含有 Baton 生成的 `改动明细（` / `改动范围（` / `改动文件（` 区块时，若暂存区文件集发生变化则刷新该文件统计区块，否则保持幂等不重复追加。
   - **三步自动整形**：
     1. **清洗 AI 元信息**：剥离注释切线 `# ------------------------ >8 ------------------------` 之前正文中的 `Agent Tool: ...`、`Session ID: ...` 及匹配 `AGENT_COAUTHOR` 的智能体 `Co-Authored-By:` 行（人类共同作者原样保留）。
     2. **补齐 Conventional Commit 标题前缀**：若首行非空且不匹配 `^([a-zA-Z]+)(?:\([^\)]+\))?!?:\s+\S`，根据 `git diff --cached --name-status` 的文件分布与首行中英文关键词自动推导 `<type>(<scope>): <首行>`（全测试文件→`test`，全文档→`docs`，CI 配置→`ci`，配置文件→`chore`，含修复词→`fix`，含重构词→`refactor`，含性能词→`perf`，其余代码改动默认 `feat`；`<scope>` 取改动最多的顶层模块名）。
     3. **自动生成/补齐 GitHub 文件级改动明细正文**：
        - 通过 `git diff --cached --name-status -z` 与 `git diff --cached --numstat -z` 提取本次提交精确暂存的全部文件（状态：`新增`/`修改`/`删除`/`重命名`）及每个文件的 `(+新增行 / -删除行)` 与总行数统计。
        - **情况 A（单行提交或有效正文 `< 8` 字符）**：自动补全紧凑规范正文（若 `.agent-baton/events.jsonl` 存在当前活跃租约摘要且与标题不同，将其填入 `变更动机`）：
          ```text
          <type>(<scope>): <标题>

          变更动机：<活跃租约摘要 或 标题说明>

          改动明细（2 个文件，+24 / -5 行）：
          - [修改] `lib/baton_core.py` (+18 / -5)
          - [新增] `tests/test_prepare_commit_msg.py` (+6 / -0)
          ```
        - **情况 B（Agent 已手写实质多行正文，但正文中既无五段式标题，也未包含 `改动范围（` / `改动明细（` / `改动文件（` 文件清单）**：完整保留 Agent 原文，并在正文末尾（trailers 之前）追加紧凑文件摘要块 `改动文件（N 个，+X / -Y 行）：` + 逐文件列表（超过 25 个文件时展示前 25 个并附 `- ... 等其余 M 个文件`），确保 GitHub 提交历史永远直观展示改了哪些文件。

2. **调整分级规则（`hooks/commit_msg_lint.py` & `lib/baton_core.py`）**：
   - `hooks/commit_msg_lint.py`：
     - `COMPACT_TYPES` 扩展为 `{"docs", "test", "tests", "chore", "style", "ci", "build", "refactor", "fix", "feat", "perf", "revert"}`——**所有日常 Conventional Commit 类型（包括 `feat`、`perf`、`revert` 与带 `!` 的变更）默认均走 Tier 1 紧凑校验**（要求：Conventional 标题 + `>= 8` 字符实质正文 + 无 `U+FFFD` + 无 AI 署名 + 无 `未提供...` 占位符）。
     - `classify_tier` 仅在以下两种显式发版信号下返回 `"full"`（Tier 2 五段式校验）：
       1. 首行包含 `[RELEASE]`（大小写不敏感）；
       2. 正文显式包含 `## [1-5]. ` 五段式段落标题（保证显式撰写的五段式发版提交依然受到完整的缺段、三元组与第 3 段纯净度校验）；
       3. 首行完全不符合豁免前缀与 Conventional Commit 格式（如直接向 `commit-msg` 喂入裸 `"bad commit"`），继续拒绝并提示紧凑/五段式规范。
   - `lib/baton_core.py` & `bin/baton`：
     - `FULL_COMMIT_TYPES` 不再强制把日常 `feat`/`perf`/`revert` 推入 Tier 2：`_resolve_commit_tier` 在 `requested_tier="auto"` 时，仅当首行含 `[RELEASE]` 或 `has_full_args=True`（调用方显式传了 `--release-note` / `--root-cause` / `--problem`+`--cause`+`--solution`）时自动选 `"full"`，否则一律默认选 `"compact"`！
     - `bin/baton` 为 `commit`、`amend`、`sync-git` 新增语义化开关 `--release`（等价于强制 `--tier full`）；**（工程决策）Python 层 `Store.git_sync(..., tier: str = "auto")` 与 CLI `bin/baton sync-git` 统一将默认 `tier` 改为 `"auto"`**（确保 `Store.finish(..., push=True)` 与日常 `sync-git` 不会在未传发版参数时生成含 `未提供...` 占位符的五段式模板而被 `commit-msg` 拒绝；当传入 `--release`、`--tier full`、`--release-note`、`--root-cause`、`--problem`、`--risk`、`--compat` 或标题含 `[RELEASE]` 时仍自动升为完整五段式；专门测试五段式空模板占位符渲染的单测 `tests/test_commit_body.py` 显式传 `tier="full"`）。

3. **防漏提交巡检与剩余脏文件快照续接（`lib/baton_core.py` & `hooks/post-commit`）**：
   - `Store.commit` 与 `Store.amend`：
     - 提交成功后立即调用 `self._uncommitted_dirty_paths(project, git_env)` 检查工作区残留未提交文件（包含修改未暂存与 `??` 新建未跟踪文件，排除 Baton 投影和已 `.gitignore` 文件）：
     - 若 `remaining_dirty` 为空：调用 `_consume_active_checkpoints_after_commit` 清理 `latest` 快照指针；
     - 若 `remaining_dirty` 非空：**先清理旧 `HEAD` 的 `latest` 指针，再立即基于新 `HEAD` 自动调用一次 `self._checkpoint_ref(..., summary="post-commit remaining dirty files", auto=True, phase="post-turn")`**，并在返回值中填入 `"remaining_dirty_files": remaining_dirty` 与 `"remaining_checkpoint_ref": ...`；`bin/baton` CLI 打印醒目提示：
       `⚠️ [防漏提交提醒] 本次提交后工作区仍有 N 个未提交文件（已自动存入快照保护）：...`
   - 新增 `hooks/post-commit`（POSIX `sh` + Python 3.9+ 内联或辅助检查）：
     - `BATON_TEST` 非空时跳过；
     - 执行 `git status --porcelain=v1 -uall`，过滤掉 `PROGRESS.md`、`.agent-baton/`、`.agent-baton.md`；
     - 若仍存在未提交条目（特别是 `??` 新建文件），向 `stderr` 打印简洁非阻塞提醒（列出最多 10 个文件路径与状态，始终 `exit 0`），让使用原生 `git commit` 的 Agent 当场察觉漏提交文件。

### 5.4 轻量远端推送保护与安装器同步（`hooks/pre-push`、`lib/baton_core.py`、`bin/baton`）

1. **`hooks/pre-push` 主干强推保护加固**：
   - 保留 `USER_APPROVED=1` 授权校验与非 `wip/*`/`draft/*` 分支的未整理 `wip:`/`checkpoint:` 拦截；
   - 新增主干不可逆保护：当目标远端引用为 `refs/heads/main` 或 `refs/heads/master`，且操作为**删除远端分支**（`local_sha` 全 0）或**非快进强推回退**（`NEEDS_APPROVAL="force-rewind"`）时，除 `USER_APPROVED=1` 外还必须显式携带 `ALLOW_FORCE_PUSH=1`，否则拒绝并给出明确风险提示。
2. **钩子清单与诊断工具同步**：
   - 标准 Git 钩子集合统一更新为：
     `("pre-push", "prepare-commit-msg", "commit_msg_prepare.py", "commit-msg", "commit_msg_lint.py", "post-commit", "pre-commit")`
   - 同步更新 `Store._sync_project_hooks_and_gitignore`、`Store._canonical_git_hooks`、`Store.security_report`、`bin/baton install-hooks --git`、`Store.install_user`。
3. **文档与生命周期提示词同步**：
   - 更新 `hooks/antigravity-baton-hook.py`、`hooks/session-context.sh`、`PROTOCOL.md`、`README.md` 中的提交与门禁说明，去除已退役的“日常 `feat` 强制五段式”和“方案 X `osascript` 弹窗签票”描述，确保 `python3 scripts/lint_docs_cli.py` 零告警通过。

---

## 6. 留给实现者的工程细节

- `commit_msg_prepare.py` 中每个文件的增删行数展示格式（例如 `(+12 / -3)`，二进制文件显示 `(binary)`）与模块分组排序细节；
- `agent_push_gate.py` 前置毁灭命令识别的具体子命令参数遍历辅助函数拆分；
- 测试用例组织结构（在更新 `tests/test_agent_push_gate.py`、`tests/test_commit_msg_lint.py`、`tests/test_commit_redesign.py`、`tests/test_installer.py`、`tests/test_lifecycle_hooks.py` 的同时，新增覆盖 `prepare-commit-msg`、`post-commit` 防漏检、`pre-turn` 双锚点回滚及密钥单文件隔离的专项测试）。

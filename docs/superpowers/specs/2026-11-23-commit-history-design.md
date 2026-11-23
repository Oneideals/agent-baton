# 保留提交历史的 BATON 发版机制

日期：2026-11-23

## 问题

当前 `baton sync-git` 默认把上游之后的所有 WIP 快照压缩为一个五段式发版提交。当天多次本地提交在推送 GitHub 后只剩一个提交，无法按其中某一轮修改单独回滚。

线上 GitHub 仓库核查还发现两类问题：

- `PROGRESS.md`、`.agent-baton/` 等进度投影已经作为 `chore(baton-sync)`、`chore(baton)` 提交推到 GitHub；这些内容与代码改动无关，不应入库。
- BATON 生成的提交正文普遍包含 `Agent Tool: ...`，部分历史提交还包含 `Co-Authored-By: <智能体>`。协作者应只有 GitHub 账户本人，不应出现智能体署名或智能体工具元信息。

## 目标

- 推送后保留当天多次提交的边界，每一轮都能按提交 SHA 回滚。
- 保持“一次显式发版”和“推送前人工验收”的安全门禁。
- 不要求每个 WIP 提交都写完整五段式正文。
- 进度投影保留为本地工作产物，不进入任何 Git 提交，更不推送到 GitHub。
- BATON 生成的提交正文不写入智能体工具名、会话 ID 或智能体共同作者署名；Git 作者保持已配置的 GitHub 账户本人。

## 非目标

- 不改变 Git 本身的提交模型，也不替代 `git revert`、`git reset` 或 `git cherry-pick`。
- 不自动重写或美化历史。
- 不取消 `USER_APPROVED=1` 推送门禁。
- 不在本设计中批量改写既有 GitHub 历史；线上仓库的清理另开一次性迁移方案。

## 已考虑方案

### 方案 A：继续默认 squash

历史最干净，但直接丢失中间提交边界，无法满足按单次提交回滚的诉求。不采用。

### 方案 B：默认保留所有本地提交，squash 改为显式

`checkpoint` 生成的本地提交原样推送；最终发版提交仍可携带 `--root-cause`、`--release-note`、`--file-note` 等元数据。用户可用 `git revert <sha>` 或 `baton rollback --commit <sha>` 精准回退某一轮。命令基本不变，历史更真实。采用。

### 方案 C：发版前交互式 rebase 整理

可以把多个 WIP 合并为少量语义提交，但要引入新的交互步骤和状态管理，复杂度高于方案 B。不采用。

## 设计

1. `baton sync-git <root>` 默认不压缩未推送提交。
2. `baton sync-git --squash` 显式压缩；`--no-squash` 保留为兼容别名并继续表达“不压缩”。
3. `baton finish --push` 的兼容路径沿用同一默认值。
4. `commit-msg` 继续豁免 `wip`、`checkpoint`、`chore(baton)` 等临时提交，正式提交仍执行五段式检查。
5. `pre-push` 的 `USER_APPROVED=1` 门禁不变。
6. 发版前输出待推送提交列表，包含短 SHA、提交标题和相对时间，方便用户验收后选择回滚目标。
7. 文档与回归测试同步更新：默认行为改为保留历史，显式 squash 仍可用。
8. `BATON_META_PATHS` 中的路径（至少 `PROGRESS.md`、`.agent-baton/`、`.agent-baton.md`）必须在所有提交路径中排除：
   - `write_project_view` 继续写本地文件，但不得把它们加入暂存区；
   - `checkpoint`、`git_sync`、`finish --push` 在 `git add` 后显式 unstage 这些路径；
   - `sync-git --all` 改成只检查/记录本地投影状态，不再创建投影提交，也不再推送投影；
   - 若某个投影文件已经被误跟踪，需从索引移除并加入 `.gitignore`，工作区文件保留。
9. 提交正文生成器不得输出 `Agent Tool:`、`Session ID:`、`Co-Authored-By: <智能体>` 或任何 BATON/智能体署名；工具名只保留在 BATON 的私有事件流里，用于审计和记忆，不进入 Git 提交正文。
10. `commit-msg` 钩子应拒绝新提交正文中出现智能体署名或 `Agent Tool:` 行，避免其他调用路径绕过 BATON 后又把智能体信息带入 GitHub。

## 回滚语义

- 回滚已推送的单次提交，优先使用 `git revert <sha>`，可保留其他提交。
- 回滚尚未推送的本地快照，使用 `baton rollback --commit <sha>` 或 `baton rollback <steps>`。
- 已推送提交的 `baton rollback --commit` 不等同于服务端删除提交；文档需明确区分本地回退与公开历史回滚。

## 待实现

- 修改 `lib/baton_core.py` 中 `git_sync` 的默认压缩行为。
- 修改 `bin/baton` 参数：新增 `--squash`，保留 `--no-squash` 兼容别名。
- 更新 `README.md`、`PROTOCOL.md` 的行为说明。
- 更新相关测试，确保默认推送保留多个提交、显式 `--squash` 仍能压缩为一个提交。
- 更新投影范围测试，确保 `checkpoint`、`git_sync`、`sync-git --all` 都不会提交 `PROGRESS.md` 或 `.agent-baton/`。
- 更新提交正文和钩子测试，确保生成与校验路径都拒绝智能体署名。
- 在仓库根目录 `.gitignore` 中加入 BATON 投影路径，避免新项目再次误跟踪。

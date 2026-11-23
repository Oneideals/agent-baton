# 保留提交历史的 BATON 发版机制

日期：2026-11-23

## 问题

当前 `baton sync-git` 默认把上游之后的所有 WIP 快照压缩为一个五段式发版提交。当天多次本地提交在推送 GitHub 后只剩一个提交，无法按其中某一轮修改单独回滚。

## 目标

- 推送后保留当天多次提交的边界，每一轮都能按提交 SHA 回滚。
- 保持“一次显式发版”和“推送前人工验收”的安全门禁。
- 不要求每个 WIP 提交都写完整五段式正文。

## 非目标

- 不改变 Git 本身的提交模型，也不替代 `git revert`、`git reset` 或 `git cherry-pick`。
- 不自动重写或美化历史。
- 不取消 `USER_APPROVED=1` 推送门禁。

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

## 回滚语义

- 回滚已推送的单次提交，优先使用 `git revert <sha>`，可保留其他提交。
- 回滚尚未推送的本地快照，使用 `baton rollback --commit <sha>` 或 `baton rollback <steps>`。
- 已推送提交的 `baton rollback --commit` 不等同于服务端删除提交；文档需明确区分本地回退与公开历史回滚。

## 待实现

- 修改 `lib/baton_core.py` 中 `git_sync` 的默认压缩行为。
- 修改 `bin/baton` 参数：新增 `--squash`，保留 `--no-squash` 兼容别名。
- 更新 `README.md`、`PROTOCOL.md` 的行为说明。
- 更新相关测试，确保默认推送保留多个提交、显式 `--squash` 仍能压缩为一个提交。

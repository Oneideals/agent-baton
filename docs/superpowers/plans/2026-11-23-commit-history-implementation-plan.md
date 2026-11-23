# Clean GitHub History Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make BATON preserve per-turn commits for selective rollback, keep progress projections out of GitHub, and keep agent metadata out of commit bodies and co-authorship.

**Architecture:** Preserve local commit boundaries by default and make squashing explicit. Treat `PROGRESS.md` and `.agent-baton*` as local-only artifacts at every staging boundary. Generate commit messages from code facts only, while retaining tool/session metadata in BATON's private event stream. Enforce the new body rules in both the generator and the Git `commit-msg` hook.

**Tech Stack:** Python 3 CLI (`bin/baton`, `lib/baton_core.py`), POSIX shell Git hooks, `unittest` via `pytest`, git plumbing for temporary indexes and staging changes.

**Spec:** `docs/superpowers/specs/2026-11-23-commit-history-design.md`

## Global Constraints

- Do not rewrite or clean existing GitHub history in this implementation; that is a separate migration task.
- Preserve `USER_APPROVED=1` / `ALLOW_PUSH=1` as the only pre-push approval gates besides `BATON_TEST`.
- Keep `wip(...)`, `checkpoint(...)`, `fixup!`, `squash!`, `Merge`, and `chore(baton)` subjects exempt from the five-section body check.
- Projections are local-only: `PROGRESS.md`, `.agent-baton/`, and `.agent-baton.md` must never be staged or committed by BATON.
- Commit bodies must not contain `Agent Tool:`, `Session ID:`, or an agent `Co-Authored-By:` trailer.
- Keep all text free of `U+FFFD`, secrets, tokens, cookies, full command output, and hidden reasoning.
- Do not change the public command name `sync-git`; add flags without breaking `--no-squash`.

## Review Focus

- `sync-git` with several WIP commits and no flags must leave every commit in remote history; pinned in Task 1.
- `sync-git --squash` with only WIP/projection commits must still produce one release commit; pinned in Task 1.
- A mixture of WIP and real commits must never be soft-reset or squashed; pinned in Task 1.
- A tracked `PROGRESS.md` or `.agent-baton` path must be unstaged before checkpoint and release commits; pinned in Task 2.
- `sync-git --all` with a dirty source tree and dirty user index must create no commit, push nothing, and leave both untouched; pinned in Task 2.
- Generated commit bodies and the `commit-msg` hook must reject agent tool lines and agent co-author trailers; pinned in Task 3.
- Real human co-authors must remain valid while agent co-authors are rejected; pinned in Task 3.
- Documentation must say that `--squash` is explicit and published WIP commits are rolled back with `git revert`; pinned in Task 4.

---

### Task 1: Preserve commit history by default

**Files:**
- Modify: `lib/baton_core.py:1884-1995` (`git_sync`)
- Modify: `lib/baton_core.py:867-905` (`finish`)
- Modify: `bin/baton:226-263` (CLI arguments)
- Modify: `bin/baton:488-545` (`finish` / `sync-git` dispatch)
- Test: `tests/test_core.py`
- Test: `tests/test_review_fixes.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `Store.git_sync(...)` and `Store.finish(...)` existing signatures.
- Produces: `git_sync(..., squash: bool = False)` and `finish(..., squash: bool = False)`; `--squash` sets `squash=True`; `--no-squash` sets `squash=False`; existing `no_squash` keyword remains accepted and maps to `not squash`.

- [ ] **Step 1: Write failing default-preservation test**

Add `test_git_sync_preserves_unpushed_wip_commits_by_default` to `tests/test_core.py`. Create a bare remote, push an initial commit, create two files, call `self.store.checkpoint(...)` for each, then call `self.store.git_sync(..., summary="feat: ship [DONE]", push=True)` without squash flags. Assert two commits exist in `origin/main..HEAD`, both WIP subjects are present, and the release subject is absent.

- [ ] **Step 2: Run the failing test**

Run: `pytest tests/test_core.py::StoreTests::test_git_sync_preserves_unpushed_wip_commits_by_default -v`  
Expected: FAIL because current code soft-resets and squashes by default.

- [ ] **Step 3: Change the API default**

In `lib/baton_core.py`, add `squash: bool = False` to `git_sync` and `finish`. Keep `no_squash` as a deprecated compatibility parameter; effective squash is `squash and not no_squash`. Replace the condition `if push and not no_squash:` with `if push and effective_squash:`. Propagate the new argument from `finish` to `git_sync`.

- [ ] **Step 4: Add CLI flags**

In `bin/baton`, add `--squash` to both `finish` and `sync-git`; keep `--no-squash`. Use mutually exclusive grouping if the parser style supports it; otherwise validate conflicting flags before dispatch and fail with a clear message. Pass `squash=args.squash` and `no_squash=args.no_squash` to the store methods.

- [ ] **Step 5: Run focused tests**

Run:

```bash
pytest tests/test_core.py::StoreTests::test_git_sync_preserves_unpushed_wip_commits_by_default -v
pytest tests/test_core.py::StoreTests::test_git_sync_squashes_unpushed_wip_checkpoints_on_push -v
pytest tests/test_core.py::StoreTests::test_no_squash_preserves_commit_history -v
pytest tests/test_review_fixes.py -v
pytest tests/test_cli.py -v
```

Expected: all PASS. Update old tests to pass `squash=True` where they assert squashing.

- [ ] **Step 6: Commit task 1**

```bash
baton checkpoint --project . --tool codex --summary '默认保留提交历史并新增 --squash'
baton finish --project . --tool codex --session <session> --summary '历史保留默认值与 CLI 参数完成'
```

### Task 2: Keep progress projections out of Git history

**Files:**
- Modify: `lib/baton_core.py:34-40` (`BATON_META_PATHS`, `_is_baton_meta`)
- Modify: `lib/baton_core.py:907-1000` (`checkpoint`)
- Modify: `lib/baton_core.py:1884-2120` (`git_sync` / `_git_sync_staged`)
- Modify: `lib/baton_core.py:2214-2240` (`sync_all_projects_git`)
- Modify: `bin/baton:257-265` (`sync-git --all` help text)
- Modify: `.gitignore`
- Test: `tests/test_sync_scope.py`
- Test: `tests/test_core.py`

**Interfaces:**
- Consumes: `BATON_META_PATHS` and `write_project_view(project)`.
- Produces: reusable helper `Store._unstage_baton_meta(project, git_env, timeout=15) -> None`; projection-only sync returns no commit and no push.

- [ ] **Step 1: Write failing checkpoint projection test**

Add `test_checkpoint_never_commits_projection_files` to `tests/test_core.py`. Track `PROGRESS.md` in the fixture, modify both a source file and `PROGRESS.md`, call `checkpoint`, and assert `PROGRESS.md` is absent from `git show --name-only HEAD` while the source file is present and `PROGRESS.md` remains modified in the worktree.

- [ ] **Step 2: Write failing explicit sync projection test**

Add `test_git_sync_never_commits_projection_files` to `tests/test_sync_scope.py`. Track `PROGRESS.md` and `.agent-baton/current.md`, modify them plus `feature.py`, call `git_sync(push=False)`, and assert the commit contains only `feature.py`.

- [ ] **Step 3: Write failing no-op projection sync test**

Update `tests/test_sync_scope.py` so every `scope="projection"` test asserts `committed is False`, `pushed is False`, HEAD unchanged, the user index unchanged, and no `chore(baton)` commit is created.

- [ ] **Step 4: Run failing tests**

Run: `pytest tests/test_sync_scope.py tests/test_core.py -v`  
Expected: the three new/updated tests FAIL under current behavior.

- [ ] **Step 5: Implement staging exclusion**

Add `Store._unstage_baton_meta(...)`. It runs `git reset HEAD -- <paths>` only for projection paths that are currently tracked or staged, using pathspecs from `BATON_META_PATHS`. Call it after every `git add` in `checkpoint` and `git_sync`, including the temporary-index projection branch. Preserve the user's original staged source files.

- [ ] **Step 6: Make projection sync local-only**

Change `sync_all_projects_git` to refresh local views only and return structured results with `committed=False`, `pushed=False`, and `reason="projections are local-only"`. Remove commit and push steps from the projection branch of `git_sync`, or make `scope="projection"` return immediately after refreshing views. Keep existing call signatures for compatibility.

- [ ] **Step 7: Add ignore rules**

Add `PROGRESS.md`, `.agent-baton/`, and `.agent-baton.md` to `.gitignore`. For already tracked files in this repository, leave a note in the design doc that removal from the index is part of a separate migration; do not perform that migration in this task.

- [ ] **Step 8: Run focused tests**

Run:

```bash
pytest tests/test_sync_scope.py -v
pytest tests/test_core.py -v
pytest tests/test_review_fixes.py -v
```

Expected: all PASS.

- [ ] **Step 9: Commit task 2**

```bash
baton checkpoint --project . --tool codex --summary '投影文件不再进入 Git 历史'
baton finish --project . --tool codex --session <session> --summary '投影本地化与暂存排除完成'
```

### Task 3: Remove agent metadata from commit bodies and hooks

**Files:**
- Modify: `lib/baton_core.py:967-980` (`checkpoint` body)
- Modify: `lib/baton_core.py:2070-2098` (`git_sync` body)
- Modify: `hooks/commit-msg`
- Modify: `tests/test_commit_body.py`
- Modify: `tests/test_optimizations.py`

**Interfaces:**
- Consumes: `tool`, `session_id`, `root_causes`, `release_notes`, `file_notes`.
- Produces: commit bodies with no tool/session lines; `commit-msg` rejects new agent metadata using a dedicated section.

- [ ] **Step 1: Write failing body-generation tests**

Add to `tests/test_commit_body.py`:

```python
def test_checkpoint_body_has_no_agent_or_session_metadata(self):
    # checkpoint(tool="codex", session_id="s1", summary="snap")
    # assert "Agent Tool:" not in body and "Session ID:" not in body
    pass

def test_release_body_has_no_agent_or_session_metadata(self):
    # sync(tool="codex"); assert "Agent Tool:" not in body
    pass
```

Also assert existing root-cause/release-note/file-note sections still render.

- [ ] **Step 2: Write failing hook tests**

Add to `tests/test_optimizations.py`:

```python
def test_commit_msg_rejects_agent_tool_and_agent_coauthor(self):
    # "feat: x\n\nAgent Tool: codex\n" fails
    # "feat: x\n\nCo-Authored-By: Tencent Hunyuan Hy <noreply@anthropic.com>\n" fails
    pass

def test_commit_msg_allows_human_coauthor(self):
    # "feat: x\n\nCo-Authored-By: Jane Doe <jane@example.com>\n" passes all other gates
    pass
```

Use a message with all required five sections for the human co-author case.

- [ ] **Step 3: Run failing tests**

Run: `pytest tests/test_commit_body.py tests/test_optimizations.py -v`  
Expected: new tests FAIL.

- [ ] **Step 4: Remove metadata from generated bodies**

Delete `Agent Tool: {tool}` and `Session ID: {session_id}` from checkpoint/release body line construction in `lib/baton_core.py`. Do not remove tool/session from BATON event payloads.

- [ ] **Step 5: Enforce hook policy**

In `hooks/commit-msg`, add rejections for:

```text
^Agent Tool:
^Session ID:
^Co-Authored-By: .*(claude|codex|antigravity|agy|alma|workbuddy|qoder|zcode|hunyuan|deepseek|copilot|gemini|cursor|智能体)
```

Case-insensitive. Keep human co-authors valid. Keep the `BATON_TEST` bypass.

- [ ] **Step 6: Run focused tests**

Run:

```bash
pytest tests/test_commit_body.py -v
pytest tests/test_optimizations.py -v
```

Expected: all PASS.

- [ ] **Step 7: Commit task 3**

```bash
baton checkpoint --project . --tool codex --summary '提交正文移除智能体署名'
baton finish --project . --tool codex --session <session> --summary '正文生成与 commit-msg 门禁完成'
```

### Task 4: Update documentation and full verification

**Files:**
- Modify: `README.md`
- Modify: `PROTOCOL.md`
- Modify: `docs/superpowers/specs/2026-11-23-commit-history-design.md` (implementation status note only)
- Test: full suite

**Interfaces:**
- Consumes: CLI flags and behaviors from Tasks 1–3.
- Produces: documentation that matches actual behavior.

- [ ] **Step 1: Update README**

In the command reference, document `sync-git --squash` and `--no-squash`. In behavior notes, state that projections stay local, commit bodies carry no agent metadata, and already-pushed WIP commits should be reverted with `git revert`.

- [ ] **Step 2: Update PROTOCOL**

Replace the default-squash paragraph with default-preserve. Replace the five-section input description so `--root-cause`, `--release-note`, and `--file-note` are presentation inputs only, not places to write agent identity. Add a rule that `PROGRESS.md` and `.agent-baton*` are never committed.

- [ ] **Step 3: Run full verification**

Run:

```bash
pytest -q
python3 -m compileall -q bin/baton lib/baton_core.py hooks/antigravity-baton-hook.py
git status --short
```

Expected: pytest exits 0 with no failures; compileall exits 0; `git status` shows only expected documentation and code changes.

- [ ] **Step 4: Manual CLI smoke checks**

Run:

```bash
baton sync-git --help
baton finish --help
baton checkpoints .
```

Expected: `--squash` and `--no-squash` appear; help text says `--all` does not publish projections; `checkpoints` shows local unpushed commits only.

- [ ] **Step 5: Commit task 4**

```bash
baton checkpoint --project . --tool codex --summary '同步文档并完成全量验证'
baton finish --project . --tool codex --session <session> --summary '文档与验证完成'
```

## Self-Review Notes

- Every spec requirement maps to a task: history preservation (Task 1), projection exclusion (Task 2), agent metadata removal (Task 3), documentation (Task 4).
- The deprecated `no_squash` keyword is kept so existing tests and callers do not break.
- Existing GitHub history is deliberately not rewritten; the design doc records this boundary.
- Human co-authors are preserved; only agent co-authors are rejected.

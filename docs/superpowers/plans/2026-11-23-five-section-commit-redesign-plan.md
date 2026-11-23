# Five-Section Commit Redesign Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace BATON's formal release commit body with a five-section body that is readable, publishable, consistently enforced, and explicit about verification and rollback.

**Architecture:** Keep WIP/checkpoint history behavior unchanged. Add one shared five-section definition used by the body generator and commit-msg hook, update CLI presentation inputs, and align docs/tests. The fifth section, risk/rollback/todo, counts as the fifth body section; the commit subject is not counted.

**Tech Stack:** Python 3, POSIX shell, unittest via pytest, Git hooks.

**Spec:** `docs/superpowers/specs/2026-11-23-five-section-commit-redesign-design.md`

## Global Constraints

- WIP / checkpoint / chore(baton) / Merge / fixup! / squash! commits remain exempt from the five-section check.
- The five sections are body sections, not “subject + four body sections”.
- Section 3 must be user-facing only and directly publishable to a website changelog.
- Section 4 must contain internal implementation details and verification evidence.
- Section 5 must exist even when there are no open issues; write `待办：无待办。`.
- Commit bodies must not contain `Agent Tool:`, `Session ID:`, or an agent `Co-Authored-By:` trailer.
- Human `Co-Authored-By:` remains allowed.
- `PROGRESS.md`, `.agent-baton/`, and `.agent-baton.md` remain local-only projections.
- Default history preservation and `USER_APPROVED=1` push gate remain unchanged.
- Do not rewrite existing Git history.
- Installed global hook must match repository `hooks/commit-msg`.

## Review Focus

- Missing any one of the five body sections on a formal commit: hook must reject.
- Missing any root-cause triplet marker: hook must reject.
- Section 3 containing internal paths, test names, or implementation terms: generator must keep such content in section 4 only.
- Empty `--root-cause` or `--release-note`: generator must emit an explicit placeholder and keep all five headings.
- WIP subject with no five sections: hook must allow.
- Agent identity metadata or agent co-author: hook must reject; human co-author must pass.

## File Structure

- Modify: `hooks/commit-msg` — enforce new five headings and root-cause triplet.
- Modify: `lib/baton_core.py` — generate new five-section body and expose formatting helpers.
- Modify: `bin/baton` — add presentation-only CLI parameters and update help text.
- Modify: `PROTOCOL.md` — document new five sections and enforcement rules.
- Modify: `hooks/session-context.sh` — update release command guidance.
- Modify: `hooks/antigravity-baton-hook.py` — update release command guidance.
- Test: `tests/test_commit_body.py` — generator, ordering, placeholder, and CLI validation tests.
- Test: `tests/test_optimizations.py` — hook enforcement, WIP exemptions, identity gates.
- Create/modify: `docs/superpowers/specs/2026-11-23-five-section-commit-redesign-design.md` — approved design.
- Create/modify: `docs/superpowers/plans/2026-11-23-five-section-commit-redesign-plan.md` — this plan.

### Task 1: Add failing tests for the new commit body

**Files:**
- Modify: `tests/test_commit_body.py`

**Interfaces:**
- Consumes: `Store.git_sync(..., root_causes, release_notes, file_notes, verifications, risks, rollback)`.
- Produces: regression tests for the new five-section body format.

- [ ] **Step 1: Write tests for exact five-section headings and order**

Add tests asserting the generated body contains, in order:

```text
## 1. 变更摘要
## 2. 根因与决策
## 3. 官网/用户端发布日志
## 4. 实现与验证
## 5. 风险、回滚与待办
```

Also assert root-cause output includes:

```text
🔴 问题现象
🔍 根本原因
💡 解决方案
```

- [ ] **Step 2: Write tests for placeholders**

Assert that calling `git_sync` without `--root-cause` or `--release-note` still emits all five headings and explicit placeholders such as `未提供根因信息` and `未提供用户向发布日志`.

- [ ] **Step 3: Write tests for section 3 purity and section 4 detail**

Assert section 3 contains release-note text and does not contain internal terms from section 4, including `hooks/commit-msg`, `tests/`, `lib/baton_core.py`, and `pytest`. Assert section 4 contains changed file details and `--file-note` text.

- [ ] **Step 4: Write tests for section 5 fallback**

Assert that no open BATON issues produces `待办：无待办。` inside section 5, and that explicit `--risk`, `--rollback`, and `--verification` values land in sections 4 and 5.

- [ ] **Step 5: Run the new tests to verify RED**

Run:

```bash
pytest tests/test_commit_body.py -q
```

Expected: FAIL because the generator still emits the old headings and the new parameters do not exist.

### Task 2: Implement the new body generator

**Files:**
- Modify: `lib/baton_core.py`
- Test: `tests/test_commit_body.py`

**Interfaces:**
- Consumes: existing `root_causes`, `release_notes`, `file_notes`; new `verifications`, `risks`, `rollback`.
- Produces: `commit_msg` with the new five sections.

- [ ] **Step 1: Extend `git_sync` and `finish` signatures**

Add keyword parameters:

```python
verifications: Optional[List[str]] = None
risks: Optional[List[str]] = None
rollback: Optional[str] = None
```

Pass them through `finish` to `git_sync` unchanged.

- [ ] **Step 2: Add body section helpers**

Add static helpers near the existing `_format_root_causes` and `_format_release_notes`:

```python
def _format_change_summary(summary: Optional[str], change_info: Dict[str, Any]) -> List[str]: ...
def _format_release_notes(notes: Optional[List[str]]) -> List[str]: ...
def _format_implementation_and_verification(change_info: Dict[str, Any], file_notes: Optional[Dict[str, str]], verifications: Optional[List[str]]) -> List[str]: ...
def _format_risk_rollback_todos(open_issues: List[Dict[str, Any]], risks: Optional[List[str]], rollback: Optional[str]) -> List[str]: ...
```

Keep `_format_root_causes` but change its heading to `## 2. 根因与决策` and add placeholder behavior when the input is empty.

- [ ] **Step 3: Replace the old body assembly**

Replace the current `body_lines` block in `_git_sync_staged` with the five helpers in exact order 1 through 5. Never omit a heading for formal non-projection commits.

- [ ] **Step 4: Run the commit body tests to verify GREEN**

Run:

```bash
pytest tests/test_commit_body.py -q
```

Expected: PASS.

### Task 3: Add CLI presentation inputs

**Files:**
- Modify: `bin/baton`
- Test: `tests/test_commit_body.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: `add_commit_body_args`.
- Produces: CLI flags `--verification`, `--risk`, `--rollback`.

- [ ] **Step 1: Write failing CLI tests**

Add tests asserting `sync-git --help` shows the three new flags and that `sync-git ... --verification 'pytest -q passed' --risk 'hook migration' --rollback 'git revert <sha>'` passes values into `Store.git_sync`.

- [ ] **Step 2: Run tests to verify RED**

Run:

```bash
pytest tests/test_commit_body.py tests/test_cli.py -q
```

Expected: FAIL because flags are not defined.

- [ ] **Step 3: Add argparse flags**

In `add_commit_body_args`, add repeatable text arguments with mojibake validation:

```python
--verification TEXT
--risk TEXT
--rollback TEXT
```

Wire them from `args.command == "sync-git"` and `finish` into `Store.git_sync` / `Store.finish`.

- [ ] **Step 4: Update help strings**

Change existing help strings to reference new five-section numbers:

```text
--root-cause  五段式第 2 段：根因与决策
--release-note 五段式第 3 段：官网/用户端发布日志
--file-note   五段式第 4 段：实现与验证中的逐文件说明
```

- [ ] **Step 5: Run tests to verify GREEN**

Run:

```bash
pytest tests/test_commit_body.py tests/test_cli.py -q
```

Expected: PASS.

### Task 4: Enforce the new five sections in commit-msg

**Files:**
- Modify: `hooks/commit-msg`
- Test: `tests/test_optimizations.py`

**Interfaces:**
- Consumes: commit message file path.
- Produces: reject/accept exit code with section-specific error messages.

- [ ] **Step 1: Write failing hook tests**

Add tests for a valid new five-section message and for messages missing each of the five headings. Add tests that root-cause triplet markers are required.

- [ ] **Step 2: Run tests to verify RED**

Run:

```bash
pytest tests/test_optimizations.py -q
```

Expected: FAIL because the hook still checks old headings.

- [ ] **Step 3: Replace old section checks**

Replace the current checks with exact checks for:

```text
## 1. 变更摘要
## 2. 根因与决策
## 3. 官网/用户端发布日志
## 4. 实现与验证
## 5. 风险、回滚与待办
```

Also require `🔴 问题现象`, `🔍 根本原因`, and `💡 解决方案`.

- [ ] **Step 4: Keep exemptions and identity gates**

Keep WIP / checkpoint / chore(baton) / Merge / fixup! / squash! exemptions. Keep `Agent Tool:`, `Session ID:`, and agent co-author rejection. Keep human co-author allowed.

- [ ] **Step 5: Run tests to verify GREEN**

Run:

```bash
pytest tests/test_optimizations.py -q
```

Expected: PASS.

### Task 5: Update docs and agent guidance

**Files:**
- Modify: `PROTOCOL.md`
- Modify: `hooks/session-context.sh`
- Modify: `hooks/antigravity-baton-hook.py`
- Test: documentation grep checks in `tests/test_commit_body.py` or a new focused test if an adjacent pattern exists.

**Interfaces:**
- Consumes: approved design doc.
- Produces: user-visible command guidance matching the implementation.

- [ ] **Step 1: Write failing documentation tests**

Add tests that read `PROTOCOL.md` and assert it contains the five new headings and no longer describes the old “subject + four body sections” model.

- [ ] **Step 2: Run tests to verify RED**

Run:

```bash
pytest tests/test_commit_body.py -q
```

Expected: FAIL.

- [ ] **Step 3: Update PROTOCOL**

Replace the old five-section input block with the new five headings, inputs, enforcement rule, WIP exemptions, and one concise example.

- [ ] **Step 4: Update session-context and antigravity guidance**

Change release command examples to include `--root-cause`, `--release-note`, `--file-note`, and the new `--verification` / `--risk` / `--rollback` flags. State that WIP commits remain exempt.

- [ ] **Step 5: Run tests to verify GREEN**

Run:

```bash
pytest tests/test_commit_body.py -q
```

Expected: PASS.

### Task 6: Install and verify the global hook

**Files:**
- Modify: `/Users/jerrycheng/.githooks/commit-msg` (installation target)
- Test: smoke tests via shell

**Interfaces:**
- Consumes: repository `hooks/commit-msg`.
- Produces: installed global hook identical to repository hook.

- [ ] **Step 1: Run full test suite**

Run:

```bash
pytest -q
```

Expected: PASS, 142 or more tests.

- [ ] **Step 2: Back up the current global hook**

Run:

```bash
cp /Users/jerrycheng/.githooks/commit-msg \
  /Users/jerrycheng/.githooks/commit-msg.pre-five-section-redesign.bak-$(date +%Y%m%d-%H%M%S)
```

- [ ] **Step 3: Install the updated hook**

Run:

```bash
cp hooks/commit-msg /Users/jerrycheng/.githooks/commit-msg
chmod +x /Users/jerrycheng/.githooks/commit-msg
cmp hooks/commit-msg /Users/jerrycheng/.githooks/commit-msg
```

Expected: files are identical.

- [ ] **Step 4: Smoke-test valid and invalid messages**

Create a temporary commit message with the five new sections and verify exit code 0. Remove each heading and verify exit code 1. Verify a `wip:` message with no sections exits 0. Verify `Agent Tool: codex` and agent co-author exit 1, human co-author exits 0.

- [ ] **Step 5: Verify CLI help**

Run:

```bash
baton sync-git --help
```

Expected: new headings and new flags appear in help text.

### Task 7: Final review and handoff

**Files:**
- Review all modified files.

- [ ] **Step 1: Run full tests from repository root**

Run:

```bash
pytest -q
git diff --check
```

Expected: tests pass and diff check passes.

- [ ] **Step 2: Review diff against spec**

Check each spec requirement maps to a changed file or test. Confirm no history rewrite, no push, no agent metadata in generated bodies, and no projections staged.

- [ ] **Step 3: Report local changes and rollback point**

Do not push. Report the local checkpoint SHA and rollback command.

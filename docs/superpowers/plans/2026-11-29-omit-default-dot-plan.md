# Omit Default `.` and Clarify Project Path Defaults Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove misleading bare `.` placeholders from CLI hints, generated markdown (`PROGRESS.md`, `HANDOFF.md`), and user docs while documenting `default: current directory` in CLI `--help` and retaining full backward compatibility for `.`.

**Architecture:** Keep all underlying `argparse` defaults (`default="."`) and path resolution unchanged so explicit `.` and explicit paths keep working identically. Update CLI argument help metadata and user-facing hint strings in `bin/baton`, generated brief/progress builders in `lib/baton_core.py`, and usage examples in `README.md` and `PROTOCOL.md`, verified via TDD tests in `tests/test_cli.py` and `tests/test_handoff_bundle.py`.

**Tech Stack:** Python 3.11+ standard library (`argparse`, `unittest`), `pytest`, `bin/baton-eval`.

**Spec:** [docs/superpowers/specs/2026-11-29-omit-default-dot-design.md](../specs/2026-11-29-omit-default-dot-design.md)

## Global Constraints

- Preserve backward compatibility: passing `.` or an explicit path must continue to work identically.
- Do not introduce custom symbols (`@`, `here`, `cwd`) for current directory.
- Do not modify `default` semantics on `log` (`default=""`), `remember`, `recall`, `why`, or `timeline` (`default=None`).
- Do not modify `hooks/session-context.sh` or `hooks/antigravity-baton-hook.py` absolute-path commands.
- Never stage or commit `PROGRESS.md` or `.agent-baton/`; do not push without explicit `USER_APPROVED=1`.

## Review Focus

- `baton log --help`, `baton recall --help`, `baton remember --help`, `baton why --help`, `baton timeline --help` must NOT falsely claim `(default: current directory)` because they default to global/unfiltered scope, not `.`.
- Running `baton sessions`, `baton resume --tool ...`, `baton checkpoints`, and `baton status` from inside a subdirectory of a Git repo without passing `.` must still resolve to that repo root identically to passing `.`.
- `pickup` and `checkpoints` CLI output when a pending handoff or pending checkpoint exists must not emit `baton resume .` or `baton sync-git .`, and generated `PROGRESS.md` / `HANDOFF.md` must not emit bare `.` commands.
- Existing callers passing `baton sessions .` or `--project .` must remain 100% functional.
- All 22 `default="."` parsers in `bin/baton` (`init`, `unregister`, `install-hooks`, `status`, `start`, `finish`, `heartbeat`, `abort`, `resolve`, `sync-git`, `checkpoint`, `rollback`, `lease-break`, `sessions`, `handoff`, `pickup`, `resume`, `transcript`, `checkpoints`, `lease-drift`, `index`, `migrate`) must show `(default: current directory)` in `--help`.

---

### Task 1: CLI Help Labels, Default-Omitted Commands, and CLI Hints

**Files:**
- Modify: `bin/baton:233-494,811,896`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `bin/baton:main(argv)` argparse subparsers and runtime print formatting in `pickup` and `checkpoints` branches.
- Produces: `(default: current directory)` help text on all 22 `default="."` project/path arguments; `.`-free runtime hints in `pickup` and `checkpoints`.

- [ ] **Step 1: Write failing tests in `tests/test_cli.py`**

Add tests to `CliTests`:
1. `test_cli_project_defaults_work_without_dot_and_remain_dot_compatible`: from `cwd=self.repo` (and a subdirectory `self.repo / "sub"`), verify `sessions` without `.` matches `sessions .`, `checkpoints` without `.` works and its stdout does not contain `baton sync-git .`, and `pickup` without `--project .` works and its stdout does not contain `baton resume .`.
2. `test_cli_help_documents_current_directory_default_only_where_applicable`: verify `--help` for every `default="."` subcommand contains `default: current directory`, while `log --help`, `recall --help`, `remember --help`, `why --help`, `timeline --help` do NOT contain `default: current directory`.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_cli.py -k "default_without_dot or current_directory_default" -v`
Expected: FAIL because `--help` lacks `default: current directory` and `pickup` / `checkpoints` print `baton resume .` and `baton sync-git .`.

- [ ] **Step 3: Update `bin/baton` help strings and hint prints**

1. Add `help="project path (default: current directory)"` to all 22 `default="."` positional/optional project arguments (`init`, `unregister`, `install-hooks`, `status`, `start`, `finish`, `heartbeat`, `abort`, `resolve`, `sync-git`, `checkpoint`, `rollback`, `lease-break`, `sessions`, `handoff`, `pickup`, `resume`, `transcript`, `checkpoints`, `lease-drift`, `index`, `migrate`).
2. Update line 811 (`pickup`): `"💡 提示：运行 `baton resume --tool <tool>` 或 `baton pickup --tool <tool> --accept` 接力认领该任务"`.
3. Update line 896 (`checkpoints`): ``f"   - 验收后推送: `USER_APPROVED=1 baton sync-git --summary '<type>(<scope>): <总结> [DONE]'` (默认保留提交历史；如需压缩合并上述 {count} 个快照请追加 --squash)"``.

- [ ] **Step 4: Run `tests/test_cli.py` to verify GREEN**

Run: `pytest tests/test_cli.py -v`
Expected: PASS (all tests in `tests/test_cli.py` pass).

---

### Task 2: Generated `PROGRESS.md` and `HANDOFF.md` Hints in `lib/baton_core.py`

**Files:**
- Modify: `lib/baton_core.py:437,456,459,1189-1193`
- Test: `tests/test_handoff_bundle.py`

**Interfaces:**
- Consumes: `Store.render_project_markdown` and `Store._render_handoff_markdown` in `lib/baton_core.py`.
- Produces: `.`-free `baton resume`, `baton start`, `baton sync-git`, and `baton transcript` commands in generated `PROGRESS.md` and `HANDOFF.md`, plus explicit text note in `HANDOFF.md` section 6 explaining `--project <项目路径>` when invoked outside the project directory.

- [ ] **Step 1: Write failing assertions in `tests/test_handoff_bundle.py`**

Add test `test_generated_markdown_omits_bare_dot_commands`:
- Create a handoff bundle in `self.project`, inspect generated `HANDOFF.md` and `PROGRESS.md`:
  - Assert `PROGRESS.md` contains `baton resume --tool <your-tool> --handoff-id` and `baton start --tool` and `USER_APPROVED=1 baton sync-git --tool`, and does NOT contain `baton resume .`, `baton start --project .`, or `baton sync-git .`.
  - Assert `HANDOFF.md` contains `baton transcript {hid} --search` and `默认当前目录` (or `--project <项目路径>` guidance), and does NOT contain `--project .`.

- [ ] **Step 2: Run test to verify RED**

Run: `pytest tests/test_handoff_bundle.py -k "omits_bare_dot_commands" -v`
Expected: FAIL because `PROGRESS.md` and `HANDOFF.md` still emit `.` and `--project .`.

- [ ] **Step 3: Update `lib/baton_core.py`**

1. In `render_project_markdown` (lines 437, 456, 459): remove `.` and `--project .` from the emitted `baton resume`, `baton start`, and `baton sync-git` commands.
2. In `_render_handoff_markdown` section 6 (lines 1187–1194): remove `--project .` from the four `baton transcript` commands and add a brief line clarifying `项目路径参数默认当前目录；若在其他目录下执行，请追加 --project <项目路径>`.

- [ ] **Step 4: Run `tests/test_handoff_bundle.py` to verify GREEN**

Run: `pytest tests/test_handoff_bundle.py -v`
Expected: PASS.

---

### Task 3: Update `README.md` and `PROTOCOL.md` Documentation

**Files:**
- Modify: `README.md:79-125`
- Modify: `PROTOCOL.md:8-25,146-156`

**Interfaces:**
- Consumes: CLI and generated markdown behaviors verified in Tasks 1 and 2.
- Produces: Clear, directly copyable command examples without bare `.` and explicit text notes saying `[项目路径]` defaults to current directory.

- [ ] **Step 1: Update `README.md`**

- In section 4 ("命令参考"): clarify at the top or per-command that `[项目路径]` / `[--project <路径>]` is optional and defaults to the current directory.
- Remove bare `.` and `--project .` from `baton sessions`, `baton handoff`, `baton resume`, and `baton transcript` examples so commands can be copied directly when run inside the project directory, while noting `[项目路径]` / `[--project <路径>]` for cross-directory usage.

- [ ] **Step 2: Update `PROTOCOL.md`**

- Add a concise note in `## Commands` / `## At The Start Of Project Work` clarifying that project-scoped commands omit `<project-root>` / `--project` when targeting the current working directory (with `.` still accepted for compatibility).

- [ ] **Step 3: Verify no unintended bare `.` command examples remain in user-facing docs/code**

Run: `rg -n 'baton [a-z-]+( [^\n]* )?\.( |$)|--project \.' README.md PROTOCOL.md bin/baton lib/baton_core.py`
Expected: No matches (0 matches; exit code 1).

---

### Task 4: Full Verification, Eval, and Baton Checkpoint/Finish

**Files:**
- Verify: entire working tree, `pytest`, `./bin/baton-eval`, `baton doctor`, `git diff --check`

- [ ] **Step 1: Run full `pytest` suite and `baton-eval`**

Run: `pytest -q && ./bin/baton-eval && baton doctor && git diff --check`
Expected: All unit tests pass, 8/8 `baton-eval` scenarios pass, `baton doctor` prints `OK`, `git diff --check` exits 0.

- [ ] **Step 2: Create local BATON checkpoint and release lease (NO PUSH)**

Run `baton checkpoint` and `baton finish` for session `omit-default-dot-20261129`, verify `git status` and `baton status .`, and present the snapshot & rollback card to the user.

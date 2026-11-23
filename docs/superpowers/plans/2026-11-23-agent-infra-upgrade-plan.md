# Agent Baton Infrastructure Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upgrade agent-baton from a CLI-centric helper into a standardized multi-agent infrastructure layer with MCP access, lifecycle hooks, routed guidance, verifiable leases, install repair, observability, and an eval suite.

**Architecture:** Keep `Store` and JSONL events as the single source of truth. Add thin adapters: MCP server, lifecycle hooks, installers, optional SQLite index, and eval runner. No third-party runtime dependency is required.

**Tech Stack:** Python 3 standard library, stdio JSON-RPC/MCP, POSIX shell hooks, JSONL, optional SQLite, unittest via pytest.

**Spec:** `docs/superpowers/specs/2026-11-23-agent-infra-upgrade-design.md`

## Global Constraints

- No mandatory third-party Python dependencies.
- `events.jsonl` remains the single source of truth; SQLite is only an index.
- Existing CLI commands and flags must remain compatible.
- No implicit push; `USER_APPROVED=1` gate remains.
- No history rewrite.
- No private events in resources or export unless explicit owner-path flags are used.
- New event fields must be backward compatible.
- `doctor` is read-only unless `--fix` is passed.
- `install` must not overwrite hooks without `--force`.
- Formal release commits still follow the five-section body enforced by `commit-msg`.

## Review Focus

- MCP malformed JSON-RPC input: server must return protocol error without crashing.
- MCP tool call with private memory: must not leak private events to resources.
- Lease guard with no lease: default warning, strict mode blocks only when configured.
- PostToolUse with paths outside project root: must normalize and ignore safely.
- AGENTS router generation with user custom sections: must preserve custom content.
- doctor --fix in a temporary HOME: must not touch the real user's global config during tests.
- SQLite index missing or corrupt: store must still work from JSONL.
- eval suite failure: clear non-zero exit code and structured report.

## File Structure

- Create: `bin/baton-mcp`
- Create: `lib/baton_mcp.py`
- Create: `hooks/codex/pre_tool_use.sh`, `post_tool_use.sh`, `pre_compact.sh`, `post_compact.sh`, `stop.sh`, `session_end.sh`
- Modify/create: `hooks/session-context.sh`
- Create: `docs/runbooks/session-start.md`, `docs/runbooks/release.md`, `docs/runbooks/handoff.md`
- Modify: `template/AGENTS.md`, `README.md`, `PROTOCOL.md`
- Modify: `lib/baton_core.py`
- Modify: `bin/baton`
- Create: `tests/test_mcp.py`, `tests/test_lifecycle_hooks.py`, `tests/test_installer.py`, `tests/test_observability.py`, `tests/test_eval.py`

### Task 1: MCP protocol skeleton and handshake

**Files:**
- Create: `lib/baton_mcp.py`
- Create: `bin/baton-mcp`
- Test: `tests/test_mcp.py`

**Interfaces:**
- Consumes: `Store`.
- Produces: `handle_request(request: dict, store: Store) -> dict`, stdio loop entrypoint.

- [ ] **Step 1: Write failing tests for `initialize` and malformed JSON**

Assert initialize returns protocol version, server info, and capabilities. Assert malformed JSON returns JSON-RPC parse error and process stays alive.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_mcp.py -q`; expected FAIL.

- [ ] **Step 3: Implement minimal stdio JSON-RPC server**

Implement `initialize`, `notifications/initialized`, and unknown-method error handling.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_mcp.py -q`; expected PASS.

### Task 2: MCP tools/resources/prompts

**Files:**
- Modify: `lib/baton_mcp.py`
- Test: `tests/test_mcp.py`

**Interfaces:**
- Consumes: `Store` methods.
- Produces: tool/resource/prompt registries and call handlers.

- [ ] **Step 1: Write failing tests for list and call surfaces**

Cover `tools/list`, `tools/call` for `status` and `remember/recall`, `resources/list/read` for status/leases/memories/checkpoints/issues, and `prompts/list/get` for session-start/pre-release/handoff-template.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_mcp.py -q`; expected FAIL.

- [ ] **Step 3: Implement registries and handlers**

Map MCP names to existing `Store` methods. Normalize errors into JSON-RPC tool errors.

- [ ] **Step 4: Verify no private leak**

Test that resources do not include private events. Expected rejection/filtering.

- [ ] **Step 5: Run tests to verify GREEN**

Run: `pytest tests/test_mcp.py -q`; expected PASS.

### Task 3: Codex lifecycle hooks

**Files:**
- Create: `hooks/codex/*.sh`
- Test: `tests/test_lifecycle_hooks.py`

**Interfaces:**
- Consumes: JSON on stdin from Codex hook events.
- Produces: exit code, stdout context, optional event append via CLI.

- [ ] **Step 1: Write failing tests for allow/warn/block**

Cover no lease warning, overlapping lease warning, strict block, PostToolUse touched-file event, Pre/PostCompact context, Stop/SessionEnd reminders.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_lifecycle_hooks.py -q`; expected FAIL.

- [ ] **Step 3: Implement hook scripts and shared helper**

Use POSIX shell plus Python helper for JSON parsing if needed. Keep strict mode configurable by env.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_lifecycle_hooks.py -q`; expected PASS.

### Task 4: AGENTS router and runbooks

**Files:**
- Create: `docs/runbooks/*.md`
- Modify: `template/AGENTS.md`, `README.md`, `PROTOCOL.md`
- Test: `tests/test_installer.py`

**Interfaces:**
- Consumes: approved design.
- Produces: compact router and runbook files.

- [ ] **Step 1: Write failing documentation tests**

Assert `template/AGENTS.md` is under a size threshold, links runbooks, and does not duplicate full protocol.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_installer.py -q`; expected FAIL.

- [ ] **Step 3: Write router and runbooks**

Keep only always-on rules in AGENTS; move release/handoff/session-start details to runbooks.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_installer.py -q`; expected PASS.

### Task 5: Memory model fields and `why`

**Files:**
- Modify: `lib/baton_core.py`
- Modify: `bin/baton`
- Test: `tests/test_core.py`, `tests/test_cli.py`

**Interfaces:**
- Consumes: existing `remember` events.
- Produces: new optional fields and `why <key>` output.

- [ ] **Step 1: Write failing tests**

Cover remember with `scope`, `source_session`, `confidence`, `expires_at`; recall filtering; `why` showing supersession chain.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_core.py tests/test_cli.py -q`; expected FAIL.

- [ ] **Step 3: Implement fields and `why` command**

Keep missing fields backward compatible.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_core.py tests/test_cli.py -q`; expected PASS.

### Task 6: Verifiable leases and handoff transfer

**Files:**
- Modify: `lib/baton_core.py`
- Test: `tests/test_core.py`, `tests/test_lifecycle_hooks.py`

**Interfaces:**
- Consumes: lease events and touched-file events.
- Produces: `lease_drift` events and transfer semantics.

- [ ] **Step 1: Write failing tests**

Cover intent field, drift detection, handoff transfer, pickup ownership.

- [ ] **Step 2: Run tests to verify RED**

Run matching tests; expected FAIL.

- [ ] **Step 3: Implement lease drift and transfer**

Append-only events; do not mutate old lease events.

- [ ] **Step 4: Run tests to verify GREEN**

Run matching tests; expected PASS.

### Task 7: Installer and doctor --fix

**Files:**
- Modify: `bin/baton`, `lib/baton_core.py`
- Test: `tests/test_installer.py`

**Interfaces:**
- Consumes: HOME and project paths.
- Produces: install/uninstall/repair actions.

- [ ] **Step 1: Write failing tests in temp HOME**

Cover symlink creation, hooksPath set, `.gitignore` update, no overwrite without force, doctor --fix idempotency.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_installer.py -q`; expected FAIL.

- [ ] **Step 3: Implement `install --user/--project` and `doctor --fix`**

Use backup files before overwrite.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_installer.py -q`; expected PASS.

### Task 8: Observability, seq/actor, SQLite index

**Files:**
- Modify: `lib/baton_core.py`, `bin/baton`
- Create: `tests/test_observability.py`

**Interfaces:**
- Consumes: JSONL events.
- Produces: timeline/export/security, seq/actor fields, optional index.

- [ ] **Step 1: Write failing tests**

Cover seq/actor compatibility, timeline, redacted export, security checks, index rebuild after deletion.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_observability.py -q`; expected FAIL.

- [ ] **Step 3: Implement commands and index**

JSONL remains source of truth; index is disposable.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_observability.py -q`; expected PASS.

### Task 9: Eval suite

**Files:**
- Create: `bin/baton-eval` or `bin/baton eval`
- Create: `tests/test_eval.py`

**Interfaces:**
- Consumes: temp projects and simulated agents.
- Produces: JSON report and exit code.

- [ ] **Step 1: Write failing tests for at least six scenarios**

Conflict, recall, WIP history, five-section gate, handoff, installer repair.

- [ ] **Step 2: Run tests to verify RED**

Run: `pytest tests/test_eval.py -q`; expected FAIL.

- [ ] **Step 3: Implement eval runner**

Reuse Store and subprocess CLI; no production network access.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `pytest tests/test_eval.py -q`; expected PASS.

### Task 10: Final verification and staged release readiness

**Files:**
- All modified files.

- [ ] **Step 1: Run full suite**

Run: `pytest -q`; expected PASS.

- [ ] **Step 2: Run diff check**

Run: `git diff --check`; expected clean.

- [ ] **Step 3: Review spec coverage**

Map each P0–P3 requirement to task and test. Record gaps and rulings in ledger.

- [ ] **Step 4: Prepare release inputs**

Prepare five-section release arguments for a staged release. Do not push without explicit user approval.

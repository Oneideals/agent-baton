---
name: baton-fleet
description: Use when the user wants to fan out tasks across multiple coding CLIs (claude, codex, agy, grok, pi, omp) in parallel, run multi-model reviews/debates, compare competing patch implementations, or orchestrate background sub-agents across any terminal (`tmux` or `hc`) and synthesize their results.
---

# Baton Fleet — Multi-CLI Orchestration & Context Linking (`tmux` / `hc` + `agent-baton`)

Orchestrate heterogeneous coding CLIs (`claude`, `codex`, `agy`, `grok`, `pi`, `omp`) in silent background PTYs across **any terminal** (`tmux` or `herdr-core` `hc`, auto-detected via `--backend auto|tmux|hc`)—zero unwanted windows or focus stealing, live attachable/steerable at any time, APFS CoW / `git worktree` sandboxed for parallel writes, and context-linked via shared `brief.md` pointers.

## Role Specialization Guide

Pick heterogeneous workers based on strength rather than cloning one model:
- `codex` — deep backend logic, concurrency/race bug hunting, strict boundary verification
- `agy` — large-context cross-file scanning, frontend/UI flow tracing
- `grok` — red-team critique, adversarial counter-examples, alternative design angles
- `pi` / `omp` — fast, surgical patch prototyping and competing implementation bake-offs
- `claude` — complex multi-module refactoring, architecture alignment, spec compliance

## Workflow

### 1. Fan out workers (`dispatch`)

Pass file:line pointers via `--context-file` instead of pasting huge blobs. Mark research/review workers `:ro:` (shared `cwd`) and code-editing workers `:rw:` (automatic `<100ms` APFS CoW sandbox or `git worktree` fallback):

```bash
baton fleet dispatch \
  --goal "Diagnose intermittent 401 under concurrent refresh and produce minimal fix" \
  --context-file src/auth.py:40-130 \
  --context-file tests/test_auth.py \
  --note "Must preserve backwards-compatible token schema" \
  --worker "audit:codex:ro:Trace token refresh lock ordering and race windows" \
  --worker "redteam:grok:ro:Find edge cases that break the refresh state machine" \
  --worker "fix-pi:pi:rw:Implement minimal lock fix and run pytest tests/test_auth.py" \
  --worker "fix-omp:omp:rw:Implement lock-free atomic swap alternative and run pytest"
```

Optional runtime flags:
- `--backend auto|tmux|hc` (or `BATON_FLEET_BACKEND`): defaults to `auto` (`hc` when inside Herdr or `hc` daemon is healthy, otherwise universal `tmux`; inside `$TMUX` without `$HC_TERMINAL_ID`, prefers `tmux`).
- `--split`: open side-by-side panes when running inside `tmux` or Herdr.app.

### 2. Wait until settled or blocked (`wait`)

Never hand-write `sleep` polling loops. Wait via `baton fleet wait` (uses `hc` OSC 7501 barrier or `tmux` OSC 7501 stream + atomic `.done.json` sentinel):

```bash
baton fleet wait --timeout 300
```

- If `blocked_or_attention` is non-empty (e.g. a worker hit an auth or permission prompt), inspect its `screen_tail` or share the returned `attach_cmd` (`tmux attach -t <session>` or `hc attach <terminal>`) so the user can step in directly.

### 3. Gather bounded summaries & cross-examine (`collect` / `send`)

```bash
baton fleet collect                        # <=1200-char summary + diff_stat per worker
baton fleet collect --full audit           # read one worker's full markdown report
baton fleet collect --diff fix-pi          # inspect exact unified patch from a ':rw:' sandbox
```

Need a live worker to verify another worker's claim or adjust course? Steer its warm PTY directly (zero cold-restart cost):

```bash
baton fleet send audit "redteam claims line 88 unlocks before state write — verify against src/auth.py" --wait
```

### 4. Synthesize, apply winner & clean up (`apply` / `clean`)

1. Present a concise side-by-side synthesis table to the user (agreements, conflicts, verification evidence, recommended winner).
2. When applying a `:rw:` sandbox patch to the main worktree (automatically backs up touched files first; **never** auto-commits):
   ```bash
   baton fleet apply --pick fix-pi
   ```
3. Tear down background `tmux` / `hc` worker terminals and temporary sandboxes once done (markdown reports under `.agent-baton/fleets/<run-id>/workers/` stay preserved):
   ```bash
   baton fleet clean
   ```

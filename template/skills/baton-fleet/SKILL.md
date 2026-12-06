---
name: baton-fleet
description: Use when the user wants to fan out tasks across multiple coding CLIs (claude, codex, agy, grok, pi, omp) in parallel, run multi-model reviews/debates, compare competing patch implementations, or orchestrate background sub-agents across any terminal (`hc`, `tmux`, or zero-dependency `pty`) and synthesize their results.
---

# Baton Fleet — Multi-CLI Orchestration & Context Linking (`hc` / `tmux` / `pty` + `agent-baton`)

Orchestrate heterogeneous coding CLIs (`claude`, `codex`, `agy`, `grok`, `pi`, `omp`) across **any terminal** (`hc`, `tmux`, or zero-dependency stdlib `pty`, auto-detected via `--backend auto|hc|tmux|pty`)—opening visible panes/tabs by default when running inside Herdr (`herdr-app`) or `tmux` (with `--bg` to stay purely backgrounded), live attachable (`baton fleet attach <worker>`) and steerable (`baton fleet send`) at any time, APFS CoW / `git worktree` sandboxed for parallel `:rw:` writes, `:ro:`-capable in plain non-Git directories (`~/.agent-baton/non-git-fleets/`), and context-linked via shared `brief.md` pointers.

## Role Specialization Guide

Pick heterogeneous workers based on strength rather than cloning one model:
- `codex` — deep backend logic, concurrency/race bug hunting, strict boundary verification
- `agy` — large-context cross-file scanning, frontend/UI flow tracing
- `grok` — red-team critique, adversarial counter-examples, alternative design angles
- `pi` / `omp` — fast, surgical patch prototyping and competing implementation bake-offs
- `claude` — complex multi-module refactoring, architecture alignment, spec compliance

## Workflow

### 1. Fan out workers (`dispatch`)

Pass file:line pointers via `--context-file` instead of pasting huge blobs. Mark research/review workers `:ro:` (shared `cwd`; works in both Git repos and plain non-Git directories such as `~` or `Desktop` without polluting them with `.agent-baton/`) and code-editing workers `:rw:` (requires a Git repo; automatic `<100ms` APFS CoW sandbox or `git worktree` fallback):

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
- `--backend auto|hc|tmux|pty` (or `BATON_FLEET_BACKEND`): defaults to `auto` (`hc` -> `tmux` -> zero-dependency Python `pty`; inside `$TMUX` without `$HC_TERMINAL_ID`, prefers `tmux`).
- Visible layout in Herdr (default): `dispatch` splits worker panes **inside your current tab**: 1 worker → 50/50; 2 workers → 3 full-height columns (main/w1/w2); 3 workers → 4 full-height columns; 4+ workers → main keeps a full-height left column (about 25%) and workers fill a balanced grid on the right (2×2 for 4, 2×3 for 6). After layout, panes are best-effort auto-resized: the code measures the live px-per-column and iteratively reduces column-count error. Exact equality depends on Herdr's integer-column rounding and any concurrent manual resizing. No dedicated tab is created. `--split` is equivalent (kept as an explicit no-op flag). Inside `$TMUX`, workers still split panes in the active window.
- `--bg`: suppress visible panes/tabs and keep workers in hidden background PTYs.
- `--open`: when running outside Herdr/`$TMUX` (`pty` or standalone `tmux`), also open attach tabs in macOS `Terminal.app` or `iTerm2`.

### 2. Wait until settled or blocked (`wait`)

Never hand-write `sleep` polling loops. Wait via `baton fleet wait` (uses `hc` OSC 7501 barrier, or `tmux` / `pty` OSC 7501 stream + atomic `.done.json` sentinel):

```bash
baton fleet wait --timeout 300
```

- If `blocked_or_attention` is non-empty (e.g. a worker hit an auth or permission prompt), inspect its `screen_tail` or share `baton fleet attach <worker>` / the returned `attach_cmd` (`hc attach`, `tmux attach`, or `baton fleet attach`, detach with `ctrl+\` on `pty`/`hc`) so the user can step in directly.

### 3. Gather bounded summaries & cross-examine (`collect` / `send` / `attach`)

```bash
baton fleet collect                        # <=1200-char summary + diff_stat per worker
baton fleet collect --full audit           # read one worker's full markdown report
baton fleet collect --diff fix-pi          # inspect exact unified patch from a ':rw:' sandbox
baton fleet attach audit                   # peek or interactively step into a live worker PTY
```

Need a live worker to verify another worker's claim or adjust course? Steer its warm PTY directly (zero cold-restart cost):

```bash
baton fleet send audit "redteam claims line 88 unlocks before state write — verify against src/auth.py" --wait
```

### 4. Synthesize, apply winner & clean up (`apply` / `clean`)

1. Present a concise side-by-side synthesis table to the user (agreements, conflicts, verification evidence, recommended winner), and share worker pane/tab or `attach` handles if live.
2. When applying a `:rw:` sandbox patch to the main worktree (automatically backs up touched files first; **never** auto-commits; Git repos only):
   ```bash
   baton fleet apply --pick fix-pi
   ```
3. **Important cleanup rule (`clean`)**:
   - If the fleet ran with **visible panes/tabs** (default in Herdr/`tmux`, or `--open`) for `:ro:` / interactive inspection, **keep the live worker panes open** after presenting your synthesis so the user can read scrollback or continue chatting in those panes; only run `baton fleet clean` when the user asks to close them.
   - If the run was `--bg` or disposable `:rw:` bake-off sandboxes are no longer needed, tear down worker terminals and temporary sandboxes cleanly (markdown reports remain preserved unless `--purge` is passed):
   ```bash
   baton fleet clean
   ```

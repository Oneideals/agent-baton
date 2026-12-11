---
name: baton-fleet
description: Use when the user wants a second opinion or code review from another local CLI/ACP agent (`baton fleet ask`), or wants to fan out parallel heterogeneous workers with APFS CoW sandboxes across `hc`, `tmux`, or stdlib `pty` (`baton fleet dispatch`).
---

# Baton Fleet — Multi-CLI Quick Ask & Parallel Orchestration

You remain the coordinator: conclusions returned by other agents are **leads, not orders** — verify claims against real code before adopting or reporting.

Run `baton fleet show` first whenever you need the live list of installed CLIs/ACP agents, scenes (`plan`, `critique`, `implement`, `review`, `ask`, plus `~/.config/agent-baton/scenes/`), and default routing.

## Choose the Right Mode

1. **Quick second opinion / single-shot review (headless sync, no PTY):**
   - `baton fleet ask "<task>" --scene <ask|plan|critique|review|implement> [--to <member>] [--diff HEAD|<base>] [--resume <member:session>]`
   - `review` automatically attaches uncommitted changes (including untracked new files) and enforces `max_rounds` & read-only snapshot guards.
   - Register custom CLI/ACP models via `baton fleet member <name> <kind> [--env-file <path>] -- <cmd...>` and inspect options with `baton fleet models <member>`.

2. **Parallel multi-model fan-out / competing `:rw:` patches (interactive PTY):**
   - `baton fleet dispatch --goal "<goal>" [--scene <scene>] [--task-type auto|lookup|research|review|implement|plan|general] [--context-file path:lines] --worker "<name>:<cli>:<ro|rw>:<task>" ...`
   - **Task types (`--task-type`, default `auto`):**
     - `auto` classifies each worker independently (supporting mixed fleets) using **local conservative rules** (not semantic AI, not guaranteed perfect): explicit `--task-type` > known `--scene` (`plan`->`plan`, `review`/`critique`->`review`, `implement`->`implement`; `ask` and custom scenes continue to task inference) > explicit CN/EN task cues > `:rw:`->`implement`, `:ro:`->`general`.
     - **Prefer explicit `--task-type` whenever the task category is known**; leave ambiguous queries to `general` or specify `--task-type` explicitly. `--task-type` only adapts prompt guidance and `brief.md` auto-context (all-`lookup` without `--scene` skips `git_facts` and project `recall`) — it never grants permissions or alters `--scene` contracts.
     - Weather lookup example: `baton fleet dispatch --float --backend hc --task-type lookup --goal "查询今日北京天气" --worker "wx:codex:ro:查询今天北京天气、实时气温并附来源 URL 与查询时间"`
   - **Display modes for `dispatch`:**
     - **Default (same-tab splits):** splits panes in the current Herdr/`tmux` tab (or explicit `--split`).
     - **Background (`--bg`):** keeps workers in hidden background PTYs without visible panes or tabs.
     - **Floating window (`--float` / 浮窗 / 悬浮窗口):** when the user asks for 浮窗 or 悬浮窗口, run `baton fleet dispatch --float --backend hc --goal "<goal>" --worker "<name>:<cli>:<ro|rw>:<task>" ...`. It boots all workers in the background and calls `terminal.peek` **once** for the first worker after all bootstrap and initial-task deliveries complete. **Never** run default split `dispatch` followed by `terminal.peek`.
     - Switch the preview to another worker with `herdr-app do terminal.peek '{"terminal":"<addr>"}'`. Closing the preview leaves its background worker running. Use `herdr-app do terminal.park '{"terminal":"<addr>"}'` only to remove an existing split/tab pane while keeping its worker running; a float-only worker already has no pane.
     - `--float` only works with local `hc` and an already running Herdr UI (and conflicts with `--bg`, `--split`, `--open`, `--on`). If Herdr UI or another prerequisite is missing, explain the unmet prerequisite to the user — **never** silently degrade to splits or background.
   - Wait without hand-written `sleep` loops: `baton fleet wait --timeout 300`
   - Gather summaries & RO tamper-check report: `baton fleet collect [--full <w>] [--diff <w>]`
   - Follow up / steer warm PTY: `baton fleet send <worker> "<msg>" [--followup] [--wait]`; live attach: `baton fleet attach <worker>`
   - Apply winning `:rw:` patch (never auto-commits): `baton fleet apply --pick <worker>`
   - Cleanup: preserve visible panes (splits and floating windows) for user inspection; **never** use `pane.close` to clean up running workers (use `terminal.park` to return a worker to background). Tear down `--bg` / finished `:rw:` sandboxes with `baton fleet clean`.

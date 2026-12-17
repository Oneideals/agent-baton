# Fleet Runtime, Jobs, Schemas and Verification

This runbook documents the additive runtime layer for `baton fleet`.

## 1. Native transport (`--transport auto|cli|native`)

- `codex` native uses `codex app-server` JSONL JSON-RPC (`thread/start|resume`, `turn/start|interrupt`), recording `thread_id`/`turn_id`, turn events, touched files, command events and structured output.
- `agy` native parses JSON output, `AGY_USAGE` telemetry and `AGY_SIGNAL` failure lines; `--output-schema` maps to `--json-schema`.
- `auto` uses native only when the configured command basename is a real `codex`/`agy`; wrappers and test fakes remain on the CLI path. Visible `fleet dispatch` PTY behavior is unchanged.

## 2. Durable jobs

```bash
baton fleet ask "inspect this" --to codex --background --json
baton fleet job start "second stage" --to codex --depends-on <job-id> --json
baton fleet job status <job-id> --json
baton fleet job result <job-id> --json
baton fleet job trace <job-id> --json
baton fleet job list --json
baton fleet job cancel <job-id> --json
```

Jobs are stored under `$AGENT_BATON_HOME/fleet-jobs/<job-id>/` (0700/0600). States: `queued -> running -> completed | failed | cancelled`; terminal states never revert. Dependencies wait for upstream terminal state, inject upstream answers into the downstream task, and fail with `dependency_failed` on upstream failure.

## 3. Structured output, failures and usage

- `--output-schema <file-or-inline-json>` validates the final JSON using a built-in schema subset; failures mark guard/schema errors.
- Results include normalized `usage` where the backend exposes it and normalized failure classes (`quota`, `rate_limit`, `auth`, `timeout`, `permission_denied`, `model_unavailable`, `cli_flag`, `empty_output`, `cancelled`, `dependency_failed`, `verify_failed`, `schema_invalid`).

## 4. Verification gate

```bash
baton fleet ask "implement feature" --scene implement --to codex --verify "python3 -m pytest -q" --tests "tests/test_keep.py" --fixups 1 --json
baton fleet verify <worker> --verify "python3 -m pytest -q" --tests "tests/test_keep.py" --json
baton fleet apply --pick <worker>
```

Protected test files are hashed before and after; failing verification or modified tests produce guard failures, and `fleet apply` refuses a worker with a failed recorded verification. `--fixups N` allows bounded continuation attempts after a failed verification (default 0), stopping immediately on protected-test tampering or timeout.

## 5. Optional Claude Code policy hook

`template/skills/baton-fleet/fleet_policy_hook.py` supports `session-start` and `user-prompt` modes and only injects fixed policy/nudge text. It never runs Baton, edits configuration, or echoes prompt content. Installation is optional and must be performed by the user in their own protected settings; do not let an AI modify protected hook configuration automatically.

Example user-managed entries (paths depend on where the user installed the skill; adjust before applying):

```json
{
  "hooks": {
    "SessionStart": [{"hooks": [{"type": "command", "command": "python3 -I \"$HOME/.claude/skills/baton-fleet/fleet_policy_hook.py\" session-start", "timeout": 5}]}],
    "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 -I \"$HOME/.claude/skills/baton-fleet/fleet_policy_hook.py\" user-prompt", "timeout": 5}]}]
  }
}
```

## 6. Optional Stop-time review gate

`template/skills/baton-fleet/stop_review_gate.py` is an opt-in Stop hook. It is silent by default; enable it with a local config (or `--enable` in the script):

```bash
python3 -I "$HOME/.claude/skills/baton-fleet/stop_review_gate.py" --enable --member codex
```

Config defaults to `~/.config/agent-baton/stop-review-gate.json` (or `--config <path>` / `$BATON_STOP_REVIEW_CONFIG`), `0600`, with `enabled`, optional `member`, `scene` (`stop-review`), and positive `timeout_seconds`. When enabled it runs one read-only `baton fleet ask --scene stop-review`, requires the reviewer's final first line to be `ALLOW:` or `BLOCK:`, and emits a Claude Code `{"decision":"block","reason":...}` on block, failure, corrupt/unreadable config, or invalid `timeout_seconds`. The previous assistant message is not copied into the block reason.

The user installs the hook in their own settings (e.g. a `Stop` entry running `python3 -I "$HOME/.claude/skills/baton-fleet/stop_review_gate.py"`); no AI should edit protected settings automatically.

## 7. Restricted delegate Bash guard

`template/skills/baton-fleet/delegate_bash_guard.py` is a PreToolUse(Bash) guard for a **dedicated restricted delegate subagent**, not for the main session. It permits exactly one bare `baton fleet ask` or `baton fleet job start` command and rejects pipelines, separators, substitutions, wrappers, environment prefixes, `--verify`, `--allow-nested`, external `--project` paths, non-inline `--output-schema`, and dependency injection. Example user-created agent file (copy to `~/.claude/agents/baton-delegate.md`):

```markdown
---
name: baton-delegate
tools: Bash
hooks:
  PreToolUse:
    - matcher: Bash
      hooks:
        - type: command
          command: "python3 -I \"$HOME/.claude/skills/baton-fleet/delegate_bash_guard.py\""
---
You are a thin forwarding wrapper around the Baton CLI. Use exactly one Bash
call to `baton fleet ask` or `baton fleet job start`; return its output unchanged.
Do not inspect the repository, run other commands, or attempt verification.
```

Attach the guard only to this restricted subagent; attaching it globally would block the main coordinator's normal shell work.

## 8. Lost submission ACK (`delivery_unknown`)

A lost submission acknowledgement is never treated as proof that the prompt was not delivered, so Baton does not auto-retry or auto-clear it. After inspecting the worker (`fleet attach` / `fleet collect`), acknowledge the delivery only when there is observable evidence that the prompt actually ran:

```bash
baton fleet acknowledge <worker> --run-id <id> --reason "report inspected" --json
```

`acknowledge` requires either a fresh post-delivery non-empty worker report or verifiable post-delivery turn progress (or fresh `done` sentinel) on the worker, advances `round` when acknowledging a pending follow-up, never re-sends, and records `delivery_acknowledged_at` / `delivery_acknowledged_evidence` in the manifest plus a `fleet_acknowledge` project event. It refuses stopped workers, runs under cleanup, stale pre-delivery reports, and already-known deliveries.

## 9. Optional worker Stop-hook accelerator

`baton fleet dispatch ... --stop-hook-accelerator` opts a local stewarded warm-round dispatch into a low-latency Stop-hook hint. It is best-effort only and is never used as start/completion/settlement evidence: if the hook is absent, late, stale, corrupt, or unwritable, polling observation and canonical settlement behave exactly as without it.

- Each local worker gets a private `workers/<name>.stop-signal.jsonl` path and `BATON_FLEET_STOP_SIGNAL` in its environment. Claude Code workers receive a `Stop` hook merged into the session-local `--settings` JSON already passed by dispatch (existing settings and hooks are preserved; idempotent; user settings files are never edited). If hooks are disabled or settings are not a JSON object, dispatch leaves the command untouched and records the reason.
- Other local CLIs (pi, omp, codex, etc.) do not get an injected hook; install your own Stop hook that invokes `python3 -I <repo>/lib/baton_fleet_stop_hook.py --signal "$BATON_FLEET_STOP_SIGNAL"` (or rely on the env fallback). Manifest records `manual_hook_required: true`.
- The hook script reads bounded stdin JSON, stores only small metadata (`event=stop`, `at`, `pid`, optional hook event/session/cwd/transcript path; never prompts or assistant message content), appends one compact line under a file lock to a 0600 file (rotating above 1 MiB), prints nothing, and always exits 0.
- On a fresh valid record (newer than the round baseline and any previously consumed record), the Steward wakes from its poll sleep early, bypasses one screen-read throttle, takes one quick follow-up sample, and persists `stop_signal_seen_at` / `stop_signal_seen_at_utc` on the round as bookkeeping only. The observation payload, evaluator input, start evidence, and settlement remain unchanged.
- Round baselines capture `stop_signal_last_at`, `stop_signal_size`, and `stop_signal_mtime_ns` before delivery (including follow-up rounds), so an older Stop signal cannot accelerate a later round. Manifest `accelerator.stop_hook` records `requested`, `enabled`, `reason`, `mode: best_effort`, `required_for_correctness: false`, script/env details, and per-worker `{agent, signal_path, injected, reason, manual_hook_required}`. Requesting the flag on a non-stewarded or remote (`--on`) dispatch records `enabled: false` with a reason and does not inject anything.

## 10. Remote `--on` warm-round supervision and restricted evidence

Remote `--on` dispatch remains `:ro:` only and retains restricted permissions. When a local verified `hc` coordinator terminal is present, dispatch validates each remote worker with `hc get <machine>/<name>` (expected `baton_fleet`, `baton_worker`, `baton_mode` labels) plus the local `hc events --json --label baton_fleet=<run>` snapshot before opening the v2 sidecar or sending any prompt. Validation failure (`remote_terminal_missing`, `remote_label_mismatch`, `remote_events_unavailable`, `remote_events_missing_worker`, `remote_events_label_mismatch`) rolls back cleanly.

Remote rounds record `report_remote_unreachable=true`, effective `report_writable=false`, `completion_evidence_policy=report_or_final`, `report_absent=true`, and binding `final_message_token`; the local steward/collector never reads the local path that would hold the remote report. Prompt guidance tells the worker it cannot write a report, asks for a short summary then the complete plain-text result starting with `FLEET FINAL RESULT`, and never asks it to disable sandboxes or bypass permissions.

`--final-evidence` semantics:

- `auto` (default): remote rounds have no local transcript, so neither settle nor auto-ACK happens. When the worker completes or closes, the round records Tier-1 advisory attention `remote_final_evidence_unavailable` (no active wake) and archives a diagnostic screen snapshot under `rounds/<worker>.r<N>.<delivery_id>.screen.txt`; only metadata appears in inbox/decision details/digest, never raw screen text.
- `screen` (explicit): the steward calls `hc read --json --lines 300` only after delivery is confirmed and post-delivery progress/start evidence is observed, then re-reads at most once per quiet window with no fixed sample cap. Samples and saved captures from before round start/progress (or from an earlier working phase) are discarded, so a pre-start boot/idle screen or incomplete pre-start read can never settle or poison the pair; a usable but changed pair resets the invalid timer and keeps sampling, while incomplete/blocked/errored/empty captures still escalate. The capture must be `complete=true`, non-empty, not blocked/error, ANSI-normalized, and identical across two samples. A valid capture settles live or on close with `evidence_grade=screen_final` (degraded, never auto-ACK; remote capabilities force `auto_ack=false`). Invalid, incomplete, blocked, errored, or post-close-only captures end in `no_result_capture` (Tier-2 wake) after the quiet window; unchanged content on close maps to Tier-1 `needs_confirmation` (`content_unchanged`); without a pre-close capture a closed remote round also becomes `no_result_capture`.
- `strict`: only a report is accepted; remote/unwritable workers become `report_required_unwritable` (Tier-2 wake).

Round documents retain `outcome`, `evidence_grade` (`report | transcript_final | screen_final | none`), `report_absent`, `report_writable`, `report_remote_unreachable`, `completion_evidence_policy`, final-message/screen provenance (`source_path`, `session_id`, `message_ts`, `captured_at`, `how`, `complete`, `lines`, `sha256`, `bytes`, `redacted`, `truncated`, `archived_at`), and workspace check results. Captured final-message/screen bodies live in the run directory with provenance headers, a 64 KiB cap, and redaction/sensitive-key filtering (applied before truncation); raw screen bodies are never copied into inbox/digest/prompt-injection content.

`fleet settle` remains read-only and reports per-round `evidence_grade`, `report_absent`, `report_remote_unreachable`, `completion_evidence_policy`, `capture_paths`, and `diagnostic_screen` metadata. `fleet collect` and the MCP `fleet_show` tool (`show_worker`) surface a prominent `report_warning` when the report is missing (the CLI `baton fleet show` remains the member/scene guide): local transcript finals use `report_source=final_message`, remote `screen_final` uses `report_source=screen_final`, and remote rounds with no captured evidence use `report_source=remote_report_unreachable` (no legacy 60-line screen fallback; degraded remote runs follow the same guard). Terminal attention rounds can be explicitly resolved with `fleet acknowledge` (which records `attention_resolved`, clears `paused_attention`, and lets queued follow-ups proceed); `fleet send` responses expose `paused_reason`/`queue_paused_reason` and never claim delivery while paused, and `fleet queue clear` clears stale pause/detail. `fleet verify` continues to compare commands/sandbox diffs and never auto-passes from degraded evidence. Legacy runs (no v2 manifest/sidecar) are untouched: no capture backfill, no retroactive settle, no manifest rewrite.

## 11. Optional host watchdog daemon and chaos hardening

`baton fleet daemon` is an optional host-level watchdog for active warm-round-v1 fleet runs. Lazy ensure in active CLI commands keeps working when no daemon is installed; the daemon never replaces or bypasses the per-run sentinel.

### 11.1 Commands

```bash
baton fleet daemon --once --json
baton fleet daemon --status --json
baton fleet daemon --interval 10 --fleets-dir /path/to/.agent-baton/fleets --json
baton fleet daemon --print-service launchd --service-output ~/Library/LaunchAgents/dev.agent-baton.fleet-daemon.plist
baton fleet daemon --print-service systemd --service-output ~/.config/systemd/user/baton-fleet-daemon.service
```

- `--once` runs one scan and exits; the default mode runs until SIGTERM/SIGINT and exits cleanly.
- `--status` is read-only and reports liveness from `fleet-daemon.json` plus pid/lstart and host boot id; it never creates daemon state.
- `--fleets-dir` is repeatable; the daemon also discovers `<project>/.agent-baton/fleets` from `projects.json` and `<AGENT_BATON_HOME>/non-git-fleets/*`.
- `--print-service` prints a launchd LaunchAgent plist or systemd `--user` unit; `--service-output` writes it with mode 0600 and refuses to overwrite without `--force`. The unit runs `python -B <repo>/bin/baton fleet daemon --interval N` with `AGENT_BATON_HOME` in its environment and logs to `<store>/fleet-daemon.log`.
- `--interval` must be positive (default 10 seconds).

### 11.2 Safety contract

- The per-run sentinel remains the only leader: it holds `steward.lock` (flock), owns the epoch/control/tombstone checks, and spawns the steward child. The daemon holds its own `fleet-daemon.lock` (single host instance) and writes `fleet-daemon.json` (heartbeat, scan summary, resume/restart counters) and `fleet-daemon.log`.
- The daemon starts a missing supervisor only via `ensure_supervisor(... owned=True, supervisable=True)` under the run lock, re-validating under that lock. It does not rewrite `control.json` or `controller.json`; a restart preserves the control epoch and controller lease bytes.
- Eligible runs: v2 `warm-round-v1`, `supervision.mode=stewarded`, run status `running` or `settled`, at least one non-stopped worker, and a live warm worker.
- Ownership: poll-observed runs pass; local `hc` runs require controller state `attached`, fresh lease, verified coordinator agent terminal (`coordinator_identity_check`), matching stored session fingerprint, and parent terminal consistency.
- Skipped: legacy/non-v2 runs, degraded supervision (including `crash_loop`), `closing`/`closed`/`provisional` or missing control, tombstoned runs, missing/expired/session-mismatched/detached controller, missing terminal, wrapper shell or non-agent foreground, no live worker, or an alive sentinel.
- Host sleep/clock jumps are detected from wall-clock versus monotonic deltas; the steward does not kill a child whose heartbeat looks stale only because the host slept, and a stale `host_boot_id` never counts as a live sentinel.
- Single-leader hardening: a newly elected sentinel reaps any steward child left behind by a SIGKILLed previous sentinel before spawning its own child; the steward child exits when its sentinel parent disappears. Crash-loop (more than 5 restarts in 60 seconds) degrades supervision, pauses queues (`paused_no_supervisor`), records a Tier-2 `crash_loop` episode and `fleet_supervision_degraded` audit, and the daemon will not restart the degraded run.
- The daemon never runs `dispatch`, `send`, `stop`, `clean`, `apply`, `adopt`, or acknowledge operations; it only ensures the per-run sentinel exists.

### 11.3 Fault-injection coverage

`tests/test_fleet_daemon.py` and `tests/test_fleet_chaos.py` cover:

- launchd plist / systemd unit generation, overwrite refusal, 0600 modes, and CLI status/print-service;
- missing-sentinel restart preserving epoch/controller bytes, skip gates, lock busy, concurrent `--once` daemons electing one leader, and SIGTERM shutdown;
- leader flock exclusion, stale lock file after SIGKILL, orphan child reaping, SIGKILLed sentinel daemon recovery, crash-loop degrade/pause/inbox/audit, stale-heartbeat kill/restart on the same epoch, host-sleep clock jump versus real hang, epoch/tombstone fencing, and steward parent-loss detection.

Run them with:

```bash
python3 -m unittest tests.test_fleet_daemon tests.test_fleet_chaos -v
```

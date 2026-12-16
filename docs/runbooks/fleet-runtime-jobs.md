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

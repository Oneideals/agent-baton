# Handoff & Cross-Account Rescue Runbook

Supports lossless, zero-omission context handoff across **9 local AI tools** (`claude`, `codex`, `antigravity`, `opencode`, `alma`, `openbot`, `grok`, `pi`, `omp`) as well as **same-tool cross-account switching** (e.g., `claude/acct-a` -> `claude/acct-b`).

## 1. Planned Handoff (Quota Low or Switching Tool/Account)

1. Checkpoint local edits first (`baton checkpoint --project <root> --tool <tool> --summary '...'`) so code state is safely snapshotted without pushing.
2. Create an unbounded L0+L1+L2 handoff bundle:
   ```bash
   baton handoff --project <root> --tool claude --account acct-a --session <sid> \
     --to any --workstream <stream> --summary '<concise summary>' \
     --goal '<task goal>' --done '<completed item>' --breakpoint '<file:line or blocker>' \
     --decision '<key decision or discarded dead end>' --next '<concrete next step>' \
     --verification '<cmd -> result>' --constraint '<hard constraint>' \
     --rollback 'baton rollback' --file <path>
   ```
   - Full context is stored unbounded in `.agent-baton/handoffs/<id>/{HANDOFF.md,bundle.json,transcript.jsonl}` (`0700`/`0600`), redacted for secrets, and never committed to Git.
   - Use `--budget minimal|standard|verbose|full`, `--since-compact`, `--before-user N`, or `--last N` to tune distilled transcript size.
   - `events.jsonl` only receives a lightweight index record with `bundle_path` and `bundle_sha256`.

## 2. Picking Up / Resuming in the Next Account or Tool

1. Run `baton resume <root> --tool <tool> --account <acct-b> --session <new-sid> [--workstream <stream>]`.
   - Same-tool pickup is allowed when `--session` or `--account` differs (or with `--allow-same-tool`), and active leases are transferred atomically from the old session to the new session.
   - Multi-hop chains (e.g., `claude/a -> codex -> alma -> claude/a`) automatically include a **Workstream Delta** showing everything that changed while this `(tool, account)` was away.
2. Read the returned `HANDOFF.md` brief (L2 Intent + L1 Verified Facts + L0 Distilled Transcript + Loss Accounting).
3. Need exact details from earlier turns? Query the lossless local transcript on demand without bloating context:
   ```bash
   baton transcript <handoff-id> --project <root> --search '<keyword>'
   baton transcript <handoff-id> --project <root> --failures
   baton transcript <handoff-id> --project <root> --turn 5..15
   ```

## 3. Abrupt Quota Exhaustion (Offline Rescue)

If the previous account hit its quota limit mid-task and could not run `baton handoff`:

1. Inspect local sessions discovered read-only across all 9 tools:
   ```bash
   baton sessions <root>
   ```
2. Rescue and claim immediately in the new account or tool:
   ```bash
   baton resume <root> --tool <new-tool> --account <new-acct> --session <new-sid> --rescue [--from <source-tool>] [--from-session <id>]
   ```
   - Strictly read-only against local tool stores (`sqlite3` `mode=ro` with temp snapshot fallback for WAL locks).
   - Generates a `[MODE: RESCUE]` bundle with 100% user spine, all failed/dangling tool calls, Git working-tree facts, and explicit Loss Accounting.


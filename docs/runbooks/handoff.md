# Handoff & Cross-Account Rescue Runbook

Supports lossless, zero-omission context handoff across **9 local AI tools** (`claude`, `codex`, `antigravity`, `opencode`, `alma`, `openbot`, `grok`, `pi`, `omp`) as well as **same-tool cross-account switching** (e.g., `claude/acct-a` -> `claude/acct-b`).

## 1. Planned Handoff (Quota Low or Switching Tool/Account)

1. Checkpoint local edits first (`baton checkpoint --project <root> --tool <tool> --summary '...'`, defaulting to zero-pollution `ref` mode) so code state is safely snapshotted without polluting Git history or pushing.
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

1. One-shot resume/rescue in the same directory (automatically claims the newest valid pending handoff, or skips obsolete rescue relics and falls back to read-only offline rescue excluding `--session <new-sid>`):
   ```bash
   baton resume <root> --tool <new-tool> --account <new-acct> --session <new-sid> --auto
   ```
2. Or inspect and target explicitly:
   ```bash
   baton sessions <root> --exclude-session <new-sid>
   baton resume <root> --tool <new-tool> --account <new-acct> --session <new-sid> --rescue [--from <source-tool>] [--from-session <id>]
   ```
   - Strictly read-only against local tool stores (`sqlite3` `mode=ro` with temp snapshot fallback for WAL locks; Antigravity reads real-time `brain/<id>/.system_generated/logs/transcript.jsonl` directly).
   - `--no-accept` previews stay purely in memory and never pollute `pending-handoffs`; use `baton handoff-dismiss --stale-rescue` if cleaning up older pending rescues.
   - Generates a `[MODE: RESCUE]` bundle with bounded L0 user spine & failures in `HANDOFF.md`, lossless full turns in `transcript.jsonl`, Git working-tree facts, and explicit Loss Accounting.

## 4. Slash Command Skills (`/baton-handoff` & `/baton-resume`)

Bundled cross-agent skill templates live under `template/skills/` (named `baton-handoff` and `baton-resume` to avoid colliding with unrelated `handoff` chat skills):

- Install globally for supported local tools (`.agents/skills`, Claude Code, Codex, Antigravity):
  ```bash
  baton install --user --skills
  ```
- Or install into a single repository (`.agents/skills`):
  ```bash
  baton install --project --skills
  ```
- On hosts managed by Skills Manager, import `template/skills/baton-handoff` and `template/skills/baton-resume` via `skills-manager-cli` so deployment state stays tracked.
- If the previous session already hit 0% quota and cannot invoke `/baton-handoff`, start a new session in the next account/tool and invoke `/baton-resume` (or run `baton resume --tool <tool> --rescue` in a terminal).


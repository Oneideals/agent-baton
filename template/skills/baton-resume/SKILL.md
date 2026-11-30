---
name: baton-resume
description: Use when starting work in a fresh session or new account after quota exhaustion, picking up a cross-tool or cross-account handoff, recovering an interrupted session from local tool storage, or when the user invokes /baton-resume.
---

# Baton Resume

Claim a pending Agent Baton handoff or perform strictly read-only offline rescue across 9 local AI tools (`claude`, `codex`, `antigravity`, `opencode`, `alma`, `openbot`, `grok`, `pi`, `omp`) without mutating source tool stores or overwriting the dirty working tree.

## Steps

1. **Identify your receiving session and inspect state**
   - Determine `<new-sid>` from your current environment before calling `baton` so `resume` never picks up the newly opened shell session itself (in Antigravity, `<new-sid>` is the `<conversation-id>` UUID in `Artifact Directory Path`, e.g. `.../brain/<conversation-id>`).
   - Run `baton status` and `git status --short` (or `agent-baton__status`).

2. **Resume or rescue context in one step**
   - **Recommended one-shot command** (claims the newest valid pending handoff, or automatically skips obsolete `rescue` relics / falls back to strictly read-only offline rescue across the 9 local AI tools when a newer interrupted session exists):
     ```bash
     baton resume --tool <current-tool> --session <new-sid> [--account <acct>] [--workstream <stream>] --auto
     ```
     (Pass `--project <root>` if running outside the repository; add `--allow-same-tool` only if `<new-sid>` is unavailable when switching accounts on the same tool.)
   - **If `pending-handoffs` has a stale entry older than recent local work**:
     1. Inspect recent local sessions read-only (excluding your own `<new-sid>`):
        ```bash
        baton sessions --exclude-session <new-sid>
        ```
     2. Run explicit offline rescue against the interrupted session (read-only `--no-accept` previews never pollute `pending-handoffs` or `events.jsonl`):
        ```bash
        baton resume --tool <current-tool> --session <new-sid> --rescue [--from <source-tool>] [--from-session <source-sid>]
        ```
     3. Clean up obsolete leftover pending envelopes if needed: `baton handoff-dismiss --stale-rescue` (or `baton handoff-dismiss <handoff-id>`).
   - **If clean with no pending handoff or interrupted session**: skip `resume`; run `baton recall` and start normally with `baton start`.
   (MCP equivalents: `agent-baton__sessions`, `agent-baton__resume` with `auto_rescue=true` or `rescue=true`.)

3. **Read the brief and query transcript only on demand**
   Read the returned `HANDOFF.md` (L2 intent, L1 repo state, L0 distilled turns, Brain artifacts if present, Workstream Delta, and Loss Accounting). Only query `transcript.jsonl` when specific earlier details or errors are missing:
   ```bash
   baton transcript <handoff-id> --failures
   baton transcript <handoff-id> --search '<keyword>'
   baton transcript <handoff-id> --turn 5..15
   ```
   (MCP equivalent: `agent-baton__transcript`.)

4. **Verify active lease ownership before editing**
   Check `baton status`:
   - When the handoff `session_id` matches the previous active lease, `resume` transfers ownership atomically to `<new-sid>`.
   - If the previous session died without a lease, register yours with `baton start --tool <current-tool> --session <new-sid> --summary '<task>'`.
   - Only clear a genuinely dead lease (`pid_alive: false` / `[stale: process gone]`) with `baton lease-break --stale` (never kill a live CLI-started lease whose `pid_alive` is `null`).

5. **Align before coding**
   Report the claimed `handoff_id` (or `[RESCUE]` source), active lease owner, current breakpoint, verified facts, and the concrete next action before making edits.

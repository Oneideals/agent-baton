---
name: baton-handoff
description: Use when switching accounts, changing AI coding tools mid-task, running low on quota before pausing work, or when the user invokes /baton-handoff.
---

# Baton Handoff

Export a lossless L0+L1+L2 Agent Baton handoff bundle under `.agent-baton/handoffs/<id>/` so the next account or tool resumes with verified state and no repeated dead ends. (Uses the `baton` CLI / `agent-baton` MCP; unrelated to any standalone `handoff` chat skill.)

## Steps

1. **Inspect objective state**
   Run `git status --short` and `baton status` (or `agent-baton__status`). Note the active baton lease `session_id` if one exists.

2. **Snapshot local edits without pushing**
   ```bash
   baton checkpoint --project <root> --tool <tool> --summary '<concise progress>'
   ```
   (MCP equivalent: `agent-baton__checkpoint`.)

3. **Keep the active lease open for atomic transfer**
   Leave any active baton lease open so the receiving session's `baton resume` transfers ownership atomically. Only run `baton finish` when the task itself is completely done and not being handed off.

4. **Export the L0+L1+L2 handoff bundle**
   Fill slots from observed files, diffs, and test outputs—never guess or include secrets, tokens, cookies, or full command dumps:
   ```bash
   baton handoff --project <root> --tool <tool> \
     --account <acct> --session <active-lease-or-current-sid> \
     --to <target-tool-or-any> --workstream <stream> \
     --summary '<one-line summary>' \
     --goal '<overall task goal>' \
     --done '<verified completed item>' \
     --breakpoint '<file:line or exact blocker>' \
     --decision '<key decision or discarded dead end>' \
     --next '<concrete next step>' \
     --verification '<cmd -> observed result>' \
     --constraint '<hard rule>' \
     --rollback 'baton rollback' \
     --file <changed-path>
   ```
   - Match `--session` to the active lease `session_id` when transferring an active lease.
   - Omit `--account` if unlabeled; `--to` defaults to `any`; `--workstream` defaults to `default`.
   - Use `--budget minimal|standard|verbose|full` or `--since-compact` if transcript size needs tuning. (MCP equivalent: `agent-baton__handoff`.)

5. **Present the handoff card**
   End your reply with:
   - The returned `handoff_id` and `HANDOFF.md` path
   - The local checkpoint SHA and `baton rollback` command
   - The exact claim command for the next account/tool:
     ```bash
     baton resume <root> --tool <next-tool> --account <next-acct> --session <new-sid> --handoff-id <handoff-id>
     ```

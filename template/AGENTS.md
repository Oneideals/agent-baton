# Agent Baton Router

This file is the compact always-on router. Do not copy the full protocol here.

## Before work
- Run `baton status <root>` and `baton recall --project <root> [query]`.
- If a pending handoff exists, run `baton resume <root> --tool <tool> [--account <acct>] [--session <id>]` (if the previous account stopped abruptly from quota exhaustion, run with `--rescue`).
- Register edits with `baton start --project <root> --tool <tool> --session <id> --summary <task> --file <path>` when the repository uses BATON leases.
- If a covering lease exists, coordinate or use a separate worktree.

## During work
- Keep secrets, tokens, cookies, full command output, and hidden reasoning out of summaries and memory.
- Reusable conclusions: `baton remember --tool <tool> --key <key> --category <decision|lesson|plan|preference|progress|project> --text <fact>`.
- Before switching account or tool mid-task, run `baton handoff --project <root> --tool <tool> --account <acct> --summary <summary> --goal <goal> --breakpoint <file:line> --next <step>` to emit an unbounded L0+L1+L2 handoff bundle.

## After work
- Create a local snapshot with `baton checkpoint`, then release the lease with `baton finish`.
- Show the snapshot and rollback card.
- Push only after explicit user approval: `USER_APPROVED=1 baton sync-git <root> ...`.

## Read on demand
- Session start checklist: `docs/runbooks/session-start.md`
- Release and five-section body: `docs/runbooks/release.md`
- Cross-agent handoff: `docs/runbooks/handoff.md`
- Full protocol: `PROTOCOL.md`

# Agent Baton Router

This file is the compact always-on router. Do not copy the full protocol here.

## Before work
- Run `baton status <root>` and `baton recall --project <root> [query]`.
- Earlier raw conversations across tools: `baton search '<keywords>'` (or MCP `conversation_search`).
- If a pending handoff exists, run `baton resume <root> --tool <tool> [--account <acct>] [--session <id>]` (if the previous account stopped abruptly from quota exhaustion, run with `--rescue`).
- Register edits with `baton start --project <root> --tool <tool> --session <id> --summary <task> --file <path>` when the repository uses BATON leases.
- If a covering lease exists, coordinate or use a separate worktree.

## During work
- Keep secrets, tokens, cookies, full command output, and hidden reasoning out of summaries and memory.
- Reusable conclusions: `baton remember --tool <tool> --key <key> --category <decision|lesson|plan|preference|progress|project> --text <fact>`.
- Before switching account or tool mid-task, run `baton handoff --project <root> --tool <tool> --account <acct> --summary <summary> --goal <goal> --breakpoint <file:line> --next <step>` to emit an unbounded L0+L1+L2 handoff bundle.

## After work
- Create a zero-pollution local snapshot with `baton checkpoint` (defaults to chained `ref` mode; `pre-turn`/`post-turn` auto-backed up and reversible via `baton rollback --pre-turn`), then release the lease with `baton finish`.
- Create clean atomic local commits with `baton commit` (`--from-context`, `--why`; daily types default to Tier 1 compact, `--release` / `[RELEASE]` uses Tier 2 5-section; `hooks/prepare-commit-msg` normalizes standard `git commit` and `hooks/post-commit` warns on missed files); amend unpushed commits via `baton amend`; inspect `refs/notes/baton` provenance with `baton trace`.
- Show the snapshot and rollback card.
- Push only after explicit user approval: `USER_APPROVED=1 baton sync-git <root> --squash --release ...` (`pre-push` guards `main`/`master` against unapproved pushes, force rewinds without `ALLOW_FORCE_PUSH=1`, unconsolidated `wip:` commits, and `未提供` placeholders).

## Read on demand
- Session start checklist: `docs/runbooks/session-start.md`
- Release and five-section body: `docs/runbooks/release.md`
- Cross-agent handoff: `docs/runbooks/handoff.md`
- Memory writing rules: `docs/runbooks/memory-writing.md` (and `baton-memory` skill `writing-rules.md`)
- Full protocol: `PROTOCOL.md`

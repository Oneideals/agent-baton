# Session Start Runbook

1. Run `baton status <project-root>`.
2. If `pending-handoffs` is non-empty, claim and read it immediately:
   `baton resume <project-root> --tool <tool> --account <acct> --session <sid>`.
   - If no handoff exists but the previous account hit quota mid-task (dirty tree / active lease + recent local session), run:
     `baton resume <project-root> --tool <tool> --rescue`.
3. Run `baton recall --project <project-root> [query]` for task-relevant memory.
   - For raw conversation transcripts across AI tools, run `baton search '<keywords>'` (recent work: `baton search --recent --days 2 --limit 20`).
4. Read `PROGRESS.md` if present.
5. Check active leases and open issues.
6. Register a lease before editing with `baton start` (unless `baton resume` already transferred the lease).
7. If another tool has an overlapping lease, coordinate or use a separate worktree.


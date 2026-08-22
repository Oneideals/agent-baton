# Agent Baton v2.2

Cross-tool coordination for Claude, Codex, Hermes, Grok, and OpenCode.

Formerly known as `agent-handoff` / `handoff`. Renamed to avoid clashing with the conversation skill named `handoff`.

## Storage

- `projects.json`: explicit project registry
- `workbench.jsonl`: non-project file events
- `<project>/PROGRESS.md`: root project progress and agent handover status (with `[DONE]` & `[TODO]`)
- `<project>/.agent-baton/events.jsonl`: append-only project events (raw store, mode 0600)
- `<project>/.agent-baton/current.md`: generated project status; private events excluded
- `views/overview.md`: generated central overview; private events excluded
- `archive/`: archived workbench events
- `backups/`: migration backups
- `/Volumes/External/同步空间/Obsidian/AI-Agents-Memory/`: Obsidian daily reviews and active long-term memory index

## Commands

```bash
baton init <project>
baton status <project>
baton start --project <project> --tool <tool> --summary <task> --session <id> --file <path>
baton heartbeat --project <project> --tool <tool> --session <id>
baton finish --project <project> --tool <tool> --session <id> --summary <result> --issue 'id:open:text' [--push]
baton sync-git [project] [--all] [--tool <tool>] [--summary <text>] [--no-push]
baton abort --project <project> --tool <tool> --session <id> --summary <reason>
baton resolve <issue-id> --project <project> --tool <tool> --text <resolution>
baton workbench --tool <tool> --file <absolute-path> --summary <change> [--private]
baton remember --tool <tool> --key <key> --category <category> --text <fact> [--project <project>]
baton recall [query] [--project <project>] [--category <category>] [--limit 20]
baton review [--date yesterday] [--vault <path>] [--timezone Asia/Shanghai]
baton overview
baton doctor
baton archive --retain 500
```

Deprecated aliases: `handoff` / `handoff-init` forward to `baton` / `baton init`.

The periodic renderer is read-only with respect to Git worktrees and tool-native memories.

## Long-term memory

BATON status events and durable memory serve different purposes:

- status events answer who is changing what, what finished, and what remains open;
- `remember` records a small reusable fact under a stable key and scope;
- `recall` returns active global memories plus project memories without loading the full vault;
- reusing a key updates it, while `--status superseded` invalidates it without rewriting history;
- `review` writes a human-auditable daily digest and current memory index to Obsidian.

Categories are `preference`, `decision`, `plan`, `project`, `progress`, and `lesson`.
Private events and memories are intentionally excluded from Obsidian projections.

The Hermes cron job `baton-memory-review` runs at 22:00 Asia/Shanghai. Its
deterministic precheck renders missed BATON dates into Obsidian, then Hermes
uses the provider and default model currently configured in Hermes to promote
only durable facts through `baton remember`. The previous completed date is
re-read once so events written after 22:00 are reconciled. The checkpoint
advances only after the semantic pass and index refresh succeed, so an
unavailable model, stopped gateway, sleeping Mac, or powered-off Mac is
recovered on a later successful run. A checkpoint-guarded LaunchAgent checks at
22:15 and on login/wake, and invokes the same Hermes job only when a catch-up is
needed. The review uses BATON summaries, not raw conversation transcripts.

Operational checks:

```bash
hermes gateway status
hermes cron status
hermes cron list
hermes cron runs --limit 10
```

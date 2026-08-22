# Agent Baton v2

This template is no longer copied into repositories automatically.

Global protocol: `/Users/jerrycheng/.agent-baton/PROTOCOL.md`

Before substantive tasks, use `baton recall [query]` or `baton recall --project <root> [query]` to retrieve only relevant long-term memory.

Explicitly register a project without modifying its worktree:

```bash
baton init /path/to/project
baton status /path/to/project
baton recall --project /path/to/project
```

Project events live in `.agent-baton/events.jsonl`; `current.md` is generated and read-only.

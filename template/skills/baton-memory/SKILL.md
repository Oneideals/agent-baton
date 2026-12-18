---
name: baton-memory
description: Use when the user asks what was discussed or done before, wants to recover context from earlier sessions across AI tools, or asks to look up durable baton memory (baton search / baton recall; MCP conversation_search / recall).
---

# Baton Memory — Recall Past Context and Durable Memories

Two read paths — pick by what the user is asking:

| Question | Use |
| --- | --- |
| “上次我们聊到哪了 / 之前做过什么 / 别的工具里说过什么” | `baton search '<keywords>'` — raw local conversation transcripts across all tools (FTS5) |
| “我们定过什么决策 / 有什么教训或偏好 / 记住过什么” | `baton recall '<query>'` — curated long-term memory |

Never invent: cite the tool and time, and say when the evidence is thin.

## 1. Search past conversations (raw transcripts)

```bash
baton search "关键词或短语" --limit 10
baton search "关键词" --tool codex --days 30
baton search --recent --days 2 --limit 20   # what was worked on recently
```

- The index is derived data at `~/.agent-baton/convo-index.sqlite3`; if it is missing or stale run `baton search --build` (incremental, a few seconds). `--force` reindexes everything.
- Queries shorter than 3 characters fall back to LIKE (the trigram tokenizer cannot match them).
- MCP equivalent: `conversation_search` with `query` and optional `limit` / `tool` / `days`.
- Export: `baton search --export <file> --format md` (or `jsonl`) writes the indexed conversations to a portable file; `--tool` / `--days` / a query narrow the set.

## 2. Recall durable memory

```bash
baton recall '<query>' --project <root>
```

- MCP equivalent: `recall`.
- If a returned memory matters, cite its key; if it conflicts with current code, verify first.

## 3. Write a durable memory only when it is stable and reusable

```bash
baton remember --tool <tool> --key '<stable-key>' --category decision --text '<verified fact>'
```

- Never record temporary success markers, unverified guesses, credentials, or whole conversations.
- Same key = same fact (revisions append).

## 4. Check whether memory is actually being used

```bash
baton recall-ledger --days 7
```

Shows recall calls (query, result count) from `~/.agent-baton/recall-ledger.jsonl`.

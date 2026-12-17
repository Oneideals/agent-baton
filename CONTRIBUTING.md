# Contributing to Agent Baton

Thank you for your interest in contributing to **Agent Baton**!

Agent Baton is designed as a **zero-dependency, pure Python standard-library** coordination, handoff, fleet orchestration, and safety-gate infrastructure for local AI coding CLIs.

## Engineering Principles

1. **Zero External Runtime Dependencies**: All modules under [`bin/`](bin/), [`lib/`](lib/), [`hooks/`](hooks/), and [`scripts/`](scripts/) must run exclusively on the Python 3 standard library (`3.11+` for core/fleet/CLI; `3.9+` compatible for Git/agent hooks and `baton_cast`). Never introduce third-party pip runtime dependencies.
2. **Read-Only External Tool Guarantees**: Transcript adapters in [`lib/baton_transcripts.py`](lib/baton_transcripts.py) must strictly read local databases/files (`mode=ro` or temporary isolated snapshots) and never mutate upstream AI CLI state.
3. **High-Discrimination Tests**: Every bug fix or new feature should include tests that fail cleanly on unpatched behavior and pass on the fix (no superficial "happy path only" assertions).
4. **Docs & CLI Schema Consistency**: Every `baton ...` example documented in `README.md`, `PROTOCOL.md`, and `template/skills/*/SKILL.md` must stay synchronized with `bin/baton`'s real `argparse` schema.

## Development Setup

```bash
git clone https://github.com/Oneideals/agent-baton.git
cd agent-baton
python3 -m pytest -q tests/
```

Optional local CLI link for interactive testing:

```bash
ln -sf "$PWD/bin/baton" ~/.local/bin/baton
python3 scripts/lint_docs_cli.py
```

## Verification Checklist Before Opening a PR

Run all checks locally before submitting:

```bash
# 1. Static check of CLI flags, relative Markdown links, scenes, agent registry & secrets
python3 scripts/lint_docs_cli.py

# 2. Shell hook syntax validation (POSIX sh -n takes one file, so loop)
for hook in hooks/pre-push hooks/prepare-commit-msg hooks/post-commit \
  hooks/session-context.sh hooks/pre-commit hooks/commit-msg hooks/codex/*.sh; do
  sh -n "$hook" || exit 1
done

# 3. Full unit and integration test suite
python3 -m pytest -q tests/

# 4. End-to-end workflow scenarios
python3 bin/baton-eval
```

## Privacy & Cleanliness Guidelines

- Never commit personal home paths (`/Users/<username>/...`), API keys, tokens, private Obsidian vault paths, or local `.agent-baton/` / `workbench.jsonl` / `projects.json` runtime state.
- Ensure any newly added documentation links use repository-relative paths.
- Keep commit messages in Conventional Commit format with a clear body explaining motivation and verification (`feat:` / `fix:` / `docs:` / `refactor:` / `test:`).

## Where to Contribute

- **Tool & Adapter Integrations**: Add or harden read-only session adapters in [`lib/baton_transcripts.py`](lib/baton_transcripts.py) or headless/ACP agents in [`template/agents.json`](template/agents.json).
- **Orchestration & Sandboxing**: Improve backend support (`hc`, `tmux`, stdlib `pty`) and workspace isolation in [`lib/baton_fleet.py`](lib/baton_fleet.py) and [`lib/baton_cast.py`](lib/baton_cast.py).
- **Security & Gates**: Strengthen lexical command analysis, protected-path guards, and secret redaction in [`hooks/agent_push_gate.py`](hooks/agent_push_gate.py).
- **Docs & Scene Templates**: Refine built-in scenes under [`template/scenes/`](template/scenes/) or onboarding runbooks under [`docs/runbooks/`](docs/runbooks/).

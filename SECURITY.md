# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in Agent Baton — especially a bypass in [`hooks/agent_push_gate.py`](hooks/agent_push_gate.py), [`hooks/pre-push`](hooks/pre-push), sandbox escape in [`lib/baton_fleet.py`](lib/baton_fleet.py), or secret redaction gap in [`lib/baton_transcripts.py`](lib/baton_transcripts.py) — **please do not disclose it in a public GitHub Issue**.

Instead, please report it privately via **GitHub Security Advisories** (`Security` tab -> `Report a vulnerability`) on `Oneideals/agent-baton` with:

1. Exact component / file path and minimal reproduction payload or command sequence
2. Expected blocking/redaction behavior vs observed behavior
3. Environment details (OS, Python version, Git version, AI CLI version)

We aim to acknowledge reports within 48 hours and coordinate a fix + regression test before public disclosure.

## Security Model & Boundaries

Agent Baton operates as a **local-first CLI & hook safety layer** on a developer workstation:

- **Physical Push Gate (Scheme X)**: Agent-layer [`hooks/agent_push_gate.py`](hooks/agent_push_gate.py) runs before model Bash/Write tools, rejecting inline approval env vars (`USER_APPROVED=1` / `ALLOW_PUSH=1`), wrapped shells (`sh -c`, heredocs, command substitution, `git -c alias.*`, `git -c core.hooksPath`), and protected config edits unless authorized by a human click (`osascript`) or human-minted pre-approval ticket (`~/.config/baton/push-approved.json`).
- **Sensitive Credential Redaction & Storage Permissions**: Unbounded handoff transcripts and event logs pass through linear-time credential redaction (`redact_unbounded`), are stored locally with `0700` directory / `0600` file permissions plus SHA-256 verification, and are excluded from Git via `.gitignore` and sensitive path filters.
- **Sandbox Isolation**: Write workers in `baton fleet` operate inside isolated APFS CoW clones or linked `git worktree` sandboxes, exclude `.env`/keys from collected patches, verify symlinks do not escape project roots before `apply`, and preserve pre-apply backups.
- **No Unattended Network Exposure**: [`bin/baton-mcp`](bin/baton-mcp) runs exclusively over local `stdio` JSON-RPC 2.0 and binds no network sockets.

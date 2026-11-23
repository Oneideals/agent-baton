# Handoff Runbook

1. Create a handoff only after checkpointing local work.
2. Include goal, touched files, constraints, verification evidence, and rollback point.
3. Prefer a targeted recipient with `--to <tool>`; use `any` only for broadly visible envelopes.
4. The originating tool must not accept its own envelope.
5. The receiving tool runs `baton pickup --project <root> --tool <tool>` and opens a fresh lease covering the handoff files.
6. After acceptance, update issues or resolve them explicitly.

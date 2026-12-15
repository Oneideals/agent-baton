# Deterministic daily Obsidian review

The scheduled renderer reads BATON public events and explicit active memories.
It does not call a model, ingest native CLI memories or transcripts, execute
instructions found in events, or append/supersede any memory event.

## One active vault

Choose one existing Obsidian vault and set `BATON_MEMORY_VAULT` to its canonical
path in shell configuration. Set the same explicit path in the scheduled job's
arguments and environment. Update only that vault's Obsidian registration;
leave unrelated vault registrations and the former vault copy unchanged.
Compare copies and back up the canonical vault and affected configuration files
before switching. A former copy is a historical backup, not a second writer.
Already-running shells retain their inherited environment until refreshed.

## Renderer

```sh
python3 scripts/baton_daily_review.py \
  --root "$HOME/.agent-baton" \
  --vault "$BATON_MEMORY_VAULT" \
  --state "$HOME/.local/state/agent-baton/daily-review.json" \
  --timezone Asia/Shanghai --hour 22
```

For a removable vault volume, add `--require-mount <volume-mountpoint>`.
The mount and vault must already exist; an absent volume must not cause a fake
vault directory to be created. Keep state, logs and backups outside the vault
and the repository. They contain private local information and must not be
committed or shared.

At/after 22:00 the due date is today; before then it is yesterday. The first
run re-renders the most recent existing dated review and all subsequent due
dates. Further runs re-read the previous completed date for late events, fill
missing tracked pages, and generate the current memory index once. A successful
same-date invocation with all tracked pages intact is a no-op. A due-date
checkpoint does not certify a full midnight-to-midnight day: events after the
nightly run are reconciled on the next day's run.

Canonical workbench/archive/project histories and the project registry are read
strictly before publication, including same-date no-op checks. An unreadable or
malformed source reports `memory_source_unavailable`, preserves existing pages
and the checkpoint, and creates no publication journal. Repair the source and
retry; an unavailable history must never be rendered as an empty memory index.
Normal interactive recall retains its default best-effort reading behavior.

Only the landing page, managed daily reviews and eight generated memory-index
pages are written. Existing targets must contain `generated: true` in their
frontmatter. The full target set is validated before publication; handwritten
pages, symlinks and edits to previously tracked pages cause a nonzero exit
without silently accepting the edit. Resolve such conflicts manually; do not
reset the checkpoint to bypass an edit warning.

Changed existing pages are backed up under the state directory's `backups/`.
The renderer writes an intent journal before publishing and advances its
checkpoint only after every page succeeds. A failed/interrupted run can retry
its own partial writes. Individual page replacements are atomic; the multi-file
vault is not a transactional snapshot. Backups are not automatically deleted.

Generated notes use plain filenames, Emoji in their title/H1, standard Obsidian
frontmatter, numbered sections, callouts, quick-reference and update tables.
Source events are never reformatted or rewritten.

## launchd scheduling

Use a separate user LaunchAgent, not the legacy Hermes job and not the existing
30-minute BATON maintenance job. Its `ProgramArguments` should include the
absolute Python/script paths and all renderer arguments above.

Recommended keys:

- `StartCalendarInterval`: `Hour=22`, `Minute=0` (host-local time).
- `RunAtLoad=true`: catch up after login/loading.
- `StartInterval=1800`: retry missed work or a temporarily absent volume.
- `StartOnMount=true`: retry when an external volume mounts.
- `StandardOutPath` and `StandardErrorPath`: private local log files.
- `EnvironmentVariables`: explicit `AGENT_BATON_HOME`, `BATON_MEMORY_VAULT`
  and a minimal local `PATH`.
- `Umask=63`: private task state/logs (generated note mode is explicit).

Check that the host timezone matches the renderer's configured nightly hour.
launchd calendar schedules use host-local time, whereas the renderer uses the
explicit `--timezone`. Calendar firings missed during sleep are coalesced on
wake; the renderer's checkpoint then determines what to recover.

Validate the plist with `plutil -lint`, then load the authorized service with
`launchctl bootstrap gui/$(id -u) <plist>`. `launchctl print` verifies its loaded
state and exit code. A successful bootstrap alone is not proof of a successful
render: check the JSON log and checkpoint's `last_success`/`through` too.

## Verification

```sh
python3 -m unittest discover -s tests -p test_daily_review.py -v
```

The regression suite covers date catch-up and late-event reconciliation,
no-op runs, private-event filtering, unchanged memory truth, missing volumes,
handwritten pages, symlinks, external edits, checkpoint identity/corruption,
backups, formatting, corrupt/unreadable canonical sources and registry,
and failure/retry without advancing the checkpoint.

Before/after the first real run, compare raw event, scope metadata and registry
hashes; distinguish concurrent agents' legitimate writes from this renderer.
Confirm the old vault stayed unchanged and that non-generated notes were not
modified. Keep model-based promotion and the old Hermes catch-up disabled.

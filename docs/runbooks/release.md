# Release Runbook

1. Run the full test suite and `git diff --check`.
2. Inspect local history and `refs/notes/baton` provenance with `baton trace` and `baton checkpoints`.
3. Create clean local atomic commits before delivery using `baton commit` (or fix unpushed HEAD via `baton amend`):
   - **Tier 1 (`docs`, `test`, `chore`, `style`, `ci`, `build`, `refactor`, `fix`, `feat`, `perf`, `revert`)**: Default for daily commits (`hooks/prepare-commit-msg` auto-infers prefix, strips AI co-authors, and inserts file diff stats). Requires Conventional Commit header + substantive body (`>= 8` non-space chars; empty `未提供` placeholders are rejected).
   - **Tier 2 (`--release`, `[RELEASE]`, or explicit five-section release args)**: Full five-section body (`--problem`/`--cause`/`--solution` or `--root-cause`, `--release-note`, `--verification`, `--file-note`, `--risk`, `--rollback`; empty `未提供` placeholders are rejected).
4. Present results to the user and wait for explicit approval.
5. Deliver/push with consolidation: `USER_APPROVED=1 baton sync-git <root> --squash --release --from-context --summary '<type>(<scope>): <summary> [DONE]' ...` (defaults to preserving existing clean commits while folding trailing unconsolidated WIPs into the formal release commit).
6. `hooks/pre-push` blocks unapproved pushes, requires `ALLOW_FORCE_PUSH=1` for `main`/`master` force rewinds/deletions, and blocks unconsolidated `wip:`/`checkpoint:` commits on `main`/`master` and non-draft branches unless `ALLOW_WIP_PUSH=1`.
7. `Merge`, `fixup!`, `squash!`, `wip:`, `checkpoint:`, and `chore(baton):` subjects are exempt from body section checks (encoding & no-agent-identity rules still apply).

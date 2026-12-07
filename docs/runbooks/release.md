# Release Runbook

1. Run the full test suite and `git diff --check`.
2. Inspect local history and `refs/notes/baton` provenance with `baton trace` and `baton checkpoints`.
3. Create clean local atomic commits before delivery using `baton commit` (or fix unpushed HEAD via `baton amend`):
   - **Tier 1 (`docs`, `test`, `chore`, `style`, `ci`, `build`, `refactor`, `fix`)**: Conventional Commit header + substantive body (`--why` + auto-extracted files + `--verification`, single-line commits rejected).
   - **Tier 2 (`feat`, `perf`, `revert`, breaking `!`, `[RELEASE]`)**: Full five-section body (`--problem`/`--cause`/`--solution` or `--root-cause`, `--release-note`, `--verification`, `--file-note`, `--risk`, `--rollback`; empty `未提供` placeholders are rejected).
4. Present results to the user and wait for explicit approval.
5. Deliver/push with consolidation: `USER_APPROVED=1 baton sync-git <root> --squash --from-context --summary '<type>(<scope>): <summary> [DONE]' ...` (defaults to preserving existing clean commits while folding trailing unconsolidated WIPs into the formal release commit).
6. `hooks/pre-push` blocks unconsolidated `wip:`/`checkpoint:` commits on `main`/`master` and non-draft branches unless `ALLOW_WIP_PUSH=1`.
7. `Merge`, `fixup!`, `squash!`, `wip:`, `checkpoint:`, and `chore(baton):` subjects are exempt from body section checks (encoding & no-agent-identity rules still apply).

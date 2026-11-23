# Release Runbook

1. Run the full test suite and `git diff --check`.
2. Present results to the user and wait for explicit approval.
3. Default release preserves history: `USER_APPROVED=1 baton sync-git <root> --summary '<type>(<scope>): <summary> [DONE]'`.
4. To compress WIP into one formal release commit, use `--squash`.
5. Formal commit body has five body sections: change summary, root cause and decision, user-facing release notes, implementation and verification, risk rollback and todos.
6. Pass `--root-cause`, `--release-note`, and `--file-note`; recommended: `--verification`, `--risk`, `--rollback`.
7. WIP, checkpoint, chore(baton), Merge, fixup, and squash commits are exempt from the five-section hook.

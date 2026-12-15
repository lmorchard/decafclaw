# issue-2530-drop-dev-profile

## Decision

Drop the `decafclaw-dev` starter. Its work spans repo edits, tests, PRs, and
fleet execution — that is the general conversation's surface, not a narrow
specialist contract. The `decafclaw`, `ghflow`, and `scavenger` skills plus
the project instructions already serve it.

This is the "reposition as a skill / drop" outcome the epic allows. No new
typed dev tools were added: worktree, fmt, commit, and PR steps are broad
tooling that the general conversation already has, not a bespoke specialist
surface.

## Changes

- Deleted `src/decafclaw/agents/decafclaw-dev.md`.
- Removed it from the bundled-profile table and the profile tests.
- Regenerated the prompt-surface fixtures.
- Documented the drop and where its guidance lives.

## Gates

- `make check`: pass.
- `make test`: 10017 passed, 10 skipped; 1 unrelated local failure
  (`test_history_jsonl_is_not_gitignored` — this clone's `.git/info/exclude`
  ignores `evals/history.jsonl`).

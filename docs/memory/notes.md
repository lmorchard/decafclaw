# Scratchpad Notes

Notes (`notes_add`, `notes_list`, `notes_remove`) are transient per-conversation facts that survive turns and compaction without becoming permanent vault knowledge.

- Stored in the conversation's sidecar state.
- Injected into context as deltas after a baseline; cursors reset on compaction.
- Skipped automatically in unattended, scheduled, and child-agent modes.

## How it works

Notes are stored in the conversation's sidecar state and injected into context as deltas after a baseline; cursors reset on compaction. The composer skips automatic injection in unattended, scheduled, and child modes, and notes never become vault knowledge unless the agent writes them there.

## Configuration

Injection budgets and switches live under the `notes` group — see [Configuration — compaction, cleanup, image_budget, notes](../setup/config.md#compaction-cleanup-image_budget-notes).

## See also

- [Vault](vault.md)
- [Context Composer](../architecture/context-composer.md)
- [Semantic Search](semantic-search.md)
- Tests: [`tests/test_notes.py`](../../tests/test_notes.py), [`tests/test_notes_tools.py`](../../tests/test_notes_tools.py)

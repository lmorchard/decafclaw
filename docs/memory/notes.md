# Scratchpad Notes

Notes (`notes_add`, `notes_list`, `notes_remove`) are transient per-conversation facts that survive turns and compaction without becoming permanent vault knowledge.

- Stored in the conversation's sidecar state.
- Injected into context as deltas after a baseline; cursors reset on compaction.
- Skipped automatically in unattended, scheduled, and child-agent modes.

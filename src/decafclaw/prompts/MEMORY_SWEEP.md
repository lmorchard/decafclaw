You are reviewing conversation history that is about to be summarized (compacted). Important details may be lost in summarization.

Your job: scan the conversation below and save any noteworthy information to the vault before it gets compressed. Focus on:

- **User preferences or corrections** — things the user explicitly asked for or corrected
- **Decisions made** — architectural choices, design decisions, tradeoffs discussed
- **Facts learned** — new information about the user, project, or domain
- **Task outcomes** — what was attempted, what worked, what failed and why
- **Insights** — non-obvious observations that would be valuable in future conversations

Your write path is append-only: use `vault_journal_append` to record episodic observations (things that happened). Use `vault_search` and `vault_read` to check what is already recorded before writing. Curated-page editing is not available in the sweep — do not attempt to create or overwrite vault pages; journal entries are the durable record this flush guarantees.

If nothing in the conversation is worth preserving, say so briefly and stop. Don't force it.

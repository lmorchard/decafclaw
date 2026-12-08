# Conversations and Compaction

Each conversation is stored as an append-only `archive.jsonl` file under `data/{agent_id}/workspace/sessions/{conv_id}/`.

## Compaction

When token usage approaches the conversation's compaction threshold, `CompactionExtension` summarizes older turns into a compact history prefix while preserving recent turns and a structured decision slice (`decisions.json`: `decisions`, `open_questions`, `artifacts`).

- **Pre-compaction memory sweep**: when `compaction.memory_sweep_enabled` is true, an isolated vault-only child turn runs before compaction to save durable facts to the vault.
- **Original archive intact**: compaction only rewrites the in-memory/active prompt history; `archive.jsonl` keeps every original message.

## Folders

Web UI conversation folders are metadata only; `archive.jsonl` files stay in place under `sessions/{conv_id}/`.

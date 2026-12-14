# Conversations and Compaction

Each conversation is stored as an append-only `archive.jsonl` file under `data/{agent_id}/workspace/sessions/{conv_id}/`.

## Compaction

When token usage approaches the conversation's compaction threshold, `CompactionExtension` summarizes older turns into a compact history prefix while preserving recent turns and a structured decision slice (`decisions.json`: `decisions`, `open_questions`, `artifacts`).

- **Pre-compaction memory sweep**: when `compaction.memory_sweep_enabled` is true, an isolated child turn runs before compaction and is awaited (bounded by `compaction.memory_sweep_timeout_sec`) so persistence finishes — or records explicit failure telemetry — before the raw turns are summarized away. Its tool surface is restricted to read + append-only persistence (`vault_read`, `vault_search`, `vault_journal_append`); only successful writes count as persistence evidence, and a blocked/errored write logs a warning instead of passing as a silent success. The child gets fresh state, so the parent's prompt-prefix cache boundary is never touched.
- **Original archive intact**: compaction only rewrites the in-memory/active prompt history; `archive.jsonl` keeps every original message.

## Folders

Web UI conversation folders are metadata only; `archive.jsonl` files stay in place under `sessions/{conv_id}/`.

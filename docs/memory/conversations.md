# Conversations and Compaction

Each conversation is stored as an append-only `archive.jsonl` file under `data/{agent_id}/workspace/sessions/{conv_id}/`.

## How it works

Every conversation is an append-only `archive.jsonl` under `data/{agent_id}/workspace/`, with per-conversation sidecar directories for state. `ConversationManager` owns the loops — transports subscribe — and compaction summarizes history while carrying a structured decision slice forward.

## Compaction

When token usage approaches the conversation's compaction threshold, `CompactionExtension` summarizes older turns into a compact history prefix while preserving recent turns and a structured decision slice (`decisions.json`: `decisions`, `open_questions`, `artifacts`).

- **Pre-compaction memory sweep**: when `compaction.memory_sweep_enabled` is true, an isolated child turn runs before compaction and is awaited (bounded by `compaction.memory_sweep_timeout_sec`) so persistence finishes — or records explicit failure telemetry — before the raw turns are summarized away. Its tool surface is restricted to read + append-only persistence (`vault_read`, `vault_search`, `vault_journal_append`); only successful writes count as persistence evidence, and a blocked/errored write logs a warning instead of passing as a silent success. The child gets fresh state, so the parent's prompt-prefix cache boundary is never touched.
- **Original archive intact**: compaction only rewrites the in-memory/active prompt history; `archive.jsonl` keeps every original message.
- **Idle auto-compaction** (opt-in, `compaction.idle_timeout_sec > 0`, #2736): a background sweep compacts conversations that have been quiet past the timeout and exceed the `compaction.idle_min_tokens` / `compaction.idle_min_messages` floors, so returning to an older thread starts fast instead of paying a compaction stall on the next prompt. Conversations with an in-flight turn, a pending confirmation, or a running workflow are skipped; each settled turn is compacted at most once until a new turn settles. See [Context Composer — token budget & compaction gating](../architecture/context-composer.md#token-budget--compaction-gating).

## Folders

Web UI conversation folders are metadata only; `archive.jsonl` files stay in place under `sessions/{conv_id}/`.

## Configuration

History and compaction behavior is configured under the `compaction`, `cleanup`, and `notes` groups — see [Configuration — compaction, cleanup, image_budget, notes](../setup/config.md#compaction-cleanup-image_budget-notes).

## See also

- [Architecture Overview](../architecture/overview.md)
- [Notes](notes.md)
- [Web UI](../interfaces/web-ui.md)
- Tests: [`tests/test_archive.py`](../../tests/test_archive.py), [`tests/test_conversation_manager.py`](../../tests/test_conversation_manager.py), [`tests/test_idle_compaction.py`](../../tests/test_idle_compaction.py)

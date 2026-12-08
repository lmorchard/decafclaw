# Notes (Per-Conversation Scratchpad)

A persistent per-conversation scratchpad for facts that must survive turns and compaction within one conversation without cluttering the cross-conversation [Vault](vault.md) or in-turn checklists.

| Primitive | Scope | Lifetime | Curation |
|---|---|---|---|
| **Checklist** | Per-conversation | In-turn (cleared on finish) | Step-by-step execution loop |
| **Notes** (this) | Per-conversation | Persistent across turns & compactions | Append-only |
| **Vault** | Cross-conversation | Persistent across conversations | Curated pages, journal, user notes |

## Tools

Always-loaded (`critical` priority):
- **`notes_append(text)`** — append a single-line note (newlines collapsed to spaces; truncated to `notes.max_entry_chars`, default 1024).
- **`notes_read(limit=20)`** — read the most recent N notes (useful when scanning older notes beyond the auto-injected delta).

## Auto-inject on turn start

On interactive turns, [`ScratchpadNotesExtension`](../architecture/extensions.md#built-in-default-enabled-extensions) injects unseen notes (`ComposerState.injection_cursors`) as a `WORKING_MEMORY` `<conversation_notes>` block inside `<working_memory>` (not archived; remapped to `user` via `ROLE_REMAP`). Skipped in heartbeat, scheduled, and child-agent modes.

## Storage & Configuration

Stored at `workspace/sessions/{session_id}/{conv_id}/notes.md` (`- {ISO-8601 UTC} — {text}`).

See [Configuration — `notes`](../setup/config.md#compaction-cleanup-image_budget-notes): `enabled` (`true`), `max_entry_chars` (`1024`), `context_max_entries` (`20`), `context_max_chars` (`4096`), `max_total_entries` (`1000`, atomic trim on append). Disable auto-inject while keeping tools via `extensions.scratchpad_notes.enabled: false`.

# Conversation Archive & Compaction

DecafClaw persists every conversation to append-only JSONL archives and summarizes older history when context approaches the configured budget.

## Conversation Archive

```
data/{agent_id}/workspace/sessions/{session_id}/{conv_id}/archive.jsonl
```

For standalone conversations `session_id == conv_id`; delegated children live under their parent's session directory. Legacy pre-#1112 directories under `workspace/conversations/{conv_id}/` remain readable as a fallback. Each line is JSON with `role`, `content`, optional `tool_calls`/`tool_call_id`, and `timestamp`. On restart, history replays from the archive on the next message.

- **Mattermost IDs:** `conv_id` = thread `root_id`, or `channel_id` for top-level posts.

### Forking & dissecting (`POST /api/conversations/{id}/fork`)

Creates an independent conversation from a snapshot up to `message_index` or `message_timestamp`, ending on a complete turn boundary (dropping partial tool exchanges), copying referenced user attachments into the fork's `uploads/`, and setting `custom_title` (`Fork of {title} (turn {N})`). Passing `tool_call_id` + `template: "dissect"` forks at a failed/timed-out tool result with a diagnostic debugging prompt.

### Cancelled & aborted turns

- **Cancelled turns:** `ConversationManager` persists any partial streamed text, then writes a `cancel_marker` row (`[User cancelled this turn...]`) guarded by a write-once latch.
- **Aborted turns (exceptions):** Writes any partial streamed text, a `turn_aborted` row (`[The previous turn failed unexpectedly...]`), and a transcript-only `turn_error` row (hidden from LLM context via `ROLE_REMAP`/`LLM_ROLES`, rendered inline in the Web UI).
- Max-iterations exhaustion (`_finalize_max_iterations`) and the circuit breaker do not write abort markers.

Both `cancel_marker` and `turn_aborted` map to `user` in `ROLE_REMAP` (`context_types.py`) so all providers keep positional order.

### Side questions (ephemeral)

`ConversationManager.run_side_question()` runs an isolated, tool-less explanation turn against a history snapshot without acquiring the turn lock or writing to `archive.jsonl`. `POST .../side-question/spawn` promotes a side exchange into a new standalone conversation citing `conv://<parent_id>`.

## Turn lifecycle

`ConversationManager` emits `turn_complete` **exactly once** per dispatched turn (after bus forwards drain, state persists, and `busy` resets), carrying `reason`: `completed`, `cancelled`, or `failed` (`_turn_settle_outcome`). Confirmation/widget pauses are **not** settles (`busy` remains held).

Event traces (pinned in `tests/test_turn_complete_ordering.py`):
- **Completed:** `user_message → turn_start → llm_start → llm_end → message_complete → turn_complete {reason: "completed"}`
- **Paused/resumed:** `... → confirmation_request` *(still busy)* `→ confirmation_response → llm_start → llm_end → message_complete → turn_complete {reason: "completed"}`
- **Cancelled:** `user_message → turn_start → llm_start → message_complete "[cancelled]" → turn_complete {reason: "cancelled"}`
- **Failed:** `user_message → turn_start → llm_start → error → turn_complete {reason: "failed"}`
- **Follow-up vs. steering:** Busy sends with `steering: true` (Web UI / Mattermost) interrupt via `steer_event` after the current tool batch; omitted/`false` queues behind `turn_complete`.

## Compaction

Triggered when prompt tokens (or pre-flight request estimates in `TurnRunner._run_iteration`) exceed the effective compaction threshold ([Context Composer — Token budget](../architecture/context-composer.md#token-budget--compaction-gating)):

1. Compaction LLM summarizes older turns from the archive and updates the structured [decision slice & file-op ledger](../architecture/context-composer.md#decision-slice--file-op-ledger-through-compaction) (`decisions.json`).
2. In-memory history becomes `[summary message + <decision_slice>] + [recent preserve_turns]` (`preserve_turns` default 2, floored to 1 if needed). `archive.jsonl` stays untouched.
3. Outcomes (`success: true|false`) persist as `role: "compaction"` archive entries and emit `compaction_end` / `COMPACTION_DONE` (shared text via `compaction_display.compaction_notice()`).

### Context meter

`message_complete.context_usage` reports the post-compaction estimate (`ctx.tokens.last_compaction_estimate`) until a subsequent LLM call records real `prompt_tokens`, keeping `usage.prompt_tokens` exact for billing/telemetry. Reloads read persisted `context_usage` from `context.json` against the resolved model context window.

### Configuration & tools

See [Configuration — `compaction`](../setup/config.md#compaction-cleanup-image_budget-notes) (`max_tokens`, `threshold_ratio`, `preserve_turns`, `memory_sweep_enabled`, `decisions_enabled`, `decisions_max_per_category`). Uses `auxiliary_model` (falling back to conversation/default model). Override prompt at `data/{agent_id}/COMPACTION.md`.

Tools: `conversation_compact` (manual compaction) and `conversation_search` (stemmed word overlap + substring across archives).

## Files on disk

Per conversation under `data/{agent_id}/workspace/sessions/{session_id}/{conv_id}/` (see [Data Layout](../setup/data-layout.md#directory-structure)):
- `archive.jsonl` — append-only conversation transcript
- `compacted.jsonl` — compacted working history snapshot
- `decisions.json` — structured decision slice & file-operation ledger
- `context.json` / `last_request.json` — diagnostics and raw request sidecars
- `canvas.json` / `artifacts.json` / `sticky.json` — UI panel sidecars
- `notes.md`, `skills.json`, `skill_data.json`, `mcp_suppression.json`, `vault_grants.json`, `reminders.jsonl`, `workflow.json`, `tool_outputs/`, `uploads/`

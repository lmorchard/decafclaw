# Conversation Archive & Compaction

DecafClaw persists all conversations to disk and compacts them when they grow too long for the LLM's context window.

## Conversation Archive

Every message in every conversation is appended to a JSONL file:

```
data/{agent_id}/workspace/sessions/{session_id}/{conv_id}/archive.jsonl
```

For a standalone conversation the session id is the conversation id itself (the
session directory holds the sidecars directly); delegated child conversations
live under their parent's session.

Each line is a JSON object with `role`, `content`, optional `tool_calls`/`tool_call_id`, and a `timestamp`.

### Conversation IDs

- **Mattermost threads**: `conv_id` = `root_id` (the thread's root post)
- **Mattermost top-level**: `conv_id` = `channel_id`

### Resume on restart

When DecafClaw restarts, it reads the archive for any conversation that receives a new message. The full history is replayed into memory, so the agent picks up where it left off.

### Forking from a message (#1581)

`POST /api/conversations/{id}/fork` copies a conversation's archive up to one
message into a new, independent conversation. This is time-travel snapshot
branching: the fork is an ordinary conversation with no lineage graph and no
split view, so it compacts, renames, and archives like any other.

The body names the anchor as either `message_index` (0-based raw archive
index, inclusive) or `message_timestamp` (the archive timestamp). The web UI
sends the timestamp because rendered rows are merged display rows that do not
map 1:1 onto raw archive lines.

The slice ends at the nearest complete turn boundary at or before the anchor:
an assistant message carrying `tool_calls`, or a `tool` result, is not a safe
ending — the fork would start with an unanswered tool call — so it drops that
partial turn and ends at the preceding user message or plain assistant
message. Metadata records (`model`, `mode`, compaction notices) inside the
slice are copied with the messages, so the fork keeps the source's active
model and mode. `compacted.jsonl` is not copied: the fork replays the sliced
raw transcript as its working history.

Attachment files referenced by the sliced user messages are copied into the
fork's own uploads directory and their recorded paths rewritten, so the fork
stays self-contained even if the source conversation is later deleted. A file
that cannot be resolved keeps its original path instead of failing the fork.

The new archive is written atomically. The source archive is never modified.
The fork inherits the source's folder, and its title is
`Fork of {title} (turn {N})`, marked as a custom title so background
auto-titling leaves it alone. Unarchived in-flight assistant text is not part
of the copy; only archived messages are.

**Dissect a tool failure (#1570).** The same endpoint accepts optional
`tool_call_id`, `instruction`, and `template`. `tool_call_id` anchors the copy
at that recorded tool result — including a stale failure from earlier in the
archive — and keeps the failing call and its error in the child. `template:
"dissect"` titles the child `Dissect: …` and, when `instruction` is omitted,
seeds the default debugging instruction as one user turn. The parent archive is
never modified.

### Cancelled turns

When a user cancels an in-progress agent turn (Ctrl+C in the TUI, the cancel button in the web UI), `ConversationManager` persists:

1. Any partial assistant text that was streamed before the cancel (as an `assistant` row). Omitted if no content streamed.
2. A `cancel_marker` row carrying `CANCEL_MARKER_TEXT`: `"[User cancelled this turn. Do not retry the cancelled request unless they explicitly ask for it again.]"`.

The write happens on **whichever cancel path fires first** — either the `CancelledError` handler when `task.cancel()` propagates an exception, or the normal-completion path when the agent loop observes the cancel cleanly (via `_check_cancelled` at iteration start, or the streaming short-circuit in `_handle_no_tool_calls`). The agent reports the clean-observation via `ConversationManager.note_cancel_observed_by_agent`. A write-once latch (`ConversationState.cancel_marker_written`) makes both entries safe when both fire.

The normal-path write is gated on the agent's explicit `cancel_observed_by_agent` flag rather than the raw `cancel_event` state — so a cancel signal that arrives *after* the agent has already returned a real response doesn't spuriously mark a delivered response as cancelled.

`cancel_marker` is an archive-only role; the [context composer](context-composer.md) remaps it to `user` before sending history to the LLM (matching the `vault_retrieval` / `conversation_notes` pattern, see `ROLE_REMAP`). The marker sits between the cancelled-user-turn and the next user turn at the right position across all providers — Gemini/Vertex collapses `system`-role messages into the top-level `systemInstruction` field, which would lose the positional meaning.

If the agent loop happened to archive a complete assistant message before the cancel propagated, the helper skips its partial write (tracked via `ConversationState.partial_assistant_archived`) so the archive doesn't carry a duplicate body.

### Aborted turns (unexpected exceptions)

When an agent turn aborts via an unexpected exception (issue #517, follow-up to #491), the generic `except Exception` branch in `_TurnLifecycle.run` (dispatched from `_start_turn`) persists the same shape as the cancel marker, with its own role and latch:

1. Any streamed partial assistant text (skipped if the agent loop already archived it, same `partial_assistant_archived` flag as cancel).
2. A `turn_aborted` row carrying `TURN_ABORTED_MARKER_TEXT`: `"[The previous turn failed unexpectedly. Treat the prior request as not fulfilled and wait for the user to clarify.]"`.

The marker text deliberately does not echo the raw exception — that could leak internal state into the LLM-visible history. The write-once latch (`ConversationState.turn_aborted_marker_written`) is independent of `cancel_marker_written`: `CancelledError` is a `BaseException` (not `Exception`) so the two `except` branches never fire on the same turn in practice. Like `cancel_marker`, the composer remaps `turn_aborted` to `user` via `ROLE_REMAP` so the marker reaches the LLM at the right position across all providers.

Alongside the marker, the same branch appends a `turn_error` row (`_write_turn_error_record`) carrying the human-readable failure message (`"Agent turn failed: …"`). This record is transcript-only: `turn_error` is absent from `ROLE_REMAP` and `LLM_ROLES`, so the raw provider error never enters the model context, while the web UI renders it as a persistent inline error that survives reload (issue #2188). The live `error` WebSocket event is tagged `kind: "turn_error"` so clients render the inline widget instead of a transient toast; web history hides a `turn_aborted` row when its paired `turn_error` row follows it, so the transcript shows the error widget rather than the generic aborted banner.

Two adjacent abort paths intentionally do **not** write this marker:

- **Max-iterations exhaustion**: `_finalize_max_iterations` in `agent.py` already archives an `assistant` row with the limit-reached notice. That row is itself a clear LLM-visible closure signal — adding a marker on top would be double-signaling.
- **Circuit breaker**: declines new turns but does not abort a turn mid-flight, so there is no half-archived turn to mark.

### Side questions (ephemeral)

Side questions (#1141) allow users to ask out-of-band explanation questions against a conversation snapshot without interrupting or steering the active turn.

Side questions execute via `ConversationManager.run_side_question()`. They run with an isolated `Context` (with tools stripped, reflection disabled, and vault retrieval skipped), read-only access to the conversation messages up to the current turn, and independent cancellation. They do not acquire the per-conversation lock or modify `state.busy`, and are never written to `archive.jsonl` or compaction history.

A side exchange can be promoted into a regular conversation (#2196): `POST /api/conversations/{conv_id}/side-question/spawn` creates a new top-level conversation seeded with just that exchange — the question as a user message, the answer as an assistant message — preceded by a system note citing the parent conversation (`conv://<parent_id>`). Unlike a fork (#1581), nothing is copied from the parent; cross-conversation read tools exist for pulling in more parent context. The spawn inherits the parent's folder and is selected in the web UI immediately (`spawn_side_question_conversation` in `web/conversation_spawn.py`).

## Turn lifecycle

`ConversationManager` emits `turn_complete` **exactly once** for every dispatched turn — the settle point. It is emitted from the turn runner's `finally` block, after the state is persisted and the busy flag is reset, and before any queued follow-up messages are dispatched. The `reason` field names the outcome:

| `reason` | Meaning |
|---|---|
| `completed` | The agent loop finished normally and the final response was emitted as `message_complete`. |
| `cancelled` | The turn was cancelled before it finished: either the loop raised `CancelledError` (the manager emits `message_complete` with the `[cancelled]` text first) or the agent observed a cancel in-flight and returned cleanly. |
| `failed` | The turn raised an exception (provider error, tool failure that escapes the loop, ...). The manager emits an `error` event first; no `message_complete`. |

The `termination_reason` on the turn result is a `TerminationReason` enum (`media.py`) — `cancelled`, `error`, `max_iterations`, `loop_breaker`, or `skill_activation_failed` — and the settle precedence above is expressed once in `_turn_settle_outcome` (`conversation_manager.py`). A turn that ends with a skill-activation failure (`termination_reason: skill_activation_failed`) also settles with `completed` — the agent loop finished normally and the final response was still emitted as `message_complete`; the denial is carried in-band, not as a distinct settle.

There is no `paused` reason: a pause is **not** a settle. While the turn is paused (a `confirmation_request` prompt awaiting the user — widget-input pauses ride the same infrastructure), the turn keeps running with the busy flag held — no `turn_complete` fires, the activity status stays `waiting`/`busy` — and the turn settles later with `completed`, `cancelled`, or `failed` depending on how it ends after the user responds.

### Event trace per outcome

Ordering between *direct* emits of the manager is stable; bus-forwarded events (`llm_start`, `llm_end`, `reflection_result`, tool activity) are scheduled as forwarding tasks and may interleave with direct emits, but every event published during a turn lands in the per-conversation stream **before** `turn_complete` (the `finally` gathers in-flight forwards first).

**Completed:**

```
user_message -> turn_start -> llm_start -> llm_end -> message_complete -> turn_complete {reason: "completed"}
```

**Paused, then resumed:**

```
user_message -> turn_start -> llm_start -> llm_end -> confirmation_request
   (no turn_complete; the turn is still busy)
confirmation_response -> llm_start -> llm_end -> message_complete -> turn_complete {reason: "completed"}
```

**Cancelled** (while the LLM call is in flight; the cancel unwinds the in-flight LLM call, so `llm_end` never fires):

```
user_message -> turn_start -> llm_start -> message_complete "[cancelled]" -> turn_complete {reason: "cancelled"}
```

(A provider stream that ends gracefully between chunks can race the task cancel and occasionally let `llm_end` fire — it is never guaranteed, so consumers must not rely on it.)

**Failed:**

```
user_message -> turn_start -> llm_start -> error -> turn_complete {reason: "failed"}
```

**Queued follow-up** (a second message arriving while the first turn is still busy): it is held, then dispatched *after* the first turn settles:

```
user_message -> turn_start -> ... -> message_complete -> turn_complete {reason: "completed"}
user_message -> turn_start -> ... -> message_complete -> turn_complete {reason: "completed"}
```

Steering is now the opt-in path: a busy Send steers the running turn only when the caller asks for it. The Web client and the Mattermost adapter mark a Send that arrives while the conversation is busy with `steering: true`, so the message steers the running turn instead of queueing behind it (#1442). The agent stops after the current tool batch — the #145 interruption point — and handles the message in the next turn; a pending confirmation or an in-flight LLM stream still delays that stop. `steering` is optional on the `send` wire message: a caller that omits it, or passes `steering: false`, gets the queued follow-up behavior above. A stale busy read is harmless because `enqueue_turn` only sets `steer_event` when the conversation is still busy; otherwise the message starts a normal turn. The interrupted turn delivers no final text to a watched conversation: each iteration's preamble was already streamed as `text_before_tools` and archived, so repeating them in a final assistant message recapitulated the whole turn (#1798). Unwatched turns (child, heartbeat, scheduled) still return the accumulated preambles, since that result is their only channel.

A consumer may treat a turn as settled — final, cancellable no-ops, safe to start the next interaction — at `turn_complete`, in all cases. The ordering tests in `tests/test_turn_complete_ordering.py` (scripted provider harness) pin these traces for the five outcomes above.

## Compaction

When the conversation grows too large (exceeding the token budget), the agent automatically compacts older messages into a summary.

### How it works

1. Every LLM call records its `prompt_tokens` into the runtime context
2. At the end of each agent turn (any exit path except cancellation), the loop checks the latest `prompt_tokens` against `COMPACTION_MAX_TOKENS`
3. If tokens exceed the threshold, compaction triggers
4. The compaction LLM reads the **archive** (source of truth) and produces a summary
5. In-memory history is replaced with: `[summary message] + [recent turns]`
6. The archive is not modified — it remains the complete record

### Context meter (#1005, #1275)

The sidebar context meter shows how full the active model's context window is: the numerator is the last LLM call's actual prompt (or the post-compaction estimate when no later call recorded usage), and the denominator is the model's resolved context window from `ensure_model_context_window`. `compaction.max_tokens` is only the fallback when no window is known — it is no longer the meter's limit. A successful call on a model with a known window therefore cannot read over 100%, and the live and reload paths use the same basis.

Reload reads the last turn's persisted `context_usage` from the conversation's `context.json` sidecar, so the meter shows the same value it showed live. A conversation with no recorded usage (for example, an archive from before this field existed) falls back to the history-only estimate. Changing the model updates the limit by the next `message_complete` or reload.

To fix this, `compact_history` computes a post-compaction estimate of the rebuilt history (same `estimate_tokens(flatten_messages(history))` the reload path uses, so the meter and a fresh page load agree). On success that figure:

- is recorded as `ctx.tokens.last_compaction_estimate`. It feeds the **in-turn** web meter only — `message_complete` carries it as `context_usage`, so the meter drops below 100% at the end of the compacting turn. It is a one-shot fallback: as soon as a later LLM call in the same turn records real usage, the agent loop clears it and the meter tracks that call's `last_prompt` (the actual post-compaction prompt size) (#1054). If no call succeeds after the compaction (e.g. the reactive-overflow retry also failed), the estimate survives to `message_complete`.
- is published on `compaction_end` as `estimated_tokens_after` (`success: true`).

The WebSocket reload path reads the persisted `context_usage` (written to `context.json` at turn exit) and the same model-window resolver, so a later reload (or a fresh page load) agrees with the live meter. When no usage was recorded, it falls back to the history-only estimate from the persisted compacted sidecar (`read_compacted_history`). The Mattermost post, which renders at compaction time, still reads the pre-compaction `estimated_tokens_before` for its "~N tokens compacted" summary.

`message_complete` carries it as a dedicated `context_usage` field (falling back to the real `last_prompt` when no compaction ran), **separate from `usage.prompt_tokens`** — the latter keeps its honest meaning (the turn's last LLM call) so the per-message "X in / Y out" label and the recorder's turn telemetry are unaffected. The web meter reads `context_usage`, so it drops below 100% after a successful compaction.

`compaction_end` / `COMPACTION_DONE` also carry a `success` flag: when the summarization fails the `finally:` no longer reports a successful compaction, and every consumer that renders a compaction notice — the web store, the Mattermost post, and the terminal — reads a failure notice instead of the misleading `N → N` "compacted". The two Python transports share their wording via `compaction_display.compaction_notice()` (#1053); the web store and TUI keep their own copies and are read against that helper in review.

Compaction outcomes (both success and failure) are persisted to `archive.jsonl` under `role: "compaction"` with structured metadata (`data`: message counts, token estimates, elapsed time, success flag). The web UI reloads compaction notices from the archive and renders them as distinct cards with metric chips, surviving page refreshes and conversation switches (#1094). Compaction records are treated as metadata and excluded from prompt assembly by `ContextComposer`.

### Configuration

Compaction is configured via the `compaction` section in `config.json` or environment variables:

```json
{
  "compaction": {
    "max_tokens": 100000,
    "preserve_turns": 2,
    "model": "",
    "url": "",
    "api_key": "",
    "llm_max_tokens": 0
  }
}
```

| config.json key | Env variable | Default | Description |
|----------------|----------|---------|-------------|
| `max_tokens` | `COMPACTION_MAX_TOKENS` | `100000` | Trigger compaction when prompt exceeds this |
| `preserve_turns` | `COMPACTION_PRESERVE_TURNS` | `2` | Keep this many recent turns intact |
| `llm_max_tokens` | `COMPACTION_LLM_MAX_TOKENS` | `0` (use `max_tokens`) | Compaction LLM's context budget |

Compaction uses the `auxiliary_model` configured in `config.json`, falling back to the active conversation model or `default_model` if unset. (The legacy `url`/`model`/`api_key` fields in the compaction config group are deprecated).

### Custom compaction prompt

Place a `COMPACTION.md` file at `data/{agent_id}/COMPACTION.md` to customize the summarization instructions. If absent, a built-in default is used that preserves key facts, decisions, user preferences, tool results, and open questions.

### Tools

- **`conversation_compact`** — manually trigger compaction without waiting for the token budget to be exceeded
- **`conversation_search`** — search past conversations by stemmed word overlap plus substring, ranked by relevance (across all archived conversations, not just the current one). Stemming means plural/inflected queries match — `"embedding providers"` finds `"embedding provider"`.

## Web UI conversations

The web UI provides conversation management with folders, archiving, and a REST API. See [Web UI](web-ui.md#conversations) for the full details and API reference.

## Files on disk

```
data/{agent_id}/workspace/
  conversations/
    {conv_id}.jsonl          # Append-only archive per conversation
    {conv_id}.context.json   # Context diagnostics sidecar (written each turn)
    {conv_id}.canvas.json    # Canvas widget state sidecar (written on canvas ops)
  embeddings.db              # Semantic search index (includes conversation messages)
```

**Canvas sidecar shape (Phase 4 multi-tab):** `{schema_version: 1, active_tab: "canvas_2" | null, next_tab_id: 3, tabs: [{id, label, widget_type, data}]}`. `next_tab_id` is a monotonic counter — closed tab IDs are never reused. Phase 3 sidecars without `next_tab_id` get the field synthesized on first read. Artifact-backed tabs (#1253, currently `markdown_document`) omit `data` and carry an `artifact_id`; their content lives in the sibling `artifacts.json` (`{schema_version, next_artifact_id, artifacts: {artifact_id: {widget_type, label, data}}}`) and is hydrated back onto the tab on read.

All files are human-readable (JSON/JSONL) and crash-recoverable (append-only writes, atomic folder index updates).

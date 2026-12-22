<!-- DO NOT EDIT — regenerate via 'make gen-message-types' -->
<!-- Source: src/decafclaw/web/message_types.json -->

# WebSocket Message Types

WebSocket message types exchanged between the decafclaw server (`src/decafclaw/web/websocket.py`) and the in-browser client. This page is generated from `src/decafclaw/web/message_types.json` — edit the manifest and run `make gen-message-types` to regenerate.

> **Field types are enforced.** The codegen at `scripts/gen_message_types.py` parses these field-type strings and emits matching TypedDicts (Python) and TypeScript interfaces (`tui/src/types.generated.ts`). Pyright validates every `ws_send` call site against the Python TypedDicts; tsc validates every TUI consumer against the TS interfaces. Drift between this manifest and either typed surface fails `make check-message-types`. Type-string grammar: `string`, `number`, `float`, `boolean`, `object`, `array of string`, `array of object`, `X | Y` unions; trailing `?` marks optional fields.

## Server → Client

### `aside_created`

A new out-of-band aside was raised by the agent after a settled turn (#2150); the margin tray should show it. Asides never enter the conversation history.

**Fields:**

- `aside` — object

### `aside_resolved`

An aside was dismissed, answered, or forked into a dedicated session (#2150); clients should drop or update it in the margin tray.

**Fields:**

- `id` — string
- `status` — string

### `aside_snoozed`

Aside emission was manually snoozed (#2150); clients should reflect the quiet period.

**Fields:**

- `snooze_until` — float

### `background_event`

Background-task lifecycle event surfaced into a conversation timeline (e.g. delegated task started/finished).

**Fields:**

- `conv_id` — string
- `record` — object

### `calendar_changed`

A calendar event was created, updated, snoozed, or cancelled; refresh the Calendar tab.

**Fields:**

- `conv_id` — string
- `event_id` — string?
- `action` — string?

### `canvas_update`

The conversation's canvas state changed; client should re-render the canvas panel.

**Fields:**

- `conv_id` — string
- `kind` — string
- `active_tab` — string | null
- `tab` — object | null
- `closed_tab_id` — string?
- `background` — boolean?

### `chunk`

Streaming text fragment of an in-flight assistant message.

**Fields:**

- `conv_id` — string
- `text` — string?
- `thinking` — string?

### `command_ack`

Acknowledgement that a slash-style user command was received and dispatched.

**Fields:**

- `conv_id` — string
- `command` — string
- `skill` — string?

### `command_list`

The set of user-invokable commands (skill commands plus MCP prompts) the client can offer for autocomplete.

**Fields:**

- `commands` — array of object

### `compaction_done`

Conversation history compaction finished (success or failure); client should reload history. `success` is false when the summarization failed, in which case the conversation is unchanged (#1005).

**Fields:**

- `conv_id` — string
- `success` — boolean
- `before_messages` — number
- `after_messages` — number
- `elapsed_sec` — number?
- `estimated_tokens_before` — number?
- `estimated_tokens_after` — number?
- `history_tokens_before` — number?
- `history_tokens_after` — number?

### `confirm_request`

Server is asking the user to approve or deny a pending action (tool call, end-of-turn gate, widget input).

**Fields:**

- `conv_id` — string
- `confirmation_id` — string
- `action_type` — string
- `tool` — string
- `command` — string
- `suggested_pattern` — string
- `decline_reason` — string?
- `message` — string
- `approve_label` — string
- `deny_label` — string
- `tool_call_id` — string
- `action_data` — object
- `timeout` — number?
- `timestamp` — string?

### `confirmation_response`

Replay of a prior confirmation response, forwarded to all tabs so non-originating tabs clear the widget. `timed_out` marks a denial the server synthesized when its own deadline expired, so a client can tell a timeout from a human decision (issue #1675).

**Fields:**

- `conv_id` — string
- `confirmation_id` — string
- `approved` — boolean
- `data` — object?
- `timed_out` — boolean?

### `conv_history`

Page of historical messages for a conversation.

**Fields:**

- `conv_id` — string
- `messages` — array of object
- `has_more` — boolean
- `context_limit` — number
- `read_only` — boolean?
- `estimated_tokens` — number?
- `context_usage` — number?
- `active_model` — string?
- `available_models` — array of string?
- `model_groups` — array of object?
- `default_model` — string?
- `thinking_level` — string?
- `model_capabilities` — object?
- `turn_active` — boolean?
- `pending_confirmation` — object?

### `conv_renamed`

A conversation's sidebar title was updated in the background by the periodic auto-titling task (#1072); update the tab in place.

**Fields:**

- `conv_id` — string
- `title` — string
- `updated_at` — string

### `conv_selected`

Confirmation that a select_conv subscribed this socket to the named conversation. May include initial conversation state. `folder`/`section` name the conversation's sidebar home so the client can navigate to its parent folder on selection (#2358): `section` is '' (active), '_archived', or '_system'; `folder` is the assigned folder path ('' = top level) or the system type folder.

**Fields:**

- `conv_id` — string
- `title` — string?
- `read_only` — boolean?
- `pending_confirmation` — object?
- `folder` — string?
- `section` — string?

### `conversation_status`

Activity status of a conversation changed (busy, waiting, finished, or idle).

**Fields:**

- `conv_id` — string
- `status` — string

### `conversation_truncated`

The conversation archive was truncated in place by an edit-and-resend (#2735): the anchored user message and every later turn were removed, and the revised text was enqueued as a normal turn. Clients viewing this conversation should clear the transcript and reload history from the truncated archive; `notice` carries the safety notice that earlier tool/file side effects remain on disk.

**Fields:**

- `conv_id` — string
- `notice` — string?

### `error`

Generic error surfaced to the client (bad request, unknown conversation, internal error). `kind` discriminates the error class: `turn_error` marks a failed agent turn, which clients render as a persistent inline error in the conversation instead of a transient toast (#2188).

**Fields:**

- `message` — string
- `conv_id` — string?
- `kind` — string?

### `message_complete`

Final form of an assistant message after streaming completed (or when replayed from history). `context_usage` is the context meter's value: the post-compaction estimate when this turn compacted and no later LLM call recorded usage, else the turn's last LLM prompt size (#1005, #1054). `last_call` (#2253) carries the turn's last LLM call performance as `{ ttft_ms, completion_tps, model, fallback }`: `ttft_ms` is null for non-streaming calls, `completion_tps` is null when no completion tokens were reported, and `fallback` (#2737) is true when `model` answered through an ordered fallback chain instead of the conversation's requested model. `citations` (#2255) carries grounded-answer sources as `[{ uri, title }]` when the model ran Google Search grounding. A suppressed cross-session wake is still forwarded for live visibility (#2744): `suppress_user_message` marks the silent-wake status row and `source` / `source_conv_id` / `source_title` give it the same sender attribution the replay path attaches (#2286).

**Fields:**

- `conv_id` — string
- `text` — string
- `thinking` — string?
- `role` — string?
- `final` — boolean?
- `usage` — object?
- `context_usage` — number?
- `context_limit` — number?
- `provenance` — object?
- `last_call` — object?
- `citations` — array of object?
- `suppress_user_message` — boolean?
- `source` — string?
- `source_conv_id` — string?
- `source_title` — string?

### `model_changed`

The active model for a conversation changed (echoed back to all subscribers of that conversation). `thinking_level` carries the override that survives the switch (cleared to '' when the new model cannot honor it); `model_capabilities` maps each selectable model to `{ reasoning, thinking_levels }` so capability-aware UIs can refresh their pickers (#2319).

**Fields:**

- `conv_id` — string
- `model` — string
- `thinking_level` — string?
- `model_capabilities` — object?

### `models_available`

List of model identifiers the user can select in the UI, optionally grouped by provider for the conversation model picker. `model_capabilities` maps each selectable model to `{ reasoning: bool|null, thinking_levels: string[] }` — `reasoning` false hides thinking controls, a non-empty `thinking_levels` enumerates the accepted levels, null/empty means best-effort standard ladder (#2319).

**Fields:**

- `available_models` — array of string
- `model_groups` — array of object?
- `default_model` — string
- `model_capabilities` — object?

### `notification_created`

A new notification was added to the user's inbox (push from notification subsystem).

**Fields:**

- `record` — object
- `unread_count` — number

### `notification_read`

A notification was marked read (push from notification subsystem).

**Fields:**

- `ids` — array of string
- `unread_count` — number

### `recovery_decision`

Bounded recovery policy outcome after a recoverable LLM failure: retry / continue / stop, with phase and retry-budget state (#1144).

**Fields:**

- `conv_id` — string
- `action` — string
- `phase` — string
- `committed_output` — boolean
- `retry_exhausted` — boolean

### `reflection_result`

Output of the post-turn reflection step for a conversation.

**Fields:**

- `conv_id` — string
- `passed` — boolean
- `critique` — string
- `retry_number` — number
- `raw_response` — string
- `error` — string

### `reply_style_changed`

The per-conversation reply style preference changed (#1284). `reply_style` is '' for Default (no style shaping) or 'voice' for the spoken profile (concise replies, verbal tool cover). Persisted across turns; restored onto the turn context for USER/WAKE turns.

**Fields:**

- `conv_id` — string
- `reply_style` — string

### `session_note`

A passive session note landed in this conversation's transcript without a wake turn (#2213). Emitted only by session_send(mode="note") so a subscribed tab can show the peer message immediately instead of waiting for a history reload; the note is already archived and appears as a session_note-sourced row.

**Fields:**

- `conv_id` — string
- `content` — string
- `source_conv_id` — string
- `source_title` — string
- `cross_session` — boolean
- `timestamp` — string

### `shell_approval`

Narrative about an LLM auto-approval of a shell command.

**Fields:**

- `conv_id` — string
- `command` — string
- `risk` — string
- `reason` — string
- `approved` — boolean

### `sticky_clear`

The conversation's sticky slot was cleared.

**Fields:**

- `conv_id` — string

### `sticky_set`

A widget was pinned into the conversation's sticky slot.

**Fields:**

- `conv_id` — string
- `widget_type` — string
- `data` — object

### `stream_state`

Accumulated text and thinking for the current unarchived assistant segment, sent after a full history load so a client that switched away mid-turn can rebuild its streaming buffer (#1439). Empty when no turn is active.

**Fields:**

- `conv_id` — string
- `text` — string
- `thinking` — string

### `switch_conversation`

Instructs the client (web UI, voice companion, mobile app) to redirect its active conversation view to another conversation.

**Fields:**

- `conv_id` — string
- `target_conv_id` — string
- `title` — string
- `reason` — string

### `thinking_level_changed`

The per-conversation thinking/reasoning level override changed (#2319). `thinking_level` is '' for Default (no override — the model config's `reasoning_effort` or the provider's native default applies); otherwise one of the standard effort levels. `model_capabilities` optionally carries the refreshed capability map.

**Fields:**

- `conv_id` — string
- `thinking_level` — string
- `model_capabilities` — object?

### `tool_end`

Final result of a tool call. Replaces the in-flight tool_status with terminal state. `is_error` and `timed_out` are structured outcome tags so clients render failures without parsing result_text; `timeout_sec` is the watchdog limit that fired. `media` carries serializable render descriptors for files the tool saved in place (type/filename/content_type/path/size), never raw bytes.

**Fields:**

- `conv_id` — string
- `tool` — string
- `tool_call_id` — string
- `result_text` — string
- `display_short_text` — string?
- `widget` — object?
- `is_error` — boolean?
- `timed_out` — boolean?
- `timeout_sec` — number?
- `details` — object?
- `links` — array of object?
- `media` — array of object?

### `tool_start`

Tool call has begun execution.

**Fields:**

- `conv_id` — string
- `tool` — string
- `tool_call_id` — string
- `command` — string?

### `tool_status`

Mid-flight progress update from a running tool.

**Fields:**

- `conv_id` — string
- `tool` — string
- `tool_call_id` — string
- `message` — string

### `turn_complete`

An agent turn finished (success, error, or cancellation). `reason` names the settle outcome: `completed`, `cancelled`, or `failed`. A pause for confirmation or widget input is not an outcome — the turn is still in flight and no turn_complete is emitted until the pause resolves. Optional on the wire: older servers omit it.

**Fields:**

- `conv_id` — string
- `reason` — string?

### `turn_provenance`

Passive context provenance for the active turn (recalled facts, journal entries, vault pages, scratchpad notes), emitted when prompt composition settles. The client holds the capsules until the assistant message starts streaming, then attaches them to that message (#1563).

**Fields:**

- `conv_id` — string
- `provenance` — object

### `turn_start`

An agent turn has started; clients should clear any draft and show in-flight UI.

**Fields:**

- `conv_id` — string

### `user_message`

Echo of a user-authored message to all subscribers of the conversation (used for multi-tab sync). Carries the same attachment metadata as the archived user row so clients can render uploads without waiting for a history reload.

**Fields:**

- `conv_id` — string
- `text` — string
- `attachments` — array of object?

### `vault_changed`

A vault page or folder was created, edited, deleted, renamed, or moved. Clients showing vault content should re-fetch.

**Fields:**

- `path` — string
- `kind` — string

## Client → Server

### `cancel_turn`

Request cancellation of the conversation's in-flight agent turn.

**Fields:**

- `conv_id` — string

### `confirm_response`

User's decision on a pending confirm_request.

**Fields:**

- `conv_id` — string
- `confirmation_id` — string
- `approved` — boolean
- `always` — boolean
- `feedback` — string?
- `data` — object?

### `edit_message`

Edit-and-resend a user message in place (#2735): the server truncates the archive back to before the anchored user message — allowed only when the conversation is idle, the anchor resolves to a user row, and the anchor sits outside any compaction boundary — then enqueues `text` as a normal turn, preserving the original message's attachment references. Refusals arrive as `error` frames with `kind: "edit_rejected"` and leave the archive unchanged.

**Fields:**

- `conv_id` — string
- `message_timestamp` — string
- `text` — string

### `list_commands`

Ask the server for the current user-invokable command list (drives the composer's autocomplete menu).

(No payload fields.)

### `load_history`

Request a page of historical messages for a conversation.

**Fields:**

- `conv_id` — string
- `limit` — number
- `before` — string | null

### `select_conv`

Subscribe this socket to a conversation's event stream.

**Fields:**

- `conv_id` — string

### `send`

Send a user message (and/or attachments) to the conversation.

**Fields:**

- `conv_id` — string
- `text` — string
- `attachments` — array of object
- `steering` — boolean?

### `set_effort`

Deprecated backward-compat alias for set_model used by older web clients.

**Fields:**

- `conv_id` — string
- `model` — string

### `set_model`

Change the active model for a conversation.

**Fields:**

- `conv_id` — string
- `model` — string

### `set_reply_style`

Set (or clear, with an empty `reply_style` or `default`) the per-conversation reply style preference (#1284). 'voice' asks for concise spoken replies and verbal cover during slow tool calls; the `voice_style` extension injects the guidance as a HEAD system message. Persisted across turns; restored onto the turn context for USER/WAKE turns.

**Fields:**

- `conv_id` — string
- `reply_style` — string

### `set_thinking_level`

Set (or clear, with an empty `thinking_level`) the per-conversation thinking/reasoning level override (#2319). Validated server-side against the active model's reasoning capability: rejected when the model does not reason or when it enumerates thinking levels and the requested one is not among them. Persisted across turns; wins over the model config's `reasoning_effort`.

**Fields:**

- `conv_id` — string
- `thinking_level` — string

### `widget_response`

Submission of an interactive widget input.

**Fields:**

- `conv_id` — string
- `confirmation_id` — string
- `data` — object

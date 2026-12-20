# In-loop steering: design memo (#2665 spike findings)

Spike deliverable for #2665 — "truly interruptible non-turn-by-turn chat and
in-loop steering". Read-only investigation at base `9a63e778`; all code
references below were verified in the worktree. No production code changes
under this spike (stop-loss); `cancel_turn` hard-stop semantics stay intact.

## Problem

Mid-turn steering (`steering=True`) behaves like "finish what you're doing,
tear down the turn, start a fresh turn" rather than true in-loop interruption.
Four concrete seams:

1. **LLM streams and retry sleeps ignore `steer_event`.** `cancel_event` is
   plumbed into provider streaming (`llm/providers/openai_compat.py`,
   `openai_responses.py`, `vertex.py`) and `llm/retry.py::cancellable_sleep`,
   so Stop cancels immediately. `steer_event` is checked nowhere during
   streaming or backoff — only inside `execute_tool_calls()`
   (`tool_execution.py:741-756`) and after the tool batch
   (`agent.py:1266`). A steer sent while the model generates (20–40 s+ on
   long replies or local `portia` models) or while retrying sits
   unacknowledged until completion + tool batch finish.
2. **`INTERRUPTIBLE_TOOLS` is effectively empty.**
   `INTERRUPTIBLE_TOOLS = frozenset({"wait"})` (`tool_execution.py:57`).
   Long-running `shell`, `web_search`, `tabstack_*`, or `delegate_task` calls
   run to completion before steering takes effect.
3. **Steering aborts the active turn instead of steering inside the loop.**
   `agent.py:1266-1268` observes `steer_event.is_set()` and returns
   `_Final(result=self._steering_interrupt_result())` (`agent.py:1671`),
   which ends the turn (`turn_complete`, `ON_TURN_SETTLE`, compaction) and
   relies on `ConversationManager._drain_pending()`
   (`conversation_manager.py:2929`) to start a **brand-new turn** from
   `inbox.jsonl`. That re-runs `PRE_COMPOSE` from scratch, discards
   ephemeral in-turn state (scoped reminders, loop-breaker diagnostics,
   activated skill bodies), and flashes `turn_complete` → `turn_start`.
4. **Live Web UI order diverges from archived order.**
   `conversation-store.js:1175-1186`: a send while busy optimistically pushes
   `userMsg`, clears streaming text and tool status *immediately*, even
   though the server keeps emitting `text_before_tools` and archiving tool
   messages before `_drain_pending()` archives the queued user message. Live
   chat order therefore disagrees with reload order from `archive.jsonl`.

## Current mechanics (verified trace)

- **Transports decide `steering` at send time.** Mattermost:
  `steering = conv_state.busy` (`mattermost.py:563-576`). Web: the client
  sets `wsMsg.steering = true` when it was busy
  (`conversation-store.js:1175-1186`); the server reads it in `_handle_send`
  (`web/websocket.py:679`) and flushes the in-flight assistant chunks as
  `STREAM_STATE` (`websocket.py:660-671`).
- **Manager sets a flag, queues the payload.** Busy + `metadata.steering` →
  `state.steer_event.set()` (`conversation_manager.py:1216-1224`, set-once
  per turn — the event is created fresh in `_start_turn`,
  `conversation_manager.py:2564`); the message text is persisted to
  `inbox.jsonl` via `_append_inbox` (`conversation_manager.py:1237-1257`)
  for crash recovery. `ctx.steer_event` / `ctx.cancelled` are wired per turn
  (`conversation_manager.py:2697-2698, 2716-2717`).
- **Tool batch has a steer watcher.** `execute_tool_calls`
  (`tool_execution.py:677`) runs `_steer_watcher`, which on `steer_event`
  cancels in-flight tasks whose tool is in `INTERRUPTIBLE_TOOLS` and marks
  them `steered`; cancelled/skipped calls get placeholder content
  (`[interrupted by steering message]` / `[skipped: interrupted by steering
  message]`, `tool_execution.py:792-829`). Non-interruptible calls run to
  completion.
- **Loop exits on the flag.** After the tool batch, `agent.py:1266` checks
  `steer_event.is_set()` and ends the turn with empty text for watched turns
  (`_steering_interrupt_result`, `agent.py:1671-1684` — empty join avoids the
  #1798 recap bubble). `_drain_pending` then pops contiguous USER entries
  from the inbox and starts a new turn.

The flag-with-no-payload design is the root shape: `steer_event` is a
set-once-per-turn signal, so the loop *must* exit on it (there is no way to
consume a second steer), and the payload necessarily rides the inbox into a
new turn.

## Scope 1 — In-loop steering drain (vs. turn teardown)

**Goal:** the running `AgentLoop` consumes queued steering USER messages at
the true causal boundary between iterations, appending them to
`self.history` / `self.messages` / `archive.jsonl` without tearing down the
turn or re-running `PRE_COMPOSE`.

**Design.** Keep `inbox.jsonl` as the durable queue (crash recovery, restart
deferral, and the `_drain_pending` lock discipline stay exactly as today).
Add a drain callback installed on `ctx` by `ConversationManager._start_turn`
(next to where `ctx.steer_event`/`ctx.cancelled` are wired,
`conversation_manager.py:2697-2717`):

- `ctx.drain_steers() -> list[dict]` pops contiguous USER entries from the
  inbox **under `state.lock`** (same pop-and-dispatch race guard as
  `_drain_pending`, issue #440) and returns their payloads. The loop then
  appends each as `{"role": "user", "content": ...}` to `self.history`,
  `self.messages`, and archives it via the existing `_archive` helper.
- **Causal boundary:** drain happens after tool results are appended and
  before the next LLM call — i.e. `agent.py:1266` becomes
  "drain steers → `_Continue`" instead of `_Final`. Ordering the model sees:
  `[tool results…, steer user message…, next assistant/tool messages…]`.
- **No iteration-budget charge:** draining is not an LLM call; the next
  iteration's LLM call consumes budget naturally.
- **Prompt-cache stability:** appending user messages at the tail preserves
  the request prefix (CLAUDE.md cache-stability rule) — no prefix reset, no
  cache loss. This is strictly cheaper than today's fresh `PRE_COMPOSE`.
- **Edge detection:** because `steer_event` is set-once-per-turn
  (`enqueue_turn` only sets it when not already set,
  `conversation_manager.py:1220-1224`), the loop must consume it: drain
  **until quiescent** — `clear()`, recheck `is_set()`, drain again — so a
  steer arriving between the pop and the clear is caught by the recheck
  instead of being swallowed. A steer arriving after the quiescent drain is
  harmless: it sits in the inbox for the next boundary (or is picked up by
  mid-stream yield, Scope 2).
- **Crash window:** archive-then-pop keeps the existing exposure — a crash
  between archive append and inbox pop replays the steer as a new turn after
  restart (duplicate); pop-before-archive loses it. Preserve today's
  ordering discipline; do not widen the window.
- **Turn bookkeeping:** `turn_initial_history_len` stays at the original
  turn start, so ON_TURN_SETTLE's transcript slice includes steer messages —
  correct, they are part of this turn. Scoped reminders (`_inject_scoped_
  reminders`, `agent.py:1263`) and loop-breaker diagnostics survive because
  the ephemeral state is never discarded.
- **Scope guard:** in-loop drain applies only to watched interactive turns
  (the same predicate as `_steering_interrupt_result`: not child, not
  `UNWATCHED_TASK_MODES`). Unattended/scheduled/child turns never receive
  steers today and stay that way.
- **`_steering_interrupt_result` becomes dead for the steer path** once
  drain lands; remove it in the same PR (no deprecated compat, per
  CLAUDE.md).

**`turn_on_new_message` semantics** (`config_types.py:548`, currently
`"queue" | "cancel"`):

- `queue` (today's default): busy send queues a **new turn** after the
  current one. Unchanged.
- `cancel`: hard-cancel the current turn, then a new turn. Unchanged — the
  stop-loss keeps `cancel_turn` / `cancel_marker` semantics intact.
- `steer` (new): busy USER sends set `steer_event` and are drained **in-loop**
  (this memo's design). Transport `steering` flags keep working as the
  per-send trigger regardless of mode, so `steer` mode only changes what
  happens to a send that arrives *without* an explicit steer intent when
  busy: it steers instead of queueing. Default stays `queue` until the
  behavior is proven live; a per-conversation override can follow.

## Scope 2 — Mid-stream steer yield

**Goal:** a steer sent while the model is generating or backing off yields
cleanly mid-stream — preserving non-tool partial text or cleanly rejecting
incomplete `tool_calls` — without treating the send as a full cancellation.

**Design — reuse the existing abort machinery; do not invent a parallel
path.** The providers already have exactly the primitives needed:

- `run_with_retries` (`llm/retry.py:55`) preserves accumulated output on a
  non-retryable stream error via `has_output(state)` +
  `on_partial_error(state)`; both streaming providers implement
  `on_partial_error=_mark_interrupted` (`openai_compat.py:598`,
  `openai_responses.py:242`), and `llm/stream_guard.py:71,91` already
  produces `finish_reason="interrupted"` responses. `agent.py:1220-1248`
  already **rejects tool calls** with `finish_reason in ("error",
  "interrupted")` using a reissue error message.
- Pass `steer_event` alongside `cancel_event` into `run_with_retries` and
  the SSE consumption loops (`openai_compat.py:627-631`,
  `vertex.py:368-372`, `openai_responses.py:213-217` watcher):
  - **During SSE consumption:** when `steer_event` is set, abort the stream
    through the same non-retryable path the repetition guard uses
    (`StreamRepetitionAbort`-style internal exception). If output exists,
    `has_output` keeps the partial text and `_mark_interrupted` stamps
    `finish_reason="interrupted"`; incomplete `tool_calls` deltas are
    rejected by the existing `agent.py:1220` path. If no output exists yet,
    return empty content with `finish_reason="interrupted"` and `tool_calls=
    None`.
    - **Empty-retry interaction (must pin down in implementation):**
      `_handle_no_tool_calls` counts empty responses toward
      `empty_retries`; a steer-yielded empty response must not burn that
      budget. Check `steer_event` (or the drained-steer state) before
      applying the empty-retry penalty.
  - **During retry backoff:** extend `cancellable_sleep`
    (`llm/retry.py:42`) with an optional `steer_event`; a steer wake
    aborts the sleep and yields (same interrupted path) instead of sleeping
    out the backoff. Cancel keeps its current behavior.
- **Invariant:** steer never sets `cancel_marker` and never archives a
  cancel notice; `cancel_turn` remains the only hard stop. The steer-yield
  path is observable as `finish_reason="interrupted"` with the steer text
  arriving as a user message at the next drain — the model is re-prompted by
  the user's steer, not by a synthetic notice.

**Risks.** Streaming tool-call deltas: aborting mid tool-call leaves
incomplete JSON arguments — handled by rejection, not by trying to complete
them. Chunk delivery semantics: the abort travels through the chunk
consumer, so `on_chunk` forwarding (and TTFT tracking,
`agent.py:441-455`) is unchanged.

## Scope 3 — Cooperative tool interruption / handoff

**Goal:** steering takes effect during long tools, not only pure waits.

**Design — replace the hardcoded set with a per-call steer policy**, mirroring
the existing execution-policy resolution (`_resolve_execution_policy`,
`tool_execution.py:689-698`, issue #1124):

- `wait`: `cancel` — today's behavior, unchanged (`tool_execution.py:744-756`).
- `shell` (`tool_shell`): `handoff`. The #1136 machinery already exists:
  `_execute_command_with_handoff` (`tools/shell_tools.py:3493`) starts the
  command through the background job manager, waits
  `asyncio.wait_for(job.process.wait(), timeout=budget)`, and on
  `TimeoutError` clears `job.foreground` so the reader finalizes exactly
  once and the completion notification/wake fires. A steer-aware wait uses
  `asyncio.wait(FIRST_COMPLETED)` over `[job.process.wait(),
  steer_event.wait()]`; on steer-first, take the *same* handoff branch
  (claim released, background lifetime clock starts at handoff) and return
  the job handle as the tool result with an explicit note ("handed off to
  background; a notification will arrive when it exits"). The model-facing
  shape is already known from budget-expiry handoffs (#1136), so prompt
  behavior is not new. Cancel before handoff still kills the process
  (`shell_tools.py:3502-3503` docstring contract).
- `delegate_task` and HTTP research tools (`web_search`, `tabstack_*`):
  **run to completion.** They are request/response calls bounded by
  `TOOL_TIMEOUT_SEC` (180 s default); cancelling mid-request loses the
  result and produces confusing errors. Detaching `delegate_task` (a child
  with its own loop and notification path) is a separate product decision —
  only pursue it if live evidence shows pain; do not bundle it here.
- **Partial batches:** when steer cancels/hands off some calls, completed
  calls keep real results; steered calls get their placeholder/handle text
  (`tool_execution.py:792-829` already shapes this). With Scope 1's
  in-loop drain, the steer user message then lands *after* those tool
  results — the model sees results + steer together in causal order.
- The steer watcher stays in `execute_tool_calls`; only the
  cancel-vs-handoff decision becomes policy-driven. `INTERRUPTIBLE_TOOLS`
  disappears with the policy resolver (no deprecated alias).

## Scope 4 — Non-turn-by-turn UI & transcript parity

**Goal:** optimistic user interjections, streaming bubbles, and
`archive.jsonl` persistence stay causally consistent across live view and
page reload.

**Findings.** The server already does the right thing on a busy send: it
flushes the in-flight assistant chunks as `STREAM_STATE`
(`web/websocket.py:660-671`, backed by `current_iteration_assistant_chunks`,
`conversation_manager.py:619, 2755-2770`). The client's
`clearStreamingText()` + `clearToolStatus()` on optimistic send
(`conversation-store.js:1182-1183`) is therefore both redundant (the server
re-sends the text) and harmful (it destroys live context and makes the
optimistic user row jump ahead of tool messages the server is still
emitting/archiving).

**Design.**

- **Client:** on busy send, keep the optimistic echo (latency UX) but stop
  clearing streaming text and tool status. The streaming bubble belongs to
  the in-flight iteration; the steer message stacks below it. The
  Send/Stop merge from #1666 gets simpler, not harder: busy Send always
  steers in-loop (no turn boundary to wait for), Stop stays hard cancel.
- **Server:** with Scope 1, the steer message is archived at drain time —
  its causal "now" — and flows to clients through the normal
  archive/stream path. Add a lightweight `steer_ack` WS frame (or extend an
  existing echo) carrying the archived row's identity so the client can
  reconcile its optimistic row (replace placeholder on ack) instead of
  guessing by text/timestamp proximity. Wire types go in
  `web/message_types.json` + `make gen-message-types` (CLAUDE.md rule).
- **Reload parity:** `archive.jsonl` order is the single source of truth;
  the optimistic echo is a placeholder replaced on ack/reload. Live order
  and reload order converge because both follow server archive order.
- **Mattermost:** `steering = conv_state.busy` at send time
  (`mattermost.py:563-564`) is already the right shape and needs no change;
  in-loop steering removes the `turn_complete` → `turn_start` flash and the
  recap-bubble risk class (#1798) because there is no new turn boundary.
- **`chat-input.js` / `chat-message.js`:** no structural changes required;
  the busy-send path in `conversation-store.js` is the only client edit
  (stop clearing) plus ack reconciliation.

## Recommended implementation issues

Each is independently implementable, testable, and reviewable. Suggested
order (1 → 2 → 3 → 4; 4's server half depends on 1, its client half does
not):

1. **`feat(core): drain queued steering messages in-loop at iteration
   boundaries`** — `ctx.drain_steers()` installed by
   `ConversationManager._start_turn`; `agent.py:1266` drains + `_Continue`
   instead of `_Final`; inbox pop under `state.lock`; `steer_event.clear()`
   after each round; remove `_steering_interrupt_result`; add
   `turn_on_new_message: "steer"` mode (default stays `queue`).
   *Verify:* unit tests — busy turn + steer yields exactly one
   `turn_complete`; steer text archived between tool results and the next
   assistant message; inbox empty afterward (restart does not re-run it);
   no `turn_start` flash; steer after drain re-triggers; `queue`/`cancel`
   modes unchanged.
2. **`feat(llm): yield LLM stream and retry backoff on steer_event`** —
   `steer_event` plumbed into `run_with_retries` / `cancellable_sleep` /
   provider SSE loops; abort reuses the `has_output`/`on_partial_error`
   path; empty-output steer yields must not burn `empty_retries`.
   *Verify:* mocked-SSE tests — steer mid-stream keeps partial text,
   rejects incomplete `tool_calls`, wakes backoff immediately; cancel path
   byte-identical (cancel marker still archived); scripted-provider
   end-to-end (`make ephemeral-test`) unaffected.
3. **`feat(tools): cooperative steer policy — shell handoff on steer`** —
   per-call steer policy resolver replaces `INTERRUPTIBLE_TOOLS`;
   steer-aware foreground wait in `_execute_command_with_handoff` hands the
   live process to the background manager (reusing #1136's finalize-once
   discipline); `wait` cancel behavior unchanged.
   *Verify:* steer during a foreground shell returns a job handle; the job
   completes with exactly one notification/wake; `wait` interruption tests
   unchanged; non-policy tools run to completion.
4. **`feat(web): steer parity — no streaming clear, ack-reconciled echo`** —
   remove `clearStreamingText`/`clearToolStatus` from the busy-send path;
   add `steer_ack` wire type + reconciliation of the optimistic row; browser
   scenario asserting live order == reload order.
   *Verify:* `make test-browser` scenario for busy-send ordering; JS unit
   tests for the optimistic path; `make check-message-types` green.

## Non-goals / stop-loss

- No production code changes under this spike; this memo is the deliverable.
- `cancel_turn` hard-stop semantics (`cancel_marker`, partial-assistant
  archival) are untouched.
- No detaching of `delegate_task` children; no cancellation of HTTP
  research tools.
- Default `turn_on_new_message` stays `queue`; `steer` mode ships behind the
  existing config key and is not made default without live proof.
# Channel-Independent Sessions (Design Spike)

Status: design spike for #1276 — no runtime code changes in this document's PR.
Confirmed decisions (2026-11-16): **Option B** (bidirectional thread binding) and
**Option A** (spike first, then an epic of implementation issues).

## How it works

The design keeps transports thin: `ConversationManager` owns every agent loop and accepts turns via `enqueue_turn(kind=...)`, while transports subscribe through `manager.subscribe(conv_id, callback)`. Per-conversation state lives in sidecar directories, confirmations are persisted messages any transport can answer, and user commands route through the manager so every client sees the same state. This is a design spike for #1276 — no runtime code changes in this document's PR.

## Problem

Conversation identity is transport-derived:

- Mattermost: `conv_id = root_id or channel_id` — a thread's root post id *is* the
  conversation key ([`mattermost.py`](../../src/decafclaw/mattermost.py),
  `_conv_id_for_msg`).
- Web UI: `conv_id = web-{user_id}-{uuid8}` minted by `ConversationIndex.create`
  and stored in `agent_path/web_conversations.json`
  ([`web/conversations.py`](../../src/decafclaw/web/conversations.py)).

Because the key and the delivery address are the same thing, a session cannot outlive
the transport that created it. A Web UI session cannot receive Mattermost alerts or
confirmations without restarting or moving context into a Mattermost thread; a
Mattermost thread cannot be continued from the Web UI.

## Goals

1. A session (a `conv_id` and its `ConversationState`) is addressable from any bound
   transport: start in the Web UI, bind a Mattermost thread, keep switching.
2. Background wakes, notifications, and confirmation requests for a session reach the
   user on whichever surface they are using.
3. Zero regression for unbound conversations: today's identity rules remain the
   fallback for every thread/channel without a binding.

Non-goals (v1): multi-user ownership mapping between Mattermost accounts and web
usernames, agent-initiated binding, cross-process binding coordination (one agent
process owns all bindings in memory), binding of child conversations (children are
addressed through their parent session).

## Key insight: the manager is already transport-agnostic

`ConversationManager` keys everything by `conv_id` and fans events out to
per-conversation subscribers (`subscribe`/`emit`, see
[overview](overview.md)). Transports are thin adapters that subscribe through the
manager — never the global bus. Nothing in the turn engine cares whether a message
arrived from a WebSocket or a Mattermost webhook. The binding problem is therefore
purely an **addressing** problem with two directions:

- **Inbound**: an incoming Mattermost post carries `channel_id`/`root_id` — which
  `conv_id` does it belong to?
- **Outbound**: a wake/notification/confirmation event for a `conv_id` — which
  transport addresses should render it?

Bindings answer both without touching the turn engine.

## 1. Data model and sidecars

### TransportBinding

```python
@dataclass
class TransportBinding:
    conv_id: str          # canonical conversation, e.g. "web-alice-a1b2c3d4"
    transport: str        # "mattermost" (v1); extensible to "web", "terminal"
    channel_id: str       # Mattermost channel
    root_id: str = ""     # thread root post id; "" = channel top-level
    bound_at: str = ""    # ISO timestamp
    bound_by: str = ""    # Mattermost user id of the binder
    source: str = "manual"  # manual | notification-escalation (follow-up)
```

### Storage: admin path, not the workspace

The issue suggests storing bindings inside the session layout
(`sessions/{session_id}/{conv_id}/`). That layout lives under `workspace_path`,
which is **agent-writable** — a binding written there could be forged by workspace
file tools to redirect a session's confirmation cards or alerts to an arbitrary
channel. The project already settled this exact trust question for every
capability-granting sidecar: `scheduled_wakes` (#1119), `restart_wakes` (#1554),
`file_watches` (#1560), and `calendar` (#1896) all live under `config.agent_path`,
outside the writable workspace. Bindings grant delivery capability, so they follow
the same precedent:

```
data/{agent_id}/transport_bindings/{conv_id}.json   # one file per conversation
```

Each file holds `{"bindings": [TransportBinding, ...]}` (a list, so one
conversation may later carry several addresses, e.g. a DM plus a channel thread).
Writes go only through the registry API from user-initiated commands — never via
file tools. Deletes remove the file; an empty list is treated as unbound.

### Registry

A `TransportBindingRegistry` (new module `transport_bindings.py`) keeps two
in-memory indexes loaded at startup and updated on every write:

- `by_conv: dict[conv_id, list[TransportBinding]]` — outbound fan-out.
- `by_address: dict[(transport, channel_id, root_id), conv_id]` — inbound
  resolution for Mattermost.

The indexes are small (dozens of entries), so file-per-conversation stays the
human-readable source of truth with no extra join table. An alternative considered
and rejected: storing `decafclaw_conv_id` in Mattermost post props on the bot's
"bound" marker message — props are not visible on later posts in the thread, so
the bot would still need a local cache, i.e. the registry, anyway.

### Binding lifecycle

- **Bind** — create the sidecar, update both indexes, register the outbound
  subscription (section 2). Idempotent: rebinding the same address moves the file.
- **Unbind** — remove the binding, drop the address index entry, unsubscribe.
  In-flight turns are unaffected: the manager's `ConversationState` and archive
  are independent of delivery.
- **Stale addresses** — if the bound Mattermost thread is deleted, delivery fails
  open (log and skip), matching the notifications precedent where the inbox is the
  source of truth and producers never block.

## 2. Event and message routing

### Inbound: resolve before keying

The only inbound change is in Mattermost conversation keying
(`_conv_id_for_msg`, `mattermost.py`):

```python
def _conv_id_for_msg(msg):
    bound = registry.lookup("mattermost", msg["channel_id"], msg["root_id"])
    return bound or (msg["root_id"] or msg["channel_id"])  # today's rule = fallback
```

Everything downstream — rate limiting, cooldown, busy queueing, cancel-on-new,
steering — is per-`conv_id` in the manager and therefore works unchanged from any
bound surface. A message typed in a bound Mattermost thread enqueues into the same
queue as one typed in the Web UI; the one-turn-per-conversation rule is
unaffected.

### Outbound: binding subscriptions outlive UI connections

Today's subscriptions have different lifetimes:

- Web WebSocket: focus-based — `_subscribe_to_conv` unsubscribes from every other
  conversation, and the subscription dies with the socket.
- Mattermost: per-`MattermostConvState`, created when the bot first speaks in a
  thread.

Binding introduces a third kind: a **persistent subscription registered for the
lifetime of the binding**, owned by a `BindingDispatcher` that calls
`manager.subscribe(conv_id, ...)` once at bind time (and at startup for every
persisted binding). The dispatcher forwards events to the bound thread's renderer
(Mattermost placeholder edits, media fallback, confirmation cards). Consequences:

- Closing the browser does not silence Mattermost, and a Mattermost bind works
  even when no Web UI client is connected.
- The Web UI's focus-based subscription remains for the live UI; the two are
  independent subscribers on the same `conv_id`, so `emit` fans out to both.

### Duplicate and missed events

- **Duplicate streaming is inherent and fine.** Both surfaces render the same turn
  in their own idiom (Web tokens, Mattermost placeholder edits throttled at
  `MATTERMOST_STREAM_THROTTLE_MS`, default 1s — see
  [streaming](../interfaces/streaming.md)). Each renderer throttles independently;
  no cross-surface coordination is needed for text.
- **Side-effecting deliveries must dedupe.** Confirmation cards and wake posts are
  posted, not edited. The Mattermost renderer dedupes by `confirmation_id`
  (its state already tracks the confirm post id for emoji polling); wake posts are
  single-shot by construction.
- **Missed events are bounded by persistence.** The archive remains the source of
  truth; pending confirmations recover from the archive after restart (#1645);
  wakes survive restarts via their admin sidecars. A binding only changes *where*
  events render, never whether they happened. The `event_buffer` JSONL path
  (`event_buffer.py`) stays available for out-of-band signals that should not wake
  a turn.
- **No transport field guessing.** Wake delivery today filters on
  `event["transport"] == "mattermost"` plus explicit `channel_id`/`thread_id`
  fields. With bindings, the dispatcher supplies those fields from the binding
  record instead of the wake sidecar hardcoding an address (section 5, issue 6).

### Wire protocol

v1 needs **no new WebSocket message types**: binding state changes are driven by
user commands and can be surfaced by the existing conversation-status/history
paths. If live bind-status chips in the sidebar are wanted later, add a
`binding_changed` type to `src/decafclaw/web/message_types.json` and run
`make gen` — flagged here so the follow-up issue carries the generator requirement.

## 3. Confirmation arbitration

Confirmations already centralize correctly: one active slot per
`ConversationState` (`pending_confirmation` + `confirmation_event`), a FIFO queue
(#485), persistent `confirmation_request`/`confirmation_response` archive messages,
and typed `ConfirmationAction` handlers. Both transports already funnel responses
into the single `manager.respond_to_confirmation(conv_id, confirmation_id,
approved, ...)` call. Binding makes dual-surface rendering the normal case; the
arbitration rules are:

1. **First response wins.** The manager's existing match-on-`confirmation_id`
   logic is the arbiter: the first response resolves the slot and sets the event;
   a late or duplicate response finds no pending confirmation and is logged
   (today's warning path) — formalized as a no-op ack, not an error.
2. **Resolution must be visible everywhere.** On resolution the manager emits a
   `confirmation_resolved` event (`{confirmation_id, approved, resolved_via}`)
   alongside the existing flow. The Web UI disables its buttons; the Mattermost
   renderer edits its card to "✅ approved via Mattermost" / "🚫 denied via Web
   UI". This removes the dual-surface double-tap confusion without adding any
   locking. (`confirmation_resolved` is a new emit payload field set; whether it
   crosses the WS wire depends on the follow-up UI work — see section 5, issue 5.)
3. **Timeouts and recovery unchanged.** Per-confirmation timeouts stay in the
   manager; restart recovery re-renders cards for still-pending confirmations
   through the same dispatcher subscriptions.
4. **Mattermost input modes unchanged.** Buttons (HTTP callback), emoji reactions
   (polling), and reply-to-card-as-denial-with-feedback (#1559) all keep their
   current semantics — they are three input devices on the same arbitration slot.

## 4. User commands and controls

All binding mutations are **user-initiated** in v1; the agent gets no binding tool
(keeping the trust surface minimal and avoiding self-directed alert routing).

| Surface | Command | Effect |
| --- | --- | --- |
| Web UI | `/bind-mattermost` (or header button) | Bot posts a new "🔗 Bound to session `{conv_id}`" root thread in the chosen channel (default: last active DM); writes the binding. |
| Mattermost | `/attach-session <conv_id>` (in a thread) | Binds this thread's `(channel_id, root_id)` to the given conversation. |
| Mattermost | `/detach-session` | Removes this thread's binding. |
| Mattermost | `/list-bindings` | Shows bound conversations and their addresses. |

Implementation notes:

- Commands route through the existing single command entry point,
  `dispatch_command` ([commands.py](../../src/decafclaw/commands.py)), which both
  transports already call; binding commands are transport-control commands handled
  beside the existing special cases in `_process_conversation`, not skills — they
  mutate manager/registry state, not agent context, and must not consume turn
  budget or touch prompt prefixes.
- The Web UI action is a REST endpoint `POST /api/conversations/{id}/bindings` in
  a per-resource route module (the `web/<resource>_routes.py` convention), so the
  OpenAPI client and `make gen-api-client` pick it up automatically.
- **Ownership check**: `/attach-session` validates the target `conv_id` exists in
  `ConversationIndex` and (where a username is derivable) that the binder owns it
  (`is_web_conv_for_user`). Full Mattermost-user ↔ web-user mapping is out of scope
  for a single-user testbed and listed as an open question below.
- **Confirmation-gated alternative (deferred)**: an agent-callable
  `bind_transport` tool with `EndTurnConfirm` would let the agent propose binding
  during a turn; the user approves on whichever surface is live. Deliberately not
  v1 — it needs the `confirmation_resolved` echo first to avoid approval loops.

## 5. Epic decomposition (drafted follow-up issues)

Ready-to-file bodies. Priorities/sizes per the board convention (P0–P2, XS–XL).
Filing is left to the coordinator (see completion report); each body below is
scoped to one implementable, testable unit.

### Issue 1 — Transport binding registry and persistence (P0, M)

**Body**: Add `transport_bindings.py`: `TransportBinding` dataclass,
`TransportBindingRegistry` with `by_conv`/`by_address` indexes, admin-path sidecar
storage at `data/{agent_id}/transport_bindings/{conv_id}.json`, load-at-startup,
atomic write/delete, and `lookup(transport, channel_id, root_id)` resolution.
Storage follows the `scheduled_wakes_path` precedent (admin path, outside the
agent-writable workspace).
**Acceptance**: unit tests cover bind/unbind/rebind round-trips, startup reload,
and that a write landing in the workspace cannot create a binding (path refusal,
mirroring `secret_policy` refusal tests); registry indexes stay consistent after
delete.

### Issue 2 — Mattermost inbound routing through bindings (P0, M)

**Body**: Consult the registry in `_conv_id_for_msg` (`mattermost.py`) before the
existing `root_id or channel_id` fallback. No other inbound change: rate limiting,
cooldown, busy queueing, steering, and cancellation are per-`conv_id` in the
manager and apply unchanged.
**Acceptance**: a post in a bound thread drives the bound conversation's queue
(test with a scripted manager); an unbound thread resolves exactly as today
(regression test over `_conv_id_for_msg` inputs); binding a thread already hosting
a conversation migrates subsequent messages to the bound `conv_id` without
duplicating state.

### Issue 3 — BindingDispatcher: persistent outbound subscriptions (P1, M)

**Body**: New dispatcher that subscribes to `manager.emit` for every persisted
binding at startup and on bind, rendering turn events into the bound Mattermost
thread (placeholder edits, media fallback, stop-button lifecycle) and deduping
confirmation cards by `confirmation_id`. Subscriptions live for the binding's
lifetime, independent of Web UI socket focus.
**Acceptance**: a Web-initiated turn streams into the bound thread with no Web
client connected; unbinding stops delivery mid-session without breaking the
in-flight turn; no duplicate confirmation cards when two Web sockets and Mattermost
are connected.

### Issue 4 — Binding commands and Web UI control (P1, M)

**Body**: `/attach-session`, `/detach-session`, `/list-bindings` in the Mattermost
command path; `/bind-mattermost` plus a conversation-header button in the Web UI
backed by `POST /api/conversations/{id}/bindings` (per-resource route module,
OpenAPI regeneration via `make gen-api-client`). Ownership validation via
`ConversationIndex` + `is_web_conv_for_user`.
**Acceptance**: round-trip bind from each surface unbinds/reattaches correctly;
binding a nonexistent or foreign conversation is refused with a clear message;
command help lists the new commands; no LLM turn is consumed by binding commands.

### Issue 5 — Confirmation resolution echo (P1, S)

**Body**: Emit `confirmation_resolved` (`confirmation_id`, `approved`,
`resolved_via`) when a confirmation settles; Mattermost card edit on resolution;
Web UI button disable. If the Web UI needs it live, add the wire type to
`message_types.json` and run `make gen`.
**Acceptance**: approving in Mattermost disables the Web buttons and vice versa
(unit test on the emit payload; browser scenario for the UI); a duplicate response
from the second surface is a logged no-op, not an error; timeout behavior
unchanged.

### Issue 6 — Wake and notification bridge over bindings (P2, S)

**Body**: Wake/notification producers that carry raw `channel_id` addressing
(`scheduled_wakes`, `restart_wake`, `file_watches`, and the `on_wake_delivery`
event fields) resolve the target `conv_id` through the registry first, falling
back to today's direct-address behavior. The `mattermost_dm` notification channel
keeps working as the unbound fallback.
**Acceptance**: a scheduled wake for a bound session posts into the bound thread;
an unbound session's wake still delivers to its recorded channel; notification
producers remain fail-open.

### Issue 7 — Live verification across transports (P2, S)

**Body**: Per the project convention that unit tests do not establish live
behavior: verify in a running Mattermost + Web UI instance that (a) a Web session
binds to a Mattermost thread and receives its confirmations there, (b) a message
typed in the bound thread continues the same Web conversation, (c) closing the
browser does not silence Mattermost, (d) restart recovers pending confirmations
and bindings.
**Acceptance**: documented live-test results attached to the issue; any deviation
filed as a bug with reproduction.

## Pseudocode traces

### Trace A — Web-initiated turn, confirmation answered in Mattermost

```text
web WS "run ls" on conv web-alice-a1b2
  └─ manager.send_message(conv_id) → enqueue_turn(USER)
      └─ _TurnLifecycle.run() → agent loop
          ├─ run_shell_command needs confirmation
          │   ├─ state.pending_confirmation = req(c1); archive confirmation_request
          │   └─ manager.emit(conv_id, {type: confirmation_request, id: c1, ...})
          │       ├─ web subscriber → WS buttons rendered
          │       └─ BindingDispatcher → MattermostClient.send(card, root_id=bound_root)
          │           └─ emoji/button polling started (dedupe key: c1)
          ├─ user taps 👍 in Mattermost
          │   └─ manager.respond_to_confirmation(conv_id, c1, approved=True)
          │       ├─ slot resolved once; confirmation_event.set(); archive response
          │       └─ emit confirmation_resolved {via: mattermost}
          │           ├─ web buttons disabled
          │           └─ MM card edited "✅ approved via Mattermost"
          └─ turn resumes → streaming deltas emitted
              ├─ web renders tokens
              └─ MM placeholder edited (~1s throttle)
```

### Trace B — Mattermost message in a bound thread

```text
MM posted event (channel C, root R; binding(R) = web-alice-a1b2)
  └─ _conv_id_for_msg: registry.lookup(C, R) → "web-alice-a1b2"
      (no binding → today's rule: R or C)
  └─ rate limit → mm_state → manager.send_message("web-alice-a1b2", ...)
      └─ same turn path as Trace A; busy rules (cancel/steer/queue) apply
```

### Trace C — concurrent surfaces, mid-session swap

```text
web socket and MM thread both subscribed to conv X (independent subscribers)
  ├─ both send within one window → manager's per-conv busy policy decides
  │   (cancel-on-new / steering / queue) — unchanged by bindings
  ├─ browser closes → web subscription dies; BindingDispatcher keeps MM alive
  └─ user replies in MM → inbound resolves to X → turn continues on X's state
```

No new concurrency primitives: the manager's single-turn-per-conversation rule and
`asyncio` event ordering already serialize arbitration; bindings only move
addresses.

## Risks and open questions

1. **Ownership across accounts** (open question): a Mattermost user id is not a
   web username. v1 validates against `ConversationIndex` existence and
   best-effort ownership; a real multi-user mapping (or a pairing/confirmation
   flow where the owner approves a bind request on their live surface) is a
   product decision for a follow-up.
2. **Binding storms**: a buggy command loop could thrash the registry. Mitigation:
   registry writes are idempotent and in-memory; no LLM involvement means no
   token cost, and command rate limiting already exists per user.
3. **Prompt-cache stability**: bindings never touch context assembly, so the
   composer's prefix-stability guarantees are unaffected.
4. **Deleted threads**: fail-open delivery (log + skip) matches the notifications
   precedent; a follow-up could auto-unbind on repeated delivery failure.
5. **Scope creep into child conversations**: children (`{parent}--child-{hex}`)
   stay unbound in v1; binding the parent session covers the user-facing need.

## References

- [Architecture overview](overview.md) — `Context`, `EventBus`, turn lifecycle, confirmations, and persistence.
- [Conversations and compaction](../memory/conversations.md) — archive layout and session dirs.
- [Data layout](../setup/data-layout.md) — agent path vs workspace trust boundary.
- [Streaming](../interfaces/streaming.md) and [WebSocket messages](../interfaces/websocket-messages.md) — transport rendering and wire protocol.
- [Notifications](../behavior/notifications.md) and [background wakes](../behavior/background-wake.md) — fail-open delivery precedent.
- [Glossary](../glossary.md) — "session" definition.

## Configuration

No bespoke configuration; the spike proposes no new config keys. See the [Configuration Reference](../setup/config.md).

## See also

- [Conversations](../memory/conversations.md)
- [Web UI](../interfaces/web-ui.md)
- [Architecture Overview](overview.md)
- Tests: [`tests/test_conversation_manager.py`](../../tests/test_conversation_manager.py), [`tests/test_conversation_manager_enqueue.py`](../../tests/test_conversation_manager_enqueue.py)

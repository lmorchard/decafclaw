# #2741 — Spike: lightweight split-conversation multitasking in the Web UI

Date: 2026-12-20
Scope: read-only design/feasibility spike comparing a secondary conversation tab in
`#canvas-main` (Option A), a two-pane split in `#chat-main` (Option B), and `@session`
mentions as the multitasking primitive. No production code changed; no live UI testing
applies (no diff to test). Findings were also posted as a comment on the issue; this is
the durable copy. Line citations are against `origin/main` at `f0e18164a56a`.

A Canvas artifact could not be produced from the investigation session (no reachable
live instance, and starting a second bot instance is disallowed), so wireframes are
inline at the end.

## Recommendation (summary)

**Keep single-chat + right-column tabs, and add `@session` mentions as the multitasking
primitive.** The mention path reuses machinery that already exists (mention popup,
`/api/autocomplete`, `session_send` delivery, per-conversation status/unread) and costs
almost no new state. Option B (two-pane split) is not worth its state cost today;
Option A stays a possible later step, but it is blocked on the same server change
Option B needs, so it should not be built until Les confirms simultaneous viewing is
actually wanted. Child-issue scope is in §5. Status: awaiting Les's approval; no child
issues filed yet.

## 1. Option comparison

| | Option A: 2nd conv as tab in `#canvas-main` | Option B: 2-pane split in `#chat-main` | `@session` mentions |
|---|---|---|---|
| What you get | Read-only side view of a 2nd transcript | True side-by-side interaction (view + prompt both) | Async multitasking: dispatch to 2+ conversations, watch activity, switch to read |
| Client complexity | Medium-high: 3rd tab kind in the column, 2nd transcript buffer, no composer there | High: duplicates the whole chat stack; every singleton below becomes per-conversation | Low: new autocomplete category + token type + one WS frame |
| Mobile impact | Right column is a full-width slide-over on mobile (`canvas.css` L187–217), so the chat tab would take over the screen — same UX as today's canvas slide-over, not side-by-side | Split is untenable < 640px; fallback = today's switching (feature becomes desktop-only) | None (no layout change) |
| WebSocket subscription safety | Needs a 2nd concurrent subscription per socket (see §3) | Same, plus per-pane inbound gating through the store | None: target streams only matter when selected; status pushes already flow for all conversations |
| State cost | 2nd message buffer + subscription set | Single-valued `#busy`, `#messageStore`, `#toolStatusStore`, `#contextUsage`, `#activeModel`, `#readOnly` all become per-conversation | None added |

### Option A — secondary conversation as a tab in `#canvas-main`

The right column is one tabbed surface with a binary `active` model (`right-tabs.js`
L20–28: `null` → canvas pane, `{kind, id}` → client tab) plus server-driven canvas tabs
(`canvas-state.js` `byConv`, L36). A chat tab would be a **third tab kind** needing its
own transcript buffer and its own subscription, and it would be **read-only viewing**:
`chat-input` lives in `#chat-main` and is bound to the primary conversation (`app.js`
L128), so you could not prompt, steer, or answer confirmations from the column. It would
reuse the resize handle, the collapse rail, and the per-conversation persistence pattern
(`right-panel-tabs.<convId>`, #2743) — the persistence part is real reuse, the
transcript part is not. Verdict: a compromise that pays much of Option B's server cost
for a fraction of its benefit.

### Option B — two-pane horizontal split in `#chat-main`

`#chat-main` is a flex column holding one `chat-view` + `sticky-slot` + `chat-controls` +
`chat-input` + `side-question-drawer` + `visor-terminal` (`index.html` L61–68;
`layout.css` L14–20). A split duplicates that entire stack per pane, and the client
state refactor is the blocker, not the CSS: `ConversationStore` holds single-valued
`#busy`, `#messageStore` (transcript + streaming), `#toolStatusStore` (confirmations),
and `#contextUsage`/`#contextLimit`/`#activeModel`/`#modelGroups`/`#readOnly`
(`conversation-store.js` L213–233). Two mounted views need per-conversation instances of
the whole streaming path. Focus is a second hazard: `shouldFocusChatInput` targets one
composer (`app.js` L131–148), and two competing composers plus two scroll-anchor
transcripts (`chat-view.js` scroll logic) is where split-pane UIs usually break. Mobile
fallback would be exactly today's behavior, so the feature is desktop-only. Verdict:
highest benefit ceiling, highest cost; defer.

### `@session` mentions — async multitasking

The `@` mention machinery already exists end to end: trigger regex (`chat-input.js`
`MENTION_TRIGGER_RE`, L23), popup with keyboard nav, server fetch (`chat-input.js`
L319–335 → `GET /api/autocomplete`, which today completes files, MCP resources, and
vault pages — `openapi.json` L1767–1771), and token insertion (`#commitCompletion`,
L402–418). Adding a `conversation` completion category and a token (e.g.
`@session:<conv_id>`) is a natural extension. Delivery can reuse `session_send`
semantics: `deliver_session_message` (`session_messaging.py` L105–182) already enqueues a
`TurnKind.WAKE` turn in the target, never interrupts an in-flight turn, is rate-limited
per conversation, and has the sibling ping-pong guard (#2300). The client already tracks
per-conversation status for *unselected* conversations (`BoundedMap`,
`conversation-store.js` L207–209; `CONVERSATION_STATUS` handling L1465–1483), and the
sidebar/notification bell already surface activity there — so "work in two
conversations, watch the dots, switch when you want to read" works with **zero layout
change**.

Caveats to settle in the child issue:

- `session_send` is an *agent* tool today (`session_tools.py` L915–965). A
  human-originated mention needs either a new WS frame (e.g. `SESSION_SEND` in
  `message_types.json` + `make gen`) routed to `deliver_session_message`, or
  server-side token parsing in `_handle_send`. A new frame is cleaner and keeps
  ownership checks in one place.
- The wake rate limiter (`wake_max_per_window`) would also bound human-originated
  sends; decide whether human dispatches should be exempt or just surfaced when
  `future.rate_limited` drops one.
- It does not cover *simultaneous viewing* of two transcripts. If that need is real,
  Option A is the follow-up — not Option B.

## 2. What already supports multiple conversations (the good news)

- Outbound frames already carry `conv_id` per frame: `SEND` (`websocket.py` L674–686),
  `CANCEL_TURN`, `SET_MODEL`, `LOAD_HISTORY` — sending from a hypothetical 2nd pane
  needs no protocol change.
- Conversation status is already per-conversation client-side (`BoundedMap` with
  pinning, #2708) and pushed for every conversation server-side.
- Per-conversation tab state patterns exist and are proven: `right-tabs.js` (`byConv`,
  localStorage `right-panel-tabs.<convId>`), `canvas-state.js` (`byConv`), `chat-input.js`
  composer state (`_composerByConv`, #2282).
- `_StreamBuffer` is per-subscription (`websocket.py` L1299+), so independent streams
  already work — the single-subscription rule is policy, not plumbing.

## 3. WebSocket subscription safety (audit)

- **Server policy is single-subscription.** `_subscribe_to_conv` (`websocket.py`
  L1877–1910) unsubscribes from all other conversations before subscribing, with the
  comment "the web UI only shows one conversation at a time" (L1880–1882). Any
  two-visible-chat design (A or B) must first lift this to a bounded multi-subscription
  (recommend max 2 per socket, keyed by conv_id). This is the shared prerequisite for
  both options.
- **Client inbound gating is the deeper cost.** `#handleMessage` drops or ignores frames
  that do not match `#currentConvId`: `MESSAGE_COMPLETE` (L1390), `STREAM_STATE` (L1534,
  also gated on `#busy`), `TURN_COMPLETE` (L1542), `MODEL_CHANGED` (L1549). Two
  subscriptions would deliver both streams into one transcript unless the store becomes
  per-conversation.
- **Reconnect rejoins one conversation.** `#resubscribe` (L1159–1170) re-sends
  `select_conv` + `LOAD_HISTORY` for the single current conversation only; a multi-conv
  client must rejoin both.
- **`@session` needs no subscription change**: the target conversation's stream is only
  consumed when it is selected; unselected targets surface through status pushes and
  notifications, which already work.

## 4. Singleton assumptions bound to one active `conv_id` (enumeration)

**app.js**

- Module-level singletons: one `ws` (L66), one `store` (L67), one
  `chatView`/`chatInput`/`visorTerminal`/`sidebar` DOM ref each (L95–102), each wired to
  the single store (L107–118).
- Page title + favicon read `store.currentConvId` (L73–91).
- Store-change listener assigns `chatInput.convId`, drives focus
  (`shouldFocusChatInput`), and calls `setActiveConv` / `stickySetActiveConv` /
  `rightSetActiveConv` for the single conversation (L122–160).
- Document-level `send`/`stop`/`set-model` events carry no conv id and route to the
  single store (L163–188).
- Drag-and-drop on `#chat-main` forwards to the single `chatInput` (L204–216).
- Keyboard shortcuts target the single input (`mod+/` focus, `mod+K` create) (L219–234).
- URL sync writes one `?conv=` param (L681–688); `selectSavedConversation` restores one
  (L704–729).
- `side-question-drawer.convId` and `visor-terminal.convId` track `store.currentConvId`
  on every change (L883–906, L917–924).
- `window.getOpenWikiPage` global attaches the open vault page to sends (L291–294).

**conversation-store.js**

- `#currentConvId` single string (L213); `#busy` single boolean (L217); `#messageStore`
  single transcript + streaming state (L306–310); `#toolStatusStore` single
  confirmations/tool status (L320–322).
- Single-valued per-conversation metadata: `#contextUsage`, `#contextLimit`,
  `#activeModel`, `#availableModels`, `#modelGroups`, `#defaultModel`, `#commands`,
  `#readOnly` (L219–233).
- `#pendingMessage`/`#pendingAttachments` — one queued message during creation
  (L235–237); `#folderNavConvId` — one-shot sidebar navigation (L244); `#pendingSends`
  failure release gated on `#currentConvId` (L1280).
- `selectConversation()` clears the message store and re-issues `SELECT_CONV` +
  `LOAD_HISTORY` + `LIST_COMMANDS` (L1109–1146); `#resubscribe` rejoins one conversation
  (L1159–1170); `sendMessage()` is bound to `#currentConvId` with the read-only gate and
  single busy flag (L1176–1224).
- Inbound gating on `#currentConvId` for `CONV_HISTORY` side effects (L1364),
  `MESSAGE_COMPLETE` (L1390), `CONV_SELECTED` title (L1438), `STREAM_STATE` (L1534),
  `TURN_COMPLETE` (L1542), `MODEL_CHANGED` (L1549), `SWITCH_CONVERSATION`
  (L1567–1577), generic `ERROR` busy release (L1586–1588).

**Server (websocket.py)**

- `_subscribe_to_conv` single-subscription policy (L1877–1910); `_handle_select_conv`
  replies `CONV_SELECTED` for one conversation (L233–282).
- Per-socket state assumes one displayed conversation: the unsubscribing behavior
  above; `_StreamBuffer` itself is per-subscription and would survive a
  multi-subscription change.

**localStorage** — already per-conversation where it matters
(`right-panel-tabs.<convId>`, canvas dismissed sentinels); global keys are widths only
(`sidebar-width`, `wiki-width`, `canvas-width`), which is fine for any option.

## 5. Recommendation and child-issue scope

1. **Now — `@session` mentions (child issue, S/M):**
   - Add a `conversation` completion category to `GET /api/autocomplete` (titles from
     the session/conversation listings, ownership-checked server-side).
   - `chat-input.js`: new mention token type (e.g. `@session:<conv_id>`), rendered as a
     chip; reuse the existing popup/keyboard path.
   - New WS frame `SESSION_SEND` in `message_types.json` (+ `make gen`), routed
     server-side to `deliver_session_message` (wake default; decide note-mode exposure
     and rate-limit feedback via toast).
   - Tests: WS frame handler, autocomplete category, token insertion; browser scenario
     for the popup.
2. **Later, only if Les wants simultaneous viewing — Option A (child issue, M):** first
   lift `_subscribe_to_conv` to bounded multi-subscription (max 2), then a read-only
   chat tab in the right column with its own transcript buffer. Do not start before (1)
   is validated — if async dispatch covers the need, (2) is never needed.
3. **Option B: not recommended.** The single-valued streaming state in
   `ConversationStore` is the deep refactor, and it buys simultaneous viewing that
   Option A can deliver more cheaply if ever needed.
4. If (1) ships and covers the need, close this spike.

### Wireframe (inline, since no Canvas artifact was available from the session)

```
┌──────────────────────────── recommended: @session mention ────────────────────────────┐
│ composer:  "please review the draft @session▾"                                        │
│                              ┌──────────────────────┐                                 │
│                              │ # Research notes     │  ← conversation completions      │
│                              │ # Bug triage         │    (titles, ownership-checked)   │
│                              │ # Home               │                                 │
│                              └──────────────────────┘                                 │
│ send → SESSION_SEND frame → deliver_session_message (WAKE, rate-limited)               │
│ activity in unselected convs: sidebar dot + bell + favicon (already exist)             │
└────────────────────────────────────────────────────────────────────────────────────────┘

┌──────────────────────── deferred Option A (if simultaneous viewing is wanted) ────────┐
│ #chat-layout:  [sidebar] [ chat-main: conv A (view+input) ] [handle] [canvas-main:     │
│                                                               canvas | vault | file |   │
│                                                               conv B (read-only) tabs] │
│ requires: multi-subscription server change first; no composer in the column            │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

**Evidence limits:** static analysis only — no runtime/UI verification was performed or
needed (no code change). Line citations are against `f0e18164a56a`.
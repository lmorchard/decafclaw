# Web UI

DecafClaw includes a browser-based chat interface and Obsidian-compatible wiki editor at `http://localhost:18880` (configurable via `http.port`).

## How it works

The frontend is a zero-build-step ES module application (`src/decafclaw/web/static/`) using Lit 3, Pico CSS v2, Marked, and Highlight.js. Third-party dependencies are bundled into `static/vendor/` via `make vendor`.

## Key Features

- **Chat & Streaming**: real-time token streaming over `/ws/chat`, thinking blocks, tool-call accordions, and markdown rendering. Streamed deltas are coalesced into timed frames (`http.stream_frame_interval_ms`, #2710) so one frame can carry many tokens; turn boundaries flush immediately.
- **Model & Mode Controls**: per-conversation model selector, task mode (`auto`, `inline`, `subagent`), and context window meter above the chat input.
- **Vault Editor**: WYSIWYG/raw markdown editor (`milkdown` / `codemirror`) in the canvas pane with `[[wikilink]]` navigation, backlinks, and search.
- **Files Tab**: browse, preview, edit, and download files in `workspace/`. Markdown files (`.md`/`.markdown`) can be edited in the raw CodeMirror editor or flipped to the Milkdown WYSIWYG markdown editor used by Vault pages, via a toolbar toggle (#2699). See [Files Tab](files-tab.md).
- **Canvas & Widgets**: interactive tool widgets (`<dc-widget-host>`), diff viewer, and `/terminal` PTY tabs. See [Widgets](widgets.md).
- **Right column tabs**: Vault pages and workspace files open as client-owned tabs in the shared right-hand column (`#canvas-main`) beside the server-driven canvas artifact tabs. The tabs are per conversation (#2743): each conversation keeps its own open list and active tab, so switching conversations swaps in that conversation's tabs and a tab opened in one session never appears in another. The open list plus the active tab persist in `localStorage` under `right-panel-tabs.<convId>` and restore when the conversation is selected (#2572). `?vault=` / `?file=` deep links and back/forward select the named tab within the selected conversation, while a history entry without either parameter leaves the open tabs intact.
- **Conversations & Folders**: sidebar with folder organization, search, archive/unarchive, and side-question asides. Folder rows expose Rename and Delete through their kebab (⋮) menu, like session rows — not through double-click, which can never fire because the first click navigates into the folder (#2469). Selecting a chat from anywhere — search results, notifications, deep links (`?conv=`), in-chat links, calendar events — navigates the sidebar to the chat's parent folder (#2358); the server names that home via `folder`/`section` on `conv_selected` (see [WebSocket messages](websocket-messages.md)).
- **In-place edit & resend** (#2735): idle user messages carry an ✎ Edit affordance beside ⎇ Branch. Editing swaps the bubble for a draft textarea (attachments stay visible); Send truncates `archive.jsonl` back to before that turn — the message and every later turn are removed — and reruns the turn with the revised text as a normal turn, preserving the original attachment references. Every tab subscribed to the conversation reloads from the truncated archive on the `conversation_truncated` broadcast, and a toast carries the safety notice that earlier tool/file side effects remain on disk. The server refuses edits while a turn is active or a confirmation is pending, for non-user anchors, and for anchors inside an already-compacted history (all refusals leave the archive byte-identical). Truncation is final; Fork (#1581) remains the non-destructive branch path for retries.
- **Bounded per-conversation client state**: the in-memory per-conversation caches — canvas tabs (`lib/canvas-state.js`), the sticky widget (`lib/sticky-state.js`), side-question threads (`components/side-question-drawer.js`), composer history/draft (`components/chat-input.js`), and conversation statuses (`lib/conversation-store.js`) — go through `BoundedMap` (`lib/bounded-map.js`): past `MAX_RETAINED_CONVS` (50) conversations the least-recently-used entry is evicted, so a long session no longer accumulates them without bound (#2708). The selected conversation is pinned and never loses its state to eviction; deleting a conversation releases its entries; switching away and back within the bound restores the state.
- **New-session menu**: the Chats action row carries exactly two create
  controls (#2519): the `+ New` menu — ordinary Chat first, then **Temporary
  chat** (#2799), then a single
  **Specialist** row (#2622) whose nested flyout lists the standalone-capable
  specialist profiles (`GET /api/agents`, `mode: session|all` only) — and
  `+ Folder`. The flyout opens on hover (150 ms intent, with a safe-travel
  corridor so a diagonal move into it never dismisses), click, or keyboard
  (ArrowRight/Enter); Escape closes only the flyout and returns focus to the
  Specialist row. With no profiles the popup holds Chat and Temporary chat.
  Picking an item creates the session through `POST /api/conversations` in the
  folder being viewed on the current model, with `agent=<name>` for specialist
  profiles; specialist rows carry an `agent_profile` badge (#2339).
  **Temporary chat** sends `ephemeral: true` on the same create path and never
  takes a folder: the store tracks the conversation in memory (`ephemeral`
  set in `lib/conversation-store.js`), the sidebar lists it in a **Temporary**
  group above the pinned section while the tab is open, and the sidebar header
  carries a `Temporary` badge so it is never mistaken for a saved chat. A
  reload drops the row — there is no "restore" affordance; the backend
  lifecycle (#2798) keeps the conversation in memory only: no archive, no
  index entry, dropped on close, idle TTL, or restart. Home is
  not a button: the first Chats render of a page load ensures the store's
  listing includes the Home conversation (`GET /api/conversations/home`), so
  it lists as an ordinary row. See
  [Agent Profiles](../agents/profiles.md#standalone-sessions).
- **Tags tab**: lists every tag in use with usage counts; clicking a tag shows the pages carrying it. Opening a page from a Tags row keeps the sidebar on the Tags tab (no forced switch to Vault) and highlights the open page in both the Tags and Vault lists. All openers send the extensionless page form, so `?vault=` URLs carry no `.md`; a bare-name `[[link]]` adopts the canonical path the server resolves (#949).
- **Subagents & Context Inspector**: live subagent activity panel and `/api/conversations/{id}/context` token breakdown. Delegated children also appear as a collapsible inline tree under the parent turn in the transcript (#2574): one row per child with status, title (the activity summary), elapsed time, and the latest tool name (`last_tool` on the session payload, derived from the child's archived tool calls). Row clicks open the child conversation through the same `open-subagent` flow as the panel.
- **Keyboard Shortcuts**: `Cmd+K` / `Ctrl+K` quick switcher, `Cmd+/` focus input, `Escape` cancel/close.

## Route modules

REST endpoints live under `src/decafclaw/web/<resource>_routes.py` and are mounted by `create_app()` in `web/app.py`. TypeScript types and `static/lib/api-client/` are generated via `make gen-api-client` and checked by `make check-js`.

## Floating panels anchor to their trigger

Conversation-scoped popovers (files-modified, subagent, MCP servers, context
inspector) and the sidebar's new-session menu (#2519) portal to body-level
mounts so a transformed mobile sidebar cannot
clip them, and they anchor near the control-strip button that summons them:
the component reads the trigger's viewport rect and publishes it as `--<prefix>-*`
CSS variables (`--mfp-*`, `--sp-*`, `--mcp-*`, `--nsm-*`) that the panel's fixed layout
consumes, flipping above the trigger when the space below is too small and
re-anchoring on viewport changes. The new-session menu's Specialist flyout
(#2622) anchors one level deeper — beside the open popup rather than the
trigger — publishing `--sfly-*` variables for its own fixed layout, flipping
to the popup's left side when the default right-side placement would clip the
viewport edge. Never hardcode a detached corner position
(e.g. `right: 1.5rem; bottom: 7.25rem`) on a summon-button popover — when no
trigger is in view (the mobile conversation-actions menu hides the strip) the
panel falls back to its default bottom-right placement, and the conversation-scoped
panels still present as a bottom sheet at mobile widths.

The MCP servers popover is conversation-scoped only: its "This chat" checkbox
is an availability toggle (checked = the server's tools are usable in this
conversation, unchecked = suppressed for this conversation). Global
enable/disable lives on the settings surface — the config panel's MCP tab,
reached from the sidebar gear — not in the popover.

## Configuration

Server-side knobs ride the `http` and `terminal` groups (ports, allowed origins, auth) — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI Design](web-ui-design.md)
- [Mobile UI](web-ui-mobile.md)
- [Client](client.md)
- [WebSocket Messages](websocket-messages.md)
- Tests: [`tests/test_web_conversations.py`](../../tests/test_web_conversations.py), [`tests/test_web_auth.py`](../../tests/test_web_auth.py)

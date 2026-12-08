# Web UI

DecafClaw includes a browser-based chat interface with a vault wiki editor, conversation management, model selection, and context inspection. The web UI runs alongside the Mattermost bot as the HTTP/WebSocket transport; the Ink TUI is a separate network client of that gateway.

## Setup

Enable the HTTP server in `.env` or `config.json`:

```bash
HTTP_ENABLED=true
HTTP_PORT=18880
HTTP_SECRET=your-random-secret-here
```

Create a login token:

```bash
uv run decafclaw-token create myusername
```

This prints a token (`dfc_...`). Open `http://localhost:18880` in a browser and log in with your username and token.

Tokens are stored in `data/{agent_id}/web_tokens.json` (admin-managed, outside the workspace). Manage them with:

```bash
uv run decafclaw-token list              # show all tokens
uv run decafclaw-token revoke dfc_...    # revoke a token
```

## Features

### Chat

Real-time streaming chat over WebSocket. Messages stream token-by-token as the LLM generates them. Tool calls show inline progress with status indicators.

- Send messages, receive streamed responses
- File uploads (images, documents) attached to messages
- Cancel in-progress turns
- Confirmation prompts for shell commands and skill activation

**Upload progress (#136).** The composer adds the attachment chip as soon as a
file is selected, then shows a spinner and byte percentage until the server
answers, and keeps the Send action disabled while any upload is in flight. The
progress events come from `lib/upload-client.js#uploadFileWithProgress`, which
uses `XMLHttpRequest` because `fetch` cannot observe request-body progress. The
queued-send path (`conversation-store.js`) still uses the generated fetch
client.

**Connection loss (#1683).** The chat WebSocket reconnects on its own with
exponential backoff (1s doubling to a 30s cap). While it is down, a full-screen
overlay dims the app, spins, and narrates the next retry attempt; the rest of
the layout is `inert`, so a dead UI cannot be clicked or tabbed into. It hides
as soon as the socket reopens. The overlay is a sibling of `#chat-layout`
(`lib/connection-overlay.js`), and `WebSocketClient` emits `reconnecting` with
`{attempt, delayMs}` so the attempt line stays current.

**Transcript scroll anchoring (#2175).** Scrolling to the top of a
conversation arms load-more; `chat-view.js` saves the content height and
re-anchors the scroll position when the older page arrives. The pending
anchor survives unrelated store changes (streaming chunks, tool status,
appends racing the request) and is consumed only when the history request
resolves: `MessageStore` advances a `historyLoadCount` on every
`CONV_HISTORY` response for the current conversation, and the view then
re-anchors if that change genuinely prepends older rows (the first row's
timestamp changes) or drops the anchor if the batch adds no rows — e.g. a
pagination request whose page overlaps what is already on screen (#1823
dedupe keeps the count unchanged). A dropped anchor cannot later yank an
append (like the user's message echo after regaining focus) backward to
`scrollHeight - saved` against fresh geometry. The reconnect path is
separate: `#resubscribe` clears the transcript (`MessageStore.clear()`)
and refetches a fresh page, so the count drops to zero and grows again;
the count-unchanged case above is the empty pagination batch, not the
reconnect refetch.

**Scroll re-pin on visibility regain (#2175).** Mobile browsers move the
transcript's scroll offset while the page is hidden — screen lock/unlock,
tab restoration, and viewport recalculation on resume can leave a view
that was following the bottom stranded above the newest messages (the
"scrolls backward when losing & regaining focus" report). `chat-view.js`
snapshots the follow intent on `visibilitychange` → `hidden` (was the
scroll-to-bottom button hidden?) and, when the page becomes visible
again, re-pins a follower to the bottom via the deferred rAF
re-application in `#scrollToBottom`, so the browser's own resume-time
scroll adjustments cannot leave the view adrift. A user who had
deliberately scrolled up (button visible) keeps their position. The
listener is removed in `disconnectedCallback`, so detached views are
never scrolled on their behalf.

**Outbound queue (#1416).** `WebSocketClient.send()` never drops: while the
socket is not open it buffers the frame (`pendingCount` tracks the queue) and
flushes the buffer in order on `open`, ahead of reconnect housekeeping. A frame
that cannot be delivered — the flush throws, or a deliberate `disconnect()`
discards the queue — fires `send-failed` with the message as detail. The store
tracks queued SEND frames and, on `send-failed`, marks the optimistic user echo
`failed` (rendered as a "⚠️ Not sent" note on the bubble) and releases the turn
busy state if that send set it. On `open` the tracking list is cleared, since
the queue was just flushed or failed.

**In-session links (#1485).** Markdown links rendered in a conversation open
in the side panel instead of a new tab. `[[Page]]` and `vault://Notes/Page`
open the Vault editor; `workspace://drafts/post.md` opens the Files editor.
A modified click (Cmd/Ctrl/Shift/Alt or middle click) falls through to the
link's href, so it still opens in a new tab — the raw `workspace://` target is
the workspace file endpoint, which downloads non-text files.

**Switching mid-turn.** The server keeps the current unarchived assistant
segment (text and thinking) per conversation, resetting it whenever the agent
loop archives an assistant message. A full history load subscribes the socket
first, sends `conv_history`, then sends a `stream_state` frame with the
accumulated segment. The client replaces its streaming buffers with that
snapshot and appends later chunks, so returning to a conversation after
switching away shows everything streamed before the switch. `turn_complete`
and the final `message_complete` clear the buffers, so a finished turn leaves
no stale streaming block (#1439).

**Thinking transcript rows (#1627).** Reasoning renders as its own
`thinking` transcript row with a collapsible "Thought process" block, separate
from the assistant reply. Streaming mounts the same two elements: the thought
block (open while thinking arrives) and the answer bubble. On history reload
the client splits an archived assistant row's `thinking` into a standalone row
before merging tool calls into tool rows, so a thinking-only iteration that
ends in tool calls survives switching away and back. Context capsules ride the
thinking row when a turn has thinking, otherwise the assistant row. The wire
format is unchanged: `message_complete.thinking` and archived
`assistant.thinking` still carry the text.

**Last-call LLM performance in the footer (#2253).** The assistant message
footer appends the turn's last LLM call performance —
`· <ttft> ms ttft · <tok/s> tok/s` — after the turn token counts. The live
`message_complete` frame carries `last_call: { ttft_ms, completion_tps, model }`
(threaded from the turn's last `llm_end` event), and the same payload is
persisted on the archived assistant row, so a conversation reload keeps the
performance footer. Non-streaming calls have no first-chunk bracket, so their
TTFT renders as `—`; a call that reported no completion tokens renders `—` for
tok/s. See [metrics](metrics.md) for how the two figures are computed.

**Silent wake rows (#1852).** A wake turn that ends with
`BACKGROUND_WAKE_OK` is hidden live, but its archived assistant row carries
`suppress_user_message: true` and a sentinel-stripped body. History reload
renders it as a collapsed `◇ wake · silent` status row (expandable to the body)
instead of dropping the turn or showing the raw marker. The same archived flag
drives the export renderer and keeps the marker out of compaction summaries.

**Turn provenance capsules (#1563).** Passive context a turn ingests during
`PRE_COMPOSE` — recalled memory facts, recent journal entries, proactive vault
retrieval, and scratchpad notes — renders as a compact capsule row directly
under the `assistant` label, separate from tool calls (which are deliberate
agent actions). Each capsule shows its source icon and item count; clicking
expands the exact snippets, page paths, scores, or note timestamps that source
injected. The live `turn_provenance` frame carries the same map; the client
attaches the capsules to the streaming assistant message once text or
thinking starts streaming, rather than mounting an empty assistant bubble
before the first token; the final `message_complete` frame and the archived
assistant row carry the same `provenance` map, so a reload renders identical
capsules. The passive prompt
rows (`recalled_facts`, `recent_journal`, `conversation_notes`,
`vault_retrieval`) are hidden from the transcript; since #1574 they do not
enter the archive at all and reach the provider only inside that turn's
`<working_memory>` block. Rows archived before #1563 carry only the atomic
`recalled_facts` list; the client derives a facts capsule from it. `Show context capsules` in
the conversation settings menu persists visibility in `localStorage`
(`decafclaw-show-context-provenance`, default on; the pre-#1563
`decafclaw-show-recalled-facts` value is read once for migration) and updates
open transcripts immediately.

**Branch a conversation from a message (#1581).** Hovering a user or
assistant message reveals a `⑂ Branch` button in the gutter opposite the
bubble (touch devices show it faintly without hover). Clicking it creates a
new conversation seeded with the source transcript up to that message and
switches to it. The fork inherits the source's folder and active model and is
otherwise independent; the source conversation is untouched. Tool rows and
event banners offer no branch anchor. The slice always ends on a complete
turn, so branching from a tool exchange starts the fork at the preceding user
message — see [conversations](conversations.md#forking-from-a-message-1581).

**Dissect a tool failure (#1570).** An errored or timed-out tool card also
shows a `🔬 Dissect` button. It forks the conversation at that tool result and
seeds one instruction turn asking the child to diagnose and fix the failure in
an isolated worktree, so the parent transcript stays clean.

**Command autocomplete.** Typing `/` or `!` at the start of a line in the
composer opens a suggestion menu listing every user-invokable skill command
plus every MCP prompt (`mcp__<server>__<prompt>`), each with its
`argument-hint` and description. Matching is a fuzzy ordered subsequence, so
`/dsum` finds `mcp__demo__summarize`. Arrow keys move the highlight, Tab
commits it, Escape dismisses, Enter still sends.

The list arrives over the chat WebSocket: the client sends `list_commands` on
conversation-select and on every reconnect (so a newly connected MCP server
shows up), and the server answers `command_list`. It deliberately does *not*
ride on socket `open` — a reconnect with no conversation selected must put
nothing on the wire (#704). The consequence is that the menu is empty until a
conversation exists, which for a fresh session means the first message.

**Resource autocomplete.** Typing `@` requests file, vault-page, and MCP-resource
matches from `GET /api/autocomplete?q=...`. The composer uses the generated
browser method and keeps the generated discriminated result types through menu
rendering and insertion. Files insert as `@path`, vault pages as `@[[Page]]`, and
MCP resources as `@mcp/server/name`. A response for an older query is ignored
when the user has already changed the token.

**Input focus.** The composer takes focus on a conversation switch, and again
when the agent finishes a turn — but only if the user hasn't moved focus
somewhere else in the meantime (canvas terminal, wiki editor, a widget). It
never grabs focus mid-turn. The policy lives in `static/lib/chat-focus.js`;
`app.js` consults it from the conversation store's `change` handler, which
fires on *every* WebSocket message, so a looser condition there steals focus
on each streamed chunk.

On a touch-primary device (`(pointer: coarse)`) the composer never takes focus
by itself: no conversation switch, no turn end, no initial load. The soft
keyboard would cover half the transcript while the user just wants to read, so
they tap the field when they mean to type. `⌘/` still focuses it. The query is
pointer-based rather than the 639px breakpoint because a landscape phone is
wider than the breakpoint but still keyboard-obscuring.

### Side Questions (Explanation Only)

During an active or long-running turn, users can ask out-of-band explanation questions without interrupting or steering the main agent loop (#1141).

- **Opening**: Click the "❓ Side question" button in the upper-right chat actions cluster or the ❓ button in the chat composer.
- **Isolated execution**: Side questions call `POST /api/conversations/{conv_id}/side-question`, streaming tokens via SSE (`text/event-stream`).
- **Snapshot context**: The model answers using a snapshot of the current conversation history up to the active iteration (including partial streamed text), but with all tools stripped and an isolated system prompt instructing explanation-only responses without tool invocations.
- **Independent lifecycle**: Side questions do not touch the conversation's busy flag or turn queue. Cancelling a side question does not affect the main agent turn, and cancelling the main turn does not cancel an in-flight side question.
- **Send to main conversation**: Clicking "Send to main conversation" on an explanation bubble copies the text into the main chat composer without auto-submitting.
- **Start new conversation**: Clicking "Start new conversation" on an explanation bubble promotes that exchange into a fresh top-level conversation (#2196). `POST /api/conversations/{conv_id}/side-question/spawn` seeds the new conversation with just the side exchange — the question as a user message, the answer as an assistant message — plus a system note citing the parent conversation (`conv://<parent_id>`). Parent history is not copied; cross-conversation read tools cover any further context needs. The new conversation inherits the parent's folder and is selected immediately.
- **Ephemeral**: Side questions and their follow-up history are session-only and never written to `archive.jsonl` or compaction history.

### Conversations

The sidebar lists conversations organized into folders:

The header's `Sidebar section` selector switches between Chats, Vault, Files, Schedules, Calendar, and Tags.

- **Create** new conversations
- **Open in a new tab** — Cmd-click (macOS) or Ctrl-click (Windows/Linux) a
  row, or middle-click it. The new tab opens `?conv=<id>`, the same deep link
  the app restores on startup, so each tab keeps its own session (#1515).
- **Rename** a conversation by double-clicking its row title (title only)
- **Move** a session into a folder, or back to the top level, in either way:
  - **Drag and drop** — drag a session's root row onto a folder row in the
    current listing, or onto an ancestor segment in the breadcrumbs ("Chats"
    means the top level). The target highlights while hovered. Dropping on
    the folder the session already occupies does nothing.
  - **Move to…** — the arrow action on a root row opens a picker listing
    "Top level" plus every user folder by full path, so nested folders are
    reachable without navigating there. The current folder is disabled. The
    picker is keyboard operable (Tab, Enter or Space, Escape to close) and
    works at mobile width.
  A session is its root conversation plus delegated subagents; children move
  with their root. Subagent rows have no move action, and Archived/System
  rows are neither move sources nor drop targets. A successful move refreshes
  both the folder listing and the session hierarchy; a failed move shows an
  error toast and leaves the listing unchanged.
- **Pin** a session to the top of the Chats view from its row menu. Pins are
  global: the session stays in the **Pinned** section above the folders even
  while browsing another folder, and pin order is preserved. Unpin from the
  same row in the pinned section, or archive/delete the session (both drop its
  pin). Pinned sessions are not repeated in the folder-scoped list they came
  from (#2144).
- **Archive** / **unarchive** conversations
- **Virtual folders**: Archived (preserving folder structure) and System (heartbeat, scheduled, delegated)
- Folder structure is per-user metadata — archive files stay in place
- Pins are per-user metadata stored alongside folder assignments

Selecting a session row (or a session search result, or the Home Lobby
button) dismisses the mobile sidebar drawer, so the opened conversation is
visible instead of hidden behind it (#2064). On desktop the drawer is not in
play; the list dispatches `conversation-select` and the sidebar closes itself.

**Session search (#1451).** The Chats tab has a search box above the listing.
Typing a phrase debounces 200 ms, then queries `GET /api/conversations/search`,
which scores the user's session titles and message content — not just titles.
Results replace the folder/session listing until the query is cleared (the ×
button or Escape), and each row shows the session title, a two-line excerpt
around the match, whether the excerpt came from the user or the assistant, the
updated time, and an Archived badge when applicable. Clicking or pressing Enter
on a result opens that conversation. Archived sessions are included by default
so older threads stay findable; system and other users' sessions are never
searched.

**Vault search (#2021).** The Vault tab has the same search-box interaction.
Typing debounces 200 ms, then queries `GET /api/vault/search`, which runs the
existing hybrid dense + FTS vault retrieval and returns ranked page content
hits. Results replace the browse/recent view until the query is cleared (the ×
button or Escape), and each row shows the page title, a short excerpt around
the match, and the page path. Clicking or pressing Enter opens the page.
`source_type` can narrow the backend filter (`page`, `user`, `journal`); a blank
query returns an empty result set rather than the whole vault.

**Files search (#2021).** The Files tab search box matches **file names and
paths only**, by case-insensitive substring over the workspace index. The
workspace has no content index, so the placeholder says "Search file names…"
and the empty state repeats that only paths are matched. This asymmetry with
vault search is intentional and capability-driven: vault content is indexed,
workspace files are not. Clicking a result opens the file; an empty query
restores the browse/recent view.

The create actions sit at the bottom of the sidebar list, below the scrollable
conversation/page list: **+ Chat / + Folder** on the Chats tab (top level only)
and **+ Page / + Folder** on the Vault tab's browse view (#1524).

**Periodic auto-titling (#1072).** New conversations start with the first
100 characters of the opening message as their title, which is often
scaffolding. After each completed agent turn the server checks in the
background whether that conversation's user-turn count has just hit a
cadence point (turns 2, 5, 10, 15, 20 — each attempted at most once per
server process). When it has, a short LLM call refines the title — the prompt
samples the opening messages (where the user states the goal) and the most
recent ones, with an omitted-middle marker when the two windows do not
overlap (#1979) — and the result is pushed to open clients as a
`conv_renamed` WebSocket event, so
the flat-list sidebar entry updates in place (re-sorted by `updated_at`)
without a refetch; the session hierarchy (#1274) gets a debounced refresh
when the renamed conversation is present in it. Only web conversations known
to the index are eligible — system and child conversations are never retitled.
A user rename (sidebar or `PATCH /api/conversations/{id}`) is a **permanent
opt-out**: it is recorded as `custom_title`, the index refuses non-manual
renames for such conversations, and the titler checks it before any LLM call,
so a title the user set is never overwritten.

**On-demand retitling (#1156).** Users can trigger title regeneration on demand
via the `/retitle` chat command or the "Regenerate title" (✨) action button on
active conversation rows in the sidebar. Both run as server-side side-effect
commands (no agent turn and no archive write), bypass cadence and exhaustion
sentinels, and update the index with `manual=False`. An explicit on-demand retitle
clears `custom_title` so subsequent periodic refinements continue running on
their normal cadence. On failure (e.g. empty conversation history or LLM error),
the command fails open with an error toast while preserving the existing title.

**Session hierarchy (#1115).** The sidebar groups conversations into
sessions: a root conversation plus its delegated subagent children
(`{root}--child-{hex}` conv ids). Children are discovered from the archive
layer (`iter_conversation_archives`) — they never receive ConversationIndex
entries — and are attributed to the owner of their root conversation, so a
session's folder is its root's assignment and archiving a root hides its
whole session. The frontend renders from `GET /api/sessions`
(server-grouped; refreshes on socket connect, folder navigation, turn
completion, conversation creation, and conversation mutations that affect
the active hierarchy — archive / rename / unarchive / move; delete needs
none, since a deleted conversation was already out of the hierarchy when
archived — plus a debounced refresh on background `conv_renamed` events,
#1274, #1443) and falls back to client-side grouping of the flat
conversation list when the endpoint is unavailable. Socket connect
refreshes the **viewed** folder, not the top level, so a reconnect does not
desync the store from the sidebar's folder (#1443). The sidebar's "+ Chat"
button and ⌘K both create in the current folder with the active model; a
successful create refreshes the hierarchy for **the folder it created in**
so the selected row appears without a reload (#1443). Listing responses
apply in request order: a superseded `GET /api/conversations` or
`GET /api/sessions` response cannot overwrite a newer one or move the store
to its folder (#1443).

Each session renders as a single parent row (#2013). The grouped data still
carries the children, but the sidebar no longer lists them: subagent rows,
their status badges and cancel control, and the session chevron all left the
list. #2033 replaces them with a compact indicator in the conversation
control bar that opens a panel of subagents with status, spawn time,
duration, and the child's title as its activity summary — see
[Subagent panel](#subagent-panel). Selecting a
child conversation still works by clicking a panel row, through the existing
URL and conversation routing, and the child transcript stays **read-only** —
only the parent conversation can be prompted (the client gates child-shaped
conv ids immediately; the server also refuses sends to child conversations).
Live child status comes from the pre-existing `conversation_status` WebSocket
events — children run through the conversation manager like any
conversation, so turn start/end and waiting-on-confirmation transitions
broadcast to the session owner's socket. A session's own `status` reflects
its root conversation only; children carry per-item status.

Each row carries one control: the kebab menu (#1704). On hover-capable
devices it rests hidden (`opacity: 0`) and appears on row hover or
focus-within, and stays visible while its menu is open (#2013). Touch
devices keep it visible at rest because the hover reveal is gated to a
`(hover: hover)` media query. Hiding through opacity rather than `display`
keeps the row geometry stable, so revealing the control does not reflow the
title.

**Tab title (#1503).** The document title names the selected conversation and
prefixes its activity: `●` while it waits on input or an approval, `◐` while a
turn runs, and no marker when idle. With nothing selected it is plain
`DecafClaw`. `lib/page-title.js` composes the string and `app.js` reapplies it
on every store `change`, so selection, listing refreshes, background renames,
and turn-status transitions all land. Each tab therefore names its own session,
which is what tells several open DecafClaw tabs apart. Listings are
folder-scoped, so the store remembers the last resolved title and the
`conv_selected` reply carries the conversation's name: an open tab keeps its
title after a deep link into another folder or when the sidebar navigates away.
Finished turns are not marked in the title: the selected conversation's status
returns to `idle` when its turn ends, so the sidebar's Done badge on
conversations you are *not* looking at is the completion signal.

**Tab favicon (#1288).** The tab icon mirrors the **selected** conversation's
activity, like the tab title: orange `!` while it waits on input or an
approval, blue ellipsis while a turn runs, and the unbadged default icon when
it is idle. Several open tabs therefore each show their own conversation
rather than every tab lighting up for one tab's background work. A `finished`
background turn does not badge: the selected conversation returns to `idle`
when its turn ends (exactly as in the title), so the sidebar's Done badge
remains the completion signal for conversations you are not looking at.
`lib/favicon-badge.js` draws the base 32px icon plus the badge on an offscreen
canvas and points every `<link rel="icon">` at the PNG data URI, restoring the
original hrefs on idle. Every favicon link is updated because a browser may
otherwise prefer the untouched 16/32px PNGs. Statuses of other conversations
are irrelevant to the favicon.

**Sidebar collapse.** The desktop sidebar's collapsed/expanded state is
per conversation, stored as `sidebar-collapsed:<conv_id>` in `localStorage`, so
several tabs showing different conversations keep independent widths. The
sidebar reads the conversation from `?conv=` before the store delivers one,
which avoids flashing the expanded sidebar on reload. The older global
`sidebar-collapsed` key is migrated to the conversation open when first read.
Collapse stays desktop-only; the mobile drawer always opens full width.

### Vault editor

WYSIWYG markdown editor for vault pages, accessible from the sidebar:

- **Browse** vault pages with folder navigation and breadcrumbs
- **Create**, **edit**, **rename/move**, and **delete** pages
- **Recent pages** list for quick access
- Open pages are automatically injected as context in the active conversation
- `@[[PageName]]` mentions in messages also inject page content
- **Wiki links in edit mode**: a plain click on a `[[link]]` navigates to the
  target page; Alt/Option+click opens a small popover with a link that
  navigates to the target and editable **Target** and **Display text** fields
  (both commit on **Apply** or Enter; Cancel/Escape/outside-click discards).
  A plain `[[text]]` link shows its text as the target, and clearing the
  target stores the plain form.
- **Standard markdown links**: a click on a `[text](url)` link opens the
  target in a new tab, in both edit mode — where ProseMirror's contenteditable
  would otherwise swallow the click — and view mode, so links cannot navigate
  the SPA away (#2195). The links carry a pointer cursor in the editor.
- **Frontmatter editing**: a metadata strip above the body shows `summary` and
  tags in view mode; edit mode swaps it for typed controls plus a raw-YAML
  escape hatch. The disclosure control sits at the start of the toolbar row in
  both modes, so it shares the breadcrumb line instead of claiming its own;
  the panel opens directly below that row. See [Editing frontmatter in the web UI](vault.md#editing-frontmatter-in-the-web-ui).
- **Auto-refresh on external changes**: a `vault_changed` WebSocket message
  (agent `vault_write`, journal append, or another client) refreshes the open
  page in place when the buffer is clean. Unsaved editor text, unsaved raw
  frontmatter, a typed metadata field that has not committed (blur), a queued
  metadata patch, an in-flight save, or an unresolved save error block the
  refresh; the next save's conflict path handles those. Metadata-only changes
  update the mtime without resetting the body editor's undo history.

### Files tab

The **Files** tab in the sidebar exposes the agent's workspace as a browsable file tree. See [Files tab](files-tab.md) for in-depth coverage.

- **Browse** workspace files and folders with breadcrumb navigation
- **Recent files** list sorted by last modification time
- Click a file to open it in the file viewer (text, image, markdown)
- Show/hide dotfiles with the "Show hidden" toggle
- Auto-refreshes on agent turn completion so newly-written files appear without manual reload

### Schedules tab

The **Schedules** tab lists all discovered scheduled tasks and lets you manage them without touching files directly:

- **List view**: each row shows the schedule name, a source tier badge (`bundled` / `admin` / `extra` / `workspace`), an "overridden" pill when a copy-on-write overlay is active, the cron expression, and the next estimated run time.
- **Enabled toggle**: a checkbox on each row lets you enable or disable a schedule instantly. Toggling writes a copy-on-write overlay at `data/{agent_id}/schedules/{name}.md` for skill-sourced schedules, or edits the standalone file in place for admin-standalone and workspace-tier schedules.
- **Row click → side panel editor**: clicking a row name opens the schedule in the `#wiki-main` side panel (the same surface as vault pages, workspace files, and agent config). The panel is mutually exclusive with those other views.

**Side panel editor** (`<schedule-page>`):
- **Header**: back arrow (closes the panel), name, source tier badge, "overridden" pill, a **"Run now"** button (fires the task immediately, bypassing the enabled flag and cron timer), and a "Reset to default" button when an overlay is shadowing a skill SCHEDULE.md.
- **Metadata panel** (`<schedule-metadata>`): every frontmatter field the schedule format supports — cron, channel, model, enabled, and required skills in the main section; allowed tools, shell patterns, email recipients, and pre-script in a permissions group. Each field saves on `change`; no separate Save button. The permissions group is marked and grouped, because at admin or bundled tier these pre-approve actions that would otherwise need confirmation; at workspace or extra tier they still restrict but grant no pre-approval, and the panel shows a note saying so — see [Schedules](schedules.md#permissions-are-tier-dependent).
- **Raw section**: a read-only view of the frontmatter as it sits on disk, plus a warning naming any key the parser does not recognize. Read-only because the field set is closed — anything typed there that is not a known field would be dropped on the next write.
- **Body editor**: a full `<wiki-editor>` for the prompt body. Autosaves after 1 second of inactivity or on Ctrl+S / focus-out. The editor sends the file's `mtime` as a `modified` field, but the server does not enforce conflict detection — concurrent edits are last-write-wins. Refresh before editing if you need the latest version.
- **Workspace-tier schedules**: fully editable. Changes write in-place to `workspace/schedules/{name}.md`.
- **URL deep-linking**: opening a schedule sets `?schedule={name}` in the URL. Pasting the URL in a new tab opens the same schedule page directly.
- **Switching schedules**: one `<schedule-page>` element serves every schedule, so a response for an earlier selection can arrive late. The panel ignores it: detail loads, post-save refreshes, metadata saves (including their errors), and reset reloads update the panel only while their schedule is still selected. The earlier save itself still completes and still dispatches `schedule-saved`.

The tab auto-refreshes on activation. Save/reset actions dispatch a `schedule-saved` window event that triggers an immediate silent list refresh.

### Calendar tab

The **Calendar** tab lists the user's pending calendar events across conversations, grouped by date. Each row shows the time, title, and target session. **New event** opens the editor in the shared `#wiki-main` side panel.

The editor has title, reason, date/time, timezone, an optional RRULE, an optional repeat-until, and a target selector. The target defaults to the selected conversation; **Dedicated session** takes a session key and title. Existing events can be saved, snoozed (15 minutes, 1 hour, 1 day), cancelled, or **run now**. Run now rehearses the event immediately and returns without advancing its schedule, so it is safe to press repeatedly on a recurring event; it is a fire-and-forget action, so open the target conversation to watch the turn. It is disabled for events that are no longer pending.

The tab has four views: **Day**, **Week**, **Month**, and **Agenda**. Previous, next, and today move the range for the selected view. The Month view is a grid; clicking a day opens that day in the Day view. The selected view and date live in the URL (`?calendar_view=week&calendar_date=2026-11-25`), so a reload or deep link restores them.

Occurrences are expanded from recurring events, so every occurrence in the range appears. Clicking an occurrence opens the event editor; the conversation chip on each row opens its target conversation, and the editor carries the same chip under **Runs in**. On narrow screens, Day and Agenda are the practical views; Week and Month may scroll horizontally.

The tab refreshes when it becomes active and after each mutation. Agent tool changes publish `calendar_changed`; every open tab refreshes without a page reload. See [Calendar](calendar.md#web-ui) for the API.

See [Schedules](schedules.md) for the full model, overlay semantics, and API.

### Tags tab

The **Tags** tab lists every tag in use across the vault, with usage counts, sorted by count descending:

- Click a tag to see the pages that carry it
- Click a page to open it in the wiki pane (same side panel as the Vault editor)
- The page open in the wiki pane is highlighted in any tag's page list that contains it; closing the pane clears the highlight
- Backed by `GET /api/vault/tags`

### Bookmarks

Pin the files, folders, vault pages, and vault folders you reach for
often. Bookmarks are stored server-side, per-agent, at
`data/{agent_id}/bookmarks.json` (outside the workspace), so they sync
across desktop, tablet, and mobile sessions.

- **Pinned Bookmarks section** in the Files and Vault sidebars, above
  the Browse/Recent view toggle. Each row shows a 📁 or 📄 icon plus
  the label; clicking (or Enter/Space) opens the target — folder rows
  navigate the sidebar, file rows open the file viewer, and vault page
  rows open the wiki pane.
- **☆/★ toggle on folder rows** in both sidebars — bookmark the folder
  the listing is currently showing.
- **☆/★ toggle in the viewer toolbars** (`<file-page>` and
  `<wiki-page>`) — bookmark the file or page you have open.
- A section renders only when its target has at least one bookmark; an
  empty section would be dead chrome.
- All components share one client cache (`lib/bookmarks-store.js`): one
  `GET /api/bookmarks` per page load, in-flight dedupe, subscribe for
  live updates after each toggle.

The endpoints are listed in the [REST API](#rest-api) section below.

### Keyboard navigation

The sidebar list rows in the Chats, Vault, Files, Tags, and Schedules tabs work from the keyboard:

- **Tab** moves between rows
- **Enter** or **Space** opens the focused row, the same as a click
- A focus ring shows on the row that has keyboard focus

### Model picker

Model selection splits into a generic popup primitive and two thin consumers
(#2011). The primitive knows nothing about models or conversations; each
consumer owns its own semantics and event.

**`<picker-popup>`** (`components/picker-popup.js`) owns the mechanism: the
trigger, the viewport-anchored panel with flip/clamp placement, the search
field, row rendering, keyboard navigation, and open/close lifecycle. It takes
`items` (flat) or `groups` (with headings), plus an optional `emptyItem`
pinned above the list while the search box is empty, and dispatches one
bubbling `pick` with `{ value, item }` per chosen row — including the
already-selected row and including `emptyItem`. It decides nothing about what
a value means; a caller's `""` passes through like any other. It performs no
fetches and holds no caller domain state.

**`<model-picker>`** is the conversation consumer:

- The desktop control strip above the composer.
- The mobile conversation menu (rendered inline, without a popup).
- The sidebar fallback shown when the control strip is hidden.

The trigger shows the conversation's active model, falling back to the global
default (marked `default`) when the conversation has no override. It warns when
the active model is not in the configured list and keeps that value selectable.
Opening the picker reveals a search field and provider groups supplied by the
server (`model_groups`, with ungrouped hand-authored configs in a final
`Custom` group). Search matches both the model key and the provider name.

Keyboard: Arrow Up/Down move the highlighted row, Enter selects it, and Escape
closes the panel and returns focus to the trigger. A click outside also closes
it. The panel is anchored below the trigger on wide screens and becomes a
viewport-bounded sheet on narrow screens. Picking a different model dispatches
one bubbling `set-model` event; picking the current model only closes the
panel. A conversation switch closes the panel. All visible state re-renders
from properties, so session switches and mid-session model changes stay in
sync (#1440). See [Model Selection](model-selection.md).

**`<model-select>`** is the settings consumer, used by the four model pointers
in **⚙ Agent Config → Models** (default, auto-approval, reflection, verifier).
It renders a flat `picker_models` list plus that field's own empty/inherit
label, and dispatches `model-select` with `{ value }`. Because it is a
separate element with no `convId`, a settings pointer has no path to
`store.setModel` — the two concerns cannot be crossed by getting a mode flag
wrong.

### Context inspector

Click the context usage bar in the sidebar to see a popover with:
- **Diagnostics tab:**
  - Waffle chart showing token allocation by source
  - Summary stats (estimated vs actual tokens, window size, compaction threshold)
  - Compaction controls: per-conversation auto-compaction threshold override via an absolute token budget or a ratio of the model context window, saved through `PATCH /api/conversations/{id}`; Reset clears the override back to the global / fixed-default threshold (see the [Context Composer](context-composer.md) docs and #1099)
  - Source breakdown table
  - Memory candidates with composite scores
- **Raw tab:**
  - View the canonical model request payload (`last_request.json`) prepared for the provider on the most recent LLM call
  - Model name, messages count, and tools count
  - Slot-grouped contributions (HEAD, DELTA, TAIL, EPILOGUE, WORKING MEMORY) with extension attribution badges and a **KV cache boundary** divider after HEAD (#1509)
  - Full formatted canonical messages and tools JSON
  - Copy button to copy the request JSON to the clipboard
  - **Conversation copy** — two adjacent buttons (Copy MD / Copy JSONL) mounted alongside the raw copy; each exports the full conversation transcript via the same export endpoint

The panel portals to a body-level `context-inspector-mount` div (the
[portal pattern](web-ui-mobile.md#no-position-fixed-inside-transformed-ancestors),
as in `notification-inbox`), so on mobile it escapes the transformed
sidebar's containing block instead of being clipped by it.

See [Context Composer](context-composer.md#context-inspection) for details.

### Subagent panel

The context meter's sibling (#2033). When the active session has delegated
children, a compact indicator sits beside the context meter in the
`chat-controls` strip: the total count plus an active / idle / done
breakdown (`3 · 1▲ 1○ 1✓`), tooltip and `aria-label` spelled out. Sessions
with no subagents gain no chrome — the indicator is absent, not empty.

Clicking the indicator (or the **Subagents (n)** item in the mobile
conversation-actions menu, since the strip is hidden at mobile width)
dispatches `toggle-subagent-panel`. The sidebar-owned `conversation-controls`
listens, mirroring how it owns `context-inspector`, and renders
`<subagent-panel>`: one row per child with status, the child's title as the
one-line activity summary, spawn time, and duration. Spawn time is clock
time for a child that started today, prefixed with its short date once the
span crosses midnight. Duration is wall time since spawn while the child
runs, and the spawn-to-last-archive-write span once it stops. Clicking a row
switches the conversation view to that subagent and closes the panel. The
panel closes on conversation change, the same discipline as the inspector:
a panel describing conversation A must not linger over conversation B.

The table pins the session's root conversation as its top row (#2292). While
a subagent is open, that row is the return path: clicking it switches the
conversation view back to the parent through the same `open-subagent` flow a
child row uses, and closes the panel. While the parent itself is open, the
row is highlighted as the current conversation (`aria-current`) and stays
inert — no duplicate navigation for the conversation already on screen. The
row carries the parent's status, title, spawn time, and duration when the
store has them; when the listing has not loaded them, the cells fall back to
em dashes rather than guessing values. The panel's frame gives the card
`0.75rem` of padding and keeps the title and close button on one flex row at
every width, matching the files-modified panel (#2202).

Data is the existing `GET /api/sessions` payload — the same session hierarchy
the sidebar renders, with each child's `kind` and `status`. There is no
second endpoint, and no LLM call derives the activity line: the child title
is the cheapest honest label, so a row goes stale only as fast as the
listing does. The panel portals to a body-level `subagent-panel-mount` div
for the same reason the inspector does; the portal render passes
`{ host: this }` so a row click's handler runs with this element as `this`
and its `open-subagent` event reaches the owner's listener.

The panel anchors near its trigger (#2281): while the control strip's
subagent indicator is in view, the component reads the indicator's viewport
rect and publishes it as `--sp-*` CSS variables — the same popover-style
proximity anchoring `<picker-popup>` and the files-modified panel (#2202)
use — flipping above the indicator when the space below is too small for a
usable table and re-anchoring on viewport changes. With no visible indicator
(the mobile conversation-actions menu hides the strip), the panel keeps its
default bottom-right placement, and mobile widths still present it as a
bottom sheet.

Two limits follow from the payload. **`done` is live-only:** the server's
session listing reports `idle | busy | waiting`, and `finished` exists only
in the store's map from a `conversation_status` push. After a page reload,
or once a finished child is opened, a completed child counts as idle and
its row reads "Idle" rather than "Done"; the distinction is lost by design,
not by a missing style. **Listings are folder-scoped:** the store remembers
the last resolved session's children the way it remembers the active
conversation's title (#1503), so browsing another folder keeps the
indicator instead of claiming "No subagents".

### Files modified panel

A shortcut to the resources a session touched (#2112, expanded in #2203). A
pen button in the `chat-controls` conversation action cluster (or the **Files
modified (n)** item in the mobile conversation-actions menu, since the strip
is hidden at mobile width) dispatches `toggle-modified-files-panel`. The
sidebar-owned `conversation-controls` listens and renders
`<modified-files-panel>`: one row per unique resource with the last touch's
action and clock time, grouped under **Workspace Files** and **Vault Pages**
section headers. A touch today shows the clock time; an earlier one gains its
short date.

The list is client-side and needs no new server state. Completed
resource-writing tool rows already carry a validated in-session link
(`ToolResult.links`, #1829) — workspace paths for `workspace_write`,
`workspace_edit`, `workspace_append`, `workspace_insert`, and
`workspace_replace_lines`; vault pages for `vault_write`, `vault_edit`, and
`vault_append` — and the panel derives the rows from the active conversation
transcript. A first write touch reports `created`; every other touch,
including a rewrite or an append/edit/insert, reports `modified`. Duplicates
within a kind collapse to their last touch, and rows sort newest first.
Read-only tools do not enter the list. Delete is not a source, so a deleted
file is never listed as a target.

Each row's path is a link carrying the same classes and data attributes
conversation links use (`workspace-link`/`wiki-link`), and row clicks route
through the shared `handleConversationLinkClick` (#2203): a plain click
dispatches `file-open` or `wiki-open` — the events the files/vault sidebars
send — so `app.js` opens the workspace file editor or the in-session wiki
viewer, and the panel closes. A modified click keeps the browser's new-tab
behavior on the link's href, like conversation links. The panel portals to a
body-level `.modified-files-panel-mount` div for the same
transformed-sidebar reason as the inspector and subagent panel, and closes on
conversation change.

The panel anchors near its trigger (#2202): while the control strip's pen
button is in view, the component reads the button's viewport rect and
publishes it as `--mfp-*` CSS variables — the same popover-style proximity
anchoring `<picker-popup>` uses — flipping above the trigger when the space
below is too small for a usable list and re-anchoring on viewport changes.
With no trigger in view (the mobile conversation-actions menu hides the
strip), the panel keeps its default bottom-right placement, and mobile
widths still present it as a bottom sheet.

### Copy conversation

The conversation copy buttons live inside the context inspector raw pane, not
as a floating button. Two adjacent plain buttons — **Copy MD** and
**Copy JSONL** (issue #1273 replaced the floating menu they used to be) —
each export the full conversation transcript. JSONL is the raw archive bytes
(lossless — paste into another LLM for diagnosis). Markdown is a rendered
transcript suitable for Obsidian, sharing, or PR descriptions. Both are
server-rendered via `GET /api/conversations/{id}/export?format=jsonl|markdown`
and written to the clipboard via `navigator.clipboard`. A toast confirms
success or surfaces the failure reason. The buttons hide when no conversation
is active.

The markdown form includes `user`, `assistant`, and `tool` turns plus a
short `> [background event]` blockquote for scheduled-task wakes;
metadata-only roles (system prompt, model markers, reflection,
confirmation prompts/responses, cancel/wake markers) are skipped.

### Config editor

Edit admin config files (`AGENT.md`, `HEARTBEAT.md`, etc.) directly in the browser. Changes are written to `data/{agent_id}/`.
The panel's file list and reads, plus the shared editor's config read/write
operations, use the generated API client. Config paths are encoded one segment
at a time so allowed nested schedule paths retain their `/` separators. Missing
local prompt files still open their bundled defaults with a null modification
time; the first save creates the local override.

### Theme

Light/dark mode toggle.

### Notifications

A bell icon in the sidebar footer renders a red badge when the agent has
emitted noteworthy events (heartbeat completion, scheduled task finish,
background process exit, compaction, reflection rejection). Updates arrive
in real time over the authenticated WebSocket — no polling — so multiple
open tabs stay in sync when one of them marks a notification read. The
bell seeds itself via `GET /api/notifications/unread-count` on mount and on
every WebSocket reconnect. Click the bell to see the last 20 records;
click a row to mark it read and jump to the associated conversation or
vault page. See [Notifications](notifications.md) for the full model, API,
and WebSocket event shapes.

### Canvas panel

A persistent side panel for living documents. The agent drives it with
always-loaded canvas tools (`canvas_new_tab`, `canvas_update`,
`canvas_close_tab`, `canvas_clear`, `canvas_read`); each tool call emits a
`canvas_update` event over WebSocket and the panel re-renders without a page
reload.

**Layout:** `conversation-sidebar | (wiki-main?) | chat-main | (canvas-main?)`.
The wiki panel and canvas panel can both be open simultaneously on desktop;
each occupies a draggable column to the right of chat.

**State:** per-conversation, persisted in
`workspace/sessions/{session_id}/{conv_id}/canvas.json` (sidecar). Loaded on
conversation-select via `GET /api/canvas/{conv_id}`. The panel state client and
the standalone canvas entry use the generated API contract for this snapshot;
tab identifiers, labels, widget types, and active-tab state stay typed while a
widget's `data` remains arbitrary JSON. User tab selection and close requests
use the generated body and path contracts as well.

**Tabs (Phase 4 multi-tab):** the panel holds multiple tabs. The agent
opens tabs with `canvas_new_tab` (returns a `tab_id`), updates by
`tab_id` with `canvas_update`, and closes by `tab_id` with
`canvas_close_tab`. `canvas_read` returns the full state including all
tabs. See [Widgets — canvas tools](widgets.md#canvas-tools-always-loaded-1)
for the full tool descriptions.

**Artifacts (#1253):** a `markdown_document` tab is a view of a durable
artifact. Its content lives in `artifacts.json` beside `canvas.json`, keyed by
`artifact_id`, and the tab carries that id instead of `data`. Closing a tab
hides the view and keeps the content; `canvas_new_tab(artifact_id=…)` reopens
it in a fresh tab (new `canvas_N`, so a tab-locked URL for the closed tab still
selects nothing). `canvas_update` on any view writes the shared artifact, so all
views of it show the new content. `GET /api/canvas/{conv_id}` still returns each
tab's hydrated `data` plus its `artifact_id`, so the client contract is
unchanged. The store is per-conversation: an artifact id from another
conversation does not resolve. Deleting an artifact (🗑 on the active artifact
tab, or `POST /api/canvas/{conv_id}/delete_artifact`) removes the content and
closes every tab viewing it; `GET /api/canvas` omits any tab whose artifact no
longer resolves, so a pruned store never renders an empty widget (#2083).

**Tab strip (desktop):** horizontal strip above the content area.
Each tab has a label (truncated) + `[×]` close button. Click a tab body
→ switch active; click `[×]` → confirm through the branded dialog (terminal
tabs warn that the shell session dies), then close. Active tab highlighted with
a bottom border.

**Tab list (mobile ≤639px):** the strip is replaced by a "Tabs (N) ▼"
disclosure button. Tapping it toggles a vertical list overlay; each row has
a label, active indicator, and `[×]` close. 44px tap targets on rows and
close buttons. See [Web UI — mobile conventions](web-ui-mobile.md#canvas-tabs) for details.

**Lifecycle:**
- `canvas_new_tab(widget_type, data, label?, artifact_id?, background?)` —
  append a tab; return `tab_id`. Foreground (default) selects it and
  reveals the panel. `background=true` keeps the current selection and a
  dismissed panel dismissed; the tab is still listed and the pill's unread
  dot can flag it. On an empty canvas the new tab becomes the active
  selection but the panel stays hidden until the user opens it.
- `canvas_update(tab_id, data)` — replace data on the identified tab;
  preserves panel-hidden state.
- `canvas_close_tab(tab_id)` — remove the identified tab; activates
  neighbor or hides panel if last.
- `canvas_clear()` — empty all tabs; hide the panel.
- `canvas_read()` — return `{active_tab, tabs: [{id, label, widget_type, data}, ...]}`.

**Resummon UI:** when canvas state exists but the panel has been dismissed,
a "📄 Canvas" pill appears in the conversation control strip's action cluster
(`<chat-controls>` `.actions-control`, right of the mode selector, above the
composer) — not floated over the chat area. Clicking it re-opens the panel. An
unread dot lights up on the pill if a `canvas_update` event arrived while the
panel was hidden. On mobile (≤639px) the strip is hidden (it vanishes into the
conversation-actions menu), so the Canvas action is reached through the menu's
Canvas item instead of the strip's pill.

**Dismiss behavior:** dismissing the panel persists to localStorage
per-conversation (key `canvas-dismissed.{conv_id}`); the canvas sidecar
itself is unaffected. The dismissed state is cleared on foreground `canvas_new_tab`
events, `canvas_clear` events, and resummon click. Background
`canvas_new_tab` events preserve it. It is preserved across page reload and
conversation-switch so the user's intent sticks.

**Standalone views:**
- `/canvas/{conv_id}` — full-screen render of the active tab. Follows
  `active_tab` changes via WebSocket (bare URL, backwards-compat).
- `/canvas/{conv_id}/{tab_id}` — tab-locked view of one specific tab.
  Does not follow active-tab changes; shows "Tab no longer exists" if
  the tab is closed.

Both are auth-gated with the same web-auth as the main UI. Useful for
sharing persistent links (e.g. to a Mattermost user who has a web token).
The standalone entry participates in the normal JavaScript type check and uses
the same generated state contract as the embedded panel.

**Resize:** drag handle on the left edge of `#canvas-main`. Width persists
to `localStorage["canvas-width"]`. Sidebar, wiki, and canvas dividers share
`setupResizeHandle` (`lib/utils.js`); it shows a full-viewport drag shield
while dragging so pointer events keep reaching the parent when the pointer
crosses an iframe widget.

**Mobile:** full-screen overlay (`position: fixed; inset: 0; z-index: 100`).
Mutually exclusive with the wiki overlay — most-recent-open wins. See
[Web UI — mobile conventions](web-ui-mobile.md#canvas-panel) for details.

See [Widgets — Phase 3](widgets.md#phase-3--canvas-panel-and-markdown_document)
and [Phase 4](widgets.md#phase-4--code_block-and-canvas-tabs) for the
widget mode contract and bundled widgets.

### Terminals

Type `/terminal [cwd]` in the chat input to open a real, interactive PTY
shell as a canvas tab. Human-only — the agent has no tools or code path to
spawn, attach to, or read from a terminal session. `/terminal` is a
server-side side-effect command: it spawns the shell and opens the tab
directly, with no LLM turn and no archive write. See [Web Terminal](web-terminal.md)
for the full architecture, security model, and configuration reference.

The **visor terminal** (issue #2172) is a second, Quake-style surface: a
wide, short drop-down shell pane that toggles over the chat via Ctrl+` /
F12 or the control-strip button, from the top or the bottom (user choice,
persisted in localStorage). It reuses the same `/ws/terminal/{conv_id}/visor`
endpoint with a stable session key, so the shell survives hide/reveal
toggles. See [Web Terminal — Visor pane](web-terminal.md#visor-pane).

## Architecture

### Frontend

Lit web components in `src/decafclaw/web/static/`:

| Component | File | Purpose |
|-----------|------|---------|
| `chat-view` | `components/chat-view.js` | Main chat area with message list |
| `chat-input` | `components/chat-input.js` | Message input with file upload progress and command autocomplete |
| `chat-message` | `components/chat-message.js` | Individual message rendering |
| `chat-controls` | `components/chat-controls.js` | Conversation control strip: model/context controls plus the conversation action cluster (issue #1190), the files-modified button (#2112), the visor toggle button (#2172), and the subagent indicator (#2033); on mobile (≤639px) the strip is replaced by the conversation-actions menu (issue #1192) |
| `conversation-sidebar` | `components/conversation-sidebar.js` | Sidebar shell: section selector, per-section panels (vault, files, schedules, calendar, tags), config footer; delegates the list to `conversation-list` and the controls to `conversation-controls` |
| `conversation-list` | `components/conversation-list.js` | Conversation hierarchy: folders, one parent row per session group, status badges, search, create actions (#1406) |
| `conversation-controls` | `components/conversation-controls.js` | Context inspector, subagent panel, and files-modified panel owned by the sidebar; `chat-controls`' meter summons the inspector via `toggle-context-inspector` (#1407), its indicator and files button summon the panels via `toggle-subagent-panel` (#2033) and `toggle-modified-files-panel` (#2112) |
| `subagent-panel` | `components/subagent-panel.js` | Subagent detail popover: status, title, spawn time, duration; a row click opens that child (#2033), and a pinned top parent row returns to the parent conversation — highlighted and inert when already viewing it (#2292) |
| `modified-files-panel` | `components/modified-files-panel.js` | Session resources popover: one row per workspace path or vault page, grouped under Workspace Files / Vault Pages sections with created/modified and last-touch time; row clicks route through `handleConversationLinkClick` into the in-session editor/wiki (#2112, #2203) |
| `wiki-editor` | `components/wiki-editor.js` | WYSIWYG markdown page editor (see [host contract](#the-wiki-editor-host-contract)) |
| `wiki-page` | `components/wiki-page.js` | Page viewer/renderer |
| `wiki-metadata` | `components/wiki-metadata.js` | Frontmatter panel content: view-mode summary + tags, edit-mode typed controls and raw YAML editor. The disclosure toggle is owned by `wiki-page` and rendered in the toolbar. |
| `context-inspector` | `components/context-inspector.js` | Context diagnostics popover |
| `notification-inbox` | `components/notification-inbox.js` | Bell icon + dropdown inbox panel |
| `config-panel` | `components/config-panel.js` | Admin config file editor |
| `confirm-view` | `components/confirm-view.js` | Confirmation dialog for tool approvals |
| `login-view` | `components/login-view.js` | Login screen |
| `canvas-panel` | `components/canvas-panel.js` | Canvas side panel and resummon pill |
| `theme-toggle` | `components/theme-toggle.js` | Light/dark mode switch |

Service layer: `AuthClient`, `WebSocketClient`, `ConversationStore`, `MessageStore`, `ToolStatusStore`, `CanvasState`.

Branded dialogs: `lib/confirm.js` provides `showConfirm()` / `showPrompt()`,
replacements for the native `confirm()` / `prompt()` (blocking, unbranded, and
invisible to browser tests). Folder, file, page, schedule mutation flows and
canvas tab close use them; `lib/toast.js` toasts replace native `alert()` for
their error paths (#1417). The dialog card is a DOM element tests can assert on.

#### The wiki-editor host contract

`<wiki-editor>` is shared by three hosts, each pointing it at a different API
prefix via `save-endpoint`:

| Host | `save-endpoint` |
|------|-----------------|
| `wiki-page` | `/api/vault/` (default) |
| `schedule-page` | `/api/schedules/` |
| `config-panel` | `/api/config/files/` |

Every request the editor makes — autosave, force-save, and the conflict
banner's **Reload** — goes to `{saveEndpoint}{page}`. A host that sets
`save-endpoint` must therefore serve both verbs there, and both responses must
put the editor's fields at the **top level**, since the component knows nothing
about any per-endpoint envelope. A `SAVE_ENDPOINTS` table (one row per endpoint)
drives the editor's GET/PUT while retaining this host contract:

- Vault `GET` returns the editable markdown as `body` and its mtime as
  `modified`; the generated vault branch reads those fields directly.
- Config `GET` returns the editable markdown as `content` and its mtime as
  `modified`; the generated config branch reads those fields directly.
- Schedule `GET` returns `body` and `modified`; its generated detail type also
  exposes the nested `schedule` record used by `schedule-page`.
- `PUT` accepts `{content, modified}` and returns `modified`.

Force-save omits `modified` for vault, config, and schedules. Vault and config
use that omission to skip optimistic concurrency — otherwise the shared
`check_mtime_conflict` helper compares the client's `modified` against the
file's current mtime, and drift > 1 ms → a 409 conflict with the current
mtime in the response body under `modified`. The schedule server already uses
last-write-wins and accepts `modified` only as an editor compatibility hint.
Config reload consumes `content` directly; it does not share the vault and
schedule `body` field.

The editor serializes its own saves. While a PUT is open, another autosave is
queued rather than dispatched; the queued PUT runs after the first response
adopts its new `modified`. Without that queue, typing during the 1-2 seconds a
vault write spent computing embeddings sent the pre-save mtime and latched the
spurious "Page was modified externally" banner (#1767). Vault writes now also
schedule indexing after the response, chained per page so an older embed cannot
land after a newer one; `<file-editor>` uses the same in-flight queue for
workspace files.

`/api/schedules/{name}` wraps its payload in `{"schedule": ...}` for
`schedule-page`, so it aliases `body` and `modified` to the top level for this
contract. Before [#666](https://github.com/lmorchard/decafclaw/issues/666)
Reload ignored `save-endpoint` entirely and always fetched `/api/vault/`,
which 404'd on a schedule or config file — or loaded a same-named vault page's
body into the wrong editor.

### Backend

The HTTP server (`src/decafclaw/http_server.py`) serves both the web UI and the Mattermost button callbacks. It uses Starlette/uvicorn and runs as an asyncio task in the same process as the bot.

- **REST API** — all conversation and vault management
- **WebSocket** (`/ws/chat`) — real-time chat streaming, history loading, model changes, turn cancellation
- **Static files** — serves the frontend from `src/decafclaw/web/static/`. Favicons and the app icon live in `static/icons/` (also served at `/favicon.ico` for clients that ignore the `<link>` tags); full-size logo artwork is in `docs/assets/brand/`. The index document and `/static` responses carry `Cache-Control: no-cache`, so a reload always revalidates (304 when unchanged) and a browser cannot keep running pre-fix JavaScript after a deploy (#1443).

#### Per-resource route modules

REST routes are organized per resource: one `src/decafclaw/web/<resource>_routes.py` module holds a resource's request/response models, its handlers, and an `APIRouter` that ties them together. `create_app` aggregates the routers into its route list instead of defining a resource's routes inline. The workspace resource (`web/workspace_routes.py`, serving the Files tab under `/api/workspace`) is the exemplar; the conversation resource (`web/conversation_routes.py`, serving `/api/conversations` and `/api/sessions`) follows the same shape. Resources not yet extracted still live in `http_server.py`.

Conventions for a route module:

- Handlers read their dependencies off `request.app.state` (populated by `create_app`) and take the authenticated username via `_authenticated`. The decorator is signature-transparent: it exposes the wrapped handler's parameters (minus `username`) and return annotation to FastAPI, so a decorated route declares its path/query params normally and keeps the operation ID, docstring, and response schema it would have without the decorator. Shared auth lives in the leaf module `web/http_auth.py` and OpenAPI schema helpers in `web/openapi_helpers.py`, so both `http_server` and the resource modules can import them at module level without a cycle; other cross-cutting helpers (e.g. `check_mtime_conflict`) stay in `http_server` and are imported at call time.
- Route registration order is part of the contract: the generated OpenAPI spec lists paths in that order, and `make check` fails on any drift. A router's routes must land in their historical positions — the workspace router is spliced around `/api/autocomplete` (a separate resource) in `create_app` to keep the app's final order unchanged.

### REST vs WebSocket

Conversation management is REST-only. WebSocket handles only real-time operations:

**REST** (stateless, standard HTTP):
- Conversation CRUD, folders, archiving
- Vault page CRUD, folder management
- File uploads
- Auth (login/logout/me)
- Config file management

**WebSocket** (persistent connection, real-time):
- Chat messages (send + streamed responses)
- History loading with pagination
- Conversation selection
- Model switching
- Turn cancellation
- Tool confirmation responses
- Conversation title updates (`conv_renamed`, pushed from background auto-titling)

#### Subscriptions are per-socket, and re-established on reconnect

The server fans per-conversation events out to the sockets that sent
`select_conv` for that conversation. A reconnect produces a *new* socket, which
is subscribed to nothing — so `ConversationStore` re-sends `select_conv` for the
current conversation on every `open` (#704). Without it, everything on the
per-conversation stream (`canvas_update`, sticky updates, tool status, streamed
output) is silently dropped until a full page reload.

The resubscribe deliberately does **not** go through `selectConversation()`,
which clears the message store and re-issues `load_history` — that would blank
the transcript and refetch 50 messages on every transient blip. The TUI does the
same thing from its `__reconnected` handler (`tui/src/App.tsx`).

Note that the standalone canvas page (`/canvas/{conv_id}`) uses its own raw
socket with no reconnect logic at all, so it is not covered by this.

#### Per-conversation event forwarders

`web/websocket.py` fans a conversation's manager events to subscribed sockets
through `_CONV_EVENT_FORWARDERS`, a registry keyed by event type. Each entry is a
small `(conv_ctx, event)` coroutine that projects one bus payload onto its
WebSocket frame, and `_dispatch_conv_event` ignores unregistered types
(`stream_done` needs no forwarder). Streamed chunks accumulate in one
`_StreamBuffer` per subscription; `_flush_stream_buffer` is the single place
that emits a pending segment as a `MESSAGE_COMPLETE` frame — at a new LLM
iteration, before tool calls, before a confirmation prompt, and on turn end.

## REST API

### Auth

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/auth/login` | Log in with a token |
| `POST` | `/api/auth/logout` | Log out (revoke session) |
| `GET` | `/api/auth/me` | Get current user info |

### Conversations

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/conversations?folder=` | List conversations + subfolders in a folder |
| `GET` | `/api/conversations/search?q=&limit=&include_archived=` | Search session titles and message content (default includes archived) |
| `GET` | `/api/sessions?folder=` | List sessions (root + delegated subagents) for the sidebar hierarchy; includes global `pinned` sessions |
| `GET` | `/api/sessions/{session_id}/conversations` | List one session's conversations (a subagent id resolves to its parent session) |
| `POST` | `/api/sessions/{session_id}/pin` | Pin a session to the top of the sidebar |
| `DELETE` | `/api/sessions/{session_id}/pin` | Unpin a session |
| `GET` | `/api/conversations/archived?folder=` | List archived conversations by folder |
| `GET` | `/api/conversations/system?folder=` | List system conversations by type |
| `POST` | `/api/conversations` | Create conversation (optional: folder, model) |
| `GET` | `/api/conversations/{id}` | Get conversation metadata |
| `PATCH` | `/api/conversations/{id}` | Rename and/or move to a folder |
| `DELETE` | `/api/conversations/{id}` | Delete a conversation |
| `GET` | `/api/conversations/{id}/history` | Get conversation history (paginated) |
| `GET` | `/api/conversations/{id}/context` | Get context diagnostics sidecar |
| `GET` | `/api/conversations/{id}/context/raw` | Get raw last request sidecar |
| `GET` | `/api/conversations/{id}/export?format=jsonl\|markdown` | Export raw archive or rendered transcript |
| `POST` | `/api/conversations/{id}/archive` | Archive a conversation |
| `POST` | `/api/conversations/{id}/unarchive` | Unarchive a conversation |

### Conversation folders

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/conversations/folders` | Create a folder |
| `DELETE` | `/api/conversations/folders/{path}` | Delete an empty folder |
| `PUT` | `/api/conversations/folders/{path}` | Rename/move a folder (merges on collision) |

Folder structure and pinned session ids are per-user metadata stored in `data/{agent_id}/web/users/{username}/conversation_folders.json`. Archive files stay in place.

### Vault

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/vault?folder=` | List pages and subfolders |
| `GET` | `/api/vault/recent` | Recently modified pages |
| `GET` | `/api/vault/search?q=&limit=&source_type=` | Ranked vault content hits from the hybrid dense + FTS backend; blank `q` returns nothing |
| `POST` | `/api/vault` | Create a new page |
| `GET` | `/api/vault/{page}` | Read a page |
| `PUT` | `/api/vault/{page}` | Write/rename a page |
| `DELETE` | `/api/vault/{page}` | Delete a page |
| `POST` | `/api/vault/folders` | Create a vault folder |

`GET /api/vault/{page}` returns `frontmatter` (parsed dict), `frontmatter_raw`
(the block's exact text, `""` when absent), and `body` (frontmatter-stripped).
It does **not** return `content`. `frontmatter_error` appears only when the
block fails to parse.

`PUT /api/vault/{page}` accepts `content`/`body` (body-only; the frontmatter
block is preserved verbatim), `frontmatter` (dict patch), or `frontmatter_raw`
(string, whole-block replace). The last two are mutually exclusive. The
response carries `modified` and the resulting `frontmatter` — `wiki-page` pushes
that `modified` into `<wiki-editor>` so the body autosave doesn't 409.

`GET /api/vault/search` returns `{results, complete}` where each result is
`{title, path, source_type, snippet, score}`. `limit` is clamped to 50;
`complete` is false when more hits exist than were returned. Stale index paths
whose file no longer exists are omitted.

### Bookmarks

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/bookmarks` | List the agent's bookmarks: `{files: [...], vault: [...]}` |
| `POST` | `/api/bookmarks` | Add or update a bookmark. Body `{target: "files"\|"vault", path, kind, label?}`; returns the updated payload |
| `DELETE` | `/api/bookmarks?target=...&path=...` | Remove a bookmark; returns the updated payload, 404 when absent |

Each entry is `{path, label, kind}`. `kind` must match `target` — `file`
or `dir` for `files`, `page` or `folder` for `vault` (400 otherwise).
`label` defaults to the path's last segment when omitted. POST is an
upsert keyed on `(target, path)`: re-POSTing updates `label`/`kind` and
never duplicates. Paths must be non-empty, relative, and free of `..`
and empty segments (400 otherwise).

See [Bookmarks](#bookmarks) for the UI.

### Workspace

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/workspace/search?q=&limit=` | Path-only filename search over the workspace index: `{results, complete}`. Blank `q` returns nothing; contents are not indexed |

See [Files tab](files-tab.md) for the browse, editor, and search UI.

### Uploads

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/upload/{conv_id}` | Upload a multipart `file`; the generated browser contract returns `{filename, path, mime_type}` |
| `GET` | `/api/workspace/{path}` | Serve a workspace file (images, media) |

### Config

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/config/files` | List editable config files |
| `GET` | `/api/config/files/{path}` | Read a config file |
| `PUT` | `/api/config/files/{path}` | Write a config file |
### Notifications

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/notifications` | List inbox records (newest first) with joined read-state |
| `GET` | `/api/notifications/unread-count` | Count of unread records — seed on bell mount + WebSocket reconnect (see [notifications.md](notifications.md#websocket-push)) |
| `POST` | `/api/notifications/{id}/read` | Mark a single record read (idempotent) |
| `POST` | `/api/notifications/read-all` | Mark all currently-visible records read |

### Canvas

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/canvas/{conv_id}` | Get full canvas state (active_tab + tabs array) |
| `POST` | `/api/canvas/{conv_id}/new_tab` | Append a new tab (widget_type, data, label?); returns `{ok, tab_id}` |
| `POST` | `/api/canvas/{conv_id}/active_tab` | Switch active tab; body `{tab_id}` |
| `POST` | `/api/canvas/{conv_id}/close_tab` | Close a tab; body `{tab_id}` |
| `GET` | `/canvas/{conv_id}` | Standalone view — renders active tab; follows active-tab changes via WebSocket |
| `GET` | `/canvas/{conv_id}/{tab_id}` | Standalone tab-locked view — renders one tab; doesn't follow active changes |

### Other

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/health` | Health check |
| `POST` | `/actions/confirm` | Mattermost button callback |
| `POST` | `/actions/cancel` | Mattermost cancel callback |

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `HTTP_ENABLED` | `false` | Enable the HTTP server (required for web UI) |
| `HTTP_HOST` | `0.0.0.0` | Bind address |
| `HTTP_PORT` | `18880` | Listen port |
| `HTTP_SECRET` | `""` | Shared secret for Mattermost button callbacks |
| `HTTP_BASE_URL` | `""` | External URL (auto-detected from host/port if empty) |

See [Configuration Reference](config.md#http) for the full `http` config group.

## Key files

- `src/decafclaw/http_server.py` — HTTP server, WebSocket endpoint; aggregates the per-resource route modules and still hosts routes not yet extracted
- `src/decafclaw/web/workspace_routes.py` — Workspace (Files tab) route module: models + handlers + router
- `src/decafclaw/web/schedule_routes.py` — Schedules route module: models + handlers + router
- `src/decafclaw/web/calendar_routes.py` — Calendar route module: models + handlers + router
- `src/decafclaw/web/notification_routes.py` — Notifications (inbox) route module: models + handlers + router
- `src/decafclaw/web/terminal_routes.py` — Terminal route module: the `/ws/terminal/{conv_id}/{tab_id}` WebSocket entry point + router
- `src/decafclaw/web/widget_routes.py` — Widget/canvas/sticky route module: models + handlers + router
- `src/decafclaw/web/vault_routes.py` — Vault route module: models + handlers + router (incl. legacy `/api/wiki` aliases)
- `src/decafclaw/web/http_auth.py` — Shared auth helpers for route modules
- `src/decafclaw/web/openapi_helpers.py` — Shared OpenAPI schema helpers for route modules
- `src/decafclaw/web/auth.py` — Token-based auth, `decafclaw-token` CLI
- `src/decafclaw/web/conversations.py` — Conversation index metadata
- `src/decafclaw/web/conversation_folders.py` — Per-user folder management
- `src/decafclaw/web/bookmarks.py` — Per-agent bookmark index (`data/{agent_id}/bookmarks.json`)
- `src/decafclaw/web/websocket.py` — WebSocket message handlers
- `src/decafclaw/web/static/` — Frontend components and service layer

## Generated API clients

`AuthClient.checkSession()` calls the generated client for `GET /api/auth/me`.
It returns the username and stores it in `currentUser`. An unsuccessful request
returns `null` and clears `currentUser`, including after an earlier success.
`AuthClient.login()` also uses the generated client. Its request contains a
string `token`, and its response contains a string `username`. Login stores
and returns the username and emits the existing login event. HTTP failures
raise `Invalid token` before body decoding. Transport and JSON parsing failures
propagate without changing the user or emitting an event.

`AuthClient.logout()` uses the generated logout method with `true` to discard
the response. It clears the user and emits logout after any HTTP response,
including an error status. It does not decode the body. A transport failure
leaves the user unchanged and emits no event. The default generated method
still exposes the `{ok: boolean}` success contract for callers that read it.

The standalone vault page calls `lib/vault-auth.js:checkVaultSession()`.
This module uses the generated `/me` method with `true` to discard the response
and participates in frontend type checking. It redirects to `/` on HTTP
failure. Successful responses require no JSON decoding, and transport failures
propagate without a redirect. The main session check retains its existing behavior.

Login request metadata describes the existing token body without adding runtime
validation. The backend retains manual body parsing, token validation, response
shapes, status codes, and session cookie attributes. Logout deletes that cookie.

Run `make gen-api-client` to regenerate the OpenAPI schema, TypeScript client,
and browser bundle from the current backend. The build uses the existing
OpenAPI generator and esbuild. It writes `lib/api-client/index.js` beside
`index.ts`. Browser imports use the JavaScript bundle. The frontend type check
uses the adjacent TypeScript definitions, so changes to consumed response
fields fail at the caller. The generated JavaScript bundle is excluded from
TypeScript's input scan because its generated TypeScript source supplies the types.

The generator normalizes multi-method route operation IDs, which FastAPI
otherwise derives from set iteration order and would flip on every run. The
bundle opens with a `DO NOT EDIT` header naming the regeneration command.

`make check-js` regenerates the client, then fails if any generated file
differs from what is committed (`git diff` over the schema, client tree, and
bundle) — the same pattern as `check-message-types`. `make check` also runs
the static module path tests after generation. Commit the generated schema,
types, and bundle with changes to the API; hand edits to generated files are
drift.

`sticky-state.js:setActiveConv()` also uses a generated method for
`GET /api/sticky/{conv_id}`. Its identifier is a required string. The response
has required, nullable `widget_type` and `data` properties; widget payloads
remain heterogeneous objects, with validation owned by the widget registry.
The generator installs `scripts/sticky_api_request.ts` as a transport adapter.
The adapter encodes the sticky identifier as one path segment and sends same-origin
session cookies. HTTP failures retain the cache silently. Transport and JSON
failures retain it and warn.

`ConversationStore.listConversations()`, `listArchivedConversations()`, and
`listSystemConversations()` use generated methods for their listing routes.
Each accepts an optional string `folder`. Empty and omitted folders select the
root without a query string. Other folder values use the generated query
serializer, including nested paths and names with spaces, Unicode, `&`, `+`, or `#`.

Each response contains `folder`, `folders`, and `conversations`. Regular items
contain `conv_id`, `title`, `created_at`, and `updated_at`. System items contain
`conv_id`, `title`, `conv_type`, and `updated_at`, without `created_at`.
Folder entries contain `name` and `path`. Active root virtual entries also
contain `virtual: true`. Generated types continue through the listing state,
getters, and sidebar. Successful responses pass through the listing models to validate required fields
before serialization. The backend preserves the existing wire fields and manual
folder validation, including whitespace trimming and HTTP 400 errors.

The listing reads also use the adapter for same-origin cookies and error handling.
Success replaces the corresponding listing state and publishes a change event.
HTTP failures leave state unchanged without a change event or error log.
Transport and JSON failures also leave state unchanged, with the existing error log.

`ConversationStore.renameConversation()` and `moveConversation()` use the generated
`PATCH /api/conversations/{id}` method. The identifier is a required string.
The JSON body accepts optional `title` and `folder` strings. Omitted and null
fields remain no-ops. The backend documents this body without replacing its
existing parser or coercion rules. Folder validation still returns HTTP 400,
and an invalid destination cannot rename the conversation first.

The response contains `conv_id`, `title`, `created_at`, and `updated_at`.
It includes `folder` only when the request supplies a non-null folder.
That value is trimmed, and an empty string selects the root. The handler keeps
its existing JSON response so schema defaults cannot add fields to it.
Rename merges the generated response into the typed listing and emits a change event.

Move passes `true` as the generated method's third argument to discard the
response body. This overload returns `void`, and its request types come from
the same generated signature. It refreshes the current listing after HTTP success,
even when the unused PATCH body is empty or malformed. The transport does not
decode that body. HTTP failures retain state silently. Network failures retain
the existing operation-specific error log. Rename also logs JSON decoding failures.
Neither failure path emits a change event.

The PATCH adapter sends same-origin cookies and encodes the identifier once as
one path segment. Authentication and ownership checks remain in the handler.
The folder and lifecycle operations below also use the adapter. Other operations use the
unmodified generated transport. Edit the adapter or generator source, then regenerate.

`ConversationStore.createFolder()`, `renameFolder()`, and `deleteFolder()` use
generated calls for `POST /api/conversations/folders` and
`PUT`/`DELETE /api/conversations/folders/{path}`. Create and rename require a
JSON `path` string; rename and delete require the original folder path.
The adapter encodes each path segment once, preserving nested paths, and sends
same-origin cookies. The backend keeps its existing parser, validation, status
codes, per-user storage, rename/merge behavior, and empty-only deletion.

Create returns `{ok: true, path: string}` with the trimmed path. Rename and
delete return `{ok: true}`. These response contracts remain available to
generated callers, but the store uses the derived `void` overloads: it only
needs HTTP success. Each store method returns a boolean and refreshes the
current listing after success. Failures log the server's JSON error, or the
network/JSON decoding error, and skip the refresh. Empty or malformed success
bodies remain ignored.

`ConversationStore.createConversation()` uses the generated `POST /api/conversations`
method. Its body contains a title and optional model and folder strings.
The backend documents these inputs but keeps its existing JSON parser, defaults,
coercions, and legacy `effort` fallback. Authentication runs before body parsing.
Creation returns HTTP 201 with `conv_id`, `title`, `created_at`, and `updated_at`.
The response includes `model` and `folder` only when they are nonempty.

The store inserts the typed metadata, selects the conversation, and sends any
queued message and attachments through the existing upload path.
`archiveConversation()`, `unarchiveConversation()`, and `deleteConversation()`
use generated calls with required string identifiers.
The adapter encodes each identifier once and sends same-origin cookies.
Their response contract is `{ok: true}`, but the store discards these unused
bodies through the generated `void` overloads.

Archive and delete clear selection and messages only for the selected conversation.
Archive refreshes the current listing. Restore and delete refresh the archived listing,
including its folder counts. Existing change events remain unchanged.
HTTP failures remain silent. Transport failures keep their operation-specific logs,
and creation also logs JSON decoding failures.
The backend preserves ownership checks, archive data, and folder assignments.
Deletion stops the target conversation's terminals before it removes files and assignments.

The context inspector and conversation copy buttons use generated methods for
`GET /api/conversations/{id}/context`, `GET /api/conversations/{id}/context/raw`, and `GET /api/conversations/{id}/export`.
The inspector keeps the generated diagnostics and raw response types in its state and rendering helpers.
Its source records, detail records, memory candidates, and cache statistics retain their types.
Absent optional diagnostics or raw requests stay absent. A 404 response still shows the empty state.
Other HTTP errors, network failures, and JSON decoding failures keep their existing messages.

Export requires a string identifier and a `jsonl` or `markdown` query value.
Both response formats are text. The generated export method uses a string-returning
transport in `scripts/sticky_api_request.ts`, so JSONL never goes through JSON decoding.
Clipboard text, success messages, and HTTP error messages remain unchanged.
The backend still returns 400 for missing or invalid formats and 404 for unavailable archives or conversations.
Both operations preserve authentication and conversation access rules.

Context and export contract tests change consumed diagnostics fields, identifiers,
and the format query. Each requires passing checks before the change and a type
error at the unchanged component afterward. Component tests cover optional data,
rendering, clipboard contents, and failures. Chromium runs the components against
real test routes and checks the received paths, queries, empty bodies, and session cookies.

The schedules sidebar, schedule page, metadata editor, shared body editor, and
model picker use generated operations for schedule list/detail/update/reset/run
and model list requests. Generated schedule records carry every rendered and
editable field through component state and helpers. The update request documents
both editor aliases (`content`, `modified`) and every patch accepted by
`write_overlay`; the handler still parses JSON manually, maps `content` to
`body`, rejects unknown keys with HTTP 400, and does not introduce FastAPI 422
responses.

Schedule requests encode the name as one path segment and send same-origin
session cookies. List and detail callers still treat malformed successful JSON
as failures. Toggle, run, and reset use generated `void` overloads where the UI
previously ignored successful bodies, so an empty or malformed 2xx body remains
successful. The page and editor still parse update responses because they use
the returned schedule or modification time. HTTP errors retain their existing
status or JSON-error messages; transport failures retain each caller's existing
warning, refresh, or UI-state behavior. Browser coverage verifies the real
backend routes, request bodies, 202 run responses, filesystem writes and reset,
editor remount, and model fallback without live credentials.

The browser integration tests in `tests/test_web_browser_scenarios.py` exercise
the generated client in real Chromium instances through `/static` against isolated
test servers with temporary data. They test session cookies, decoded folder queries,
PATCH paths, JSON bodies, conversation lifecycle, canvas tabs, vault editors, and
notifications. Static contract guards in `tests/test_api_client_contracts.py` enforce
that all backend API routes are represented in the generated client and that no
frontend files bypass the generated client with raw `fetch()` calls.
Route tests cover defaults, coercions, authentication, ownership, and lifecycle storage.
Before running `make test`, run `make install-js` and install the
browser with `uv run playwright install chromium`. Browser tests carry the
`browser` marker; `make test-browser` runs just them. CI runs that marker in a
separate `browser-test` job, which installs only the browser binary because the
runner image already provides the Chromium runtime libraries.

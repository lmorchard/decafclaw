# Web UI

Browser-based chat interface with a vault wiki editor, workspace file browser, schedule/calendar managers, model picker, and context inspector. Served by the same HTTP/WebSocket gateway that [decafclaw-tui](../../tui/README.md), [decafclaw-client](client.md), and the [Android voice client](../../contrib/android/README.md) connect to.

## Setup

Enable the HTTP server in `.env` or `config.json`:

```bash
HTTP_ENABLED=true
HTTP_PORT=18880
HTTP_SECRET=your-random-secret-here
```

Create a login token (`data/{agent_id}/web_tokens.json`, admin-managed):

```bash
uv run decafclaw-token create myusername
uv run decafclaw-token list
uv run decafclaw-token revoke dfc_...
```

Open `http://localhost:18880` and log in with username + token (`dfc_...`).

## Features

### Chat

Real-time streaming chat over `/ws/chat`:
- **Upload progress:** Attachment chips appear immediately with byte percentage via `XMLHttpRequest` (`lib/upload-client.js`); Send stays disabled while uploads are in flight.
- **Connection loss:** `WebSocketClient` reconnects with exponential backoff (1s → 30s). While disconnected, `#connection-overlay` dims the viewport and marks `#chat-layout` `inert` (`lib/connection-overlay.js`).
- **Outbound queue:** Frames sent while disconnected buffer in `WebSocketClient` and flush in order on `open`; failures mark optimistic bubbles `failed` ("⚠️ Not sent") and release busy state.
- **Scroll anchoring & re-pinning:** `chat-view.js` preserves scroll height when prepending older `CONV_HISTORY` pages and restores bottom-pinning across mobile visibility changes when the user was following the bottom.
- **Mid-turn switching:** Server tracks unarchived streamed text/thinking per conversation and sends `stream_state` after `conv_history` on select.
- **Thinking rows & footers:** Reasoning renders as collapsible `thinking` rows; assistant footers show token counts plus last-call TTFT and tok/s (`last_call: {ttft_ms, completion_tps, model}`, see [Metrics](../architecture/metrics.md)).
- **Silent wake rows:** `BACKGROUND_WAKE_OK` turns archive with `suppress_user_message: true` and render collapsed as `◇ wake · silent`.
- **Turn provenance capsules:** `PRE_COMPOSE` passive context (`facts`, `journals`, `vault`, `scratchpad`) renders as expandable capsule rows under the assistant header (toggled via `localStorage["decafclaw-show-context-provenance"]`).
- **Branch & Dissect:** Message hover/touch gutter exposes `⑂ Branch` (fork transcript up to that complete turn); errored/timed-out tool cards expose `🔬 Dissect` (fork to diagnose in an isolated worktree). See [Conversations](../memory/conversations.md#forking-from-a-message).
- **In-session links:** `[[Page]]` / `vault://...` open the Vault editor; `workspace://...` open the Files editor (modified-click opens in a new tab).
- **Command & resource autocomplete:** Leading `/` or `!` autocompletes user-invokable commands and MCP prompts (`list_commands` on conv-select/reconnect); `@` queries `GET /api/autocomplete?q=` for files (`@path`), vault pages (`@[[Page]]`), and MCP resources (`@mcp/server/name`).
- **Focus policy:** `static/lib/chat-focus.js` focuses the composer on conv switch and turn end unless focus moved elsewhere or the device is touch-primary (`(pointer: coarse)`). `⌘/` always focuses.

### Side Questions

Out-of-band explanation questions during or outside an active turn (`POST /api/conversations/{conv_id}/side-question`, SSE stream):
- Runs against a snapshot of conversation history with tools stripped and an explanation-only prompt; never acquires the turn lock or writes to `archive.jsonl`.
- **Send to main conversation** copies text into the composer; **Start new conversation** (`POST .../side-question/spawn`) creates a standalone conversation seeded with that Q&A and `conv://<parent_id>`.

### Conversations & Sidebar

The sidebar switches between **Chats**, **Vault**, **Files**, **Schedules**, **Calendar**, and **Tags**:
- **Sessions & folders:** Parent rows group each root conversation with its delegated subagents (`GET /api/sessions`). Folders, pins, and virtual **Archived** / **System** views store per-user metadata in `data/{agent_id}/web/users/{username}/conversation_folders.json` (archives stay in place).
- **Actions:** Create (`+ Chat` / `+ Folder`), open in new tab (`?conv=<id>`), double-click rename, drag-and-drop or **Move to…**, **Pin**, **Archive** / **Unarchive**, **Regenerate title** (✨ or `/retitle`).
- **Periodic auto-titling:** Refines titles at user-turn counts 2, 5, 10, 15, 20 unless the user manually renamed (`custom_title`).
- **Search:** Chats (`GET /api/conversations/search`, title + message content incl. archived), Vault (`GET /api/vault/search`, hybrid dense + FTS), Files (`GET /api/workspace/search`, path-only).
- **Tab title, favicon & collapse:** `lib/page-title.js` and `lib/favicon-badge.js` reflect selected conversation status (`●`/`!` waiting, `◐`/blue busy). Desktop sidebar collapse persists per conversation (`localStorage["sidebar-collapsed:<conv_id>"]`).

### Vault editor

WYSIWYG Milkdown editor (`<wiki-editor>`) for vault pages:
- Browse folders, recent pages, create/rename/delete, and toggle bookmarks.
- Open pages auto-inject into conversation context; `@[[Page]]` mentions also inject.
- Clicking `[[wiki-links]]` navigates; `Alt/Option+click` edits target/display text. `[text](url)` opens in a new tab.
- Frontmatter disclosure edits `summary`, `importance`, `tags`, `keywords`, or raw YAML (`PUT /api/vault/{page}`). See [Vault — Editing frontmatter](../memory/vault.md#editing-frontmatter-in-the-web-ui).
- `vault_changed` WebSocket events refresh clean buffers in place.

### Files, Schedules, Calendar, Tags, Bookmarks

- **Files tab:** Workspace browser and CodeMirror 6 editor. See [Files tab](files-tab.md).
- **Schedules tab:** Lists discovered schedules (`bundled` / `admin` / `extra` / `workspace`), toggle enabled, edit frontmatter/body (`?schedule={name}`), **Run now**, and **Reset to default** for overlays. See [Scheduled Tasks](../behavior/schedules.md).
- **Calendar tab:** Day/Week/Month/Agenda views (`?calendar_view=...&calendar_date=...`), create/edit/snooze/cancel/run events, auto-refreshes on `calendar_changed`. See [Calendar Events](../behavior/calendar.md).
- **Tags tab:** Vault tags sorted by frequency (`GET /api/vault/tags`) with click-through to pages.
- **Bookmarks:** Per-agent pinned files, folders, and vault pages (`data/{agent_id}/bookmarks.json`, shared via `lib/bookmarks-store.js`).

### Model picker

`<picker-popup>` powers two consumers:
- `<model-picker>` (conversation control strip, mobile menu, sidebar fallback) — grouped by provider + `Custom`, searchable, sends `set_model`.
- `<model-select>` (**⚙ Agent Config → Models**) — global `default_model`, `aux_approval_model`, `reflection_model`, and `verifier_model` pointers. See [Model Selection](../setup/model-selection.md).

### Control-strip popovers & panels

- **Context inspector:** Waffle chart, token breakdown, per-conversation compaction threshold override (`PATCH /api/conversations/{id}`), memory candidates, **Raw** `last_request.json` viewer (slots + KV cache boundary), and **Copy MD / Copy JSONL** export buttons. See [Context Composer](../architecture/context-composer.md#context-inspection).
- **Subagent panel (`<subagent-panel>`):** Appears when a session has delegated children; shows pinned root row + children with status/duration and switches view on click.
- **Files modified panel (`<modified-files-panel>`):** Lists workspace files and vault pages created/modified in the active transcript (`ToolResult.links`), clicking opens them in-session.
- **Notifications (`<notification-inbox>`):** Bell badge in sidebar footer, seeded via `GET /api/notifications/unread-count` and pushed via `notification_created` / `notification_read` WebSocket frames. See [Notifications](../behavior/notifications.md).
- **Config editor (`<config-panel>`):** Edits admin files (`AGENT.md`, `HEARTBEAT.md`, etc.) via `/api/config/files/`.
- **Canvas panel & Terminals:** Persistent right-hand multi-tab panel for widgets (`canvas.json` + durable `artifacts.json`), `/canvas/{conv_id}` standalone views, `/terminal` PTY tabs, and the `Ctrl+\`` / `F12` visor terminal. See [Widgets](widgets.md) and [Web Terminal](web-terminal.md).

## Architecture

### Frontend

Lit web components in `src/decafclaw/web/static/`:

| Component | File | Purpose |
|---|---|---|
| `chat-view` | `components/chat-view.js` | Message list, scroll anchoring |
| `chat-input` | `components/chat-input.js` | Composer, uploads, `/` & `@` autocomplete |
| `chat-message` | `components/chat-message.js` | Message, thinking, tool, and capsule rendering |
| `chat-controls` | `components/chat-controls.js` | Model/context strip + action cluster (mobile: `⋮` menu) |
| `conversation-sidebar` | `components/conversation-sidebar.js` | Sidebar shell & tab switching |
| `conversation-list` | `components/conversation-list.js` | Folders, session hierarchy, pins, search |
| `conversation-controls` | `components/conversation-controls.js` | Owns context inspector, subagent, and files-modified popovers |
| `subagent-panel` | `components/subagent-panel.js` | Session root + delegated children popover |
| `modified-files-panel` | `components/modified-files-panel.js` | Session modified workspace/vault resources popover |
| `wiki-editor` / `wiki-page` / `wiki-metadata` | `components/wiki-*.js` | Milkdown markdown + frontmatter editor/viewer |
| `context-inspector` | `components/context-inspector.js` | Diagnostics + raw request + copy export popover |
| `notification-inbox` | `components/notification-inbox.js` | Bell icon + dropdown inbox |
| `config-panel` | `components/config-panel.js` | Admin config file editor + Models tab |
| `confirm-view` / `login-view` / `theme-toggle` | `components/*.js` | Confirmations, login, theme switcher |
| `canvas-panel` / `visor-terminal` | `components/*.js` | Multi-tab canvas panel + drop-down visor terminal |

Service layer (`static/lib/`): `AuthClient`, `WebSocketClient`, `ConversationStore`, `MessageStore`, `ToolStatusStore`, `CanvasState`, `bookmarks-store.js`, `confirm.js` (branded `showConfirm`/`showPrompt`), `toast.js`.

#### The `wiki-editor` host contract

`<wiki-editor>` is shared across `wiki-page` (`/api/vault/`), `schedule-page` (`/api/schedules/`), and `config-panel` (`/api/config/files/`). Each host serves `GET`/`PUT {saveEndpoint}{page}` with top-level content (`body` or `content`) and `modified` fields. Both `<wiki-editor>` and `<file-editor>` queue at most one in-flight `PUT` at a time so concurrent autosaves never reuse a stale `modified` mtime.

### Backend & per-resource route modules

`src/decafclaw/http_server.py` (Starlette/uvicorn) serves static files (`Cache-Control: no-cache`), `/ws/chat`, and aggregates per-resource routers (`src/decafclaw/web/<resource>_routes.py`) alongside shared auth (`web/http_auth.py`) and OpenAPI helpers (`web/openapi_helpers.py`). Route registration order in `create_app` is part of the OpenAPI contract.

WebSocket (`web/websocket.py`) forwards per-conversation bus events via `_CONV_EVENT_FORWARDERS` and `_StreamBuffer`. Clients re-send `select_conv` on every WebSocket `open` to re-establish per-socket subscriptions without clearing history.

## REST API

All `/api/*` routes require session cookie auth (except `/api/auth/login` and `/health`).

### Auth

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/auth/login` | Log in with token |
| `POST` | `/api/auth/logout` | Log out (revoke session) |
| `GET` | `/api/auth/me` | Get current user |

### Conversations, Sessions & Folders

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/conversations?folder=` | List conversations + subfolders |
| `GET` | `/api/conversations/search?q=&limit=&include_archived=` | Full-text session search |
| `GET` | `/api/sessions?folder=` | List session hierarchies + `pinned` list |
| `GET` | `/api/sessions/{session_id}/conversations` | List conversations in a session |
| `POST` / `DELETE` | `/api/sessions/{session_id}/pin` | Pin / unpin session |
| `GET` | `/api/conversations/archived?folder=` | List archived conversations |
| `GET` | `/api/conversations/system?folder=` | List system conversations |
| `POST` | `/api/conversations` | Create conversation (`title`, optional `folder`, `model`) |
| `GET` / `PATCH` / `DELETE` | `/api/conversations/{id}` | Read, rename/move/set compaction override, or delete |
| `GET` | `/api/conversations/{id}/history` | Paginated history |
| `GET` | `/api/conversations/{id}/context` | Context diagnostics sidecar (`context.json`) |
| `GET` | `/api/conversations/{id}/context/raw` | Raw last request sidecar (`last_request.json`) |
| `GET` | `/api/conversations/{id}/export?format=jsonl\|markdown` | Export archive or markdown |
| `POST` | `/api/conversations/{id}/fork` | Branch or dissect from message/tool call |
| `POST` | `/api/conversations/{id}/side-question` | Ephemeral side question (SSE) |
| `POST` | `/api/conversations/{id}/side-question/spawn` | Promote side exchange to new conversation |
| `POST` | `/api/conversations/{id}/archive` \| `unarchive` | Archive / unarchive |
| `POST` / `PUT` / `DELETE` | `/api/conversations/folders[/{path}]` | Folder CRUD |

### Vault, Bookmarks, Workspace, Uploads

| Method | Endpoint | Description |
|---|---|---|
| `GET` / `POST` | `/api/vault` | List folder (`?folder=`) or create page |
| `GET` | `/api/vault/recent` \| `search` \| `tags` | Recent pages, hybrid search, or tag counts |
| `GET` / `PUT` / `DELETE` | `/api/vault/{page}` | Read (`frontmatter`, `frontmatter_raw`, `body`), write/rename, delete |
| `POST` | `/api/vault/folders` | Create vault folder |
| `GET` / `POST` / `DELETE` | `/api/bookmarks` | List, upsert, or delete file/vault bookmarks |
| `GET` | `/api/workspace/search?q=&limit=` | Workspace path search (also `/api/workspace*` in [Files tab](files-tab.md)) |
| `POST` | `/api/upload/{conv_id}` | Multipart file upload (`{filename, path, mime_type}`) |
| `GET` | `/api/autocomplete?q=` | Unified `@` autocomplete (files, vault pages, MCP resources) |

### Config, Models, MCP, Schedules, Calendar, Asides, Notifications, Canvas, Sticky, Widgets

| Resource | Endpoints | Reference |
|---|---|---|
| Config | `GET /api/config/files`, `GET`/`PUT /api/config/files/{path}` | — |
| Models | `GET /api/models`, catalog enable/disable/refresh/default routes | [Model Selection](../setup/model-selection.md) |
| MCP | `GET /api/mcp/servers`, toggle/suppress/restart routes | [MCP Servers](../tools/mcp-servers.md) |
| Schedules | `GET`/`PUT /api/schedules...`, `POST .../run`, `DELETE .../overlay` | [Schedules](../behavior/schedules.md) |
| Calendar | `GET`/`POST`/`PUT`/`DELETE /api/calendar/...` | [Calendar](../behavior/calendar.md) |
| Asides | `GET /api/asides`, `POST /api/asides/snooze`, `.../dismiss\|answer\|fork` | [Asides](../behavior/asides.md) |
| Notifications | `GET /api/notifications`, `.../unread-count`, `POST .../read`, `read-all` | [Notifications](../behavior/notifications.md) |
| Canvas | `GET /api/canvas/{conv_id}`, `POST .../new_tab\|active_tab\|close_tab\|delete_artifact`, `/canvas/{conv_id}[/{tab_id}]` | [Widgets](widgets.md) |
| Sticky & Widgets | `GET`/`POST`/`DELETE /api/sticky/{conv_id}`, `GET /api/widgets` | [Widgets](widgets.md) |
| Other | `GET /health`, `GET /metrics`, `POST /actions/confirm`, `POST /actions/cancel` | [HTTP Server](http-server.md) |

## Generated API client & testing

`make gen-api-client` exports the FastAPI OpenAPI schema (`openapi.json` / `openapi.yaml`), generates the TypeScript client, and bundles `src/decafclaw/web/static/lib/api-client/index.js` (`scripts/sticky_api_request.ts` supplies the cookie/text-safe transport adapter).

- `make check-js` regenerates the client, fails on any uncommitted drift (`git diff`), and runs `tsc --noEmit` over `static/`.
- `tests/test_api_client_contracts.py` enforces that every backend route is represented and no frontend module calls raw `fetch()`.
- `tests/test_web_static_module_graph.py` verifies static module imports; `make test-js` runs Vitest unit tests; `make test-browser` runs Playwright Chromium scenarios (`tests/test_web_browser_scenarios.py`, requires `uv run playwright install chromium`).

## Configuration & Key files

Config: `http.*` ([Configuration — `http` & `terminal`](../setup/config.md#http--terminal)).

Key files:
- `src/decafclaw/http_server.py`, `web/websocket.py`, `web/http_auth.py`, `web/openapi_helpers.py`
- Route modules (`src/decafclaw/web/`): `aside_routes.py`, `calendar_routes.py`, `config_routes.py`, `conversation_routes.py`, `mcp_routes.py`, `models_routes.py`, `notification_routes.py`, `schedule_routes.py`, `terminal_routes.py`, `vault_routes.py`, `widget_routes.py`, `workspace_routes.py`
- State/stores (`src/decafclaw/web/`): `auth.py`, `bookmarks.py`, `conversations.py`, `conversation_folders.py`, `conversation_fork.py`, `conversation_search.py`, `conversation_spawn.py`, `auto_titling.py`, `workspace_paths.py`
- Frontend: `src/decafclaw/web/static/`

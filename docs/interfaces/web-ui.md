# Web UI

DecafClaw includes a browser-based chat interface and Obsidian-compatible wiki editor at `http://localhost:18880` (configurable via `http.port`).

## Architecture

The frontend is a zero-build-step ES module application (`src/decafclaw/web/static/`) using Lit 3, Pico CSS v2, Marked, and Highlight.js. Third-party dependencies are bundled into `static/vendor/` via `make vendor`.

## Key Features

- **Chat & Streaming**: real-time token streaming over `/ws/chat`, thinking blocks, tool-call accordions, and markdown rendering.
- **Model & Mode Controls**: per-conversation model selector, task mode (`auto`, `inline`, `subagent`), and context window meter above the chat input.
- **Vault Editor**: WYSIWYG/raw markdown editor (`milkdown` / `codemirror`) in the canvas pane with `[[wikilink]]` navigation, backlinks, and search.
- **Files Tab**: browse, preview, edit, upload, and download files in `workspace/`. See [Files Tab](files-tab.md).
- **Canvas & Widgets**: interactive tool widgets (`<dc-widget-host>`), diff viewer, and `/terminal` PTY tabs. See [Widgets](widgets.md).
- **Conversations & Folders**: sidebar with folder organization, search, archive/unarchive, and side-question asides. Selecting a chat from anywhere — search results, notifications, deep links (`?conv=`), in-chat links, calendar events — navigates the sidebar to the chat's parent folder (#2358); the server names that home via `folder`/`section` on `conv_selected` (see [WebSocket messages](websocket-messages.md)).
- **Subagents & Context Inspector**: live subagent activity panel and `/api/conversations/{id}/context` token breakdown.
- **Keyboard Shortcuts**: `Cmd+K` / `Ctrl+K` quick switcher, `Cmd+/` focus input, `Escape` cancel/close.

## Route modules

REST endpoints live under `src/decafclaw/web/<resource>_routes.py` and are mounted by `create_app()` in `web/app.py`. TypeScript types and `static/lib/api-client/` are generated via `make gen-api-client` and checked by `make check-js`.

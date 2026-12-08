# Web Terminal

An interactive PTY shell rendered in the web UI as a canvas tab or drop-down visor pane. Strictly **human-only** — the agent has no tools or code path to spawn, read, or write to a terminal session.

## Opening a terminal

- **Canvas tab:** Click the Terminal button in the conversation control strip (or mobile `⋮` menu), or type `/terminal` / `/terminal <cwd>` in chat.
- **Visor pane:** Toggle with `Ctrl+\`` / `F12`, the control-strip visor button, or the pane's close button (`<visor-terminal>`, `localStorage["decafclaw-visor-position"]` top/bottom). Connects to `/ws/terminal/{conv_id}/visor` (`TerminalRegistry.ensure()` get-or-spawns and survives hide/reveal).

`/terminal` is a server-side side-effect command intercepted in `web/websocket.py` before LLM dispatch: it writes nothing to `archive.jsonl`, runs no LLM turn, and opens the tab via `canvas_update`. On success it is chat-silent (so the client's busy spinner isn't stuck waiting for `MESSAGE_COMPLETE`).

- Default CWD: `terminal.default_cwd` (falls back to `workspace_path`).
- Explicit `<cwd>` must resolve within `terminal.allowed_cwd_roots` (default `[workspace_path, $HOME]`).
- Per-conversation limit: `terminal.max_sessions_per_conv` (default 8).

## Architecture

- **`src/decafclaw/terminals.py`:** `TerminalRegistry` (on `app.state.terminal_registry`), keyed by `(conv_id, tab_id)`. Spawns via `pty.fork()` (chosen over `os.posix_spawn(..., setsid=True)`, which raises `NotImplementedError` on Linux).
- **`src/decafclaw/web/terminal_routes.py`:** `/ws/terminal/{conv_id}/{tab_id}` WebSocket gateway. Replays the per-session in-memory ring buffer (`terminal.buffer_bytes`), sends `buffer_replay_done`, and relays raw PTY bytes + `input`/`resize` frames.
- **Terminal widget (`web/static/widgets/terminal/widget.js`):** xterm.js-backed widget with WebSocket reconnect backoff and 150 ms debounced resize coalescing (`TIOCSWINSZ` applies the smallest `(cols, rows)` across all attached viewers and broadcasts `size_changed`).

### Dead sessions (`session_ended.reason`)

Canvas tabs persist in `canvas.json`, whereas PTYs live in server memory:
- `reason: "exited"` — shell exited normally; keep final output on screen and show a **Close tab** button (visor offers **Restart shell**).
- `reason: "no_session"` — server restarted or session vanished; canvas tab disposes xterm, toasts, and closes the tab locally before POSTing close; visor shows a retry banner.

## Security model

- **`terminal.enabled`:** Master switch checked by `/terminal` and `/ws/terminal/...` (WebSocket closes with `4003` when disabled).
- **Auth:** Session cookie verified via `get_current_user` (closes `4001` on invalid auth).
- **Agent isolation:** `tests/test_terminals.py::test_no_agent_side_imports` forbids importing `terminals` from `tools/` or `skills/`. `AgentTerminalHandle` exposes only `.get()` and `.kill()` (pinned by `test_agent_terminal_handle_exposes_no_pty_access`) so closing/clearing a canvas tab kills its PTY cleanly.
- **`agent_createable: false`:** Prevents `canvas_new_tab` from creating dead terminal tabs; `/terminal` and "Open in Canvas" pass `enforce_agent_createable=False`.

## Lifecycle and kills

PTY process groups (`SIGHUP` → `SIGKILL` via `killpg`) are terminated when:
1. Closing a terminal canvas tab (`canvas.close_tab` / `canvas.clear_canvas`)
2. Server shutdown (`shutdown_http_server` calls `registry.shutdown_all()`)
3. Conversation deletion (`registry.kill_sessions_for_conv(conv_id)`)

Scrollback is in-memory only (non-persistent across server restarts).

## Configuration

See [Configuration — `terminal`](../setup/config.md#http--terminal): `terminal.enabled`, `buffer_bytes`, `default_cwd`, `allowed_cwd_roots`, `shell_override`, `max_sessions_per_conv`.

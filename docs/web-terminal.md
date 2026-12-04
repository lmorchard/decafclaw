# Web Terminal

A real interactive shell (PTY) rendered as a canvas tab in the web UI. This is
a **human-only** surface — the agent has no tools, no code path, and no
import route to a running terminal session. It exists for Les to pop open a
shell alongside a conversation, not for the agent to run commands.

Tracking issue: [#442](https://github.com/lmorchard/decafclaw/issues/442).
Dev-session artifacts: [`docs/dev-sessions/2026-05-06-2042-web-terminal-canvas/`](dev-sessions/2026-05-06-2042-web-terminal-canvas/).

## Opening a terminal

Two ways, both human-only:

- Click the conversation actions control: the terminal button in the
  conversation control strip on desktop, or the Terminal item in the
  conversation actions menu summoned via the `⋮` button in the chat input on
  mobile. It appears once a conversation is
  active and sends `/terminal` over the normal chat WebSocket — the same path
  as typing it, no dedicated endpoint. Opens in the default CWD.

  On mobile the conversation actions menu also hosts the Model and Mode
  selects, since the whole conversation control strip is hidden behind the
  menu at ≤639px.
- Type `/terminal` or `/terminal <cwd>` in the chat input (use the typed form
  to pass a specific CWD).

`/terminal` is a
**server-side side-effect command** — it is intercepted in `_handle_send`
(`web/websocket.py`) before command dispatch, spawns the PTY, and opens a
canvas tab, all without an LLM turn and without writing anything to the
conversation's JSONL archive.

A successful open is **chat-silent**: the server sends *no* chat frame, and
the client (`conversation-store.js`) special-cases `/terminal` so it neither
sets the "busy" progress state nor echoes an optimistic user message. The tab
appears purely via the separate `canvas_update` channel. This decoupling is
load-bearing: because the command runs no agent turn, it never emits a
`MESSAGE_COMPLETE` frame — the signal that would clear the client's busy flag.
An earlier version emitted a `COMMAND_ACK` on success, which rendered a
"Running skill: terminal" bubble and left the progress spinner stuck forever
with nothing to clear it. Only the *error* paths send a chat message (an
inline `MESSAGE_COMPLETE`, which also clears busy).

- No argument → CWD defaults to `terminal.default_cwd` (falls back to the
  agent's workspace path).
- An argument is resolved as a path and checked against
  `terminal.allowed_cwd_roots` (see [Security](#security) below); a
  disallowed CWD returns an inline error message instead of opening a tab.
- Each conversation is capped at `terminal.max_sessions_per_conv` concurrent
  sessions.

`/terminal` is the first instance of a more general "side-effect slash
command" pattern: a command that produces an immediate UI/server effect
without going through the LLM or the archive. There's no separate
side-effect-command registry or HTTP route for this — it's a single `if
text.startswith("/terminal")` branch ahead of normal command dispatch.

## Architecture

Three pieces, all human-only:

- **`terminals.py`** — `TerminalRegistry`, an in-memory registry of
  `TerminalSession` keyed by `(conv_id, tab_id)`. One registry instance lives
  on `app.state.terminal_registry` for the life of the HTTP server process.
- **`GET /ws/terminal/{conv_id}/{tab_id}`** — a dedicated WebSocket route
  (`websocket_terminal` in `web/websocket.py`) that attaches a browser
  connection to a session: replays the ring buffer, then relays `input` /
  `resize` control frames from the client and raw PTY bytes back.
- **Terminal widget** — `web/static/widgets/terminal/widget.js`, an
  xterm.js-backed canvas widget. It owns reconnect-with-backoff for the WS
  (server restart, network blip) and renders a `[reconnecting…]` /
  `[session ended]` status line for terminal states the PTY itself can't
  render.

### Spawning: `pty.fork()`

The registry's `spawn()` uses `pty.fork()`. The child gets its own session
with the PTY as its controlling terminal (`login_tty` = `setsid` +
`TIOCSCTTY`), which is what makes job control work and lets `killpg()` tear
down the whole shell tree without touching the server. The child only
`chdir`s to the CWD and `execvpe`s the shell between fork and exec (the
environment is built in the parent to keep child-side work minimal).

We first tried `os.posix_spawn(..., setsid=True)` to avoid forking a
multi-threaded interpreter (which trips CPython's `DeprecationWarning: ...
forkpty() may lead to deadlocks in the child`). But `posix_spawn`'s `setsid`
is not available on all platforms — it raises `NotImplementedError` on Linux
(CI and the deploy target), which would break `/terminal` entirely there. So
we fork. Per project decision the fork's `DeprecationWarning` is **not
suppressed** in the spawn path; it is ignored by Python's default warning
filter in normal runs, so production terminal spawns never surface it.

The two tests that exercise a real spawn — `test_real_pty_echo_and_cleanup`
and `test_ws_handler_serves_real_spawned_session` — carry a message-matched
`@pytest.mark.filterwarnings` so the accepted warning does not dirty the
suite (#638). The exemption is deliberately **per-site, not suite-wide**: the
warning is acceptable only because *this* fork is written safely, so a
`forkpty` from an unaudited call site still shows up in pytest's warnings
summary. A new test that spawns a real PTY needs the mark added explicitly —
that is the point, not an oversight.

### Output and replay

The registry adds an `asyncio` reader on the PTY master fd. Each readable
wakeup reads up to 64 KB, appends it to a per-session in-memory ring buffer
(capped at `terminal.buffer_bytes`, oldest bytes dropped first), and
broadcasts the chunk to every attached WebSocket. When a new WebSocket
attaches (fresh connection, reload, or a second viewer), the server replays
the current ring buffer as binary frames followed by a `buffer_replay_done`
text frame — xterm.js reconstructs cursor position, colors, etc. from the
replayed ANSI stream.

On PTY EOF (child process exited), the registry reaps the child with
`waitpid`, broadcasts
`{"type": "session_ended", "reason": "exited", "exit_status": ...}` to every
attached connection, and removes the session from the registry.

### Dead sessions and the `reason` discriminator

Canvas tabs and PTY sessions have different lifetimes: a tab persists to
`canvas.json` on disk, while the session behind it lives only in
`TerminalRegistry`'s memory for the life of the server process. Nothing
reconciles the two, so **every terminal tab that outlives a server restart is
a tombstone** — the tab is still there, the shell is long dead.

`session_ended` therefore carries a `reason`, and the two values mean
materially different things:

| `reason` | Sent by | Means | Client behavior |
|---|---|---|---|
| `exited` | `TerminalRegistry._on_eof` | The shell ran and finished. Its final output is still on screen. | Keep the surface and the tab. Banner shows the exit status plus a **Close tab** button. |
| `no_session` | `websocket_terminal`, when `registry.get()` misses | The server has no such session — restart, or the sessions were killed out from under the tab. | Dispose the xterm surface, `showToast(...)`, and close the canvas tab via `closeTabById`. |

A `session_ended` with no `reason` is treated as `exited`. Closing a tab is
the destructive direction, so an ambiguous frame must not resolve to it.

The client-side detection in `widget.js` (`_onSessionEnded`) is the only
cleanup path — there is deliberately **no server-side startup sweep** of
stale terminal tabs. A tombstone in a conversation you never reopen simply
stays in `canvas.json` until a client actually attaches and discovers it.

Three details are load-bearing and easy to regress:

- **`closeTabById` removes the tab locally before POSTing.** The server
  confirms a close by broadcasting `canvas_update` over `/ws/chat` — but this
  path runs *because* the server restarted, which is exactly when that socket
  is least able to deliver. `conversation-store` does re-subscribe the fresh
  socket on reconnect (#704), so the broadcast is no longer delivered to
  nobody — but that happens on the reconnect's own backoff schedule, well
  after this close has already been POSTed and confirmed. Waiting on the push
  left the dead tab on screen until a full page reload. Anything reacting to a
  disconnect must not depend on that connection to finish the job.

- **`_disposeSurface()`, not just `_teardownSocket()`.** The xterm surface is
  a manually-appended light-DOM `div` with `height: 100%`, and `onopen`
  already called `_term.reset()`. Leaving it mounted renders an empty
  terminal over the entire pane — the original bug was exactly this: a dead
  terminal showed up blank, with the explanation squeezed out of sight
  underneath. `_teardown()` (unmount) and `_disposeSurface()` (drop the
  terminal, keep the element) are separate for this reason.
- **`order: -1` on `.dc-terminal-banner`.** `createRenderRoot()` returns
  `this`, so Lit's rendered output is always a *later* sibling than the
  imperatively-appended surface. The banner has to be reordered in the flex
  layer to sit above a surviving terminal (the `exited` case).

## Visor pane

Issue [#2172](https://github.com/lmorchard/decafclaw/issues/2172) added a
second human-only shell surface: the **visor**, a Quake-style drop-down
terminal pane that overlays the chat instead of living in a canvas tab.

- **Component**: `web/static/components/visor-terminal.js` (`<visor-terminal>`),
  mounted in `#chat-main` by `index.html`. Pure state helpers live in
  `web/static/lib/visor-state.js`; layout in `styles/visor.css`.
- **Opening / toggling**: the global shortcut (Ctrl+` — matched by key value
  and physical code — or F12) handled in `app.js`, the visor button in the
  `chat-controls` action cluster (mobile: the conversation-actions menu),
  or the pane's own close button. All three resolve to the same
  `toggle()`; the button and menu dispatch a `toggle-visor` document event.
- **Position**: top (drop-down shade from the header) or bottom (slide-up
  drawer above the chat input), user-toggleable from the pane's header. The
  preference persists in localStorage under `decafclaw-visor-position`
  (`loadVisorPosition` / `saveVisorPosition`). The pane is wide and short
  (`--visor-height: 38vh`) to prioritize column width over vertical
  scrollback.
- **Backend target**: the same local host shell as canvas terminals — the
  pane connects to `/ws/terminal/{conv_id}/visor`. `visor` is a stable,
  reserved tab id (canvas tabs use `canvas_N`), and `TerminalRegistry.ensure()`
  get-or-spawns the session behind it under the registry lock: the first
  open forks the shell, later opens reattach, and a server restart cleanly
  replaces it. The per-conversation cap and the `terminal.enabled` gate
  apply exactly as they do for `/terminal`.
- **State across toggles**: hiding only slides the pane off-screen
  (`transform` + `visibility`, never `display:none`); the element stays
  mounted, the WebSocket stays open, and the server-side ring buffer keeps
  accumulating — so reveal shows the live shell, not a reconnect. The pane
  retargets (drops the socket, reconnects) only when the active conversation
  changes while attached.
- **Dead sessions**: because the route get-or-spawns, `no_session` from the
  server means the spawn was *refused* (session cap, fork failure) — the
  pane shows a retry banner instead of closing anything. An `exited` shell
  keeps its final screenful readable and offers **Restart shell** (the
  reconnect get-spawns a fresh one).

## Security model

- **`terminal.enabled` is the trust boundary.** The `/terminal` command
  handler and the `/ws/terminal/...` route both check it and refuse (command:
  inline error; WebSocket: close code 4003) when disabled.
- **Web session cookie gate.** The WS route calls the same
  `get_current_user(websocket, config)` used by `/ws/chat`; missing/invalid
  auth closes with code 4001.
- **`allowed_cwd_roots` is defense-in-depth, not the primary boundary** — the
  shell itself can `cd` anywhere the OS user can. It only constrains where
  `/terminal <cwd>` is allowed to *start*. Resolution is a
  `Path.resolve()` + `Path.parents` containment check (`_is_within` in
  `web/websocket.py`) against each configured root; empty config defaults to
  `[workspace_path, $HOME]`.
- **Per-conversation session cap** (`terminal.max_sessions_per_conv`) bounds
  how many PTYs one conversation can accumulate.
- **The agent has zero read/write/attach access, structurally, not just by
  convention.** `terminals.py` is never imported by anything under `tools/`
  or `skills/` — there are no terminal tools, no terminal skill, and no way
  for an agent turn to reach the `TerminalRegistry` directly. This is
  enforced by `tests/test_terminals.py::test_no_agent_side_imports`, which
  greps every file under `tools/` and `skills/` for an import of `terminals`
  and fails the build if one appears.
- **The agent *can* kill a PTY, but only through a narrowed façade.**
  `AgentTerminalHandle` (in `terminals.py`) exposes just `.get()` and
  `.kill()` — no `spawn`/`attach`/`write_input`/`set_viewport`/
  `shutdown_all()`. `ConversationManager` sets it on `ctx.terminal_registry`
  (mirroring `ctx.request_confirmation`), and the always-loaded canvas tools
  pass it through to `canvas.close_tab()` / `canvas.clear_canvas()` so
  closing or clearing a terminal tab kills its shell instead of orphaning
  it — see [Lifecycle and kills](#lifecycle-and-kills).
  `tests/test_terminals.py::test_agent_terminal_handle_exposes_no_pty_access`
  asserts the façade's shape conjunctively (has `get`/`kill`, lacks every
  PTY-access method) so a future addition to `TerminalRegistry` can't leak
  through unnoticed.
- **The agent cannot create a terminal tab.** The terminal `widget.json` sets
  `"agent_createable": false`; `canvas.new_tab()` checks that flag for
  agent-facing callers (the `canvas_new_tab` tool) and rejects the call, so
  `widget_type="terminal"` never produces a PTY-less "dead" tab from agent
  code. The `/terminal` command handler and the "Open in Canvas" HTTP
  endpoint are trusted human-only callers and pass
  `enforce_agent_createable=False` to opt out of that check.

## Lifecycle and kills

A session's PTY process is killed (`SIGHUP`, then `SIGKILL` after a short
grace period via `killpg`) in exactly three places:

1. **Closing the tab.** The canvas panel's `[×]` on a terminal tab shows a
   plain client-side `window.confirm("Close tab \"...\"?")` dialog before
   calling `closeTabFromUi`. This is *not* the persistent server-side
   confirmation infrastructure used elsewhere (shell-command approvals,
   skill activation) — that infra always writes two rows to the JSONL
   archive and can't resurrect an in-memory PTY on reload, both of which
   contradict this feature's "no archive writes" and "process survives
   reload" goals. `canvas.close_tab()` detects `widget_type == "terminal"`
   and kills the underlying session when a registry is passed in — the
   client-side close path passes the real `TerminalRegistry`; the
   agent-facing `canvas_close_tab` tool passes the narrower
   `AgentTerminalHandle` façade (see [Security model](#security-model)).
   `canvas.clear_canvas()` does the same for every terminal tab when
   clearing the whole canvas.
2. **Server shutdown.** `shutdown_http_server()` calls
   `registry.shutdown_all()` before uvicorn stops, killing every live
   session — they're child processes of the server, not the OS session, and
   would otherwise be orphaned.
3. **Conversation deletion.** The delete-conversation REST handler calls
   `registry.kill_sessions_for_conv(conv_id)` before removing the
   conversation's files out from under a shell that might have its CWD
   inside them.

**No disk-persisted scrollback.** The ring buffer is in-memory only. A
browser reload or a second viewer replays it fine (the process is still
running); a server restart kills the process and the buffer along with it —
there is no cold-restart replay by design (non-goal, see spec). What the
restart *does* get is a clean exit: the tab detects the missing session and
removes itself, see [Dead sessions](#dead-sessions-and-the-reason-discriminator).

## Multi-attach and resize

Multiple browser views — the in-canvas tab and a popped-out standalone
window (`/canvas/{conv_id}/{tab_id}`) — can attach to the same session
simultaneously, tmux-style. Each attached WebSocket registers its own
viewport size; the server computes the smallest `(cols, rows)` across all
attached viewports and applies that to the PTY via `TIOCSWINSZ`, then
broadcasts `size_changed` so every client can letterbox if its own viewport
is larger. This means a small popped-out window can force the in-canvas
view (and any program relying on terminal size) down to its dimensions.

The widget **debounces** resizes (`_scheduleResize`, 150 ms) and only sends a
`resize` frame when the fitted `(cols, rows)` actually changed. This matters
because the canvas panel animates its width (`transition: width 0.25s` in
`canvas.css`) whenever a conversation is switched, so the widget's
`ResizeObserver` fires roughly once per animation frame. Without coalescing,
the terminal would walk the PTY through every intermediate width — and each
genuine `TIOCSWINSZ` makes the shell reprint its prompt, so a single switch
produced a cascade of prompt lines at ramping widths in the scrollback. The
initial post-replay size (sent after `buffer_replay_done`) goes through the
same debounce, not an immediate fit: a (re)connect lands mid-animation, and an
immediate fit would grab a garbage intermediate width (e.g. 2 columns) and
ship it to the PTY.

The canvas host keeps every open tab's widget mounted (not just the active
one) and toggles visibility instead of tearing widgets down on tab switch —
this is what lets the terminal's WebSocket survive switching to another tab
and back. Reconnect-with-backoff and ring-buffer replay in the widget still
cover the cold-start cases (page reload, opening the standalone window
fresh) regardless.

### Known limitations

- **Input interleaving across multi-attach.** All attached views send raw
  keystrokes to the same PTY; there's no per-view input arbitration. Typing
  in a background (non-focused) view while another view is also live can
  interleave keystrokes into the shell's current input line. Treat
  multi-attach as "watch together," not "type from two keyboards at once."
- **No disk-persisted scrollback across server restart** (see above) — an
  accepted non-goal, not a bug, but worth remembering if you're relying on
  scrollback for anything durable. The tab self-closes rather than lingering.
- **Tombstone tabs are only reaped on attach.** A terminal tab in a
  conversation you never reopen after a restart stays in that conversation's
  `canvas.json` indefinitely — the client has to look at it to clean it up.
  Harmless (the tab is a few bytes of JSON) but it means "no terminal tabs
  exist" is never an invariant you can rely on server-side.

## Configuration

`TerminalConfig` (`config_types.py`), resolved via `TERMINAL_*` env vars
(env vars take priority over `data/{agent_id}/config.json`, per the usual
[resolution order](config.md)):

| Field | Env var | Default | Meaning |
|---|---|---|---|
| `enabled` | `TERMINAL_ENABLED` | `true` | Master switch — the trust boundary. `/terminal` and the WS route both refuse when `false`. |
| `buffer_bytes` | `TERMINAL_BUFFER_BYTES` | `10 * 1024 * 1024` (10 MiB) | Per-session ring buffer cap; oldest bytes dropped first. |
| `default_cwd` | `TERMINAL_DEFAULT_CWD` | `None` (→ workspace path) | CWD used when `/terminal` is invoked with no argument. |
| `allowed_cwd_roots` | `TERMINAL_ALLOWED_CWD_ROOTS` | `[]` (→ `[workspace_path, $HOME]`) | Allow-list of roots a requested CWD must resolve under. |
| `shell_override` | `TERMINAL_SHELL_OVERRIDE` | `None` (→ `$SHELL` or `/bin/sh`) | Force a specific shell regardless of the server process's environment. |
| `max_sessions_per_conv` | `TERMINAL_MAX_SESSIONS_PER_CONV` | `8` | Per-conversation cap on concurrent sessions. |

## Storage

Terminal tabs live in the same per-conversation canvas sidecar as every
other canvas tab: `workspace/conversations/{conv_id}/canvas.json` (see
[Canvas panel](web-ui.md#canvas-panel)). The tab's `data` is
`{session_id, cwd, shell}` — enough to identify the session, but the PTY
itself (fd, buffer, live process) is never persisted; it only exists in the
`TerminalRegistry`'s memory for the life of the server process.

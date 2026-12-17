# Web Terminal

`/terminal` opens a human-only PTY shell in a Web UI canvas tab. The agent never sees terminal input or output, and nothing is written to `archive.jsonl`.

## How it works

1. The user runs `/terminal` in the Web UI chat input (`slash-commands.js`).
2. The browser opens a `terminal` canvas tab (`terminal-view.js` with `xterm.js` + `fit` + `web-links` addons).
3. `terminal-view.js` connects over WebSocket to `/ws/terminal/{session_id}` (`web/terminal_routes.py`).
4. `terminals.py` spawns a PTY (`pty.openpty()` + `os.execvpe` with `TERM=xterm-256color`) in `config.workspace_path`.

## Boundary and safety

- **Human-only**: `tools/` and `skills/` must never import `terminals.py`. `tests/test_terminals.py` enforces this boundary.
- **Auth**: `/ws/terminal/{session_id}` requires the same Web UI auth cookie or bearer token as `/ws/chat`.
- **Idle and shutdown**: idle PTY sessions reap after `terminal.idle_timeout_sec` (default `1800`). On server shutdown, `runner.py` kills all active PTYs before stopping Uvicorn.
- **No-op on non-POSIX**: PTY support requires POSIX `pty` and `termios`.

## Configuration

The terminal rides the `terminal` and `http` groups — see [Configuration — http & terminal](../setup/config.md#http--terminal).

## See also

- [Web UI](web-ui.md)
- [Tool Reference](../tools/reference.md)
- Tests: [`tests/test_terminals.py`](../../tests/test_terminals.py), [`tests/test_canvas.py`](../../tests/test_canvas.py)

# Browser Sensory Bridge

The sensory bridge connects the DecafClaw browser companion extension
(epic [#2143](https://github.com/lmorchard/decafclaw/issues/2143), #2152)
to the daemon over a local WebSocket. The extension keeps an ephemeral
active-tab buffer client-side; the daemon answers **on-demand** page queries
through the tools `browser_get_active_tab` and `browser_read_selection`.
Nothing is tracked passively — no keystroke or form monitoring exists in the
chain, and the extension only speaks when a tool call asks it to.

It lives in [`src/decafclaw/browser_bridge.py`](../../src/decafclaw/browser_bridge.py)
(daemon side: route + RPC) and
[`src/decafclaw/tools/browser_tools.py`](../../src/decafclaw/tools/browser_tools.py)
(the two tools). The extension side is
[`contrib/browser-extension/`](../../contrib/browser-extension/) — a
per-platform MV3 manifest pair (Chrome `sidePanel` / Firefox
`sidebar_action`); its `background.js` implements the client half of the
protocol below, plus tab fingerprints and the Linkding-save POST. See
[Browser Extension](browser-extension.md).

## How it works

### Endpoint and auth

`GET /ws/browser` (WebSocket upgrade) on the daemon's HTTP server
(`http.host` / `http.port`, default `127.0.0.1:18880`).

Authentication goes through one shared resolver
([`decafclaw.web.auth.extract_credential`](../../src/decafclaw/web/auth.py),
#2781) that serves every session-authenticated surface: the `dfc_` token is
accepted as an `Authorization: Bearer` header (the framed Web UI's `/api`
calls), as a `?token=` query parameter (`/ws/browser` and `/ws/chat` —
service workers and browser WebSocket clients cannot set cookies on a WS
handshake), or as the `decafclaw_session` cookie for ordinary tabs.
Unauthenticated sockets are closed with code `4001` before accept. The token
— not network position — is the boundary; the extension's `host_permissions`
are loopback-only.

### Threat model

A stolen `dfc_` token **equals a stolen session**: it authenticates exactly
like the session cookie on every surface, for as long as it lives. The token
is only as safe as its storage — the framed Web UI keeps it in
`sessionStorage` for the iframe origin (per-tab, never written to disk), and
the extension holds its own copy. There is no expiry and no automatic
rotation: rotation is **manual**, by creating a replacement with
`decafclaw-token create <username>` and revoking the old one with
`decafclaw-token revoke <token>`. Revocation takes effect on the next
request; sockets already accepted stay open.

### Wire protocol

JSON text frames in both directions.

Extension → daemon:

| Frame | Meaning |
| --- | --- |
| `{"type": "hello", "client": {"name": ..., "version": ...}}` | Optional; logged on connect. |
| `{"type": "response", "id": <request id>, "ok": true, "result": {...}}` | Answers a request. |
| `{"type": "response", "id": <request id>, "ok": false, "error": "..."}` | Reports a failure (e.g. tab closed). |
| `{"type": "ping"}` | Keepalive; answered with `{"type": "pong"}`. |

Daemon → extension:

| Frame | Meaning |
| --- | --- |
| `{"type": "request", "id": <uuid hex>, "method": "get_active_tab" \| "read_selection", "params": {}}` | An on-demand page read. |

Semantics pinned by the daemon:

- Requests are routed **per user**: each connection is scoped to the
  authenticated token's username, and a request is served only by the most
  recently connected client for the requesting user (a browser restart
  supersedes that user's stale connection without waiting for its timeout).
  A user with no connected client gets "no browser extension is connected"
  rather than another user's page context, and a response is accepted only
  from the client the request was sent to.
- A request waits at most `http.browser_bridge_timeout_sec` (default 10 s);
  on expiry the daemon reports a timeout and ignores the late answer.
- If the client disconnects mid-request, pending requests fail with a
  disconnect error; a client-less daemon makes the tools return
  `[error: no browser extension is connected ...]`.
- Unknown/late/malformed frames are ignored, never fatal.

### Result payloads

`get_active_tab` → `result` (all fields optional):

```json
{
  "url": "https://example.com/article",
  "title": "Example Article",
  "byline": "Ada Lovelace",
  "published_date": "2026-12-01",
  "description": "Meta description.",
  "text": "Readable-text excerpt (Mozilla Readability on the extension side)."
}
```

`read_selection` → `result`:

```json
{
  "text": "the selected snippet",
  "before": "anchor text before the selection",
  "after": "anchor text after the selection",
  "url": "https://example.com/article",
  "title": "Example Article"
}
```

An empty/absent `text` means "nothing selected"; the tool says so instead of
erroring. The daemon caps the excerpt at 20,000 chars and each anchor at 300
chars before handing anything to the model.

### The tools

`browser_get_active_tab` returns URL, title, description, byline, published
date, and a readable-text excerpt; `browser_read_selection` returns the
selected snippet plus surrounding anchor context and the tab's URL/title.
Both are `priority: low` (deferred behind `tool_search` under budget
pressure) and take no parameters — see the
[Tool Reference](../tools/reference.md#browser-page-sensing).

### Verifying live without a browser

[`scripts/browser_bridge_demo.py`](../../scripts/browser_bridge_demo.py)
impersonates the extension so the tools can be checked without one:

```sh
uv run python scripts/browser_bridge_demo.py \
    --uri ws://127.0.0.1:18880/ws/browser --token "$DFC_TOKEN"
```

Then ask the agent "Summarize the page I'm reading right now" in the web UI
or Mattermost; the demo answers with a canned tab. Ctrl-C stops it.

## Configuration

| Key | Env | Default | Meaning |
| --- | --- | --- | --- |
| `http.browser_bridge_timeout_sec` | `HTTP_BROWSER_BRIDGE_TIMEOUT_SEC` | `10.0` | How long a tool waits for the extension to answer. |

## See also

- [WebSocket Messages](websocket-messages.md) — the separate `/ws/chat` web-UI protocol.
- [HTTP Server](http-server.md) — lifecycle and auth tokens.
- [Tool Reference](../tools/reference.md) — tool catalog.
# Browser Side-Panel Extension

A minimal Manifest V3 extension ([`contrib/browser-extension/`](../../contrib/browser-extension/)) that docks the
DecafClaw Web UI beside active tabs in Chrome (`sidePanel`) and Firefox (`sidebar_action`), authenticated with a
local `dfc_` token. It is the framing foundation for the browser companion epic (#2143, #2151).

## How it works

| File | Role |
| --- | --- |
| `manifest.json` | MV3 manifest declaring both `side_panel` (Chrome, Firefox 128+) and `sidebar_action` (older Firefox); the other browser ignores the unknown key. |
| `background.js` | Service worker: opens the options page on first install, then feature-detects `sidePanel.setPanelBehavior` vs `sidebarAction.open` to bind the toolbar button. |
| `options.html` / `options.js` | First-run configuration: server URL (default `http://127.0.0.1:18880`) and access token, validated loopback-only by `lib/validate.js`, stored in `storage.local`. |
| `panel.html` / `panel.js` | Full-panel iframe loading the configured server; shows a setup prompt when URL/token are missing; remembers the active conversation. |
| `lib/panel-url.js` | Builds the iframe URL: `?conv=` for the remembered conversation, `#token=` for the auth handoff. |

**Authentication: token in the URL fragment.** The extension never widens the server's CORS surface. The token
travels as a URL **fragment** (`<baseUrl>/#token=dfc_...`), which browsers never transmit to servers — it cannot
reach access logs, proxies, or cross-origin readers. The framed Web UI consumes it once at init via
[`embed-bridge.js`](../../src/decafclaw/web/static/lib/embed-bridge.js) (`extractTokenFromHash` → `AuthClient.login`
→ `stripTokenFromUrl`), establishing the normal `decafclaw_session` cookie for subsequent same-origin requests and
the `/ws/chat` handshake. An invalid token falls through to the ordinary login view.

**Conversation persistence.** When framed (`window.parent !== window`), the app posts
`{type: "decafclaw:conversation", convId}` to its parent on every conversation change
(`announceConversationToParent` in `embed-bridge.js`). The panel page accepts only messages from the framed UI at
the configured origin, stores `lastConv` in `storage.local`, and re-appends `?conv=` on the next open — so closing
and re-opening the panel restores the chat.

**Verification.** `tests/test_browser_extension.py` pins the manifest contract (MV3 shape, both panel keys, existing
page files, loopback-only host permissions); vitest covers the pure logic (`embed-bridge.test.js`,
`contrib/browser-extension/tests/`). Loading unpacked in real Chrome/Firefox and chatting through the panel is
manual verification — no automated gate can launch a browser extension here.

## Configuration

The extension has no config files: everything lives in the options page (first run opens it automatically) and
`storage.local`:

- **Server URL** — the DecafClaw Web UI origin, default `http://127.0.0.1:18880`. Must be an http(s) loopback
  address (`127.0.0.1`, `localhost`, `[::1]`); `lib/validate.js` refuses anything else, and the manifest's
  `host_permissions` is limited to `http://127.0.0.1/*` and `http://localhost/*`.
- **Access token** — a `dfc_` token created on the DecafClaw host with `decafclaw-token create <username>` (see
  [HTTP Server](http-server.md)). The server side needs no changes: the extension uses the existing token login.

Load instructions for both browsers are in [`contrib/browser-extension/README.md`](../../contrib/browser-extension/README.md).

## See also

- [Web UI](web-ui.md) — the framed application.
- [HTTP Server](http-server.md) — auth tokens and the login endpoint.
- Extension source and load instructions: [`contrib/browser-extension/`](../../contrib/browser-extension/).
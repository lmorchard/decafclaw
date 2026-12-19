# Browser Side-Panel Extension

A minimal Manifest V3 extension ([`contrib/browser-extension/`](../../contrib/browser-extension/)) that docks the
DecafClaw Web UI beside active tabs in Chrome (`sidePanel`) and Firefox (`sidebar_action`), authenticated with a
local `dfc_` token. It is the framing foundation for the browser companion epic (#2143, #2151).

## Pieces

| File | Role |
| --- | --- |
| `manifest.json` | MV3 manifest declaring both `side_panel` (Chrome, Firefox 128+) and `sidebar_action` (older Firefox); the other browser ignores the unknown key. |
| `background.js` | Service worker: opens the options page on first install, then feature-detects `sidePanel.setPanelBehavior` vs `sidebarAction.open` to bind the toolbar button. |
| `options.html` / `options.js` | First-run configuration: server URL (default `http://127.0.0.1:18880`) and access token, validated loopback-only by `lib/validate.js`, stored in `storage.local`. |
| `panel.html` / `panel.js` | Full-panel iframe loading the configured server; shows a setup prompt when URL/token are missing; remembers the active conversation. |
| `lib/panel-url.js` | Builds the iframe URL: `?conv=` for the remembered conversation, `#token=` for the auth handoff. |

## Authentication: token in the URL fragment

The extension never widens the server's CORS surface. The token travels as a URL **fragment**
(`<baseUrl>/#token=dfc_...`), which browsers never transmit to servers — it cannot reach access logs, proxies, or
cross-origin readers. The framed Web UI consumes it once at init via
[`embed-bridge.js`](../../src/decafclaw/web/static/lib/embed-bridge.js) (`extractTokenFromHash` → `AuthClient.login` →
`stripTokenFromUrl`), establishing the normal `decafclaw_session` cookie for subsequent same-origin requests and the
`/ws/chat` handshake. An invalid token falls through to the ordinary login view.

## Conversation persistence

When framed (`window.parent !== window`), the app posts `{type: "decafclaw:conversation", convId}` to its parent on
every conversation change (`announceConversationToParent` in `embed-bridge.js`). The panel page accepts only messages
from the framed UI at the configured origin, stores `lastConv` in `storage.local`, and re-appends `?conv=` on the next
open — so closing and re-opening the panel restores the chat.

## Verification

- `tests/test_browser_extension.py` pins the manifest contract: MV3 shape, both panel keys, existing page files, and
  host permissions limited to `http://127.0.0.1/*` / `http://localhost/*` (no open host access).
- Vitest covers the pure logic: `embed-bridge.test.js` (fragment extraction, stripping, postMessage echo) and
  `contrib/browser-extension/tests/` (iframe URL building, loopback validation).
- Loading unpacked in real Chrome/Firefox and chatting through the panel is manual verification — no automated gate
  can launch a browser extension here.
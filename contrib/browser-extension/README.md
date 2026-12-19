# DecafClaw Side Panel (browser extension)

A minimal Manifest V3 extension that docks the DecafClaw Web UI beside your
active tabs: Chrome `sidePanel` / Firefox `sidebar_action`, authenticated
with a local `dfc_` token. See [docs/interfaces/browser-extension.md](../../docs/interfaces/browser-extension.md)
for the design and [issue #2151](https://github.com/lmorchard/decafclaw/issues/2151).

## Setup

1. Create a token on the DecafClaw host:

   ```sh
   decafclaw-token create <username>
   ```

2. Load the extension unpacked:
   - **Chrome**: open `chrome://extensions`, enable Developer mode, click
     *Load unpacked*, and select this directory (`contrib/browser-extension/`).
   - **Firefox**: open `about:debugging#/runtime/this-firefox`, click *Load
     Temporary Add-on*, and pick `manifest.json` in this directory. Temporary
     add-ons do not survive a browser restart; use Firefox Developer Edition
     or a signed build for persistent unpacked loading.

3. The options page opens on first install. Enter the server URL
   (default `http://127.0.0.1:18880`) and the token, then *Save*.

4. Click the toolbar button to open the side panel / sidebar.

## How it works

- `manifest.json` declares both `side_panel` (Chrome, Firefox 128+) and
  `sidebar_action` (older Firefox); unknown keys are ignored by the other
  browser. `background.js` feature-detects which API exists.
- `panel.html` frames the configured server in a full-panel iframe. The
  token is passed as a URL **fragment** (`#token=dfc_...`), which browsers
  never send to servers — it cannot leak into access logs or the CORS
  surface. The framed Web UI consumes it once at init
  (`src/decafclaw/web/static/lib/embed-bridge.js`) and strips it from its
  URL. No server-side CORS changes are involved.
- The framed UI posts its active conversation id back to the panel
  (`postMessage`), which stores it as `lastConv` and re-appends `?conv=` on
  the next open, so the conversation survives panel close/re-open.
- `lib/validate.js` refuses to store non-loopback server URLs, and
  `host_permissions` is limited to `http://127.0.0.1/*` and
  `http://localhost/*`.

## Notes and limits

- Firefox 128+ may show both a sidebar button and a side-panel button; they
  open the same page — hide one via the toolbar overflow menu.
- Chrome versions before 114 lack the `sidePanel` API; the extension loads
  but the toolbar button cannot open a panel there.
- Live verification (loading unpacked in both browsers, chatting through the
  panel) requires a real browser and is not covered by the automated gates;
  `tests/test_browser_extension.py` and the vitest suites pin the manifest
  contract and the pure logic instead.
# DecafClaw browser extension

A Manifest V3 extension that docks the DecafClaw Web UI beside your active
tabs — Chrome `sidePanel`, Firefox `sidebar_action` — with a background that
makes the daemon's browser endpoints reachable: the `/ws/browser` client,
tab fingerprints, and the Linkding-save button.

See [docs/interfaces/browser-extension.md](../../docs/interfaces/browser-extension.md)
for the design and [docs/interfaces/browser-bridge.md](../../docs/interfaces/browser-bridge.md)
for the wire protocol.

## Setup

1. Create a token on the DecafClaw host:

   ```sh
   decafclaw-token create <username>
   ```

2. Browsers require the manifest to be named `manifest.json`. Copy the one
   for your platform over it (never commit the copy — it is gitignored):

   ```sh
   cp manifest.chrome.json manifest.json    # Chrome
   # or
   cp manifest.firefox.json manifest.json   # Firefox
   ```

3. Load the extension unpacked:
   - **Chrome**: open `chrome://extensions`, enable Developer mode, click
     *Load unpacked*, and select this directory.
   - **Firefox**: open `about:debugging#/runtime/this-firefox`, click *Load
     Temporary Add-on*, and pick `manifest.json` in this directory. Temporary
     add-ons do not survive a browser restart; use Firefox Developer Edition
     or a signed build for persistent unpacked loading.

4. The options page opens on first install. Enter the server URL (default
   `http://127.0.0.1:18880`) and the token, then *Save*. The URL must be an
   http(s) loopback address; the token is stored only in this extension.

5. Click the toolbar button to open the side panel / sidebar.

## What the background does

- Opens `/ws/browser` with the stored token (`?token=`), sends a hello,
  answers the daemon's ping and page-read requests, and reconnects with
  backoff after a drop or an options change.
- Debounces active-tab navigations into a `POST /api/browser/tab`
  fingerprint (the daemon's ember evaluator consumes them).
- Performs `POST /api/browser/linkding/save` when the panel's
  *Save to Linkding* button posts a `linkding_save` runtime message.

## Files

| File | Role |
| --- | --- |
| `manifest.chrome.json` | MV3 manifest: `sidePanel` permission, `side_panel` entry, `background.service_worker`. |
| `manifest.firefox.json` | MV3 manifest: `sidebar_action`, `background.scripts` (non-persistent event page), gecko settings. |
| `background.js` | The background for both models: WS client, tab fingerprints, Linkding save, toolbar wiring. |
| `panel.html` / `panel.js` | Full-panel iframe loading the configured server; setup prompt, Linkding button, conversation restore. |
| `options.html` / `options.js` | First-run configuration: loopback URL + `dfc_` token in `storage.local`. |
| `lib/validate.js` | Loopback-only URL validation for the options page. |
| `lib/panel-url.js` | Builds the iframe URL (`?conv=` restore + `#token=` fragment). |
| `tests/` | Vitest suite (socket fake, options page, URL building) — runs via `make test-js`. |

## Tests

- `tests/test_browser_extension.py` (repo root) pins the manifest pair:
  platform keys, agreement on everything else, loopback-only host
  permissions.
- `contrib/browser-extension/tests/` drives the background against a socket
  fake (connect, hello, ping/pong, reconnect, Linkding POST, tab
  fingerprints), the options page against a fake storage (refuses
  `https://example.com`, accepts `http://127.0.0.1:8080`), and the panel URL
  builder.

Loading the extension into a real browser is manual verification — no
automated gate can launch a browser extension here.
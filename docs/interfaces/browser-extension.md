# Browser Extension

The DecafClaw browser companion
([`contrib/browser-extension/`](../../contrib/browser-extension/), issue
[#2782](https://github.com/lmorchard/decafclaw/issues/2782)): a Manifest V3
extension that docks the Web UI beside your active tabs and gives the
daemon-side browser endpoints a real client. It is the framing foundation
for the browser companion epic (#2143).

## One manifest pair, two background models

The two closed predecessors failed on platform keys, so the manifests are
split per browser and a test pins the difference:

| | Chrome (`manifest.chrome.json`) | Firefox (`manifest.firefox.json`) |
| --- | --- | --- |
| Panel | `sidePanel` permission + `side_panel` entry | `sidebar_action` |
| Background | `background.service_worker` | `background.scripts` (non-persistent event page — Firefox does not support service workers) |
| Toolbar click | `sidePanel.setPanelBehavior({openPanelOnActionClick: true})` | falls back to `action.onClicked` → `sidebarAction.open()` when the `sidePanel` API is absent |

`tests/test_browser_extension.py` asserts the two manifests agree on
everything except those platform keys, and fails against the #2724 tree at
`f9a4c121` (which shipped a single `manifest.json` with a `service_worker`
and no `sidePanel` permission — a background that never starts on Firefox
and a dead toolbar path on Chrome).

Browsers require the manifest to be named `manifest.json`, so the load
instructions copy the platform file over it; the copy is gitignored.

## Authentication

The extension never widens the server's CORS surface: host permissions are
loopback-only (`http://127.0.0.1/*`, `http://localhost/*`), and the options
page refuses any non-loopback URL (`lib/validate.js`). The stored `dfc_`
token is used three ways:

- `/ws/browser` handshake: `?token=` query parameter (a service worker /
  event page cannot set cookies on a WebSocket handshake).
- `POST /api/browser/tab` and `POST /api/browser/linkding/save`:
  `Authorization: Bearer dfc_…` header (the bearer resolver is issue
  #2781).
- The framed Web UI: URL fragment (`#token=`), which browsers never
  transmit to the server; the framed UI consumes it once at init (#2781).

## What the background implements

- **The `/ws/browser` client** (see [Browser Sensory
  Bridge](browser-bridge.md) for the wire protocol): connect with the stored
  token, send a hello, answer `ping` with `pong`, answer `get_active_tab`
  from the active tab, answer `read_selection` with an honest error (it
  needs a content script, which this build does not ship), and reconnect
  with exponential backoff after a drop or an options change.
- **Tab fingerprints**: debounced `POST /api/browser/tab` when the active
  tab navigates — the daemon's ember evaluator consumes them
  ([Browser Routes](http-server.md)).
- **The Linkding-save button**: the panel's button posts a `linkding_save`
  runtime message; the background performs `POST /api/browser/linkding/save`
  with the tab metadata ([Linkding Save](../behavior/linkding-save.md)).

## The panel

`panel.html` frames the configured server in a full-panel iframe:

- The iframe URL carries the remembered conversation as `?conv=` (the Web UI
  reads it via `lib/conversation-url.js`) and the token as a `#token=`
  fragment (`lib/panel-url.js`).
- The framed UI echoes its active conversation id back over postMessage;
  the panel accepts only messages from the configured origin and stores
  `lastConv`, so closing and re-opening the panel restores the chat.
- When no URL/token is configured the panel shows a setup prompt with an
  *Open settings* button instead of framing a blank iframe.

## Verification

- `tests/test_browser_extension.py` pins the manifest pair and loopback-only
  host permissions (runs in the normal pytest gate).
- `contrib/browser-extension/tests/` (vitest, via `make test-js`) drives the
  background against a socket fake — connect URL, hello, ping/pong, reconnect
  after a drop, Linkding POST with bearer header, debounced tab fingerprints
  — the options page against a fake storage (refuses `https://example.com`,
  accepts `http://127.0.0.1:8080`), and the panel URL builder.
- Loading the extension into real Chrome/Firefox and chatting through the
  panel is manual verification; no automated gate can launch a browser
  extension here.
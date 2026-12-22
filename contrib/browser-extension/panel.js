// DecafClaw — the side panel / sidebar page (#2782).
//
// Loads the configured DecafClaw Web UI into a full-panel iframe. The auth
// token travels as a URL fragment (#token=), which the server never sees;
// the framed UI consumes it once at init (the server-side token handshake
// is issue #2781). The framed UI echoes its active conversation id back
// over postMessage, so the panel can restore ?conv= when it is re-opened.
//
// The toolbar's "Save to Linkding" button asks the background (which owns
// the token) to POST the active tab to /api/browser/linkding/save.
import { buildPanelUrl } from './lib/panel-url.js';

// Firefox defines `browser`; Chrome defines `chrome`. Preferring `browser`
// keeps Firefox on its native promise-based API.
const api = globalThis.browser ?? globalThis.chrome;

const iframe = /** @type {HTMLIFrameElement} */ (document.getElementById('ui'));
const setup = document.getElementById('setup');
const setupMessage = document.getElementById('setup-message');
const linkdingButton = document.getElementById('linkding-save');
const linkdingStatus = document.getElementById('linkding-status');

/** Origin of the configured server, used to validate echoed messages. */
let expectedOrigin = null;

function showSetup(message) {
  expectedOrigin = null;
  iframe.src = 'about:blank';
  setupMessage.textContent = message;
  setup.classList.remove('hidden');
  iframe.classList.add('hidden');
}

function showUi() {
  setup.classList.add('hidden');
  iframe.classList.remove('hidden');
}

async function load() {
  const { baseUrl, token, lastConv } = await api.storage.local.get(['baseUrl', 'token', 'lastConv']);
  if (!baseUrl) {
    showSetup('Configure your DecafClaw server URL to begin.');
    return;
  }
  if (!token) {
    showSetup('Add your DecafClaw access token to begin. Create one with: decafclaw-token create <username>');
    return;
  }
  expectedOrigin = new URL(baseUrl).origin;
  iframe.src = buildPanelUrl(baseUrl, token, lastConv);
  showUi();
}

document.getElementById('setup-open').addEventListener('click', () => {
  api.runtime.openOptionsPage();
});

// The framed UI announces its active conversation; remember it so the next
// panel open restores ?conv=. Only messages from the framed UI at the
// configured origin are accepted.
window.addEventListener('message', (event) => {
  if (!expectedOrigin || event.origin !== expectedOrigin) return;
  if (event.source !== iframe.contentWindow) return;
  const data = event.data;
  if (!data || data.type !== 'decafclaw:conversation') return;
  if (typeof data.convId === 'string' && data.convId) {
    void api.storage.local.set({ lastConv: data.convId });
  }
});

// The Linkding-save button: the background performs the POST and answers
// with the daemon's result.
linkdingButton.addEventListener('click', () => {
  linkdingStatus.textContent = 'Saving…';
  api.runtime
    .sendMessage({ type: 'linkding_save' })
    .then((result) => {
      if (result && result.ok) {
        linkdingStatus.textContent = 'Saved to Linkding.';
      } else {
        linkdingStatus.textContent = `Linkding save failed: ${(result && result.error) || 'no response'}`;
      }
    })
    .catch((err) => {
      linkdingStatus.textContent = `Linkding save failed: ${(err && err.message) || err}`;
    });
});

// Re-load when the user changes the server URL or token in options.
api.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === 'local' && (changes.baseUrl || changes.token)) void load();
});

void load();
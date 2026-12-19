// DecafClaw Side Panel — the panel page (#2151).
//
// Loads the configured DecafClaw Web UI into a full-panel iframe. The auth
// token travels as a URL fragment (#token=), which the server never sees;
// the framed UI consumes it once at init and strips it from its URL. The
// framed UI echoes its active conversation id back over postMessage so the
// panel can restore ?conv= when it is re-opened.
import { buildPanelUrl } from './lib/panel-url.js';

// Firefox defines `browser`; Chrome defines `chrome`. Preferring `browser`
// keeps Firefox on its native promise-based API.
const api = globalThis.browser ?? globalThis.chrome;

const iframe = /** @type {HTMLIFrameElement} */ (document.getElementById('ui'));
const setup = document.getElementById('setup');
const setupMessage = document.getElementById('setup-message');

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

// The framed UI announces its active conversation (#2151); remember it so
// the next panel open restores ?conv=. Only messages from the framed UI at
// the configured origin are accepted.
window.addEventListener('message', (event) => {
  if (!expectedOrigin || event.origin !== expectedOrigin) return;
  if (event.source !== iframe.contentWindow) return;
  const data = event.data;
  if (!data || data.type !== 'decafclaw:conversation') return;
  if (typeof data.convId === 'string' && data.convId) {
    api.storage.local.set({ lastConv: data.convId });
  }
});

// Re-load when the user changes the server URL or token in options.
api.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === 'local' && (changes.baseUrl || changes.token)) void load();
});

void load();
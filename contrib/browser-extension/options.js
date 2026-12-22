// DecafClaw — options page (#2782).
//
// Collects the DecafClaw server URL and local access token, validates that
// the URL is a loopback http(s) address (lib/validate.js), and stores both
// in browser.storage.local (chrome.storage.local on Chrome). The background
// reconnects automatically when these change.
import { isLoopbackHttpUrl } from './lib/validate.js';

// Firefox defines `browser`; Chrome defines `chrome`. Preferring `browser`
// keeps Firefox on its native promise-based API.
const api = globalThis.browser ?? globalThis.chrome;

const urlInput = /** @type {HTMLInputElement} */ (document.getElementById('url'));
const tokenInput = /** @type {HTMLInputElement} */ (document.getElementById('token'));
const status = document.getElementById('status');

void api.storage.local.get(['baseUrl', 'token']).then((stored) => {
  urlInput.value = (stored && stored.baseUrl) || 'http://127.0.0.1:18880';
  tokenInput.value = (stored && stored.token) || '';
});

document.getElementById('save').addEventListener('click', () => {
  const baseUrl = urlInput.value.trim();
  const token = tokenInput.value.trim();
  if (!isLoopbackHttpUrl(baseUrl)) {
    status.textContent = 'Server URL must be an http(s) loopback address, e.g. http://127.0.0.1:18880';
    return;
  }
  if (!token) {
    status.textContent = 'Token is required — create one with: decafclaw-token create <username>';
    return;
  }
  status.textContent = '';
  void api.storage.local
    .set({ baseUrl, token })
    .then(() => {
      status.textContent = 'Saved. Open the side panel to connect.';
    })
    .catch((err) => {
      status.textContent = `Could not save: ${(err && err.message) || err}`;
    });
});
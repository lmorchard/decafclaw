// DecafClaw Side Panel — options page (#2151).
//
// Collects the DecafClaw server URL and local access token, validates that
// the URL is a loopback http(s) address, and stores both in
// chrome.storage.local (browser.storage.local on Firefox).
import { isLoopbackHttpUrl } from './lib/validate.js';

const api = globalThis.browser ?? globalThis.chrome;

const urlInput = /** @type {HTMLInputElement} */ (document.getElementById('url'));
const tokenInput = /** @type {HTMLInputElement} */ (document.getElementById('token'));
const status = document.getElementById('status');

void api.storage.local.get(['baseUrl', 'token']).then((stored) => {
  urlInput.value = stored.baseUrl || 'http://127.0.0.1:18880';
  tokenInput.value = stored.token || '';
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
  void api.storage.local.set({ baseUrl, token }).then(() => {
    status.textContent = 'Saved. Open the side panel to connect.';
  });
});
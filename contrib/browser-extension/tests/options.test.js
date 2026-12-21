// Options page tests (#2782). Drives the real options page markup and
// options.js in jsdom against a fake storage API: the page must refuse a
// non-loopback URL (acceptance criterion 3) and store a valid loopback URL
// plus token in browser.storage.local.
import path from 'node:path';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flush, makeFakeApi } from './helpers.js';

// Resolve from import.meta.url directly: the jsdom environment's URL global
// resolves a file:// base against the jsdom location instead.
const testDir = path.dirname(fileURLToPath(import.meta.url));
const optionsHtml = readFileSync(path.resolve(testDir, '../options.html'), 'utf8');

let api;
let originalBrowser;

beforeEach(() => {
  originalBrowser = globalThis.browser;
  api = makeFakeApi({});
  globalThis.browser = api;
  // Load the page markup; <script> tags inserted via innerHTML never run,
  // so options.js is imported explicitly below.
  const body = optionsHtml.match(/<body[^>]*>([\s\S]*)<\/body>/)[1];
  document.body.innerHTML = body;
});

afterEach(() => {
  vi.resetModules();
  if (originalBrowser === undefined) delete globalThis.browser;
  else globalThis.browser = originalBrowser;
});

async function boot() {
  await import('../options.js');
  await flush();
}

function save() {
  document.getElementById('save').click();
}

describe('options page', () => {
  it('refuses a non-loopback URL', async () => {
    const setSpy = vi.spyOn(api.storage.local, 'set');
    await boot();
    document.getElementById('url').value = 'https://example.com';
    document.getElementById('token').value = 'dfc_test123';
    save();
    await flush();
    expect(setSpy).not.toHaveBeenCalled();
    const status = document.getElementById('status').textContent;
    expect(status).toMatch(/loopback/i);
    // The framed UI must never be pointed at a remote origin.
    expect(document.getElementById('url').value).toBe('https://example.com');
  });

  it('accepts http://127.0.0.1:8080 and stores it with the token', async () => {
    const setSpy = vi.spyOn(api.storage.local, 'set');
    await boot();
    document.getElementById('url').value = 'http://127.0.0.1:8080';
    document.getElementById('token').value = 'dfc_test123';
    save();
    await flush();
    expect(setSpy).toHaveBeenCalledWith({ baseUrl: 'http://127.0.0.1:8080', token: 'dfc_test123' });
    expect(document.getElementById('status').textContent).toMatch(/saved/i);
  });

  it('refuses an empty token', async () => {
    const setSpy = vi.spyOn(api.storage.local, 'set');
    await boot();
    document.getElementById('url').value = 'http://127.0.0.1:8080';
    document.getElementById('token').value = '';
    save();
    await flush();
    expect(setSpy).not.toHaveBeenCalled();
  });

  it('prefills from stored settings', async () => {
    api = makeFakeApi({ baseUrl: 'http://localhost:18880', token: 'dfc_stored' });
    globalThis.browser = api;
    await boot();
    expect(document.getElementById('url').value).toBe('http://localhost:18880');
    expect(document.getElementById('token').value).toBe('dfc_stored');
  });
});
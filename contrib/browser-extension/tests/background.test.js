// Background service worker tests (#2782). Drives background.js against a
// socket fake: it must open /ws/browser with the stored token, answer the
// daemon's keepalive and page-read frames, reconnect after a drop, watch the
// active tab for fingerprints, and perform the Linkding save POST.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { FakeWebSocket, flush, makeFakeApi } from './helpers.js';

const BASE_URL = 'http://127.0.0.1:18880';
const TOKEN = 'dfc_test123';

let api;
let fetchCalls;
let originalBrowser;

beforeEach(() => {
  vi.useFakeTimers();
  FakeWebSocket.reset();
  fetchCalls = [];
  originalBrowser = globalThis.browser;
  globalThis.WebSocket = FakeWebSocket;
  globalThis.fetch = vi.fn(async (url, init) => {
    fetchCalls.push({ url, init });
    return { ok: true, status: 200, json: async () => ({ ok: true, tags: [] }) };
  });
  api = makeFakeApi({ baseUrl: BASE_URL, token: TOKEN });
  globalThis.browser = api;
});

afterEach(() => {
  vi.useRealTimers();
  vi.resetModules();
  if (originalBrowser === undefined) delete globalThis.browser;
  else globalThis.browser = originalBrowser;
  delete globalThis.WebSocket;
  delete globalThis.fetch;
});

async function boot() {
  await import('../background.js');
  await flush();
}

describe('background: /ws/browser client', () => {
  it('opens /ws/browser with the stored token', async () => {
    await boot();
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(FakeWebSocket.instances[0].url).toBe(`ws://127.0.0.1:18880/ws/browser?token=${TOKEN}`);
  });

  it('stays disconnected until a URL and token are configured', async () => {
    api = makeFakeApi({});
    globalThis.browser = api;
    await boot();
    expect(FakeWebSocket.instances).toHaveLength(0);
    // Configuring later connects.
    await api.storage.local.set({ baseUrl: BASE_URL, token: TOKEN });
    api.storage.onChanged.emit({ baseUrl: { newValue: BASE_URL }, token: { newValue: TOKEN } }, 'local');
    await flush();
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(FakeWebSocket.instances[0].url).toBe(`ws://127.0.0.1:18880/ws/browser?token=${TOKEN}`);
  });

  it('sends a hello frame on open', async () => {
    await boot();
    FakeWebSocket.instances[0].open();
    expect(FakeWebSocket.instances[0].sent).toHaveLength(1);
    const frame = JSON.parse(FakeWebSocket.instances[0].sent[0]);
    expect(frame.type).toBe('hello');
    expect(frame.client.name).toBeTruthy();
  });

  it('answers ping with pong', async () => {
    await boot();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.message(JSON.stringify({ type: 'ping' }));
    const frames = ws.sent.map((s) => JSON.parse(s));
    expect(frames).toContainEqual({ type: 'pong' });
  });

  it('answers get_active_tab from the active tab', async () => {
    await boot();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.message(JSON.stringify({ type: 'request', id: 'r1', method: 'get_active_tab', params: {} }));
    await flush();
    const frames = ws.sent.map((s) => JSON.parse(s));
    const response = frames.find((f) => f.type === 'response' && f.id === 'r1');
    expect(response).toBeDefined();
    expect(response.ok).toBe(true);
    expect(response.result.url).toBe('https://example.com/a');
    expect(response.result.title).toBe('A');
  });

  it('reconnects after a drop', async () => {
    await boot();
    const first = FakeWebSocket.instances[0];
    first.open();
    first.close();
    // Backoff elapses: a new socket is opened with the same configured URL.
    await vi.advanceTimersByTimeAsync(1000);
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(FakeWebSocket.instances[1].url).toBe(`ws://127.0.0.1:18880/ws/browser?token=${TOKEN}`);
    // And the replacement reconnects too.
    FakeWebSocket.instances[1].close();
    await vi.advanceTimersByTimeAsync(2000);
    expect(FakeWebSocket.instances).toHaveLength(3);
  });

  it('reconnects with the new URL when options change', async () => {
    await boot();
    // Real browsers update storage before firing onChanged; mirror that.
    await api.storage.local.set({ baseUrl: 'http://127.0.0.1:9999' });
    api.storage.onChanged.emit({ baseUrl: { newValue: 'http://127.0.0.1:9999' } }, 'local');
    await flush();
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(FakeWebSocket.instances[1].url).toBe('ws://127.0.0.1:9999/ws/browser?token=dfc_test123');
  });
});

describe('background: Linkding save button', () => {
  it('posts the active tab to /api/browser/linkding/save with a bearer token', async () => {
    await boot();
    const sendResponse = vi.fn();
    // Emit through the runtime.onMessage emitter background.js listens on —
    // the panel page sends exactly this message when its button is clicked.
    api.runtime.onMessage.emit({ type: 'linkding_save' }, {}, sendResponse);
    await flush();
    expect(fetchCalls).toHaveLength(1);
    expect(fetchCalls[0].url).toBe('http://127.0.0.1:18880/api/browser/linkding/save');
    expect(fetchCalls[0].init.headers.Authorization).toBe(`Bearer ${TOKEN}`);
    const body = JSON.parse(fetchCalls[0].init.body);
    expect(body.url).toBe('https://example.com/a');
    expect(body.title).toBe('A');
    expect(sendResponse).toHaveBeenCalled();
    const reply = sendResponse.mock.calls[0][0];
    expect(reply.ok).toBe(true);
  });
});

describe('background: tab fingerprints', () => {
  it('debounces navigation and POSTs the active tab fingerprint', async () => {
    await boot();
    api.tabs.onUpdated.emit(1, { status: 'complete' }, { active: true, url: 'https://example.com/a', title: 'A' });
    await flush();
    // Debounced: nothing posted yet.
    expect(fetchCalls).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1000);
    await flush();
    expect(fetchCalls).toHaveLength(1);
    expect(fetchCalls[0].url).toBe('http://127.0.0.1:18880/api/browser/tab');
    expect(fetchCalls[0].init.headers.Authorization).toBe(`Bearer ${TOKEN}`);
    const body = JSON.parse(fetchCalls[0].init.body);
    expect(body.url).toBe('https://example.com/a');
  });

  it('collapses rapid navigations into one fingerprint', async () => {
    const tabs = { result: [{ url: 'https://example.com/a', title: 'A' }] };
    api = makeFakeApi({ baseUrl: BASE_URL, token: TOKEN }, tabs);
    globalThis.browser = api;
    await boot();
    api.tabs.onUpdated.emit(1, { status: 'complete' }, { active: true, url: 'https://example.com/a', title: 'A' });
    await vi.advanceTimersByTimeAsync(400);
    // Navigated again before the debounce elapsed: only the newest tab is
    // fingerprinted, and only once.
    tabs.result = [{ url: 'https://example.com/b', title: 'B' }];
    api.tabs.onUpdated.emit(1, { status: 'complete' }, { active: true, url: 'https://example.com/b', title: 'B' });
    await vi.advanceTimersByTimeAsync(1000);
    await flush();
    expect(fetchCalls).toHaveLength(1);
    expect(JSON.parse(fetchCalls[0].init.body).url).toBe('https://example.com/b');
  });
});
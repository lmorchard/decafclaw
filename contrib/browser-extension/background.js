// DecafClaw browser extension — background (#2782).
//
// One script for both background models: Chrome MV3 loads it as a service
// worker (`background.service_worker`), Firefox MV3 as a non-persistent
// event page (`background.scripts`). Firefox defines `browser`
// (promise-based); Chrome defines `chrome`. Preferring `browser` keeps
// Firefox on its native API and falls through to `chrome` everywhere else.
//
// Responsibilities:
// - The `/ws/browser` client: connect with the stored `dfc_` token, send a
//   hello, answer the daemon's ping and page-read requests, reconnect with
//   backoff after a drop, and reconnect when options change.
// - Tab fingerprints: debounced `POST /api/browser/tab` when the active tab
//   navigates (the daemon's ember evaluator consumes them).
// - The Linkding-save button: the panel posts a `linkding_save` runtime
//   message; the background performs `POST /api/browser/linkding/save`.
//
// The top level only wires listeners and starts the connection, so the test
// suite can drive it by installing fake `browser`/`WebSocket`/`fetch`
// globals and importing this file (see tests/background.test.js).

const api = globalThis.browser ?? globalThis.chrome;

const WS_PATH = '/ws/browser';
const HELLO_FRAME = JSON.stringify({ type: 'hello', client: { name: 'decafclaw-extension', version: '0.1.0' } });
const TAB_FINGERPRINT_DEBOUNCE_MS = 1000;
const RECONNECT_BASE_MS = 1000;
const RECONNECT_MAX_MS = 30000;

let ws = null;
let reconnectTimer = null;
let reconnectAttempts = 0;
let fingerprintTimer = null;

/** The configured server URL and token from storage.local. */
async function readConfig() {
  const stored = await api.storage.local.get(['baseUrl', 'token']);
  return { baseUrl: (stored && stored.baseUrl) || '', token: (stored && stored.token) || '' };
}

/** Resolve `path` against the configured base URL (origin-rooted). */
function apiUrl(baseUrl, path) {
  return new URL(path, baseUrl).toString();
}

/** The `/ws/browser` WebSocket URL for the configured server + token. */
function wsUrl(baseUrl, token) {
  const url = new URL(baseUrl);
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
  url.pathname = WS_PATH;
  url.search = '';
  url.hash = '';
  url.searchParams.set('token', token);
  return url.toString();
}

function send(obj) {
  if (ws && ws.readyState === 1) {
    try {
      ws.send(JSON.stringify(obj));
    } catch (err) {
      console.warn('DecafClaw extension: socket send failed', err);
    }
  }
}

function scheduleReconnect() {
  if (reconnectTimer) return;
  const delay = Math.min(RECONNECT_BASE_MS * 2 ** reconnectAttempts, RECONNECT_MAX_MS);
  reconnectAttempts += 1;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    void connect();
  }, delay);
}

/** Open (or reopen) the `/ws/browser` connection from stored config. */
function connect() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
  if (ws) {
    // Detach before closing so the old socket's onclose does not schedule a
    // second reconnect for a socket we are replacing on purpose.
    const stale = ws;
    ws = null;
    try {
      stale.close();
    } catch (err) {
      console.warn('DecafClaw extension: closing the previous socket failed', err);
    }
  }
  return readConfig()
    .then(({ baseUrl, token }) => {
      if (!baseUrl || !token) return; // wait for the options page
      let socket;
      try {
        socket = new WebSocket(wsUrl(baseUrl, token));
      } catch (err) {
        console.warn('DecafClaw extension: WebSocket construction failed', err);
        scheduleReconnect();
        return;
      }
      ws = socket;
      socket.onopen = () => {
        reconnectAttempts = 0;
        socket.send(HELLO_FRAME);
      };
      socket.onmessage = (event) => handleFrame(event.data);
      socket.onclose = () => {
        if (ws === socket) {
          ws = null;
          scheduleReconnect();
        }
      };
      // An error is always followed by close, which schedules the retry.
      socket.onerror = () => {};
    })
    .catch((err) => {
      console.warn('DecafClaw extension: connect failed', err);
      scheduleReconnect();
    });
}

/** The tab the user is looking at, or null. */
async function activeTab() {
  if (!api.tabs || typeof api.tabs.query !== 'function') return null;
  const tabs = await api.tabs.query({ active: true, currentWindow: true });
  return (tabs && tabs[0]) || null;
}

/** Answer one daemon frame: keepalive pings and on-demand page reads. */
function handleFrame(raw) {
  let msg;
  try {
    msg = JSON.parse(raw);
  } catch {
    return; // malformed frames are ignored, never fatal
  }
  if (!msg || typeof msg !== 'object') return;
  if (msg.type === 'ping') {
    send({ type: 'pong' });
    return;
  }
  if (msg.type !== 'request') return;
  const id = msg.id;
  if (msg.method === 'get_active_tab') {
    activeTab()
      .then((tab) => {
        if (!tab) {
          send({ type: 'response', id, ok: false, error: 'no active tab' });
          return;
        }
        send({ type: 'response', id, ok: true, result: { url: tab.url || '', title: tab.title || '' } });
      })
      .catch((err) => send({ type: 'response', id, ok: false, error: String((err && err.message) || err) }));
    return;
  }
  if (msg.method === 'read_selection') {
    // Selection reading needs a content script, which this build does not
    // ship; answer honestly instead of letting the tool time out.
    send({
      type: 'response',
      id,
      ok: false,
      error: 'read_selection requires a content script; this build does not ship one',
    });
    return;
  }
  send({ type: 'response', id, ok: false, error: `unknown method: ${msg.method}` });
}

/** POST the Linkding save the panel's button requested. */
async function handleLinkdingSave(msg) {
  const { baseUrl, token } = await readConfig();
  if (!baseUrl || !token) {
    return { ok: false, error: 'Configure the server URL and token in the options page.' };
  }
  const payload = (msg && msg.payload) || {};
  const tab = await activeTab();
  const body = {
    url: payload.url || (tab && tab.url) || '',
    title: payload.title || (tab && tab.title) || '',
    description: payload.description || '',
    tags: Array.isArray(payload.tags) ? payload.tags : [],
    unread: payload.unread !== false,
    content: payload.content || '',
  };
  let res;
  try {
    res = await fetch(apiUrl(baseUrl, '/api/browser/linkding/save'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify(body),
    });
  } catch (err) {
    return { ok: false, error: String((err && err.message) || err) };
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null; // non-JSON body; fall through to the status below
  }
  if (!res.ok) {
    return { ok: false, error: (data && data.error) || `HTTP ${res.status}` };
  }
  return data && typeof data === 'object' ? data : { ok: true };
}

/** Debounced tab fingerprint: the daemon's ember evaluator consumes these. */
function sendTabFingerprint() {
  return readConfig()
    .then(({ baseUrl, token }) => {
      if (!baseUrl || !token) return;
      return activeTab().then((tab) => {
        if (!tab || !tab.url || !/^https?:/i.test(tab.url)) return;
        return fetch(apiUrl(baseUrl, '/api/browser/tab'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
          body: JSON.stringify({ url: tab.url, title: tab.title || '', description: '' }),
        }).catch((err) => {
          console.warn('DecafClaw extension: tab fingerprint failed', err);
        });
      });
    })
    .catch((err) => {
      console.warn('DecafClaw extension: tab fingerprint failed', err);
    });
}

function boot() {
  // First run: ask for the server URL and token before the panel opens.
  if (api.runtime.onInstalled) {
    api.runtime.onInstalled.addListener((details) => {
      if (details && details.reason === 'install' && typeof api.runtime.openOptionsPage === 'function') {
        api.runtime.openOptionsPage();
      }
    });
  }

  // Toolbar button: Chrome (and Firefox 128+) open the side panel directly;
  // older Firefox needs a programmatic sidebarAction.open().
  if (api.sidePanel && typeof api.sidePanel.setPanelBehavior === 'function') {
    api.sidePanel.setPanelBehavior({ openPanelOnActionClick: true });
  } else if (api.action && api.action.onClicked && api.sidebarAction && typeof api.sidebarAction.open === 'function') {
    api.action.onClicked.addListener(() => api.sidebarAction.open());
  }

  // The Linkding-save button in the panel asks the background to do the
  // POST (it owns the token); reply asynchronously via sendResponse.
  if (api.runtime.onMessage) {
    api.runtime.onMessage.addListener((msg, sender, sendResponse) => {
      if (!msg || msg.type !== 'linkding_save') return; // undefined: others may handle
      handleLinkdingSave(msg)
        .then((result) => sendResponse(result))
        .catch((err) => sendResponse({ ok: false, error: String((err && err.message) || err) }));
      return true; // keep the message channel open for the async response
    });
  }

  // Reconnect when the user changes the server URL or token in options.
  if (api.storage.onChanged) {
    api.storage.onChanged.addListener((changes, areaName) => {
      if (areaName !== 'local') return;
      if (changes && (changes.baseUrl || changes.token)) void connect();
    });
  }

  // Tab fingerprints: debounce rapid navigations into one POST.
  if (api.tabs && api.tabs.onUpdated) {
    api.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
      if (!tab || !tab.active) return;
      if (changeInfo.status !== 'complete' && !changeInfo.url) return;
      if (fingerprintTimer) clearTimeout(fingerprintTimer);
      fingerprintTimer = setTimeout(() => {
        fingerprintTimer = null;
        void sendTabFingerprint();
      }, TAB_FINGERPRINT_DEBOUNCE_MS);
    });
  }

  void connect();
}

if (api && api.runtime && api.storage) boot();
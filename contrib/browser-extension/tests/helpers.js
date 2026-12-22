// Shared fakes for the extension's vitest suite (#2782).
//
// The extension code runs inside Chrome/Firefox; these fakes stand in for
// the `browser`/`chrome` API surface and the WebSocket/fetch globals so the
// tests can drive real behavior (connect, reconnect, answer frames, POST to
// the daemon) without a browser.

/** An event-emitter stand-in for the extension API's listener registries. */
export function makeEmitter() {
  const listeners = [];
  return {
    listeners,
    addListener(fn) {
      listeners.push(fn);
    },
    removeListener(fn) {
      const i = listeners.indexOf(fn);
      if (i >= 0) listeners.splice(i, 1);
    },
    emit(...args) {
      for (const fn of listeners) fn(...args);
    },
  };
}

/** A WebSocket double: records the URL, captures sent frames, and lets the
 *  test fire open/message/close/error events. */
export class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0; // CONNECTING
    this.sent = [];
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }

  /** Fire a successful connect. */
  open() {
    this.readyState = 1; // OPEN
    if (this.onopen) this.onopen({});
  }

  /** Deliver one inbound frame. */
  message(data) {
    if (this.onmessage) this.onmessage({ data });
  }

  /** Fire an abnormal close (as a dropped connection would). */
  close(code = 1006) {
    this.readyState = 3; // CLOSED
    if (this.onclose) this.onclose({ code, reason: '' });
  }
}
FakeWebSocket.instances = [];
FakeWebSocket.reset = () => {
  FakeWebSocket.instances = [];
};

/**
 * Build the fake `browser` global. `stored` seeds `storage.local.get`;
 * `tabs` seeds `tabs.query` (the active-tab lookup) and is mutable, so a
 * test can change what the "active tab" is between events.
 */
export function makeFakeApi(stored = {}, tabs = { result: [{ url: 'https://example.com/a', title: 'A' }] }) {
  return {
    storage: {
      local: {
        get: async (keys) => {
          const out = {};
          const wanted = Array.isArray(keys) ? keys : [keys];
          for (const key of wanted) {
            if (key in stored) out[key] = stored[key];
          }
          return out;
        },
        set: async (items) => {
          Object.assign(stored, items);
        },
      },
      onChanged: makeEmitter(),
    },
    runtime: {
      onInstalled: makeEmitter(),
      onMessage: makeEmitter(),
      openOptionsPage: () => {},
      getURL: (p) => `chrome-extension://fake/${p}`,
    },
    tabs: {
      query: async () => tabs.result,
      onUpdated: makeEmitter(),
    },
  };
}

/** Flush pending microtasks (promise chains) without advancing fake timers. */
export async function flush() {
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
}
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Visor terminal pane (issue #2172) — component lifecycle tests.
 *
 * The pane is a Quake-style drop-down shell: it must lazy-connect on first
 * open, keep ONE socket (and thus one shell) across hide/reveal toggles,
 * persist its top/bottom position preference, and recover from a dead
 * session via the banner's restart/retry button.
 */

// xterm needs a real rendering surface (canvas metrics, layout) that jsdom
// doesn't provide, and contributes nothing to the lifecycle paths under test
// — same double as the canvas terminal widget's test.
vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    constructor() {
      this.cols = 80;
      this.rows = 24;
      this.disposed = false;
      this.written = [];
      this.focused = 0;
      this.buffer = { active: { type: 'normal' } };
      /** @type {Function|null} */
      this.dataHandler = null;
    }
    loadAddon() {}
    open() {}
    reset() { this.written.length = 0; }
    write(data) { this.written.push(data); }
    onData(cb) { this.dataHandler = cb; }
    focus() { this.focused++; }
    dispose() { this.disposed = true; }
  },
}));
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit() {} } }));
vi.mock('@xterm/addon-web-links', () => ({ WebLinksAddon: class {} }));

/** Minimal WebSocket stand-in — the pane only uses the on* hooks. */
class FakeWebSocket {
  static OPEN = 1;
  /** @type {FakeWebSocket[]} */
  static instances = [];

  /** @param {string} url */
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.binaryType = '';
    /** @type {string[]} */
    this.sent = [];
    /** @type {Function|null} */ this.onopen = null;
    /** @type {Function|null} */ this.onmessage = null;
    /** @type {Function|null} */ this.onclose = null;
    /** @type {Function|null} */ this.onerror = null;
    FakeWebSocket.instances.push(this);
  }

  /** @param {string} data */
  send(data) { this.sent.push(data); }
  close() { this.readyState = 3; }

  /** Drive the handshake the way a live server would. */
  serverOpen() {
    this.readyState = FakeWebSocket.OPEN;
    if (this.onopen) this.onopen();
  }

  /** @param {object} obj */
  serverJson(obj) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) });
  }
}

// jsdom ships neither ResizeObserver nor WebSocket.
class FakeResizeObserver {
  observe() {}
  disconnect() {}
}
// @ts-ignore -- test doubles for jsdom globals
global.ResizeObserver = FakeResizeObserver;
// @ts-ignore
global.WebSocket = FakeWebSocket;

await import('./visor-terminal.js');

/**
 * Mount the visor and drive it to an attached socket.
 * @param {Record<string, any>} [props]
 * @returns {Promise<{el: any, ws: FakeWebSocket}>}
 */
async function mountVisor(props = {}) {
  const el = /** @type {any} */ (document.createElement('visor-terminal'));
  document.body.appendChild(el);
  await el.updateComplete;
  Object.assign(el, props);
  await el.updateComplete;
  const ws = FakeWebSocket.instances.at(-1);
  if (ws) ws.serverOpen();
  return { el, ws };
}

describe('visor-terminal', () => {
  beforeEach(() => {
    FakeWebSocket.instances.length = 0;
    localStorage.clear();
  });

  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('stays closed and socket-less until first open', async () => {
    const el = /** @type {any} */ (document.createElement('visor-terminal'));
    document.body.appendChild(el);
    await el.updateComplete;
    expect(el.open).toBe(false);
    expect(el.hasAttribute('open')).toBe(false);
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('lazy-connects to the visor session key on first open', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    expect(el.open).toBe(true);
    expect(el.hasAttribute('open')).toBe(true);
    expect(ws).toBeTruthy();
    // The stable key: conversation id + the reserved `visor` tab id, which
    // is what lets the server get-or-spawn one shell per conversation.
    expect(ws.url).toContain('/ws/terminal/c1/visor');
  });

  it('does not connect while open without a conversation', async () => {
    const el = /** @type {any} */ (document.createElement('visor-terminal'));
    document.body.appendChild(el);
    await el.updateComplete;
    el.open = true;
    await el.updateComplete;
    expect(FakeWebSocket.instances).toHaveLength(0);
    // Arriving conversation while open connects without another toggle.
    el.convId = 'c1';
    await el.updateComplete;
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('toggle() flips the pane open and closed', async () => {
    const el = /** @type {any} */ (document.createElement('visor-terminal'));
    document.body.appendChild(el);
    await el.updateComplete;
    el.toggle();
    await el.updateComplete;
    expect(el.open).toBe(true);
    el.toggle();
    await el.updateComplete;
    expect(el.open).toBe(false);
  });

  it('keeps one socket across hide/reveal toggles (state survives)', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    expect(FakeWebSocket.instances).toHaveLength(1);

    el.open = false;   // hide — the socket must NOT drop
    await el.updateComplete;
    el.open = true;    // reveal — no reconnect, no replay reset
    await el.updateComplete;

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(ws.readyState).toBe(FakeWebSocket.OPEN);
  });

  it('writes binary frames into the terminal surface', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    if (ws.onmessage) ws.onmessage({ data: new Uint8Array([104, 105]).buffer });
    await el.updateComplete;
    expect(el.querySelector('.visor-surface-host')).not.toBeNull();
    // The mocked Terminal collects every write; the frame must land there.
    expect(el._term.written).toHaveLength(1);
    expect(new Uint8Array(el._term.written[0])).toEqual(new Uint8Array([104, 105]));
  });

  it('defaults to the top position and reflects it as an attribute', async () => {
    const { el } = await mountVisor();
    expect(el.position).toBe('top');
    expect(el.getAttribute('position')).toBe('top');
  });

  it('honours a persisted bottom preference', async () => {
    localStorage.setItem('decafclaw-visor-position', 'bottom');
    const { el } = await mountVisor();
    expect(el.position).toBe('bottom');
    expect(el.getAttribute('position')).toBe('bottom');
  });

  it('togglePosition() flips and persists the preference', async () => {
    const { el } = await mountVisor({ position: 'top' });
    el.togglePosition();
    await el.updateComplete;
    expect(el.position).toBe('bottom');
    expect(el.getAttribute('position')).toBe('bottom');
    expect(localStorage.getItem('decafclaw-visor-position')).toBe('bottom');
    el.togglePosition();
    await el.updateComplete;
    expect(el.position).toBe('top');
    expect(localStorage.getItem('decafclaw-visor-position')).toBe('top');
  });

  it('renders the header controls: position toggle and close', async () => {
    const { el } = await mountVisor({ open: true, convId: 'c1' });
    const positionBtn = el.querySelector('.visor-position-btn');
    const closeBtn = el.querySelector('.dc-overlay-close-x');
    expect(positionBtn).not.toBeNull();
    expect(closeBtn).not.toBeNull();
    positionBtn.click();
    await el.updateComplete;
    expect(el.position).toBe('bottom');
    closeBtn.click();
    await el.updateComplete;
    expect(el.open).toBe(false);
  });

  it('retargets to the new conversation when convId changes while attached', async () => {
    const { el } = await mountVisor({ open: true, convId: 'c1' });
    el.convId = 'c2';
    await el.updateComplete;
    // Old socket dropped, fresh one opened against the new key.
    expect(FakeWebSocket.instances).toHaveLength(2);
    const ws = FakeWebSocket.instances.at(-1);
    expect(ws.url).toContain('/ws/terminal/');
    expect(ws.url).toContain('c2');
    expect(ws.url).toContain('visor');
  });

  it('shows a restart banner when the shell exits, and restart reconnects', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    ws.serverJson({ type: 'session_ended', reason: 'exited', exit_status: 0 });
    await el.updateComplete;

    const banner = el.querySelector('.visor-banner');
    expect(banner).not.toBeNull();
    expect(banner.textContent).toContain('exit 0');

    el.restart();
    await el.updateComplete;
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(el.querySelector('.visor-banner')).toBeNull();
  });

  it('shows a retry banner when the server refuses to spawn (no_session)', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    ws.serverJson({ type: 'session_ended', reason: 'no_session', exit_status: null });
    await el.updateComplete;

    const banner = el.querySelector('.visor-banner');
    expect(banner).not.toBeNull();
    expect(banner.textContent).toMatch(/unavailable/i);
    const btn = /** @type {HTMLButtonElement} */ (banner.querySelector('button'));
    expect(btn.textContent).toMatch(/retry/i);
  });

  it('tears the socket down when removed from the DOM', async () => {
    const { el, ws } = await mountVisor({ open: true, convId: 'c1' });
    el.remove();
    expect(ws.readyState).toBe(3);
  });
});

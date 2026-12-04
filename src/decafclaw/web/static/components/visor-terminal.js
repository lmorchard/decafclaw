import { LitElement, html, nothing } from 'lit';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { WebLinksAddon } from '@xterm/addon-web-links';
import {
  VISOR_TAB_ID,
  loadVisorPosition,
  saveVisorPosition,
} from '../lib/visor-state.js';

// Reconnect backoff schedule (ms) for unexpected WS closes — same schedule as
// the canvas terminal widget, for the same reason: give up after a bounded
// number of attempts and let the user retry instead of reconnect-spamming.
const BACKOFF = [1000, 2000, 4000, 8000, 16000, 30000];

/**
 * Visor terminal pane (issue #2172).
 *
 * A Quake-style drop-down shell for the web UI: a wide, short terminal that
 * toggles in from the top (drop-down shade) or the bottom (slide-up drawer),
 * via a global shortcut (Ctrl+` / F12), the control-strip button, or this
 * element's `toggle()`. The position preference persists in localStorage.
 *
 * The pane connects to `/ws/terminal/{convId}/visor` — the same human-only
 * PTY endpoint the canvas terminal widget uses, with a stable `visor` tab id
 * so the server get-or-spawns one shell per conversation. Hiding the visor
 * only slides it away: the element stays mounted and the socket stays open,
 * so shell state (and the server-side ring buffer) survives every toggle.
 */
export class VisorTerminal extends LitElement {
  static properties = {
    open: { type: Boolean, reflect: true },
    position: { type: String, reflect: true },
    convId: { type: String, attribute: 'conv-id' },
    _state: { state: true },
    _endedReason: { state: true },
    _endedStatus: { state: true },
  };

  createRenderRoot() { return this; }  // light DOM, matches the other chat components

  constructor() {
    super();
    this.open = false;
    this.position = loadVisorPosition();
    this.convId = '';
    this._state = 'waiting';     // waiting|connecting|replaying|attached|disconnected|error|ended
    this._endedReason = null;    // 'exited' | 'no_session'
    this._endedStatus = null;
    this._attempts = 0;
    this._ws = null;
    this._term = null;
    this._fit = null;
    this._ro = null;
    this._surfaceHost = null;
    this._reconnectTimer = null;
    this._resizeTimer = null;
    this._lastCols = 0;          // last size sent to the server (resize dedup)
    this._lastRows = 0;
    this._connectedKey = null;   // convId of the session we're attached to
  }

  connectedCallback() {
    super.connectedCallback();
    this.setAttribute('role', 'region');
    this.setAttribute('aria-label', 'Visor terminal');
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this._teardown();
  }

  /** @param {Map<string, any>} changed */
  updated(changed) {
    if (changed.has('convId')) {
      const key = this.convId || null;
      if (key && this._connectedKey && key !== this._connectedKey) {
        // Switched conversations while attached: drop the old socket and
        // connect to the new conversation's visor session (the server
        // get-or-spawns it). Mirrors the canvas widget's retarget path.
        this._retarget();
      }
    }
    const justOpened = changed.has('open') && this.open;
    if (justOpened) {
      // The pane is fixed-size, so the re-show itself never changes the
      // fitted size — schedule the resize anyway so the first show (and any
      // post-reconnect show) ships exactly one size once layout settles.
      this._scheduleResize();
    }
    // Runs after every update, including the first render — by now the
    // surface host exists, so the lazy first connect can mount. Covers
    // convId arriving while open, and a connect that found no surface yet.
    if (this.open && this.convId) this._maybeConnect();
    if (justOpened) this._term?.focus();
  }

  // -- public control surface -------------------------------------------------

  toggle() {
    this.open = !this.open;
  }

  close() {
    this.open = false;
  }

  /** Flip between the top drop-down and bottom drawer, persisting the choice. */
  togglePosition() {
    this.position = this.position === 'top' ? 'bottom' : 'top';
    saveVisorPosition(this.position);
    this._scheduleResize();
  }

  // -- socket lifecycle -------------------------------------------------------

  /** Drop the old session's socket/state and reconnect to the new target. */
  _retarget() {
    this._teardownSocket();
    this._mountTerminal();
    this._term?.reset();   // the new conversation's replay REPLACES on-screen content
    this._endedReason = null;
    this._endedStatus = null;
    this._attempts = 0;
    this._state = 'connecting';
    this._connect();
  }

  _mountTerminal() {
    if (this._term) return;  // idempotent across disconnect/reconnect
    const host = /** @type {HTMLElement|null} */ (this.querySelector('.visor-surface-host'));
    if (!host) return;       // not rendered yet; updated() will retry via _maybeConnect
    this._surfaceHost = host;
    this._term = new Terminal({ convertEol: false, fontSize: 13, theme: this._theme() });
    this._fit = new FitAddon();
    this._term.loadAddon(this._fit);
    this._term.loadAddon(new WebLinksAddon());
    this._term.open(host);
    this._fit.fit();
    this._term.onData((d) => {
      // Same focus-report filter as the canvas terminal widget (#1476):
      // xterm.js emits focus reports when its helper textarea blurs, and a
      // line-oriented shell echoes them as ^[[I/^[[O garbage.
      const data = this._term.buffer.active.type === 'alternate'
        ? d
        : d.replace(/\x1b\[[IO]/g, '');
      if (data) this._send({ type: 'input', data });
    });
    this._ro = new ResizeObserver(() => this._scheduleResize());
    this._ro.observe(host);
  }

  _theme() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name, fallback) => (cs.getPropertyValue(name).trim() || fallback);
    return {
      background: v('--pico-card-background-color', '#11191f'),
      foreground: v('--pico-color', '#e8e8e8'),
      cursor: v('--pico-color', '#e8e8e8'),
    };
  }

  _maybeConnect() {
    if (this._ws) return;                 // already connecting/connected
    if (this._state === 'ended') return;  // clean end — the banner offers restart
    if (!this.convId) {
      this._state = 'waiting';
      return;
    }
    this._connect();
  }

  _wsUrl() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    return `${proto}://${location.host}/ws/terminal/`
      + `${encodeURIComponent(this.convId)}/${VISOR_TAB_ID}`;
  }

  _connect() {
    this._mountTerminal();
    if (!this._term) return;  // surface host not mounted yet; retry on next update
    this._state = 'connecting';
    this._connectedKey = this.convId;
    // Force the post-replay resize to send: each socket registers its viewport
    // server-side on its first `resize` frame, so the dedup must not swallow
    // the initial size after a (re)connect.
    this._lastCols = 0;
    this._lastRows = 0;
    const ws = new WebSocket(this._wsUrl());
    ws.binaryType = 'arraybuffer';
    this._ws = ws;
    ws.onopen = () => {
      this._attempts = 0;
      this._state = 'replaying';
      this._term.reset();  // replayed scrollback REPLACES, not appends to, live content
    };
    ws.onmessage = (e) => this._onMessage(e);
    ws.onclose = () => this._onClose();
    ws.onerror = () => { /* onclose follows; reconnect handled there */ };
  }

  /** @param {MessageEvent} e */
  _onMessage(e) {
    if (typeof e.data !== 'string') {            // binary → terminal output
      this._term.write(new Uint8Array(e.data));
      return;
    }
    let msg;
    try {
      msg = JSON.parse(e.data);
    } catch {
      return;  // ignore malformed control frame
    }
    if (msg.type === 'buffer_replay_done') {
      this._state = 'attached';
      this._scheduleResize();  // send the initial size once, debounced
    } else if (msg.type === 'session_ended') {
      this._onSessionEnded(msg);
    }
    // size_changed: server letterbox hint — xterm already fit locally.
  }

  /**
   * The session is over. Unlike the canvas widget (which closes the tab),
   * the visor stays open and offers a way forward:
   *
   * - `exited` — the shell ran and finished. Keep the final screenful
   *   readable; the banner offers a restart (the reconnect get-spawns a
   *   fresh shell server-side).
   * - `no_session` — the server refused to spawn (session cap, fork
   *   failure). Banner offers a retry.
   */
  _onSessionEnded(msg) {
    this._endedStatus = msg.exit_status ?? null;
    this._endedReason = msg.reason === 'no_session' ? 'no_session' : 'exited';
    this._state = 'ended';
    this._teardownSocket();
  }

  /** Banner action: drop the ended state and reconnect (get-spawns a new shell). */
  restart() {
    this._teardownSocket();
    this._mountTerminal();
    if (this._term) this._term.reset();
    this._endedReason = null;
    this._endedStatus = null;
    this._attempts = 0;
    this._state = 'connecting';
    this._connect();
  }

  _onClose() {
    this._ws = null;
    if (this._state === 'ended') return;          // clean end, no reconnect
    if (this._attempts >= BACKOFF.length) {
      this._state = 'error';
      return;
    }
    const delay = BACKOFF[this._attempts++];
    this._state = 'disconnected';
    this._reconnectTimer = setTimeout(() => this._connect(), delay);
  }

  /**
   * Coalesce ResizeObserver bursts and the show/position-change fits into
   * exactly one fit + resize send, after layout settles — the same debounce
   * the canvas widget uses so intermediate sizes never reach the PTY (each
   * genuine TIOCSWINSZ makes the shell reprint its prompt).
   */
  _scheduleResize() {
    clearTimeout(this._resizeTimer);
    this._resizeTimer = setTimeout(() => this._onResize(), 150);
  }

  _onResize() {
    if (!this._fit || !this._term) return;
    this._fit.fit();
    const { cols, rows } = this._term;
    // Dedup: only tell the server when the fitted size actually changed.
    if (cols === this._lastCols && rows === this._lastRows) return;
    if (this._send({ type: 'resize', cols, rows })) {
      this._lastCols = cols;
      this._lastRows = rows;
    }
  }

  /** @param {Object} obj @returns {boolean} whether the frame was transmitted */
  _send(obj) {
    if (this._ws && this._ws.readyState === WebSocket.OPEN) {
      this._ws.send(JSON.stringify(obj));
      return true;
    }
    return false;
  }

  _teardownSocket() {
    if (this._ws) {
      this._ws.onclose = null;
      this._ws.onerror = null;
      this._ws.onmessage = null;
      this._ws.close();
      this._ws = null;
    }
    clearTimeout(this._reconnectTimer);
    this._reconnectTimer = null;
  }

  _teardown() {
    this._teardownSocket();
    if (this._ro) { this._ro.disconnect(); this._ro = null; }
    if (this._term) { this._term.dispose(); this._term = null; }
    this._fit = null;
    this._surfaceHost = null;
  }

  // -- rendering ---------------------------------------------------------------

  _statusText() {
    switch (this._state) {
      case 'waiting': return this.convId ? '' : '[waiting for conversation]';
      case 'connecting': return '[connecting…]';
      case 'replaying': return '[restoring…]';
      case 'disconnected': return '[reconnecting…]';
      case 'error': return '[disconnected — retry below]';
      default: return '';
    }
  }

  render() {
    const status = this._statusText();
    const nextPosition = this.position === 'top' ? 'bottom' : 'top';
    return html`
      <div class="visor-header dc-overlay-header">
        <span class="visor-title" aria-hidden="true">&gt;_</span>
        <span class="visor-heading">Visor terminal</span>
        <span class="visor-status" role="status">${status}</span>
        <div class="visor-header-actions">
          <button
            type="button"
            class="visor-position-btn dc-icon-btn"
            title=${`Move visor to the ${nextPosition}`}
            aria-label=${`Move visor to the ${nextPosition}`}
            @click=${this.togglePosition}
          >&#x2195;</button>
          <button
            type="button"
            class="dc-overlay-close-x"
            title="Close visor (Ctrl+&#96;)"
            aria-label="Close visor"
            @click=${this.close}
          >&times;</button>
        </div>
      </div>
      ${this._state === 'ended' ? html`
        <div class="visor-banner ${this._endedReason === 'no_session' ? 'visor-banner--alert' : ''}">
          ${this._endedReason === 'no_session'
            ? html`<span>[terminal unavailable — the session cap may be reached]</span>`
            : html`<span>[session ended · exit ${this._endedStatus ?? '?'}]</span>`}
          <button type="button" @click=${this.restart}>
            ${this._endedReason === 'no_session' ? 'Retry' : 'Restart shell'}
          </button>
        </div>
      ` : nothing}
      <div class="visor-surface-host"></div>
    `;
  }
}

customElements.define('visor-terminal', VisorTerminal);

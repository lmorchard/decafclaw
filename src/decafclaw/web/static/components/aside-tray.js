import { LitElement, html } from 'lit';
import { DefaultService } from '../lib/api-client/index.js';
import { showToast } from '../lib/toast.js';

/** @typedef {import('../lib/api-client/index.js').AsideResponse} AsideRecord */

/** Pill icons per ember kind (#2153), mirrored from decafclaw.embers.EMBER_ICONS. */
const EMBER_ICONS = { rhyme: '⚡', person: '👤', meme: '💡' };

/**
 * Aside margin tray (#2150, the "Reverse BTW" channel) + ambient embers (#2153).
 *
 * Out-of-band presentation for agent asides raised after a settled turn, and
 * for ambient connection embers raised when a browser tab fingerprint meets
 * the vault. Asides are never injected into the conversation; this tray
 * floats at the page margin and offers the bounded 1-turn resolution
 * contract: dismiss, micro-answer (1 line), or fork into a dedicated session.
 *
 * Embers render as quiet pills in the tray header — never focus-stealing,
 * never a sound, never an overlay on the browsing tab. Clicking a pill opens
 * its two-sentence resonance card with the ember actions: Stash to Journal,
 * Discuss in Chat (the fork endpoint), or Dismiss. Unclicked embers
 * evaporate over the wire when navigation moves on.
 *
 * Push-driven: app.js re-dispatches `aside-created` / `aside-resolved` /
 * `aside-snoozed` window events from the WebSocket, and `ws-connected`
 * re-seeds the list via REST after a reconnect. The header's Snooze button
 * toggles the quiet period: while snoozed it reads **Snoozed** and a click
 * posts `seconds: 0` to end it early (#2669); pushed `snooze_until`
 * timestamps keep every tab converging on one state.
 */
export class AsideTray extends LitElement {
  static properties = {
    _asides: { type: Array, state: true },
    _snoozed: { type: Boolean, state: true },
    _answeringId: { type: String, state: true },
    _draft: { type: String, state: true },
    _busyId: { type: String, state: true },
    _collapsed: { type: Boolean, state: true },
    _openEmberId: { type: String, state: true },
  };

  createRenderRoot() {
    return this;
  }

  constructor() {
    super();
    /** @type {AsideRecord[]} */
    this._asides = [];
    this._snoozed = false;
    this._answeringId = '';
    this._draft = '';
    this._busyId = '';
    this._collapsed = false;
    this._openEmberId = '';
    this._onWsConnected = () => this.#refresh();
    this._onAsideCreated = (/** @type {Event} */ e) => this.#applyCreated(/** @type {CustomEvent} */ (e));
    this._onAsideResolved = (/** @type {Event} */ e) => this.#applyResolved(/** @type {CustomEvent} */ (e));
    this._onAsideSnoozed = (/** @type {Event} */ e) => {
      const detail = /** @type {CustomEvent} */ (e).detail;
      // Unsnooze posts ``seconds: 0`` (#2669), so compare the pushed
      // timestamp against the clock instead of assuming a push always means
      // snoozed — that keeps every tab and reload converging on one state.
      const until = detail ? Number(detail.snooze_until) : Number.NaN;
      this._snoozed = Number.isFinite(until) ? until > Date.now() / 1000 : true;
    };
  }

  connectedCallback() {
    super.connectedCallback();
    window.addEventListener('ws-connected', this._onWsConnected);
    window.addEventListener('aside-created', this._onAsideCreated);
    window.addEventListener('aside-resolved', this._onAsideResolved);
    window.addEventListener('aside-snoozed', this._onAsideSnoozed);
    this.#refresh();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('ws-connected', this._onWsConnected);
    window.removeEventListener('aside-created', this._onAsideCreated);
    window.removeEventListener('aside-resolved', this._onAsideResolved);
    window.removeEventListener('aside-snoozed', this._onAsideSnoozed);
  }

  async #refresh() {
    try {
      const data = await DefaultService.listAsidesApiAsidesGet();
      // Keep only unresolved asides visible; the tray is for taps on the
      // shoulder, not an archive.
      this._asides = (data.asides || []).filter((/** @type {any} */ a) => a.status === 'pending');
      this._snoozed = Boolean(data.snoozed);
    } catch (_e) {
      // Poll quietly — network blips shouldn't break the UI.
    }
  }

  /** @param {CustomEvent} e */
  #applyCreated(e) {
    const aside = e.detail && e.detail.aside;
    if (!aside || !aside.id) return;
    if (this._asides.some((a) => a.id === aside.id)) return;
    this._asides = [aside, ...this._asides];
  }

  /** @param {CustomEvent} e */
  #applyResolved(e) {
    const id = e.detail && e.detail.id;
    if (!id) return;
    this._asides = this._asides.filter((a) => a.id !== id);
    if (this._answeringId === id) {
      this._answeringId = '';
      this._draft = '';
    }
    if (this._openEmberId === id) this._openEmberId = '';
  }

  /** @param {string} id */
  async #dismiss(id) {
    this._busyId = id;
    try {
      await DefaultService.asideDismissApiAsidesIdDismissPost(id);
    } catch (_e) {
      // Leave the card in place so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  /** @param {string} id */
  async #stash(id) {
    this._busyId = id;
    try {
      await DefaultService.asideStashApiAsidesIdStashPost(id);
    } catch (_e) {
      // Leave the pill in place so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  /** @param {string} id */
  async #answer(id) {
    const answer = this._draft.trim();
    if (!answer) return;
    this._busyId = id;
    try {
      await DefaultService.asideAnswerApiAsidesIdAnswerPost(id, { answer });
      this._answeringId = '';
      this._draft = '';
    } catch (_e) {
      // Keep the draft so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  /** @param {string} id */
  async #fork(id) {
    this._busyId = id;
    try {
      const result = await DefaultService.asideForkApiAsidesIdForkPost(id, {});
      if (result && result.target_conv_id) {
        // The primary conversation stays put (#2150); the forked session
        // appears in the sidebar for the user to open.
        showToast(`Forked into a new session (${result.target_conv_id}).`);
      }
      if (result && result.error) showToast(`Fork issue: ${result.error}`);
    } catch (_e) {
      // Leave the card in place so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  async #toggleSnooze() {
    // Unsnooze reuses the same endpoint with ``seconds: 0`` (#2669): the
    // quiet period ends early and the server's ``snooze_until`` keeps this
    // tab and every other tab in sync.
    const seconds = this._snoozed ? 0 : 3600;
    try {
      const result = await DefaultService.asideSnoozeApiAsidesSnoozePost({ seconds });
      const until = result ? Number(result.snooze_until) : Number.NaN;
      this._snoozed = Number.isFinite(until) ? until > Date.now() / 1000 : !this._snoozed;
    } catch (_e) {
      // Leave the state unchanged so the user can retry.
    }
  }

  render() {
    if (!this._asides.length) return '';
    const embers = this._asides.filter((a) => /** @type {any} */ (a).kind === 'ember');
    const notes = this._asides.filter((a) => /** @type {any} */ (a).kind !== 'ember');
    const openEmber = embers.find((a) => a.id === this._openEmberId) || null;
    return html`
      <aside class="aside-tray" aria-label="Agent asides">
        <div class="aside-tray-header">
          <span class="aside-tray-title">Asides</span>
          <button type="button" class="aside-tray-snooze ${this._snoozed ? 'aside-tray-snooze-on' : ''}"
            title=${this._snoozed ? 'Asides are snoozed — click to resume them' : 'Snooze asides for an hour'}
            @click=${() => this.#toggleSnooze()}>${this._snoozed ? 'Snoozed' : 'Snooze'}</button>
          <button type="button" class="aside-tray-collapse" @click=${() => { this._collapsed = !this._collapsed; }}>
            ${this._collapsed ? '+' : '–'}
          </button>
        </div>
        ${embers.length
          ? html`
              <div class="ember-row" role="group" aria-label="Ambient connection embers">
                ${embers.map((ember) => {
                  const rec = /** @type {any} */ (ember);
                  const icon = EMBER_ICONS[rec.ember_kind] || '✨';
                  return html`
                    <button
                      type="button"
                      class="ember-pill ${this._openEmberId === ember.id ? 'ember-pill-open' : ''}"
                      data-ember-id=${ember.id}
                      title=${rec.prompt || ''}
                      ?disabled=${this._busyId === ember.id}
                      @click=${() => { this._openEmberId = this._openEmberId === ember.id ? '' : ember.id; }}
                    >
                      <span class="ember-icon">${icon}</span>
                      <span class="ember-entity">${rec.entity || rec.topic}</span>
                    </button>
                  `;
                })}
              </div>
            `
          : ''}
        ${openEmber
          ? html`
              <div class="aside-card ember-card" data-ember-id=${openEmber.id}>
                <div class="aside-card-topic">
                  ${EMBER_ICONS[/** @type {any} */ (openEmber).ember_kind] || '✨'}
                  ${/** @type {any} */ (openEmber).entity || openEmber.topic}
                </div>
                ${/** @type {any} */ (openEmber).tab_title
                  ? html`<div class="ember-tab-title">${/** @type {any} */ (openEmber).tab_title}</div>`
                  : ''}
                <div class="aside-card-prompt">${openEmber.prompt}</div>
                <div class="aside-card-actions">
                  <button type="button" class="aside-btn aside-btn-stash" title="Stash to today's journal"
                    ?disabled=${this._busyId === openEmber.id}
                    @click=${() => this.#stash(openEmber.id)}>Stash</button>
                  <button type="button" class="aside-btn aside-btn-discuss" title="Discuss in a dedicated session"
                    ?disabled=${this._busyId === openEmber.id}
                    @click=${() => this.#fork(openEmber.id)}>Discuss</button>
                  <button type="button" class="aside-btn aside-btn-dismiss" title="Dismiss"
                    ?disabled=${this._busyId === openEmber.id}
                    @click=${() => this.#dismiss(openEmber.id)}>Dismiss</button>
                </div>
              </div>
            `
          : ''}
        ${this._collapsed
          ? ''
          : notes.map((aside) => html`
              <div class="aside-card" data-aside-id=${aside.id}>
                <div class="aside-card-topic">${aside.topic}</div>
                <div class="aside-card-prompt">${aside.prompt}</div>
                ${this._answeringId === aside.id
                  ? html`
                      <form class="aside-answer-form" @submit=${(/** @type {Event} */ e) => { e.preventDefault(); this.#answer(aside.id); }}>
                        <input type="text" .value=${this._draft} placeholder="One-line answer…"
                          @input=${(/** @type {Event} */ e) => { this._draft = /** @type {HTMLInputElement} */ (e.target).value; }} />
                        <button type="submit" ?disabled=${this._busyId === aside.id || !this._draft.trim()}>Send</button>
                      </form>
                    `
                  : html`
                      <div class="aside-card-actions">
                        <button type="button" class="aside-btn aside-btn-dismiss" title="Dismiss"
                          ?disabled=${this._busyId === aside.id}
                          @click=${() => this.#dismiss(aside.id)}>✕</button>
                        <button type="button" class="aside-btn aside-btn-answer"
                          ?disabled=${this._busyId === aside.id}
                          @click=${() => { this._answeringId = aside.id; this._draft = ''; }}>Answer</button>
                        <button type="button" class="aside-btn aside-btn-fork" title="Fork into a dedicated session"
                          ?disabled=${this._busyId === aside.id}
                          @click=${() => this.#fork(aside.id)}>Fork</button>
                      </div>
                    `}
              </div>
            `)}
      </aside>
    `;
  }
}

customElements.define('aside-tray', AsideTray);
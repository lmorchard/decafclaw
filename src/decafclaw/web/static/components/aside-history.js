import { LitElement, html, nothing, render } from 'lit';
import { DefaultService } from '../lib/api-client/index.js';
import { showToast } from '../lib/toast.js';
import { formatRelativeTime } from '../lib/utils.js';

/** @typedef {import('../lib/api-client/index.js').AsideResponse} AsideRecord */

/** Status filter choices for the history panel; `all` maps to `?status=all`. */
const STATUS_OPTIONS = [
  { value: 'all', label: 'All' },
  { value: 'pending', label: 'Pending' },
  { value: 'tucked', label: 'Tucked' },
  { value: 'dismissed', label: 'Dismissed' },
  { value: 'answered', label: 'Answered' },
  { value: 'forked', label: 'Forked' },
  { value: 'stashed', label: 'Stashed' },
  { value: 'evaporated', label: 'Evaporated' },
];

/**
 * Statuses whose asides still accept Answer/Fork (#2670): the live tray
 * path plus the retroactive revisit of auto-tucked (#2669) and dismissed
 * records. Terminal states (answered/forked/stashed/evaporated) only offer
 * navigation links.
 */
const ACTIONABLE_STATUSES = new Set(['pending', 'tucked', 'dismissed']);

/**
 * Aside history panel (#2670): the browsable counterpart to the ephemeral
 * `<aside-tray>`. The tray shows only *pending* asides and drops them once
 * resolved; this panel opens at will beside the notification bell and lists
 * the full Reverse BTW history (`GET /api/asides?status=all`, with an
 * optional status filter), so a tucked, dismissed, or simply missed aside
 * can still be answered or forked later.
 *
 * Each entry shows the topic, prompt, creation time, and current status,
 * plus recorded `answer`/`fork_conv_id` outcomes and a clickable
 * `origin_conv_id` link back to the source conversation (app.js's shared
 * conversation-link interceptor routes the click). Forking offers the same
 * one-click "Open it" toast as the tray.
 *
 * Push-driven like the tray: `aside-created` prepends and `aside-resolved`
 * updates the entry's status in place while the panel is open, and
 * `ws-connected` re-seeds after a reconnect. The margin tray's
 * empty-by-default behavior is untouched.
 *
 * Mirrors notification-inbox.js's portal pattern: the panel renders into a
 * body-level mount so it escapes the sidebar's transformed/overflowing
 * ancestors, anchors fixed beside the trigger on desktop, and becomes a
 * full-screen sheet on phone-width viewports.
 */
export class AsideHistory extends LitElement {
  static properties = {
    _open: { type: Boolean, state: true },
    _asides: { type: Array, state: true },
    _statusFilter: { type: String, state: true },
    _loading: { type: Boolean, state: true },
    _error: { type: String, state: true },
    _panelStyle: { type: String, state: true },
    _answeringId: { type: String, state: true },
    _draft: { type: String, state: true },
    _busyId: { type: String, state: true },
    // Phone-width tracking (#2645 pattern): full-screen sheet instead of a
    // popup anchored beside the button.
    _isMobileViewport: { type: Boolean, state: true },
  };

  createRenderRoot() {
    return this;
  }

  constructor() {
    super();
    this._open = false;
    /** @type {AsideRecord[]} */
    this._asides = [];
    this._statusFilter = 'all';
    this._loading = false;
    this._error = '';
    this._panelStyle = '';
    this._answeringId = '';
    this._draft = '';
    this._busyId = '';
    // jsdom and older browsers may lack matchMedia; the optional calls
    // leave the desktop path untouched there (notification-inbox.js).
    this._mq = window.matchMedia?.('(max-width: 639px)') ?? null;
    this._onMqChange = () => {
      this._isMobileViewport = Boolean(this._mq?.matches);
      if (this._open) this.#positionPanel();
    };
    this._isMobileViewport = Boolean(this._mq?.matches);
    this._mq?.addEventListener('change', this._onMqChange);
    // Bound listeners; held on the instance so we can remove them on disconnect.
    this._onWsConnected = () => {
      if (this._open) this.#refreshList();
    };
    this._onAsideCreated = (/** @type {Event} */ e) => this.#applyCreated(/** @type {CustomEvent} */ (e));
    this._onAsideResolved = (/** @type {Event} */ e) => this.#applyResolved(/** @type {CustomEvent} */ (e));
  }

  connectedCallback() {
    super.connectedCallback();
    window.addEventListener('ws-connected', this._onWsConnected);
    window.addEventListener('aside-created', this._onAsideCreated);
    window.addEventListener('aside-resolved', this._onAsideResolved);
    // Mount point for the panel at document.body so it escapes any
    // transformed ancestor (e.g. the mobile sidebar's translateX, which
    // would otherwise become the containing block for `position: fixed`
    // and clip the panel). Lit owns the contents via render() in updated().
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'aside-history-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('ws-connected', this._onWsConnected);
    window.removeEventListener('aside-created', this._onAsideCreated);
    window.removeEventListener('aside-resolved', this._onAsideResolved);
    this._mq?.removeEventListener('change', this._onMqChange);
    this._mq = null;
    this.#removeDocClickListener();
    if (this._onWinResize) {
      window.removeEventListener('resize', this._onWinResize);
      this._onWinResize = null;
    }
    if (this._panelMount) {
      // Clear Lit's tree before removing the node so directives clean up.
      render(nothing, this._panelMount);
      this._panelMount.remove();
      this._panelMount = null;
    }
  }

  updated(changedProps) {
    super.updated?.(changedProps);
    // Render the panel template into the body-level mount on every update,
    // so Lit reactivity continues to work even though the panel lives
    // outside the component's normal render root.
    if (this._panelMount) {
      render(this.#renderPanel(), this._panelMount);
    }
  }

  /**
   * @param {CustomEvent} e
   */
  #applyCreated(e) {
    const aside = e.detail && e.detail.aside;
    if (!aside || !aside.id || !this._open) return;
    if (this._statusFilter !== 'all' && aside.status !== this._statusFilter) return;
    if (this._asides.some((a) => a.id === aside.id)) return;
    this._asides = [aside, ...this._asides];
  }

  /**
   * @param {CustomEvent} e
   */
  #applyResolved(e) {
    const detail = e.detail || {};
    const id = detail.id;
    if (!id || !this._open) return;
    const status = detail.status;
    // History keeps resolved entries visible with their new status (that is
    // the point of the view). A push from another tab carries only id +
    // status, so answer/fork_conv_id fill in on the next open; our own
    // Answer/Fork responses patch them locally right away.
    this._asides = this._asides.map((a) => (a.id === id && status ? { ...a, status } : a));
    if (this._statusFilter !== 'all' && status) {
      this._asides = this._asides.filter((a) => a.status === this._statusFilter);
    }
    if (this._answeringId === id) {
      this._answeringId = '';
      this._draft = '';
    }
  }

  async #refreshList() {
    this._loading = true;
    this._error = '';
    try {
      const data = await DefaultService.listAsidesApiAsidesGet(this._statusFilter);
      this._asides = data.asides || [];
    } catch (e) {
      this._error = (e instanceof Error ? e.message : '') || 'Failed to load';
    } finally {
      this._loading = false;
    }
  }

  #togglePanel() {
    if (this._open) {
      this.#closePanel();
    } else {
      this.#openPanel();
    }
  }

  #openPanel() {
    if (this._open) return;
    this._open = true;
    this.#positionPanel();
    this.#refreshList();
    // Defer so the current click doesn't immediately close the panel via
    // the document-level listener we're about to register (mirrors
    // notification-inbox.js).
    requestAnimationFrame(() => {
      if (!this._open) return;
      this._onDocClick = (e) => {
        // Panel lives in document.body via the portal mount, so it isn't
        // inside `this` — check the mount too before deciding to close.
        if (this.contains(e.target)) return;
        if (this._panelMount?.contains(e.target)) return;
        this.#closePanel();
      };
      document.addEventListener('click', this._onDocClick, true);
      this._onWinResize = () => this.#positionPanel();
      window.addEventListener('resize', this._onWinResize);
    });
  }

  #closePanel() {
    if (!this._open) return;
    this._open = false;
    this.#removeDocClickListener();
    if (this._onWinResize) {
      window.removeEventListener('resize', this._onWinResize);
      this._onWinResize = null;
    }
  }

  /**
   * Position the panel fixed to the viewport so it escapes the sidebar's
   * overflow:hidden (mirrors notification-inbox.js). On phone-width
   * viewports the inline anchor styles are cleared and the stylesheet lays
   * the panel out as a full-screen sheet.
   */
  #positionPanel() {
    if (this._isMobileViewport) {
      this._panelStyle = '';
      return;
    }
    const btn = this.querySelector('.aside-history-btn');
    if (!btn) return;
    const rect = btn.getBoundingClientRect();
    const panelWidth = Math.min(380, window.innerWidth - 16);
    const gap = 6;
    let left = rect.right + gap;
    // If the panel would overflow the right edge, nudge it back.
    if (left + panelWidth > window.innerWidth - 8) {
      left = Math.max(8, window.innerWidth - panelWidth - 8);
    }
    const bottom = Math.max(8, window.innerHeight - rect.bottom);
    this._panelStyle = `left:${left}px; bottom:${bottom}px; width:${panelWidth}px;`;
  }

  #removeDocClickListener() {
    if (this._onDocClick) {
      document.removeEventListener('click', this._onDocClick, true);
      this._onDocClick = null;
    }
  }

  /** @param {Event} e */
  #onFilterChange(e) {
    const value = /** @type {HTMLSelectElement} */ (e.target).value;
    if (value === this._statusFilter) return;
    this._statusFilter = value;
    this.#refreshList();
  }

  /**
   * @param {string} id
   */
  async #answer(id) {
    const answer = this._draft.trim();
    if (!answer) return;
    this._busyId = id;
    try {
      const result = await DefaultService.asideAnswerApiAsidesIdAnswerPost(id, { answer });
      if (result && result.aside) {
        this._asides = this._asides.map((a) => (a.id === id ? { ...a, ...result.aside } : a));
      }
      this._answeringId = '';
      this._draft = '';
    } catch (_e) {
      // Keep the draft so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  /**
   * @param {string} id
   */
  async #fork(id) {
    this._busyId = id;
    try {
      const result = await DefaultService.asideForkApiAsidesIdForkPost(id, {});
      if (result && result.aside) {
        this._asides = this._asides.map((a) => (a.id === id ? { ...a, ...result.aside } : a));
      }
      if (result && result.target_conv_id) {
        // Same one-click navigation toast as the tray (#2668): focus only
        // moves when the user clicks the action.
        showToast('Forked into a new session.', 8000, {
          label: 'Open it',
          convId: result.target_conv_id,
        });
      }
      if (result && result.error) showToast(`Fork issue: ${result.error}`);
    } catch (_e) {
      // Leave the entry in place so the user can retry.
    } finally {
      this._busyId = '';
    }
  }

  /** @param {AsideRecord} aside */
  #renderActions(aside) {
    if (this._answeringId === aside.id) {
      return html`
        <form
          class="aside-history-answer-form"
          @submit=${(/** @type {Event} */ e) => {
            e.preventDefault();
            this.#answer(aside.id);
          }}
        >
          <input
            type="text"
            .value=${this._draft}
            placeholder="One-line answer…"
            @input=${(/** @type {Event} */ e) => {
              this._draft = /** @type {HTMLInputElement} */ (e.target).value;
            }}
          />
          <button type="submit" ?disabled=${this._busyId === aside.id || !this._draft.trim()}>Send</button>
        </form>
      `;
    }
    return html`
      <div class="aside-history-actions">
        <button
          type="button"
          class="aside-history-btn-answer"
          title="Answer this aside"
          ?disabled=${this._busyId === aside.id}
          @click=${() => {
            this._answeringId = aside.id;
            this._draft = '';
          }}
          >Answer</button
        >
        <button
          type="button"
          class="aside-history-btn-fork"
          title="Fork into a dedicated session"
          ?disabled=${this._busyId === aside.id}
          @click=${() => this.#fork(aside.id)}
          >Fork</button
        >
      </div>
    `;
  }

  /** @param {AsideRecord} aside */
  #renderEntry(aside) {
    const actionable = ACTIONABLE_STATUSES.has(aside.status);
    return html`
      <div class="aside-history-entry" data-aside-id=${aside.id}>
        <div class="aside-history-entry-head">
          <span class="aside-history-topic">${aside.topic}</span>
          <span class="aside-history-status aside-status-${aside.status}">${aside.status}</span>
        </div>
        <div class="aside-history-prompt">${aside.prompt}</div>
        <div class="aside-history-meta">
          <span class="aside-history-time" title=${aside.created_at}>${formatRelativeTime(aside.created_at)}</span>
          ${aside.origin_conv_id
            ? html`<a
                class="conversation-link aside-history-origin"
                data-conv-id=${aside.origin_conv_id}
                href=${`?conv=${encodeURIComponent(aside.origin_conv_id)}`}
                title="Open the originating conversation"
                >from ${aside.origin_conv_id}</a
              >`
            : nothing}
          ${aside.fork_conv_id
            ? html`<a
                class="conversation-link aside-history-forked"
                data-conv-id=${aside.fork_conv_id}
                href=${`?conv=${encodeURIComponent(aside.fork_conv_id)}`}
                title="Open the forked session"
                >forked → ${aside.fork_conv_id}</a
              >`
            : nothing}
          ${aside.answer ? html`<span class="aside-history-answer">answered: ${aside.answer}</span>` : nothing}
        </div>
        ${actionable ? this.#renderActions(aside) : nothing}
      </div>
    `;
  }

  #renderPanel() {
    if (!this._open) return nothing;
    let body;
    if (this._loading && !this._asides.length) {
      body = html`<div class="aside-history-empty">Loading…</div>`;
    } else if (this._error) {
      body = html`<div class="aside-history-empty">Error: ${this._error}</div>`;
    } else if (!this._asides.length) {
      body = html`<div class="aside-history-empty">${
        this._statusFilter === 'all' ? 'No asides yet.' : `No ${this._statusFilter} asides.`
      }</div>`;
    } else {
      body = html`<div class="aside-history-list">${this._asides.map((a) => this.#renderEntry(a))}</div>`;
    }
    return html`
      <div class="aside-history-panel" role="dialog" aria-label="Aside history" style=${this._panelStyle}>
        <div class="aside-history-panel-header">
          <span class="aside-history-panel-title">Aside history</span>
          <select
            class="aside-history-filter"
            aria-label="Filter by status"
            @change=${(/** @type {Event} */ e) => this.#onFilterChange(e)}
          >
            ${STATUS_OPTIONS.map(
              (opt) => html`<option value=${opt.value} ?selected=${opt.value === this._statusFilter}>${opt.label}</option>`,
            )}
          </select>
          ${this._isMobileViewport
            ? html`
                <button
                  class="aside-history-close dc-overlay-close-x"
                  type="button"
                  aria-label="Close aside history"
                  @click=${() => this.#closePanel()}
                  >&times;</button
                >`
            : nothing}
        </div>
        ${body}
      </div>
    `;
  }

  render() {
    return html`
      <button
        class="aside-history-btn"
        type="button"
        aria-label="Aside history"
        aria-expanded=${this._open}
        title=${this._open ? 'Close aside history' : 'Browse past asides'}
        @click=${() => this.#togglePanel()}
      >
        <span aria-hidden="true">🕘</span>
      </button>
    `;
  }
}

customElements.define('aside-history', AsideHistory);
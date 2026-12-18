import { LitElement, html, nothing, render } from 'lit';
import { DefaultService, ApiError } from '../lib/api-client/index.js';
import { formatRelativeTime } from '../lib/utils.js';

const LIST_LIMIT = 20;

/** @typedef {import('../lib/api-client/index.js').NotificationResponse} NotificationRecord */

export class NotificationInbox extends LitElement {
  static properties = {
    _open: { type: Boolean, state: true },
    _count: { type: Number, state: true },
    _records: { type: Array, state: true },
    _loading: { type: Boolean, state: true },
    _error: { type: String, state: true },
    _panelStyle: { type: String, state: true },
    // Phone-width tracking (#2645): on mobile the panel becomes a
    // full-screen sheet instead of a popup anchored beside the bell.
    _isMobileViewport: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this._open = false;
    /** @type {import('../lib/api-client/index.js').NotificationCountResponse['count']} */
    this._count = 0;
    /** @type {NotificationRecord[]} */
    this._records = [];
    this._loading = false;
    this._error = '';
    this._panelStyle = '';
    // Phone-width tracking drives the full-screen sheet mode (#2645),
    // mirroring conversation-sidebar.js. jsdom and older browsers may
    // lack matchMedia; the optional calls leave the desktop path
    // untouched there.
    this._mq = window.matchMedia?.('(max-width: 639px)') ?? null;
    this._onMqChange = () => {
      this._isMobileViewport = Boolean(this._mq?.matches);
      // Re-anchor (or clear the inline anchor styles) if the breakpoint
      // flips while the panel is open, so the sheet CSS takes over
      // without waiting for the next window resize.
      if (this._open) this.#positionPanel();
    };
    this._isMobileViewport = Boolean(this._mq?.matches);
    this._mq?.addEventListener('change', this._onMqChange);
    // Bound listeners; held on the instance so we can remove them on disconnect.
    this._onWsConnected = () => this.#refreshCount();
    this._onNotifCreated = (/** @type {Event} */ e) => this.#applyEventUpdate(e);
    this._onNotifRead = (/** @type {Event} */ e) => this.#applyEventUpdate(e);
  }

  connectedCallback() {
    super.connectedCallback();
    // Seed once on mount; every subsequent update is pushed over the
    // WebSocket via app.js-dispatched window events. Reconnects re-seed
    // via `ws-connected`. See docs/behavior/notifications.md.
    this.#refreshCount();
    window.addEventListener('ws-connected', this._onWsConnected);
    window.addEventListener('notification-created', this._onNotifCreated);
    window.addEventListener('notification-read', this._onNotifRead);
    // Mount point for the panel at document.body so it escapes any
    // transformed ancestor (e.g. the mobile sidebar's translateX, which
    // would otherwise become the containing block for `position: fixed`
    // and clip the panel). Lit owns the contents via render() in updated().
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'notification-panel-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('ws-connected', this._onWsConnected);
    window.removeEventListener('notification-created', this._onNotifCreated);
    window.removeEventListener('notification-read', this._onNotifRead);
    this._mq?.removeEventListener('change', this._onMqChange);
    this._mq = null;
    this.#removeDocClickListener();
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
   * Handler for both `notification-created` and `notification-read` window
   * events. Both carry a post-change `unread_count` so the bell badge is
   * authoritative; when the dropdown happens to be open we also re-fetch
   * the list so rows appear / flip to read in place.
   * @param {Event} e
   */
  #applyEventUpdate(e) {
    const ce = /** @type {CustomEvent} */ (e);
    const detail = ce.detail || {};
    if (typeof detail.unread_count === 'number') {
      this._count = detail.unread_count;
    }
    if (this._open) this.#refreshList();
  }

  async #refreshCount() {
    try {
      const data = await DefaultService.notificationsUnreadCountApiNotificationsUnreadCountGet();
      this._count = data.count || 0;
    } catch (_e) {
      // Poll quietly — network blips shouldn't break UI
    }
  }

  async #refreshList() {
    this._loading = true;
    this._error = '';
    try {
      const data = await DefaultService.listNotificationsApiNotificationsGet(LIST_LIMIT);
      this._records = data.records || [];
    } catch (e) {
      this._error = e instanceof ApiError ? `HTTP ${e.status}` :
        (e instanceof Error ? e.message : '') || 'Failed to load';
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
    // the document-level listener we're about to register. Re-check _open
    // on the other side of the frame boundary — a rapid re-close can
    // flip it back to false, and we shouldn't register an orphan listener.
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
   * overflow:hidden and floats above the page. Panel opens to the right of
   * the bell, bottom-aligned so it rises upward from the footer. On
   * phone-width viewports there is no anchored popup at all (#2645): the
   * inline anchor styles are cleared and the stylesheet lays the panel
   * out as a full-screen sheet under @media (max-width: 639px).
   */
  #positionPanel() {
    if (this._isMobileViewport) {
      this._panelStyle = '';
      return;
    }
    const bell = this.querySelector('.notification-bell');
    if (!bell) return;
    const rect = bell.getBoundingClientRect();
    const panelWidth = Math.min(360, window.innerWidth - 16);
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

  /** @param {NotificationRecord} rec */
  async #onRowClick(rec) {
    // Mark read locally + on server. Replace the record in the array so
    // Lit sees the reference change — don't mutate rec in place.
    if (!rec.read) {
      this._records = this._records.map(r =>
        r.id === rec.id ? { ...r, read: true } : r
      );
      this._count = Math.max(0, this._count - 1);
      try {
        await DefaultService.notificationsMarkReadApiNotificationsIdReadPost(rec.id, true);
      } catch (_e) {
        // If the mark-read call fails the server truth will refresh on next poll.
      }
    }
    this.#navigate(rec);
  }

  /** @param {NotificationRecord} rec */
  #navigate(rec) {
    // Link is optional — fall back to conv_id when set. Producers that
    // correlate to a conversation (background, schedule, reflection) are
    // navigable even without an explicit link.
    let link = rec.link || '';
    if (!link && rec.conv_id) link = `conv://${rec.conv_id}`;
    if (!link) {
      this.#closePanel();
      return;
    }
    if (link.startsWith('conv://')) {
      const convId = link.slice('conv://'.length);
      this.dispatchEvent(new CustomEvent('navigate-conversation', {
        detail: { convId },
        bubbles: true,
        composed: true,
      }));
      this.#closePanel();
      return;
    }
    if (link.startsWith('vault://')) {
      const page = link.slice('vault://'.length);
      this.dispatchEvent(new CustomEvent('navigate-vault', {
        detail: { page },
        bubbles: true,
        composed: true,
      }));
      this.#closePanel();
      return;
    }
    if (link.startsWith('http://') || link.startsWith('https://')) {
      window.open(link, '_blank', 'noopener');
      return;
    }
    // Unknown scheme (mm://, etc.) — no-op, stay open
  }

  async #markAllRead() {
    try {
      await DefaultService.notificationsMarkAllReadApiNotificationsReadAllPost(true);
      this._records = this._records.map(r => ({ ...r, read: true }));
      this._count = 0;
    } catch (_e) {
      // Ignore; next poll will re-sync.
    }
  }

  #renderBadge() {
    if (!this._count) return nothing;
    const label = this._count > 99 ? '99+' : String(this._count);
    return html`<span class="notification-badge">${label}</span>`;
  }

  /** @param {NotificationRecord} rec */
  #renderRow(rec) {
    const rel = formatRelativeTime(rec.timestamp);
    return html`
      <button
        class="notification-row ${rec.read ? 'read' : 'unread'}"
        @click=${() => this.#onRowClick(rec)}
        type="button"
      >
        <span class="notification-dot" aria-hidden="true">${rec.read ? '' : '●'}</span>
        <span class="notification-content">
          <span class="notification-title">${rec.title}</span>
          ${rec.body ? html`<span class="notification-body">${rec.body}</span>` : nothing}
          <span class="notification-meta">
            <span class="notification-category">${rec.category}</span>
            <span class="notification-time">${rel}</span>
          </span>
        </span>
      </button>
    `;
  }

  #renderPanel() {
    if (!this._open) return nothing;
    let body;
    if (this._loading && !this._records.length) {
      body = html`<div class="notification-empty">Loading…</div>`;
    } else if (this._error) {
      body = html`<div class="notification-empty">Error: ${this._error}</div>`;
    } else if (!this._records.length) {
      body = html`<div class="notification-empty">No notifications yet.</div>`;
    } else {
      body = html`
        <div class="notification-list">
          ${this._records.map(r => this.#renderRow(r))}
        </div>
      `;
    }
    return html`
      <div class="notification-panel" role="dialog" aria-label="Notifications"
           style=${this._panelStyle}>
        <div class="notification-panel-header">
          <span class="notification-panel-title">Notifications</span>
          <button
            class="notification-mark-all"
            type="button"
            ?disabled=${this._count === 0}
            @click=${() => this.#markAllRead()}
          >Mark all read</button>
          ${this._isMobileViewport ? html`
            <button
              class="notification-close dc-overlay-close-x"
              type="button"
              aria-label="Close notifications"
              @click=${() => this.#closePanel()}
            >&times;</button>
          ` : nothing}
        </div>
        ${body}
      </div>
    `;
  }

  render() {
    const hasUnread = this._count > 0;
    // Note: the panel itself is rendered into a body-level mount in
    // updated(); only the bell lives in the component's normal render tree.
    return html`
      <button
        class="notification-bell ${hasUnread ? 'has-unread' : ''}"
        type="button"
        aria-label=${hasUnread ? `Notifications (${this._count} unread)` : 'Notifications'}
        aria-expanded=${this._open}
        @click=${() => this.#togglePanel()}
      >
        <span class="notification-bell-icon" aria-hidden="true">🔔</span>
        ${this.#renderBadge()}
      </button>
    `;
  }
}

customElements.define('notification-inbox', NotificationInbox);

import { LitElement, html, nothing, render } from 'lit';
import { formatDuration, formatTime } from '../lib/utils.js';
import { STATUS_LABELS } from '../lib/constants.js';

/**
 * The subagent detail panel (#2033), a cousin to `<context-inspector>`.
 *
 * `chat-controls` hosts a compact subagent indicator beside the context meter;
 * clicking it dispatches `toggle-subagent-panel`, which this panel's owner
 * (`conversation-controls`, in the sidebar) toggles. The light indicator
 * carries the counts; this panel carries the table: one row per delegated
 * child with status, spawn time, duration, and a one-line activity summary.
 * Clicking a row asks the owner to switch the conversation view to that
 * subagent by dispatching `open-subagent`.
 *
 * The panel portals to a body-level `.subagent-panel-mount` div — the
 * [portal pattern](../docs/interfaces/web-ui-mobile.md#no-position-fixed-inside-transformed-ancestors)
 * the context inspector and notification inbox use — so the transformed
 * mobile sidebar cannot clip it.
 *
 * Data comes from `GET /api/sessions`, which already carries each child's
 * title, status, and timestamps; there is no second endpoint and no generated
 * prose. The title is the activity summary (issue #2033's cheapest honest
 * label), so a row goes stale at the same rate the listing does.
 *
 * The table pins the session's root conversation as its top row (#2292):
 * while a subagent is open, that row is the return path — clicking it
 * dispatches `open-subagent` for the parent, which the owner turns into a
 * conversation switch and a panel close — and while the parent itself is
 * open, the row is highlighted as the current conversation without
 * navigating.
 *
 * When the control-strip indicator is in view, the panel anchors near it
 * (#2281): the indicator's viewport rect is published as `--sp-*` CSS
 * variables, the same popover-style proximity anchoring the files-modified
 * panel (#2202) and `<picker-popup>` use. Without a visible indicator the
 * panel keeps its default bottom-right placement.
 */
export class SubagentPanel extends LitElement {
  static properties = {
    convId: { type: String },
    open: { type: Boolean, reflect: true },
    /** Session conversation items with `kind: "subagent"` and live statuses. */
    subagents: { type: Array },
    /**
     * The session's root conversation for the pinned top row (#2292), or
     * null when there is nothing to return to or highlight. Null while the
     * panel describes a standalone conversation with no children.
     */
    parent: { type: Object },
    // Clock used for the duration column; ticking it re-renders running rows.
    _now: { type: Number, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this.convId = '';
    this.open = false;
    /** @type {import('../lib/api-client/index.js').SessionConversationItem[]} */
    this.subagents = [];
    /** @type {import('../lib/api-client/index.js').SessionConversationItem | null} */
    this.parent = null;
    this._now = Date.now();
    /** @type {HTMLElement|null} */
    this._panelMount = null;
    /** @type {ReturnType<typeof setInterval>|null} */
    this._ticker = null;
    /** @type {((e: MouseEvent) => void)|null} */
    this._onDocClick = null;
    /** @type {(() => void)|null} */
    this._onViewportChange = null;
    /** Inline `--sp-*` variables anchoring the panel near the trigger (#2281). */
    this._anchorStyle = '';
  }

  connectedCallback() {
    super.connectedCallback();
    // Body-level mount so the panel escapes any transformed ancestor (the
    // mobile sidebar's translateX, which would otherwise become the
    // containing block for `position: fixed` and clip the panel). Mirrors
    // context-inspector.js / notification-inbox.js.
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'subagent-panel-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.#stopTicker();
    this.#cleanupListeners();
    if (this._panelMount) {
      render(nothing, this._panelMount);
      this._panelMount.remove();
      this._panelMount = null;
    }
  }

  /** @param {Map<string, unknown>} changed */
  updated(changed) {
    if (changed.has('open')) {
      this._now = Date.now();
      if (this.open) {
        // Anchor near the trigger button before the first paint (#2281), then
        // follow it across viewport changes while the panel is open — the
        // same resize/scroll tracking the files-modified panel does (#2202).
        this.#positionPanel();
        this._onViewportChange = () => {
          this.#positionPanel();
          this.requestUpdate();
        };
        window.addEventListener('resize', this._onViewportChange);
        window.addEventListener('scroll', this._onViewportChange, true);
        this.#startTicker();
        // Defer so the click that opened the panel does not immediately close
        // it (same reason as the context inspector).
        requestAnimationFrame(() => {
          if (!this.open) return;
          this._onDocClick = (e) => {
            if (this._panelMount?.contains(/** @type {Node} */ (e.target))) return;
            if (this.contains(/** @type {Node} */ (e.target))) return;
            const trigger = document.querySelector('chat-controls .subagent-indicator');
            if (trigger && trigger.contains(/** @type {Node} */ (e.target))) return;
            this.dispatchEvent(new Event('close'));
          };
          document.addEventListener('click', this._onDocClick, true);
        });
      } else {
        this.#cleanupListeners();
        this.#stopTicker();
        this._anchorStyle = '';
      }
    }
    // The panel lives outside the component's render root, so every update
    // re-renders it into the body-level mount explicitly. Pass the host so
    // lit-html invokes handlers with `this` bound to this element: otherwise
    // they run with the click target (`<tr>`) and events dispatched from them
    // never reach this element's listeners (#2033 review).
    if (this._panelMount) {
      render(this.#panel(), this._panelMount, { host: this });
    }
  }

  #startTicker() {
    if (this._ticker !== null) return;
    this._ticker = setInterval(() => {
      this._now = Date.now();
    }, 1000);
  }

  #stopTicker() {
    if (this._ticker === null) return;
    clearInterval(this._ticker);
    this._ticker = null;
  }

  #cleanupListeners() {
    if (this._onDocClick) {
      document.removeEventListener('click', this._onDocClick, true);
      this._onDocClick = null;
    }
    if (this._onViewportChange) {
      window.removeEventListener('resize', this._onViewportChange);
      window.removeEventListener('scroll', this._onViewportChange, true);
      this._onViewportChange = null;
    }
  }

  /**
   * Popover-style proximity anchoring (#2281), mirroring the files-modified
   * panel (#2202) and `<picker-popup>`: read the control-strip indicator's
   * viewport rect and publish the position as `--sp-*` variables the panel's
   * fixed layout consumes, so the panel opens beside the button that
   * summoned it instead of a detached corner. The control strip hugs the
   * viewport bottom, so the panel flips above the indicator when the space
   * below is too small for a usable table. A hidden trigger — the mobile
   * conversation menu hides the strip, and `display: none` reports an empty
   * rect — keeps the default bottom-right placement.
   */
  #positionPanel() {
    const trigger = document.querySelector('chat-controls .subagent-indicator');
    if (!trigger) {
      this._anchorStyle = '';
      return;
    }
    const rect = trigger.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) {
      this._anchorStyle = '';
      return;
    }
    const viewportWidth = window.innerWidth || 1024;
    const viewportHeight = window.innerHeight || 768;
    const width = Math.min(520, viewportWidth - 16);
    const left = Math.min(Math.max(8, rect.left), Math.max(8, viewportWidth - width - 8));
    const spaceBelow = viewportHeight - rect.bottom - 8;
    const spaceAbove = rect.top - 8;
    if (spaceBelow < 200 && spaceAbove > spaceBelow) {
      const bottom = viewportHeight - rect.top + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceAbove));
      this._anchorStyle = `--sp-left:${left}px;--sp-right:auto;--sp-top:auto;`
        + `--sp-bottom:${bottom}px;--sp-width:${width}px;--sp-max:${maxHeight}px;`;
    } else {
      const top = rect.bottom + 4;
      const maxHeight = Math.max(160, Math.min(460, spaceBelow));
      this._anchorStyle = `--sp-left:${left}px;--sp-right:auto;--sp-top:${top}px;`
        + `--sp-bottom:auto;--sp-width:${width}px;--sp-max:${maxHeight}px;`;
    }
  }

  /**
   * Duration shown for a row. While a subagent is running this is wall time
   * since spawn; once it stops it is the span from spawn to its last archive
   * write, so a finished row does not keep counting.
   * @param {import('../lib/api-client/index.js').SessionConversationItem} sub
   * @returns {string}
   */
  #durationOf(sub) {
    const start = Date.parse(sub.created_at || '');
    if (Number.isNaN(start)) return '';
    const running = sub.status === 'busy' || sub.status === 'waiting';
    const end = running ? this._now : Date.parse(sub.updated_at || '') || this._now;
    return formatDuration(end - start);
  }

  /**
   * @param {string|undefined} status
   * @returns {string}
   */
  #statusLabel(status) {
    return STATUS_LABELS[status || ''] || status || 'Idle';
  }

  /**
   * Spawn time: clock time for a child that started today, with a short date
   * prefix once the span crosses midnight so an old child does not read as if
   * it spawned today (#2033 review).
   * @param {string} ts
   * @returns {string}
   */
  #spawnedAt(ts) {
    const spawned = new Date(ts);
    if (Number.isNaN(spawned.getTime())) return '';
    const now = new Date(this._now);
    const sameYear = spawned.getFullYear() === now.getFullYear();
    const sameDay = sameYear
      && spawned.getMonth() === now.getMonth()
      && spawned.getDate() === now.getDate();
    if (sameDay) return formatTime(ts);
    const date = spawned.toLocaleDateString([], sameYear
      ? { month: 'short', day: 'numeric' }
      : { year: 'numeric', month: 'short', day: 'numeric' });
    return `${date} ${formatTime(ts)}`;
  }

  /** @param {CustomEvent} e */
  #handleRowClick(e) {
    const convId = /** @type {HTMLElement} */ (e.currentTarget).dataset.convId;
    if (!convId) return;
    this.dispatchEvent(new CustomEvent('open-subagent', {
      detail: { convId },
      bubbles: true,
      composed: true,
    }));
  }

  /**
   * The pinned top row: the session's root conversation (#2292). While a
   * subagent is open the row is the return path — clicking dispatches
   * `open-subagent` for the parent, which the owner turns into a
   * conversation switch and a panel close. While the parent itself is open
   * the row is marked current and inert: no duplicate navigation for the
   * conversation already on screen. Status, spawn time, and duration come
   * from the listing when the store has them; cells fall back to an em dash
   * rather than a bogus value when metadata has not loaded.
   * @param {import('../lib/api-client/index.js').SessionConversationItem} parent
   */
  #parentRow(parent) {
    const isCurrent = parent.conv_id === this.convId;
    return html`
      <tr
        class="subagent-parent-row${isCurrent ? ' subagent-parent-current' : ''}"
        data-conv-id=${parent.conv_id}
        aria-current=${isCurrent ? 'true' : nothing}
        @click=${isCurrent ? nothing : this.#handleRowClick}
      >
        <td class="subagent-status${parent.status ? ` status-${parent.status}` : ''}">
          ${parent.status ? this.#statusLabel(parent.status) : '—'}
        </td>
        <td class="subagent-activity">
          <span class="subagent-parent-tag">Parent</span>
          <button
            type="button"
            class="subagent-title"
            tabindex=${isCurrent ? '-1' : nothing}
          >${parent.title || parent.conv_id}</button>
        </td>
        <td class="subagent-spawned">${this.#spawnedAt(parent.created_at || '') || '—'}</td>
        <td class="subagent-duration">${this.#durationOf(parent) || '—'}</td>
      </tr>
    `;
  }

  render() {
    // The panel renders into this._panelMount (document.body) via updated();
    // the host itself stays an empty anchor in its parent template.
    return nothing;
  }

  #panel() {
    if (!this.open) return nothing;
    const rows = Array.isArray(this.subagents) ? this.subagents : [];
    const parent = this.parent && typeof this.parent === 'object'
      ? /** @type {import('../lib/api-client/index.js').SessionConversationItem} */ (this.parent)
      : null;

    return html`
      <div class="subagent-panel" role="dialog" aria-modal="true" aria-label="Subagents"
           style=${this._anchorStyle}
           @click=${(e) => e.stopPropagation()}>
        <div class="subagent-panel-header dc-overlay-header">
          <h3>Subagents</h3>
          <button
            type="button"
            class="subagent-panel-close dc-overlay-close-x"
            title="Close subagents"
            aria-label="Close subagents"
            @click=${() => this.dispatchEvent(new Event('close'))}
          >&times;</button>
        </div>
        ${rows.length === 0 && !parent ? html`
          <p class="subagent-empty">No subagents</p>
        ` : html`
          <table class="subagent-table">
            <thead>
              <tr>
                <th scope="col">Status</th>
                <th scope="col">Subagent</th>
                <th scope="col">Spawned</th>
                <th scope="col">Duration</th>
              </tr>
            </thead>
            <tbody>
              ${parent ? this.#parentRow(parent) : nothing}
              ${rows.map((sub) => html`
                <tr class="subagent-row" data-conv-id=${sub.conv_id} @click=${this.#handleRowClick}>
                  <td class="subagent-status status-${sub.status || 'idle'}">
                    ${this.#statusLabel(sub.status)}
                  </td>
                  <td class="subagent-activity">
                    <button type="button" class="subagent-title">${sub.title || sub.conv_id}</button>
                  </td>
                  <td class="subagent-spawned">${this.#spawnedAt(sub.created_at || '')}</td>
                  <td class="subagent-duration">${this.#durationOf(sub)}</td>
                </tr>
              `)}
            </tbody>
          </table>
        `}
      </div>
    `;
  }
}

customElements.define('subagent-panel', SubagentPanel);

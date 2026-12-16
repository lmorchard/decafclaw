import { LitElement, html, nothing } from 'lit';
import { formatDuration } from '../lib/utils.js';
import { STATUS_LABELS } from '../lib/constants.js';

/**
 * The collapsible inline subagent tree (#2574), a transcript-resident
 * cousin of the `<subagent-panel>` detail table (#2033).
 *
 * `chat-view` renders it under the parent turn whenever the session has
 * delegated children: one row per child carrying status, the conversation
 * title as the activity summary, elapsed time, and the latest tool name
 * (`last_tool`, derived server-side from the child's archived tool calls).
 * Clicking a row dispatches `open-subagent` — the same event the panel's
 * rows dispatch — so the owner turns it into a conversation switch.
 *
 * There is no generated prose and no play-by-play transcript here by
 * design (#2574): the title is the cheapest honest activity label, the same
 * one the panel uses. The separate detail panel remains the place for the
 * full table and the parent return path.
 */
export class SubagentTree extends LitElement {
  static properties = {
    /** Session conversation items with `kind: "subagent"` and live statuses. */
    subagents: { type: Array },
    /** Disclosure state; the header toggle flips it. Expanded by default. */
    expanded: { type: Boolean },
    // Clock used for the duration column; ticking it re-renders running rows.
    _now: { type: Number, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    /** @type {import('../lib/api-client/index.js').SessionConversationItem[]} */
    this.subagents = [];
    this.expanded = true;
    this._now = Date.now();
    /** @type {ReturnType<typeof setInterval>|null} */
    this._ticker = null;
  }

  updated() {
    // The ticker only matters while the tree is expanded and showing rows;
    // collapsed or childless, stop it so an idle transcript costs nothing.
    const rows = Array.isArray(this.subagents) ? this.subagents : [];
    if (this.expanded && rows.length > 0) {
      this.#startTicker();
    } else {
      this.#stopTicker();
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.#stopTicker();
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

  /**
   * Duration shown for a row, mirroring the panel's rule (#2033): wall time
   * since spawn while the child is running, and the spawn→last-activity span
   * once it stops, so a finished row does not keep counting.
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
   * @param {import('../lib/api-client/index.js').SessionConversationItem} sub
   */
  #row(sub) {
    return html`
      <button
        type="button"
        class="subagent-tree-row"
        data-conv-id=${sub.conv_id}
        title=${sub.last_tool ? `Latest tool: ${sub.last_tool}` : nothing}
        @click=${this.#handleRowClick}
      >
        <span class="subagent-status${sub.status ? ` status-${sub.status}` : ''}">
          ${this.#statusLabel(sub.status)}
        </span>
        <span class="subagent-tree-title">${sub.title || sub.conv_id}</span>
        <span class="subagent-tree-duration">${this.#durationOf(sub) || '—'}</span>
        <span class="subagent-tree-tool">${sub.last_tool || ''}</span>
      </button>
    `;
  }

  render() {
    const rows = Array.isArray(this.subagents) ? this.subagents : [];
    if (rows.length === 0) return nothing;
    return html`
      <div class="subagent-tree">
        <button
          type="button"
          class="subagent-tree-toggle"
          aria-expanded=${this.expanded ? 'true' : 'false'}
          title=${this.expanded ? 'Collapse subagents' : 'Expand subagents'}
          @click=${() => { this.expanded = !this.expanded; }}
        >
          <span class="subagent-tree-caret" aria-hidden="true">${this.expanded ? '▾' : '▸'}</span>
          <span>Subagents (${rows.length})</span>
        </button>
        ${this.expanded ? rows.map((sub) => this.#row(sub)) : nothing}
      </div>
    `;
  }
}

customElements.define('subagent-tree', SubagentTree);
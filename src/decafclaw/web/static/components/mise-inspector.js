import { LitElement, html, nothing, render } from 'lit';
import { ApiError, DefaultService, buildNativeWorkspaceUrl } from '../lib/api-client/index.js';
import { isModifiedClick } from '../lib/conversation-links.js';
import { formatRelativeTime } from '../lib/utils.js';

/** @typedef {import('../lib/api-client/index.js').MiseSnapshotResponse} MiseSnapshot */
/** @typedef {import('../lib/api-client/index.js').MiseSectionResponse} MiseSection */

const STATUS_LABELS = {
  ok: 'OK',
  ripe: 'RIPE',
  idle: 'IDLE',
  waiting: 'WAITING',
  fault: 'FAULT',
};

// Human context for the board (#2449): readable titles for known sections
// and tooltips explaining what each status means. Unknown (skill-contributed)
// sections keep their raw name and status as the tooltip.
const SECTION_TITLES = {
  newsletter: 'Newsletter',
  schedules: 'Schedules',
  resources: 'Host & Jobs',
  temporal: 'Time & Wakes',
  vault_cadence: 'Vault Cadence',
  scavenger: 'Scavenger Fleet',
  events: 'Event Buffer',
};

const STATUS_TOOLTIPS = {
  ok: 'OK — nothing needs attention',
  ripe: 'RIPE — work is ready or overdue',
  idle: 'IDLE — quiet, nothing recent',
  waiting: 'WAITING — blocked or fully committed',
  fault: 'FAULT — something failed and needs attention',
};

/** Detail rows per section are bounded so the panel never becomes a log dump. */
const DETAIL_ROW_LIMIT = 4;

/** One human-readable line of section detail, optionally targeting a conversation. */
/** @typedef {{ text: string, convId?: string, tone?: 'fault' }} DetailRow */

/** Truncate long probe text to one short line. @param {string} text @param {number} max */
function truncateLine(text, max) {
  const value = String(text).trim();
  return value.length > max ? `${value.slice(0, max - 1)}…` : value;
}

/**
 * Format an ISO timestamp as a short wake time: `HH:MM` when it falls on the
 * viewer's local today, `Mon D HH:MM` otherwise. Unparseable values pass
 * through untouched so the row still says something.
 * @param {string} iso
 * @returns {string}
 */
function formatWakeTime(iso) {
  const date = new Date(iso);
  if (!iso || Number.isNaN(date.getTime())) return String(iso || '');
  const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (date.toDateString() === new Date().toDateString()) return time;
  const day = date.toLocaleDateString([], { month: 'short', day: 'numeric' });
  return `${day} ${time}`;
}

/**
 * Derive compact detail rows from a section's *known* `data` fields (#2449):
 * newsletter Tier-1 items and post-newsletter faults, faulted/due schedules,
 * background jobs, upcoming wakes, and scavenger leases. Everything stays one
 * short line per row — no transcripts, no payloads. Unknown sections have no
 * mapping and render no rows; `data` remains the programmatic channel.
 * @param {MiseSection} section
 * @returns {DetailRow[]}
 */
function sectionDetailRows(section) {
  const data = section.data || {};
  /** @type {DetailRow[]} */
  const rows = [];
  const convRow = (text, convId, tone) => {
    rows.push(convId ? { text, convId, tone } : { text, tone });
  };

  switch (section.name) {
    case 'newsletter': {
      for (const fault of data.post_newsletter_faults || []) {
        const name = fault.skill_name || 'scheduled run';
        convRow(`fault: ${truncateLine(name, 60)}`, fault.conv_id, 'fault');
      }
      for (const entry of data.tier1_items || []) {
        const item = typeof entry === 'string' ? entry : entry?.item;
        if (item) convRow(truncateLine(item, 120));
      }
      break;
    }
    case 'schedules': {
      for (const fault of data.recent_faults || []) {
        const name = fault.schedule || 'scheduled run';
        const error = (fault.errors || []).find((e) => typeof e === 'string' && e.trim());
        const reason = error ? ` — ${truncateLine(error, 80)}` : (fault.degraded ? ' — degraded run' : '');
        convRow(`${truncateLine(name, 60)}${reason}`, fault.conv_id, 'fault');
      }
      const due = (data.due || []).filter(Boolean);
      if (due.length) {
        convRow(`due now: ${due.slice(0, DETAIL_ROW_LIMIT).map((n) => truncateLine(n, 40)).join(', ')}`);
      }
      break;
    }
    case 'resources': {
      for (const job of data.background_jobs || []) {
        const label = truncateLine(job.command || job.job_id || 'background job', 80);
        const tone = job.status === 'error' ? 'fault' : undefined;
        convRow(`${label} (${job.status || 'running'})`, job.conv_id, tone);
      }
      break;
    }
    case 'temporal': {
      for (const wake of data.upcoming_wakes || []) {
        const title = truncateLine(wake.title || 'untitled wake', 80);
        const when = formatWakeTime(wake.fire_at);
        convRow(when ? `${title} · ${when}` : title, wake.conv_id);
      }
      break;
    }
    case 'scavenger': {
      const hosts = data.leased_hosts || [];
      const envs = data.active_env_ids || [];
      hosts.forEach((host, i) => {
        const env = envs[i];
        convRow(env ? `${truncateLine(host, 40)} · env ${truncateLine(env, 40)}` : truncateLine(host, 60));
      });
      break;
    }
    default:
      break;
  }
  return rows;
}

/** Decode a percent-encoded vault page, tolerating literal percent signs. */
function decodePointerPage(page) {
  try {
    return decodeURIComponent(page);
  } catch {
    return page;
  }
}

/**
 * Build the structured payload a "Talk to Moka" dispatch hands the agent
 * (#2515): the section's raw material — name, status, attention count,
 * summary, error, every detail row with its conv pointer, and the section
 * pointers — not a question. The agent opens with the facts in hand instead
 * of re-deriving them from archive scrapes, and rows beyond the panel's
 * visible cap travel too (no hidden-fault blindness).
 * @param {MiseSection} section
 * @returns {string}
 */
function sectionPayloadText(section) {
  const rows = sectionDetailRows(section);
  const lines = [
    `mise-check: ${section.name}`,
    `status: ${section.status}${section.attention_count ? ` (attention ${section.attention_count})` : ''}`,
  ];
  if (section.summary) lines.push(`summary: ${section.summary}`);
  if (section.error) lines.push(`error: ${section.error}`);
  if (rows.length) {
    lines.push('rows:');
    for (const row of rows) {
      lines.push(row.convId ? `  - ${row.text}\n    pointer: conv://${row.convId}` : `  - ${row.text}`);
    }
  }
  if (section.pointers?.length) lines.push(`pointers: ${section.pointers.join(', ')}`);
  return lines.join('\n');
}

/**
 * Row-level counterpart of {@link sectionPayloadText}: just that fault's
 * row + pointer (#2515).
 * @param {MiseSection} section
 * @param {DetailRow} row
 * @returns {string}
 */
function rowPayloadText(section, row) {
  const lines = [`mise-check: ${section.name}`, `row: ${row.text}`];
  if (row.convId) lines.push(`pointer: conv://${row.convId}`);
  return lines.join('\n');
}

/**
 * Compact label for a vault page pointer: the last path segment, so
 * `agent/journal/2026/2026-12-12` renders as `2026-12-12` (#2448).
 * @param {string} page
 * @returns {string}
 */
function shortPageLabel(page) {
  const segments = page.split('/').filter(Boolean);
  return segments.length ? segments[segments.length - 1] : page;
}

/**
 * Compact label for a conversation pointer: scheduled-run ids like
 * `schedule-kindle-20261211-050001` render as `schedule-kindle (05:00)`;
 * anything else keeps the raw id (#2448).
 * @param {string} convId
 * @returns {string}
 */
function convPointerLabel(convId) {
  const match = convId.match(/^schedule-(.+)-\d{8}-(\d{2})(\d{2})\d{2}$/);
  return match ? `schedule-${match[1]} (${match[2]}:${match[3]})` : convId;
}

/**
 * True for pointers that name a workspace file by relative path: they carry
 * a slash, are not absolute (`/...`, `~/...`), and carry no URI scheme
 * (`http:`, `mailto:`, `mm://`, ...). Anything else falls back to a plain
 * span — the file viewer resolves the path and reports if it is missing.
 * @param {string} pointer
 * @returns {boolean}
 */
function isWorkspaceRelativePath(pointer) {
  if (!pointer.includes('/')) return false;
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(pointer)) return false;
  if (pointer.startsWith('/') || pointer.startsWith('~')) return false;
  return true;
}

export class MiseInspector extends LitElement {
  static properties = {
    _open: { type: Boolean, state: true },
    _snapshot: { type: Object, state: true },
    _loading: { type: Boolean, state: true },
    _refreshing: { type: Boolean, state: true },
    _error: { type: String, state: true },
    _panelStyle: { type: String, state: true },
    _detailOverrides: { type: Object, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    this._open = false;
    this._snapshot = null;
    this._loading = false;
    this._refreshing = false;
    this._error = '';
    this._panelStyle = '';
    // User toggles for section detail rows, keyed by section name (#2449).
    // Replaced with a fresh object on every toggle so Lit re-renders.
    this._detailOverrides = {};
    // Re-seed the badge after a WebSocket (re)connect, mirroring
    // notification-inbox.js.
    this._onWsConnected = () => this.#fetchSnapshot(false);
  }

  connectedCallback() {
    super.connectedCallback();
    // Seed the badge once on mount; the persisted-snapshot read is cheap
    // (the collector persists what it collects). See docs/behavior/
    // schedules.md and the #2161 collector.
    this.#fetchSnapshot(false);
    window.addEventListener('ws-connected', this._onWsConnected);
    // Mount point for the panel at document.body so it escapes any
    // transformed ancestor (e.g. the mobile sidebar's translateX, which
    // would otherwise become the containing block for `position: fixed`
    // and clip the panel). Mirrors notification-inbox.js (#386).
    if (!this._panelMount) {
      this._panelMount = document.createElement('div');
      this._panelMount.className = 'mise-panel-mount';
      document.body.appendChild(this._panelMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    window.removeEventListener('ws-connected', this._onWsConnected);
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
   * @param {boolean} refresh true sends ?refresh=1 for a live collection.
   */
  async #fetchSnapshot(refresh) {
    if (refresh) {
      this._refreshing = true;
    } else if (!this._snapshot) {
      this._loading = true;
    }
    this._error = '';
    try {
      const data = await DefaultService.getMiseSnapshotApiMiseGet(refresh ? '1' : undefined);
      this._snapshot = data;
    } catch (e) {
      this._error = e instanceof ApiError ? `HTTP ${e.status}` :
        (e instanceof Error ? e.message : '') || 'Failed to load';
    } finally {
      this._loading = false;
      this._refreshing = false;
    }
  }

  #togglePanel() {
    if (this._open) {
      this.#closePanel();
    } else {
      this.#openPanel();
    }
  }

  /**
   * "Talk to Moka" dispatch (#2515): hand a structured payload to the agent
   * in the user's Home/Lobby conversation. The event bubbles composed to
   * document, where app.js routes it through the store (switch + send); the
   * sidebar also hears it on the element to close the mobile drawer. The
   * panel is a shortcut, so it closes after the handoff — like the pointer
   * links.
   * @param {string} text Structured payload built by sectionPayloadText /
   *   rowPayloadText.
   */
  #talk(text) {
    this.dispatchEvent(new CustomEvent('talk-to-moka', {
      detail: { text },
      bubbles: true,
      composed: true,
    }));
    this.#closePanel();
  }

  #openPanel() {
    if (this._open) return;
    this._open = true;
    this.#positionPanel();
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
   * overflow:hidden and floats above the page. Opens to the right of the
   * button, bottom-aligned so it rises upward from the footer.
   */
  #positionPanel() {
    const trigger = this.querySelector('.mise-btn');
    if (!trigger) return;
    const rect = trigger.getBoundingClientRect();
    const panelWidth = Math.min(420, window.innerWidth - 16);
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

  #renderBadge() {
    const count = this._snapshot?.attention_count || 0;
    if (!count) return nothing;
    const label = count > 99 ? '99+' : String(count);
    return html`<span class="mise-badge">${label}</span>`;
  }

  /** @param {string} pointer */
  #renderPointer(pointer) {
    if (/^https?:\/\//i.test(pointer)) {
      return html`<a class="mise-pointer" href=${pointer} target="_blank" rel="noopener">${pointer}</a>`;
    }
    const wiki = pointer.match(/^\[\[([^\[\]]+)\]\]$/);
    if (wiki) {
      return this.#renderPointerLink(wiki[1], 'wiki', shortPageLabel(wiki[1]));
    }
    if (pointer.startsWith('vault://')) {
      const page = decodePointerPage(pointer.slice('vault://'.length));
      if (page) return this.#renderPointerLink(page, 'wiki', shortPageLabel(page));
    }
    if (pointer.startsWith('conv://')) {
      const convId = pointer.slice('conv://'.length);
      if (convId) return this.#renderPointerLink(convId, 'conv', convPointerLabel(convId));
    }
    if (pointer.startsWith('workspace://')) {
      const path = pointer.slice('workspace://'.length);
      if (path) return this.#renderPointerLink(path, 'file');
    }
    if (isWorkspaceRelativePath(pointer)) {
      return this.#renderPointerLink(pointer, 'file');
    }
    return html`<span class="mise-pointer mise-pointer-plain" title=${pointer}>${pointer}</span>`;
  }

  /**
   * Render a pointer that resolves to a vault page, workspace file, or
   * conversation: an anchor whose plain click dispatches `wiki-open`,
   * `file-open`, or `navigate-conversation` — the events app.js routes to
   * the in-session wiki viewer and file viewer and conversation-sidebar
   * wires to conversation selection, mirroring notification-inbox.js.
   * Modified clicks fall through to the href (new tab), like conversation
   * links. The panel is only a shortcut, so close it after the handoff.
   * @param {string} target Page path, workspace path, or conversation id.
   * @param {'wiki'|'file'|'conv'} kind
   * @param {string} [label] Compact display text; defaults to the target.
   */
  #renderPointerLink(target, kind, label) {
    const display = label || target;
    const onClick = (e) => {
      if (isModifiedClick(e)) return;
      e.preventDefault();
      if (kind === 'conv') {
        this.dispatchEvent(new CustomEvent('navigate-conversation', {
          detail: { convId: target },
          bubbles: true,
          composed: true,
        }));
      } else {
        this.dispatchEvent(new CustomEvent(kind === 'wiki' ? 'wiki-open' : 'file-open', {
          detail: kind === 'wiki' ? { page: target } : { path: target },
          bubbles: true,
          composed: true,
        }));
      }
      this.#closePanel();
    };
    const href = kind === 'wiki'
      ? '/vault/' + target.split('/').map(encodeURIComponent).join('/')
      : kind === 'conv'
        ? `?conv=${encodeURIComponent(target)}`
        : buildNativeWorkspaceUrl(target, 'raw');
    return html`
      <a class="mise-pointer" href=${href} title=${target} @click=${onClick}>${display}</a>
    `;
  }

  /**
   * Whether a section's detail rows are visible. `ripe`/`fault` sections are
   * open by default — that is the point of the board — while `ok`/`waiting`/
   * `idle` details stay collapsed behind a toggle until asked for. User
   * toggles override the default in either direction.
   * @param {MiseSection} section
   * @returns {boolean}
   */
  #detailsOpen(section) {
    const override = this._detailOverrides?.[section.name];
    if (typeof override === 'boolean') return override;
    return section.status === 'ripe' || section.status === 'fault';
  }

  /** @param {string} name */
  #toggleDetails(name) {
    const section = this._snapshot?.sections?.find((s) => s.name === name);
    const current = section ? this.#detailsOpen(section) : false;
    this._detailOverrides = { ...this._detailOverrides, [name]: !current };
  }

  /**
   * A detail row that names a conversation renders as a link: plain clicks
   * dispatch `navigate-conversation` (the sidebar selects that conversation,
   * mirroring notification-inbox.js) and close the panel; modified clicks
   * fall through to the `?conv=` deep-link href. Fault rows additionally
   * carry a row-level "Talk to Moka" button (#2515) that dispatches just
   * that row's payload.
   * @param {MiseSection} section
   * @param {DetailRow} row
   */
  #renderDetailRow(section, row) {
    const cls = `mise-detail-row${row.tone === 'fault' ? ' mise-detail-fault' : ''}`;
    const onConvClick = (e) => {
      if (isModifiedClick(e)) return;
      e.preventDefault();
      this.dispatchEvent(new CustomEvent('navigate-conversation', {
        detail: { convId: row.convId },
        bubbles: true,
        composed: true,
      }));
      this.#closePanel();
    };
    if (row.tone === 'fault') {
      // Flex layout keeps the dispatch button visible while the row text
      // ellipsizes (see .mise-detail-actionable in mise-inspector.css).
      return html`
        <div class="${cls} mise-detail-actionable">
          ${row.convId
            ? html`<a class="mise-detail-link" href=${`?conv=${encodeURIComponent(row.convId)}`}
                 title="Open conversation" @click=${onConvClick}>${row.text}</a>`
            : html`<span>${row.text}</span>`}
          <button class="mise-talk-btn" type="button"
                  title="Talk to Moka about this fault"
                  aria-label="Talk to Moka about this fault"
                  @click=${() => this.#talk(rowPayloadText(section, row))}>Talk to Moka</button>
        </div>
      `;
    }
    if (!row.convId) return html`<div class=${cls}>${row.text}</div>`;
    return html`
      <div class=${cls}>
        <a class="mise-detail-link" href=${`?conv=${encodeURIComponent(row.convId)}`}
           title="Open conversation" @click=${onConvClick}>${row.text}</a>
      </div>
    `;
  }

  /**
   * @param {MiseSection} section
   * @param {DetailRow[]} rows
   */
  #renderDetails(section, rows) {
    const open = this.#detailsOpen(section);
    const shown = rows.slice(0, DETAIL_ROW_LIMIT);
    if (!open) {
      return html`
        <button class="mise-details-toggle" type="button"
                @click=${() => this.#toggleDetails(section.name)}>
          Show details (${rows.length})
        </button>
      `;
    }
    return html`
      <div class="mise-details">
        ${shown.map((row) => this.#renderDetailRow(section, row))}
        ${rows.length > shown.length
          ? html`<div class="mise-details-more">+${rows.length - shown.length} more</div>`
          : nothing}
        <button class="mise-details-toggle" type="button"
                @click=${() => this.#toggleDetails(section.name)}>
          Hide details
        </button>
      </div>
    `;
  }

  /** @param {MiseSection} section */
  #renderSection(section) {
    const label = STATUS_LABELS[section.status] || String(section.status || '').toUpperCase();
    const title = SECTION_TITLES[section.name] || section.name;
    const rows = sectionDetailRows(section);
    return html`
      <div class="mise-section mise-status-${section.status}">
        <div class="mise-section-header">
          <span class="mise-status-chip" title=${STATUS_TOOLTIPS[section.status] || section.status}>${label}</span>
          <span class="mise-section-name" title=${section.name}>${title}</span>
          ${section.attention_count ? html`<span class="mise-attention" title="items needing attention">${section.attention_count} ⚠</span>` : nothing}
          <button
            class="mise-talk-btn"
            type="button"
            title="Talk to Moka about this section"
            aria-label="Talk to Moka about this section"
            @click=${() => this.#talk(sectionPayloadText(section))}
          >Talk to Moka</button>
        </div>
        ${section.summary ? html`<div class="mise-section-summary">${section.summary}</div>` : nothing}
        ${section.error ? html`<div class="mise-section-error">${section.error}</div>` : nothing}
        ${rows.length ? this.#renderDetails(section, rows) : nothing}
        ${section.pointers?.length
          ? html`<div class="mise-pointers">${section.pointers.map(p => this.#renderPointer(p))}</div>`
          : nothing}
      </div>
    `;
  }

  #renderPanel() {
    if (!this._open) return nothing;
    let body;
    if (this._loading && !this._snapshot) {
      body = html`<div class="mise-empty">Collecting state…</div>`;
    } else if (this._error && !this._snapshot) {
      body = html`<div class="mise-empty">Error: ${this._error}</div>`;
    } else if (!this._snapshot?.sections?.length) {
      body = html`<div class="mise-empty">No sections collected yet.</div>`;
    } else {
      body = html`
        <div class="mise-sections">
          ${this._snapshot.sections.map(s => this.#renderSection(s))}
        </div>
      `;
    }
    return html`
      <div class="mise-panel" role="dialog" aria-label="Mise en Place"
           style=${this._panelStyle}>
        <div class="mise-panel-header">
          <span>
            Mise en Place
            ${this._snapshot?.generated_at
              ? html`<span class="mise-collected" title=${this._snapshot.generated_at}>· ${formatRelativeTime(this._snapshot.generated_at)}</span>`
              : nothing}
          </span>
          <button
            class="mise-refresh"
            type="button"
            ?disabled=${this._refreshing}
            @click=${() => this.#fetchSnapshot(true)}
          >${this._refreshing ? 'Refreshing…' : 'Refresh'}</button>
        </div>
        ${this._error && this._snapshot ? html`<div class="mise-empty mise-error-inline">Refresh failed: ${this._error}</div>` : nothing}
        ${body}
      </div>
    `;
  }

  render() {
    const count = this._snapshot?.attention_count || 0;
    // The panel itself is rendered into a body-level mount in updated();
    // only the button lives in the component's normal render tree.
    return html`
      <button
        class="mise-btn ${count ? 'has-attention' : ''}"
        type="button"
        aria-label=${count ? `Mise en Place (${count} needing attention)` : 'Mise en Place'}
        aria-expanded=${this._open}
        title="Mise en Place — current state board"
        @click=${() => this.#togglePanel()}
      >
        <span class="mise-icon" aria-hidden="true">🧺</span>
        ${this.#renderBadge()}
      </button>
    `;
  }
}

customElements.define('mise-inspector', MiseInspector);

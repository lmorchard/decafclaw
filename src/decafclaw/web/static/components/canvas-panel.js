import { LitElement, html, nothing } from 'lit';
import {
  subscribe, currentSnapshot, dismiss, resummon, getActiveConvId,
  switchToTab, closeTabFromUi, deleteArtifact,
} from '../lib/canvas-state.js';
import {
  subscribe as subscribeRightTabs,
  currentSnapshot as rightSnapshot,
  activateClientTab, clearActive, consumeEditRequest,
} from '../lib/right-tabs.js';
import './widgets/widget-host.js';

/** Last path segment of a page/file path — the tab label.
 * @param {string} path @returns {string} */
function basename(path) {
  const parts = String(path || '').split('/');
  return parts[parts.length - 1] || path;
}

/**
 * Right column — one tabbed surface for canvas artifacts, Vault pages, and
 * workspace files (#2514).
 *
 * Subscribes to canvas-state (server-driven, per-conversation artifact tabs)
 * and right-tabs (client-owned Vault/File tabs, also per conversation —
 * #2743) and merges both lists into one tab strip. Every tab's content stays
 * mounted and is hidden when inactive, so scroll position, editor state, and
 * in-flight fetches survive tab switches and sidebar section changes; a
 * conversation switch swaps in the selected conversation's own tab list
 * (#2743), so its hosts are keyed per conversation.
 *
 * Visibility: the column shows whenever any tab exists and the conversation's
 * dismiss flag is clear. Dismissing (the close button) collapses the column
 * to a ~2rem rail (#2571): the rail shows the active-tab label rotated
 * vertically plus a status dot carrying the unread indicator (moved from the
 * retired chat-controls resummon pill). Clicking the rail, or opening a page
 * or file, expands the column back to its persisted width. On mobile the
 * column is a slide-over; collapsed it translates fully off-screen (#2807)
 * so it can never cover the composer — the Canvas tile on the thumb deck
 * reopens it.
 *
 * On mobile (≤639px), opening the column auto-closes #wiki-main — see
 * canvas.css and canvas-panel._reflectVisibility.
 */
export class CanvasPanel extends LitElement {
  static properties = {
    _snapshot: { state: true },
    _client: { state: true },
    _mobileListOpen: { state: true },
  };

  constructor() {
    super();
    this._snapshot = currentSnapshot();
    this._client = rightSnapshot();
    this._mobileListOpen = false;
    /** @type {(() => void) | null} */
    this._unsubscribe = null;
    /** @type {(() => void) | null} */
    this._unsubscribeRight = null;
    /**
     * One `<dc-widget-host>` per canvas tab, keyed by tab id, kept mounted
     * across tab switches so a widget's live connection (e.g. the terminal's
     * WebSocket) survives switching away and back. Managed imperatively
     * (not via a Lit-rendered array) so the hosts never unmount — a keyed
     * `repeat` (vendored as of #1211) would still drop hosts whose tab the
     * render no longer lists. Non-active hosts are hidden via the `hidden`
     * attribute.
     * @type {Map<string, HTMLElement & {widgetType: string, data: any, mode: string, convId: string|null, tabId: string|null, fallbackText: string}>}
     */
    this._hosts = new Map();
    /**
     * One `<wiki-page>` / `<file-page>` per client tab, keyed by
     * `vault:<convKey>:<page>` / `file:<convKey>:<path>` — the conversation
     * scope is part of the key (#2743) so the same path open in two
     * conversations gets independent hosts, and a conversation switch prunes
     * the previous conversation's hosts. Kept mounted across tab switches
     * the same way as the canvas hosts above.
     * @type {Map<string, HTMLElement & {page?: string, path?: string, kind?: string, readonly?: boolean, reload?: () => void, startEditing?: () => void}>}
     */
    this._clientHosts = new Map();
    /**
     * Last `rev` seen per client host. right-tabs bumps `rev` only when an
     * already-open tab is re-focused; a bump against a mounted host means
     * "refresh it" (re-open semantics), not "remount". Each conversation
     * counts its own rev, and the host keys carry the conversation scope,
     * so the counters never mix.
     * @type {Map<string, number>}
     */
    this._clientRev = new Map();
  }

  createRenderRoot() { return this; }

  connectedCallback() {
    super.connectedCallback();
    this.setAttribute('role', 'region');
    this.setAttribute('aria-label', 'Panel');
    this._unsubscribe = subscribe(snap => {
      this._snapshot = snap;
      this._reflectVisibility();
    });
    this._unsubscribeRight = subscribeRightTabs(snap => {
      this._client = snap;
      this._reflectVisibility();
    });
    this._reflectVisibility();
    // Resize handle lives outside this component in index.html — set ARIA once.
    const resizeHandle = document.getElementById('canvas-resize-handle');
    if (resizeHandle) {
      resizeHandle.setAttribute('role', 'separator');
      resizeHandle.setAttribute('aria-orientation', 'vertical');
      resizeHandle.setAttribute('aria-label', 'Resize panel');
    }
  }

  disconnectedCallback() {
    if (this._unsubscribe) this._unsubscribe();
    if (this._unsubscribeRight) this._unsubscribeRight();
    this._clearHosts();
    this._clearClientHosts();
    super.disconnectedCallback();
  }

  /** True when any tab exists across both stores (canvas, Vault, File). */
  _hasAnyTabs() {
    return this._snapshot.tabs.length > 0
      || this._client.vaultTabs.length > 0
      || this._client.fileTabs.length > 0;
  }

  /**
   * True when content exists but the user collapsed the column (#2571):
   * the column shows its rail instead of the tab surface.
   */
  _isCollapsed() {
    return this._hasAnyTabs() && this._snapshot.dismissed;
  }

  _reflectVisibility() {
    const wrap = document.getElementById('canvas-main');
    const handle = document.getElementById('canvas-resize-handle');
    if (!wrap || !handle) return;
    const hasAny = this._hasAnyTabs();
    const collapsed = this._isCollapsed();
    // Use the canvas-collapsed class (width transition) instead of the global
    // .hidden (display:none) so the panel can animate in. Collapsed means the
    // ~2rem rail, not zero width (#2571).
    wrap.classList.toggle('hidden', !hasAny);
    wrap.classList.toggle('canvas-collapsed', collapsed);
    handle.classList.toggle('hidden', !hasAny || collapsed);
    if (!collapsed && hasAny && window.matchMedia('(max-width: 639px)').matches) {
      document.getElementById('wiki-main')?.classList.add('hidden');
    }
  }

  /** @returns {'canvas' | 'client'} which pane the column shows */
  _pane() {
    return this._client.active ? 'client' : 'canvas';
  }

  /** Unified tab list: canvas tabs first, then Vault tabs, then File tabs.
   * @returns {{key: string, kind: 'canvas'|'vault'|'file', id: string, label: string}[]} */
  _allTabs() {
    /** @type {{key: string, kind: 'canvas'|'vault'|'file', id: string, label: string}[]} */
    const tabs = [];
    for (const t of this._snapshot.tabs) {
      tabs.push({ key: t.id, kind: 'canvas', id: t.id, label: t.label || t.id });
    }
    for (const page of this._client.vaultTabs) {
      tabs.push({ key: `vault:${page}`, kind: 'vault', id: page, label: basename(page) });
    }
    for (const t of this._client.fileTabs) {
      tabs.push({ key: `file:${t.path}`, kind: 'file', id: t.path, label: basename(t.path) });
    }
    return tabs;
  }

  /** Key of the currently active tab across both stores. @returns {string|null} */
  _activeKey() {
    if (this._client.active) return `${this._client.active.kind}:${this._client.active.id}`;
    return this._snapshot.activeTabId;
  }

  /** @param {{key: string, kind: string, id: string}} tab */
  _onTabClick(tab) {
    if (tab.kind === 'canvas') {
      switchToTab(tab.id);
      clearActive(); // hand the column back to the canvas pane
    } else {
      activateClientTab(/** @type {'vault'|'file'} */ (tab.kind), tab.id);
    }
  }

  /** @param {{key: string, kind: string, id: string, label: string}} tab */
  _onTabClose(tab) {
    if (tab.kind === 'canvas') {
      // The confirm (terminal-aware) lives in closeTabFromUi so every close
      // path prompts exactly once.
      closeTabFromUi(tab.id);
      return;
    }
    // Client tabs route through app.js so the URL param and the sidebar
    // highlight clear exactly like the page's own × button does.
    const name = tab.kind === 'vault' ? 'wiki-close' : 'file-close';
    const detail = tab.kind === 'vault' ? { page: tab.id } : { path: tab.id };
    this.dispatchEvent(new CustomEvent(name, { detail, bubbles: true, composed: true }));
  }

  _onCollapse() { dismiss(); }

  /** Rail click (#2571): expand the column back to its persisted width. */
  _onExpand() { resummon(); }

  /**
   * Vertical rail label: the active-tab label across both stores, falling
   * back to the first tab when nothing is active. Works for canvas artifact
   * tabs and client Vault/File tabs alike.
   * @returns {string}
   */
  _activeLabel() {
    const tabs = this._allTabs();
    const key = this._activeKey();
    const active = tabs.find((t) => t.key === key);
    return (active || tabs[0])?.label || '';
  }

  /**
   * The only surface of the collapsed column: a ~2rem rail carrying the
   * active-tab label rotated vertically and a status dot that holds the
   * unread indicator (moved from the retired chat-controls resummon pill,
   * #2571). Clicking it expands the column.
   */
  _renderRail() {
    const unread = this._snapshot.unreadDot;
    return html`
      <button class="canvas-rail" type="button"
              data-unread=${unread ? 'true' : 'false'}
              title="Expand panel"
              aria-label=${unread ? 'Expand panel (unread update)' : 'Expand panel'}
              @click=${this._onExpand}>
        <span class="canvas-rail-dot" aria-hidden="true"></span>
        <span class="canvas-rail-label">${this._activeLabel()}</span>
      </button>
    `;
  }

  /** @param {string} tabId */
  _openTabInWindow(tabId) {
    const convId = getActiveConvId();
    if (!convId) return;
    const url = `/canvas/${encodeURIComponent(convId)}/${encodeURIComponent(tabId)}`;
    window.open(url, '_blank', 'noopener');
  }

  /** Delete the active canvas tab's artifact (content + its views). */
  _deleteArtifact() {
    const convId = getActiveConvId();
    const tab = this._snapshot.activeTab;
    if (!convId || !tab || !tab.artifact_id) return;
    deleteArtifact(convId, tab.artifact_id);
  }

  /** @param {KeyboardEvent} e */
  _onTabKeyDown(e) {
    const tabs = this._allTabs();
    if (tabs.length === 0) return;
    const currentKey = this._activeKey();
    const currentIdx = tabs.findIndex(t => t.key === currentKey);
    let nextIdx = currentIdx;
    if (e.key === 'ArrowLeft') nextIdx = Math.max(0, currentIdx - 1);
    else if (e.key === 'ArrowRight') nextIdx = Math.min(tabs.length - 1, currentIdx + 1);
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = tabs.length - 1;
    else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      const target = /** @type {HTMLElement | null} */ (e.target);
      const key = target?.dataset?.tabKey;
      const tab = tabs.find(t => t.key === key);
      if (tab) this._onTabClose(tab);
      return;
    } else if (e.key === 'Enter' || e.key === ' ') {
      // Activate focused tab. `<div role="tab">` doesn't get this for free.
      e.preventDefault();
      const target = /** @type {HTMLElement | null} */ (e.target);
      const key = target?.dataset?.tabKey;
      const tab = tabs.find(t => t.key === key);
      if (tab) this._onTabClick(tab);
      return;
    } else {
      return;
    }
    e.preventDefault();
    if (nextIdx !== currentIdx && tabs[nextIdx]) {
      this._onTabClick(tabs[nextIdx]);
      // Move focus to the newly active tab.
      requestAnimationFrame(() => {
        const btn = this.querySelector(`[data-tab-key="${CSS.escape(tabs[nextIdx].key)}"]`);
        if (btn instanceof HTMLElement) btn.focus();
      });
    }
  }

  _toggleMobileList() {
    this._mobileListOpen = !this._mobileListOpen;
  }

  _onMobileTabClick(tab) {
    this._onTabClick(tab);
    this._mobileListOpen = false;
  }

  _renderMobileList() {
    if (!this._mobileListOpen) return html``;
    const tabs = this._allTabs();
    const activeKey = this._activeKey();
    return html`
      <div class="canvas-mobile-list" role="tablist" aria-label="Panel tabs">
        ${tabs.map(t => html`
          <div class="canvas-mobile-tab ${t.key === activeKey ? 'active' : ''}"
               role="tab"
               id=${`canvas-mobile-tab-${encodeURIComponent(t.key)}`}
               aria-selected=${t.key === activeKey ? 'true' : 'false'}
               aria-controls="canvas-tabpanel"
               tabindex=${t.key === activeKey ? 0 : -1}
               @click=${() => this._onMobileTabClick(t)}>
            <span class="canvas-mobile-tab-label">${t.label}</span>
            ${t.kind === 'canvas' ? html`
              <button class="canvas-mobile-tab-open" type="button"
                      aria-label="Open tab ${t.label} in new window"
                      @click=${(e) => { e.stopPropagation(); this._openTabInWindow(t.id); }}>↗</button>
            ` : nothing}
            <button class="canvas-mobile-tab-close" type="button"
                    aria-label="Close tab ${t.label}"
                    @click=${(e) => { e.stopPropagation(); this._onTabClose(t); }}>×</button>
          </div>
        `)}
      </div>
    `;
  }

  _renderTabStrip() {
    const tabs = this._allTabs();
    if (tabs.length === 0) return html``;
    const activeKey = this._activeKey();
    return html`
      <div class="canvas-tab-strip" role="tablist" aria-label="Panel tabs">
        ${tabs.map(t => html`
          <div class="canvas-tab ${t.key === activeKey ? 'active' : ''}"
               role="tab"
               id=${`canvas-tab-${encodeURIComponent(t.key)}`}
               tabindex=${t.key === activeKey ? 0 : -1}
               aria-selected=${t.key === activeKey ? 'true' : 'false'}
               aria-controls=${t.kind === 'canvas' ? 'canvas-tabpanel' : 'canvas-client-body'}
               data-tab-key=${t.key}
               @click=${() => this._onTabClick(t)}
               @keydown=${(e) => this._onTabKeyDown(e)}>
            <span class="canvas-tab-label">${t.label}</span>
            ${t.kind === 'canvas' ? html`
              <button class="canvas-tab-open" type="button"
                      title="Open in new window"
                      aria-label="Open tab ${t.label} in new window"
                      @click=${(e) => { e.stopPropagation(); this._openTabInWindow(t.id); }}>↗</button>
            ` : nothing}
            <button class="canvas-tab-close" type="button"
                    title="Close tab"
                    aria-label="Close tab ${t.label}"
                    @click=${(e) => { e.stopPropagation(); this._onTabClose(t); }}>×</button>
          </div>
        `)}
      </div>
    `;
  }

  /**
   * True when an artifact-backed tab has no resolved content — the artifact
   * was deleted. The server drops these from state and closes them via
   * `canvas_update kind=close_tab`, so this only covers a stale client view
   * (an event missed while disconnected). Renders explicitly instead of an
   * empty widget (#2083).
   * @param {any} tab
   */
  _isOrphaned(tab) {
    return Boolean(tab && tab.artifact_id) && (!tab.data || Object.keys(tab.data).length === 0);
  }

  render() {
    const pane = this._pane();
    const active = this._snapshot.activeTab;
    const orphaned = pane === 'canvas' && active && this._isOrphaned(active);
    if (orphaned) this._clearHosts();
    const activeKey = this._activeKey();
    const collapsed = this._isCollapsed();
    return html`
      ${collapsed ? this._renderRail() : nothing}
      <div class="canvas-tab-strip-desktop">
        ${this._renderTabStrip()}
        ${pane === 'canvas' && active && active.artifact_id ? html`
          <button class="canvas-btn canvas-delete-artifact" type="button"
                  title="Delete this document"
                  aria-label="Delete artifact ${active.artifact_id}"
                  @click=${() => this._deleteArtifact()}>🗑</button>
        ` : nothing}
        <button class="canvas-btn canvas-close-panel" type="button"
                title="Close panel" aria-label="Close panel"
                @click=${this._onCollapse}>×</button>
      </div>
      <header class="canvas-header canvas-header-mobile dc-overlay-header">
        <button class="canvas-btn canvas-mobile-disclosure dc-floating-btn" type="button"
                aria-label="Show tab list" aria-expanded=${this._mobileListOpen ? 'true' : 'false'}
                @click=${this._toggleMobileList}>
          Tabs (${this._allTabs().length}) ▼
        </button>
        <span class="canvas-spacer"></span>
        <button class="canvas-close dc-overlay-close-x" type="button"
                title="Close panel" aria-label="Close panel"
                @click=${this._onCollapse}>×</button>
      </header>
      ${this._renderMobileList()}
      <main class="canvas-body" id="canvas-tabpanel"
            role="tabpanel" aria-labelledby=${active ? `canvas-tab-${encodeURIComponent(active.id)}` : nothing}
            ?hidden=${pane !== 'canvas' || Boolean(orphaned)}>
      </main>
      <div class="canvas-client-body" id="canvas-client-body"
           role="tabpanel" aria-labelledby=${!this._client.active ? nothing : `canvas-tab-${encodeURIComponent(this._client.active.kind + ':' + this._client.active.id)}`}
           ?hidden=${pane !== 'client' || Boolean(orphaned)}>
      </div>
      ${orphaned ? html`
        <div class="canvas-orphaned" role="status">
          This tab viewed artifact <code>${active.artifact_id}</code>, which was deleted.
          Close the tab to remove it.
        </div>
      ` : nothing}
    `;
  }

  /**
   * Called after every render. `#canvas-tabpanel` above is a plain static
   * element with no Lit expression inside it, so Lit never touches its
   * children across re-renders — safe to manage those children ourselves.
   */
  updated(changed) {
    super.updated(changed);
    this._syncHosts();
    this._syncClientHosts();
  }

  /**
   * Keep exactly one `<dc-widget-host>` per current canvas tab, reusing
   * existing host elements by tab id (so a widget's live state/connection
   * survives across re-renders and tab switches), removing hosts for tabs
   * that no longer exist, and hiding every host except the active tab's.
   */
  _syncHosts() {
    const container = this.querySelector('#canvas-tabpanel');
    if (!container) {
      this._clearHosts();
      return;
    }
    const tabs = this._snapshot.tabs || [];
    const paneActive = this._pane() === 'canvas';
    const activeId = paneActive ? this._snapshot.activeTabId : null;
    const convId = getActiveConvId();
    const seen = new Set();
    for (const t of tabs) {
      seen.add(t.id);
      // An orphaned tab (artifact deleted) renders a message, never a host
      // with an empty payload; leftover hosts for it are removed below.
      if (this._isOrphaned(t)) continue;
      let hostEl = this._hosts.get(t.id);
      if (!hostEl) {
        hostEl = /** @type {any} */ (document.createElement('dc-widget-host'));
        hostEl.fallbackText = 'Canvas widget unavailable';
        this._hosts.set(t.id, hostEl);
      }
      if (hostEl.parentNode !== container) container.appendChild(hostEl);
      hostEl.widgetType = t.widget_type;
      hostEl.data = t.data;
      hostEl.mode = 'canvas';
      hostEl.convId = convId;
      hostEl.tabId = t.id;
      hostEl.hidden = t.id !== activeId;
    }
    for (const [id, el] of this._hosts) {
      if (!seen.has(id)) {
        el.remove();
        this._hosts.delete(id);
      }
    }
  }

  _clearHosts() {
    for (const el of this._hosts.values()) el.remove();
    this._hosts.clear();
  }

  /**
   * Keep exactly one `<wiki-page>` / `<file-page>` per client tab of the
   * selected conversation, mounted and hidden like the canvas hosts above.
   * Host keys carry the conversation scope (`convKey` from the snapshot), so
   * a conversation switch prunes the previous conversation's hosts and the
   * same path in two conversations gets independent hosts (#2743). A `rev`
   * bump against a mounted host (re-opening an already-open tab) calls its
   * public `reload()` instead of remounting, so editor state and scroll
   * position survive.
   */
  _syncClientHosts() {
    const container = this.querySelector('#canvas-client-body');
    if (!container) return;
    const { vaultTabs, fileTabs, active, rev, editRequest, convKey } = this._client;
    const seen = new Set();
    /** @param {string} key @param {string} tag */
    const hostFor = (key, tag) => {
      let el = this._clientHosts.get(key);
      if (!el) {
        el = /** @type {any} */ (document.createElement(tag));
        this._clientHosts.set(key, el);
        this._clientRev.set(key, rev);
      }
      return el;
    };
    /** @param {string} key @param {any} el */
    const refreshIfNeeded = (key, el) => {
      if (this._clientRev.get(key) !== rev) {
        this._clientRev.set(key, rev);
        if (typeof el.reload === 'function') el.reload();
      }
    };
    for (const page of vaultTabs) {
      const key = `vault:${convKey}:${page}`;
      seen.add(key);
      const el = /** @type {any} */ (hostFor(key, 'wiki-page'));
      refreshIfNeeded(key, el);
      el.page = page;
      if (el.parentNode !== container) container.appendChild(el);
      el.hidden = !(active && active.kind === 'vault' && active.id === page);
    }
    for (const t of fileTabs) {
      const key = `file:${convKey}:${t.path}`;
      seen.add(key);
      const el = /** @type {any} */ (hostFor(key, 'file-page'));
      refreshIfNeeded(key, el);
      el.path = t.path;
      el.kind = t.kind;
      el.readonly = t.readonly;
      if (el.parentNode !== container) container.appendChild(el);
      el.hidden = !(active && active.kind === 'file' && active.id === t.path);
    }
    for (const [key, el] of this._clientHosts) {
      if (!seen.has(key)) {
        el.remove();
        this._clientHosts.delete(key);
        this._clientRev.delete(key);
      }
    }
    if (editRequest) {
      const el = this._clientHosts.get(`vault:${convKey}:${editRequest}`);
      if (el && typeof el.startEditing === 'function') {
        el.startEditing();
        consumeEditRequest(editRequest);
      }
    }
  }

  _clearClientHosts() {
    for (const el of this._clientHosts.values()) el.remove();
    this._clientHosts.clear();
    this._clientRev.clear();
  }
}

customElements.define('canvas-panel', CanvasPanel);

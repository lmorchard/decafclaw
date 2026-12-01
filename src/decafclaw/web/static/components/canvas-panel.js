import { LitElement, html } from 'lit';
import {
  subscribe, currentSnapshot, dismiss, getActiveConvId,
  switchToTab, closeTabFromUi, deleteArtifact,
} from '../lib/canvas-state.js';
import './widgets/widget-host.js';

/**
 * Canvas panel — right-side surface displaying the current canvas tab.
 *
 * Subscribes to canvas-state for snapshot updates. Toggles
 * #canvas-main / #canvas-resize-handle visibility based on whether the
 * snapshot's `visible` flag is set (state exists AND not dismissed).
 *
 * On mobile (≤639px), opening the canvas auto-closes #wiki-main —
 * see canvas.css and the sidebar-section-change handler in app.js.
 *
 * Phase 4: renders a horizontal tab strip above the header with
 * ARIA tab pattern (tablist/tab/tabpanel/region) and keyboard nav
 * (ArrowLeft/Right, Home/End, Delete).
 */
export class CanvasPanel extends LitElement {
  static properties = {
    _snapshot: { state: true },
    _mobileListOpen: { state: true },
  };

  constructor() {
    super();
    this._snapshot = currentSnapshot();
    this._mobileListOpen = false;
    /** @type {(() => void) | null} */
    this._unsubscribe = null;
    /**
     * One `<dc-widget-host>` per tab, keyed by tab id, kept mounted across
     * tab switches so a widget's live connection (e.g. the terminal's
     * WebSocket) survives switching away and back. Managed imperatively
     * (not via a Lit-rendered array) so the hosts never unmount — a keyed
     * `repeat` (vendored as of #1211) would still drop hosts whose tab the
     * render no longer lists. Non-active hosts are hidden via the `hidden`
     * attribute.
     * @type {Map<string, HTMLElement & {widgetType: string, data: any, mode: string, convId: string|null, tabId: string|null, fallbackText: string}>}
     */
    this._hosts = new Map();
  }

  createRenderRoot() { return this; }

  connectedCallback() {
    super.connectedCallback();
    this.setAttribute('role', 'region');
    this.setAttribute('aria-label', 'Canvas');
    this._unsubscribe = subscribe(snap => {
      this._snapshot = snap;
      this._reflectVisibility();
    });
    this._reflectVisibility();
    // Resize handle lives outside this component in index.html — set ARIA once.
    const resizeHandle = document.getElementById('canvas-resize-handle');
    if (resizeHandle) {
      resizeHandle.setAttribute('role', 'separator');
      resizeHandle.setAttribute('aria-orientation', 'vertical');
      resizeHandle.setAttribute('aria-label', 'Resize canvas panel');
    }
  }

  disconnectedCallback() {
    if (this._unsubscribe) this._unsubscribe();
    this._clearHosts();
    super.disconnectedCallback();
  }

  _reflectVisibility() {
    const wrap = document.getElementById('canvas-main');
    const handle = document.getElementById('canvas-resize-handle');
    if (!wrap || !handle) return;
    const visible = this._snapshot.visible;
    // Use canvas-collapsed (transform/width transition) instead of the
    // global .hidden (display:none) so the panel can animate in.
    wrap.classList.toggle('canvas-collapsed', !visible);
    handle.classList.toggle('hidden', !visible);
    if (visible && window.matchMedia('(max-width: 639px)').matches) {
      document.getElementById('wiki-main')?.classList.add('hidden');
    }
  }

  _onClose() { dismiss(); }

  /** @param {string} tabId */
  _openTabInWindow(tabId) {
    const convId = getActiveConvId();
    if (!convId) return;
    const url = `/canvas/${encodeURIComponent(convId)}/${encodeURIComponent(tabId)}`;
    window.open(url, '_blank', 'noopener');
  }

  /** Close a tab. The confirm (terminal-aware) lives in closeTabFromUi so
   * every close path prompts exactly once. @param {string} tabId */
  _closeTab(tabId) {
    closeTabFromUi(tabId);
  }

  /** Delete the active tab's artifact (content + its views). */
  _deleteArtifact() {
    const convId = getActiveConvId();
    const tab = this._snapshot.activeTab;
    if (!convId || !tab || !tab.artifact_id) return;
    deleteArtifact(convId, tab.artifact_id);
  }

  /** @param {KeyboardEvent} e */
  _onTabKeyDown(e) {
    const tabs = this._snapshot.tabs;
    if (tabs.length === 0) return;
    const currentIdx = tabs.findIndex(t => t.id === this._snapshot.activeTabId);
    let nextIdx = currentIdx;
    if (e.key === 'ArrowLeft') nextIdx = Math.max(0, currentIdx - 1);
    else if (e.key === 'ArrowRight') nextIdx = Math.min(tabs.length - 1, currentIdx + 1);
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = tabs.length - 1;
    else if (e.key === 'Delete' || e.key === 'Backspace') {
      e.preventDefault();
      const target = /** @type {HTMLElement | null} */ (e.target);
      const targetId = target?.dataset?.tabId;
      if (targetId) closeTabFromUi(targetId);
      return;
    } else if (e.key === 'Enter' || e.key === ' ') {
      // Activate focused tab. `<div role="tab">` doesn't get this for free.
      e.preventDefault();
      const target = /** @type {HTMLElement | null} */ (e.target);
      const targetId = target?.dataset?.tabId;
      if (targetId) switchToTab(targetId);
      return;
    } else {
      return;
    }
    e.preventDefault();
    if (nextIdx !== currentIdx && tabs[nextIdx]) {
      switchToTab(tabs[nextIdx].id);
      // Move focus to the newly active tab.
      requestAnimationFrame(() => {
        const btn = this.querySelector(`[data-tab-id="${tabs[nextIdx].id}"]`);
        if (btn instanceof HTMLElement) btn.focus();
      });
    }
  }

  _toggleMobileList() {
    this._mobileListOpen = !this._mobileListOpen;
  }

  _onMobileTabClick(tabId) {
    switchToTab(tabId);
    this._mobileListOpen = false;
  }

  _renderMobileList() {
    if (!this._mobileListOpen) return html``;
    return html`
      <div class="canvas-mobile-list" role="tablist" aria-label="Canvas tabs">
        ${this._snapshot.tabs.map(t => html`
          <div class="canvas-mobile-tab ${t.id === this._snapshot.activeTabId ? 'active' : ''}"
               role="tab"
               id=${`canvas-mobile-tab-${t.id}`}
               aria-selected=${t.id === this._snapshot.activeTabId ? 'true' : 'false'}
               aria-controls="canvas-tabpanel"
               tabindex=${t.id === this._snapshot.activeTabId ? 0 : -1}
               @click=${() => this._onMobileTabClick(t.id)}>
            <span class="canvas-mobile-tab-label">${t.label || t.id}</span>
            <button class="canvas-mobile-tab-open" type="button"
                    aria-label="Open tab ${t.label || t.id} in new window"
                    @click=${(e) => { e.stopPropagation(); this._openTabInWindow(t.id); }}>↗</button>
            <button class="canvas-mobile-tab-close" type="button"
                    aria-label="Close tab ${t.label || t.id}"
                    @click=${(e) => { e.stopPropagation(); this._closeTab(t.id); }}>×</button>
          </div>
        `)}
      </div>
    `;
  }

  _renderTabStrip() {
    const tabs = this._snapshot.tabs;
    if (tabs.length === 0) return html``;
    return html`
      <div class="canvas-tab-strip" role="tablist" aria-label="Canvas tabs">
        ${tabs.map(t => html`
          <div class="canvas-tab ${t.id === this._snapshot.activeTabId ? 'active' : ''}"
               role="tab"
               id=${`canvas-tab-${t.id}`}
               tabindex=${t.id === this._snapshot.activeTabId ? 0 : -1}
               aria-selected=${t.id === this._snapshot.activeTabId ? 'true' : 'false'}
               aria-controls="canvas-tabpanel"
               data-tab-id=${t.id}
               @click=${() => switchToTab(t.id)}
               @keydown=${(e) => this._onTabKeyDown(e)}>
            <span class="canvas-tab-label">${t.label || t.id}</span>
            <button class="canvas-tab-open" type="button"
                    title="Open in new window"
                    aria-label="Open tab ${t.label || t.id} in new window"
                    @click=${(e) => { e.stopPropagation(); this._openTabInWindow(t.id); }}>↗</button>
            <button class="canvas-tab-close" type="button"
                    title="Close tab"
                    aria-label="Close tab ${t.label || t.id}"
                    @click=${(e) => { e.stopPropagation(); this._closeTab(t.id); }}>×</button>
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
    const active = this._snapshot.activeTab;
    if (!active) {
      this._clearHosts();
      return html`<div class="canvas-empty">No canvas content yet.</div>`;
    }
    const orphaned = this._isOrphaned(active);
    if (orphaned) this._clearHosts();
    return html`
      <div class="canvas-tab-strip-desktop">
        ${this._renderTabStrip()}
        ${active.artifact_id ? html`
          <button class="canvas-btn canvas-delete-artifact" type="button"
                  title="Delete this document"
                  aria-label="Delete artifact ${active.artifact_id}"
                  @click=${() => this._deleteArtifact()}>🗑</button>
        ` : ''}
        <button class="canvas-btn canvas-close-panel" type="button"
                title="Close canvas panel" aria-label="Close canvas panel"
                @click=${this._onClose}>×</button>
      </div>
      <header class="canvas-header canvas-header-mobile dc-overlay-header">
        <button class="canvas-btn canvas-mobile-disclosure dc-floating-btn" type="button"
                aria-label="Show tab list" aria-expanded=${this._mobileListOpen ? 'true' : 'false'}
                @click=${this._toggleMobileList}>
          Tabs (${this._snapshot.tabs.length}) ▼
        </button>
        <span class="canvas-spacer"></span>
        <button class="canvas-close dc-overlay-close-x" type="button"
                title="Close" aria-label="Close canvas panel"
                @click=${this._onClose}>×</button>
      </header>
      ${this._renderMobileList()}
      <main class="canvas-body" id="canvas-tabpanel"
            role="tabpanel" aria-labelledby=${`canvas-tab-${active.id}`}>
      </main>
      ${orphaned ? html`
        <div class="canvas-orphaned" role="status">
          This tab viewed artifact <code>${active.artifact_id}</code>, which was deleted.
          Close the tab to remove it.
        </div>
      ` : html``}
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
  }

  /**
   * Keep exactly one `<dc-widget-host>` per current tab, reusing existing
   * host elements by tab id (so a widget's live state/connection survives
   * across re-renders and tab switches), removing hosts for tabs that no
   * longer exist, and hiding every host except the active tab's.
   */
  _syncHosts() {
    const container = this.querySelector('#canvas-tabpanel');
    if (!container) {
      this._clearHosts();
      return;
    }
    const tabs = this._snapshot.tabs || [];
    const activeId = this._snapshot.activeTabId;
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
}

customElements.define('canvas-panel', CanvasPanel);

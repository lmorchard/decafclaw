import { LitElement, html, nothing } from 'lit';
import { getConvFromUrl } from '../lib/conversation-url.js';
import { deriveModifiedFiles } from '../lib/modified-files.js';
import { subscribe as subscribeCanvas } from '../lib/canvas-state.js';
import {
  PREFERENCE_EVENT,
  broadcastShowContextProvenance,
  loadShowContextProvenance,
  storeShowContextProvenance,
} from '../lib/context-provenance-preference.js';
import './host-gauges.js';
import './model-picker.js';
import './notification-inbox.js';
import './aside-history.js';
import './mise-inspector.js';
import './vault-sidebar.js';
import './files-sidebar.js';
import './schedules-sidebar.js';
import './calendar-sidebar.js';
import './tags-sidebar.js';
import './conversation-list.js';

/** Per-conversation sidebar collapse state: `sidebar-collapsed:<conv_id>` */
const COLLAPSE_STORAGE_PREFIX = 'sidebar-collapsed:';
/** Pre-per-conversation global key, migrated to the open conversation. */
const LEGACY_COLLAPSE_STORAGE_KEY = 'sidebar-collapsed';

const SIDEBAR_SECTIONS = [
  { value: 'conversations', label: 'Chats' },
  { value: 'wiki', label: 'Vault' },
  { value: 'files', label: 'Files' },
  { value: 'schedules', label: 'Schedules' },
  { value: 'calendar', label: 'Calendar' },
  { value: 'tags', label: 'Tags' },
];

/**
 * The sidebar shell. Owns tab state (which section is shown), the per-
 * conversation collapse width, and the config footer. The conversation
 * hierarchy itself — folders, session groups, status badges, search, and the
 * create actions — lives in {@link ConversationList}; the model
 * picker, context usage meter, and the context inspector / subagent /
 * modified-files / MCP panels live in {@link ConversationControls}, which
 * app.js hosts in #chat-layout outside this element so the mobile sheet's
 * transform can never clip them (#2608).
 */
export class ConversationSidebar extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    authClient: { type: Object, attribute: false },
    _collapsed: { type: Boolean, state: true },
    _mobileOpen: { type: Boolean, state: true },
    // Mobile sheet detent (#2609): 'deck' is the ~58%-height thumb deck,
    // 'section' the ~92%-height browser. Reset to 'deck' on every
    // open/close so a reopened sheet never lands mid-browser.
    _mobileDetent: { type: String, state: true },
    // Tracks @media (max-width: 639px) so the deck markup only mounts on
    // phone-width viewports; desktop DOM stays exactly as it was.
    _isMobileViewport: { type: Boolean, state: true },
    _canvasUnread: { type: Boolean, state: true },
    _showContextProvenance: { type: Boolean, state: true },
    _sidebarSection: { type: String, state: true },
    _openSchedule: { type: String, state: true },
  };

  createRenderRoot() { return this; }

  // Change detection for #onStoreChange only — the rendered values are read
  // straight from the store, never mirrored into reactive state (#1408). The
  // #lastConvId field detects the transition that re-applies the per-
  // conversation collapse width; it is bookkeeping, not rendered state.
  /** @type {string|null} */
  #lastConvId = null;
  /** @type {MediaQueryList|null} */
  _mq = null;
  /** @type {(() => void)|null} */
  _onMqChange = null;
  /** @type {(() => void)|null} */
  _onProvenancePreference = null;
  /** @type {(() => void)|null} */
  _canvasUnsub = null;

  constructor() {
    super();
    /** @type {import("../lib/conversation-store.js").ConversationStore | null} */
    this.store = null;
    this.authClient = null;
    this._collapsed = false;
    // Read the URL's conversation before the store delivers one, so a
    // reload of a collapsed conversation does not flash the expanded
    // sidebar while the WebSocket connects.
    const urlConvId = getConvFromUrl();
    if (urlConvId) this.#applyCollapsed(urlConvId);
    this._mobileOpen = false;
    this._mobileDetent = 'deck';
    this._isMobileViewport = false;
    this._canvasUnread = false;
    this._showContextProvenance = loadShowContextProvenance();
    this._sidebarSection = 'conversations';
    this._openSchedule = '';
  }

  openMobile() {
    this._mobileOpen = true;
    // Every opening starts at the thumb deck (#2609) — a sheet reopened
    // after browsing a section must not land back inside it.
    this._mobileDetent = 'deck';
  }

  closeMobile() {
    this._mobileOpen = false;
    this._mobileDetent = 'deck';
  }

  connectedCallback() {
    super.connectedCallback();
    // The store is the single source of truth: render() reads its getters
    // directly, so this handler only runs the per-change side effects and
    // asks Lit to re-render (#1408). The #lastConvId field detects the
    // transition that re-applies the per-conversation collapse width; it is
    // bookkeeping, not rendered state.
    this._onStoreChange = () => {
      const newId = this.store?.currentConvId;
      if (newId !== this.#lastConvId) {
        // Collapse is per conversation: each tab reflects the conversation
        // it is showing instead of one global width for the whole browser.
        this.#applyCollapsed(newId);
      }
      this.#lastConvId = newId;
      this.requestUpdate();
    };
    // Phone-width tracking drives whether the deck markup mounts at all
    // (#2609). jsdom and older browsers may lack matchMedia; the optional
    // calls leave the desktop path untouched there.
    this._mq = window.matchMedia?.('(max-width: 639px)') ?? null;
    this._onMqChange = () => { this._isMobileViewport = Boolean(this._mq?.matches); };
    this._isMobileViewport = Boolean(this._mq?.matches);
    this._mq?.addEventListener('change', this._onMqChange);
    this._onProvenancePreference = (e) => {
      this._showContextProvenance = Boolean(e.detail?.enabled);
    };
    document.addEventListener(PREFERENCE_EVENT, this._onProvenancePreference);
    // Canvas unread dot on the deck's Canvas tile (#2609): the shared
    // snapshot feed, same one chat-controls uses for its resummon pill.
    this._canvasUnsub = subscribeCanvas((snap) => {
      this._canvasUnread = Boolean(snap?.unreadDot);
    });
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this.store?.removeEventListener('change', this._onStoreChange);
    this._mq?.removeEventListener('change', this._onMqChange);
    this._mq = null;
    document.removeEventListener(PREFERENCE_EVENT, this._onProvenancePreference);
    this._onProvenancePreference = null;
    this._canvasUnsub?.();
    this._canvasUnsub = null;
  }

  /** Selected conversation id, read straight from the store ('' when none). */
  get #activeId() {
    return this.store?.currentConvId || '';
  }

  get _sidebarTab() {
    return this._sidebarSection;
  }

  set _sidebarTab(section) {
    this._sidebarSection = section;
  }

  /** @param {Map} changedProps */
  updated(changedProps) {
    if (changedProps.has('store')) {
      const oldStore = changedProps.get('store');
      if (oldStore) oldStore.removeEventListener('change', this._onStoreChange);
      if (this.store) {
        this.store.addEventListener('change', this._onStoreChange);
        this._onStoreChange();
      }
    }
    // [collapsed] drives the desktop width-clamp CSS — suppress it when
    // mobile-open so the mobile sheet shows the full sidebar even if
    // the desktop session left _collapsed=true.
    this.toggleAttribute('collapsed', this._collapsed && !this._mobileOpen);
    this.toggleAttribute('mobile-open', this._mobileOpen);
    // The detent attribute lets mobile.css pick the sheet height without
    // reading component state: absent (or 'deck') is the thumb deck,
    // 'section' is the full-height browser (#2609).
    if (this._mobileOpen && this._mobileDetent === 'section') {
      this.setAttribute('mobile-detent', 'section');
    } else {
      this.removeAttribute('mobile-detent');
    }
    this.#syncSectionSelectValue();
  }

  #syncSectionSelectValue() {
    const select = this.querySelector('.sidebar-section-select');
    if (select instanceof HTMLSelectElement && select.value !== this._sidebarSection) {
      select.value = this._sidebarSection;
    }
  }

  /** @param {string} section */
  #switchSection(section, { notify = false } = {}) {
    this._sidebarSection = section;
    if (!notify) return;
    this.dispatchEvent(new CustomEvent('sidebar-section-change', {
      detail: { section },
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {Event} e */
  #onSectionSelectChange(e) {
    const section = /** @type {HTMLSelectElement | null} */ (e.target)?.value;
    if (!SIDEBAR_SECTIONS.some((option) => option.value === section)) return;
    this.#switchSection(section, { notify: true });
  }

  /** Public: switch to wiki section (called from app.js when a wiki link is clicked). */
  switchToWiki() {
    this.#switchSection('wiki');
  }

  /** Public: switch to files section. */
  switchToFiles() {
    this.#switchSection('files');
  }

  /**
   * Public: navigate the sidebar to a specific folder.
   * @param {string} folderPath
   */
  navigateToFolder(folderPath) {
    const vs = /** @type {any} */ (this.querySelector('vault-sidebar'));
    vs?.navigateToFolder(folderPath);
  }

  /**
   * Navigate the sidebar to the folder containing a given page path.
   * Called when a page is opened (e.g. via wiki-link) to keep sidebar in sync.
   * @param {string} pagePath
   */
  navigateToPageFolder(pagePath) {
    this.#switchSection('wiki');
    this.setOpenPage(pagePath);
  }

  /**
   * Sync the open-page highlight in both wiki sidebars without moving the
   * sidebar tab. Used when a page opens from the Tags tab (the user stays
   * on Tags and sees the highlight, #949) and when a bare-name link
   * resolves to a canonical vault path after the page read (#949).
   * @param {string} pagePath
   */
  setOpenPage(pagePath) {
    const vs = /** @type {any} */ (this.querySelector('vault-sidebar'));
    vs?.navigateToPageFolder(pagePath);
    const ts = /** @type {any} */ (this.querySelector('tags-sidebar'));
    if (ts) ts.openPage = pagePath;
  }

  /** Clear the open page highlight (called when wiki pane is closed). */
  clearOpenPage() {
    const vs = /** @type {any} */ (this.querySelector('vault-sidebar'));
    vs?.clearOpenPage();
    const ts = /** @type {any} */ (this.querySelector('tags-sidebar'));
    if (ts) ts.openPage = null;
  }

  /**
   * Public: navigate the files-sidebar to a specific folder.
   * @param {string} folderPath
   */
  navigateToFilesFolder(folderPath) {
    this.#switchSection('files');
    const fs = /** @type {any} */ (this.querySelector('files-sidebar'));
    fs?.navigateToFolder(folderPath);
  }

  /**
   * Navigate the files-sidebar to the folder containing a given file path,
   * and mark that file as open (for row highlighting).
   * @param {string} filePath
   */
  navigateToFileFolder(filePath) {
    this.#switchSection('files');
    const fs = /** @type {any} */ (this.querySelector('files-sidebar'));
    fs?.navigateToFileFolder(filePath);
  }

  /** Clear the open file highlight (called when file pane is closed). */
  clearOpenFile() {
    const fs = /** @type {any} */ (this.querySelector('files-sidebar'));
    fs?.clearOpenFile();
  }

  /** Public: switch to schedules section and highlight the given schedule name. */
  setOpenSchedule(name) {
    this._openSchedule = name;
    this.switchToSchedules();
  }

  /** Public: clear the open schedule highlight (called when schedule pane is closed). */
  clearOpenSchedule() {
    this._openSchedule = '';
  }

  /** Public: switch to the schedules section. */
  switchToSchedules() {
    this.#switchSection('schedules');
  }

  /** @param {CustomEvent} _e */
  #handleWikiOpen(_e) {
    // wiki-open bubbles + composed from <vault-sidebar>, so app.js already receives it.
    // Parent only needs to close the mobile drawer (previously done inside #handleWikiSelect).
    this.closeMobile();
  }

  /** @param {CustomEvent} _e */
  #handleFileOpen(_e) {
    // file-open bubbles + composed from <files-sidebar>, so app.js already receives it.
    // Parent only needs to close the mobile drawer.
    this.closeMobile();
  }

  /** @param {CustomEvent} _e */
  #handleConversationSelect(_e) {
    // A session row selected a conversation. On mobile the drawer must get
    // out of the way so the conversation it opened is visible (#2064).
    this.closeMobile();
  }

  /** Load the stored collapse state for a conversation. */
  #applyCollapsed(convId) {
    this._collapsed = convId ? this.#readCollapsed(convId) : false;
  }

  /** @param {string} convId */
  #readCollapsed(convId) {
    const key = `${COLLAPSE_STORAGE_PREFIX}${convId}`;
    const stored = localStorage.getItem(key);
    if (stored !== null) return stored === 'true';
    const legacy = localStorage.getItem(LEGACY_COLLAPSE_STORAGE_KEY);
    if (legacy === null) return false;
    // One-time upgrade: the old global preference applies to the
    // conversation open when it was read.
    localStorage.setItem(key, legacy);
    localStorage.removeItem(LEGACY_COLLAPSE_STORAGE_KEY);
    return legacy === 'true';
  }

  #toggleCollapse() {
    this._collapsed = !this._collapsed;
    const convId = this.#activeId || getConvFromUrl();
    if (convId) localStorage.setItem(`${COLLAPSE_STORAGE_PREFIX}${convId}`, String(this._collapsed));
  }

  #openConfig() {
    this.dispatchEvent(new CustomEvent('config-open', {
      bubbles: true,
      composed: true,
    }));
  }

  /** @param {CustomEvent} e */
  #onNavigateConversation(e) {
    const convId = e.detail?.convId;
    if (!convId) return;
    this.store?.selectConversation(convId);
    this.closeMobile();
  }

  /** @param {CustomEvent} e */
  #onNotificationNavigateVault(e) {
    const page = e.detail?.page;
    if (!page) return;
    this.dispatchEvent(new CustomEvent('wiki-open', {
      detail: { page },
      bubbles: true,
      composed: true,
    }));
    this.closeMobile();
  }

  // -- Mobile two-detent thumb deck (#2609) ---------------------------------
  //
  // On phone-width viewports the open sheet becomes a bottom sheet with two
  // detents: 'deck' (~58% height) shows the workspace pills, conversation
  // tiles, and the dock footer (gauges + Model + Context %); 'section'
  // (~92%) shows the selected section behind a `← Deck` header. The section
  // components themselves stay mounted in both detents — only their
  // display toggles — so listeners and deep-link hooks stay single-instance.

  /** Unique files modified in the active session, from its transcript (#2112). */
  get #modifiedFileCount() {
    return deriveModifiedFiles(this.store?.currentMessages || []).length;
  }

  /** Light subagent count for the active session (#2033). */
  get #subagentCount() {
    return (this.store?.getSubagents?.(this.#activeId) || []).length;
  }

  /**
   * Context usage for the deck's % pill, mirroring the control strip's
   * meter: warn at >=80%, full at >=100%. The 0 limit is the store's
   * "no limit known" sentinel, which hides the pill.
   * @returns {{formatted: string, cls: string}|null}
   */
  get #contextStatus() {
    const limit = this.store?.contextLimit ?? 0;
    if (!limit || limit <= 0) return null;
    const pct = Math.round(((this.store?.contextUsage ?? 0) / limit) * 100);
    const danger = pct >= 100;
    const warn = pct >= 80 && !danger;
    return {
      formatted: `${Math.min(100, pct)}%`,
      cls: danger ? 'full' : warn ? 'warn' : '',
    };
  }

  /** Expand to detent 2 showing the given workspace section. @param {string} section */
  #deckOpenSection(section) {
    this.#switchSection(section, { notify: true });
    this._mobileDetent = 'section';
  }

  /** Expand to detent 2 showing the System & MCP pane (#2609). */
  #deckOpenSystem() {
    this._sidebarSection = 'system';
    this._mobileDetent = 'section';
  }

  /** Detent 2 → detent 1; the sheet itself stays open. */
  #deckBack() {
    this._mobileDetent = 'deck';
  }

  /**
   * Fire a document-level action event from a deck tile, then dismiss the
   * sheet so the surface the action summons (panel, drawer, terminal) is
   * visible. The events are the same ones the control strip and the old
   * composer menu used, so every receiver is already wired.
   * @param {string} name @param {object} [detail]
   */
  #deckAction(name, detail) {
    this.dispatchEvent(new CustomEvent(name, {
      detail,
      bubbles: true,
      composed: true,
    }));
    this.closeMobile();
  }

  /** Attach tile: ask the composer (which owns the file input) to open it. */
  #deckAttach() {
    this.#deckAction('open-file-picker');
  }

  /** Inspect tile / Context % pill: summon the context inspector. */
  #deckInspect() {
    this.#deckAction('toggle-context-inspector', { convId: this.#activeId });
  }

  /** Persist and broadcast the context provenance visibility preference (#1563). */
  #handleCapsuleToggle(/** @type {Event} */ e) {
    const enabled = Boolean(/** @type {HTMLInputElement} */ (e.target)?.checked);
    storeShowContextProvenance(enabled);
    broadcastShowContextProvenance(enabled);
  }

  /**
   * Per-section visibility. On the open mobile sheet, sections show only in
   * detent 2 and only the selected one; otherwise the desktop rule applies.
   * @param {string} section
   */
  #sectionStyle(section) {
    const mobileSheet = this._mobileOpen && this._isMobileViewport;
    const active = mobileSheet
      ? (this._mobileDetent === 'section' && this._sidebarSection === section)
      : this._sidebarSection === section;
    return active ? '' : 'display:none';
  }

  #renderDeck() {
    const title = this.store?.currentConversationTitle || 'Menu';
    const busy = Boolean(this.store?.isBusy);
    const readOnly = Boolean(this.store?.isReadOnly);
    const modified = this.#modifiedFileCount;
    const subagents = this.#subagentCount;
    const ctx = this.#contextStatus;
    return html`
      <div class="mobile-deck" role="region" aria-label="Mobile menu">
        <div class="deck-header dc-overlay-header">
          <span class="deck-title">${title}</span>
          ${this.#renderDeckUtilities()}
        </div>
        <div class="deck-workspace" role="group" aria-label="Workspace">
          ${SIDEBAR_SECTIONS.map(({ value, label }) => html`
            <button type="button" class="deck-pill" @click=${() => this.#deckOpenSection(value)}>${label}</button>
          `)}
        </div>
        <div class="deck-tiles" role="group" aria-label="This conversation">
          <button type="button" class="deck-tile" @click=${() => this.#deckAction('conversation-action', { action: 'canvas' })}>
            Canvas${this._canvasUnread ? html`<span class="deck-dot" aria-hidden="true"></span>` : nothing}
          </button>
          <button type="button" class="deck-tile" @click=${() => this.#deckAction('conversation-action', { action: 'terminal' })}>Terminal</button>
          <button type="button" class="deck-tile" @click=${() => this.#deckAction('toggle-visor')}>&#9662; Visor</button>
          <button type="button" class="deck-tile" @click=${() => this.#deckAction('open-side-question')}>&#10067; Side ?</button>
          ${modified > 0 ? html`
            <button type="button" class="deck-tile" @click=${() => this.#deckAction('toggle-modified-files-panel', { convId: this.#activeId })}>
              Files (${modified})
            </button>
          ` : nothing}
          <button
            type="button"
            class="deck-tile ${subagents > 0 ? '' : 'deck-tile-dim'}"
            ?disabled=${subagents === 0}
            @click=${() => this.#deckAction('toggle-subagent-panel', { convId: this.#activeId })}
          >
            Sub (${subagents})
          </button>
          ${!readOnly ? html`
            <button type="button" class="deck-tile" @click=${() => this.#deckAttach()}>&#128206; Attach</button>
          ` : nothing}
          <button type="button" class="deck-tile" @click=${() => this.#deckInspect()}>&#128269; Inspect</button>
          ${busy ? html`
            <button type="button" class="deck-tile deck-tile-stop" @click=${() => this.#deckAction('stop')}>&#9632; Stop</button>
          ` : nothing}
        </div>
        <div class="dock-footer">
          <button type="button" class="deck-gauges-btn" @click=${() => this.#deckOpenSystem()} title="System & MCP" aria-label="System and MCP">
            <host-gauges .active=${true} .bars=${true}></host-gauges>
          </button>
          ${this.store?.modelGroups?.length ? html`
            <model-picker
              .groups=${this.store.modelGroups}
              .activeModel=${this.store.activeModel || ''}
              .defaultModel=${this.store.defaultModel || ''}
              ?disabled=${busy || readOnly}
              .convId=${this.#activeId}
            ></model-picker>
          ` : nothing}
          ${ctx ? html`
            <button type="button" class="deck-context-pill ${ctx.cls}" @click=${() => this.#deckInspect()}
              aria-label=${`Context usage ${ctx.formatted}`}>${ctx.formatted}</button>
          ` : nothing}
        </div>
      </div>
    `;
  }

  /**
   * The utility controls shared by both detents' headers (#2650): System &
   * MCP, notifications, theme, Agent Config, and close. The deck header
   * carries them after the conversation title; the detent-2 header carries
   * them after the `← Deck` button and section title, so the secondary
   * views keep the same global header as the deck.
   */
  #renderDeckUtilities() {
    return html`
      <button type="button" class="deck-util-btn" @click=${() => this.#deckOpenSystem()} title="System & MCP" aria-label="System and MCP">System</button>
      <notification-inbox
        @navigate-conversation=${(e) => this.#onNavigateConversation(e)}
        @navigate-vault=${(e) => this.#onNotificationNavigateVault(e)}
      ></notification-inbox>
      <aside-history></aside-history>
      <theme-toggle></theme-toggle>
      <button type="button" class="deck-util-btn" @click=${() => { this.#openConfig(); this.closeMobile(); }} title="Agent Config" aria-label="Agent Config">&#9881;</button>
      <button type="button" class="mobile-close-btn dc-overlay-close-x" @click=${() => this.closeMobile()} title="Close sidebar" aria-label="Close sidebar">&times;</button>
    `;
  }

  /** Detent 2 header: back-to-deck button, the open pane's title, and the shared utility controls. */
  #renderDeckSectionHeader() {
    const titles = /** @type {Record<string, string>} */ ({
      conversations: 'Chats',
      wiki: 'Vault',
      files: 'Files',
      schedules: 'Schedules',
      calendar: 'Calendar',
      tags: 'Tags',
      system: 'System & MCP',
    });
    return html`
      <div class="deck-section-header dc-overlay-header">
        <button type="button" class="deck-back-btn" @click=${() => this.#deckBack()} aria-label="Back to deck">&larr; Deck</button>
        <span class="deck-section-title">${titles[this._sidebarSection] || ''}</span>
        ${this.#renderDeckUtilities()}
      </div>
    `;
  }

  /** The System & MCP pane shown in detent 2 when the gauges or System button is tapped. */
  #renderSystemPane() {
    return html`
      <div class="deck-system-pane">
        <button type="button" class="deck-system-item" @click=${() => this.#deckAction('toggle-mcp-panel', { convId: this.#activeId })}>MCP servers</button>
        <mise-inspector
          @wiki-open=${(e) => this.#handleWikiOpen(e)}
          @file-open=${(e) => this.#handleFileOpen(e)}
          @navigate-conversation=${(e) => this.#onNavigateConversation(e)}
          @talk-to-moka=${() => this.closeMobile()}
        ></mise-inspector>
        <label class="deck-capsule-toggle">
          <input type="checkbox" .checked=${this._showContextProvenance} @change=${this.#handleCapsuleToggle}>
          <span>Show context capsules</span>
        </label>
        <button type="button" class="deck-system-item" @click=${() => this.authClient?.logout()} title="Sign out">Sign out</button>
      </div>
    `;
  }

  render() {
    // Collapsed-narrow view is desktop-only. When the user opens the
    // sidebar as the mobile sheet, render the full content even if
    // `_collapsed` was set from a previous desktop session.
    if (this._collapsed && !this._mobileOpen) {
      return html`
        <div class="sidebar-header">
          <button class="collapse-btn dc-icon-btn" @click=${this.#toggleCollapse} title="Expand sidebar" aria-label="Expand sidebar">›</button>
        </div>
      `;
    }

    // On the open mobile sheet the deck (or the `← Deck` browser header)
    // replaces the desktop header/footer, which would otherwise duplicate
    // the theme, notification, and config controls (#2609).
    const mobileSheet = this._mobileOpen && this._isMobileViewport;
    const deckShown = mobileSheet && this._mobileDetent === 'deck';
    const sectionShown = mobileSheet && !deckShown;

    return html`
      ${deckShown ? this.#renderDeck() : nothing}
      ${sectionShown ? this.#renderDeckSectionHeader() : nothing}
      ${sectionShown && this._sidebarSection === 'system' ? this.#renderSystemPane() : nothing}
      ${mobileSheet ? nothing : html`
        <div class="sidebar-header dc-overlay-header">
          ${this.store?.isEphemeral?.(this.#activeId) ? html`
            <span
              class="ephemeral-badge"
              title="Temporary chat — this conversation is not saved to history"
            >Temporary</span>
          ` : nothing}
          <select
            class="sidebar-section-select"
            aria-label="Sidebar section"
            @change=${this.#onSectionSelectChange}
          >
            ${SIDEBAR_SECTIONS.map(({ value, label }) => html`
              <option value=${value} ?selected=${this._sidebarSection === value}>${label}</option>
            `)}
          </select>
          <button class="mobile-close-btn dc-overlay-close-x" @click=${() => this.closeMobile()} title="Close sidebar" aria-label="Close sidebar">×</button>
          <button class="collapse-btn dc-icon-btn" @click=${this.#toggleCollapse} title="Collapse sidebar" aria-label="Collapse sidebar">‹</button>
        </div>
      `}
      <vault-sidebar
        .active=${this._sidebarSection === 'wiki'}
        style="${this.#sectionStyle('wiki')}"
        @wiki-open=${(e) => this.#handleWikiOpen(e)}
      ></vault-sidebar>
      <files-sidebar
        .active=${this._sidebarSection === 'files'}
        style="${this.#sectionStyle('files')}"
        @file-open=${(e) => this.#handleFileOpen(e)}
      ></files-sidebar>
      <schedules-sidebar
        .active=${this._sidebarSection === 'schedules'}
        .openName=${this._openSchedule}
        style="${this.#sectionStyle('schedules')}"
      ></schedules-sidebar>
      <calendar-sidebar
        .active=${this._sidebarSection === 'calendar'}
        style="${this.#sectionStyle('calendar')}"
      ></calendar-sidebar>
      <tags-sidebar
        .active=${this._sidebarSection === 'tags'}
        style="${this.#sectionStyle('tags')}"
        @wiki-open=${(e) => this.#handleWikiOpen(e)}
      ></tags-sidebar>
      <conversation-list
        .store=${this.store}
        .active=${this._sidebarSection === 'conversations'}
        style="${this.#sectionStyle('conversations')}"
        @conversation-select=${this.#handleConversationSelect}
      ></conversation-list>
      ${mobileSheet ? nothing : html`
        <div class="sidebar-footer">
          <div class="footer-icons">
            <theme-toggle></theme-toggle>
            <notification-inbox
              @navigate-conversation=${(e) => this.#onNavigateConversation(e)}
              @navigate-vault=${(e) => this.#onNotificationNavigateVault(e)}
            ></notification-inbox>
            <aside-history></aside-history>
            <mise-inspector
              @wiki-open=${(e) => this.#handleWikiOpen(e)}
              @file-open=${(e) => this.#handleFileOpen(e)}
              @navigate-conversation=${(e) => this.#onNavigateConversation(e)}
              @talk-to-moka=${() => this.closeMobile()}
            ></mise-inspector>
            <button class="config-btn" title="Agent Config" aria-label="Agent Config" @click=${() => this.#openConfig()}>&#9881;</button>
          </div>
          <button class="logout-btn" @click=${() => this.authClient?.logout()} title="Sign out">Sign out</button>
        </div>
      `}
    `;
  }
}

customElements.define('conversation-sidebar', ConversationSidebar);

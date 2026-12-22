import { LitElement, html, nothing, render } from 'lit';
import { ApiError, DefaultService } from '../lib/api-client/index.js';
import { parentConvIdOf } from '../lib/conversation-store.js';
import { STATUS_TITLE_LABELS } from '../lib/constants.js';
import { activateOnEnterOrSpace } from '../lib/row-activation.js';
import { showConfirm, showPrompt } from '../lib/confirm.js';
import { showToast } from '../lib/toast.js';

/**
 * Tallest the new-session menu grows before it scrolls (#2519), and the
 * space under the trigger below which the menu flips above it instead of
 * running off the viewport bottom.
 */
const NEW_MENU_MAX_HEIGHT = 320;
const NEW_MENU_MIN_SPACE = 120;

/**
 * Hover-intent delays for the Specialist flyout (#2622): the flyout opens
 * after the pointer rests on the Specialist row for this long, and closes
 * this long after the pointer leaves the row or the flyout — long enough to
 * travel the gap between them without dismissing.
 */
const SPECIALIST_FLYOUT_OPEN_MS = 150;
const SPECIALIST_FLYOUT_CLOSE_MS = 250;

/**
 * The Specialist flyout's width in px (14rem, matching `.new-session-submenu`'s
 * CSS fallback) used by its flip calculation, and the safe-travel corridor
 * padding: while the close timer is pending, a pointer inside the row/flyout
 * rects grown by this much cancels it, so a diagonal move from the row into
 * the flyout never dismisses (#2622).
 */
const SPECIALIST_FLYOUT_WIDTH = 224;
const SPECIALIST_FLYOUT_CORRIDOR_PAD = 8;

/**
 * The visible kickoff user turn a standalone specialist session receives
 * right after the sidebar creates it (#2520): a freshly created session used
 * to sit idle with nothing to start the agent loop. The kickoff asks the
 * specialist to introduce itself and what it needs; the normal agent loop
 * turns it into the first reply — no canned assistant message is generated
 * client-side, and the turn stays in the transcript. Ordinary Chat creation
 * never sends it; a specialist launched from a parent conversation supplies
 * its own context instead (#2492).
 */
const SPECIALIST_KICKOFF = 'Introduce yourself, explain what you can do, and tell me what information you need to get started.';

/**
 * Validate a folder display name (one segment, not a full path). Folder names
 * are flat labels: `/` is a hierarchy delimiter and must not appear in a name.
 * @param {string} name
 * @returns {string|null} Error message, or null when the name is valid.
 */
export function folderNameError(name) {
  if (name.includes('/')) return "Folder names cannot contain '/'.";
  return null;
}

/**
 * The conversation list: the scrollable hierarchy of chat folders and
 * conversations for the active sidebar section. Renders session groups as one
 * parent row per session with per-row status badges (#1115, #2013), the folder
 * breadcrumbs and rows (#1277 drag-and-drop move targets), the session search
 * box (#1451), and the create actions at the bottom of the list (#1524).
 *
 * The Chats action row carries exactly two create controls (#2519): the
 * new-session menu — a fixed-positioned popover portaled to a body-level
 * mount and anchored to its trigger with `--nsm-*` variables the way the MCP
 * panel anchors its own (#2351) — and `+ Folder`. Home is not a button: the
 * first Chats render of a page load makes sure the store's listing includes
 * the Home conversation so it lists as an ordinary row.
 *
 * The parent {@link ConversationSidebar} keeps tab state (which sidebar section
 * is shown) and forwards the shared store; this component owns everything that
 * renders inside the list. It reads straight from the store on change events
 * rather than mirroring values into reactive state (#1408).
 */
export class ConversationList extends LitElement {
  static properties = {
    store: { type: Object, attribute: false },
    /** Whether the parent sidebar is showing the conversations section. */
    active: { type: Boolean },
    _chatSection: { type: String, state: true },
    _chatFolder: { type: String, state: true },
    _movePickerConvId: { type: String, state: true },
    _movePickerFolders: { type: Array, state: true },
    _movePickerLoading: { type: Boolean, state: true },
    _dropTarget: { type: String, state: true },
    _searchQuery: { type: String, state: true },
    _searchMatches: { type: Array, state: true },
    _searchPending: { type: Boolean, state: true },
    _searchError: { type: String, state: true },
    /** Whether the new-session menu popover is open (#2519). */
    _newSessionMenuOpen: { type: Boolean, state: true },
    /** Whether the Specialist flyout inside the new-session menu is open (#2622). */
    _specialistFlyoutOpen: { type: Boolean, state: true },
  };

  createRenderRoot() { return this; }

  constructor() {
    super();
    /** @type {import("../lib/conversation-store.js").ConversationStore | null} */
    this.store = null;
    this.active = false;
    /** @type {string} which section: '' (active), '_archived', '_system' */
    this._chatSection = '';
    /** @type {string} folder path within the section */
    this._chatFolder = '';
    /** @type {string} conv id of the open "Move to…" picker, or '' (#1277) */
    this._movePickerConvId = '';
    /** @type {string[]} full folder paths listed by the picker (#1277) */
    this._movePickerFolders = [];
    this._movePickerLoading = false;
    /** @type {HTMLElement|null} row action that opened the picker (focus return) */
    this._movePickerTrigger = null;
    /** @type {string} root conv id being dragged, '' when no drag is active */
    this._draggingConvId = '';
    /** @type {string|null} folder path highlighted as a drop target (#1277) */
    this._dropTarget = null;
    /** @type {string} current sidebar session-search query (#1451) */
    this._searchQuery = '';
    /** @type {Array<import('../lib/api-client/index.js').ConversationSearchMatch>} */
    this._searchMatches = [];
    this._searchPending = false;
    this._searchError = '';
    /** @type {ReturnType<typeof setTimeout>|null} debounce timer for search */
    this._searchTimer = null;
    /** @type {number} newest search request; stale responses are dropped */
    this._searchSeq = 0;
    /** Whether the new-session menu is open (#2519) */
    this._newSessionMenuOpen = false;
    /** Whether the Specialist flyout inside the menu is open (#2622) */
    this._specialistFlyoutOpen = false;
    /**
     * Body-level mount the new-session menu portals into, so the fixed
     * popover floats over the page instead of being clipped by the sidebar's
     * `overflow: hidden` (or by the mobile drawer's transform) (#2519).
     * @type {HTMLElement|null}
     */
    this._menuMount = null;
    /** Inline `--nsm-*` variables anchoring the menu near the trigger (#2519). */
    this._menuAnchorStyle = '';
    /** Inline `--sfly-*` variables anchoring the Specialist flyout beside the popup (#2622). */
    this._flyoutAnchorStyle = '';
    /** @type {((e: MouseEvent) => void)|null} outside-click dismissal while the menu is open */
    this._onMenuDocClick = null;
    /** @type {((e: KeyboardEvent) => void)|null} Escape dismissal while open */
    this._onMenuKeydown = null;
    /** @type {(() => void)|null} viewport re-anchoring while the menu is open */
    this._onMenuViewportChange = null;
    /** @type {ReturnType<typeof setTimeout>|null} Specialist flyout hover-open timer (#2622) */
    this._specialistHoverTimer = null;
    /** @type {ReturnType<typeof setTimeout>|null} Specialist flyout hover-close timer (#2622) */
    this._specialistCloseTimer = null;
    /** @type {((e: PointerEvent) => void)|null} safe-travel corridor while a close is pending (#2622) */
    this._onMenuPointerMove = null;
    /** Whether this page load already resolved the Home conversation (#2519). */
    this._homeChecked = false;
  }

  connectedCallback() {
    super.connectedCallback();
    // The store is the single source of truth: render() reads its getters
    // directly, so this handler only asks Lit to re-render (#1408).
    this._onStoreChange = () => this.requestUpdate();
    // #2358 — the store announces the selected conversation's sidebar home
    // (folder + section) so selection from any avenue navigates the sidebar
    // to the chat's parent folder.
    this._onConvFolder = (/** @type {CustomEvent} */ e) => this.#handleConvFolder(e.detail);
    // Close any open per-row session menu on an outside click.
    this._onDocumentClick = (/** @type {MouseEvent} */ e) => this.#handleDocumentClick(e);
    document.addEventListener('click', this._onDocumentClick);
    if (!this._menuMount) {
      this._menuMount = document.createElement('div');
      this._menuMount.className = 'new-session-menu-mount';
      document.body.appendChild(this._menuMount);
    }
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    document.removeEventListener('click', this._onDocumentClick);
    this.store?.removeEventListener('change', this._onStoreChange);
    this.store?.removeEventListener('conv-folder', this._onConvFolder);
    this.#cleanupNewSessionMenuListeners();
    this.#cancelSpecialistTimers();
    if (this._menuMount) {
      render(nothing, this._menuMount);
      this._menuMount.remove();
      this._menuMount = null;
    }
  }

  /** @param {Map} changedProps */
  updated(changedProps) {
    if (changedProps.has('store')) {
      const oldStore = changedProps.get('store');
      if (oldStore) {
        oldStore.removeEventListener('change', this._onStoreChange);
        oldStore.removeEventListener('conv-folder', this._onConvFolder);
      }
      if (this.store) {
        this.store.addEventListener('change', this._onStoreChange);
        this.store.addEventListener('conv-folder', this._onConvFolder);
        this._onStoreChange();
      }
    }
    this.#syncNewSessionMenu();
    if (this.active && this._chatSection === '') this.#maybeEnsureHome();
  }

  /**
   * Navigate the sidebar to a selected conversation's parent folder (#2358),
   * unless it is already showing that section/folder — a redundant refetch
   * would blank the listing for nothing.
   * @param {{convId?: string, folder?: string, section?: string}} detail
   */
  #handleConvFolder(detail) {
    const convId = detail?.convId || '';
    if (!convId || convId !== (this.store?.currentConvId || '')) return;
    const folder = detail?.folder || '';
    const section = detail?.section || '';
    if (section === this._chatSection && folder === this._chatFolder) return;
    this.#navigateChatFolder(section, folder);
  }

  /** Selected conversation id, read straight from the store ('' when none). */
  get #activeId() {
    return this.store?.currentConvId || '';
  }

  /**
   * Home is an ordinary Chats row now, not a sidebar button (#2519): on the
   * first Chats render of a page load, make sure the store's listing includes
   * the Home conversation — fetch (or lazily create) it through
   * `GET /api/conversations/home` and refresh the session list so its row
   * appears like any other. Session tools and notification links keep
   * creating Home on their own.
   */
  #maybeEnsureHome() {
    if (this._homeChecked) return;
    const store = this.store;
    if (!store) return;
    this._homeChecked = true;
    if (this.#storeHasHome()) return;
    void (async () => {
      try {
        const data = await DefaultService.getHomeConversationApiConversationsHomeGet();
        if (data?.conv_id) {
          await store.listSessions(store.currentFolder ?? '');
        }
      } catch (e) {
        console.warn('Failed to fetch home conversation', e);
      }
    })();
  }

  /**
   * Whether the store's listings already include the user's Home
   * conversation. Mirrors the server's `is_home_conv_id`: the canonical id
   * is `web-{user}-home`, so a `web-*`-prefixed, `-home`-suffixed id in the
   * flat listing or the session hierarchy counts.
   * @returns {boolean}
   */
  #storeHasHome() {
    const store = this.store;
    if (!store) return false;
    /** @param {string} id */
    const isHome = (id) => typeof id === 'string' && id.startsWith('web-') && id.endsWith('-home');
    if ((store.conversations || []).some((c) => isHome(c?.conv_id || ''))) return true;
    const sessions = [...(store.sessions || []), ...(store.pinnedSessions || [])];
    return sessions.some((s) => (s?.conversations || []).some((c) => isHome(c?.conv_id || '')));
  }

  /**
   * Select a conversation through the shared store and announce it to the
   * parent sidebar. The parent listens for `conversation-select` to dismiss
   * the mobile drawer, which would otherwise cover the opened conversation
   * (#2064).
   * @param {string} convId
   * @param {string} [title]
   */
  #selectConversation(convId, title = '') {
    if (title) this.store?.selectConversation(convId, title);
    else this.store?.selectConversation(convId);
    this.dispatchEvent(new CustomEvent('conversation-select', {
      detail: { convId },
      bubbles: true,
      composed: true,
    }));
  }

  #handleNew() {
    // Create in current folder (only in active section)
    const folder = this._chatSection === '' ? this._chatFolder : '';
    const model = this.store?.activeModel || this.store?.defaultModel || '';
    this.store?.createConversation('', model, folder);
  }

  /**
   * Create a Temporary (ephemeral) chat (#2799): the same create path as
   * #handleNew with the ephemeral flag set, so the store tracks the
   * conversation in memory and the sidebar lists it while the tab is open.
   * Model parity with #handleNew, but never a folder: folder assignment
   * writes folder-index state, and a throwaway chat must not leave traces
   * (the backend lifecycle is sibling #2798).
   */
  #handleTemporary() {
    const model = this.store?.activeModel || this.store?.defaultModel || '';
    this.store?.createConversation('', model, '', '', true);
  }

  /**
   * Launch a standalone specialist session (#2339). Mirrors #handleNew's
   * folder/model parity: create in the folder being viewed, on the current
   * model, pinned to the chosen profile (the server persists the binding
   * before the first turn). Once the conversation exists and is selected,
   * send the one visible kickoff user turn (#2520) so the agent loop opens
   * the session with the specialist's introduction instead of leaving it
   * idle. Ordinary Chat (#handleNew) sends no kickoff.
   * @param {string} agent specialist profile name
   */
  async #handleSpecialist(agent) {
    const folder = this._chatSection === '' ? this._chatFolder : '';
    const model = this.store?.activeModel || this.store?.defaultModel || '';
    const conv = await this.store?.createConversation('', model, folder, agent);
    // Kick off only when the create succeeded and its conversation is still
    // the selected one: a failed create must not send into whatever
    // conversation is open, and a fast reselection must not steal the turn.
    if (conv && this.store?.currentConvId === conv.conv_id) {
      this.store?.sendMessage(SPECIALIST_KICKOFF);
    }
  }

  /**
   * The new-session menu trigger (#2519): one button in the Chats action row
   * that summons the object-class creator — ordinary Chat first, then a
   * single Specialist row whose flyout lists every standalone-capable
   * specialist profile from `GET /api/agents` (#2622). The menu itself
   * portals to a body-level mount and anchors near this trigger with
   * `--nsm-*` variables (see #syncNewSessionMenu).
   * @returns {import('lit').TemplateResult}
   */
  #renderNewSessionMenuTrigger() {
    return html`
      <button
        type="button"
        class="new-session-menu-btn outline"
        aria-haspopup="menu"
        aria-expanded=${this._newSessionMenuOpen ? 'true' : 'false'}
        aria-label="New session"
        title="Start a new chat or specialist session"
        @click=${() => { this._newSessionMenuOpen = !this._newSessionMenuOpen; }}
      >+ New</button>
    `;
  }

  /**
   * Keep the portaled new-session menu in sync with `_newSessionMenuOpen`
   * (#2519): attach the dismissal and re-anchoring listeners when it opens
   * and detach them when it closes, then render the menu (or nothing) into
   * the body-level mount — the same lifecycle the MCP panel's anchor uses
   * (#2351). The menu closes itself when the action row it belongs to stops
   * rendering (tab switch, archived/system section, active search).
   */
  #syncNewSessionMenu() {
    const rowVisible = this.active && this._chatSection === '' && !this._searchQuery.trim();
    if (this._newSessionMenuOpen && !rowVisible) {
      this._newSessionMenuOpen = false;
    }
    if (this._newSessionMenuOpen && !this._onMenuDocClick) {
      this.#positionNewSessionMenu();
      this._onMenuViewportChange = () => {
        this.#positionNewSessionMenu();
        if (this._specialistFlyoutOpen) {
          // Reposition after the popup's new anchor renders, so the flyout
          // measures the moved popup instead of the stale rect (#2622).
          void this.updateComplete.then(() => {
            if (this._specialistFlyoutOpen) this.#positionSpecialistFlyout();
          });
        }
        this.requestUpdate();
      };
      window.addEventListener('resize', this._onMenuViewportChange);
      window.addEventListener('scroll', this._onMenuViewportChange, true);
      this._onMenuDocClick = (/** @type {MouseEvent} */ e) => {
        const target = /** @type {Element|null} */ (e.target);
        if (this._menuMount?.contains(target)) return;
        if (this.contains(target)) return;
        this._newSessionMenuOpen = false;
      };
      document.addEventListener('click', this._onMenuDocClick);
      this._onMenuKeydown = (/** @type {KeyboardEvent} */ e) => {
        if (e.key !== 'Escape') return;
        this._newSessionMenuOpen = false;
        /** @type {HTMLElement|null} */ (this.querySelector('.new-session-menu-btn'))?.focus();
      };
      document.addEventListener('keydown', this._onMenuKeydown);
    } else if (!this._newSessionMenuOpen && this._onMenuDocClick) {
      this.#cleanupNewSessionMenuListeners();
      // The popup closed by any avenue — outside click, Escape, section
      // switch, trigger toggle — so its flyout closes with it (#2622).
      this.#resetSpecialistFlyout();
      this._menuAnchorStyle = '';
    }
    if (this._specialistFlyoutOpen) this.#positionSpecialistFlyout();
    if (this._menuMount) render(this.#newSessionMenu(), this._menuMount, { host: this });
  }

  #cleanupNewSessionMenuListeners() {
    if (this._onMenuDocClick) {
      document.removeEventListener('click', this._onMenuDocClick);
      this._onMenuDocClick = null;
    }
    if (this._onMenuKeydown) {
      document.removeEventListener('keydown', this._onMenuKeydown);
      this._onMenuKeydown = null;
    }
    if (this._onMenuViewportChange) {
      window.removeEventListener('resize', this._onMenuViewportChange);
      window.removeEventListener('scroll', this._onMenuViewportChange, true);
      this._onMenuViewportChange = null;
    }
  }

  /**
   * Popover-style proximity anchoring (#2519), mirroring the MCP panel
   * (#2351): read the trigger's viewport rect and publish the position as
   * `--nsm-*` variables the menu's fixed layout consumes, so it opens beside
   * the button that summoned it instead of clipping at the sidebar edge. The
   * action row hugs the viewport bottom, so the menu flips above the trigger
   * when the space below is too small. With no trigger in view (collapsed or
   * hidden sidebar) no variables are published and the menu keeps its
   * default bottom-right placement.
   */
  #positionNewSessionMenu() {
    const trigger = this.querySelector('.new-session-menu-btn');
    if (!trigger) {
      this._menuAnchorStyle = '';
      return;
    }
    const rect = trigger.getBoundingClientRect();
    if (rect.width === 0 && rect.height === 0) {
      // No trigger in view: keep the default placement (#2519).
      this._menuAnchorStyle = '';
      return;
    }
    const viewportWidth = window.innerWidth || 1024;
    const viewportHeight = window.innerHeight || 768;
    // #2557 — 384px (24rem), up from 240px: the sidebar popup was too narrow.
    const width = Math.min(384, viewportWidth - 16);
    const left = Math.min(Math.max(8, rect.left), Math.max(8, viewportWidth - width - 8));
    const spaceBelow = viewportHeight - rect.bottom - 8;
    const spaceAbove = rect.top - 8;
    if (spaceBelow < NEW_MENU_MIN_SPACE && spaceAbove > spaceBelow) {
      const bottom = viewportHeight - rect.top + 4;
      const maxHeight = Math.max(120, Math.min(NEW_MENU_MAX_HEIGHT, spaceAbove));
      this._menuAnchorStyle = `--nsm-left:${left}px;--nsm-right:auto;--nsm-top:auto;`
        + `--nsm-bottom:${bottom}px;--nsm-width:${width}px;--nsm-max:${maxHeight}px;`;
    } else {
      const top = rect.bottom + 4;
      const maxHeight = Math.max(120, Math.min(NEW_MENU_MAX_HEIGHT, spaceBelow));
      this._menuAnchorStyle = `--nsm-left:${left}px;--nsm-right:auto;--nsm-top:${top}px;`
        + `--nsm-bottom:auto;--nsm-width:${width}px;--nsm-max:${maxHeight}px;`;
    }
  }

  /**
   * The Specialist flyout's anchor (#2622): left edge at the popup's right
   * edge plus 4px, top aligned to the Specialist row, clamped into the
   * viewport. When the flyout would clip the viewport's right edge it flips
   * to the popup's left side (right edge 4px left of the popup's left edge).
   * Height is capped at the space available and the flyout scrolls.
   */
  #positionSpecialistFlyout() {
    const popup = this._menuMount?.querySelector('.new-session-menu:not(.new-session-submenu)');
    const row = this._menuMount?.querySelector('#new-session-specialist-row');
    if (!popup || !row) {
      this._flyoutAnchorStyle = '';
      return;
    }
    const popupRect = popup.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    const viewportWidth = window.innerWidth || 1024;
    const viewportHeight = window.innerHeight || 768;
    let left = popupRect.right + 4;
    if (left + SPECIALIST_FLYOUT_WIDTH + 8 > viewportWidth) {
      left = popupRect.left - 4 - SPECIALIST_FLYOUT_WIDTH;
    }
    left = Math.max(8, Math.min(left, viewportWidth - SPECIALIST_FLYOUT_WIDTH - 8));
    const top = Math.max(8, Math.min(rowRect.top, viewportHeight - 128));
    const maxHeight = Math.max(120, Math.min(NEW_MENU_MAX_HEIGHT, viewportHeight - top - 8));
    this._flyoutAnchorStyle = `--sfly-left:${left}px;--sfly-top:${top}px;`
      + `--sfly-width:${SPECIALIST_FLYOUT_WIDTH}px;--sfly-max:${maxHeight}px;`;
  }

  /** Cancel both Specialist hover timers and the safe-travel corridor (#2622). */
  #cancelSpecialistTimers() {
    if (this._specialistHoverTimer) {
      clearTimeout(this._specialistHoverTimer);
      this._specialistHoverTimer = null;
    }
    this.#cancelSpecialistClose();
  }

  /** Clear the pending close timer and its corridor listener (#2622). */
  #cancelSpecialistClose() {
    if (this._specialistCloseTimer) {
      clearTimeout(this._specialistCloseTimer);
      this._specialistCloseTimer = null;
    }
    if (this._onMenuPointerMove) {
      document.removeEventListener('pointermove', this._onMenuPointerMove);
      this._onMenuPointerMove = null;
    }
  }

  /**
   * Hover intent, open half (#2622): a pointer resting on the Specialist row
   * opens the flyout after 150ms. Re-entry while a close is pending cancels
   * it instead of racing it.
   */
  #scheduleSpecialistOpen() {
    this.#cancelSpecialistClose();
    if (this._specialistFlyoutOpen || this._specialistHoverTimer) return;
    this._specialistHoverTimer = setTimeout(() => {
      this._specialistHoverTimer = null;
      this._specialistFlyoutOpen = true;
    }, SPECIALIST_FLYOUT_OPEN_MS);
  }

  /**
   * Hover intent, close half (#2622): leaving the row or the flyout starts a
   * 250ms close timer. Leaving the row also cancels a still-pending open, so
   * a brief sweep across the row never opens the flyout behind the pointer
   * (#2729). While a close is pending, a document pointermove keeps the
   * listener watching: inside the safe-travel corridor (the row/flyout rects
   * grown by 8px, covering the gap between them) it holds the countdown, so a
   * diagonal move into the flyout never dismisses; once the pointer leaves the
   * corridor without reaching the flyout it re-arms the countdown, so the
   * flyout cannot stay sticky; and entering the flyout cancels everything
   * (#2729).
   */
  #scheduleSpecialistClose() {
    this.#cancelSpecialistHover();
    if (!this._specialistFlyoutOpen) return;
    this.#armSpecialistClose();
  }

  /** Clear the pending hover-open timer (#2622, #2729). */
  #cancelSpecialistHover() {
    if (this._specialistHoverTimer) {
      clearTimeout(this._specialistHoverTimer);
      this._specialistHoverTimer = null;
    }
  }

  /**
   * (Re)start the close countdown and keep the document pointermove watcher
   * attached until the countdown fires, the pointer reaches the flyout, or the
   * row takes the pointer back (#2729).
   */
  #armSpecialistClose() {
    clearTimeout(this._specialistCloseTimer);
    this._specialistCloseTimer = setTimeout(() => {
      this.#cancelSpecialistTimers();
      this._specialistFlyoutOpen = false;
    }, SPECIALIST_FLYOUT_CLOSE_MS);
    if (!this._onMenuPointerMove) {
      this._onMenuPointerMove = (/** @type {PointerEvent} */ e) => {
        if (!this._specialistFlyoutOpen) {
          this.#cancelSpecialistClose();
          return;
        }
        const flyout = /** @type {HTMLElement|null} */ (this._menuMount?.querySelector('.new-session-submenu'));
        if (flyout && this.#pointerInsideRect(e, flyout.getBoundingClientRect())) {
          this.#cancelSpecialistTimers();
          return;
        }
        if (this.#pointerInSpecialistCorridor(e)) {
          this.#holdSpecialistClose();
        } else {
          this.#armSpecialistClose();
        }
      };
      document.addEventListener('pointermove', this._onMenuPointerMove);
    }
  }

  /** Park the pending close while the pointer travels the corridor (#2729). */
  #holdSpecialistClose() {
    clearTimeout(this._specialistCloseTimer);
    this._specialistCloseTimer = null;
  }

  /**
   * Whether the pointer event lies inside `rect`, optionally grown by `pad`
   * (#2622).
   * @param {PointerEvent} e
   * @param {DOMRect} rect
   * @param {number} [pad]
   */
  #pointerInsideRect(e, rect, pad = 0) {
    return e.clientX >= rect.left - pad && e.clientX <= rect.right + pad
      && e.clientY >= rect.top - pad && e.clientY <= rect.bottom + pad;
  }

  /**
   * Whether a pointer event lies inside the union of the Specialist row's and
   * the flyout's rects grown by the corridor pad (#2622).
   * @param {PointerEvent} e
   */
  #pointerInSpecialistCorridor(e) {
    const row = this._menuMount?.querySelector('#new-session-specialist-row');
    const flyout = this._menuMount?.querySelector('.new-session-submenu');
    if (!row || !flyout) return false;
    const pad = SPECIALIST_FLYOUT_CORRIDOR_PAD;
    return this.#pointerInsideRect(e, row.getBoundingClientRect(), pad)
      || this.#pointerInsideRect(e, flyout.getBoundingClientRect(), pad);
  }

  /**
   * Open the flyout now, cancelling the hover timers. `focusFirst` moves
   * focus to the first specialist row once it renders (the keyboard path)
   * (#2622).
   * @param {{focusFirst?: boolean}} [options]
   */
  async #openSpecialistFlyout({ focusFirst = false } = {}) {
    this.#cancelSpecialistTimers();
    this._specialistFlyoutOpen = true;
    if (focusFirst) {
      await this.updateComplete;
      this.#specialistRows()[0]?.focus();
    }
  }

  /**
   * Close the flyout, cancelling the hover timers. `focusRow` returns focus
   * to the Specialist row (the keyboard path) (#2622).
   * @param {{focusRow?: boolean}} [options]
   */
  #closeSpecialistFlyout({ focusRow = false } = {}) {
    this.#cancelSpecialistTimers();
    this._specialistFlyoutOpen = false;
    if (focusRow) this.#specialistRowEl()?.focus();
  }

  /** The open popup's Specialist row (portaled into the menu mount), or null (#2622). */
  #specialistRowEl() {
    return /** @type {HTMLElement|null} */ (this._menuMount?.querySelector('#new-session-specialist-row'));
  }

  /** The open flyout's specialist rows, in render order (#2622). */
  #specialistRows() {
    const found = this._menuMount?.querySelectorAll('.new-session-submenu .new-session-menu-item');
    if (!found) return [];
    return Array.from(found).map((el) => /** @type {HTMLElement} */ (el));
  }

  /** Reset the flyout whenever the top-level popup closes (#2622). */
  #resetSpecialistFlyout() {
    this.#cancelSpecialistTimers();
    this._specialistFlyoutOpen = false;
    this._flyoutAnchorStyle = '';
  }

  /**
   * Keyboard on the Specialist row (#2622): ArrowRight and Enter open the
   * flyout and focus its first specialist row. Enter's preventDefault stops
   * the button's native click activation from toggling the flyout shut again.
   * @param {KeyboardEvent} e
   */
  #handleSpecialistRowKeydown(e) {
    if (e.key !== 'ArrowRight' && e.key !== 'Enter') return;
    e.preventDefault();
    void this.#openSpecialistFlyout({ focusFirst: true });
  }

  /** Click on the Specialist row toggles the flyout and cancels the timers (#2622). */
  #toggleSpecialistFlyout() {
    this.#cancelSpecialistTimers();
    if (this._specialistFlyoutOpen) {
      this._specialistFlyoutOpen = false;
    } else {
      void this.#openSpecialistFlyout();
    }
  }

  /**
   * Keyboard inside the flyout (#2622): ArrowDown/ArrowUp move between
   * specialist rows; Escape and ArrowLeft close only the flyout and return
   * focus to the Specialist row — the top-level popup stays open, so the
   * handled event never reaches the document-level Escape handler.
   * @param {KeyboardEvent} e
   */
  #handleSpecialistFlyoutKeydown(e) {
    const rows = this.#specialistRows();
    if (!rows.length) return;
    const index = rows.indexOf(/** @type {HTMLElement} */ (document.activeElement));
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      e.stopPropagation();
      (index < 0 ? rows[0] : rows[(index + 1) % rows.length]).focus();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      e.stopPropagation();
      (index < 0 ? rows[rows.length - 1] : rows[(index - 1 + rows.length) % rows.length]).focus();
    } else if (e.key === 'Escape' || e.key === 'ArrowLeft') {
      e.preventDefault();
      e.stopPropagation();
      this.#closeSpecialistFlyout({ focusRow: true });
    }
  }

  /**
   * The portaled new-session menu (#2519, #2622, #2799): ordinary Chat
   * first, then Temporary chat, then a single Specialist row when standalone
   * profiles exist — its flyout lists one item per profile (#2339). Choosing
   * an item creates the session in the folder being viewed on the current
   * model and closes the menu (Temporary chat excepted: it never takes a
   * folder, #2799).
   * @returns {import('lit').TemplateResult | typeof nothing}
   */
  #newSessionMenu() {
    if (!this._newSessionMenuOpen) return nothing;
    const agents = this.store?.agents || [];
    return html`
      <div class="new-session-menu" role="menu" aria-label="New session" style=${this._menuAnchorStyle}>
        <button
          type="button"
          role="menuitem"
          class="new-session-menu-item"
          title="Start an ordinary chat"
          @click=${(/** @type {MouseEvent} */ e) => {
            e.stopPropagation();
            this._newSessionMenuOpen = false;
            this.#handleNew();
          }}
        >
          <span class="new-session-menu-item-name">Chat</span>
          <span class="new-session-menu-item-desc">A new ordinary chat</span>
        </button>
        <button
          type="button"
          role="menuitem"
          class="new-session-menu-item"
          title="Start a temporary chat that is not saved to history"
          @click=${(/** @type {MouseEvent} */ e) => {
            e.stopPropagation();
            this._newSessionMenuOpen = false;
            this.#handleTemporary();
          }}
        >
          <span class="new-session-menu-item-name">Temporary chat</span>
          <span class="new-session-menu-item-desc">A chat that is not saved to history</span>
        </button>
        ${agents.length ? html`
          <button
            type="button"
            role="menuitem"
            id="new-session-specialist-row"
            class="new-session-menu-item new-session-submenu-trigger"
            title="Start a session with a specialist agent"
            aria-haspopup="menu"
            aria-expanded=${this._specialistFlyoutOpen ? 'true' : 'false'}
            @pointerenter=${() => this.#scheduleSpecialistOpen()}
            @pointerleave=${() => this.#scheduleSpecialistClose()}
            @keydown=${(/** @type {KeyboardEvent} */ e) => this.#handleSpecialistRowKeydown(e)}
            @click=${(/** @type {MouseEvent} */ e) => {
              e.stopPropagation();
              this.#toggleSpecialistFlyout();
            }}
          >
            <span class="new-session-menu-item-name">Specialist</span>
            <span class="new-session-menu-item-desc">Start a session with a specialist agent</span>
          </button>
        ` : nothing}
      </div>
      ${this._specialistFlyoutOpen ? html`
        <div
          class="new-session-menu new-session-submenu"
          role="menu"
          aria-labelledby="new-session-specialist-row"
          style=${this._flyoutAnchorStyle}
          @pointerenter=${() => this.#cancelSpecialistTimers()}
          @pointerleave=${() => this.#scheduleSpecialistClose()}
          @keydown=${(/** @type {KeyboardEvent} */ e) => this.#handleSpecialistFlyoutKeydown(e)}
        >
          ${agents.map((a) => html`
            <button
              type="button"
              role="menuitem"
              class="new-session-menu-item"
              title=${a.description || a.name}
              @click=${(/** @type {MouseEvent} */ e) => {
                e.stopPropagation();
                this._newSessionMenuOpen = false;
                this.#closeSpecialistFlyout();
                void this.#handleSpecialist(a.name);
              }}
            >
              <span class="new-session-menu-item-name">${a.name}</span>
              ${a.description ? html`<span class="new-session-menu-item-desc">${a.description}</span>` : nothing}
            </button>
          `)}
        </div>
      ` : nothing}
    `;
  }

  async #createChatFolder() {
    const name = await showPrompt('New folder name:');
    if (!name) return;
    const nameError = folderNameError(name);
    if (nameError) {
      showToast(nameError);
      return;
    }
    if (name.startsWith('_')) {
      showToast('Folder names starting with "_" are reserved.');
      return;
    }
    const path = this._chatFolder ? `${this._chatFolder}/${name}` : name;
    const ok = await this.store?.createFolder(path);
    if (!ok) showToast('Failed to create folder.');
  }

  /**
   * @param {string} folderPath
   * @param {string} folderName
   */
  async #renameChatFolder(folderPath, folderName) {
    const newName = await showPrompt('Rename folder:', folderName);
    if (!newName || newName === folderName) return;
    const nameError = folderNameError(newName);
    if (nameError) {
      showToast(nameError);
      return;
    }
    if (newName.startsWith('_')) {
      showToast('Folder names starting with "_" are reserved.');
      return;
    }
    // Build new path: replace last segment
    const parts = folderPath.split('/');
    parts[parts.length - 1] = newName;
    const newPath = parts.join('/');
    const ok = await this.store?.renameFolder(folderPath, newPath);
    if (!ok) showToast('Failed to rename folder.');
  }

  /** @param {string} folderPath */
  async #deleteChatFolder(folderPath) {
    if (!(await showConfirm(`Delete folder "${folderPath}"? It must be empty.`))) return;
    const ok = await this.store?.deleteFolder(folderPath);
    if (!ok) showToast('Failed to delete folder. It may not be empty.');
  }

  #renderChatBreadcrumbs() {
    // Build breadcrumb path based on section and folder
    const section = this._chatSection;
    const folder = this._chatFolder;

    // At the very top level — no breadcrumbs needed
    if (!section && !folder) return nothing;

    const crumbs = [];

    // Root "Chats" segment — always navigates to top level. While dragging a
    // session it is a drop target for the top level (#1277).
    crumbs.push(html`
      <button type="button" class="vault-breadcrumb-segment${this._dropTarget === '' ? ' drop-target' : ''}"
        @click=${() => this.#navigateChatFolder('', '')}
        @dragover=${(/** @type {DragEvent} */ e) => this.#handleDragOver(e, '')}
        @dragleave=${(/** @type {DragEvent} */ e) => this.#handleDragLeave(e)}
        @drop=${(/** @type {DragEvent} */ e) => this.#handleDrop(e, '')}>Chats</button>
    `);

    // Section segment (Archived or System)
    if (section === '_archived') {
      if (folder) {
        crumbs.push(html`
          <span class="vault-breadcrumb-sep">/</span>
          <button type="button" class="vault-breadcrumb-segment"
            @click=${() => this.#navigateChatFolder('_archived', '')}>Archived</button>
        `);
      } else {
        crumbs.push(html`
          <span class="vault-breadcrumb-sep">/</span>
          <span class="vault-breadcrumb-segment active">Archived</span>
        `);
      }
    } else if (section === '_system') {
      if (folder) {
        crumbs.push(html`
          <span class="vault-breadcrumb-sep">/</span>
          <button type="button" class="vault-breadcrumb-segment"
            @click=${() => this.#navigateChatFolder('_system', '')}>System</button>
        `);
      } else {
        crumbs.push(html`
          <span class="vault-breadcrumb-sep">/</span>
          <span class="vault-breadcrumb-segment active">System</span>
        `);
      }
    }

    // Folder path segments
    if (folder) {
      const segments = folder.split('/');
      segments.forEach((seg, i) => {
        const path = segments.slice(0, i + 1).join('/');
        const isLast = i === segments.length - 1;
        crumbs.push(html`
          <span class="vault-breadcrumb-sep">/</span>
          ${isLast
            ? html`<span class="vault-breadcrumb-segment active">${seg}</span>`
            : html`<button type="button" class="vault-breadcrumb-segment${this._dropTarget === path ? ' drop-target' : ''}"
                @click=${() => this.#navigateChatFolder(section, path)}
                @dragover=${(/** @type {DragEvent} */ e) => this.#handleDragOver(e, path)}
                @dragleave=${(/** @type {DragEvent} */ e) => this.#handleDragLeave(e)}
                @drop=${(/** @type {DragEvent} */ e) => this.#handleDrop(e, path)}>${seg}</button>`
          }
        `);
      });
    }

    return html`<div class="vault-breadcrumbs">${crumbs}</div>`;
  }

  /** Search input above the conversation list (#1451). */
  #renderSearchBox() {
    const hasQuery = Boolean(this._searchQuery.trim());
    return html`
      <div class="conv-search">
        <input
          class="conv-search-input"
          type="search"
          placeholder="Search sessions…"
          aria-label="Search sessions"
          .value=${this._searchQuery}
          aria-busy=${this._searchPending ? 'true' : 'false'}
          @input=${this.#handleSearchInput}
          @keydown=${this.#handleSearchKeydown}
        />
        ${hasQuery ? html`
          <button
            type="button"
            class="conv-search-clear dc-icon-btn"
            title="Clear search"
            aria-label="Clear search"
            @click=${() => { this.#clearSearch(); this.#focusSearchInput(); }}
          >×</button>
        ` : nothing}
      </div>
    `;
  }

  /** @param {InputEvent} e */
  #handleSearchInput(e) {
    const query = /** @type {HTMLInputElement} */ (e.target).value;
    this._searchQuery = query;
    // Any in-flight request now answers an older query; drop its result.
    this._searchSeq++;
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    if (!query.trim()) {
      // Invalidate an in-flight request so it cannot repopulate the cleared box.
      this._searchSeq++;
      this._searchMatches = [];
      this._searchPending = false;
      this._searchError = '';
      return;
    }
    this._searchPending = true;
    this._searchTimer = setTimeout(() => {
      this._searchTimer = null;
      void this.#runSearch(query);
    }, 200);
  }

  /** @param {KeyboardEvent} e */
  #handleSearchKeydown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      this.#clearSearch();
      this.#focusSearchInput();
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      if (this._searchTimer) {
        clearTimeout(this._searchTimer);
        this._searchTimer = null;
      }
      void this.#runSearch(this._searchQuery);
    }
  }

  /** @param {string} query */
  async #runSearch(query) {
    if (!query.trim()) return;
    const seq = ++this._searchSeq;
    this._searchPending = true;
    this._searchError = '';
    try {
      const data = await DefaultService.searchConversationsApiConversationsSearchGet(query, 20, true);
      if (seq !== this._searchSeq) return;
      this._searchMatches = data.matches || [];
    } catch (err) {
      if (seq !== this._searchSeq) return;
      this._searchMatches = [];
      this._searchError = 'Search failed';
      console.error('Session search failed:', err instanceof ApiError ? err.body?.error : err);
    } finally {
      if (seq === this._searchSeq) this._searchPending = false;
    }
  }

  #clearSearch() {
    if (this._searchTimer) {
      clearTimeout(this._searchTimer);
      this._searchTimer = null;
    }
    this._searchSeq++;
    this._searchQuery = '';
    this._searchMatches = [];
    this._searchPending = false;
    this._searchError = '';
  }

  #focusSearchInput() {
    /** @type {HTMLInputElement|null} */ (this.querySelector('.conv-search-input'))?.focus();
  }

  /** @param {string} convId @param {string} title */
  #selectSearchResult(convId, title) {
    this.#selectConversation(convId, title);
    this.#clearSearch();
  }

  #renderSearchResults() {
    if (this._searchError) {
      return html`<p class="conv-search-status" role="alert">${this._searchError}</p>`;
    }
    if (this._searchPending && this._searchMatches.length === 0) {
      return html`<p class="conv-search-status">Searching…</p>`;
    }
    if (this._searchMatches.length === 0) {
      return html`<p class="conv-search-status">No matching sessions</p>`;
    }
    return html`
      <div class="conv-search-results" role="list" aria-label="Session search results">
        ${this._searchMatches.map((m) => html`
          <div
            class="conv-item conv-search-result${m.conv_id === this.#activeId ? ' active' : ''}"
            role="listitem"
            tabindex="0"
            aria-label=${`Open conversation ${m.title}`}
            @click=${(/** @type {MouseEvent} */ e) => {
              if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
              this.#selectSearchResult(m.conv_id, m.title);
            }}
            @keydown=${activateOnEnterOrSpace(() => this.#selectSearchResult(m.conv_id, m.title))}
            title=${m.title}
          >
            <div class="conv-search-body">
              <div class="conv-search-heading">
                <span class="conv-title">${m.title}</span>
                ${m.archived ? html`<span class="conv-type-badge">Archived</span>` : nothing}
              </div>
              ${m.snippet ? html`<span class="conv-search-snippet">${m.snippet}</span>` : nothing}
              <span class="conv-search-meta">
                ${m.matched_role ? `matched ${m.matched_role} message · ` : ''}${(m.updated_at || '').slice(0, 16).replace('T', ' ')}
              </span>
            </div>
          </div>
        `)}
      </div>
    `;
  }

  /** @param {string} convId */
  #handleSelect(convId) {
    this.#selectConversation(convId);
  }

  /**
   * Open a conversation in its own browser tab (#1515). The `?conv=` deep
   * link is the same one `app.js` restores on startup, so the new tab selects
   * the conversation once its WebSocket opens.
   * @param {string} convId
   */
  #openConversationInNewTab(convId) {
    const params = new URLSearchParams({ conv: convId });
    window.open(`${location.pathname}?${params}`, '_blank', 'noopener');
  }

  /**
   * Select on a plain left click; open a new tab when the click carries a
   * new-tab modifier. Middle click arrives through `auxclick`, not `click`.
   * @param {MouseEvent} e
   * @param {string} convId
   */
  #handleConversationClick(e, convId) {
    if (e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey) {
      this.#handleSelect(convId);
      return;
    }
    if (e.button === 0) {
      e.preventDefault();
      this.#openConversationInNewTab(convId);
    }
  }

  /**
   * @param {MouseEvent} e
   * @param {string} convId
   */
  #handleConversationAuxClick(e, convId) {
    if (e.button !== 1) return;
    // A middle click on a row button (archive, move, cancel) belongs to the
    // button, not to the row's open-in-new-tab action.
    if (/** @type {Element} */ (e.target).closest('button')) return;
    e.preventDefault();
    this.#openConversationInNewTab(convId);
  }

  /** @param {string} convId */
  #handleArchive(convId) {
    this.store?.archiveConversation(convId);
  }

  /** @param {string} convId */
  async #handlePin(convId) {
    const ok = await this.store?.pinSession?.(convId);
    if (!ok) showToast('Failed to pin session');
  }

  /** @param {string} convId */
  async #handleUnpin(convId) {
    const ok = await this.store?.unpinSession?.(convId);
    if (!ok) showToast('Failed to unpin session');
  }

  /**
   * @param {string} convId
   * @param {string} currentTitle
   */
  async #handleRename(convId, currentTitle) {
    const newTitle = await showPrompt('Rename conversation:', currentTitle);
    if (newTitle && newTitle !== currentTitle) {
      this.store?.renameConversation(convId, newTitle);
    }
  }

  /** @param {string} convId */
  #handleRetitle(convId) {
    this.store?.retitleConversation(convId);
  }

  /**
   * Session groups for the active section, read from the store: server-grouped
   * sessions (#1115) when present, else client-side grouping of the flat list.
   * Temporary chats (#2799) are excluded: they render in their own group from
   * the store's in-memory set, and the server listing may still carry them
   * (the backend lifecycle is sibling #2798) — including them here would
   * double the row.
   * @returns {Array}
   */
  #sessionGroups() {
    const ephemeralRoots = new Set(
      (this.store?.ephemeralConversations || []).map((c) => c.conv_id),
    );
    /** @param {string} convId */
    const isEphemeral = (convId) => ephemeralRoots.has(parentConvIdOf(convId) || convId);
    const sessions = (this.store?.sessions || []).filter((g) => !isEphemeral(g.session_id));
    if (sessions.length > 0) return sessions;
    // Pinned sessions render in their own section. The flat fallback still
    // contains a top-level pinned root, so drop it to avoid a duplicate row
    // (#2144).
    const pinnedRoots = new Set((this.store?.pinnedSessions || []).map((s) => s.session_id));
    return this.#groupSessions((this.store?.conversations || []).filter((c) => !isEphemeral(c.conv_id)))
      .filter((g) => !pinnedRoots.has(g.session_id));
  }

  /**
   * The Temporary chats created in this tab (#2799): one group above the
   * pinned section, listed while the tab is open. The rows carry no kebab
   * menu — an ephemeral conversation is not persisted, so there is nothing
   * to archive, pin, move, rename, or "restore".
   * @returns {import('lit').TemplateResult | typeof nothing}
   */
  #renderEphemeralSection() {
    if (this._chatSection !== '') return nothing;
    const convs = this.store?.ephemeralConversations || [];
    if (convs.length === 0) return nothing;
    return html`
      <div class="conv-ephemeral" aria-label="Temporary chats">
        <div class="conv-ephemeral-heading">Temporary</div>
        ${convs.map((c) => html`
          <div class="conv-session">
            ${this.#renderConversationItem(c, { isActive: c.conv_id === this.#activeId })}
          </div>
        `)}
      </div>
    `;
  }

  /**
   * Root conversation ids currently listed for the active section. Only those
   * rows are move sources; subagent children always move with their root.
   * @param {string} convId
   * @returns {boolean}
   */
  #isRootConvId(convId) {
    if ((this.store?.pinnedSessions || []).some((g) => (g.conversations?.[0]?.conv_id || g.session_id) === convId)) {
      return true;
    }
    const groups = this.#sessionGroups();
    return groups.some((g) => {
      const root = (g.conversations || [])[0];
      return (root?.conv_id || g.session_id) === convId;
    });
  }

  /** @param {DragEvent} e @param {string} convId */
  #handleDragStart(e, convId) {
    if (!e.dataTransfer) return;
    e.dataTransfer.setData('text/plain', convId);
    e.dataTransfer.effectAllowed = 'move';
    this._draggingConvId = convId;
  }

  #resetDragState() {
    this._draggingConvId = '';
    this._dropTarget = null;
  }

  /** @param {DragEvent} e @param {string} folderPath */
  #handleDragOver(e, folderPath) {
    // Only the active section offers move targets; Archived/System rows are
    // not move sources and their breadcrumbs are not destinations.
    if (this._chatSection !== '' || !this._draggingConvId) return;
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
    this._dropTarget = folderPath;
  }

  /** @param {DragEvent} e */
  #handleDragLeave(e) {
    if (this._chatSection !== '') return;
    const to = /** @type {Node|null} */ (e.relatedTarget);
    const from = /** @type {Node} */ (e.currentTarget);
    if (to && from.contains(to)) return;
    this._dropTarget = null;
  }

  /** @param {DragEvent} e @param {string} targetFolder */
  #handleDrop(e, targetFolder) {
    if (this._chatSection !== '') return;
    e.preventDefault();
    const transferred = e.dataTransfer?.getData('text/plain') || '';
    const convId = transferred || this._draggingConvId;
    this.#resetDragState();
    if (!convId || !this.#isRootConvId(convId)) return;
    void this.#moveConversationTo(convId, targetFolder);
  }

  /**
   * Open the "Move to…" picker for a session root row (#1277). Lists the top
   * level plus every user folder path so nested folders are reachable without
   * navigating to them.
   * @param {string} convId
   * @param {HTMLElement|null} [trigger]
   */
  async #openMovePicker(convId, trigger = null) {
    this._movePickerTrigger = trigger;
    this._movePickerConvId = convId;
    this._movePickerFolders = [];
    this._movePickerLoading = true;
    // The folder walk is one round trip per level, so the loading dialog can be
    // visible for a while. Move focus inside it right away: keydown (and so
    // Escape) only reaches the dialog when focus is within it.
    await this.updateComplete;
    /** @type {HTMLElement|null} */ (this.querySelector('.conv-move-picker-close'))?.focus();
    const folders = (await this.store?.listAllFolders?.()) || [];
    if (this._movePickerConvId !== convId) return;
    this._movePickerFolders = folders;
    this._movePickerLoading = false;
    await this.updateComplete;
    // With no enabled destination (top level is current and no folders were
    // listed) the dialog still needs an initial focus target inside itself,
    // or Escape never reaches #handleMovePickerKeydown.
    const first = /** @type {HTMLElement|null} */ (
      this.querySelector('.conv-move-option:not([disabled])')
        || this.querySelector('.conv-move-picker-close')
    );
    first?.focus();
  }

  #closeMovePicker() {
    const trigger = this._movePickerTrigger;
    const active = /** @type {HTMLElement|null} */ (document.activeElement);
    const focusWasInPicker = Boolean(active && this.contains(active) && active.closest('.conv-move-picker'));
    this._movePickerTrigger = null;
    this._movePickerConvId = '';
    this._movePickerFolders = [];
    this._movePickerLoading = false;
    if (focusWasInPicker && trigger?.isConnected) trigger.focus();
  }

  /** @param {KeyboardEvent} e */
  #handleMovePickerKeydown(e) {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      this.#closeMovePicker();
    }
  }

  /**
   * Move a session root into a folder ('' = top level). Store refreshes both
   * the flat listing and the session hierarchy on success; a failure shows a
   * toast and leaves the listing untouched.
   * @param {string} convId
   * @param {string} folder
   */
  async #moveConversationTo(convId, folder) {
    const currentFolder = this.store?.currentFolder ?? this._chatFolder ?? '';
    if (folder === currentFolder) return;
    const moved = await this.store?.moveConversation?.(convId, folder);
    if (moved) {
      this.#closeMovePicker();
    } else {
      showToast('Failed to move conversation');
    }
  }

  /** @param {string} convId */
  #handleUnarchive(convId) {
    this.store?.unarchiveConversation(convId);
  }

  /** @param {string} convId */
  async #handleDelete(convId) {
    if (!(await showConfirm('Permanently delete this conversation? This cannot be undone.'))) return;
    this.store?.deleteConversation(convId);
  }

  /**
   * @param {'idle' | 'busy' | 'waiting' | 'finished' | string} status
   */
  #renderStatusIndicator(status) {
    if (!status || status === 'idle') return nothing;
    if (status === 'busy') {
      return html`<span class="conv-status busy" title="Agent is busy" aria-label="Agent is busy"><span class="conv-status-spinner"></span></span>`;
    }
    if (status === 'waiting') {
      return html`<span class="conv-status waiting" title="Waiting on an answer" aria-label="Waiting on an answer">&#x25cf;</span>`;
    }
    if (status === 'finished') {
      return html`<span class="conv-status finished" title="Turn finished" aria-label="Turn finished">&#x2713;</span>`;
    }
    return nothing;
  }

  /** Close every open per-row session menu. */
  #closeConversationMenus() {
    for (const menu of Array.from(this.renderRoot.querySelectorAll('details.conv-menu[open]'))) {
      /** @type {HTMLDetailsElement} */ (menu).open = false;
    }
  }

  /** @param {Event} e */
  #handleConversationMenuToggle(e) {
    const menu = /** @type {HTMLDetailsElement} */ (e.currentTarget);
    if (!menu.open) return;
    for (const other of Array.from(this.renderRoot.querySelectorAll('details.conv-menu[open]'))) {
      if (other !== menu) /** @type {HTMLDetailsElement} */ (other).open = false;
    }
  }

  /** @param {KeyboardEvent} e */
  #handleConversationMenuKeydown(e) {
    if (e.key !== 'Escape') return;
    const menu = /** @type {HTMLDetailsElement} */ (e.currentTarget);
    menu.open = false;
    /** @type {HTMLElement|null} */ (menu.querySelector('summary'))?.focus();
    e.stopPropagation();
  }

  /** @param {MouseEvent} e */
  #handleDocumentClick(e) {
    const target = /** @type {Element|null} */ (e.target);
    if (target?.closest('conversation-list details.conv-menu')) return;
    this.#closeConversationMenus();
  }

  /**
   * Render a conversation item row in the sidebar list. Per-session actions
   * live in a kebab menu so the row keeps a single visible control as actions
   * accumulate (#1704).
   * @param {import("../lib/conversation-store.js").ConversationMeta | import("../lib/conversation-store.js").SystemConversationMeta} conv
   * @param {object}   [opts]
   * @param {boolean}  [opts.isActive]    - Whether this row is currently selected
   * @param {string}   [opts.extraClass]  - Additional CSS class ('archived', 'system')
   * @param {string}   [opts.actionTitle] - Menu label for the primary action
   * @param {function} [opts.onAction]    - Handler for the primary action
   * @param {string}   [opts.action2Title] - Menu label for the second action
   * @param {function} [opts.onAction2]   - Handler for the second action
   * @param {function} [opts.onRename]    - Rename handler (menu item)
   * @param {function} [opts.onPin]       - Pin handler (menu item, #2144)
   * @param {function} [opts.onUnpin]     - Unpin handler (menu item, #2144)
   * @param {function} [opts.onDblClick]  - Double-click handler on the title span
   * @param {function} [opts.onMove]      - Move-to-folder handler (root rows, #1277)
   * @param {string}   [opts.moveTitle]   - Move menu label
   * @param {boolean}  [opts.draggable]   - Root row can be dragged onto a folder (#1277)
   * @param {function} [opts.onDragStart] - Drag start handler (root rows)
   * @param {function} [opts.onDragEnd]   - Drag end handler (root rows)
   * @param {string}   [opts.badge]       - Optional badge text shown after title
   * @param {string}   [opts.titleSuffix] - Extra text appended to the title attr
   */
  #renderConversationItem(conv, opts = {}) {
    const classes = ['conv-item'];
    if (opts.extraClass) classes.push(opts.extraClass);
    if (opts.isActive) classes.push('active');

    const status = this.store?.getConversationStatus?.(conv.conv_id) || (/** @type {any} */ (conv).status) || 'idle';
    if (status && status !== 'idle') {
      classes.push(`status-${status}`);
    }

    let titleSuffix = opts.titleSuffix || '';
    if (status && status !== 'idle') {
      const statusLabel = STATUS_TITLE_LABELS[status] || status;
      titleSuffix = titleSuffix ? `${titleSuffix}, ${statusLabel}` : statusLabel;
    }
    const titleAttr = titleSuffix ? `${conv.title} (${titleSuffix})` : conv.title;

    /** @type {Array<{label: string, run: (e: MouseEvent) => void}>} */
    const menuItems = [];
    // Pinning is a session-level action (#2144). The menu label flips between
    // pin and unpin depending on which section rendered the row.
    if (opts.onPin) {
      menuItems.push({ label: 'Pin to top', run: () => opts.onPin(conv.conv_id) });
    }
    if (opts.onUnpin) {
      menuItems.push({ label: 'Unpin from top', run: () => opts.onUnpin(conv.conv_id) });
    }
    if (opts.onRename) {
      menuItems.push({ label: 'Rename…', run: () => opts.onRename(conv.conv_id) });
    }
    if (opts.onMove) {
      menuItems.push({
        label: opts.moveTitle || 'Move to folder…',
        run: (/** @type {MouseEvent} */ e) => {
          const trigger = /** @type {HTMLElement|null} */ (
            /** @type {Element} */ (e.currentTarget).closest('details')?.querySelector('summary')
          );
          opts.onMove(conv.conv_id, trigger);
        },
      });
    }
    if (opts.onAction) {
      menuItems.push({ label: opts.actionTitle || 'Action', run: () => opts.onAction(conv.conv_id) });
    }
    if (opts.onAction2) {
      menuItems.push({ label: opts.action2Title || 'Action', run: () => opts.onAction2(conv.conv_id) });
    }

    return html`
      <div
        class=${classes.join(' ')}
        tabindex="0"
        draggable=${opts.draggable ? 'true' : nothing}
        aria-label=${`Open conversation ${conv.title}`}
        @click=${(/** @type {MouseEvent} */ e) => this.#handleConversationClick(e, conv.conv_id)}
        @auxclick=${(/** @type {MouseEvent} */ e) => this.#handleConversationAuxClick(e, conv.conv_id)}
        @keydown=${activateOnEnterOrSpace(() => this.#handleSelect(conv.conv_id))}
        @dragstart=${opts.onDragStart || nothing}
        @dragend=${opts.onDragEnd || nothing}
        title=${titleAttr}
      >
        <span
          class="conv-title"
          @dblclick=${opts.onDblClick || nothing}
        >${conv.title}</span>
        ${opts.badge ? html`<span class="conv-type-badge">${opts.badge}</span>` : nothing}
        ${this.#renderStatusIndicator(status)}
        ${menuItems.length > 0 ? html`
          <details
            class="conv-menu"
            @toggle=${this.#handleConversationMenuToggle}
            @keydown=${this.#handleConversationMenuKeydown}
          >
            <summary
              class="conv-menu-btn"
              aria-haspopup="menu"
              aria-label="Session actions"
              title="Session actions"
              @click=${(/** @type {MouseEvent} */ e) => e.stopPropagation()}
              @keydown=${(/** @type {KeyboardEvent} */ e) => e.stopPropagation()}
            >\u22ee</summary>
            <div class="conv-menu-items" role="menu">
              ${menuItems.map((item) => html`
                <button
                  type="button"
                  role="menuitem"
                  class="conv-menu-item"
                  @click=${(/** @type {MouseEvent} */ e) => {
                    e.stopPropagation();
                    const target = /** @type {Element} */ (e.currentTarget);
                    const menu = /** @type {HTMLDetailsElement|null} */ (target.closest('details'));
                    if (menu) menu.open = false;
                    item.run(e);
                  }}
                >${item.label}</button>
              `)}
            </div>
          </details>
        ` : nothing}
      </div>
    `;
  }

  /**
   * Group a flat conversation list into sessions (root plus delegated
   * subagent children) for the sidebar hierarchy (#1115). Fallback for
   * servers without `GET /api/sessions`.
   * @param {Array} convs
   * @returns {Array}
   */
  #groupSessions(convs) {
    const groups = new Map();
    const order = [];
    for (const c of convs || []) {
      const convId = c?.conv_id || '';
      const rootId = parentConvIdOf(convId) || convId;
      if (!groups.has(rootId)) {
        groups.set(rootId, []);
        order.push(rootId);
      }
      groups.get(rootId).push(c);
    }
    const sessions = order.map((rootId) => {
      const members = groups.get(rootId) || [];
      const root = members.find((c) => c?.conv_id === rootId) || members[0];
      const children = members.filter((c) => c?.conv_id && c.conv_id !== rootId);
      const conversations = children.length > 0 ? [root, ...children] : [root];
      const updatedAts = members.map((c) => c?.updated_at || '').sort();
      const updatedAt = updatedAts.length > 0 ? updatedAts[updatedAts.length - 1] : '';
      return {
        session_id: rootId,
        title: root?.title || '',
        updated_at: updatedAt,
        conversations,
      };
    });
    sessions.sort((a, b) => (a.updated_at < b.updated_at ? 1 : -1));
    return sessions;
  }

  /**
   * Render the active conversation list as session groups: one parent row per
   * session. Archived / system sections keep their flat render. Prefers the
   * server-grouped sessions from `GET /api/sessions` (#1115); client-side
   * grouping of the flat list is the fallback for servers without the endpoint.
   * Subagent rows are not listed here (#2013); #2033 shows them from the
   * conversation control bar.
   * @returns {import('lit').TemplateResult | typeof nothing}
   */
  #renderSessionGroups() {
    const groups = this.#sessionGroups();
    if (groups.length === 0) return nothing;
    return html`
      ${groups.map((g) => html`<div class="conv-session">${this.#renderSessionGroup(g)}</div>`)}
    `;
  }

  /**
   * Render one session group as its parent row alone. A session's subagent
   * children stay in the grouped data but no longer render in the sidebar
   * (#2013; #2033 replaces their listing in the conversation control bar).
   * @param {object} g
   * @param {{pinned?: boolean}} [opts]
   * @returns {import('lit').TemplateResult}
   */
  #renderSessionGroup(g, { pinned = false } = {}) {
    const parent = (g.conversations || [])[0];
    const parentOpts = {
      isActive: parent?.conv_id === this.#activeId,
      // #2339 — specialist workbenches badge their profile name so the
      // sidebar can tell them apart from ordinary chats.
      badge: parent?.agent_profile || '',
      actionTitle: 'Archive conversation',
      onAction: (id) => this.#handleArchive(id),
      action2Title: 'Regenerate title',
      onAction2: (id) => this.#handleRetitle(id),
      onRename: () => this.#handleRename(parent.conv_id, parent.title),
      onDblClick: (/** @type {Event} */ e) => { e.stopPropagation(); this.#handleRename(parent.conv_id, parent.title); },
      // #2144 — pinned rows unpin; every other root row can be pinned.
      ...(pinned
        ? { onUnpin: (/** @type {string} */ id) => { void this.#handleUnpin(id); } }
        : { onPin: (/** @type {string} */ id) => { void this.#handlePin(id); } }),
      // #1277 — root rows are the only move sources.
      onMove: (/** @type {string} */ id, /** @type {HTMLElement} */ trigger) => {
        void this.#openMovePicker(id, trigger);
      },
      moveTitle: 'Move to folder\u2026',
      draggable: true,
      onDragStart: (/** @type {DragEvent} */ e) => this.#handleDragStart(e, parent.conv_id),
      onDragEnd: () => this.#resetDragState(),
    };
    return this.#renderConversationItem(parent, parentOpts);
  }

  /** Global pinned sessions above the folder tree (#2144). */
  #renderPinnedSection() {
    const groups = this.store?.pinnedSessions || [];
    if (groups.length === 0 || this._chatSection !== '') return nothing;
    return html`
      <div class="conv-pinned" aria-label="Pinned sessions">
        <div class="conv-pinned-heading">Pinned</div>
        ${groups.map((g) => html`
          <div class="conv-session">${this.#renderSessionGroup(g, { pinned: true })}</div>
        `)}
      </div>
    `;
  }

  /**
   * Navigate the chat sidebar to a section and folder. The store clears the
   * previous folder's rows and flags the section loading before its fetch
   * (#2321), so stale contents are never presented as the new folder's.
   * @param {string} section — '' (active), '_archived', '_system'
   * @param {string} folder — folder path within the section
   */
  #navigateChatFolder(section, folder) {
    this._chatSection = section;
    this._chatFolder = folder;
    this.store?.navigateToFolder?.(section, folder);
  }

  /**
   * Conversation rows and folders for the active sidebar section, read from
   * the store. The section is local navigation state; its data is not
   * mirrored (#1408).
   * @returns {{conversations: Array, folders: Array}}
   */
  #sectionLists() {
    const store = this.store;
    if (this._chatSection === '_archived') {
      return { conversations: store?.archivedConversations || [], folders: store?.archivedFolders || [] };
    }
    if (this._chatSection === '_system') {
      return { conversations: store?.systemConversations || [], folders: store?.systemFolders || [] };
    }
    return { conversations: store?.conversations || [], folders: store?.folders || [] };
  }

  /**
   * Whether the active section has nothing to render. The active section also
   * renders from the session hierarchy (#1115), so a populated hierarchy is
   * not an empty list even when the flat listing is.
   * @param {{conversations: Array, folders: Array}} lists
   */
  #sectionEmpty({ conversations, folders }) {
    if (conversations.length > 0 || folders.length > 0) return false;
    if (this._chatSection !== '') return true;
    // A Temporary group (#2799) is content: the empty-state placeholder must
    // not render above it.
    if ((this.store?.ephemeralConversations || []).length > 0) return false;
    return (this.store?.sessions || []).length === 0 && (this.store?.pinnedSessions || []).length === 0;
  }

  /**
   * Whether the active section is waiting on a folder-navigation fetch
   * (#2321). The active section renders from two listings (flat list and
   * session hierarchy), so either one in flight keeps the indicator up until
   * both resolve. Same-folder background refreshes never set the flag.
   * @returns {boolean}
   */
  get #sectionLoading() {
    const store = this.store;
    if (!store) return false;
    if (this._chatSection === '_archived') return Boolean(store.archivedLoading);
    if (this._chatSection === '_system') return Boolean(store.systemLoading);
    return Boolean(store.conversationsLoading || store.sessionsLoading);
  }

  /**
   * The active section's listing failure text (#1415): '' while healthy or
   * when stale data still renders, otherwise the store's recorded error for
   * whichever listing feeds this section. A failed refresh keeps the previous
   * rows; only an error with nothing to render is shown.
   * @param {{conversations: Array, folders: Array}} lists
   */
  #sectionError({ conversations, folders }) {
    if (!this.#sectionEmpty({ conversations, folders })) return '';
    const store = this.store;
    if (this._chatSection === '_archived') return store?.archivedConversationsError || '';
    if (this._chatSection === '_system') return store?.systemConversationsError || '';
    // The active section renders from sessions when non-empty, else the flat
    // list; either listing's failure is worth showing when nothing renders.
    return (store?.conversationsError || '') || (store?.sessionsError || '');
  }

  /**
   * The empty-listing placeholder, or the error node that replaces it when a
   * listing failed with nothing to render (#1415). While a folder navigation
   * is in flight (#2321) the loading indicator replaces both, so the cleared
   * section never flashes "No conversations".
   * @param {{conversations: Array, folders: Array}} lists
   */
  #renderEmptyOrError({ conversations, folders }) {
    if (this.#sectionLoading) {
      return html`<p class="conv-list-loading" role="status"><span class="conv-status-spinner" aria-hidden="true"></span> Loading…</p>`;
    }
    const error = this.#sectionError({ conversations, folders });
    if (error) {
      return html`<p class="conv-list-error" role="alert">${error}</p>`;
    }
    if (this.#sectionEmpty({ conversations, folders })) {
      return html`<p style="padding: 0.5rem 0.75rem; color: var(--pico-muted-color); font-size: 0.85rem;">No conversations</p>`;
    }
    return nothing;
  }

  render() {
    const currentFolder = this.store?.currentFolder ?? this._chatFolder ?? '';
    // The active section's rows and folders, read from the store (#1408).
    const { conversations, folders } = this.#sectionLists();

    return html`
      <div class="conv-list" aria-busy=${this.#sectionLoading ? 'true' : 'false'}>
        ${this.#renderSearchBox()}
        ${this._searchQuery.trim() ? this.#renderSearchResults() : html`
        ${this.#renderEphemeralSection()}
        ${this.#renderPinnedSection()}
        ${this.#renderChatBreadcrumbs()}
        ${folders.map(f => {
          const isVirtual = ('virtual' in f && f.virtual) || f.path === '_archived' || f.path === '_system' || this._chatSection !== '';
          const openFolder = () => {
            if (f.path === '_archived') {
              this.#navigateChatFolder('_archived', '');
            } else if (f.path === '_system') {
              this.#navigateChatFolder('_system', '');
            } else {
              this.#navigateChatFolder(this._chatSection, f.path);
            }
          };
          return html`
            <div class="conv-item wiki-item wiki-folder-item${!isVirtual && this._dropTarget === f.path ? ' drop-target' : ''}"
              tabindex="0"
              aria-label=${`Open folder ${f.name}`}
              @click=${openFolder}
              @keydown=${activateOnEnterOrSpace(openFolder)}
              @dragover=${!isVirtual ? (/** @type {DragEvent} */ e) => this.#handleDragOver(e, f.path) : nothing}
              @dragleave=${!isVirtual ? (/** @type {DragEvent} */ e) => this.#handleDragLeave(e) : nothing}
              @drop=${!isVirtual ? (/** @type {DragEvent} */ e) => this.#handleDrop(e, f.path) : nothing}
              title=${f.path}>
              <span class="conv-title">\u{1F4C1} ${f.name}</span>
              ${!isVirtual ? html`
                <details
                  class="conv-menu"
                  @toggle=${this.#handleConversationMenuToggle}
                  @keydown=${this.#handleConversationMenuKeydown}
                >
                  <summary
                    class="conv-menu-btn"
                    aria-haspopup="menu"
                    aria-label="Folder actions"
                    title="Folder actions"
                    @click=${(/** @type {MouseEvent} */ e) => e.stopPropagation()}
                    @keydown=${(/** @type {KeyboardEvent} */ e) => e.stopPropagation()}
                  >\u22ee</summary>
                  <div class="conv-menu-items" role="menu">
                    <button
                      type="button"
                      role="menuitem"
                      class="conv-menu-item"
                      @click=${(/** @type {MouseEvent} */ e) => {
                        e.stopPropagation();
                        const target = /** @type {Element} */ (e.currentTarget);
                        const menu = /** @type {HTMLDetailsElement|null} */ (target.closest('details'));
                        if (menu) menu.open = false;
                        this.#renameChatFolder(f.path, f.name);
                      }}
                    >Rename\u2026</button>
                    <button
                      type="button"
                      role="menuitem"
                      class="conv-menu-item"
                      @click=${(/** @type {MouseEvent} */ e) => {
                        e.stopPropagation();
                        const target = /** @type {Element} */ (e.currentTarget);
                        const menu = /** @type {HTMLDetailsElement|null} */ (target.closest('details'));
                        if (menu) menu.open = false;
                        this.#deleteChatFolder(f.path);
                      }}
                    >Delete folder</button>
                  </div>
                </details>
              ` : nothing}
            </div>
          `;
        })}
        ${this.#renderEmptyOrError({ conversations, folders })}
        ${this._chatSection === '_archived'
          ? conversations.map(c => this.#renderConversationItem(c, {
              extraClass: 'archived',
              actionTitle: 'Unarchive conversation',
              onAction: (id) => this.#handleUnarchive(id),
              action2Title: 'Delete conversation permanently',
              onAction2: (id) => this.#handleDelete(id),
            }))
          : this._chatSection === '_system'
            ? conversations.map(c => this.#renderConversationItem(c, {
                isActive: c.conv_id === this.#activeId,
                extraClass: 'system',
                badge: 'conv_type' in c ? c.conv_type : '',
                titleSuffix: 'conv_type' in c ? c.conv_type : '',
              }))
            : this.#renderSessionGroups()
        }
        `}
      </div>
      ${this.active && this._chatSection === '' && !this._searchQuery.trim() ? html`
        <div class="vault-action-btns">
          ${this.#renderNewSessionMenuTrigger()}
          <button class="wiki-new-folder-btn outline" @click=${() => this.#createChatFolder()} aria-label="New chat folder">+ Folder</button>
        </div>
      ` : nothing}
      ${this._movePickerConvId ? html`
        <div class="conv-move-picker-backdrop"
          @click=${(/** @type {MouseEvent} */ e) => { if (e.target === e.currentTarget) this.#closeMovePicker(); }}>
          <div class="conv-move-picker" role="dialog" aria-modal="true" aria-label="Move conversation"
            @keydown=${(/** @type {KeyboardEvent} */ e) => this.#handleMovePickerKeydown(e)}>
            <div class="conv-move-picker-header">
              <span>Move to\u2026</span>
              <button type="button" class="conv-move-picker-close dc-overlay-close-x"
                @click=${() => this.#closeMovePicker()} title="Close" aria-label="Close move dialog">\u00d7</button>
            </div>
            ${this._movePickerLoading
              ? html`<p class="conv-move-picker-empty">Loading folders\u2026</p>`
              : html`
                <button type="button" class="conv-move-option"
                  ?disabled=${currentFolder === ''}
                  @click=${() => this.#moveConversationTo(this._movePickerConvId, '')}>
                  Top level${currentFolder === '' ? ' (current)' : ''}
                </button>
                ${this._movePickerFolders.map((path) => html`
                  <button type="button" class="conv-move-option" title=${path}
                    ?disabled=${path === currentFolder}
                    @click=${() => this.#moveConversationTo(this._movePickerConvId, path)}>
                    ${path}${path === currentFolder ? ' (current)' : ''}
                  </button>
                `)}
                ${this._movePickerFolders.length === 0
                  ? html`<p class="conv-move-picker-empty">No folders yet. Create one with + Folder.</p>`
                  : nothing}
              `}
          </div>
        </div>
      ` : nothing}
    `;
  }
}

customElements.define('conversation-list', ConversationList);

/**
 * DecafClaw Web Gateway — application entry point.
 *
 * Instantiates services, wires up components, manages auth state.
 */

import { AuthClient, bootstrapFragmentToken } from './lib/auth-client.js';
import { getSessionToken } from './lib/api.js';
import { WebSocketClient } from './lib/websocket-client.js';
import { ConnectionOverlay } from './lib/connection-overlay.js';
import { ConversationStore } from './lib/conversation-store.js';
import { getConvFromUrl } from './lib/conversation-url.js';
import { clearPanel, getOpenPanel, getPanel, hideSiblingPanels, setPanel } from './lib/panel-url.js';
import { MESSAGE_TYPES, KNOWN_MESSAGE_TYPES } from './lib/message-types.js';
import { SIDE_EFFECT_COMMANDS } from './lib/constants.js';
import { load as loadBookmarks } from './lib/bookmarks-store.js';
import { handleConversationLinkClick } from './lib/conversation-links.js';
import { setupResizeHandle } from './lib/utils.js';
import { isMobileKeyboardDevice, shouldFocusChatInput } from './lib/chat-focus.js';
import { isVisorToggleShortcut } from './lib/visor-state.js';
import { applyPageTitle } from './lib/page-title.js';
import { updateFaviconBadge } from './lib/favicon-badge.js';
import { showToast } from './lib/toast.js';
import {
  setActiveConv,
  applyEvent,
  resummon,
} from './lib/canvas-state.js';
import {
  openVaultTab, openFileTab, closeVaultTab, closeFileTab, requestEdit,
  restoreClientTabs, setActiveConv as rightSetActiveConv,
} from './lib/right-tabs.js';
import {
  setActiveConv as stickySetActiveConv,
  applyEvent as stickyApplyEvent,
} from './lib/sticky-state.js';

// Import components (registers custom elements)
import './components/login-view.js';
import './components/conversation-sidebar.js';
import './components/conversation-controls.js';
import './components/chat-view.js';
import './components/chat-message.js';
import './components/chat-input.js';
import './components/theme-toggle.js';
import './components/wiki-page.js';
import './components/file-page.js';
import './components/config-panel.js';
import './components/schedule-page.js';
import './components/calendar-page.js';
import './components/copy-conversation-menu.js';
import './components/chat-controls.js';
import './components/side-question-drawer.js';
import './components/aside-tray.js';
import './components/visor-terminal.js';

// -- Services -----------------------------------------------------------------

// Frame-token bootstrap runs before any request or WebSocket connect (#2781):
// the extension panel passes its dfc_ token as a #token= fragment, which is
// parked in sessionStorage (framed contexts only) and stripped from the URL.
bootstrapFragmentToken();

const auth = new AuthClient();

/** @returns {string} */
function getWsUrl() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  // Browsers cannot set headers on a WebSocket handshake, so the framed UI's
  // token rides as ?token= — the same convention /ws/browser uses (#2781).
  const token = getSessionToken();
  const query = token ? `?token=${encodeURIComponent(token)}` : '';
  return `${proto}//${location.host}/ws/chat${query}`;
}

const ws = new WebSocketClient(getWsUrl());
const store = new ConversationStore(ws);

// Browser tab title: selected session + its activity state, so several open
// tabs are distinguishable and a pending approval or running turn is visible
// from another tab (#1503). `change` fires for selection, listing refreshes,
// renames, and turn-status transitions — every input the title reads.
function syncPageTitle() {
  applyPageTitle(
    store.currentConversationTitle,
    store.getConversationStatus(store.currentConvId || ''),
  );
}
store.addEventListener('change', syncPageTitle);
syncPageTitle();

// Tab favicon: mirrors the selected conversation's activity, like the title,
// so several open tabs each show their own turn's state instead of one tab's
// background work lighting up every other tab (#1288, revised after multi-tab
// use). The helper no-ops on unchanged status and restores the default icons
// when the selected conversation is idle.
function syncFavicon() {
  updateFaviconBadge(store.getConversationStatus(store.currentConvId || ''));
}
store.addEventListener('change', syncFavicon);
syncFavicon();

// -- DOM references -----------------------------------------------------------

const loginView = /** @type {import('./components/login-view.js').LoginView} */ (
  document.querySelector('login-view')
);
const chatLayout = document.getElementById('chat-layout');
const sidebar = /** @type {any} */ (document.querySelector('conversation-sidebar'));
const chatView = /** @type {any} */ (document.querySelector('chat-view'));
const chatInput = /** @type {any} */ (document.querySelector('chat-input'));
const visorTerminal = /** @type {any} */ (document.querySelector('visor-terminal'));

// -- Wire services to components ----------------------------------------------

if (loginView) loginView.authClient = auth;
if (sidebar) { sidebar.store = store; sidebar.authClient = auth; }
// <conversation-controls> lives in #chat-layout outside the sidebar so the
// mobile sheet's transform can never trap its dialogs (#2608); it takes the
// same store the sidebar forwards.
const conversationControls = /** @type {any} */ (document.querySelector('conversation-controls'));
if (conversationControls) conversationControls.store = store;
if (chatView) chatView.store = store;
const chatControls = /** @type {any} */ (document.querySelector('chat-controls'));
if (chatControls) chatControls.store = store;
const modelCatalog = /** @type {any} */ (document.querySelector('model-catalog'));
if (modelCatalog) modelCatalog.store = store;
if (chatInput) chatInput.store = store;
// Update chat-input disabled/busy state from store, auto-focus when ready
let wasBusy = false;
let lastConvId = null;
store.addEventListener('change', () => {
  const cur = store.currentConvId || null;
  const convChanged = cur !== lastConvId;
  if (chatInput) {
    chatInput.busy = store.isBusy;
    chatInput.disabled = store.isReadOnly;
    chatInput.convId = store.currentConvId || '';
    chatInput.placeholder = store.isReadOnly ? 'Read-only conversation' : 'Type a message...';
    chatInput.commands = store.commands;
    // `change` fires on every WebSocket message, so the focus decision has to
    // name the transitions it cares about — see lib/chat-focus.js. On mobile
    // the composer never takes focus on its own: the soft keyboard would
    // cover the transcript, so the user taps the field first.
    const focusOpts = {
      readOnly: store.isReadOnly,
      convChanged: convChanged && !!cur,
      turnFinished: wasBusy && !store.isBusy,
      chatInputEl: chatInput,
      isMobile: isMobileKeyboardDevice(),
    };
    if (shouldFocusChatInput(focusOpts)) {
      // Re-check after layout: an in-flight click may land focus elsewhere
      // between the store event and the frame.
      requestAnimationFrame(() => {
        if (shouldFocusChatInput(focusOpts)) chatInput.focus();
      });
    }
    wasBusy = store.isBusy;
  }
  if (convChanged) {
    lastConvId = cur;
    setActiveConv(cur);
    stickySetActiveConv(cur);
    // Client tabs are per conversation (#2743): select the new conversation's
    // tab list so its tabs load and the previous conversation's leave the
    // column.
    rightSetActiveConv(cur);
  }
});

// Handle send events from chat-input
document.addEventListener('send', (e) => {
  const detail = /** @type {CustomEvent} */ (e).detail;
  if (detail?.text || detail?.attachments?.length) {
    store.sendMessage(detail.text || '', detail.attachments || []);
  }
});

// "Talk to Moka" dispatch from the Mise en Place inspector (#2515): the
// panel hands a section/fault payload to the agent — switch to the user's
// Home/Lobby conversation and send it there, so the reading lands in the
// conversation where it is durable.
document.addEventListener('talk-to-moka', (e) => {
  const text = /** @type {CustomEvent} */ (e).detail?.text;
  if (!text?.trim()) return;
  void store.sendToHome(text).then((convId) => {
    if (!convId) showToast('Could not open the Home conversation to ask the agent.');
  });
});

// Handle stop events from chat-input
document.addEventListener('stop', () => store.cancelTurn());
// Handle model changes from chat-controls
document.addEventListener('set-model', (e) => {
  const { model } = /** @type {CustomEvent} */ (e).detail;
  if (model && store) store.setModel(model);
});

// Conversation actions menu (issue #1192): canvas resummon / terminal picked
// from the composer's conversation-actions menu. Context and side-question
// have their own document-level listeners (context: conversation-controls,
// side-question: app.js setupSideQuestion).
document.addEventListener('conversation-action', (e) => {
  const { action } = /** @type {CustomEvent} */ (e).detail;
  if (action === 'canvas') {
    resummon();
  } else if (action === 'terminal') {
    store.sendMessage?.(SIDE_EFFECT_COMMANDS.TERMINAL);
  }
});

// Drop files anywhere in the chat area → forward to chat-input
const chatMain = document.getElementById('chat-main');
if (chatMain) {
  chatMain.addEventListener('dragover', (e) => {
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  chatMain.addEventListener('drop', (e) => {
    e.preventDefault();
    if (e.dataTransfer?.files?.length && chatInput) {
      chatInput.addFiles(e.dataTransfer.files);
    }
  });
}

// Keyboard shortcuts
document.addEventListener('keydown', (e) => {
  const mod = e.metaKey || e.ctrlKey;
  if (isVisorToggleShortcut(e)) {
    // Global visor toggle (Ctrl+` / F12, issue #2172). Checked first: the
    // pane is a drop-down console, so the shortcut must work no matter which
    // element holds focus (including the terminal itself).
    e.preventDefault();
    visorTerminal?.toggle();
  } else if (mod && e.key === 'k') {
    e.preventDefault();
    store.createConversation();
  } else if (mod && e.key === '/') {
    e.preventDefault();
    chatInput?.focus();
  }
});

// -- Right-column tabs (Vault / File) and #wiki-main panels -----------------
//
// Vault pages and workspace files are client-owned tabs in the shared right
// column (#canvas-main — see components/canvas-panel.js and
// lib/right-tabs.js). The tabs are per conversation (#2743): each
// conversation keeps its own open list and active tab, so switching
// conversations swaps in that conversation's tabs. The open list and active
// tab persist in localStorage under `right-panel-tabs.<convId>` and are
// restored when the conversation is selected (#2572 persists them); saved
// width is a separate child. Opening a tab is never undone by a
// left-sidebar section switch (#2514). #wiki-main remains the host for
// config, schedule, and calendar only; those three stay mutually exclusive
// as before.

const wikiMainEl = document.getElementById('wiki-main');
const wikiResizeHandle = document.getElementById('wiki-resize-handle');
const configPanelEl = /** @type {any} */ (document.querySelector('#wiki-main config-panel'));
const schedulePageEl = /** @type {any} */ (document.querySelector('#wiki-main schedule-page'));
const calendarPageEl = /** @type {any} */ (document.querySelector('#wiki-main calendar-page'));

// Panel registry for hideSiblingPanels: each entry resets its content prop
// when hidden so a later re-open starts clean. The config panel has no URL
// state and nothing to reset.
const sidePanels = {
  schedule: { el: schedulePageEl, reset: () => { if (schedulePageEl) schedulePageEl.name = ''; } },
  calendar: { el: calendarPageEl, reset: () => { if (calendarPageEl) calendarPageEl.eventId = ''; } },
  config: { el: configPanelEl },
};

/** Show a wiki page as a tab in the right column.
 * @param {string} page vault-relative page path (extensionless)
 * @param {{replace?: boolean, switchSidebar?: boolean}} [opts]
 *   `switchSidebar: false` keeps the sidebar tab where it is — used for
 *   opens from the Tags tab so the highlight stays visible (#949).
 */
function showWikiPage(page, { replace = false, switchSidebar = true } = {}) {
  openVaultTab(page);
  // Opening a page expands the column when it was collapsed.
  resummon();
  // Switch sidebar to wiki tab and navigate to page's folder — unless the
  // open came from the Tags tab, which keeps the sidebar where it is (#949).
  if (sidebar) {
    if (switchSidebar) {
      sidebar.switchToWiki();
      sidebar.navigateToPageFolder(page);
    } else {
      sidebar.setOpenPage(page);
    }
  }
  // Update URL for bookmarking — push history so back button works.
  setPanel('wiki', page, { replace });
}

/** Get the currently open wiki page name, or null if none.
 * @type {() => string | null} */
// @ts-ignore — global function accessed from conversation-store.js
window.getOpenWikiPage = function() {
  return getPanel('wiki');
};

/** Close a vault tab: unmount it, clear its URL param, drop the sidebar
 * highlight. Used by the page's × button and the tab-strip × alike.
 * @param {string} page */
function closeVaultTabFor(page) {
  if (!page) return;
  closeVaultTab(page);
  if (getPanel('wiki') === page) clearPanel('wiki');
  if (sidebar) sidebar.clearOpenPage();
}

// Kind inference mirrors backend detect_kind's extension-based fast path
// (src/decafclaw/web/workspace_paths.py). Keep both lists in sync.
const TEXT_EXTS = new Set([
  '.md', '.py', '.json', '.yaml', '.yml', '.sh',
  '.js', '.ts', '.css', '.html', '.txt',
  '.toml', '.ini', '.cfg', '.conf', '.log', '.csv', '.sql',
]);
const IMAGE_EXTS = new Set([
  '.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.bmp', '.ico',
]);

/** Infer kind from extension (mirrors backend detect_kind fast path). */
function inferFileKindFromPath(path) {
  const lower = String(path || '').toLowerCase();
  const dotIdx = lower.lastIndexOf('.');
  if (dotIdx < 0) return 'text'; // no extension → assume text
  const ext = lower.slice(dotIdx);
  if (IMAGE_EXTS.has(ext)) return 'image';
  if (TEXT_EXTS.has(ext)) return 'text';
  return 'binary';
}

/**
 * Show a workspace file as a tab in the right column.
 * @param {{path: string, kind?: string, readonly?: boolean}} detail
 * @param {{replace?: boolean}} [opts]
 */
function showFilePage(detail, { replace = false } = {}) {
  if (!detail?.path) return;
  // For rename-triggered file-open / popstate / init-from-?file=, kind may
  // be omitted. Infer kind from the path (extension) so a rename across
  // kinds (e.g. foo.txt → foo.png) picks the correct renderer. Readonly is
  // per-tab: omitted keeps the open tab's current value.
  openFileTab({
    path: detail.path,
    kind: detail.kind != null ? detail.kind : inferFileKindFromPath(detail.path),
    readonly: detail.readonly,
  });
  // Opening a file expands the column when it was collapsed.
  resummon();
  // Sync sidebar tab + file highlight
  if (sidebar) {
    sidebar.navigateToFileFolder(detail.path);
  }
  // Update URL for bookmarking
  setPanel('file', detail.path, { replace });
}

/** Close a file tab: unmount it, clear its URL param, drop the sidebar
 * highlight. @param {string} path */
function closeFileTabFor(path) {
  if (!path) return;
  closeFileTab(path);
  if (getPanel('file') === path) clearPanel('file');
  if (sidebar) sidebar.clearOpenFile();
}

/** Show the config panel in the #wiki-main area. */
function showConfigPanel() {
  // Mutual exclusion: config replaces any open schedule/calendar page.
  hideSiblingPanels(sidePanels, 'config');
  if (sidebar) sidebar.clearOpenSchedule();
  configPanelEl?.classList.remove('hidden');
  wikiMainEl?.classList.remove('hidden');
  wikiResizeHandle?.classList.remove('hidden');
}

/** Show a schedule in the #wiki-main area. */
function showSchedulePage(name, { replace = false } = {}) {
  if (!schedulePageEl) return;
  if (schedulePageEl.name === name && !schedulePageEl.classList.contains('hidden')) {
    return; // already showing this schedule
  }
  schedulePageEl.name = name;
  schedulePageEl.classList.remove('hidden');
  // Mutual exclusion: close any open config-panel / calendar-page.
  hideSiblingPanels(sidePanels, 'schedule');
  if (sidebar) sidebar.clearOpenSchedule();
  wikiMainEl?.classList.remove('hidden');
  wikiResizeHandle?.classList.remove('hidden');
  if (sidebar) sidebar.setOpenSchedule(name);
  // Update URL for bookmarking
  setPanel('schedule', name, { replace });
}

/** Hide the schedule page. */
function hideSchedulePage() {
  schedulePageEl?.classList.add('hidden');
  if (schedulePageEl) schedulePageEl.name = '';
  if (sidebar) sidebar.clearOpenSchedule();
  clearPanel('schedule');
  // If nothing else is visible in #wiki-main, hide it entirely.
  const configVisible = configPanelEl && !configPanelEl.classList.contains('hidden');
  const calendarVisible = calendarPageEl && !calendarPageEl.classList.contains('hidden');
  if (!configVisible && !calendarVisible) {
    wikiMainEl?.classList.add('hidden');
    wikiResizeHandle?.classList.add('hidden');
  }
}

/** Show the calendar editor/page in the #wiki-main area. */
function showCalendarPage(eventId = '') {
  if (!calendarPageEl) return;
  calendarPageEl.eventId = eventId;
  calendarPageEl.classList.remove('hidden');
  hideSiblingPanels(sidePanels, 'calendar');
  if (sidebar) sidebar.clearOpenSchedule();
  wikiMainEl?.classList.remove('hidden');
  wikiResizeHandle?.classList.remove('hidden');
}

/** Hide the calendar page. */
function hideCalendarPage() {
  calendarPageEl?.classList.add('hidden');
  if (calendarPageEl) calendarPageEl.eventId = '';
  const configVisible = configPanelEl && !configPanelEl.classList.contains('hidden');
  const scheduleVisible = schedulePageEl && !schedulePageEl.classList.contains('hidden');
  if (!configVisible && !scheduleVisible) {
    wikiMainEl?.classList.add('hidden');
    wikiResizeHandle?.classList.add('hidden');
  }
}

/** Hide the config panel and the #wiki-main area. */
function hideConfigPanel() {
  configPanelEl?.classList.add('hidden');
  const scheduleVisible = schedulePageEl && !schedulePageEl.classList.contains('hidden');
  const calendarVisible = calendarPageEl && !calendarPageEl.classList.contains('hidden');
  if (!scheduleVisible && !calendarVisible) {
    wikiMainEl?.classList.add('hidden');
    wikiResizeHandle?.classList.add('hidden');
  }
}

// Intercept clicks on conversation links to vault pages, workspace files,
// and other conversations so they open in the current session. Modified
// clicks fall through to the link href (new tab).
document.addEventListener('click', (e) => {
  handleConversationLinkClick(e, {
    showWikiPage,
    showFilePage: (path) => showFilePage({ path }),
    showConversation: (convId) => store.selectConversation(convId),
  });
});

// Open wiki page from sidebar wiki tab
document.addEventListener('wiki-open', (e) => {
  const detail = /** @type {CustomEvent} */ (e).detail;
  const page = detail?.page;
  if (page) {
    // A rename moves the file server-side: close the tab on the old path so
    // the rename replaces it instead of leaving a stale tab behind.
    if (detail?.renamedFrom && detail.renamedFrom !== page) closeVaultTab(detail.renamedFrom);
    // Tags-row opens carry `fromTags` so the sidebar stays on the Tags tab
    // and the open-page highlight is visible where the user clicked (#949).
    showWikiPage(page, { switchSidebar: detail?.fromTags !== true });
    if (detail?.editing) {
      // Start editing once the tab's page is mounted (canvas-panel consumes).
      requestEdit(page);
    }
  }
});

// A bare-name open ([[Rust]]) resolves server-side to a canonical path
// (notes/Rust). Adopt it so both sidebar lists highlight the row (#949).
document.addEventListener('wiki-page-resolved', (e) => {
  const path = /** @type {CustomEvent} */ (e).detail?.path;
  if (path && sidebar) sidebar.setOpenPage(path);
});

// Navigate within the right column (wiki-page dispatches wiki-navigate)
document.addEventListener('wiki-navigate', (e) => {
  const page = /** @type {CustomEvent} */ (e).detail?.page;
  if (page) showWikiPage(page);
});

// Navigate sidebar to folder from editor breadcrumbs
document.addEventListener('wiki-navigate-folder', (e) => {
  const folder = /** @type {CustomEvent} */ (e).detail?.folder ?? '';
  if (sidebar) {
    sidebar.switchToWiki();
    sidebar.navigateToFolder(folder);
  }
});

// Close a vault tab: the page's × button and the tab-strip × both route here
// (the tab strip reuses the same events with a `page`/`path` detail).
document.addEventListener('wiki-close', (e) => {
  closeVaultTabFor(/** @type {CustomEvent} */ (e).detail?.page || null);
});

// Open a workspace file from the files-sidebar (or file-page rename)
document.addEventListener('file-open', (e) => {
  const detail = /** @type {CustomEvent} */ (e).detail;
  if (detail?.path) {
    // A rename moves the file server-side: close the tab on the old path.
    if (detail.renamedFrom && detail.renamedFrom !== detail.path) closeFileTab(detail.renamedFrom);
    showFilePage(detail);
  }
});

// Close a file tab: the file page's × button and the tab-strip × route here.
document.addEventListener('file-close', (e) => {
  closeFileTabFor(/** @type {CustomEvent} */ (e).detail?.path || null);
});

// Navigate files-sidebar to folder from file-page breadcrumbs
document.addEventListener('file-navigate-folder', (e) => {
  const folder = /** @type {CustomEvent} */ (e).detail?.folder ?? '';
  if (sidebar) sidebar.navigateToFilesFolder(folder);
});

// Handle browser back/forward. The ?vault= / ?file= params name the active
// right-column tab; going back to a state without them leaves the client tab
// list as-is (the persisted store keeps every open tab) and only dismisses
// the schedule page, which has no tab state.
window.addEventListener('popstate', () => {
  const open = getOpenPanel();
  if (open?.name === 'wiki') {
    showWikiPage(open.value, { replace: true });
  } else if (open?.name === 'file') {
    showFilePage({ path: open.value }, { replace: true });
  } else if (open?.name === 'schedule') {
    showSchedulePage(open.value, { replace: true });
  } else {
    hideSchedulePage();
  }
});

// Switching the left sidebar never closes a right-column tab (#2514) — the
// Chats branch that used to hide the wiki/file views is gone. The schedule
// and calendar pages still live in #wiki-main and keep their old behavior.
document.addEventListener('sidebar-section-change', (e) => {
  const section = /** @type {CustomEvent} */ (e).detail?.section;
  if (section === 'conversations') {
    hideSchedulePage();
    hideCalendarPage();
  }
});

// Open config panel from sidebar gear button
document.addEventListener('config-open', () => showConfigPanel());

// Close config panel
configPanelEl?.addEventListener('close', () => hideConfigPanel());

// Open schedule page from sidebar schedule row click
document.addEventListener('schedule-open', (e) => {
  const name = /** @type {CustomEvent} */ (e).detail?.name;
  if (name) showSchedulePage(name);
});

// Close schedule page via back button
schedulePageEl?.addEventListener('close', () => hideSchedulePage());
document.addEventListener('calendar-open', (e) => {
  const eventId = /** @type {CustomEvent} */ (e).detail?.eventId;
  if (eventId) showCalendarPage(eventId);
});
document.addEventListener('calendar-new', () => showCalendarPage(''));
calendarPageEl?.addEventListener('close', () => hideCalendarPage());

// Listen for WebSocket error messages directly
ws.addEventListener('message', (e) => {
  const msg = /** @type {CustomEvent} */ (e).detail;
  if (msg && typeof msg.type === 'string' && !KNOWN_MESSAGE_TYPES.has(msg.type)) {
    console.warn('[ws] unknown message type from server:', msg.type, msg);
  }
  if (msg?.type === MESSAGE_TYPES.ERROR && msg?.message) {
    // #2188 — conversation turn failures render as a persistent inline
    // error in the timeline (handled by the message store); toasting
    // them too would announce the same failure twice.
    if (msg.kind !== 'turn_error') {
      showToast(msg.message);
    }
  }
  if (msg?.type === MESSAGE_TYPES.SWITCH_CONVERSATION && msg?.title) {
    showToast(`Switched to ${msg.title}`);
  }
  // Fan out turn-complete as a window event so sidebars can silently refresh
  // (e.g. files-sidebar auto-refetches so agent-written files appear).
  if (msg?.type === MESSAGE_TYPES.TURN_COMPLETE) {
    window.dispatchEvent(new CustomEvent('turn-complete', {
      detail: { conv_id: msg.conv_id },
    }));
  }
  // Notification push events — the bell component listens at the window
  // level so we don't have to hand it the raw ws instance. Payloads mirror
  // the event bus shape (see docs/behavior/notifications.md).
  if (msg?.type === MESSAGE_TYPES.NOTIFICATION_CREATED) {
    window.dispatchEvent(new CustomEvent('notification-created', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.NOTIFICATION_READ) {
    window.dispatchEvent(new CustomEvent('notification-read', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.VAULT_CHANGED) {
    window.dispatchEvent(new CustomEvent('vault-changed', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.CALENDAR_CHANGED) {
    window.dispatchEvent(new CustomEvent('calendar-changed', { detail: msg }));
  }
  // Aside push events (#2150) — the margin tray listens at the window level,
  // mirroring the notification bell, so it never needs the raw ws instance.
  if (msg?.type === MESSAGE_TYPES.ASIDE_CREATED) {
    window.dispatchEvent(new CustomEvent('aside-created', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.ASIDE_RESOLVED) {
    window.dispatchEvent(new CustomEvent('aside-resolved', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.ASIDE_SNOOZED) {
    window.dispatchEvent(new CustomEvent('aside-snoozed', { detail: msg }));
  }
  if (msg?.type === MESSAGE_TYPES.CANVAS_UPDATE) {
    applyEvent(msg);
  }
  if (msg?.type === MESSAGE_TYPES.STICKY_SET || msg?.type === MESSAGE_TYPES.STICKY_CLEAR) {
    stickyApplyEvent(msg);
  }
});

// -- Connection status --------------------------------------------------------

const connectionOverlayEl = document.getElementById('connection-overlay');
const connectionOverlay = connectionOverlayEl
  ? new ConnectionOverlay(connectionOverlayEl, chatLayout)
  : null;

ws.addEventListener('close', () => {
  // A deliberate disconnect on logout also fires `close`; the chat layout is
  // already hidden then, so there is no live UI to cover.
  if (chatLayout?.classList.contains('hidden')) return;
  connectionOverlay?.show();
});
ws.addEventListener('reconnecting', (e) => {
  if (!connectionOverlay?.visible) return;
  const { attempt, delayMs } = /** @type {CustomEvent} */ (e).detail;
  connectionOverlay.narrate({ attempt, delayMs });
});
ws.addEventListener('open', () => {
  connectionOverlay?.hide();
  // Signal for components that need to re-seed on (re)connect, e.g. the
  // notification bell fetching the unread count after a WS drop+reconnect.
  window.dispatchEvent(new CustomEvent('ws-connected'));
});

// -- Auth state management ----------------------------------------------------

function showChat() {
  if (loginView) loginView.classList.add('hidden');
  if (chatLayout) chatLayout.classList.remove('hidden');
  ws.connect();
}

function showLogin() {
  if (loginView) loginView.classList.remove('hidden');
  if (chatLayout) chatLayout.classList.add('hidden');
  connectionOverlay?.hide();
  ws.disconnect();
  // No conversation is displayed while signed out, so the tab must not keep
  // naming the last one (#1503). The next login's listing refresh restores it.
  applyPageTitle('');
}

auth.addEventListener('login', () => {
  showChat();
  // The signed-out mount-time bookmark GETs 401'd and left the shared cache
  // empty; refresh now that the session is (re)established so pinned
  // bookmarks and toolbar stars appear without a manual reload.
  void loadBookmarks();
  selectSavedConversation(getConvFromUrl());
});
auth.addEventListener('logout', () => showLogin());

// -- URL state ----------------------------------------------------------------

/** Update ?conv= query param when conversation changes */
store.addEventListener('change', () => {
  const convId = store.currentConvId;
  const params = new URLSearchParams(location.search);
  if (convId && params.get('conv') !== convId) {
    params.set('conv', convId);
    history.replaceState(null, '', '?' + params.toString());
  }
});

/** Open the panel named by the ?vault= / ?file= / ?schedule= params (#2572).
 * Client tabs are per conversation (#2743), so a deep link must be applied
 * after the conversation it names is selected — applying it earlier would
 * land the tab in the no-conversation state instead of in that
 * conversation's tab list. */
function applyPanelDeepLink() {
  const savedWiki = getPanel('wiki');
  const savedFile = getPanel('file');
  const savedSchedule = getPanel('schedule');
  if (savedWiki) showWikiPage(savedWiki, { replace: true });
  else if (savedFile) showFilePage({ path: savedFile }, { replace: true });
  else if (savedSchedule) showSchedulePage(savedSchedule, { replace: true });
}

function selectSavedConversation(savedConvId, onSelected) {
  if (!savedConvId) return;
  const selectWhenReady = () => {
    if (store.conversations.length > 0) {
      store.selectConversation(savedConvId);
      onSelected?.();
      return;
    }
    const onFirstChange = () => {
      store.removeEventListener('change', onFirstChange);
      store.selectConversation(savedConvId);
      onSelected?.();
    };
    store.addEventListener('change', onFirstChange);
  };

  if (ws.connected) {
    selectWhenReady();
  } else {
    const onOpen = () => {
      selectWhenReady();
      ws.removeEventListener('open', onOpen);
    };
    ws.addEventListener('open', onOpen);
  }
}

// Handle hash changes (e.g. clicking #conv= links while app is open)
window.addEventListener('hashchange', () => {
  const convId = getConvFromUrl();
  if (convId && convId !== store.currentConvId) {
    store.selectConversation(convId);
  }
});

// -- Init ---------------------------------------------------------------------

async function init() {
  const username = await auth.checkSession();
  if (username) {
    showChat();
    // Restore the open Vault/File tabs for the selected conversation (#2743
    // scopes the tabs per conversation; #2572 persists them). The
    // ?vault= / ?file= params read below win over the restored active tab:
    // opening the named page/file re-activates it. Because the tabs belong to
    // a conversation, the deep link is applied after the bookmarked
    // conversation is selected (once the WebSocket is connected), so the tab
    // lands in that conversation's list; with no bookmarked conversation it
    // applies immediately, to the no-conversation state. Panel params open
    // their side panel on startup as before.
    restoreClientTabs();
    const savedConv = getConvFromUrl();
    if (savedConv) {
      selectSavedConversation(savedConv, applyPanelDeepLink);
    } else {
      applyPanelDeepLink();
    }
  } else {
    showLogin();
  }
}

init();

// Visual-viewport tracker — keeps a `--vh` CSS variable in sync with the
// visible viewport height. Without this, on iOS Safari and Firefox Android
// the soft keyboard pushes `100vh`-sized layout below the keyboard so the
// chat input goes off-screen. Falls back to window.innerHeight on browsers
// without the visualViewport API. See docs/interfaces/web-ui-mobile.md.
//
// Throttled via requestAnimationFrame because visualViewport `scroll`
// fires very frequently during address-bar / keyboard transitions.
// Skip writing the CSS var when the height hasn't actually changed.
function setupVisualViewportTracking() {
  const root = document.documentElement;
  let lastHeight = null;
  let frameId = null;

  const applyHeight = () => {
    frameId = null;
    const h = window.visualViewport?.height ?? window.innerHeight;
    if (h !== lastHeight) {
      lastHeight = h;
      root.style.setProperty('--vh', `${h}px`);
    }
  };

  const scheduleUpdate = () => {
    if (frameId !== null) return;
    frameId = window.requestAnimationFrame(applyHeight);
  };

  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', scheduleUpdate);
    window.visualViewport.addEventListener('scroll', scheduleUpdate);
  } else {
    window.addEventListener('resize', scheduleUpdate);
  }
  applyHeight();
}
setupVisualViewportTracking();

// Mobile sidebar open/close
const sidebarBackdrop = document.getElementById('sidebar-backdrop');

// #wiki-mobile-bar (#2608): a side panel replaces #chat-main on mobile, so
// the bar carries the two escapes the sheet needs — [ ≡ ] opens the sidebar,
// ← Back to Chat dismisses whichever panel is active with the same hide
// handlers its own close buttons use.
document.getElementById('wiki-mobile-menu-btn')?.addEventListener('click', () => sidebar?.openMobile());
// The composer's lower-left trigger (#2609) replaced its conversation-menu
// popover with this event: tapping it opens the two-detent sheet, whose
// tiles dispatch the same action events the popover used.
document.addEventListener('open-mobile-menu', () => sidebar?.openMobile());
document.getElementById('wiki-mobile-back-btn')?.addEventListener('click', () => {
  if (configPanelEl && !configPanelEl.classList.contains('hidden')) hideConfigPanel();
  else if (schedulePageEl && !schedulePageEl.classList.contains('hidden')) hideSchedulePage();
  else if (calendarPageEl && !calendarPageEl.classList.contains('hidden')) hideCalendarPage();
});
sidebarBackdrop?.addEventListener('click', () => {
  sidebar?.closeMobile();
  sidebarBackdrop.classList.remove('visible');
});

// Keep backdrop in sync with sidebar mobile state
if (sidebar) {
  const observer = new MutationObserver(() => {
    const isOpen = sidebar.hasAttribute('mobile-open');
    sidebarBackdrop?.classList.toggle('visible', isOpen);
  });
  observer.observe(sidebar, { attributes: true, attributeFilter: ['mobile-open'] });
}

// Wiki drag resize
const WIKI_MIN_WIDTH = 250;
const WIKI_MAX_WIDTH_PCT = 0.7; // max 70% of layout
const getSidebarWidth = () =>
  parseInt(getComputedStyle(document.documentElement).getPropertyValue('--sidebar-width')) || 280;

if (wikiResizeHandle) {
  setupResizeHandle({
    handle: wikiResizeHandle,
    container: chatLayout,
    minWidth: WIKI_MIN_WIDTH,
    maxWidth: (rect) => (rect.width - getSidebarWidth()) * WIKI_MAX_WIDTH_PCT,
    offset: () => getSidebarWidth() + 4, // 4px for the sidebar handle
    storageKey: 'wiki-width',
    cssVar: '--wiki-width',
  });
}

// Sidebar drag resize
const sidebarResizeHandle = document.getElementById('sidebar-resize-handle');
if (sidebarResizeHandle) {
  setupResizeHandle({
    handle: sidebarResizeHandle,
    container: chatLayout,
    minWidth: 160,
    maxWidth: 480,
    storageKey: 'sidebar-width',
    cssVar: '--sidebar-width',
  });
}

// Canvas drag resize (right-side panel: handle is to the left of the panel,
// so dragging left grows the canvas — compute from right edge of layout).
const canvasResizeHandle = document.getElementById('canvas-resize-handle');
if (canvasResizeHandle) {
  setupResizeHandle({
    handle: canvasResizeHandle,
    container: chatLayout,
    edge: 'right',
    minWidth: 280,
    maxWidth: (rect) => rect.width * 0.7,
    storageKey: 'canvas-width',
    cssVar: '--canvas-width',
  });
}

function setupSideQuestion() {
  const drawer = /** @type {any} */ (document.querySelector('side-question-drawer'));
  if (drawer) {
    // The drawer spawns new conversations through the store (#2196), the
    // same service reference the other components receive.
    drawer.store = store;
    drawer.convId = store.currentConvId || '';
    store.addEventListener('change', () => {
      drawer.convId = store.currentConvId || '';
    });
  }

  document.addEventListener('open-side-question', () => {
    drawer?.openDrawer();
  });

  document.addEventListener('send-to-main', (e) => {
    const detail = /** @type {CustomEvent} */ (e).detail;
    if (detail?.text) {
      const input = /** @type {any} */ (document.querySelector('chat-input'));
      input?.setText?.(detail.text);
    }
  });
}

setupSideQuestion();

// -- Visor terminal pane (issue #2172) ----------------------------------------
//
// The drop-down shell tracks the active conversation like the side-question
// drawer does, and is summoned two ways: the global Ctrl+` / F12 shortcut
// (above) and the `toggle-visor` document event fired by the control-strip
// button and the mobile conversation-actions menu.

function setupVisorTerminal() {
  if (!visorTerminal) return;
  visorTerminal.convId = store.currentConvId || '';
  store.addEventListener('change', () => {
    visorTerminal.convId = store.currentConvId || '';
  });
  document.addEventListener('toggle-visor', () => visorTerminal.toggle());
}

setupVisorTerminal();

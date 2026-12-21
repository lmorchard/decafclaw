/**
 * Canvas state — per-conversation multi-tab cache + dismiss flag + unread flag.
 *
 * State per conv:
 *   { tabs: [{id, label, widget_type, data}, ...], activeTabId, dismissed, unreadDot }
 *
 * Subscribers receive snapshots:
 *   { tabs, activeTabId, activeTab, visible, unreadDot }
 *
 * Dismiss persists per-conv in localStorage (canvas-dismissed.{convId});
 * cleared on foreground new_tab / close_tab (when panel becomes empty) /
 * clear / resummon click. Background new_tab preserves it. Survives reload,
 * conv-switch, and update events.
 */

import { ApiError, DefaultService } from './api-client/index.js';
import { apiCall, apiErrorMessage } from './api.js';
import { BoundedMap } from './bounded-map.js';
import { showConfirm } from './confirm.js';

/** @typedef {import('./api-client/index.js').CanvasTabResponse} CanvasTab */
/** @typedef {{tabs: CanvasTab[], activeTabId: string|null, dismissed: boolean, unreadDot: boolean}} CanvasConversationState */

const DISMISS_KEY_PREFIX = 'canvas-dismissed.';
/** Storage sentinel for the dismiss flag when no conversation is selected
 * (e.g. the right column shows only client tabs) — collapsing still works. */
const NO_CONV_SENTINEL = '__none__';

const _state = {
  /**
   * Bounded (#2708): past MAX_RETAINED_CONVS conversations the
   * least-recently-used entry is evicted; the active conversation is pinned
   * so it never loses its tabs.
   * @type {BoundedMap}
   */
  byConv: new BoundedMap(),  // convId -> { tabs, activeTabId, dismissed, unreadDot }
  /** @type {string|null} */
  active: null,
  /** @type {Set<(snapshot: ReturnType<typeof currentSnapshot>) => void>} */
  subscribers: new Set(),
};

function _dismissKey(convId) { return DISMISS_KEY_PREFIX + convId; }
function _loadDismissed(convId) {
  try { return localStorage.getItem(_dismissKey(convId)) === 'true'; }
  catch { return false; }
}
function _saveDismissed(convId, value) {
  try {
    if (value) localStorage.setItem(_dismissKey(convId), 'true');
    else localStorage.removeItem(_dismissKey(convId));
  } catch { /* localStorage unavailable */ }
}

function _ensure(convId) {
  if (!_state.byConv.has(convId)) {
    _state.byConv.set(convId, {
      tabs: [],
      activeTabId: null,
      dismissed: _loadDismissed(convId),
      unreadDot: false,
    });
  }
  return _state.byConv.get(convId);
}

function _publish() {
  const snap = currentSnapshot();
  for (const cb of _state.subscribers) {
    try { cb(snap); } catch (err) { console.error('canvas subscriber failed', err); }
  }
}

export function currentSnapshot() {
  if (!_state.active) {
    return { tabs: [], activeTabId: null, activeTab: null, visible: false, unreadDot: false, dismissed: _loadDismissed(NO_CONV_SENTINEL) };
  }
  const s = _ensure(_state.active);
  const activeTab = s.tabs.find(t => t.id === s.activeTabId) || null;
  return {
    tabs: s.tabs.slice(),
    activeTabId: s.activeTabId,
    activeTab,
    visible: s.tabs.length > 0 && !s.dismissed,
    unreadDot: s.unreadDot,
    dismissed: s.dismissed,
  };
}

export function subscribe(callback) {
  _state.subscribers.add(callback);
  return () => _state.subscribers.delete(callback);
}

export function getActiveConvId() { return _state.active; }

/**
 * Conversation ids currently retained in the per-conversation cache. The
 * observation point for the #2708 bound tests; not part of the UI surface.
 * @returns {string[]}
 */
export function retainedConvIds() { return _state.byConv.keys(); }

/** @param {string|null} convId */
export async function setActiveConv(convId) {
  const prev = _state.active;
  // The active conversation is pinned so eviction never takes its state
  // (#2708); switching away releases the previous conversation's pin.
  if (prev && prev !== convId) _state.byConv.unpin(prev);
  _state.active = convId;
  if (!convId) { _publish(); return; }
  _state.byConv.pin(convId);
  const s = _ensure(convId);
  s.unreadDot = false;
  const result = await apiCall(() => DefaultService.getCanvasStateApiCanvasConvIdGet(convId));
  if (result.ok) {
    const data = result.data;
    if (data) {
      s.tabs = data.tabs.map(t => ({...t}));
      s.activeTabId = data.active_tab || null;
    }
  } else if (result.error instanceof ApiError) {
    // An expected HTTP status is recorded at debug: never silent, no warn noise.
    console.debug('canvas state load failed', apiErrorMessage(result.error));
  } else {
    console.warn('canvas state load failed', result.error);
  }
  _publish();
}

/** Apply an incoming canvas_update WS event. */
export function applyEvent(evt) {
  const convId = evt.conv_id;
  if (!convId) return;
  const s = _ensure(convId);
  const kind = evt.kind || 'update';

  if (kind === 'clear') {
    s.tabs = [];
    s.activeTabId = null;
    s.unreadDot = false;
    s.dismissed = false;
    _saveDismissed(convId, false);
  } else if (kind === 'new_tab') {
    const wasEmpty = s.tabs.length === 0;
    if (evt.tab) s.tabs.push({...evt.tab});
    s.activeTabId = evt.active_tab;
    if (evt.background === true) {
      // Background creation keeps the reader's view: a dismissed panel stays
      // dismissed, and an empty canvas stays hidden until the user opens it.
      // The new tab (or the preserved tab) remains the valid selection.
      if (wasEmpty) {
        s.dismissed = true;
        _saveDismissed(convId, true);
      }
      if (s.dismissed) s.unreadDot = true;
    } else {
      s.dismissed = false;
      s.unreadDot = false;
      _saveDismissed(convId, false);
    }
  } else if (kind === 'update') {
    if (evt.tab) {
      const idx = s.tabs.findIndex(t => t.id === evt.tab.id);
      if (idx >= 0) s.tabs[idx] = {...evt.tab};
    }
    if (s.dismissed) s.unreadDot = true;
  } else if (kind === 'close_tab') {
    s.tabs = s.tabs.filter(t => t.id !== evt.closed_tab_id);
    s.activeTabId = evt.active_tab;
    if (s.tabs.length === 0) {
      // Last tab closed — clear dismiss flag too so a future new_tab reveals.
      s.dismissed = false;
      _saveDismissed(convId, false);
    }
  } else if (kind === 'set_active') {
    s.activeTabId = evt.active_tab;
  }
  if (convId === _state.active) _publish();
}

export function dismiss() {
  // With no conversation selected (client tabs only), fall back to the
  // sentinel key so the collapse still persists and reads back.
  const convId = _state.active || NO_CONV_SENTINEL;
  if (_state.active) _ensure(_state.active).dismissed = true;
  _saveDismissed(convId, true);
  _publish();
}

export function resummon() {
  const convId = _state.active || NO_CONV_SENTINEL;
  if (_state.active) {
    const s = _ensure(_state.active);
    s.dismissed = false;
    s.unreadDot = false;
  }
  _saveDismissed(convId, false);
  _publish();
}

/**
 * User clicks a tab — switch active. POSTs to server, optimistic UI.
 * @param {string} tabId
 */
export async function switchToTab(tabId) {
  const convId = _state.active;
  if (!convId) return;
  // Optimistic local update so UI feels responsive.
  const s = _ensure(convId);
  s.activeTabId = tabId;
  _publish();
  const result = await apiCall(() => DefaultService.postCanvasActiveTabApiCanvasConvIdActiveTabPost(
    convId, { tab_id: tabId }, true));
  if (!result.ok) {
    // Optimistic switch already applied; record the failed confirm, never silent.
    if (result.error instanceof ApiError) console.debug('canvas active_tab POST failed', apiErrorMessage(result.error));
    else console.warn('canvas active_tab POST failed', result.error);
  }
}

/**
 * Close a tab by id — no prompt, explicit conversation. Server emits
 * canvas_update kind=close_tab, which removes the tab from every viewer.
 *
 * The single REST chokepoint for tab removal. `closeTabFromUi` layers the
 * confirm dialog on top; callers that have already established the tab is
 * dead (the terminal widget, on discovering its session is gone) come
 * straight here — there is nothing to confirm about closing a tombstone.
 *
 * Takes `convId` explicitly rather than reading the active conversation:
 * the standalone canvas window (`/canvas/{conv}/{tab}`) never sets one.
 *
 * @param {string} convId
 * @param {string} tabId
 */
export async function closeTabById(convId, tabId) {
  if (!convId || !tabId) return;
  // Apply locally first, then POST — the same optimistic shape as
  // `switchToTab`. Not just for responsiveness: the server confirms a close
  // by broadcasting `canvas_update` over /ws/chat, and the terminal widget
  // calls this precisely *because* the server restarted, which is when that
  // socket is least likely to deliver anything. (It reconnects, but
  // conversation-store only re-runs listConversations() on open — it never
  // re-sends SELECT_CONV, so the fresh socket is subscribed to nothing.)
  // Waiting on that push left the dead tab on screen until a full reload.
  // The echoed event, if it does arrive, is a no-op: applyEvent filters by
  // id and the tab is already gone.
  const s = _state.byConv.get(convId);
  const idx = s ? s.tabs.findIndex((t) => t.id === tabId) : -1;
  if (s && idx >= 0) {
    const remaining = s.tabs.filter((t) => t.id !== tabId);
    // Mirror the server's neighbor choice (canvas.close_tab): prefer left.
    const active = s.activeTabId === tabId
      ? (remaining.length ? remaining[Math.max(0, idx - 1)].id : null)
      : s.activeTabId;
    applyEvent({
      conv_id: convId, kind: 'close_tab', closed_tab_id: tabId, active_tab: active,
    });
  }
  const result = await apiCall(() => DefaultService.postCanvasCloseTabApiCanvasConvIdCloseTabPost(
    convId, { tab_id: tabId }, true));
  if (!result.ok) {
    // Optimistic close already applied; record the failed confirm, never silent.
    if (result.error instanceof ApiError) console.debug('canvas close_tab POST failed', apiErrorMessage(result.error));
    else console.warn('canvas close_tab POST failed', result.error);
  }
}

/**
 * Delete the artifact a tab views. The server removes the content and closes
 * every tab that pointed at it (emitting `canvas_update kind=close_tab`), so
 * no view is left stranded on a dead id (#2083). Confirm first: destructive.
 *
 * @param {string} convId
 * @param {string} artifactId
 */
export async function deleteArtifact(convId, artifactId) {
  if (!convId || !artifactId) return;
  const ok = await showConfirm(
    `Delete this document? Every open tab showing it will be closed. This cannot be undone.`,
    { confirmLabel: 'Delete' },
  );
  if (!ok) return;
  const result = await apiCall(() => DefaultService.postCanvasDeleteArtifactApiCanvasConvIdDeleteArtifactPost(
    convId, { artifact_id: artifactId }));
  if (!result.ok) {
    if (result.error instanceof ApiError) console.debug('canvas delete_artifact POST failed', apiErrorMessage(result.error));
    else console.warn('canvas delete_artifact POST failed', result.error);
    return;
  }
  // Mirror the server's close locally in case the socket is disconnected.
  const s = _state.byConv.get(convId);
  if (!s) return;
  const closed = new Set((result.data && result.data.closed_tab_ids) || []);
  if (closed.size) {
    s.tabs = s.tabs.filter((t) => !closed.has(t.id));
    s.activeTabId = (result.data && 'active_tab' in result.data) ? result.data.active_tab : s.activeTabId;
    if (s.tabs.length === 0) {
      s.dismissed = false;
      _saveDismissed(convId, false);
    }
    if (convId === _state.active) _publish();
  }
}

/**
 * User clicks [×] on a tab — confirm, then close via REST.
 * @param {string} tabId
 */
export async function closeTabFromUi(tabId) {
  const convId = _state.active;
  if (!convId) return;
  const s = _ensure(convId);
  const tab = s.tabs.find((t) => t.id === tabId);
  // Single confirm point for every close path (tab [×], keyboard). Terminal
  // tabs warn that the shell dies; other tabs get the generic prompt.
  const msg = (tab && tab.widget_type === 'terminal')
    ? 'Close this terminal? The shell session will be terminated.'
    : `Close tab "${(tab && tab.label) || tabId}"?`;
  // Branded dialog (#1417): DOM-assertable, unlike native window.confirm.
  if (!(await showConfirm(msg))) return;
  await closeTabById(convId, tabId);
}

if (typeof window !== 'undefined') {
  window.addEventListener('ws-connected', () => {
    if (_state.active) {
      setActiveConv(_state.active);
    }
  });
}

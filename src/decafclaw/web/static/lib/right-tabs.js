/**
 * Right-column client tabs — Vault pages and workspace files (#2514).
 *
 * The right-hand column is one tabbed surface: canvas artifact tabs stay
 * server-driven (canvas-state.js, per conversation); the Vault and File tabs
 * owned here are client state, scoped per conversation (#2743): each
 * conversation keeps its own open list and active tab, mirroring
 * canvas-state.js's `byConv` map. Switching conversations swaps the whole
 * list — a tab opened in conversation A never appears in conversation B.
 *
 * Each conversation's open list and active tab persist in localStorage under
 * `right-panel-tabs.<convId>` (#2572 introduced persistence; #2743 scoped it
 * per conversation). The retired workspace-wide `right-panel-tabs` key is
 * dropped at init, never migrated — migrating it would recreate the leak.
 * While no conversation is selected (e.g. a `?vault=` deep link before any
 * selection), tabs live under the `__none__` sentinel key instead of leaking
 * into the next selection. The saved column width is a separate child of
 * #2514.
 *
 * `active` names the client tab currently shown in the column:
 *   null              → the canvas pane shows (its own active tab)
 *   {kind, id}        → the client pane shows that tab
 * Clicking a canvas tab calls {@link clearActive}; opening or re-opening a
 * client tab calls {@link openVaultTab} / {@link openFileTab}.
 *
 * Re-opening an already-open tab bumps the conversation's `rev` so the panel
 * can refresh the mounted view instead of creating a duplicate; plain
 * activation does not.
 */

/** @typedef {{kind: 'vault'|'file', id: string}} ActiveTab */

/**
 * One conversation's client-tab state: the open lists, the active tab, the
 * refresh counter, and pending edit requests.
 * @typedef {{vaultTabs: string[],
 *   fileTabs: {path: string, kind: string, readonly: boolean}[],
 *   active: ActiveTab | null,
 *   rev: number,
 *   editRequests: Set<string>}} ConvTabs
 */

/** localStorage key prefix: `right-panel-tabs.<convId>` (#2743). */
const STORAGE_KEY_PREFIX = 'right-panel-tabs.';

/**
 * The retired workspace-wide key (#2572): dropped at init so the tabs that
 * leaked across conversations do not reappear (#2743). Never migrated.
 */
const LEGACY_STORAGE_KEY = 'right-panel-tabs';

/**
 * Storage key used while no conversation is selected, mirroring
 * canvas-state.js's dismiss sentinel: deep links and sidebar opens land here
 * instead of leaking into whichever conversation is selected next.
 */
const NO_CONV_SENTINEL = '__none__';

const _state = {
  /** @type {Map<string, ConvTabs>} convId (or the sentinel) -> tab state */
  byConv: new Map(),
  /** @type {string|null} the selected conversation id; null = no-conv state */
  active: null,
  /** @type {Set<Function>} */
  subscribers: new Set(),
};

/** @returns {string} the storage/lookup key for the selected conversation */
function _activeKey() {
  return _state.active || NO_CONV_SENTINEL;
}

/**
 * Parse and sanitize a stored tab record. Malformed entries are dropped:
 * vault tabs must be non-empty strings, file tabs objects with a non-empty
 * string `path` (a non-string `kind` falls back to 'text', `readonly`
 * coerces to boolean), and an `active` tab that does not name an open tab is
 * dropped too. Corrupt or missing storage yields empty lists.
 * @param {string} convId
 * @returns {{vaultTabs: string[], fileTabs: {path: string, kind: string, readonly: boolean}[], active: ActiveTab | null}}
 */
function _parseStored(convId) {
  let raw = null;
  try { raw = localStorage.getItem(STORAGE_KEY_PREFIX + convId); } catch { raw = null; }
  let data = null;
  if (raw) {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) data = parsed;
    } catch { data = null; }
  }
  /** @type {string[]} */
  const vaultTabs = [];
  const seenVault = new Set();
  if (Array.isArray(data?.vaultTabs)) {
    for (const page of data.vaultTabs) {
      if (typeof page === 'string' && page && !seenVault.has(page)) {
        seenVault.add(page);
        vaultTabs.push(page);
      }
    }
  }
  /** @type {{path: string, kind: string, readonly: boolean}[]} */
  const fileTabs = [];
  const seenFile = new Set();
  if (Array.isArray(data?.fileTabs)) {
    for (const t of data.fileTabs) {
      if (!t || typeof t !== 'object' || typeof t.path !== 'string' || !t.path || seenFile.has(t.path)) continue;
      seenFile.add(t.path);
      fileTabs.push({
        path: t.path,
        kind: typeof t.kind === 'string' && t.kind ? t.kind : 'text',
        readonly: !!t.readonly,
      });
    }
  }
  /** @type {ActiveTab | null} */
  let active = null;
  const a = data?.active;
  if (a && typeof a === 'object') {
    if (a.kind === 'vault' && typeof a.id === 'string' && seenVault.has(a.id)) {
      active = { kind: 'vault', id: a.id };
    } else if (a.kind === 'file' && typeof a.id === 'string' && seenFile.has(a.id)) {
      active = { kind: 'file', id: a.id };
    }
  }
  return { vaultTabs, fileTabs, active };
}

/**
 * Get (and on first access, load from localStorage) one conversation's tab
 * state. Loaded once per conversation per page session; every mutation
 * afterwards writes through via {@link _publish}.
 * @param {string} convId
 * @returns {ConvTabs}
 */
function _ensure(convId) {
  let s = _state.byConv.get(convId);
  if (!s) {
    const parsed = _parseStored(convId);
    s = { ...parsed, rev: 0, editRequests: new Set() };
    _state.byConv.set(convId, s);
  }
  return s;
}

/** @returns {ConvTabs} the selected conversation's (or the sentinel's) state */
function _current() {
  return _ensure(_activeKey());
}

function _publish() {
  const s = _current();
  try {
    localStorage.setItem(STORAGE_KEY_PREFIX + _activeKey(), JSON.stringify({
      vaultTabs: s.vaultTabs,
      fileTabs: s.fileTabs,
      active: s.active,
    }));
  } catch { /* localStorage unavailable */ }
  const snap = currentSnapshot();
  for (const cb of _state.subscribers) {
    try { cb(snap); } catch (err) { console.error('right-tabs subscriber failed', err); }
  }
}

/**
 * Select the conversation whose client tabs the store reads and mutates
 * (#2743). Mirrors canvas-state.js's setActiveConv: switching conversations
 * swaps the whole tab list — tabs, active tab, refresh counter, and pending
 * edit requests — and each conversation's list persists under its own
 * localStorage key. Called from app.js on every conversation change; the
 * retired workspace-wide key is never read here.
 * @param {string|null} convId
 */
export function setActiveConv(convId) {
  _state.active = convId || null;
  if (convId) _adoptPending();
  _ensure(_activeKey()); // load (or create empty) this conversation's state
  _publish();
}

/**
 * Move tabs opened while no conversation was selected (the sentinel bucket)
 * into the first conversation selected in this page session: the user's open
 * follows them into their session instead of vanishing when the selection
 * lands (#2743). Adoption only happens into a conversation that has no state
 * of its own yet and no persisted list, so an existing per-conversation list
 * is never mixed with the pending tabs.
 */
function _adoptPending() {
  const sentinel = _state.byConv.get(NO_CONV_SENTINEL);
  if (!sentinel || (!sentinel.vaultTabs.length && !sentinel.fileTabs.length)) return;
  const conv = _state.active;
  if (!conv || _state.byConv.has(conv)) return; // the conversation already has state this session
  let stored = null;
  try { stored = localStorage.getItem(STORAGE_KEY_PREFIX + conv); } catch { stored = null; }
  if (stored) return; // the conversation has its own persisted list; never mix
  _state.byConv.set(conv, sentinel);
  _state.byConv.delete(NO_CONV_SENTINEL);
  try { localStorage.removeItem(STORAGE_KEY_PREFIX + NO_CONV_SENTINEL); } catch { /* unavailable */ }
}

/**
 * Restore the client tab state at app init (#2572): publishes the selected
 * conversation's state — or the no-conversation state when none is selected —
 * so subscribers render it, and drops the retired workspace-wide
 * `right-panel-tabs` key so the tabs that leaked across conversations do not
 * reappear (#2743). Per-conversation tabs load lazily via setActiveConv; a
 * `?vault=` / `?file=` URL parameter then wins over the restored active tab
 * because opening it updates `active`. Unavailable or corrupt storage starts
 * clean.
 */
export function restoreClientTabs() {
  try { localStorage.removeItem(LEGACY_STORAGE_KEY); } catch { /* unavailable */ }
  _ensure(_activeKey());
  _publish();
}

/**
 * The selected conversation's tabs. `convKey` names the conversation the
 * snapshot belongs to (the `__none__` sentinel when none is selected) so
 * consumers can key mounted hosts per conversation (#2743).
 * @returns {{vaultTabs: string[], fileTabs: {path: string, kind: string, readonly: boolean}[],
 *   active: ActiveTab | null, rev: number, editRequest: string | null, convKey: string}}
 */
export function currentSnapshot() {
  const s = _current();
  const active = s.active;
  return {
    vaultTabs: s.vaultTabs.slice(),
    fileTabs: s.fileTabs.map((t) => ({ ...t })),
    active: active ? { ...active } : null,
    rev: s.rev,
    editRequest: s.editRequests.size ? [...s.editRequests][0] : null,
    convKey: _activeKey(),
  };
}

/** @param {(snapshot: ReturnType<typeof currentSnapshot>) => void} callback */
export function subscribe(callback) {
  _state.subscribers.add(callback);
  return () => _state.subscribers.delete(callback);
}

/**
 * Open (or focus + refresh) a Vault page tab in the selected conversation.
 * @param {string} page vault-relative page path (extensionless)
 */
export function openVaultTab(page) {
  if (!page) return;
  const s = _current();
  if (s.vaultTabs.includes(page)) {
    s.rev++; // re-open of an open tab: refresh the mounted view
  } else {
    s.vaultTabs.push(page);
  }
  s.active = { kind: 'vault', id: page };
  _publish();
}

/**
 * Open (or focus + refresh) a workspace file tab in the selected conversation.
 * @param {{path: string, kind?: string, readonly?: boolean}} detail
 */
export function openFileTab({ path, kind, readonly }) {
  if (!path) return;
  const s = _current();
  const existing = s.fileTabs.find((t) => t.path === path);
  if (existing) {
    s.rev++; // re-open of an open tab: refresh the mounted view
    if (kind != null) existing.kind = kind;
    if (readonly != null) existing.readonly = !!readonly;
  } else {
    s.fileTabs.push({ path, kind: kind || 'text', readonly: !!readonly });
  }
  s.active = { kind: 'file', id: path };
  _publish();
}

/**
 * Close a Vault tab in the selected conversation. When it was the active
 * tab, focus falls back to another remaining client tab, or to the canvas
 * pane (null) when none remain.
 * @param {string} page
 */
export function closeVaultTab(page) {
  const s = _current();
  s.vaultTabs = s.vaultTabs.filter((p) => p !== page);
  s.editRequests.delete(page);
  if (s.active?.kind === 'vault' && s.active.id === page) {
    s.active = _fallbackActive(s);
  }
  _publish();
}

/**
 * Close a file tab in the selected conversation. Fallback rule matches
 * {@link closeVaultTab}.
 * @param {string} path
 */
export function closeFileTab(path) {
  const s = _current();
  s.fileTabs = s.fileTabs.filter((t) => t.path !== path);
  if (s.active?.kind === 'file' && s.active.id === path) {
    s.active = _fallbackActive(s);
  }
  _publish();
}

/**
 * Focus an already-open client tab in the selected conversation without
 * refreshing it. No-op when the tab is not open.
 * @param {'vault'|'file'} kind
 * @param {string} id page path or file path
 */
export function activateClientTab(kind, id) {
  const s = _current();
  const exists = kind === 'vault'
    ? s.vaultTabs.includes(id)
    : s.fileTabs.some((t) => t.path === id);
  if (!exists) return;
  s.active = { kind, id };
  _publish();
}

/**
 * Hand the column back to the canvas pane (a canvas tab became active) for
 * the selected conversation.
 */
export function clearActive() {
  const s = _current();
  if (s.active) {
    s.active = null;
    _publish();
  }
}

/** Ask the panel to start the given page's tab in edit mode (new-page flow),
 * in the selected conversation. Consumed by canvas-panel once the host
 * exists. @param {string} page */
export function requestEdit(page) {
  if (!page) return;
  _current().editRequests.add(page);
  _publish();
}

/** Drop a pending edit request. @param {string} page */
export function consumeEditRequest(page) {
  if (_current().editRequests.delete(page)) _publish();
}

/** True when the selected conversation has at least one client tab.
 * @returns {boolean} */
export function hasClientTabs() {
  const s = _current();
  return s.vaultTabs.length > 0 || s.fileTabs.length > 0;
}

/** After a close: keep the active tab when it survived, else prefer the last
 * remaining client tab, else the canvas pane. @param {ConvTabs} s
 * @returns {ActiveTab | null} */
function _fallbackActive(s) {
  const active = s.active;
  if (active) {
    const survives = active.kind === 'vault'
      ? s.vaultTabs.includes(active.id)
      : s.fileTabs.some((t) => t.path === active.id);
    if (survives) return active;
  }
  if (s.vaultTabs.length) return { kind: 'vault', id: s.vaultTabs[s.vaultTabs.length - 1] };
  if (s.fileTabs.length) return { kind: 'file', id: s.fileTabs[s.fileTabs.length - 1].path };
  return null;
}
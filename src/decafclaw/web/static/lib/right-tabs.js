/**
 * Right-column client tabs — Vault pages and workspace files (#2514).
 *
 * The right-hand column is one tabbed surface: canvas artifact tabs stay
 * server-driven (canvas-state.js, per conversation); the Vault and File tabs
 * owned here are client state, workspace-wide (not per conversation), and
 * survive conversation switches. The open list and the active tab persist in
 * localStorage under `right-panel-tabs` (#2572) and are restored at app init;
 * the saved column width is a separate child of #2514.
 *
 * `active` names the client tab currently shown in the column:
 *   null              → the canvas pane shows (its own active tab)
 *   {kind, id}        → the client pane shows that tab
 * Clicking a canvas tab calls {@link clearActive}; opening or re-opening a
 * client tab calls {@link openVaultTab} / {@link openFileTab}.
 *
 * Re-opening an already-open tab bumps `rev` so the panel can refresh the
 * mounted view instead of creating a duplicate; plain activation does not.
 */

/** @typedef {{kind: 'vault'|'file', id: string}} ActiveTab */

/** localStorage key holding the open client tab list and active tab (#2572). */
export const STORAGE_KEY = 'right-panel-tabs';

const _state = {
  /** @type {string[]} vault page paths, in open order */
  vaultTabs: /** @type {string[]} */ ([]),
  /** @type {{path: string, kind: string, readonly: boolean}[]} */
  fileTabs: [],
  /** @type {ActiveTab | null} */
  active: null,
  /** Monotonic refresh counter: bumped when an already-open tab is re-focused. */
  rev: 0,
  /** @type {Set<string>} */
  editRequests: new Set(),
  /** @type {Set<Function>} */
  subscribers: new Set(),
};

function _publish() {
  _persist();
  const snap = currentSnapshot();
  for (const cb of _state.subscribers) {
    try { cb(snap); } catch (err) { console.error('right-tabs subscriber failed', err); }
  }
}

/**
 * Serialize the open tab list and the active tab to localStorage. Called on
 * every state change (open / focus / close), so storage always mirrors the
 * column. Fail-open: storage may be unavailable (private mode, quota) — the
 * store keeps working in memory either way.
 */
function _persist() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({
      vaultTabs: _state.vaultTabs,
      fileTabs: _state.fileTabs,
      active: _state.active,
    }));
  } catch { /* localStorage unavailable */ }
}

/**
 * Restore the open client tab list and the active tab from localStorage
 * (#2572). Called once at app init; a `?vault=` / `?file=` URL parameter then
 * wins over the restored active tab because opening it updates `active`.
 *
 * Malformed entries are dropped: vault tabs must be non-empty strings, file
 * tabs objects with a non-empty string `path` (a non-string `kind` falls back
 * to 'text', `readonly` coerces to boolean), and an `active` tab that does
 * not name an open tab is dropped too. Unavailable or corrupt storage starts
 * clean.
 */
export function restoreClientTabs() {
  let raw = null;
  try { raw = localStorage.getItem(STORAGE_KEY); } catch { raw = null; }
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
  _state.vaultTabs = vaultTabs;
  _state.fileTabs = fileTabs;
  _state.active = active;
  _publish();
}

/**
 * @returns {{vaultTabs: string[], fileTabs: {path: string, kind: string, readonly: boolean}[],
 *   active: ActiveTab | null, rev: number, editRequest: string | null}}
 */
export function currentSnapshot() {
  const active = _state.active;
  return {
    vaultTabs: _state.vaultTabs.slice(),
    fileTabs: _state.fileTabs.map((t) => ({ ...t })),
    active: active ? { ...active } : null,
    rev: _state.rev,
    editRequest: _state.editRequests.size ? [..._state.editRequests][0] : null,
  };
}

/** @param {(snapshot: ReturnType<typeof currentSnapshot>) => void} callback */
export function subscribe(callback) {
  _state.subscribers.add(callback);
  return () => _state.subscribers.delete(callback);
}

/**
 * Open (or focus + refresh) a Vault page tab.
 * @param {string} page vault-relative page path (extensionless)
 */
export function openVaultTab(page) {
  if (!page) return;
  if (_state.vaultTabs.includes(page)) {
    _state.rev++; // re-open of an open tab: refresh the mounted view
  } else {
    _state.vaultTabs.push(page);
  }
  _state.active = { kind: 'vault', id: page };
  _publish();
}

/**
 * Open (or focus + refresh) a workspace file tab.
 * @param {{path: string, kind?: string, readonly?: boolean}} detail
 */
export function openFileTab({ path, kind, readonly }) {
  if (!path) return;
  const existing = _state.fileTabs.find((t) => t.path === path);
  if (existing) {
    _state.rev++; // re-open of an open tab: refresh the mounted view
    if (kind != null) existing.kind = kind;
    if (readonly != null) existing.readonly = !!readonly;
  } else {
    _state.fileTabs.push({ path, kind: kind || 'text', readonly: !!readonly });
  }
  _state.active = { kind: 'file', id: path };
  _publish();
}

/**
 * Close a Vault tab. When it was the active tab, focus falls back to another
 * remaining client tab, or to the canvas pane (null) when none remain.
 * @param {string} page
 */
export function closeVaultTab(page) {
  _state.vaultTabs = _state.vaultTabs.filter((p) => p !== page);
  _state.editRequests.delete(page);
  if (_state.active?.kind === 'vault' && _state.active.id === page) {
    _state.active = _fallbackActive();
  }
  _publish();
}

/**
 * Close a file tab. Fallback rule matches {@link closeVaultTab}.
 * @param {string} path
 */
export function closeFileTab(path) {
  _state.fileTabs = _state.fileTabs.filter((t) => t.path !== path);
  if (_state.active?.kind === 'file' && _state.active.id === path) {
    _state.active = _fallbackActive();
  }
  _publish();
}

/**
 * Focus an already-open client tab without refreshing it. No-op when the tab
 * is not open.
 * @param {'vault'|'file'} kind
 * @param {string} id page path or file path
 */
export function activateClientTab(kind, id) {
  const exists = kind === 'vault'
    ? _state.vaultTabs.includes(id)
    : _state.fileTabs.some((t) => t.path === id);
  if (!exists) return;
  _state.active = { kind, id };
  _publish();
}

/**
 * Hand the column back to the canvas pane (a canvas tab became active).
 */
export function clearActive() {
  if (_state.active) {
    _state.active = null;
    _publish();
  }
}

/** Ask the panel to start the given page's tab in edit mode (new-page flow).
 * Consumed by canvas-panel once the host exists. @param {string} page */
export function requestEdit(page) {
  if (!page) return;
  _state.editRequests.add(page);
  _publish();
}

/** Drop a pending edit request. @param {string} page */
export function consumeEditRequest(page) {
  if (_state.editRequests.delete(page)) _publish();
}

/** True when at least one client tab is open. @returns {boolean} */
export function hasClientTabs() {
  return _state.vaultTabs.length > 0 || _state.fileTabs.length > 0;
}

/** After a close: keep the active tab when it survived, else prefer the last
 * remaining client tab, else the canvas pane. @returns {ActiveTab | null} */
function _fallbackActive() {
  const active = _state.active;
  if (active) {
    const survives = active.kind === 'vault'
      ? _state.vaultTabs.includes(active.id)
      : _state.fileTabs.some((t) => t.path === active.id);
    if (survives) return active;
  }
  if (_state.vaultTabs.length) return { kind: 'vault', id: _state.vaultTabs[_state.vaultTabs.length - 1] };
  if (_state.fileTabs.length) return { kind: 'file', id: _state.fileTabs[_state.fileTabs.length - 1].path };
  return null;
}

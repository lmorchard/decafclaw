/**
 * Visor terminal pane state (issue #2172).
 *
 * The visor is the Quake-style drop-down shell in the web UI: a wide, short
 * terminal pane that toggles in from the top (drop-down shade) or the bottom
 * (slide-up drawer) of the viewport. This module holds the pure, testable
 * halves of its state — the persisted position preference and the global
 * toggle-shortcut matcher. The `<visor-terminal>` component owns the live
 * xterm/WebSocket lifecycle.
 */

/**
 * Stable PTY session key for the visor. The server get-or-spawns the session
 * behind `/ws/terminal/{conv_id}/visor`, so hide/reveal toggles reuse one
 * shell and a server restart cleanly replaces it. Canvas tab ids use the
 * `canvas_N` counter format, so this name cannot collide with them.
 */
export const VISOR_TAB_ID = 'visor';

/** localStorage key for the persisted position preference. */
export const VISOR_POSITION_STORAGE_KEY = 'decafclaw-visor-position';

/** The two supported pane positions. */
export const VISOR_POSITIONS = Object.freeze(['top', 'bottom']);

/**
 * Read the persisted position preference. Falls back to `'top'` for a missing
 * or invalid value (a corrupted entry must not wedge the pane).
 * @returns {'top' | 'bottom'}
 */
export function loadVisorPosition() {
  try {
    const stored = localStorage.getItem(VISOR_POSITION_STORAGE_KEY);
    return stored === 'bottom' ? 'bottom' : 'top';
  } catch {
    return 'top';  // localStorage unavailable (private mode, etc.)
  }
}

/**
 * Persist the position preference. Invalid values are ignored — the caller
 * only ever passes a {@link VISOR_POSITIONS} member.
 * @param {'top' | 'bottom'} position
 */
export function saveVisorPosition(position) {
  if (!VISOR_POSITIONS.includes(position)) return;
  try {
    localStorage.setItem(VISOR_POSITION_STORAGE_KEY, position);
  } catch { /* localStorage unavailable */ }
}

/**
 * Whether a keydown event is the global visor toggle shortcut: Ctrl+`
 * (the classic console key; matched by value and by physical code so
 * non-US layouts work) or F12. Browsers may still claim F12 for their own
 * UI; Ctrl+` is the reliable path.
 * @param {{ctrlKey?: boolean, key?: string, code?: string}} event
 * @returns {boolean}
 */
export function isVisorToggleShortcut(event) {
  if (!event) return false;
  if (event.key === 'F12') return true;
  return Boolean(event.ctrlKey) && (event.key === '`' || event.code === 'Backquote');
}

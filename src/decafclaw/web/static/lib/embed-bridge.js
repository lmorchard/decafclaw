/**
 * Embedding support for framed clients (#2151): a browser-extension side
 * panel hosts this UI in an iframe, which needs two bridges a plain tab
 * does not:
 *
 * - **Token handoff.** The extension stores the user's `dfc_` token and
 *   loads the UI as `<baseUrl>/#token=<token>`. URL fragments are never
 *   transmitted to the server, so the token cannot leak into access logs,
 *   proxies, or the CORS surface. The app consumes it once at init and
 *   strips it from the URL.
 * - **Conversation echo.** When framed, the app posts its active
 *   conversation id to the embedding parent on every change so the
 *   extension can restore `?conv=` when the panel is re-opened.
 */

/**
 * Extract the bootstrap token from a URL fragment.
 * @param {string} [hash] `location.hash`, e.g. `#token=dfc_abc`.
 * @returns {string|null} the token, or null when absent/empty.
 */
export function extractTokenFromHash(hash) {
  if (!hash) return null;
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (!raw) return null;
  const token = new URLSearchParams(raw).get('token');
  return token || null;
}

/**
 * Strip the `token` parameter from the current URL without navigating, so
 * it cannot linger in history or be re-consumed on a reload. Other fragment
 * parameters (e.g. legacy `#conv=`) are preserved.
 */
export function stripTokenFromUrl() {
  const url = new URL(location.href);
  if (!url.hash) return;
  const params = new URLSearchParams(url.hash.replace(/^#/, ''));
  if (!params.has('token')) return;
  params.delete('token');
  const rest = params.toString();
  history.replaceState(null, '', url.pathname + url.search + (rest ? '#' + rest : ''));
}

/**
 * Announce the active conversation id to the embedding parent (the
 * extension panel) so it can restore it when the panel is re-opened.
 * No-ops when not framed or when posting fails.
 * @param {string|null|undefined} convId
 * @param {{postMessage: (message: any, targetOrigin: string) => void}|null} parent
 *   Normally `window.parent` when framed, else null. Tests inject a stub.
 * @returns {boolean} whether a message was posted.
 */
export function announceConversationToParent(convId, parent) {
  if (!convId || !parent) return false;
  try {
    parent.postMessage({ type: 'decafclaw:conversation', convId }, '*');
    return true;
  } catch {
    return false;
  }
}
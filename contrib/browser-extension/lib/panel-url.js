/**
 * Build the iframe URL the side panel loads: the configured server origin
 * with the remembered conversation as `?conv=` and the auth token as a URL
 * fragment (`#token=`). Fragments are never transmitted to the server, so
 * the token cannot leak into access logs, proxies, or the CORS surface —
 * the framed Web UI consumes it once at init (see
 * `src/decafclaw/web/static/lib/embed-bridge.js`).
 *
 * @param {string} baseUrl e.g. "http://127.0.0.1:18880"
 * @param {string} token the `dfc_` access token
 * @param {string|null|undefined} convId remembered conversation, if any
 * @returns {string} the URL to load in the panel iframe
 */
export function buildPanelUrl(baseUrl, token, convId) {
  const url = new URL(baseUrl);
  if (convId) url.searchParams.set('conv', convId);
  url.hash = 'token=' + encodeURIComponent(token);
  return url.toString();
}
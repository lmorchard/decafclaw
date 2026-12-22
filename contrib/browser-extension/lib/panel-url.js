/**
 * Build the iframe URL the side panel loads: the configured server origin
 * with the remembered conversation as `?conv=` (which the Web UI reads via
 * `lib/conversation-url.js`) and the auth token as a URL fragment
 * (`#token=`). Fragments are never transmitted to the server, so the token
 * cannot leak into access logs, proxies, or the CORS surface — the framed
 * Web UI consumes it once at init (see issue #2781 for the server-side
 * token handshake).
 *
 * A path or query on the configured base URL is ignored: the daemon serves
 * the Web UI at the origin root, so anything else is a typo, not a
 * subpath deployment.
 *
 * @param {string} baseUrl e.g. "http://127.0.0.1:18880"
 * @param {string} token the `dfc_` access token
 * @param {string|null|undefined} convId remembered conversation, if any
 * @returns {string} the URL to load in the panel iframe
 */
export function buildPanelUrl(baseUrl, token, convId) {
  const origin = new URL(baseUrl).origin;
  const url = new URL(`${origin}/`);
  if (convId) url.searchParams.set('conv', convId);
  url.hash = 'token=' + encodeURIComponent(token);
  return url.toString();
}
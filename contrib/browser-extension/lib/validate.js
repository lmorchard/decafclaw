// Loopback hostnames the extension will frame or send tokens to. A typo'd
// or hostile options value must not be able to point the panel (and the
// stored token) at a remote origin.
const LOOPBACK_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '[::1]']);

/**
 * True when `value` parses as an http(s) URL on a loopback host — the only
 * servers this extension supports.
 * @param {string} value
 * @returns {boolean}
 */
export function isLoopbackHttpUrl(value) {
  if (!value) return false;
  let url;
  try {
    url = new URL(value);
  } catch {
    return false;
  }
  return (url.protocol === 'http:' || url.protocol === 'https:') && LOOPBACK_HOSTNAMES.has(url.hostname);
}
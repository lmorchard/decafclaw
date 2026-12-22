import { ApiError, DefaultService } from './api-client/index.js';
import { apiCall, clearSessionToken, storeSessionToken } from './api.js';

/**
 * Whether this page runs inside a frame (the extension panel's iframe).
 * A cross-origin parent throws on ``window.top`` access — the throw itself
 * proves framing, so it counts as framed.
 * @returns {boolean}
 */
function isFramed() {
  try {
    return window.self !== window.top;
  } catch {
    return true;
  }
}

/**
 * Bootstrap the framed-UI token handoff (#2781).
 *
 * The extension panel embeds the Web UI in an iframe of ``http://127.0.0.1``
 * and passes its ``dfc_`` token as a ``#token=…`` URL fragment. When this
 * page runs inside a frame, the token is stored in ``sessionStorage`` (see
 * api.js) so every API request can carry it as ``Authorization: Bearer`` and
 * ``/ws/chat`` can take it as ``?token=``. The fragment is stripped from the
 * address bar unconditionally — before any request is made — so the token
 * never lingers in the URL or history; a top-level page ignores the fragment
 * entirely (bootstrap stores nothing, and the login view shows).
 *
 * Called once at app startup, before the first request or WebSocket connect.
 */
export function bootstrapFragmentToken() {
  const hash = window.location.hash;
  if (!hash) return;
  const params = new URLSearchParams(hash.replace(/^#/, ''));
  if (!params.has('token')) return;
  const token = params.get('token') || '';
  params.delete('token');
  const rest = params.toString();
  const target = window.location.pathname + window.location.search + (rest ? `#${rest}` : '');
  window.history.replaceState(null, '', target);
  if (token && isFramed()) storeSessionToken(token);
}

/**
 * REST client for authentication.
 * @fires AuthClient#login
 * @fires AuthClient#logout
 */
export class AuthClient extends EventTarget {
  /** @type {string|null} */
  #currentUser = null;

  /** @returns {string|null} */
  get currentUser() {
    return this.#currentUser;
  }

  /**
   * Check if there's an active session.
   * @returns {Promise<string|null>} username or null
   */
  async checkSession() {
    const result = await apiCall(() => DefaultService.authMeApiAuthMeGet());
    if (result.ok && result.data) {
      this.#currentUser = result.data.username;
      return result.data.username;
    }
    // not authenticated (or the probe failed) — either way there is no session.
    this.#currentUser = null;
    return null;
  }

  /**
   * Login with a token.
   * @param {string} token
   * @returns {Promise<string>} username
   * @throws {Error} on invalid token
   */
  async login(token) {
    const result = await apiCall(() => DefaultService.authLoginApiAuthLoginPost({ token }));
    if (!result.ok) {
      // A server rejection means the token is invalid; other failures propagate.
      if (result.error instanceof ApiError) throw new Error('Invalid token');
      throw result.error;
    }
    const data = result.data;
    this.#currentUser = data.username;
    this.dispatchEvent(new CustomEvent('login', { detail: { username: data.username } }));
    return data.username;
  }

  /**
   * Logout and clear session.
   * @returns {Promise<void>}
   */
  async logout() {
    await DefaultService.authLogoutApiAuthLogoutPost(true);
    // Framed UIs authenticate with the stored bearer token (#2781); clearing
    // only the server cookie would leave them authenticated on the next call.
    clearSessionToken();
    this.#currentUser = null;
    this.dispatchEvent(new CustomEvent('logout'));
  }
}

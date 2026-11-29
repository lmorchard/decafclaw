import { ApiError, DefaultService } from './api-client/index.js';
import { apiCall } from './api.js';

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
    this.#currentUser = null;
    this.dispatchEvent(new CustomEvent('logout'));
  }
}

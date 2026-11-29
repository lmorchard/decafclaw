import { ApiError, DefaultService } from './api-client/index.js';
import { apiCall } from './api.js';

/** Redirect only an HTTP authentication failure; leave transport errors rejected.
 * @param {() => void} redirect
 * @returns {Promise<void>}
 */
export async function checkVaultSession(redirect = () => { window.location.href = '/'; }) {
  const result = await apiCall(() => DefaultService.authMeApiAuthMeGet(true));
  if (!result.ok) {
    // Redirect only an HTTP authentication failure; leave transport errors rejected.
    if (!(result.error instanceof ApiError)) throw result.error;
    redirect();
  }
}

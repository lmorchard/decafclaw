import { ApiError, OpenAPI } from './api-client/index.js';

/**
 * sessionStorage key for the framed-UI bearer token (#2781). The extension
 * panel embeds the Web UI in an iframe, where the ``SameSite=Lax`` session
 * cookie is not sent; the panel's URL carries ``#token=dfc_…`` instead and
 * {@link bootstrapFragmentToken} (auth-client.js) parks it here for the
 * iframe origin. sessionStorage — not localStorage — so the token dies with
 * the tab and never lands on disk.
 */
const FRAME_TOKEN_KEY = 'decafclaw_frame_token';

/**
 * The framed-UI bearer token, or null when none is stored.
 * @returns {string|null}
 */
export function getSessionToken() {
  try {
    return window.sessionStorage.getItem(FRAME_TOKEN_KEY);
  } catch {
    /* sessionStorage unavailable (private mode, sandboxed iframe) */
    return null;
  }
}

/**
 * Store the framed-UI bearer token for this tab's iframe origin.
 * @param {string} token
 */
export function storeSessionToken(token) {
  try {
    window.sessionStorage.setItem(FRAME_TOKEN_KEY, token);
  } catch {
    /* sessionStorage unavailable — the frame falls back to its cookie/login */
  }
}

/**
 * Clear the stored framed-UI bearer token (logout).
 */
export function clearSessionToken() {
  try {
    window.sessionStorage.removeItem(FRAME_TOKEN_KEY);
  } catch {
    /* sessionStorage unavailable */
  }
}

// Every generated client call resolves its auth through the OpenAPI config:
// when a framed token is stored, each request carries it as
// `Authorization: Bearer dfc_…` (#2781). With nothing stored the resolver
// yields undefined and ordinary cookie-based tabs are untouched. (The
// generated `Resolver` type is Promise-shaped, so the resolver is async.)
OpenAPI.TOKEN = async () => getSessionToken() ?? undefined;

/**
 * Shared REST result wrapper (#1415).
 *
 * The generated API client rejects with `ApiError` on an HTTP error status,
 * and with a TypeError / SyntaxError on transport or body-decode failure.
 * Callers historically handled those three classes inconsistently — some
 * silently swallowed an `ApiError`, others logged it differently — so a 500
 * on a listing left the UI empty with no feedback. This module normalizes
 * every generated client call into one result shape so callers branch on
 * `ok` and surface the failure uniformly (error state, toast, …).
 */

/**
 * One result shape for every generated client call. Exactly one of `data`
 * and `error` is set: a resolved call carries the decoded body, a rejected
 * one (HTTP status, transport, or decode failure) carries its error.
 *
 * A single object type rather than a discriminated union: the project's
 * non-strict tsconfig does not narrow on boolean-literal discriminants in
 * JSDoc, so callers branch on `ok` and read the matching property.
 *
 * @template T
 * @typedef {object} ApiCallResult<T>
 * @property {boolean} ok - false when the call rejected (HTTP, transport, or decode failure)
 * @property {Error} [error] - set when ok is false: the ApiError for HTTP status failures; the original rejection otherwise
 * @property {T} [data] - set when ok is true: the decoded response body
 */

/**
 * Run a generated client call, converting any rejection into a uniform result.
 * Never throws: every failure mode resolves to `{ok: false, error}`.
 *
 * @template T
 * @param {() => Promise<T>} call - zero-argument thunk returning the generated client's promise
 * @returns {Promise<ApiCallResult<T>>}
 */
export async function apiCall(call) {
  try {
    const data = await call();
    return { ok: true, data };
  } catch (err) {
    const error = err instanceof Error ? err : new Error(String(err));
    return { ok: false, error };
  }
}

/**
 * Human-readable text for a failed call's error, suitable for UI display.
 * Prefers the server's own message (the `error` or FastAPI `detail` JSON
 * field) with the HTTP status, then a transport-level description.
 *
 * @param {Error} err - the error from a failed apiCall()
 * @returns {string}
 */
export function apiErrorMessage(err) {
  if (err instanceof ApiError) {
    const body = err.body;
    const serverMessage = (body && typeof body === 'object' && !Array.isArray(body))
      ? /** @type {any} */ (body).error ?? /** @type {any} */ (body).detail
      : undefined;
    if (typeof serverMessage === 'string' && serverMessage) return `${serverMessage} (${err.status})`;
    return `Request failed (HTTP ${err.status})`;
  }
  if (err instanceof TypeError) return 'Could not reach the server';
  if (err instanceof SyntaxError) return 'Invalid response from server';
  return err.message || 'Request failed';
}

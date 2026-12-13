/**
 * Turn thrown errors into messages a normal user can act on.
 *
 * API calls throw `ApiError` (with the HTTP status) and `fetch` throws a
 * `TypeError("Network request failed")` when there is no connection.  Neither
 * raw message ("HTTP 502", "Network request failed") helps a user, so screens
 * call `userMessage()` instead of showing `err.message` directly.
 */

import { t } from "../i18n";
import { ApiError } from "../services/apiError";

export { ApiError };

/** True when the error means the device could not reach the server at all. */
export function isNetworkError(err: unknown): boolean {
  if (!(err instanceof Error)) return false;
  return err.name === "TypeError" && /network request failed|failed to fetch|load failed/i.test(err.message);
}

/**
 * Return a localized, user-facing message for `err`.
 *
 * Server-provided `detail` texts for client errors (4xx except 401) are kept,
 * because they usually explain what to fix (e.g. "Email already registered").
 * Everything else maps to a short localized message, or to `fallbackKey`.
 */
export function userMessage(err: unknown, fallbackKey = "errors.generic"): string {
  if (isNetworkError(err)) return t("errors.network");
  if (err instanceof ApiError) {
    if (err.status === 401) return t("errors.session_expired");
    if (err.status >= 500) return t("errors.server");
    if (err.message && !/^HTTP \d+$/.test(err.message)) return err.message;
  }
  return t(fallbackKey);
}

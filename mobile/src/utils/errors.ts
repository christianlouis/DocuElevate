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
  if (err.name === "AbortError") return true;
  // Native uploads (FileSystem.uploadAsync) reject with the NSURLError text.
  if (/internet connection appears to be offline|could not connect to the server|network connection was lost/i.test(err.message)) {
    return true;
  }
  return (
    err.name === "TypeError" &&
    /network request failed|network request timed out|failed to fetch|load failed|timed out/i.test(err.message)
  );
}

/** True when the request took too long (slow uplink, large upload). */
export function isTimeoutError(err: unknown): boolean {
  return err instanceof Error && /timed out|timeout/i.test(err.message);
}

/**
 * Short technical reason for an error, shown in small print under a generic
 * message.  The app has no crash reporting, so this is how a screenshot from
 * a user tells us what actually went wrong ("HTTP 413", "TypeError: …").
 */
export function errorDetail(err: unknown): string | undefined {
  if (err instanceof ApiError) return `HTTP ${err.status}`;
  if (err instanceof Error) return `${err.name}: ${err.message}`.slice(0, 160);
  if (typeof err === "string") return err.slice(0, 160);
  return undefined;
}

/**
 * Return a localized, user-facing message for `err`.
 *
 * Server-provided `detail` texts for client errors (4xx except 401) are kept,
 * because they usually explain what to fix (e.g. "Email already registered").
 * Everything else maps to a short localized message, or to `fallbackKey`.
 */
export function userMessage(err: unknown, fallbackKey = "errors.generic"): string {
  if (isTimeoutError(err)) return t("errors.timeout");
  if (isNetworkError(err)) return t("errors.network");
  if (err instanceof ApiError) {
    if (err.status === 401) return t("errors.session_expired");
    if (err.status === 413) return t("errors.too_large");
    if (err.status >= 500) return t("errors.server");
    if (err.message && !/^HTTP \d+$/.test(err.message)) return err.message;
  }
  return t(fallbackKey);
}

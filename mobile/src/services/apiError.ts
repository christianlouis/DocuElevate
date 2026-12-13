/**
 * Error type for failed API responses.
 *
 * Kept in its own module without UI imports so the API client stays loadable
 * in plain Node tests (see tests/auth-contract.cjs).
 */

/** Error thrown by the API client for non-2xx responses. */
export class ApiError extends Error {
  /** HTTP status code of the failed response. */
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

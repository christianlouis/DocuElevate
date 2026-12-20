/**
 * Links from the app to the web pages where setup and account settings live.
 *
 * Pure helpers (no UI imports) so plain Node tests can load this module
 * (see scripts/web-links.test.mjs).  The paths come from
 * app/views/account_nav.py and app/views/main_nav.py.
 */

export interface WebLink {
  key: "setup" | "privacy" | "pdf_passwords" | "tribes" | "separator_sheets";
  path: string;
}

export const WEB_LINKS: WebLink[] = [
  { key: "setup", path: "/setup/overview" },
  { key: "privacy", path: "/account/privacy" },
  { key: "pdf_passwords", path: "/account/pdf-passwords" },
  { key: "tribes", path: "/account/tribes" },
  { key: "separator_sheets", path: "/account/separator-sheets" },
];

/**
 * Build the page URL from the stored server address.  Only the path is added:
 * no token, no query string.  Returns null when the server address is not an
 * http(s) address.
 */
export function webUrl(baseUrl: string, path: string): string | null {
  const trimmed = baseUrl.trim().replace(/\/+$/, "");
  if (!/^https?:\/\/[^\s?#]+$/i.test(trimmed)) return null;
  if (!path.startsWith("/") || /[?#\s]/.test(path)) return null;
  return `${trimmed}${path}`;
}

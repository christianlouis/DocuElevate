/**
 * Native intent hook for expo-router.
 *
 * iOS "Open In…" / "Copy to DocuElevate" (CFBundleDocumentTypes) and Android
 * SEND intents launch the app with a `file://` or `content://` URL. Without
 * this hook expo-router tries to resolve that filesystem path as an in-app
 * route. File names chosen by other apps (for example bank statements with
 * `%`, `#`, `?` or non-ASCII characters) can make that route parsing throw
 * before the root navigator is ready. In a release build such an early,
 * unhandled JavaScript error is fatal and the app aborts on launch.
 *
 * Shared files are never routes. They are handed to ShareContext by the
 * Linking listener in `_layout.tsx`, so routing only needs to land on the
 * root route. Any unexpected error here also falls back to the root route
 * instead of crashing the app.
 */

const SHARED_FILE_SCHEME = /^(file|content):\/\//i;

export function redirectSystemPath({ path }: { path: string; initial: boolean }): string {
  try {
    if (typeof path !== "string" || SHARED_FILE_SCHEME.test(path)) return "/";
    return path;
  } catch {
    return "/";
  }
}

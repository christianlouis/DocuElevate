/**
 * Multipart file upload that does not go through `fetch`.
 *
 * Since Expo SDK 58 the global `fetch` is `expo/fetch`, which rejects React
 * Native's `{ uri, name, type }` FormData parts ("Unsupported FormDataPart
 * implementation").  Every upload from the app failed with that error.
 * `FileSystem.uploadAsync` builds the multipart body natively from the file on
 * disk instead, independent of which `fetch` is installed.
 *
 * The native side takes the part's filename from the last path component, so
 * the file is copied into a fresh temporary folder under the name the server
 * should see.
 */

import * as FileSystem from "expo-file-system/legacy";
import { ApiError } from "./apiError";

/** Characters that would break the Content-Disposition header or a path. */
const UNSAFE_FILENAME_CHARS = /[/\\"\r\n\u0000-\u001f]/g;

/** Make `filename` safe as a path component and a multipart filename. */
export function uploadFilename(filename: string): string {
  const cleaned = filename.replace(UNSAFE_FILENAME_CHARS, "_").replace(/^\.+/, "").trim();
  return cleaned || "upload";
}

/** Server error text from a response body, if it is FastAPI's `{ "detail": "..." }`. */
export function errorDetailFromBody(status: number, body: string): string {
  try {
    const parsed = JSON.parse(body) as { detail?: unknown };
    if (typeof parsed?.detail === "string" && parsed.detail) return parsed.detail;
  } catch {
    // not JSON (e.g. a proxy error page)
  }
  return `HTTP ${status}`;
}

/**
 * POST `fileUri` as the multipart field `file` to `url`.
 *
 * @returns the parsed JSON response.
 * @throws ApiError for a non-2xx response.
 */
export async function uploadMultipart<T>(options: {
  url: string;
  fileUri: string;
  filename: string;
  mimeType?: string;
  headers?: Record<string, string>;
  /** Extra multipart form fields sent next to the file. */
  parameters?: Record<string, string>;
  /** Called while the file is sent, with the share that is out (0 to 1). */
  onSent?: (share: number) => void;
}): Promise<T> {
  const folder = `${FileSystem.cacheDirectory}upload-${Date.now()}-${Math.random().toString(36).slice(2, 8)}/`;
  const staged = `${folder}${encodeURIComponent(uploadFilename(options.filename))}`;
  await FileSystem.makeDirectoryAsync(folder, { intermediates: true });
  try {
    await FileSystem.copyAsync({ from: options.fileUri, to: staged });
    const uploadOptions: FileSystem.FileSystemUploadOptions = {
      httpMethod: "POST",
      uploadType: FileSystem.FileSystemUploadType.MULTIPART,
      sessionType: FileSystem.FileSystemSessionType.FOREGROUND,
      fieldName: "file",
      mimeType: options.mimeType || "application/octet-stream",
      headers: options.headers ?? {},
      ...(options.parameters ? { parameters: options.parameters } : {}),
    };
    const { onSent } = options;
    const result = onSent
      ? await FileSystem.createUploadTask(options.url, staged, uploadOptions, (sent) => {
          if (sent.totalBytesExpectedToSend > 0) onSent(sent.totalBytesSent / sent.totalBytesExpectedToSend);
        }).uploadAsync()
      : await FileSystem.uploadAsync(options.url, staged, uploadOptions);
    if (!result) throw new Error("Upload was cancelled");
    if (result.status < 200 || result.status >= 300) {
      throw new ApiError(errorDetailFromBody(result.status, result.body), result.status);
    }
    return (result.body ? JSON.parse(result.body) : undefined) as T;
  } finally {
    await FileSystem.deleteAsync(folder, { idempotent: true }).catch(() => undefined);
  }
}

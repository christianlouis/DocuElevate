/**
 * Download a document into the cache so it can be shown or shared.
 *
 * Shared by the file detail screen and the metadata edit screen.
 */

import * as FileSystem from "expo-file-system/legacy";
import { t } from "../i18n";
import api from "./api";
import type { FileDetail } from "./api";

/** Build a cache file name that keeps the user-facing name for the share sheet. */
function viewerFileName(originalName: string, version: "processed" | "original"): string {
  const base = originalName.replace(/\.[^.]+$/, "").replace(/[^\w.\- ]+/g, "_").slice(0, 80) || "document";
  if (version === "processed") return `${base}.pdf`;
  const ext = (originalName.match(/\.([A-Za-z0-9]{1,5})$/)?.[1] ?? "pdf").toLowerCase();
  return `${base}.${ext}`;
}

/** Download the processed PDF (or the original) and return its local URI and MIME type. */
export async function downloadDocumentFile(detail: FileDetail): Promise<{ uri: string; mimeType: string }> {
  if (!FileSystem.cacheDirectory) throw new Error(t("file_detail.open_failed"));
  const versions: ("processed" | "original")[] =
    detail.files_on_disk.processed === false ? ["original"] : ["processed", "original"];
  const dir = `${FileSystem.cacheDirectory}docuelevate-view/`;
  await FileSystem.makeDirectoryAsync(dir, { intermediates: true }).catch(() => undefined);

  let lastStatus = 0;
  for (const version of versions) {
    if (version === "original" && !detail.files_on_disk.original) continue;
    const target = `${dir}${detail.file.id}-${viewerFileName(detail.file.original_filename, version)}`;
    await FileSystem.deleteAsync(target, { idempotent: true });
    const { url, headers } = await api.getDocumentRequest(detail.file.id, version);
    const result = await FileSystem.downloadAsync(url, target, { headers });
    if (result.status === 200) {
      const mimeType = version === "processed" ? "application/pdf" : detail.file.mime_type || "application/pdf";
      return { uri: result.uri, mimeType };
    }
    lastStatus = result.status;
    await FileSystem.deleteAsync(target, { idempotent: true });
  }
  throw new Error(lastStatus === 404 ? t("file_detail.document_unavailable") : t("file_detail.open_failed"));
}

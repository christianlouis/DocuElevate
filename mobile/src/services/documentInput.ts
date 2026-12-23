/**
 * Get documents from the camera, the photo library or the Files app.
 *
 * Shared by the upload screen and the conversation in "Needs you", so both
 * scan, name and upload documents the same way.
 */

import * as DocumentPicker from "expo-document-picker";
import * as FileSystem from "expo-file-system/legacy";
import * as ImagePicker from "expo-image-picker";
import { Alert } from "react-native";
import { t } from "../i18n";
import { userMessage } from "../utils/errors";
import { ScannerUnavailableError, scanDocumentToPdf, scanFilename } from "./documentScanner";

export interface PickedDocument {
  uri: string;
  filename: string;
  mimeType?: string;
}

/**
 * Scan a document with the camera.  Returns null when the user cancels or the
 * camera cannot be used; the user has been told why in that case.
 */
export async function captureDocument(): Promise<PickedDocument | null> {
  const { status } = await ImagePicker.requestCameraPermissionsAsync();
  if (status !== "granted") {
    Alert.alert(t("upload.camera_access_title"), t("upload.camera_access_msg"));
    return null;
  }

  // Preferred: the system document scanner (edge detection, several pages,
  // one PDF per document).
  try {
    const scan = await scanDocumentToPdf();
    return scan ? { ...scan, mimeType: "application/pdf" } : null;
  } catch (err: unknown) {
    if (!(err instanceof ScannerUnavailableError)) {
      Alert.alert(t("upload.scan_failed"), userMessage(err, "upload.scan_failed_msg"));
      return null;
    }
    // Builds without the native scanner fall back to a single photo.
    console.warn("[scan] document scanner unavailable, using the camera", err);
  }

  const result = await ImagePicker.launchCameraAsync({
    mediaTypes: ["images"],
    quality: 0.9,
    allowsEditing: false,
  });
  if (result.canceled || result.assets.length === 0) return null;
  return {
    uri: result.assets[0].uri,
    filename: scanFilename().replace(/\.pdf$/, ".jpg"),
    mimeType: "image/jpeg",
  };
}

/** Choose photos from the library. */
export async function pickPhotos(): Promise<PickedDocument[]> {
  const { status } = await ImagePicker.requestMediaLibraryPermissionsAsync();
  if (status !== "granted") {
    Alert.alert(t("upload.photo_access_title"), t("upload.photo_access_msg"));
    return [];
  }

  const result = await ImagePicker.launchImageLibraryAsync({
    mediaTypes: ["images"],
    quality: 0.9,
    allowsEditing: false,
    allowsMultipleSelection: true,
  });
  if (result.canceled) return [];
  return result.assets.map((asset, i) => {
    // Derive extension from MIME type so the filename matches the actual format
    const ext = asset.mimeType?.split("/")[1]?.replace("jpeg", "jpg") ?? "jpg";
    return {
      uri: asset.uri,
      filename: asset.fileName ?? `photo_${Date.now()}_${i}.${ext}`,
      mimeType: asset.mimeType ?? "image/jpeg",
    };
  });
}

/** Choose files from the Files app. */
export async function pickFiles(): Promise<PickedDocument[]> {
  try {
    const result = await DocumentPicker.getDocumentAsync({
      type: "*/*",
      multiple: true,
      copyToCacheDirectory: true,
    });
    if (result.canceled) return [];
    return result.assets.map((asset) => ({ uri: asset.uri, filename: asset.name, mimeType: asset.mimeType ?? undefined }));
  } catch (err: unknown) {
    Alert.alert(t("upload.file_picker_error"), err instanceof Error ? err.message : t("upload.file_picker_error_msg"));
    return [];
  }
}

/**
 * Ensure a file URI is accessible for upload.
 *
 * Files received via the iOS Share Sheet / "Open In…" may reference paths
 * outside the app's sandbox or use security-scoped URLs that React Native's
 * fetch cannot read directly.  This helper copies such files to the app's
 * cache directory so the upload can proceed reliably.
 *
 * URIs from expo-image-picker and expo-document-picker are already in the
 * app's cache and are returned unchanged.
 */
export async function ensureLocalUri(uri: string, filename: string): Promise<string> {
  // Android content:// URIs are handled natively by React Native's fetch.
  if (!uri.startsWith("file://")) return uri;

  // Files already in the app's cache or documents directory are accessible.
  const cacheDir = FileSystem.cacheDirectory;
  const docDir = FileSystem.documentDirectory;
  if (cacheDir && uri.startsWith(cacheDir)) return uri;
  if (docDir && uri.startsWith(docDir)) return uri;

  // External file (e.g. from iOS Inbox or security-scoped URL) – copy to
  // cache so the upload has guaranteed read access.
  const safeName = filename.replace(/[^a-zA-Z0-9._-]/g, "_");
  const destUri = `${cacheDir}shared_${Date.now()}_${safeName}`;
  try {
    await FileSystem.copyAsync({ from: uri, to: destUri });
    return destUri;
  } catch (copyErr) {
    // Copy failed – fall back to the original URI (might work for some paths).
    console.warn("[ensureLocalUri] copyAsync failed:", { from: uri, to: destUri, error: copyErr });
    return uri;
  }
}

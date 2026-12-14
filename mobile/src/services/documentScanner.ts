/**
 * Multi-page document scanning.
 *
 * Opens the system document scanner (VisionKit on iOS, ML Kit on Android):
 * automatic edge detection, perspective correction and several pages in one
 * session.  The cropped pages are combined into a single PDF, so a
 * three-page letter becomes one document in DocuElevate instead of three.
 */

import * as FileSystem from "expo-file-system/legacy";
import { PDFDocument } from "pdf-lib";

/** Thrown when the native scanner is not part of the running build. */
export class ScannerUnavailableError extends Error {
  constructor(cause?: unknown) {
    super("The document scanner is not available in this build");
    this.name = "ScannerUnavailableError";
    if (cause !== undefined) (this as { cause?: unknown }).cause = cause;
  }
}

/** Long side of an A4 page in PDF points; pages are scaled to roughly A4. */
const A4_LONG_SIDE_PT = 842;

/**
 * Long side of a scanned page in pixels before it goes into the PDF.  About
 * 200 dpi on A4: sharp enough for OCR, but a page is a few hundred KB instead
 * of the 3–5 MB a full-resolution camera image takes.  Large scans failed to
 * upload on slow connections (December 2026).
 */
export const MAX_PAGE_LONG_SIDE_PX = 2200;

/** JPEG quality for the shrunk pages (0–1). */
export const PAGE_JPEG_QUALITY = 0.6;

interface ScannerModule {
  scanDocument(options: { croppedImageQuality?: number; responseType?: string }): Promise<{
    scannedImages?: string[];
    status?: string;
  }>;
}

/**
 * Load the native scanner lazily.  The module throws on import when its native
 * side is missing (e.g. Expo Go or an older build), and the app has no crash
 * reporting, so it must never be imported at the top level.
 */
function loadScanner(): ScannerModule {
  try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    return require("react-native-document-scanner-plugin").default as ScannerModule;
  } catch (error) {
    throw new ScannerUnavailableError(error);
  }
}

/** Normalize a scanner result path to a file:// URI. */
export function toFileUri(path: string): string {
  if (path.startsWith("file://")) return path;
  return `file://${path.startsWith("/") ? "" : "/"}${path}`;
}

/** File name for a scan, e.g. "Scan 2026-12-13 19-42.pdf". */
export function scanFilename(date: Date = new Date()): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  return `Scan ${day} ${pad(date.getHours())}-${pad(date.getMinutes())}.pdf`;
}

/** Target size for a page image, keeping its aspect ratio; null when it is small enough. */
export function shrinkSize(width: number, height: number): { width: number; height: number } | null {
  const longSide = Math.max(width, height);
  if (longSide <= MAX_PAGE_LONG_SIDE_PX) return null;
  const scale = MAX_PAGE_LONG_SIDE_PX / longSide;
  return { width: Math.round(width * scale), height: Math.round(height * scale) };
}

interface ImageRefLike {
  width: number;
  height: number;
  saveAsync(options: { compress?: number; format?: string }): Promise<{ uri: string }>;
  release?: () => void;
}

interface ManipulatorModule {
  ImageManipulator: {
    manipulate(uri: string): {
      resize(size: { width?: number | null; height?: number | null }): unknown;
      renderAsync(): Promise<ImageRefLike>;
      release?: () => void;
    };
  };
  SaveFormat: { JPEG: string };
}

/**
 * Downscale and recompress one page image.  Returns the original URI when the
 * image manipulator is not available or fails, so a scan never gets lost over
 * this optimisation.
 */
export async function shrinkPage(uri: string): Promise<string> {
  let manipulator: ManipulatorModule;
  try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    manipulator = require("expo-image-manipulator") as ManipulatorModule;
  } catch {
    return uri;
  }
  const refs: { release?: () => void }[] = [];
  try {
    const context = manipulator.ImageManipulator.manipulate(uri);
    refs.push(context);
    let image = await context.renderAsync();
    refs.push(image);
    const size = shrinkSize(image.width, image.height);
    if (size) {
      context.resize(size);
      image = await context.renderAsync();
      refs.push(image);
    }
    const saved = await image.saveAsync({ compress: PAGE_JPEG_QUALITY, format: manipulator.SaveFormat.JPEG });
    return saved.uri;
  } catch (error) {
    console.warn("[scan] could not shrink page, using the original", error);
    return uri;
  } finally {
    for (const ref of refs) {
      try {
        ref.release?.();
      } catch {
        // already released
      }
    }
  }
}

/** Scale an image so its long side is about one A4 page, keeping its aspect ratio. */
export function pageSize(width: number, height: number): { width: number; height: number } {
  const scale = A4_LONG_SIDE_PT / Math.max(width, height, 1);
  return { width: width * scale, height: height * scale };
}

/**
 * Combine JPEG page images into one PDF in the cache directory.
 *
 * @returns the file:// URI of the PDF.
 */
export async function imagesToPdf(imageUris: string[], filename: string): Promise<string> {
  const pdf = await PDFDocument.create();
  for (const uri of imageUris) {
    const base64 = await FileSystem.readAsStringAsync(uri, { encoding: FileSystem.EncodingType.Base64 });
    const image = await pdf.embedJpg(base64);
    const size = pageSize(image.width, image.height);
    const page = pdf.addPage([size.width, size.height]);
    page.drawImage(image, { x: 0, y: 0, width: size.width, height: size.height });
  }
  const target = `${FileSystem.cacheDirectory}${Date.now()}_${filename.replace(/[^a-zA-Z0-9._-]/g, "_")}`;
  await FileSystem.writeAsStringAsync(target, await pdf.saveAsBase64(), {
    encoding: FileSystem.EncodingType.Base64,
  });
  return target;
}

/**
 * Let the user scan one document (one or more pages) and return it as a PDF.
 *
 * @returns the PDF, or null when the user cancelled or scanned no page.
 * @throws ScannerUnavailableError when the build has no native scanner.
 */
export async function scanDocumentToPdf(): Promise<{ uri: string; filename: string } | null> {
  const scanner = loadScanner();
  let result;
  try {
    result = await scanner.scanDocument({ croppedImageQuality: 85, responseType: "imageFilePath" });
  } catch (error) {
    // A missing native module only shows up on the first call with some builds.
    if (error instanceof Error && /TurboModuleRegistry|could not be found|not.*linked/i.test(error.message)) {
      throw new ScannerUnavailableError(error);
    }
    throw error;
  }
  const pages = (result.scannedImages ?? []).map(toFileUri);
  if (result.status === "cancel" || pages.length === 0) return null;

  const filename = scanFilename();
  const shrunk: string[] = [];
  for (const page of pages) shrunk.push(await shrinkPage(page));
  let uri: string;
  try {
    uri = await imagesToPdf(shrunk, filename);
  } finally {
    // The page images are no longer needed once they are in the PDF.
    const temporary = new Set([...pages, ...shrunk]);
    await Promise.all(
      [...temporary].map((file) => FileSystem.deleteAsync(file, { idempotent: true }).catch(() => undefined))
    );
  }
  return { uri, filename };
}

import { Platform } from "react-native";
import { requireOptionalNativeModule } from "expo-modules-core";

/** One document in the picked folder, as the native scan reports it. */
export type FolderEntry = {
  /** Path relative to the picked folder. */
  path: string;
  name: string;
  size: number;
  /** Last change, milliseconds since 1970. */
  modified: number;
  /** The content is only in iCloud; reading the file downloads it first. */
  cloud?: boolean;
};

/** One folder inside the picked folder. */
export type Subfolder = {
  /** Path relative to the picked folder. */
  path: string;
  name: string;
  /** The user added this folder on its own as well, so it has its own scan. */
  separate: boolean;
};

/** How far a running scan is. */
export type ScanProgress = { key: string; visited: number; found: number };

type FolderBridge = {
  addListener(event: "scanProgress", listener: (progress: ScanProgress) => void): { remove(): void };
  pickFolder(key: string): Promise<string | null>;
  getFolder(key: string): Promise<string | null>;
  clearFolder(key: string): Promise<void>;
  /** `included` and `excluded` are the subfolders that differ from `subfolders`; the nearest one above a file decides. */
  scanFolder(
    key: string,
    scanId: string,
    otherKeys: string[],
    subfolders: boolean,
    included: string[],
    excluded: string[]
  ): Promise<FolderEntry[]>;
  /** Stop a running scan; its promise is rejected. */
  cancelScan(scanId: string): Promise<void>;
  /** The folders directly in `path` ("" is the picked folder). */
  listSubfolders(key: string, path: string, otherKeys: string[]): Promise<Subfolder[]>;
  hashFile(key: string, path: string): Promise<string>;
  copyFile(key: string, path: string): Promise<string>;
  discardCopy(uri: string): Promise<void>;
  /** Ask iOS to keep the app running after it is left. `visible` shows a system activity (iOS 26 and later). */
  beginBackgroundRun(title: string, subtitle: string, visible: boolean): Promise<void>;
  updateBackgroundRun(work: number, total: number, subtitle: string): Promise<void>;
  endBackgroundRun(): Promise<void>;
};

const native = Platform.OS === "ios" ? requireOptionalNativeModule<FolderBridge>("DocuElevateFolder") : undefined;

/** True when this build can use a phone folder as a source (iOS builds with the native module). */
export const folderSourceAvailable = Boolean(native);

/** The native bridge, or null in Expo Go, on Android and on the web. */
export function folderBridge(): FolderBridge | null {
  return native ?? null;
}

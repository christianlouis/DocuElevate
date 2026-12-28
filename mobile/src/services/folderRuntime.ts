/**
 * What the phone-folder source shares between the screen and background runs:
 * storage, the server connection, which folders are busy, and keeping uploads
 * going after the user leaves the app.
 *
 * Two ways lead to uploads without the app on screen (iOS decides about both):
 *
 * 1. Uploads that started in the open app go on after it is left. From iOS 26
 *    the system shows them as a running activity with progress; older versions
 *    give about half a minute (see `BackgroundRun` in the native module).
 * 2. `runBackgroundSync` looks for new documents when iOS wakes the app, usually
 *    while the phone is idle (see src/backgroundSync.ts).
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { folderBridge } from "@docuelevate/folder-source";
import * as SecureStore from "expo-secure-store";
import { AppState } from "react-native";
import { t } from "../i18n";
import { mimeTypeFromFilename } from "../utils/mimeTypes";
import api, { SECURE_STORE_API_TOKEN_KEY, SECURE_STORE_OWNER_ID_KEY } from "./api";
import {
  createGate,
  createRunProgress,
  emptyState,
  folderKey,
  loadFolders,
  syncFolder,
  type FolderDeps,
  type FolderRef,
  type FolderState,
  type SyncProgress,
} from "./folderSource";
import { nativeRules } from "./subfolders";

/** From this many documents on, iOS shows the upload as an activity; a few files go up without one. */
const VISIBLE_RUN_FILES = 5;
/** How long the open app waits for a background run to stop after its current file. */
const STOP_WAIT_MS = 5000;

export function listKey(ownerId: string): string {
  return `folderSources:${ownerId}`;
}

export function storageKey(ownerId: string): string {
  return `folderSource:${ownerId}`;
}

export function bridgeKey(ownerId: string): string {
  // The native side stores one bookmark per key; keep the key short and plain.
  return ownerId.replace(/[^A-Za-z0-9@._-]/g, "_");
}

/** The account's folders as stored on the phone. */
export async function storedFolders(ownerId: string): Promise<FolderRef[]> {
  const bridge = folderBridge();
  if (!bridge) return [];
  return loadFolders(
    () => AsyncStorage.getItem(listKey(ownerId)),
    () => bridge.getFolder(bridgeKey(ownerId))
  );
}

/** The running native scan per folder key, so it can be stopped. */
const scans = new Map<string, string>();
let scanCount = 0;

/** Stop reading a folder, for example because its subfolders were chosen anew. */
export async function cancelScan(ownerId: string, folderId: string): Promise<void> {
  const scanId = scans.get(folderKey(bridgeKey(ownerId), folderId));
  if (scanId) await folderBridge()?.cancelScan(scanId);
}

/**
 * `cancelled` stops the run and keeps it from saving, because the folder is gone.
 * `superseded` stops it too, but what was uploaded so far is still remembered.
 */
export function makeDeps(
  ownerId: string,
  { id: folderId, rules }: Pick<FolderRef, "id" | "rules">,
  otherIds: () => string[],
  cancelled: () => boolean,
  superseded: () => boolean = () => false
): FolderDeps | null {
  const bridge = folderBridge();
  if (!bridge) return null;
  const key = folderKey(bridgeKey(ownerId), folderId);
  const stateKey = folderKey(storageKey(ownerId), folderId);
  return {
    scan: async () => {
      const { subfolders, included, excluded } = nativeRules(rules);
      const others = otherIds().map((id) => folderKey(bridgeKey(ownerId), id));
      const scanId = `${key}#${(scanCount += 1)}`;
      scans.set(key, scanId);
      try {
        return await bridge.scanFolder(key, scanId, others, subfolders, included, excluded);
      } finally {
        if (scans.get(key) === scanId) scans.delete(key);
      }
    },
    hash: (path) => bridge.hashFile(key, path),
    copy: (path) => bridge.copyFile(key, path),
    discard: (uri) => bridge.discardCopy(uri),
    createBatch: (id, files, bytes) => api.createUploadBatch(id, files, bytes),
    preflight: (batchId, files) => api.preflightUploads(batchId, files),
    upload: (batchId, entry, sha256, uri, onSent) =>
      api.uploadToBatch(batchId, sha256, sha256, uri, entry.name, mimeTypeFromFilename(entry.name), onSent),
    load: async () => {
      const raw = await AsyncStorage.getItem(stateKey);
      if (!raw) return emptyState();
      try {
        return { ...emptyState(), ...(JSON.parse(raw) as FolderState) };
      } catch {
        return emptyState();
      }
    },
    save: async (state) => {
      // A run that ends after its folder was removed must not bring the state back.
      if (!cancelled()) await AsyncStorage.setItem(stateKey, JSON.stringify(state));
    },
    now: () => Date.now(),
    cancelled: () => cancelled() || superseded(),
  };
}

/** Uploads of all folders go one after another, on screen and in the background. */
export const uploadGate = createGate();

// ---------------------------------------------------------------------------
// Jobs started by the open app
// ---------------------------------------------------------------------------

const jobs = new Map<string, Promise<void>>();
const runProgress = createRunProgress();
let runStarted = false;

export function isRunning(key: string): boolean {
  return jobs.has(key);
}

/** Run a folder's job. When the last one ends, iOS is told that the app needs no more time. */
export async function runJob(key: string, job: () => Promise<void>): Promise<void> {
  const running = job();
  jobs.set(key, running);
  try {
    await running;
  } finally {
    jobs.delete(key);
    runProgress.finish(key);
    if (jobs.size === 0) endRun();
  }
}

/** Keep the app running for the uploads and show iOS how far they are. */
export function trackUpload(key: string, progress: SyncProgress): void {
  runProgress.update(key, progress);
  if (runStarted) void folderBridge()?.updateBackgroundRun(...runNumbers());
  else startRun();
}

function runNumbers(): [work: number, total: number, subtitle: string] {
  const { work, done, total } = runProgress.sum();
  return [work, total, t("folder.progress", { done: String(done), total: String(total) })];
}

function startRun(): void {
  // iOS only accepts the request while the app is on screen.
  if (AppState.currentState !== "active") return;
  runStarted = true;
  const [work, total, subtitle] = runNumbers();
  folderBridge()
    ?.beginBackgroundRun(t("folder.background_title"), subtitle, total >= VISIBLE_RUN_FILES)
    .then(() => folderBridge()?.updateBackgroundRun(work, total, subtitle))
    .catch(() => undefined);
}

function endRun(): void {
  runProgress.reset();
  if (!runStarted) return;
  runStarted = false;
  void folderBridge()?.endBackgroundRun();
}

/** Let iOS give the app up to half a minute for one short request, unless a folder run has already asked for time. */
export async function withShortBackgroundTime(work: () => Promise<void>): Promise<void> {
  if (!runStarted) await folderBridge()?.beginBackgroundRun("", "", false).catch(() => undefined);
  try {
    await work();
  } finally {
    if (!runStarted) void folderBridge()?.endBackgroundRun().catch(() => undefined);
  }
}

/** The app is on screen again: ask for background time anew, in case iOS ended it meanwhile. */
export function renewRun(): void {
  if (runStarted && jobs.size > 0) startRun();
}

// ---------------------------------------------------------------------------
// Runs that iOS starts in the background
// ---------------------------------------------------------------------------

let background: { stopped: boolean; done: Promise<void> } | null = null;

/** Upload new documents of all confirmed folders. Called when iOS wakes the app. */
export async function runBackgroundSync(): Promise<void> {
  if (jobs.size > 0) {
    // The open app was paused in the middle of its uploads; they go on by themselves now.
    await Promise.allSettled([...jobs.values()]);
    return;
  }
  if (background || AppState.currentState === "active") return;
  const run = { stopped: false, done: Promise.resolve() };
  run.done = syncAll(() => run.stopped);
  background = run;
  try {
    await run.done;
  } finally {
    background = null;
  }
}

async function syncAll(stopped: () => boolean): Promise<void> {
  const token = await SecureStore.getItemAsync(SECURE_STORE_API_TOKEN_KEY);
  const ownerId = await SecureStore.getItemAsync(SECURE_STORE_OWNER_ID_KEY);
  if (!token || !ownerId || !(await api.loadFromStorage())) return;
  const folders = await storedFolders(ownerId);
  for (const ref of folders) {
    if (stopped()) return;
    const others = folders.filter((folder) => folder.id !== ref.id).map((folder) => folder.id);
    const deps = makeDeps(ownerId, ref, () => others, stopped);
    // Without the first confirmation nothing may leave the phone.
    if (!deps || !(await deps.load()).confirmed) continue;
    // One unreadable folder must not hold up the others.
    await syncFolder(deps, undefined, uploadGate).catch(() => undefined);
  }
}

/** The app is on screen: let a background run stop after its current file, so the screen takes over. */
export async function stopBackgroundSync(): Promise<void> {
  if (!background) return;
  background.stopped = true;
  await Promise.race([
    background.done.catch(() => undefined),
    new Promise<void>((resolve) => setTimeout(resolve, STOP_WAIT_MS)),
  ]);
}

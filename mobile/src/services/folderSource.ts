/**
 * A phone folder (Downloads, a folder in Files) as a document source (#1520).
 *
 * One folder per account. The first scan lists what was found and the user
 * deselects what should stay on the phone; after that, every time the app
 * opens, new or changed files are uploaded without asking. Files on the phone
 * are only read: never moved, changed or deleted.
 *
 * What was already handled is remembered per file (path, size, last change,
 * SHA-256), so later scans only hash files that are new or changed. The server
 * is asked by checksum before uploading, so a document that is already in
 * DocuElevate is skipped. Progress is saved after every file, so a large first
 * scan continues where it stopped when the app was closed.
 */

import type { FolderEntry } from "@docuelevate/folder-source";

export type { FolderEntry };

/** What happened to one file of the folder. */
export type SeenState = "uploaded" | "duplicate" | "skipped";

export type SeenEntry = { size: number; modified: number; sha256?: string; state: SeenState };

/** Per-account state, kept on the phone. */
export type FolderState = {
  /** The user confirmed the first scan; later scans upload without asking. */
  confirmed: boolean;
  seen: Record<string, SeenEntry>;
  lastScan?: number;
};

export type FolderDeps = {
  scan(): Promise<FolderEntry[]>;
  hash(path: string): Promise<string>;
  copy(path: string): Promise<string>;
  discard(uri: string): Promise<void>;
  createBatch(clientBatchId: string, totalFiles: number, totalBytes: number): Promise<string>;
  preflight(batchId: string, files: { client_id: string; sha256: string }[]): Promise<PreflightResult[]>;
  upload(batchId: string, entry: FolderEntry, sha256: string, uri: string): Promise<void>;
  load(): Promise<FolderState>;
  save(state: FolderState): Promise<void>;
  now(): number;
};

export type PreflightResult = { client_id: string; state: string };

export type SyncResult = { uploaded: number; duplicates: number; failed: number; skipped: number };

/** Server limit for one preflight call (app/api/bulk_upload.py MAX_PREFLIGHT_FILES). */
export const PREFLIGHT_CHUNK = 200;

export function emptyState(): FolderState {
  return { confirmed: false, seen: {} };
}

/** Files that are new or changed since they were last handled. */
export function pendingEntries(entries: FolderEntry[], state: FolderState): FolderEntry[] {
  return entries.filter((entry) => {
    const seen = state.seen[entry.path];
    return !seen || seen.size !== entry.size || seen.modified !== entry.modified;
  });
}

/** Total size in bytes. */
export function totalBytes(entries: FolderEntry[]): number {
  return entries.reduce((sum, entry) => sum + Math.max(0, entry.size || 0), 0);
}

/**
 * Mark the files the user deselected on the first scan, so they are never
 * uploaded automatically, and confirm the folder.
 */
export async function confirmFirstScan(deps: FolderDeps, deselected: FolderEntry[]): Promise<FolderState> {
  const state = await deps.load();
  for (const entry of deselected) {
    state.seen[entry.path] = { size: entry.size, modified: entry.modified, state: "skipped" };
  }
  state.confirmed = true;
  await deps.save(state);
  return state;
}

/**
 * Upload `entries` (already filtered to what should go up): hash, ask the
 * server by checksum, upload what is new. Saves progress after every file.
 */
export async function uploadEntries(deps: FolderDeps, entries: FolderEntry[]): Promise<SyncResult> {
  const result: SyncResult = { uploaded: 0, duplicates: 0, failed: 0, skipped: 0 };
  if (entries.length === 0) return result;
  const state = await deps.load();

  const hashed: { entry: FolderEntry; sha256: string }[] = [];
  for (const entry of entries) {
    try {
      hashed.push({ entry, sha256: (await deps.hash(entry.path)).toLowerCase() });
    } catch {
      result.failed += 1;
    }
  }
  if (hashed.length === 0) return result;

  const batchId = await deps.createBatch(
    `folder-${deps.now()}`,
    hashed.length,
    totalBytes(hashed.map((item) => item.entry))
  );

  for (let start = 0; start < hashed.length; start += PREFLIGHT_CHUNK) {
    const chunk = hashed.slice(start, start + PREFLIGHT_CHUNK);
    const answers = await deps.preflight(
      batchId,
      chunk.map((item, index) => ({ client_id: String(start + index), sha256: item.sha256 }))
    );
    const known = new Set(answers.filter((a) => a.state === "duplicate").map((a) => a.client_id));
    for (let index = 0; index < chunk.length; index += 1) {
      const { entry, sha256 } = chunk[index];
      const mark = (seenState: SeenState) => {
        state.seen[entry.path] = { size: entry.size, modified: entry.modified, sha256, state: seenState };
      };
      if (known.has(String(start + index))) {
        mark("duplicate");
        result.duplicates += 1;
        await deps.save(state);
        continue;
      }
      let uri: string | null = null;
      try {
        uri = await deps.copy(entry.path);
        await deps.upload(batchId, entry, sha256, uri);
        mark("uploaded");
        result.uploaded += 1;
        await deps.save(state);
      } catch {
        // Not marked: the next scan tries this file again.
        result.failed += 1;
      } finally {
        if (uri) await deps.discard(uri).catch(() => undefined);
      }
    }
  }
  return result;
}

/**
 * The scan that runs when the app opens. Before the first scan is confirmed it
 * only reports what it found; afterwards it uploads new and changed files.
 */
export async function syncFolder(
  deps: FolderDeps
): Promise<{ pending: FolderEntry[]; result: SyncResult | null }> {
  const state = await deps.load();
  const entries = await deps.scan();
  const pending = pendingEntries(entries, state);
  if (!state.confirmed) return { pending, result: null };
  const result = await uploadEntries(deps, pending);
  const after = await deps.load();
  after.lastScan = deps.now();
  await deps.save(after);
  return { pending: [], result };
}

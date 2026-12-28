/**
 * A phone folder (Downloads, a folder in Files) as a document source (#1520).
 *
 * An account can have several folders, each with its own state. The first scan
 * of a folder lists what was found and the user
 * deselects what should stay on the phone; after that, every time the app
 * opens, new or changed files are uploaded without asking. Files on the phone
 * are only read: never moved, changed or deleted.
 *
 * What was already handled is remembered per file (path, size, last change,
 * SHA-256), so later scans only hash files that are new or changed. The server
 * is asked by checksum before uploading, so a document that is already in
 * DocuElevate is skipped. Progress is saved after every file, so a large first
 * scan continues where it stopped when the app was closed.
 *
 * A file the server refuses for good (wrong type, damaged, too large) is
 * remembered with the reason and left alone until it changes or the user asks
 * for a new check.
 */

import type { FolderEntry } from "@docuelevate/folder-source";
import type { FolderRules } from "./subfolders";

export type { FolderEntry };

/** What happened to one file of the folder. */
export type SeenState = "uploaded" | "duplicate" | "skipped" | "rejected";

/** Why the server refuses a file for good. */
export type RejectReason = "too_large" | "type" | "content";

export type SeenEntry = {
  size: number;
  modified: number;
  sha256?: string;
  state: SeenState;
  /** Only with state "rejected". */
  reason?: RejectReason;
};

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
  upload(
    batchId: string,
    entry: FolderEntry,
    sha256: string,
    uri: string,
    /** Share of the file that is sent, 0 to 1. */
    onSent: (share: number) => void
  ): Promise<void>;
  load(): Promise<FolderState>;
  save(state: FolderState): Promise<void>;
  now(): number;
  /** True once the user removed the folder or chose its subfolders anew: stop after the current file. */
  cancelled?(): boolean;
  /** Longest wait for reading one file; the default is FILE_TIMEOUT_MS. */
  fileTimeoutMs?: number;
};

export type PreflightResult = { client_id: string; state: string };

export type SyncResult = { uploaded: number; duplicates: number; failed: number; skipped: number };

/** Where a running upload stands, for the progress display. */
export type SyncProgress = {
  phase: "checking" | "uploading";
  /** Files finished so far: uploaded, already known or failed. */
  done: number;
  total: number;
  /** Of the finished files: how many were new and how many the server already had. */
  uploaded: number;
  duplicates: number;
  /** Finished work in files, with parts of files, so it also moves while one large file is sent. */
  work: number;
  /** The file being worked on. */
  name: string;
  /** iOS has to fetch this file from iCloud first, which can take a while. */
  cloud: boolean;
};

export type ProgressListener = (progress: SyncProgress) => void;

/**
 * Files hashed and checked together before they are uploaded. Small, so uploads
 * start quickly and closing the app loses little work. The server accepts up to
 * 200 per preflight call (app/api/bulk_upload.py MAX_PREFLIGHT_FILES).
 */
export const UPLOAD_CHUNK = 10;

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

/** Status codes that will be the same next time, as long as the file does not change. */
const REJECT_REASONS: Record<number, RejectReason> = { 413: "too_large", 415: "type", 422: "content" };

/** The reason when the server refused the file for good; undefined for everything worth another try. */
export function rejectReason(err: unknown): RejectReason | undefined {
  const status = (err as { status?: unknown } | null)?.status;
  return typeof status === "number" ? REJECT_REASONS[status] : undefined;
}

/** A file the server refused, for the list on the card. */
export type RejectedFile = { path: string; reason: RejectReason };

export function rejectedFiles(state: FolderState): RejectedFile[] {
  return Object.entries(state.seen).flatMap(([path, seen]) =>
    seen.state === "rejected" ? [{ path, reason: seen.reason ?? "content" }] : []
  );
}

/** Forget refusals, so the next scan offers those files to the server once more. */
export async function retryRejected(deps: Pick<FolderDeps, "load" | "save">): Promise<void> {
  const state = await deps.load();
  const rejected = rejectedFiles(state);
  if (rejected.length === 0) return;
  for (const { path } of rejected) delete state.seen[path];
  await deps.save(state);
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

/** Reading one file may take this long; then it counts as failed and the next file is tried. */
export const FILE_TIMEOUT_MS = 120_000;

/** Reject when `work` takes longer than `ms`, so one unreadable file cannot stop the whole folder. */
function withTimeout<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("timeout")), ms);
  });
  return Promise.race([work, timeout]).finally(() => clearTimeout(timer));
}

/** Files on the phone first; files iOS still has to fetch from iCloud last, so they never hold up the rest. */
export function localFirst(entries: FolderEntry[]): FolderEntry[] {
  return [...entries.filter((entry) => !entry.cloud), ...entries.filter((entry) => entry.cloud)];
}

/** Part of a file's work that counts as done once it is read and hashed. */
const HASHED_SHARE = 0.2;

/**
 * Upload `entries` (already filtered to what should go up) in small chunks:
 * hash, ask the server by checksum, upload what is new. The first documents go
 * up after a few seconds, however large the folder is, and progress is saved
 * after every file.
 */
export async function uploadEntries(
  deps: FolderDeps,
  entries: FolderEntry[],
  onProgress: ProgressListener = () => undefined
): Promise<SyncResult> {
  const result: SyncResult = { uploaded: 0, duplicates: 0, failed: 0, skipped: 0 };
  if (entries.length === 0) return result;
  const state = await deps.load();
  const ordered = localFirst(entries);
  /** Files that are hashed but not finished, plus the sent part of the current one. */
  let hashed = 0;
  const report = (phase: SyncProgress["phase"], entry: FolderEntry, sent = 0) => {
    const done = result.uploaded + result.duplicates + result.failed;
    onProgress({
      phase,
      done,
      total: ordered.length,
      uploaded: result.uploaded,
      duplicates: result.duplicates,
      work: done + hashed * HASHED_SHARE + sent * (1 - HASHED_SHARE),
      name: entry.name,
      cloud: Boolean(entry.cloud),
    });
  };
  const cancelled = () => deps.cancelled?.() ?? false;
  const timeoutMs = deps.fileTimeoutMs ?? FILE_TIMEOUT_MS;
  let batchId: string | null = null;

  for (let start = 0; start < ordered.length; start += UPLOAD_CHUNK) {
    const chunk: { entry: FolderEntry; sha256: string }[] = [];
    for (const entry of ordered.slice(start, start + UPLOAD_CHUNK)) {
      if (cancelled()) return result;
      report("checking", entry);
      try {
        chunk.push({ entry, sha256: (await withTimeout(deps.hash(entry.path), timeoutMs)).toLowerCase() });
        hashed += 1;
      } catch {
        result.failed += 1;
      }
    }
    if (chunk.length === 0) continue;

    batchId ??= await deps.createBatch(`folder-${deps.now()}`, ordered.length, totalBytes(ordered));
    const answers = await deps.preflight(
      batchId,
      chunk.map((item, index) => ({ client_id: String(start + index), sha256: item.sha256 }))
    );
    const known = new Set(answers.filter((a) => a.state === "duplicate").map((a) => a.client_id));
    for (let index = 0; index < chunk.length; index += 1) {
      if (cancelled()) return result;
      const { entry, sha256 } = chunk[index];
      const mark = (seenState: SeenState, reason?: RejectReason) => {
        state.seen[entry.path] = {
          size: entry.size,
          modified: entry.modified,
          sha256,
          state: seenState,
          ...(reason ? { reason } : {}),
        };
      };
      if (known.has(String(start + index))) {
        mark("duplicate");
        hashed -= 1;
        result.duplicates += 1;
        await deps.save(state);
        continue;
      }
      report("uploading", entry);
      let uri: string | null = null;
      try {
        const copy = deps.copy(entry.path);
        uri = await withTimeout(copy, timeoutMs).catch((err) => {
          // A copy that still finishes later is not needed any more.
          copy.then((late) => deps.discard(late)).catch(() => undefined);
          throw err;
        });
        await deps.upload(batchId, entry, sha256, uri, (share) => report("uploading", entry, share));
        mark("uploaded");
        result.uploaded += 1;
        await deps.save(state);
      } catch (err) {
        // The plan takes in nothing right now: the other files would be refused as well.
        if ((err as { status?: unknown } | null)?.status === 402) throw err;
        result.failed += 1;
        const reason = rejectReason(err);
        if (reason) {
          mark("rejected", reason);
          await deps.save(state);
        }
        // Otherwise not marked: the next scan tries this file again.
      } finally {
        hashed -= 1;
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
  deps: FolderDeps,
  onProgress?: ProgressListener,
  gate: Gate = (job) => job()
): Promise<{ pending: FolderEntry[]; result: SyncResult | null }> {
  const state = await deps.load();
  const entries = await deps.scan();
  const pending = pendingEntries(entries, state);
  if (!state.confirmed) return { pending, result: null };
  const result = pending.length
    ? await gate(() => uploadEntries(deps, pending, onProgress))
    : await uploadEntries(deps, pending);
  const after = await deps.load();
  after.lastScan = deps.now();
  await deps.save(after);
  return { pending: [], result };
}

/** Runs jobs one after another, so several folders never upload at the same time. */
export type Gate = <T>(job: () => Promise<T>) => Promise<T>;

export function createGate(): Gate {
  let last: Promise<unknown> = Promise.resolve();
  return (job) => {
    const next = last.then(job, job);
    last = next.catch(() => undefined);
    return next;
  };
}

/**
 * Adds up the uploads of all folders of one run. A finished folder keeps
 * counting, so the total never jumps back while the next folder is busy.
 */
export function createRunProgress() {
  const parts = new Map<string, { work: number; done: number; total: number }>();
  let finished = 0;
  return {
    update(key: string, { work, done, total }: SyncProgress): void {
      parts.set(key, { work, done, total });
    },
    finish(key: string): void {
      const part = parts.get(key);
      if (!part) return;
      parts.delete(key);
      // Under its own name, so another scan of the same folder adds to it.
      parts.set(`finished-${(finished += 1)}`, { work: part.total, done: part.total, total: part.total });
    },
    reset(): void {
      parts.clear();
    },
    sum(): { work: number; done: number; total: number } {
      const all = { work: 0, done: 0, total: 0 };
      for (const part of parts.values()) {
        all.work += part.work;
        all.done += part.done;
        all.total += part.total;
      }
      return all;
    },
  };
}

/** One picked folder. The id is part of its storage keys. */
export type FolderRef = {
  id: string;
  name: string;
  /** Which subfolders are read; without it, all of them. */
  rules?: FolderRules;
};

/**
 * Id of the folder picked before several folders were possible. Its bookmark
 * and state stay under the old keys, so nothing is confirmed or uploaded again.
 */
export const LEGACY_FOLDER_ID = "";

/** Storage key of one folder: the account's key, plus the folder id for all but the first-generation folder. */
export function folderKey(accountKey: string, folderId: string): string {
  return folderId === LEGACY_FOLDER_ID ? accountKey : `${accountKey}.${folderId}`;
}

/**
 * The account's folders. Without a stored list (first start after the update),
 * a folder picked earlier becomes the first entry.
 */
export async function loadFolders(
  readList: () => Promise<string | null>,
  legacyName: () => Promise<string | null>
): Promise<FolderRef[]> {
  const raw = await readList();
  if (raw !== null) {
    try {
      const list = JSON.parse(raw) as unknown;
      if (Array.isArray(list)) return list as FolderRef[];
    } catch {
      // Unreadable list: fall back to the folder under the old key, if any.
    }
  }
  const name = await legacyName();
  return name ? [{ id: LEGACY_FOLDER_ID, name }] : [];
}

/** Folder name for display: iOS reports the iCloud Drive root under its internal name. */
export function displayName(name: string): string {
  return name === "com~apple~CloudDocs" ? "iCloud Drive" : name;
}

/**
 * Runs the phone-folder source (#1520): the account's folders, scanned when the
 * app opens. See src/services/folderSource.ts for the rules.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { folderBridge } from "@docuelevate/folder-source";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AppState } from "react-native";
import api from "../services/api";
import {
  confirmFirstScan,
  createGate,
  emptyState,
  folderKey,
  loadFolders,
  syncFolder,
  uploadEntries,
  type FolderDeps,
  type FolderEntry,
  type FolderRef,
  type FolderState,
  type Gate,
  type SyncProgress,
  type SyncResult,
} from "../services/folderSource";
import { mimeTypeFromFilename } from "../utils/mimeTypes";

/** One picked folder and what it is doing. */
export interface FolderView extends FolderRef {
  busy: boolean;
  /** Set while files are checked and uploaded; null while the folder is being read or waits for another one. */
  progress: SyncProgress | null;
  /** The folder is read and waits until another folder has finished uploading. */
  waiting: boolean;
  /** While the folder is being read: files looked at and documents found so far. */
  scanned: { visited: number; found: number } | null;
  /** Files found by the first scan, waiting for the user's confirmation. */
  pending: FolderEntry[] | null;
  lastResult: SyncResult | null;
  error: string | null;
}

interface FolderSourceState {
  /** False in builds without the native module (Expo Go, Android, web). */
  available: boolean;
  folders: FolderView[];
  /** Pick one more folder. */
  add: () => Promise<void>;
  remove: (id: string) => Promise<void>;
  scanNow: (id: string) => Promise<void>;
  confirm: (id: string, selected: FolderEntry[]) => Promise<void>;
}

const FolderSourceContext = createContext<FolderSourceState>({
  available: false,
  folders: [],
  add: async () => {},
  remove: async () => {},
  scanNow: async () => {},
  confirm: async () => {},
});

function view(ref: FolderRef): FolderView {
  return { ...ref, busy: false, progress: null, waiting: false, scanned: null, pending: null, lastResult: null, error: null };
}

function listKey(ownerId: string): string {
  return `folderSources:${ownerId}`;
}

function storageKey(ownerId: string): string {
  return `folderSource:${ownerId}`;
}

function bridgeKey(ownerId: string): string {
  // The native side stores one bookmark per key; keep the key short and plain.
  return ownerId.replace(/[^A-Za-z0-9@._-]/g, "_");
}

function makeDeps(
  ownerId: string,
  folderId: string,
  otherIds: () => string[],
  cancelled: () => boolean
): FolderDeps | null {
  const bridge = folderBridge();
  if (!bridge) return null;
  const key = folderKey(bridgeKey(ownerId), folderId);
  const stateKey = folderKey(storageKey(ownerId), folderId);
  return {
    scan: () => bridge.scanFolder(key, otherIds().map((id) => folderKey(bridgeKey(ownerId), id))),
    hash: (path) => bridge.hashFile(key, path),
    copy: (path) => bridge.copyFile(key, path),
    discard: (uri) => bridge.discardCopy(uri),
    createBatch: (id, files, bytes) => api.createUploadBatch(id, files, bytes),
    preflight: (batchId, files) => api.preflightUploads(batchId, files),
    upload: (batchId, entry, sha256, uri) =>
      api.uploadToBatch(batchId, sha256, sha256, uri, entry.name,
        mimeTypeFromFilename(entry.name)),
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
    cancelled,
  };
}

export function FolderSourceProvider({ ownerId, children }: { ownerId: string | null; children: React.ReactNode }) {
  const bridge = folderBridge();
  const [folders, setFolders] = useState<FolderView[]>([]);
  // The stored list, readable from callbacks that outlive a render.
  const refs = useRef<FolderRef[]>([]);
  const activeOwner = useRef<string | null>(null);
  const running = useRef(new Set<string>());
  const [gate] = useState(createGate);

  const patch = useCallback((owner: string, id: string, change: Partial<FolderView>) => {
    // A run started before an account switch must not touch the new account's cards.
    if (activeOwner.current !== owner) return;
    setFolders((current) => current.map((folder) => (folder.id === id ? { ...folder, ...change } : folder)));
  }, []);

  /** Run one job for a folder, unless it is already busy, and keep its card up to date. */
  const work = useCallback(
    async (owner: string, id: string, job: (deps: FolderDeps) => Promise<Partial<FolderView>>) => {
      const deps = makeDeps(
        owner,
        id,
        () => refs.current.filter((folder) => folder.id !== id).map((folder) => folder.id),
        () => activeOwner.current === owner && !refs.current.some((folder) => folder.id === id)
      );
      const key = folderKey(owner, id);
      if (!deps || running.current.has(key)) return;
      running.current.add(key);
      patch(owner, id, { busy: true, error: null });
      let outcome: Partial<FolderView> = {};
      try {
        outcome = await job(deps);
      } catch (err) {
        outcome = { error: err instanceof Error ? err.message : String(err) };
      } finally {
        running.current.delete(key);
        patch(owner, id, { ...outcome, busy: false, progress: null, waiting: false, scanned: null });
      }
    },
    [patch]
  );

  /** Uploads of all folders go one after another; until it is a folder's turn, its card says so. */
  const uploadGate = useCallback(
    (owner: string, id: string): Gate =>
      (job) => {
        patch(owner, id, { waiting: true });
        return gate(() => {
          patch(owner, id, { waiting: false });
          return job();
        });
      },
    [gate, patch]
  );

  const scan = useCallback(
    (owner: string, id: string) =>
      work(owner, id, async (deps) => {
        const { pending, result } = await syncFolder(
          deps,
          (progress) => patch(owner, id, { progress }),
          uploadGate(owner, id)
        );
        return result ? { pending: null, lastResult: result } : { pending };
      }),
    [work, patch, uploadGate]
  );

  useEffect(() => {
    activeOwner.current = ownerId;
    refs.current = [];
    let active = true;
    const scanAll = () => {
      if (ownerId) refs.current.forEach((folder) => void scan(ownerId, folder.id));
    };
    void (async () => {
      const list =
        bridge && ownerId
          ? await loadFolders(
              () => AsyncStorage.getItem(listKey(ownerId)),
              () => bridge.getFolder(bridgeKey(ownerId))
            )
          : [];
      if (!active) return;
      refs.current = list;
      setFolders(list.map(view));
      scanAll();
    })();
    const subscription = AppState.addEventListener("change", (state) => {
      if (state === "active") scanAll();
    });
    return () => {
      active = false;
      subscription.remove();
    };
  }, [bridge, ownerId, scan]);

  useEffect(() => {
    if (!bridge || !ownerId) return;
    const subscription = bridge.addListener("scanProgress", ({ key, visited, found }) => {
      const folder = refs.current.find((ref) => folderKey(bridgeKey(ownerId), ref.id) === key);
      if (folder) patch(ownerId, folder.id, { scanned: { visited, found } });
    });
    return () => subscription.remove();
  }, [bridge, ownerId, patch]);

  const add = useCallback(async () => {
    if (!bridge || !ownerId) return;
    const id = Date.now().toString(36);
    const name = await bridge.pickFolder(folderKey(bridgeKey(ownerId), id));
    if (!name || activeOwner.current !== ownerId) return;
    const folder = { id, name };
    refs.current = [...refs.current, folder];
    await AsyncStorage.setItem(listKey(ownerId), JSON.stringify(refs.current));
    setFolders((current) => [...current, view(folder)]);
    await scan(ownerId, id);
  }, [bridge, ownerId, scan]);

  const remove = useCallback(
    async (id: string) => {
      if (!bridge || !ownerId) return;
      // Also works while the folder is busy: the run notices that the folder is gone and stops.
      refs.current = refs.current.filter((folder) => folder.id !== id);
      setFolders((current) => current.filter((folder) => folder.id !== id));
      // The list first: it decides which folders are read.
      await AsyncStorage.setItem(listKey(ownerId), JSON.stringify(refs.current));
      await bridge.clearFolder(folderKey(bridgeKey(ownerId), id));
      await AsyncStorage.removeItem(folderKey(storageKey(ownerId), id));
    },
    [bridge, ownerId]
  );

  const scanNow = useCallback(
    async (id: string) => {
      if (ownerId) await scan(ownerId, id);
    },
    [ownerId, scan]
  );

  const confirm = useCallback(
    async (id: string, selected: FolderEntry[]) => {
      const pending = folders.find((folder) => folder.id === id)?.pending;
      if (!ownerId || !pending) return;
      const chosen = new Set(selected.map((entry) => entry.path));
      await work(ownerId, id, async (deps) => {
        await confirmFirstScan(deps, pending.filter((entry) => !chosen.has(entry.path)));
        patch(ownerId, id, { pending: null });
        const lastResult = await uploadGate(ownerId, id)(() =>
          uploadEntries(deps, selected, (progress) => patch(ownerId, id, { progress }))
        );
        return { lastResult };
      });
    },
    [ownerId, folders, work, patch, uploadGate]
  );

  const value = useMemo(
    () => ({ available: Boolean(bridge) && Boolean(ownerId), folders, add, remove, scanNow, confirm }),
    [bridge, ownerId, folders, add, remove, scanNow, confirm]
  );
  return <FolderSourceContext.Provider value={value}>{children}</FolderSourceContext.Provider>;
}

export function useFolderSource(): FolderSourceState {
  return useContext(FolderSourceContext);
}

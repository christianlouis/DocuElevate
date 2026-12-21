/**
 * Runs the phone-folder source (#1520): one folder per account, scanned when
 * the app opens. See src/services/folderSource.ts for the rules.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { folderBridge } from "@docuelevate/folder-source";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AppState } from "react-native";
import api from "../services/api";
import {
  confirmFirstScan,
  emptyState,
  syncFolder,
  uploadEntries,
  type FolderDeps,
  type FolderEntry,
  type FolderState,
  type SyncProgress,
  type SyncResult,
} from "../services/folderSource";
import { mimeTypeFromFilename } from "../utils/mimeTypes";

interface FolderSourceState {
  /** False in builds without the native module (Expo Go, Android, web). */
  available: boolean;
  folderName: string | null;
  busy: boolean;
  /** Set while files are checked and uploaded; null while the folder is only being read. */
  progress: SyncProgress | null;
  /** Files found by the first scan, waiting for the user's confirmation. */
  pending: FolderEntry[] | null;
  lastResult: SyncResult | null;
  error: string | null;
  pick: () => Promise<void>;
  forget: () => Promise<void>;
  scanNow: () => Promise<void>;
  confirm: (selected: FolderEntry[]) => Promise<void>;
}

const FolderSourceContext = createContext<FolderSourceState>({
  available: false,
  folderName: null,
  busy: false,
  progress: null,
  pending: null,
  lastResult: null,
  error: null,
  pick: async () => {},
  forget: async () => {},
  scanNow: async () => {},
  confirm: async () => {},
});

function storageKey(ownerId: string): string {
  return `folderSource:${ownerId}`;
}

function bridgeKey(ownerId: string): string {
  // The native side stores one bookmark per key; keep the key short and plain.
  return ownerId.replace(/[^A-Za-z0-9@._-]/g, "_");
}

function makeDeps(ownerId: string): FolderDeps | null {
  const bridge = folderBridge();
  if (!bridge) return null;
  const key = bridgeKey(ownerId);
  return {
    scan: () => bridge.scanFolder(key),
    hash: (path) => bridge.hashFile(key, path),
    copy: (path) => bridge.copyFile(key, path),
    discard: (uri) => bridge.discardCopy(uri),
    createBatch: (id, files, bytes) => api.createUploadBatch(id, files, bytes),
    preflight: (batchId, files) => api.preflightUploads(batchId, files),
    upload: (batchId, entry, sha256, uri) =>
      api.uploadToBatch(batchId, sha256, sha256, uri, entry.name,
        mimeTypeFromFilename(entry.name)),
    load: async () => {
      const raw = await AsyncStorage.getItem(storageKey(ownerId));
      if (!raw) return emptyState();
      try {
        return { ...emptyState(), ...(JSON.parse(raw) as FolderState) };
      } catch {
        return emptyState();
      }
    },
    save: (state) => AsyncStorage.setItem(storageKey(ownerId), JSON.stringify(state)),
    now: () => Date.now(),
  };
}

export function FolderSourceProvider({ ownerId, children }: { ownerId: string | null; children: React.ReactNode }) {
  const bridge = folderBridge();
  const [folderName, setFolderName] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState<SyncProgress | null>(null);
  const [pending, setPending] = useState<FolderEntry[] | null>(null);
  const [lastResult, setLastResult] = useState<SyncResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const running = useRef(false);

  const deps = useMemo(() => (ownerId ? makeDeps(ownerId) : null), [ownerId]);

  const run = useCallback(async () => {
    if (!deps || !bridge || !ownerId || running.current) return;
    running.current = true;
    setBusy(true);
    setError(null);
    try {
      const name = await bridge.getFolder(bridgeKey(ownerId));
      setFolderName(name);
      if (!name) return;
      const { pending: found, result } = await syncFolder(deps, setProgress);
      if (result) {
        setPending(null);
        setLastResult(result);
      } else {
        setPending(found);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      running.current = false;
      setBusy(false);
      setProgress(null);
    }
  }, [deps, bridge, ownerId]);

  useEffect(() => {
    (async () => {
      await run();
    })();
    const subscription = AppState.addEventListener("change", (state) => {
      if (state === "active") void run();
    });
    return () => subscription.remove();
  }, [run]);

  const pick = useCallback(async () => {
    if (!bridge || !ownerId || !deps) return;
    const name = await bridge.pickFolder(bridgeKey(ownerId));
    if (!name) return;
    // A new folder starts over: its first scan is confirmed again.
    await deps.save(emptyState());
    setFolderName(name);
    setLastResult(null);
    await run();
  }, [bridge, ownerId, deps, run]);

  const forget = useCallback(async () => {
    if (!bridge || !ownerId || !deps) return;
    await bridge.clearFolder(bridgeKey(ownerId));
    await deps.save(emptyState());
    setFolderName(null);
    setPending(null);
    setLastResult(null);
  }, [bridge, ownerId, deps]);

  const confirm = useCallback(
    async (selected: FolderEntry[]) => {
      if (!deps || !pending || running.current) return;
      const chosen = new Set(selected.map((entry) => entry.path));
      running.current = true;
      setBusy(true);
      setError(null);
      try {
        await confirmFirstScan(deps, pending.filter((entry) => !chosen.has(entry.path)));
        setPending(null);
        setLastResult(await uploadEntries(deps, selected, setProgress));
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        running.current = false;
        setBusy(false);
        setProgress(null);
      }
    },
    [deps, pending]
  );

  const value = useMemo(
    () => ({
      available: Boolean(bridge) && Boolean(ownerId),
      folderName,
      busy,
      progress,
      pending,
      lastResult,
      error,
      pick,
      forget,
      scanNow: run,
      confirm,
    }),
    [bridge, ownerId, folderName, busy, progress, pending, lastResult, error, pick, forget, run, confirm]
  );
  return <FolderSourceContext.Provider value={value}>{children}</FolderSourceContext.Provider>;
}

export function useFolderSource(): FolderSourceState {
  return useContext(FolderSourceContext);
}

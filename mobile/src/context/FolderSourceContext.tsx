/**
 * Shows and runs the phone-folder source (#1520) while the app is open. See
 * src/services/folderSource.ts for the rules and folderRuntime.ts for what goes
 * on in the background.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { folderBridge, type Subfolder } from "@docuelevate/folder-source";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AppState } from "react-native";
import { setBackgroundSync } from "../backgroundSync";
import { t } from "../i18n";
import { ApiError, userMessage } from "../utils/errors";
import {
  bridgeKey,
  cancelScan,
  isRunning,
  listKey,
  makeDeps,
  renewRun,
  runJob,
  stopBackgroundSync,
  storageKey,
  storedFolders,
  trackUpload,
  uploadGate as gate,
} from "../services/folderRuntime";
import {
  confirmFirstScan,
  folderKey,
  rejectedFiles,
  retryRejected,
  syncFolder,
  uploadEntries,
  type FolderDeps,
  type FolderEntry,
  type FolderRef,
  type Gate,
  type RejectedFile,
  type SyncProgress,
  type SyncResult,
} from "../services/folderSource";
import { ALL_SUBFOLDERS, isIncluded, parentPath, sameRules, type FolderRules } from "../services/subfolders";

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
  /** Files the server refuses as they are. */
  rejected: RejectedFile[];
  error: string | null;
}

interface FolderSourceState {
  /** False in builds without the native module (Expo Go, Android, web). */
  available: boolean;
  folders: FolderView[];
  /** A folder that was just picked and has subfolders: nothing is read until the user has chosen among them. */
  draft: FolderRef | null;
  /** Pick one more folder. */
  add: () => Promise<void>;
  addDraft: (rules: FolderRules) => Promise<void>;
  dropDraft: () => Promise<void>;
  /** Choose which subfolders of a folder are uploaded. */
  setRules: (id: string, rules: FolderRules) => Promise<void>;
  /** The folders directly in `path` of a picked folder; "" is the folder itself. */
  subfolders: (id: string, path: string) => Promise<Subfolder[]>;
  remove: (id: string) => Promise<void>;
  scanNow: (id: string) => Promise<void>;
  confirm: (id: string, selected: FolderEntry[]) => Promise<void>;
}

const FolderSourceContext = createContext<FolderSourceState>({
  available: false,
  folders: [],
  draft: null,
  add: async () => {},
  addDraft: async () => {},
  dropDraft: async () => {},
  setRules: async () => {},
  subfolders: async () => [],
  remove: async () => {},
  scanNow: async () => {},
  confirm: async () => {},
});

function view(ref: FolderRef): FolderView {
  return {
    ...ref,
    busy: false,
    progress: null,
    waiting: false,
    scanned: null,
    pending: null,
    lastResult: null,
    rejected: [],
    error: null,
  };
}

export function FolderSourceProvider({ ownerId, children }: { ownerId: string | null; children: React.ReactNode }) {
  const bridge = folderBridge();
  const [folders, setFolders] = useState<FolderView[]>([]);
  const [draft, setDraft] = useState<FolderRef | null>(null);
  // The stored list, readable from callbacks that outlive a render.
  const refs = useRef<FolderRef[]>([]);
  const activeOwner = useRef<string | null>(null);

  const patch = useCallback((owner: string, id: string, change: Partial<FolderView>) => {
    // A run started before an account switch must not touch the new account's cards.
    if (activeOwner.current !== owner) return;
    setFolders((current) => current.map((folder) => (folder.id === id ? { ...folder, ...change } : folder)));
  }, []);

  /**
   * Run one job for a folder, unless it is already busy, and keep its card up to date.
   * True when the subfolders were chosen anew meanwhile, so the folder has to be read again.
   */
  const work = useCallback(
    async (owner: string, id: string, job: (deps: FolderDeps) => Promise<Partial<FolderView>>): Promise<boolean> => {
      const current = () => refs.current.find((folder) => folder.id === id);
      const rules = current()?.rules;
      const superseded = () => activeOwner.current === owner && current() !== undefined && current()?.rules !== rules;
      const deps = makeDeps(
        owner,
        { id, rules },
        () => refs.current.filter((folder) => folder.id !== id).map((folder) => folder.id),
        () => activeOwner.current === owner && current() === undefined,
        superseded
      );
      const key = folderKey(owner, id);
      if (!deps || isRunning(key)) return false;
      patch(owner, id, { busy: true, error: null });
      let outcome: Partial<FolderView> = {};
      await runJob(key, async () => {
        try {
          outcome = await job(deps);
          outcome.rejected = rejectedFiles(await deps.load()).filter((file) =>
            isIncluded(rules, parentPath(file.path))
          );
        } catch (err) {
          // 402 is an answer for the user, for example that the plan has ended. Everything else is about the folder.
          outcome = {
            error:
              err instanceof ApiError && err.status === 402
                ? userMessage(err)
                : t("folder.error", { detail: err instanceof Error ? err.message : String(err) }),
          };
        }
      });
      const again = superseded();
      // What a stopped run found or failed at belongs to the old choice.
      patch(owner, id, { ...(again ? {} : outcome), busy: again, progress: null, waiting: false, scanned: null });
      return again;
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
    [patch]
  );

  const showProgress = useCallback(
    (owner: string, id: string) => (progress: SyncProgress) => {
      patch(owner, id, { progress });
      trackUpload(folderKey(owner, id), progress);
    },
    [patch]
  );

  const scan = useCallback(
    async (owner: string, id: string, again = false) => {
      const job = async (deps: FolderDeps): Promise<Partial<FolderView>> => {
        if (again) await retryRejected(deps);
        const { pending, result } = await syncFolder(
          deps,
          showProgress(owner, id),
          uploadGate(owner, id)
        );
        return result ? { pending: null, lastResult: result } : { pending };
      };
      while (await work(owner, id, job));
    },
    [work, showProgress, uploadGate]
  );

  useEffect(() => {
    activeOwner.current = ownerId;
    refs.current = [];
    let active = true;
    const scanAll = () => {
      if (ownerId) refs.current.forEach((folder) => void scan(ownerId, folder.id));
    };
    void (async () => {
      const list = ownerId ? await storedFolders(ownerId) : [];
      if (!active) return;
      refs.current = list;
      setFolders(list.map(view));
      setDraft(null);
      if (ownerId) void setBackgroundSync(list.length > 0);
      // Started by iOS without a screen: the background run does the work.
      if (AppState.currentState === "background") return;
      await stopBackgroundSync();
      if (active) scanAll();
    })();
    const subscription = AppState.addEventListener("change", (state) => {
      if (state !== "active") return;
      renewRun();
      void stopBackgroundSync().then(() => {
        if (active) scanAll();
      });
    });
    return () => {
      active = false;
      subscription.remove();
    };
  }, [ownerId, scan]);

  useEffect(() => {
    if (!bridge || !ownerId) return;
    const subscription = bridge.addListener("scanProgress", ({ key, visited, found }) => {
      const folder = refs.current.find((ref) => folderKey(bridgeKey(ownerId), ref.id) === key);
      if (folder) patch(ownerId, folder.id, { scanned: { visited, found } });
    });
    return () => subscription.remove();
  }, [bridge, ownerId, patch]);

  const store = useCallback(async (owner: string, list: FolderRef[]) => {
    refs.current = list;
    await AsyncStorage.setItem(listKey(owner), JSON.stringify(list));
  }, []);

  const subfolders = useCallback(
    async (id: string, path: string) => {
      if (!bridge || !ownerId) return [];
      const key = (folderId: string) => folderKey(bridgeKey(ownerId), folderId);
      const others = refs.current.filter((folder) => folder.id !== id).map((folder) => key(folder.id));
      return bridge.listSubfolders(key(id), path, others);
    },
    [bridge, ownerId]
  );

  const include = useCallback(
    async (owner: string, folder: FolderRef) => {
      setDraft(null);
      setFolders((current) => [...current, view(folder)]);
      await store(owner, [...refs.current, folder]);
      void setBackgroundSync(true);
      await scan(owner, folder.id);
    },
    [scan, store]
  );

  const dropDraft = useCallback(async () => {
    if (!bridge || !ownerId || !draft) return;
    setDraft(null);
    await bridge.clearFolder(folderKey(bridgeKey(ownerId), draft.id));
  }, [bridge, ownerId, draft]);

  const add = useCallback(async () => {
    if (!bridge || !ownerId) return;
    const id = Date.now().toString(36);
    const name = await bridge.pickFolder(folderKey(bridgeKey(ownerId), id));
    if (!name || activeOwner.current !== ownerId) return;
    await dropDraft();
    // A folder that cannot be listed still gets the question; the list then says what went wrong.
    const inner = await subfolders(id, "").catch(() => null);
    if (activeOwner.current !== ownerId) return;
    if (inner?.length === 0) await include(ownerId, { id, name });
    else setDraft({ id, name });
  }, [bridge, ownerId, dropDraft, subfolders, include]);

  const addDraft = useCallback(
    async (rules: FolderRules) => {
      if (ownerId && draft) await include(ownerId, { ...draft, rules });
    },
    [ownerId, draft, include]
  );

  const setRules = useCallback(
    async (id: string, rules: FolderRules) => {
      const before = refs.current.find((folder) => folder.id === id);
      if (!ownerId || !before || sameRules(before.rules ?? ALL_SUBFOLDERS, rules)) return;
      patch(ownerId, id, { rules, pending: null, lastResult: null });
      await store(
        ownerId,
        refs.current.map((folder) => (folder.id === id ? { ...folder, rules } : folder))
      );
      // A running job notices the new choice, stops after its current file and starts over by itself.
      if (isRunning(folderKey(ownerId, id))) await cancelScan(ownerId, id);
      else await scan(ownerId, id);
    },
    [ownerId, patch, scan, store]
  );

  const remove = useCallback(
    async (id: string) => {
      if (!bridge || !ownerId) return;
      // Also works while the folder is busy: the run notices that the folder is gone and stops.
      setFolders((current) => current.filter((folder) => folder.id !== id));
      // The list first: it decides which folders are read.
      await store(ownerId, refs.current.filter((folder) => folder.id !== id));
      await bridge.clearFolder(folderKey(bridgeKey(ownerId), id));
      await AsyncStorage.removeItem(folderKey(storageKey(ownerId), id));
      if (refs.current.length === 0) await setBackgroundSync(false);
    },
    [bridge, ownerId, store]
  );

  const scanNow = useCallback(
    async (id: string) => {
      if (ownerId) await scan(ownerId, id, true);
    },
    [ownerId, scan]
  );

  const confirm = useCallback(
    async (id: string, selected: FolderEntry[]) => {
      const pending = folders.find((folder) => folder.id === id)?.pending;
      if (!ownerId || !pending) return;
      const chosen = new Set(selected.map((entry) => entry.path));
      const again = await work(ownerId, id, async (deps) => {
        await confirmFirstScan(deps, pending.filter((entry) => !chosen.has(entry.path)));
        patch(ownerId, id, { pending: null });
        const lastResult = await uploadGate(ownerId, id)(() =>
          uploadEntries(deps, selected, showProgress(ownerId, id))
        );
        return { lastResult };
      });
      if (again) await scan(ownerId, id);
    },
    [ownerId, folders, work, scan, patch, showProgress, uploadGate]
  );

  const value = useMemo(
    () => ({
      available: Boolean(bridge) && Boolean(ownerId),
      folders,
      draft,
      add,
      addDraft,
      dropDraft,
      setRules,
      subfolders,
      remove,
      scanNow,
      confirm,
    }),
    [bridge, ownerId, folders, draft, add, addDraft, dropDraft, setRules, subfolders, remove, scanNow, confirm]
  );
  return <FolderSourceContext.Provider value={value}>{children}</FolderSourceContext.Provider>;
}

export function useFolderSource(): FolderSourceState {
  return useContext(FolderSourceContext);
}

/** The block of ten questions of one screen; it goes on after a pause (see utils/block.ts). */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { useCallback, useEffect, useRef, useState } from "react";
import { restoreBlock, storeBlock } from "../utils/block";

export interface Block {
  done: number;
  /** Count answers; a negative number takes them back. */
  add: (count: number) => void;
  restart: () => void;
}

export function useBlock(name: string): Block {
  const key = `@docuelevate:block:${name}`;
  const current = useRef(0);
  const [done, setDone] = useState(0);

  const change = useCallback(
    (count: number) => {
      current.current = Math.max(0, count);
      setDone(current.current);
      void AsyncStorage.setItem(key, storeBlock(current.current, new Date())).catch(() => undefined);
    },
    [key]
  );

  useEffect(() => {
    let cancelled = false;
    AsyncStorage.getItem(key).then(
      (stored) => {
        const before = restoreBlock(stored, new Date());
        // An answer may have been faster than the storage.
        if (!cancelled && before) change(before + current.current);
      },
      () => undefined
    );
    return () => {
      cancelled = true;
    };
  }, [change, key]);

  const add = useCallback((count: number) => change(current.current + count), [change]);
  const restart = useCallback(() => change(0), [change]);
  return { done, add, restart };
}

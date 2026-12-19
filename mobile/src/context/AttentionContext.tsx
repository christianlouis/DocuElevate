/**
 * Shares the "Needs you" counts between the tab bar badge and the screen.
 *
 * Refreshes on mount, whenever the app returns to the foreground, and on demand.
 * A server without the endpoint (404) sets `supported` to false so the tab hides.
 */

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AppState } from "react-native";
import api from "../services/api";
import { badgeTotal, type AttentionSummary } from "../utils/attention";

interface AttentionState {
  summary: AttentionSummary | null;
  supported: boolean;
  total: number;
  refresh: () => Promise<void>;
}

const AttentionContext = createContext<AttentionState>({
  summary: null,
  supported: true,
  total: 0,
  refresh: async () => {},
});

export function AttentionProvider({ enabled, children }: { enabled: boolean; children: React.ReactNode }) {
  const [summary, setSummary] = useState<AttentionSummary | null>(null);
  const [supported, setSupported] = useState(true);
  const requestId = useRef(0);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    const id = ++requestId.current;
    try {
      const data = await api.getAttentionSummary();
      if (id !== requestId.current) return;
      setSupported(data !== null);
      setSummary(data);
    } catch (err) {
      // Keep the last counts on a network error; the screen shows its own error.
      console.debug("[attention] summary failed", err);
    }
  }, [enabled]);

  useEffect(() => {
    (async () => {
      await refresh();
    })();
    const subscription = AppState.addEventListener("change", (state) => {
      if (state === "active") void refresh();
    });
    return () => subscription.remove();
  }, [refresh]);

  const value = useMemo(
    () => ({ summary, supported, total: badgeTotal(summary), refresh }),
    [summary, supported, refresh]
  );
  return <AttentionContext.Provider value={value}>{children}</AttentionContext.Provider>;
}

export function useAttention(): AttentionState {
  return useContext(AttentionContext);
}

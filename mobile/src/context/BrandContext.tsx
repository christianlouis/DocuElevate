/**
 * The look the app has for the signed-in person (#1928): the one of their Tribe, of the instance, or the built-in one.
 *
 * The last look is kept on the phone, so it is there before the server answers, and goes away with the sign-out.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import * as FileSystem from "expo-file-system/legacy";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { StyleSheet, type ImageStyle, type TextStyle, type ViewStyle } from "react-native";
import { useLocale } from "../i18n";
import api from "../services/api";
import { LookStore, NO_LOOK, type Colors, type ShownLook } from "../utils/brand";
import { useAuth } from "./AuthContext";

const store = new LookStore(AsyncStorage, FileSystem);
const BUILT_IN: ShownLook = { ...NO_LOOK, logoUri: null };

interface BrandState extends ShownLook {
  /** Ask the server for the look of this Tribe, null for all. The choice of the Tribe calls it (TribeContext). */
  follow: (tribeId: string | null) => void;
}

const BrandContext = createContext<BrandState>({ ...BUILT_IN, follow: () => {} });

export function BrandProvider({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, user, baseUrl } = useAuth();
  const { setProductName } = useLocale();
  const ownerId = isAuthenticated ? user?.owner_id ?? null : null;
  const [look, setLook] = useState<ShownLook>(BUILT_IN);
  // Only the answer to the newest question counts.
  const asked = useRef(0);

  const show = useCallback(
    (next: ShownLook) => {
      setProductName(next.name);
      setLook(next);
    },
    [setProductName]
  );

  const follow = useCallback(
    (tribeId: string | null) => {
      if (!ownerId) return;
      const question = ++asked.current;
      const isCurrent = () => question === asked.current;
      void (async () => {
        try {
          const answer = await api.getLook(tribeId);
          const saved = await store.save(`${baseUrl} ${ownerId}`, baseUrl, tribeId, answer, isCurrent);
          if (saved && isCurrent()) show(saved);
        } catch {
          // No connection: what is on the screen stays.
        }
      })();
    },
    [ownerId, baseUrl, show]
  );

  useEffect(() => {
    if (!ownerId) return;
    const question = ++asked.current;
    void store
      .read(`${baseUrl} ${ownerId}`)
      .catch(() => null)
      .then((kept) => {
        if (question !== asked.current) return;
        if (kept) show(kept);
        follow(kept?.tribeId ?? null);
      });
    // Signed out, or another account.
    return () => {
      asked.current += 1;
      show(BUILT_IN);
      void store.forget().catch(() => undefined);
    };
  }, [ownerId, baseUrl, follow, show]);

  const value = useMemo(() => ({ ...look, follow }), [look, follow]);
  return <BrandContext.Provider value={value}>{children}</BrandContext.Provider>;
}

export function useBrand(): BrandState {
  return useContext(BrandContext);
}

export function useColors(): Colors {
  return useBrand().colors;
}

type NamedStyles<T> = { [Name in keyof T]: ViewStyle | TextStyle | ImageStyle };

/** Like `StyleSheet.create`, for styles that depend on the colours of the look. Returns a hook. */
export function themed<T extends NamedStyles<T>>(
  make: (colors: Colors) => T & NamedStyles<T>
): () => T {
  let made: { colors: Colors; styles: T } | undefined;
  return function useThemedStyles() {
    const colors = useColors();
    if (made?.colors !== colors) made = { colors, styles: StyleSheet.create(make(colors)) };
    return made.styles;
  };
}

/**
 * The Tribe the person works in (#1843): where uploads go and what lists and search show, the same choice as on the web.
 *
 * The app names the Tribe it shows with every request (see `showTribe` in src/services/api.ts), so an upload always
 * goes where the label says, even if the choice has just been changed on the web.
 */

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { AppState } from "react-native";
import { useLocale } from "../i18n";
import api from "../services/api";
import { NO_CHOICE, type TribeChoice } from "../utils/tribes";
import { useBrand } from "./BrandContext";

interface TribeState extends TribeChoice {
  /** Choose a Tribe, null for all, here and on the web. Throws when the server cannot be reached. */
  choose: (id: string | null) => Promise<void>;
  /** Ask the server again, for example because the choice may have changed on the web. */
  refresh: () => Promise<void>;
}

const TribeContext = createContext<TribeState>({ ...NO_CHOICE, choose: async () => {}, refresh: async () => {} });

export function TribeProvider({ ownerId, children }: { ownerId: string | null; children: React.ReactNode }) {
  const { lang } = useLocale();
  const { follow } = useBrand();
  const [choice, setChoice] = useState<TribeChoice>(NO_CHOICE);
  // Only the answer to the newest question counts.
  const asked = useRef(0);

  const show = useCallback((next: TribeChoice) => {
    // Before the screens are drawn, so that label and requests never name different Tribes.
    api.showTribe(next.chosen?.id ?? null);
    setChoice(next);
  }, []);

  const refresh = useCallback((): Promise<void> => {
    if (!ownerId) return Promise.resolve();
    const question = ++asked.current;
    return api.getTribeChoice(lang).then(
      (answer) => {
        if (question !== asked.current) return;
        show(answer);
        follow(answer.chosen?.id ?? null);
      },
      // No connection: what is on the screen stays valid, because every request names it.
      () => undefined
    );
  }, [ownerId, lang, show, follow]);

  const choose = useCallback(
    async (id: string | null) => {
      const question = ++asked.current;
      const answer = await api.chooseTribe(id, lang);
      if (question !== asked.current) return;
      show(answer);
      follow(answer.chosen?.id ?? null);
    },
    [lang, show, follow]
  );

  useEffect(() => {
    void refresh();
    const subscription = AppState.addEventListener("change", (state) => {
      if (state === "active") void refresh();
    });
    return () => subscription.remove();
  }, [refresh]);

  // Another account, or none: forget the choice of the previous one.
  useEffect(
    () => () => {
      asked.current += 1;
      show(NO_CHOICE);
    },
    [ownerId, show]
  );

  const value = useMemo(() => ({ ...choice, choose, refresh }), [choice, choose, refresh]);
  return <TribeContext.Provider value={value}>{children}</TribeContext.Provider>;
}

export function useTribes(): TribeState {
  return useContext(TribeContext);
}

/**
 * Decides between the previous screens and the new ones (#1759).
 *
 * The server names the interface of the account (`/api/mobile/whoami`): its own choice, or "classic" as soon as the
 * instance switches the new interface off.  A crash in a new screen overrules it on this phone, see
 * src/utils/interfaceGuard.ts.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import * as Application from "expo-application";
import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { AppState } from "react-native";
import api from "../services/api";
import { chooseInterface, InterfaceGuard, type InterfaceName } from "../utils/interfaceGuard";
import { useAuth } from "./AuthContext";

export const interfaceGuard = new InterfaceGuard(
  AsyncStorage,
  `${Application.nativeApplicationVersion}+${Application.nativeBuildVersion}`
);

interface InterfaceState {
  /** False until the phone has told whether a new screen crashed. */
  ready: boolean;
  name: InterfaceName;
  /** The account may choose between both. */
  switchable: boolean;
  /** The new screens are chosen, but one of them crashed. */
  crashed: boolean;
  home: "/(tabs)/" | "/(tabs)/start";
  /** Save the choice of the account; throws when the server cannot be reached. */
  choose: (name: InterfaceName) => Promise<void>;
  retry: () => void;
  reportCrash: () => void;
}

const InterfaceContext = createContext<InterfaceState>({
  ready: false,
  name: "classic",
  switchable: false,
  crashed: false,
  home: "/(tabs)/",
  choose: async () => {},
  retry: () => {},
  reportCrash: () => {},
});

export function InterfaceProvider({ children }: { children: React.ReactNode }) {
  const { user, refreshUser } = useAuth();
  const [crashed, setCrashed] = useState<boolean | null>(null);
  const wanted = user?.interface;
  const switchable = user?.interface_switchable === true;

  useEffect(() => {
    void interfaceGuard.crashedBefore().then(setCrashed);
  }, []);

  // An operator can switch the new interface off at any time, so ask again whenever the app is opened.
  useEffect(() => {
    const subscription = AppState.addEventListener("change", (state) => {
      if (state === "active") void refreshUser().catch(() => undefined);
      else void interfaceGuard.allSettled();
    });
    return () => subscription.remove();
  }, [refreshUser]);

  const retry = useCallback(() => {
    void interfaceGuard.retry().then(() => setCrashed(false));
  }, []);

  const reportCrash = useCallback(() => {
    void interfaceGuard.failed();
    setCrashed(true);
  }, []);

  const choose = useCallback(
    async (name: InterfaceName) => {
      await api.setInterface(name);
      if (name === "next") {
        await interfaceGuard.retry();
        setCrashed(false);
      }
      await refreshUser();
    },
    [refreshUser]
  );

  const value = useMemo<InterfaceState>(() => {
    const name = chooseInterface(wanted, crashed !== false);
    return {
      ready: crashed !== null,
      name,
      switchable,
      crashed: wanted === "next" && crashed === true,
      home: name === "next" ? "/(tabs)/start" : "/(tabs)/",
      choose,
      retry,
      reportCrash,
    };
  }, [wanted, crashed, switchable, choose, retry, reportCrash]);

  return <InterfaceContext.Provider value={value}>{children}</InterfaceContext.Provider>;
}

export function useInterface(): InterfaceState {
  return useContext(InterfaceContext);
}

/** On the previous screens: says that a new one crashed and offers to try again (#1759), and the way to the new ones. */

import React, { useState } from "react";
import { Alert, Pressable, Text, View } from "react-native";
import { themed } from "../context/BrandContext";
import { useInterface } from "../context/InterfaceContext";
import { t } from "../i18n";
import { userMessage } from "../utils/errors";

export function InterfaceNotice() {
  const styles = useStyles();
  const { crashed, retry } = useInterface();
  const [closed, setClosed] = useState(false);
  if (!crashed || closed) return null;
  return (
    <View style={styles.card} accessibilityRole="alert">
      <Text style={styles.title}>{t("next.crashed_title")}</Text>
      <Text style={styles.text}>{t("next.crashed_text")}</Text>
      <View style={styles.buttons}>
        <Pressable style={styles.button} onPress={retry} accessibilityRole="button">
          <Text style={styles.link}>{t("next.crashed_retry")}</Text>
        </Pressable>
        <Pressable style={styles.button} onPress={() => setClosed(true)} accessibilityRole="button">
          <Text style={styles.link}>{t("next.crashed_ok")}</Text>
        </Pressable>
      </View>
    </View>
  );
}

/** Leads from the previous screens to the new ones; stands in their header, like the button of the web pages. */
export function ToNewInterface() {
  const styles = useStyles();
  const { switchable, crashed, name, choose } = useInterface();
  const [busy, setBusy] = useState(false);
  // After a crash the notice above offers the way back in.
  if (!switchable || crashed || name === "next") return null;

  async function go() {
    setBusy(true);
    try {
      await choose("next");
    } catch (err: unknown) {
      Alert.alert(t("common.error"), userMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Pressable
      style={[styles.toNew, busy && styles.busy]}
      onPress={() => void go()}
      disabled={busy}
      hitSlop={6}
      accessibilityRole="button"
      accessibilityState={{ disabled: busy, busy }}
    >
      <Text style={styles.toNewText} maxFontSizeMultiplier={1.3}>
        {t("next.to_new")}
      </Text>
    </Pressable>
  );
}

const useStyles = themed(({ accent }) => ({
  card: {
    position: "absolute",
    left: 12,
    right: 12,
    bottom: 100,
    padding: 18,
    borderRadius: 16,
    backgroundColor: "#ffffff",
    borderWidth: 1,
    borderColor: "#d1d5db",
    shadowColor: "#000",
    shadowOpacity: 0.18,
    shadowRadius: 16,
    shadowOffset: { width: 0, height: 6 },
    elevation: 8,
  },
  title: { color: "#111827", fontSize: 17, fontWeight: "700" },
  text: { color: "#374151", fontSize: 15, lineHeight: 21, marginTop: 4 },
  buttons: { flexDirection: "row", flexWrap: "wrap", gap: 20, marginTop: 6 },
  button: { minHeight: 44, justifyContent: "center" },
  toNew: {
    minHeight: 34,
    justifyContent: "center",
    marginRight: 12,
    paddingHorizontal: 13,
    borderRadius: 17,
    backgroundColor: "#ffffff",
  },
  toNewText: { color: accent, fontSize: 15, fontWeight: "600" },
  busy: { opacity: 0.6 },
  link: { color: accent, fontSize: 16, fontWeight: "600" },
}));

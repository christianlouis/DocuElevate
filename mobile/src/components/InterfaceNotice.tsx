/** Says on the previous screens that a new one crashed, and offers to try again (#1759). */

import React, { useState } from "react";
import { Pressable, Text, View } from "react-native";
import { themed } from "../context/BrandContext";
import { useInterface } from "../context/InterfaceContext";
import { t } from "../i18n";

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
  link: { color: accent, fontSize: 16, fontWeight: "600" },
}));

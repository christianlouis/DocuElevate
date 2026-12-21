/**
 * Upload screen card for the phone-folder source (#1520): pick one folder,
 * confirm the first scan (deselect what stays on the phone), then new files
 * are uploaded automatically whenever the app opens.
 */

import { Ionicons } from "@expo/vector-icons";
import React, { useState } from "react";
import { ActivityIndicator, Alert, Pressable, ScrollView, StyleSheet, Text, View } from "react-native";
import { useFolderSource } from "../context/FolderSourceContext";
import { totalBytes, type FolderEntry } from "../services/folderSource";
import { t } from "../i18n";

function megabytes(bytes: number): string {
  return (bytes / (1024 * 1024)).toFixed(1);
}

export function FolderSourceCard() {
  const folder = useFolderSource();
  // Everything found is selected until the user unticks it.
  const [deselected, setDeselected] = useState<Set<string>>(new Set());

  if (!folder.available) return null;

  const toggle = (entry: FolderEntry) => {
    setDeselected((current) => {
      const next = new Set(current);
      if (next.has(entry.path)) next.delete(entry.path);
      else next.add(entry.path);
      return next;
    });
  };

  const pick = () => {
    folder.pick().catch((err) => Alert.alert(t("folder.error_title"), err instanceof Error ? err.message : String(err)));
  };

  const forget = () => {
    Alert.alert(t("folder.forget_title"), t("folder.forget_msg"), [
      { text: t("common.cancel"), style: "cancel" },
      { text: t("folder.forget"), style: "destructive", onPress: () => void folder.forget() },
    ]);
  };

  const isSelected = (entry: FolderEntry) => !deselected.has(entry.path);
  const chosen = (folder.pending ?? []).filter(isSelected);

  return (
    <View style={styles.card}>
      <View style={styles.header}>
        <Ionicons name="folder-open-outline" size={22} color="#1e40af" />
        <Text style={styles.title}>{t("folder.title")}</Text>
        {folder.busy ? <ActivityIndicator size="small" color="#1e40af" /> : null}
      </View>

      {!folder.folderName ? (
        <>
          <Text style={styles.hint}>{t("folder.intro")}</Text>
          <Pressable style={styles.button} onPress={pick} accessibilityRole="button">
            <Text style={styles.buttonLabel}>{t("folder.pick")}</Text>
          </Pressable>
        </>
      ) : (
        <>
          <Text style={styles.hint}>{t("folder.current", { name: folder.folderName })}</Text>
          {folder.pending ? (
            folder.pending.length === 0 ? (
              <Text style={styles.hint}>{t("folder.nothing_found")}</Text>
            ) : (
              <>
                <Text style={styles.hint}>
                  {t("folder.found", {
                    count: String(folder.pending.length),
                    size: megabytes(totalBytes(folder.pending)),
                  })}
                </Text>
                <ScrollView style={styles.list} nestedScrollEnabled>
                  {folder.pending.map((entry) => (
                    <Pressable
                      key={entry.path}
                      style={styles.row}
                      onPress={() => toggle(entry)}
                      accessibilityRole="checkbox"
                      accessibilityState={{ checked: isSelected(entry) }}
                    >
                      <Ionicons
                        name={isSelected(entry) ? "checkbox" : "square-outline"}
                        size={20}
                        color="#1e40af"
                      />
                      <Text style={styles.rowLabel} numberOfLines={1}>
                        {entry.path}
                      </Text>
                    </Pressable>
                  ))}
                </ScrollView>
              </>
            )
          ) : null}
          {folder.pending ? (
            <Pressable
              style={[styles.button, folder.busy && styles.buttonDisabled]}
              disabled={folder.busy}
              onPress={() => void folder.confirm(chosen)}
              accessibilityRole="button"
            >
              <Text style={styles.buttonLabel}>{t("folder.confirm", { count: String(chosen.length) })}</Text>
            </Pressable>
          ) : (
            <Text style={styles.hint}>{t("folder.automatic")}</Text>
          )}
          {folder.lastResult ? (
            <Text style={styles.result}>
              {t("folder.result", {
                uploaded: String(folder.lastResult.uploaded),
                duplicates: String(folder.lastResult.duplicates),
                failed: String(folder.lastResult.failed),
              })}
            </Text>
          ) : null}
          <View style={styles.links}>
            <Pressable onPress={() => void folder.scanNow()} disabled={folder.busy} accessibilityRole="button">
              <Text style={styles.link}>{t("folder.scan_now")}</Text>
            </Pressable>
            <Pressable onPress={pick} disabled={folder.busy} accessibilityRole="button">
              <Text style={styles.link}>{t("folder.change")}</Text>
            </Pressable>
            <Pressable onPress={forget} disabled={folder.busy} accessibilityRole="button">
              <Text style={styles.link}>{t("folder.forget")}</Text>
            </Pressable>
          </View>
        </>
      )}
      {folder.error ? <Text style={styles.error}>{t("folder.error", { detail: folder.error })}</Text> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  card: {
    marginHorizontal: 16,
    marginBottom: 8,
    padding: 14,
    borderRadius: 12,
    backgroundColor: "#fff",
    borderWidth: 1,
    borderColor: "#e5e7eb",
    gap: 8,
  },
  header: { flexDirection: "row", alignItems: "center", gap: 8 },
  title: { flex: 1, fontSize: 16, fontWeight: "600", color: "#111827" },
  hint: { fontSize: 13, color: "#4b5563" },
  list: { maxHeight: 220 },
  row: { flexDirection: "row", alignItems: "center", gap: 8, paddingVertical: 6 },
  rowLabel: { flex: 1, fontSize: 13, color: "#111827" },
  button: { backgroundColor: "#1e40af", borderRadius: 10, paddingVertical: 12, alignItems: "center" },
  buttonDisabled: { opacity: 0.5 },
  buttonLabel: { color: "#fff", fontWeight: "600" },
  result: { fontSize: 13, color: "#065f46" },
  links: { flexDirection: "row", gap: 16, flexWrap: "wrap" },
  link: { fontSize: 13, color: "#1e40af", fontWeight: "600" },
  error: { fontSize: 12, color: "#b91c1c" },
});

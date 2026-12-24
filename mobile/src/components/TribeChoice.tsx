/** The Tribe selector of the profile, and the line that says which Tribe a screen is about (#1843). */

import { Ionicons } from "@expo/vector-icons";
import { useFocusEffect, useRouter } from "expo-router";
import React, { useCallback, useState } from "react";
import { ActivityIndicator, Alert, Pressable, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { useTribes } from "../context/TribeContext";
import { useLocale, t } from "../i18n";
import { userMessage } from "../utils/errors";

/** Rows to choose from. Draws nothing for somebody with nothing to choose. */
export function TribeSelector() {
  const styles = useStyles();
  const { accent } = useColors();
  const { tribes, chosen, choose, refresh } = useTribes();
  // The id that is being saved; undefined while nothing is.
  const [saving, setSaving] = useState<string | null | undefined>(undefined);
  useLocale();

  useFocusEffect(
    useCallback(() => {
      void refresh();
    }, [refresh])
  );

  if (tribes.length === 0) return null;

  async function handleChoose(id: string | null) {
    if (saving !== undefined || id === (chosen?.id ?? null)) return;
    setSaving(id);
    try {
      await choose(id);
    } catch (err: unknown) {
      Alert.alert(t("common.error"), userMessage(err));
    } finally {
      setSaving(undefined);
    }
  }

  return (
    <View style={styles.selector} accessibilityRole="radiogroup" accessibilityLabel={t("tribe.choose")}>
      <Text style={styles.label}>{t("tribe.choose")}</Text>
      <Text style={styles.hint}>{t("tribe.choose_text")}</Text>
      {[{ id: null, name: t("tribe.all") }, ...tribes].map(({ id, name }) => {
        const selected = id === (chosen?.id ?? null);
        return (
          <Pressable
            key={id ?? "all"}
            style={styles.row}
            onPress={() => void handleChoose(id)}
            disabled={saving !== undefined}
            accessibilityRole="radio"
            accessibilityState={{ checked: selected, disabled: saving !== undefined }}
          >
            <Text style={[styles.name, selected && styles.nameSelected]}>{name}</Text>
            {saving === id ? (
              <ActivityIndicator size="small" color={accent} />
            ) : (
              <Ionicons
                name={selected ? "radio-button-on" : "radio-button-off"}
                size={22}
                color={selected ? accent : "#6b7280"}
              />
            )}
          </Pressable>
        );
      })}
    </View>
  );
}

/** Says where uploads go ("upload") or that a list is limited ("list"). Nothing for "All Tribes"; leads to the choice. */
export function TribeNote({ about, onSky = false }: { about: "upload" | "list"; onSky?: boolean }) {
  const styles = useStyles();
  const { accent } = useColors();
  const { chosen } = useTribes();
  const router = useRouter();
  useLocale();
  if (!chosen) return null;
  const key = about === "list" ? "tribe.list_note" : chosen.personal ? "tribe.upload_personal" : "tribe.upload_note";
  return (
    <Pressable
      style={[styles.note, onSky && styles.noteOnSky]}
      onPress={() => router.navigate("/(tabs)/profile")}
      accessibilityRole="button"
      accessibilityHint={t("tribe.change")}
    >
      <Ionicons name={chosen.personal ? "person-outline" : "people-outline"} size={18} color={accent} />
      <Text style={styles.noteText}>{t(key, { tribe: chosen.name })}</Text>
      <Ionicons name="chevron-forward" size={16} color="#6b7280" />
    </Pressable>
  );
}

const useStyles = themed(({ accent, accentSoft }) => ({
  selector: { marginTop: 16 },
  label: { fontSize: 14, color: "#374151" },
  hint: { color: "#4b5563", fontSize: 14, lineHeight: 19, marginTop: 2, marginBottom: 4 },
  row: {
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    minHeight: 48,
    borderBottomWidth: 1,
    borderBottomColor: "#f3f4f6",
  },
  name: { flex: 1, fontSize: 16, color: "#111827" },
  nameSelected: { fontWeight: "600", color: accent },
  note: {
    flexDirection: "row",
    alignItems: "center",
    gap: 10,
    minHeight: 44,
    paddingHorizontal: 14,
    paddingVertical: 10,
    marginHorizontal: 16,
    marginBottom: 12,
    borderRadius: 12,
    backgroundColor: accentSoft,
  },
  noteOnSky: { alignSelf: "stretch", marginHorizontal: 0, marginTop: 14, marginBottom: 0, backgroundColor: "#ffffff" },
  noteText: { flex: 1, fontSize: 14, lineHeight: 19, color: "#1f2937" },
}));

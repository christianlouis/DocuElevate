/**
 * AttentionScreen – the "Needs you" tab.
 *
 * Shows how many documents failed, were not filed everywhere or wait for
 * review, and opens each list read-only.  Actions come in later versions.
 */

import { Ionicons } from "@expo/vector-icons";
import { useRouter } from "expo-router";
import React, { useCallback, useState } from "react";
import {
  ActivityIndicator,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from "react-native";
import { useAttention } from "../context/AttentionContext";
import { useLocale, t } from "../i18n";
import api from "../services/api";
import type { AttentionGroup, AttentionKind } from "../utils/attention";
import { userMessage } from "../utils/errors";

const ROWS: { kind: AttentionKind; icon: keyof typeof Ionicons.glyphMap; color: string }[] = [
  { kind: "failed", icon: "close-circle-outline", color: "#b91c1c" },
  { kind: "delivery", icon: "cloud-offline-outline", color: "#b45309" },
  { kind: "review", icon: "eye-outline", color: "#1e40af" },
];

export default function AttentionScreen() {
  const router = useRouter();
  const { summary, refresh } = useAttention();
  const { lang } = useLocale();
  const [kind, setKind] = useState<AttentionKind | null>(null);
  const [groups, setGroups] = useState<AttentionGroup[]>([]);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadList = useCallback(
    async (target: AttentionKind) => {
      try {
        const data =
          target === "failed"
            ? await api.getAttentionFailed()
            : target === "delivery"
              ? await api.getAttentionDelivery()
              : await api.getAttentionReview(t("attention.review_title"), t("attention.review_hint"));
        setGroups(data);
        setError(null);
      } catch (err: unknown) {
        setError(userMessage(err, "attention.load_failed"));
      }
    },
    // The language is a dependency so server-translated texts reload after a switch.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lang]
  );

  const openKind = useCallback(
    async (target: AttentionKind) => {
      setKind(target);
      setLoading(true);
      setGroups([]);
      await loadList(target);
      setLoading(false);
    },
    [loadList]
  );

  const handleRefresh = useCallback(async () => {
    setRefreshing(true);
    await Promise.all([refresh(), kind ? loadList(kind) : Promise.resolve()]);
    setRefreshing(false);
  }, [kind, loadList, refresh]);

  const openFile = useCallback(
    (id: number) => router.push({ pathname: "/(tabs)/file-detail", params: { id: String(id) } }),
    [router]
  );

  const refreshControl = <RefreshControl refreshing={refreshing} onRefresh={handleRefresh} />;

  if (kind) {
    return (
      <ScrollView style={styles.container} contentContainerStyle={styles.content} refreshControl={refreshControl}>
        <Pressable
          style={styles.back}
          onPress={() => setKind(null)}
          accessibilityRole="button"
          accessibilityLabel={t("common.back")}
        >
          <Ionicons name="chevron-back" size={18} color="#1e40af" />
          <Text style={styles.backText}>{t(`attention.${kind}`)}</Text>
        </Pressable>
        {loading ? <ActivityIndicator size="large" color="#1e40af" style={{ marginTop: 32 }} /> : null}
        {error ? (
          <View style={styles.centerBlock}>
            <Text style={styles.errorText}>{error}</Text>
            <Pressable style={styles.retryButton} onPress={() => void loadList(kind)}>
              <Text style={styles.retryText}>{t("common.retry")}</Text>
            </Pressable>
          </View>
        ) : null}
        {!loading && !error && groups.length === 0 ? <CalmEmpty /> : null}
        {groups.map((group) => (
          <View key={group.key} style={styles.card}>
            {group.destination ? <Text style={styles.destination}>{group.destination}</Text> : null}
            <Text style={styles.groupTitle}>{group.title}</Text>
            {group.hint ? <Text style={styles.hint}>{group.hint}</Text> : null}
            {group.files.map((file) => (
              <Pressable
                key={file.id}
                style={({ pressed }) => [styles.fileRow, pressed && styles.pressed]}
                onPress={() => openFile(file.id)}
                accessibilityRole="button"
                accessibilityLabel={t("files.view_details", { filename: file.filename })}
              >
                <Text style={styles.fileName} numberOfLines={1}>
                  {file.filename}
                </Text>
                <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
              </Pressable>
            ))}
          </View>
        ))}
      </ScrollView>
    );
  }

  return (
    <ScrollView style={styles.container} contentContainerStyle={styles.content} refreshControl={refreshControl}>
      {summary && summary.failed + summary.delivery + summary.review === 0 ? <CalmEmpty /> : null}
      {ROWS.map(({ kind: rowKind, icon, color }) => {
        const count = summary?.[rowKind] ?? 0;
        return (
          <Pressable
            key={rowKind}
            style={({ pressed }) => [styles.summaryRow, pressed && styles.pressed]}
            onPress={() => void openKind(rowKind)}
            disabled={count === 0}
            accessibilityRole="button"
            accessibilityLabel={`${t(`attention.${rowKind}`)}: ${count}`}
          >
            <Ionicons name={icon} size={24} color={count ? color : "#9ca3af"} style={styles.rowIcon} />
            <Text style={[styles.rowLabel, count === 0 && styles.rowLabelDone]}>{t(`attention.${rowKind}`)}</Text>
            <Text style={[styles.count, count === 0 && styles.rowLabelDone]}>{count}</Text>
          </Pressable>
        );
      })}
    </ScrollView>
  );
}

function CalmEmpty() {
  return (
    <View style={styles.centerBlock}>
      <Ionicons name="checkmark-circle-outline" size={48} color="#047857" style={{ marginBottom: 12 }} />
      <Text style={styles.emptyText}>{t("attention.nothing_title")}</Text>
      <Text style={styles.emptyHint}>{t("attention.nothing_hint")}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: "#f9fafb" },
  content: { padding: 16 },
  summaryRow: {
    flexDirection: "row",
    alignItems: "center",
    backgroundColor: "#fff",
    borderRadius: 10,
    padding: 16,
    marginBottom: 10,
    minHeight: 56,
  },
  pressed: { opacity: 0.7 },
  rowIcon: { marginRight: 12 },
  rowLabel: { flex: 1, fontSize: 16, color: "#111827", fontWeight: "600" },
  rowLabelDone: { color: "#9ca3af" },
  count: { fontSize: 18, fontWeight: "700", color: "#111827" },
  back: { flexDirection: "row", alignItems: "center", minHeight: 44, marginBottom: 8 },
  backText: { fontSize: 17, fontWeight: "700", color: "#1e40af", marginLeft: 4 },
  card: { backgroundColor: "#fff", borderRadius: 10, padding: 14, marginBottom: 12 },
  destination: { fontSize: 12, color: "#6b7280", marginBottom: 2 },
  groupTitle: { fontSize: 15, fontWeight: "700", color: "#111827" },
  hint: { fontSize: 13, color: "#4b5563", marginTop: 4, marginBottom: 6, lineHeight: 18 },
  fileRow: {
    flexDirection: "row",
    alignItems: "center",
    minHeight: 44,
    borderTopWidth: StyleSheet.hairlineWidth,
    borderTopColor: "#e5e7eb",
  },
  fileName: { flex: 1, fontSize: 14, color: "#1e40af" },
  centerBlock: { alignItems: "center", paddingVertical: 32 },
  errorText: { color: "#374151", fontSize: 15, textAlign: "center", marginBottom: 16, lineHeight: 21 },
  retryButton: { backgroundColor: "#1e40af", borderRadius: 8, paddingHorizontal: 24, paddingVertical: 10 },
  retryText: { color: "#fff", fontWeight: "600" },
  emptyText: { fontSize: 16, color: "#374151", marginBottom: 8 },
  emptyHint: { fontSize: 13, color: "#6b7280", textAlign: "center", paddingHorizontal: 32 },
});

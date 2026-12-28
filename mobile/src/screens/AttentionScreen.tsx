/**
 * AttentionScreen – the "Needs you" tab.
 *
 * Starts with the open questions as a conversation (components/AttentionFeed.tsx).
 * Below, it shows how many documents failed, were not filed everywhere or wait
 * for review.  In the failed and delivery lists each document has the buttons the
 * server offers for its group: try again, enter the PDF password, send again,
 * do not send.
 */

import { Ionicons } from "@expo/vector-icons";
import { useFocusEffect, useLocalSearchParams, useRouter } from "expo-router";
import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ActivityIndicator,
  Alert,
  Linking,
  Modal,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";
import { themed, useColors } from "../context/BrandContext";
import AttentionFeed from "../components/AttentionFeed";
import { useAttention } from "../context/AttentionContext";
import { useLocale, t } from "../i18n";
import api from "../services/api";
import { badgeTotal, groupActions, listFromNotificationData, removeFile, type AttentionAction, type AttentionFile, type AttentionGroup, type AttentionKind } from "../utils/attention";
import { userMessage } from "../utils/errors";

const ROWS: { kind: AttentionKind; icon: keyof typeof Ionicons.glyphMap; color?: string }[] = [
  { kind: "failed", icon: "close-circle-outline", color: "#b91c1c" },
  { kind: "delivery", icon: "cloud-offline-outline", color: "#b45309" },
  { kind: "review", icon: "eye-outline" },
];

export default function AttentionScreen() {
  const styles = useStyles();
  const { accent } = useColors();
  const router = useRouter();
  const { list, item, at } = useLocalSearchParams<{ list?: string; item?: string; at?: string }>();
  const firstQuestion = item && /^\d+$/.test(item) ? Number(item) : undefined;
  const { summary, refresh } = useAttention();
  const { lang } = useLocale();
  const [kind, setKind] = useState<AttentionKind | null>(null);
  /** False on servers without the conversation: then the lists stand alone, as before. */
  const [hasFeed, setHasFeed] = useState(true);
  const [feedKey, setFeedKey] = useState(0);
  const [groups, setGroups] = useState<AttentionGroup[]>([]);
  /** Others of this kind can wait; they are on the web page. */
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [unlockTarget, setUnlockTarget] = useState<{ file: AttentionFile; groupKey: string } | null>(null);
  const [password, setPassword] = useState("");
  const [unlockError, setUnlockError] = useState<string | null>(null);

  const loadList = useCallback(
    async (target: AttentionKind) => {
      try {
        const data =
          target === "failed"
            ? { groups: await api.getAttentionFailed(), more: false }
            : target === "delivery"
              ? await api.getAttentionDelivery()
              : await api.getAttentionReview(t("attention.review_title"), t("attention.review_hint"), lang);
        setGroups(data.groups);
        setMore(data.more);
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

  // A tapped push opens its list directly, or the conversation with its question first.
  useEffect(() => {
    const target = listFromNotificationData({ list });
    if (target) void Promise.resolve().then(() => openKind(target));
    else if (at) void Promise.resolve().then(() => setKind(null));
  }, [list, at, openKind]);

  // Coming back from a document: what was settled there is no longer on the list.
  const kindRef = useRef(kind);
  useEffect(() => {
    kindRef.current = kind;
  }, [kind]);
  useFocusEffect(
    useCallback(() => {
      if (kindRef.current) void loadList(kindRef.current);
    }, [loadList])
  );

  const handleRefresh = useCallback(async () => {
    setRefreshing(true);
    setFeedKey((key) => key + 1);
    await Promise.all([refresh(), kind ? loadList(kind) : Promise.resolve()]);
    setRefreshing(false);
  }, [kind, loadList, refresh]);

  const openFile = useCallback(
    (file: AttentionFile) => {
      // Review items open the edit form; other documents open their details.
      if (file.questionId !== undefined || file.itemId !== undefined) {
        router.push({
          pathname: "/(tabs)/metadata-edit",
          // Empty values, because the screen keeps the parameters of the document before.
          params: {
            id: String(file.id),
            item: file.questionId === undefined ? String(file.itemId) : "",
            question: String(file.questionId ?? ""),
            why: file.error ?? "",
          },
        });
      } else {
        router.push({ pathname: "/(tabs)/file-detail", params: { id: String(file.id) } });
      }
    },
    [router]
  );

  const finish = useCallback(
    (file: AttentionFile, groupKey: string) => {
      setGroups((current) => removeFile(current, file.id, groupKey));
      void refresh();
    },
    [refresh]
  );

  /** Run one request for one document; only that button is disabled meanwhile. */
  const run = useCallback(
    async (file: AttentionFile, group: AttentionGroup, action: AttentionAction, call: () => Promise<void>) => {
      const id = `${file.id}:${group.key}:${action}`;
      setBusy(id);
      setActionError(null);
      try {
        await call();
        finish(file, group.key);
      } catch (err: unknown) {
        setActionError(userMessage(err, "attention.action_failed"));
      } finally {
        setBusy((current) => (current === id ? null : current));
      }
    },
    [finish]
  );

  const onAction = useCallback(
    (file: AttentionFile, group: AttentionGroup, action: AttentionAction) => {
      const step = group.destinationStep;
      if (action === "retry") {
        void run(file, group, action, () => api.reprocessFile(file.id));
      } else if (action === "unlock") {
        setPassword("");
        setUnlockError(null);
        setUnlockTarget({ file, groupKey: group.key });
      } else if (action === "resend" && step) {
        void run(file, group, action, () => api.redeliverFile(file.id, step));
      } else if (action === "skip" && step) {
        Alert.alert(t("attention.skip_title"), t("attention.skip_message", { destination: group.destination ?? "" }), [
          { text: t("common.cancel"), style: "cancel" },
          {
            text: t("attention.skip_confirm"),
            style: "destructive",
            onPress: () => void run(file, group, action, () => api.skipDelivery(file.id, step)),
          },
        ]);
      }
    },
    [run]
  );

  /** Answer for every document of the group, then load the list again: it may hold more than was shown. */
  const runAll = useCallback(
    async (group: AttentionGroup, action: "resend" | "skip") => {
      const step = group.destinationStep;
      if (!step) return;
      setBusy(`${group.key}:${action}`);
      setActionError(null);
      try {
        const done = await (action === "resend"
          ? api.redeliverFiles(group.fileIds, step)
          : api.skipDeliveries(group.fileIds, step));
        await Promise.all([loadList("delivery"), refresh()]);
        const left = group.fileIds.length - done.length;
        if (left > 0) setActionError(t("attention.bulk_partial", { count: String(left) }));
      } catch (err: unknown) {
        setActionError(userMessage(err, "attention.action_failed"));
      } finally {
        setBusy(null);
      }
    },
    [loadList, refresh]
  );

  const onGroupAction = useCallback(
    (group: AttentionGroup, action: "resend" | "skip") => {
      if (action === "resend") {
        void runAll(group, action);
        return;
      }
      const message = group.destination
        ? t("attention.skip_all_message", { destination: group.destination })
        : t("attention.skip_all_message_unnamed");
      Alert.alert(t("attention.skip_all_title", { count: String(group.fileIds.length) }), message, [
        { text: t("common.cancel"), style: "cancel" },
        { text: t("attention.skip_confirm"), style: "destructive", onPress: () => void runAll(group, action) },
      ]);
    },
    [runAll]
  );

  const submitUnlock = useCallback(async () => {
    if (!unlockTarget || !password) return;
    const id = `${unlockTarget.file.id}:unlock`;
    const entered = password;
    setBusy(id);
    setUnlockError(null);
    try {
      await api.unlockFile(unlockTarget.file.id, entered);
      finish(unlockTarget.file, unlockTarget.groupKey);
      setUnlockTarget(null);
    } catch (err: unknown) {
      setUnlockError(userMessage(err, "attention.action_failed"));
    } finally {
      // Never keep the password around once the request is over.
      setPassword("");
      setBusy(null);
    }
  }, [finish, password, unlockTarget]);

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
          <Ionicons name="chevron-back" size={18} color={accent} />
          <Text style={styles.backText}>{t(`attention.${kind}`)}</Text>
        </Pressable>
        {loading ? <ActivityIndicator size="large" color={accent} style={{ marginTop: 32 }} /> : null}
        {error ? (
          <View style={styles.centerBlock}>
            <Text style={styles.errorText}>{error}</Text>
            <Pressable style={styles.retryButton} onPress={() => void loadList(kind)}>
              <Text style={styles.retryText}>{t("common.retry")}</Text>
            </Pressable>
          </View>
        ) : null}
        {!loading && !error && groups.length === 0 ? <CalmEmpty /> : null}
        {actionError ? <Text style={styles.actionError}>{actionError}</Text> : null}
        {groups.map((group) => (
          <View key={group.key} style={styles.card}>
            {group.destination ? <Text style={styles.destination}>{group.destination}</Text> : null}
            <Text style={styles.groupTitle}>{group.title}</Text>
            {group.hint ? <Text style={styles.hint}>{group.hint}</Text> : null}
            {groupActions(group).length ? (
              <View style={styles.actionRow}>
                {groupActions(group).map((action) => {
                  const running = busy === `${group.key}:${action}`;
                  const label = t(`attention.action_${action}_all`, { count: String(group.fileIds.length) });
                  return (
                    <Pressable
                      key={action}
                      style={[styles.actionButton, action === "skip" && styles.actionSecondary, busy !== null && styles.pressed]}
                      disabled={busy !== null}
                      onPress={() => onGroupAction(group, action)}
                      accessibilityRole="button"
                      accessibilityState={{ disabled: busy !== null, busy: running }}
                      accessibilityLabel={group.destination ? `${label}: ${group.destination}` : label}
                    >
                      {running ? (
                        <ActivityIndicator size="small" color={action === "skip" ? "#374151" : "#fff"} />
                      ) : (
                        <Text style={[styles.actionText, action === "skip" && styles.actionSecondaryText]}>{label}</Text>
                      )}
                    </Pressable>
                  );
                })}
              </View>
            ) : null}
            {group.files.map((file) => (
              <View key={file.id} style={styles.fileBlock}>
                <Pressable
                  style={({ pressed }) => [styles.fileRow, pressed && styles.pressed]}
                  onPress={() => openFile(file)}
                  accessibilityRole="button"
                  accessibilityLabel={t("files.view_details", { filename: file.filename })}
                >
                  <Text style={styles.fileName} numberOfLines={1}>
                    {file.filename}
                  </Text>
                  <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
                </Pressable>
                {file.error ? (
                  <Text style={styles.fileError} numberOfLines={3}>
                    {file.error}
                  </Text>
                ) : null}
                {group.actions.length ? (
                  <View style={styles.actionRow}>
                    {group.actions.map((action) => {
                      const running = busy === `${file.id}:${group.key}:${action}`;
                      return (
                        <Pressable
                          key={action}
                          style={[styles.actionButton, action === "skip" && styles.actionSecondary, running && styles.pressed]}
                          disabled={running}
                          onPress={() => onAction(file, group, action)}
                          accessibilityRole="button"
                          accessibilityState={{ disabled: running }}
                          accessibilityLabel={`${t(`attention.action_${action}`)}: ${file.filename}`}
                        >
                          <Text style={[styles.actionText, action === "skip" && styles.actionSecondaryText]}>
                            {t(`attention.action_${action}`)}
                          </Text>
                        </Pressable>
                      );
                    })}
                  </View>
                ) : null}
              </View>
            ))}
          </View>
        ))}
        {(kind === "delivery" && groups.length > 0) || more ? (
          <Pressable
            style={styles.webLink}
            onPress={() => void Linking.openURL(`${api.getBaseUrl()}/attention/${kind}`)}
            accessibilityRole="link"
          >
            <Text style={styles.webLinkText}>{t(more ? "attention.older_on_web" : "attention.more_on_web")}</Text>
          </Pressable>
        ) : null}
        <Modal visible={unlockTarget !== null} transparent animationType="fade" onRequestClose={() => setUnlockTarget(null)}>
          <View style={styles.modalBackdrop}>
            <View style={styles.modalCard}>
              <Text style={styles.groupTitle}>{t("attention.unlock_title")}</Text>
              <Text style={styles.hint} numberOfLines={2}>
                {unlockTarget?.file.filename}
              </Text>
              <TextInput
                style={styles.input}
                value={password}
                onChangeText={setPassword}
                secureTextEntry
                autoCapitalize="none"
                autoCorrect={false}
                autoComplete="off"
                textContentType="none"
                placeholder={t("attention.unlock_placeholder")}
                accessibilityLabel={t("attention.unlock_placeholder")}
                onSubmitEditing={() => void submitUnlock()}
              />
              {unlockError ? <Text style={styles.actionError}>{unlockError}</Text> : null}
              <View style={styles.actionRow}>
                <Pressable
                  style={[styles.actionButton, styles.actionSecondary]}
                  onPress={() => setUnlockTarget(null)}
                  accessibilityRole="button"
                >
                  <Text style={styles.actionSecondaryText}>{t("common.cancel")}</Text>
                </Pressable>
                <Pressable
                  style={[styles.actionButton, (!password || busy !== null) && styles.pressed]}
                  disabled={!password || busy !== null}
                  onPress={() => void submitUnlock()}
                  accessibilityRole="button"
                  accessibilityState={{ disabled: !password || busy !== null }}
                >
                  <Text style={styles.actionText}>{t("attention.action_unlock")}</Text>
                </Pressable>
              </View>
            </View>
          </View>
        </Modal>
      </ScrollView>
    );
  }

  return (
    <ScrollView style={styles.container} contentContainerStyle={styles.content} refreshControl={refreshControl}>
      {hasFeed ? (
        <>
          <AttentionFeed
            first={firstQuestion}
            tapped={`${at ?? ""}:${feedKey}`}
            onChange={() => void refresh()}
            onSupported={setHasFeed}
          />
          <Text style={styles.listsTitle} accessibilityRole="header">
            {t("attention.lists")}
          </Text>
        </>
      ) : null}
      {!hasFeed && summary && badgeTotal(summary) === 0 ? <CalmEmpty /> : null}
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
            <Ionicons name={icon} size={24} color={count ? color ?? accent : "#9ca3af"} style={styles.rowIcon} />
            <Text style={[styles.rowLabel, count === 0 && styles.rowLabelDone]}>{t(`attention.${rowKind}`)}</Text>
            <Text style={[styles.count, count === 0 && styles.rowLabelDone]}>{count}</Text>
          </Pressable>
        );
      })}
      {!hasFeed && summary?.questions ? (
        // Answers may confirm tax entries, so they are given on the web page, which shows what each one does.
        <Pressable
          style={({ pressed }) => [styles.summaryRow, pressed && styles.pressed]}
          onPress={() => void Linking.openURL(`${api.getBaseUrl()}/attention/questions`)}
          accessibilityRole="link"
          accessibilityLabel={`${t("attention.questions")}: ${summary.questions}`}
        >
          <Ionicons name="chatbubble-ellipses-outline" size={24} color={accent} style={styles.rowIcon} />
          <Text style={styles.rowLabel}>{t("attention.questions")}</Text>
          <Text style={styles.count}>{summary.questions}</Text>
        </Pressable>
      ) : null}
    </ScrollView>
  );
}

function CalmEmpty() {
  const styles = useStyles();
  return (
    <View style={styles.centerBlock}>
      <Ionicons name="checkmark-circle-outline" size={48} color="#047857" style={{ marginBottom: 12 }} />
      <Text style={styles.emptyText}>{t("attention.nothing_title")}</Text>
      <Text style={styles.emptyHint}>{t("attention.nothing_hint")}</Text>
    </View>
  );
}

const useStyles = themed(({ accent }) => ({
  container: { flex: 1, backgroundColor: "#f9fafb" },
  content: { padding: 16 },
  listsTitle: { fontSize: 14, fontWeight: "700", color: "#4b5563", marginBottom: 8 },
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
  backText: { fontSize: 17, fontWeight: "700", color: accent, marginLeft: 4 },
  card: { backgroundColor: "#fff", borderRadius: 10, padding: 14, marginBottom: 12 },
  destination: { fontSize: 12, color: "#6b7280", marginBottom: 2 },
  groupTitle: { fontSize: 15, fontWeight: "700", color: "#111827" },
  hint: { fontSize: 13, color: "#4b5563", marginTop: 4, marginBottom: 6, lineHeight: 18 },
  fileBlock: { borderTopWidth: StyleSheet.hairlineWidth, borderTopColor: "#e5e7eb" },
  actionRow: { flexDirection: "row", flexWrap: "wrap", gap: 8, paddingBottom: 10 },
  actionButton: {
    backgroundColor: accent,
    borderRadius: 8,
    paddingHorizontal: 14,
    minHeight: 44,
    justifyContent: "center",
  },
  actionSecondary: { backgroundColor: "#fff", borderWidth: 1, borderColor: "#d1d5db" },
  actionText: { color: "#fff", fontWeight: "600", fontSize: 14 },
  actionSecondaryText: { color: "#374151", fontWeight: "600", fontSize: 14 },
  actionError: { color: "#b91c1c", fontSize: 14, marginVertical: 8, lineHeight: 20 },
  webLink: { minHeight: 44, justifyContent: "center", alignItems: "center" },
  webLinkText: { color: accent, fontSize: 14, textDecorationLine: "underline" },
  modalBackdrop: { flex: 1, backgroundColor: "rgba(0,0,0,0.4)", justifyContent: "center", padding: 24 },
  modalCard: { backgroundColor: "#fff", borderRadius: 12, padding: 16 },
  input: {
    borderWidth: 1,
    borderColor: "#d1d5db",
    borderRadius: 8,
    paddingHorizontal: 12,
    minHeight: 44,
    marginTop: 8,
    marginBottom: 8,
    fontSize: 16,
  },
  fileRow: {
    flexDirection: "row",
    alignItems: "center",
    minHeight: 44,
  },
  fileError: { fontSize: 12, color: "#4b5563", lineHeight: 17, marginBottom: 8 },
  fileName: { flex: 1, fontSize: 14, color: accent },
  centerBlock: { alignItems: "center", paddingVertical: 32 },
  errorText: { color: "#374151", fontSize: 15, textAlign: "center", marginBottom: 16, lineHeight: 21 },
  retryButton: { backgroundColor: accent, borderRadius: 8, paddingHorizontal: 24, paddingVertical: 10 },
  retryText: { color: "#fff", fontWeight: "600" },
  emptyText: { fontSize: 16, color: "#374151", marginBottom: 8 },
  emptyHint: { fontSize: 13, color: "#6b7280", textAlign: "center", paddingHorizontal: 32 },
}));

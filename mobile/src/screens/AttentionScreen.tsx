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
import { useFocusEffect, useLocalSearchParams, useNavigation, useRouter } from "expo-router";
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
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
import { useInterface } from "../context/InterfaceContext";
import { useLocale, t } from "../i18n";
import { BackButton, Button, Paper } from "../next/ui";
import api from "../services/api";
import {
  badgeTotal,
  groupActions,
  listFromNotificationData,
  removeFile,
  type AttentionAction,
  type AttentionFile,
  type AttentionGroup,
  type AttentionKind,
} from "../utils/attention";
import { userMessage } from "../utils/errors";

const ROWS: { kind: AttentionKind; icon: keyof typeof Ionicons.glyphMap }[] = [
  { kind: "failed", icon: "alert-circle-outline" },
  { kind: "delivery", icon: "cloud-offline-outline" },
  { kind: "review", icon: "eye-outline" },
];

export default function AttentionScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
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

  // Inside a list the arrow of the header leads back to the overview.
  const navigation = useNavigation();
  const isNew = useInterface().name === "next";
  useLayoutEffect(() => {
    const color = isNew ? undefined : "#ffffff";
    navigation.setOptions({
      headerLeft: kind
        ? () => <BackButton onPress={() => setKind(null)} color={color} />
        : isNew
          ? () => <BackButton />
          : undefined,
    });
  }, [navigation, kind, isNew]);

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

  const refreshControl = <RefreshControl refreshing={refreshing} onRefresh={handleRefresh} tintColor={palette.blue} />;

  if (kind) {
    return (
      <ScrollView style={styles.container} refreshControl={refreshControl}>
        <View style={styles.head}>
          <Text style={styles.heading} accessibilityRole="header">
            {t(`attention.${kind}`)}
          </Text>
        </View>
        <View style={styles.content}>
          {loading ? <ActivityIndicator size="large" color={palette.blue} style={{ marginTop: 32 }} /> : null}
          {error ? (
            <View style={styles.centerBlock}>
              <Text style={styles.errorText}>{error}</Text>
              <Button title={t("common.retry")} onPress={() => void loadList(kind)} />
            </View>
          ) : null}
          {!loading && !error && groups.length === 0 ? <CalmEmpty /> : null}
          {actionError ? <Text style={styles.actionError}>{actionError}</Text> : null}
          {groups.map((group) => (
            <View key={group.key} style={styles.group}>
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
                        style={[
                          styles.actionButton,
                          action === "skip" && styles.actionSecondary,
                          busy !== null && styles.pressed,
                        ]}
                        disabled={busy !== null}
                        onPress={() => onGroupAction(group, action)}
                        accessibilityRole="button"
                        accessibilityState={{ disabled: busy !== null, busy: running }}
                        accessibilityLabel={group.destination ? `${label}: ${group.destination}` : label}
                      >
                        {running ? (
                          <ActivityIndicator size="small" color={action === "skip" ? palette.blue : "#fff"} />
                        ) : (
                          <Text style={[styles.actionText, action === "skip" && styles.actionSecondaryText]}>
                            {label}
                          </Text>
                        )}
                      </Pressable>
                    );
                  })}
                </View>
              ) : null}
              {group.files.map((file) => (
                <View key={file.id} style={styles.card}>
                  <Pressable
                    style={({ pressed }) => [styles.fileRow, pressed && styles.pressed]}
                    onPress={() => openFile(file)}
                    accessibilityRole="button"
                    accessibilityLabel={t("files.view_details", { filename: file.filename })}
                  >
                    <Paper fileId={file.id} width={120} style={styles.thumb} />
                    <Text style={styles.fileName} numberOfLines={2}>
                      {file.filename}
                    </Text>
                    <Ionicons name="chevron-forward" size={20} color={palette.muted} />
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
                            style={[
                              styles.actionButton,
                              action === "skip" && styles.actionSecondary,
                              running && styles.pressed,
                            ]}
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
        </View>
        <Modal
          visible={unlockTarget !== null}
          transparent
          animationType="fade"
          onRequestClose={() => setUnlockTarget(null)}
        >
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
    <ScrollView style={styles.container} refreshControl={refreshControl}>
      {hasFeed ? (
        <AttentionFeed
          first={firstQuestion}
          tapped={`${at ?? ""}:${feedKey}`}
          onChange={() => void refresh()}
          onSupported={setHasFeed}
        />
      ) : null}
      <View style={styles.content}>
        {hasFeed ? (
          <Text style={styles.listsTitle} accessibilityRole="header">
            {t("attention.lists")}
          </Text>
        ) : null}
        {!hasFeed && summary && badgeTotal(summary) === 0 ? <CalmEmpty /> : null}
        {ROWS.map(({ kind: rowKind, icon }) => {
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
              <View style={[styles.symbol, rowKind === "failed" && count > 0 && styles.symbolFailed]}>
                <Ionicons
                  name={count ? icon : "checkmark"}
                  size={24}
                  color={!count ? palette.muted : rowKind === "failed" ? palette.danger : palette.blue}
                />
              </View>
              <Text style={[styles.rowLabel, count === 0 && styles.rowLabelDone]}>{t(`attention.${rowKind}`)}</Text>
              {count > 0 ? (
                <>
                  <Text style={styles.count}>{count.toLocaleString(lang)}</Text>
                  <Ionicons name="chevron-forward" size={20} color={palette.muted} />
                </>
              ) : null}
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
            <View style={styles.symbol}>
              <Ionicons name="chatbubble-ellipses-outline" size={24} color={palette.blue} />
            </View>
            <Text style={styles.rowLabel}>{t("attention.questions")}</Text>
            <Text style={styles.count}>{summary.questions.toLocaleString(lang)}</Text>
            <Ionicons name="chevron-forward" size={20} color={palette.muted} />
          </Pressable>
        ) : null}
      </View>
    </ScrollView>
  );
}

function CalmEmpty() {
  const styles = useStyles();
  const { next: palette } = useColors();
  return (
    <View style={styles.centerBlock}>
      <View style={styles.done}>
        <Ionicons name="checkmark" size={34} color={palette.blue} />
      </View>
      <Text style={styles.emptyText}>{t("attention.nothing_title")}</Text>
      <Text style={styles.emptyHint}>{t("attention.nothing_hint")}</Text>
    </View>
  );
}

const useStyles = themed(({ next: palette }) => ({
  container: { flex: 1, backgroundColor: "#fff" },
  content: { gap: 12, padding: 14, paddingBottom: 28 },
  listsTitle: { fontSize: 20, fontWeight: "700", letterSpacing: -0.4, color: palette.ink, marginLeft: 4, marginTop: 6 },
  summaryRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 16,
    minHeight: 78,
    paddingVertical: 12,
    paddingLeft: 14,
    paddingRight: 12,
    borderWidth: 1.5,
    borderColor: palette.line,
    borderRadius: 20,
  },
  pressed: { opacity: 0.6 },
  symbol: {
    width: 48,
    height: 48,
    borderRadius: 16,
    backgroundColor: palette.pale,
    alignItems: "center",
    justifyContent: "center",
  },
  symbolFailed: { backgroundColor: "#fdecea" },
  rowLabel: { flex: 1, fontSize: 17, color: palette.ink, fontWeight: "700", letterSpacing: -0.2 },
  rowLabelDone: { color: palette.muted, fontWeight: "500" },
  count: { fontSize: 20, fontWeight: "700", color: palette.ink },
  head: { paddingHorizontal: 18, paddingVertical: 24, backgroundColor: palette.sky },
  heading: { color: palette.ink, fontSize: 31, lineHeight: 37, fontWeight: "700", letterSpacing: -1 },
  group: { gap: 12, marginBottom: 18 },
  destination: {
    alignSelf: "flex-start",
    overflow: "hidden",
    marginLeft: 4,
    paddingHorizontal: 11,
    paddingVertical: 4,
    borderRadius: 13,
    backgroundColor: palette.pale,
    color: palette.ink,
    fontSize: 14,
    fontWeight: "600",
  },
  groupTitle: {
    fontSize: 20,
    lineHeight: 26,
    fontWeight: "700",
    letterSpacing: -0.4,
    color: palette.ink,
    marginHorizontal: 4,
  },
  hint: { fontSize: 16, color: palette.muted, marginTop: -6, marginHorizontal: 4, lineHeight: 22 },
  card: { gap: 12, padding: 14, borderWidth: 1.5, borderColor: palette.line, borderRadius: 20 },
  thumb: { width: 42, transform: [{ rotate: "-4deg" }] },
  actionRow: { flexDirection: "row", flexWrap: "wrap", gap: 8 },
  actionButton: {
    flexGrow: 1,
    alignItems: "center",
    backgroundColor: palette.blue,
    borderRadius: 14,
    paddingHorizontal: 16,
    paddingVertical: 8,
    minHeight: 46,
    justifyContent: "center",
  },
  actionSecondary: { backgroundColor: palette.pale },
  actionText: { color: "#fff", fontWeight: "600", fontSize: 16, textAlign: "center" },
  actionSecondaryText: { color: palette.blue, fontWeight: "600", fontSize: 16, textAlign: "center" },
  actionError: { color: palette.danger, fontSize: 15, marginHorizontal: 4, lineHeight: 21 },
  webLink: { minHeight: 44, justifyContent: "center", alignItems: "center" },
  webLinkText: { color: palette.blue, fontSize: 16, fontWeight: "600" },
  modalBackdrop: { flex: 1, backgroundColor: "rgba(16, 37, 67, 0.45)", justifyContent: "center", padding: 20 },
  modalCard: { gap: 14, backgroundColor: "#fff", borderRadius: 26, padding: 20 },
  input: {
    borderWidth: 1.5,
    borderColor: palette.edge,
    borderRadius: 15,
    paddingHorizontal: 14,
    minHeight: 50,
    fontSize: 17,
    color: palette.ink,
  },
  fileRow: { flexDirection: "row", alignItems: "center", gap: 16, minHeight: 60, paddingLeft: 4 },
  fileError: { fontSize: 14, color: palette.muted, lineHeight: 19, marginHorizontal: 4 },
  fileName: { flex: 1, fontSize: 17, lineHeight: 22, fontWeight: "600", color: palette.ink },
  centerBlock: { alignItems: "center", gap: 14, paddingVertical: 36 },
  errorText: { color: palette.ink, fontSize: 17, textAlign: "center", lineHeight: 24 },
  done: {
    width: 68,
    height: 68,
    borderRadius: 34,
    backgroundColor: palette.pale,
    alignItems: "center",
    justifyContent: "center",
  },
  emptyText: { fontSize: 22, fontWeight: "700", letterSpacing: -0.5, color: palette.ink },
  emptyHint: { fontSize: 16, lineHeight: 22, color: palette.muted, textAlign: "center", paddingHorizontal: 32 },
}));

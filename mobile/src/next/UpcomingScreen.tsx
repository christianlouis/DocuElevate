/** What is coming up: payments, deadlines and own dates, to tick off (#2146). The server sorts and groups them. */

import { Ionicons } from "@expo/vector-icons";
import { useRouter } from "expo-router";
import * as WebBrowser from "expo-web-browser";
import React, { useCallback, useState } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { useAuth } from "../context/AuthContext";
import { themed, useColors } from "../context/BrandContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { shownDay, splitGroups } from "../utils/due";
import { webUrl } from "../utils/webLinks";
import type { Due, UpcomingData } from "./types";
import { Button, guarded, LoadError, Loading, useScreenData } from "./ui";

const keyOf = ({ id, own }: Due) => (own ? `own-${own}` : `fact-${id}`);
const load = () => api.getUpcoming();

function UpcomingScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { baseUrl } = useAuth();
  const { lang } = useLocale();
  const { data, error, reload } = useScreenData(load);
  const [later, setLater] = useState(false);
  // What was ticked off stays in its place with a way back, until the list loads again.
  const [gone, setGone] = useState<{ of: UpcomingData | null; keys: string[] }>({ of: null, keys: [] });
  const [busy, setBusy] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  const openWeb = useCallback(
    (path: string) => {
      const url = webUrl(baseUrl, path);
      if (url) void WebBrowser.openBrowserAsync(url).then(() => reload(), () => undefined);
    },
    [baseUrl, reload]
  );

  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  const ticked = gone.of === data ? gone.keys : [];
  const groups = splitGroups(data.groups);
  const shown = later || !groups.now.length ? [...groups.now, ...groups.later] : groups.now;

  async function change(due: Due, status: "done" | "dismissed" | "open") {
    const key = keyOf(due);
    if (busy) return;
    setBusy(key);
    setFailed(false);
    try {
      await api.setDue(due, status);
      const others = ticked.filter((one) => one !== key);
      setGone({ of: data, keys: status === "open" ? others : [...others, key] });
    } catch {
      setFailed(true);
    } finally {
      setBusy(null);
    }
  }

  function open({ file_id: id, path }: Due) {
    if (id) router.push({ pathname: "/(tabs)/file-detail", params: { id: String(id) } });
    else if (path) openWeb(path);
  }

  return (
    <ScrollView style={styles.screen} contentContainerStyle={styles.content}>
      <Text style={styles.heading} accessibilityRole="header">
        {t("next.upcoming")}
      </Text>
      <Text style={styles.text}>{t(data.groups.length ? "next.upcoming_text" : "next.upcoming_none")}</Text>
      {(error || failed) && (
        <Text style={styles.error} accessibilityRole="alert">
          {error ?? t("next.upcoming_failed")}
        </Text>
      )}
      {shown.map((group) => (
        <View key={group.key}>
          <Text style={[styles.group, group.key === "overdue" && styles.late]} accessibilityRole="header">
            {t(`next.upcoming_${group.key}`)}
          </Text>
          {group.items.map((due) => {
            const key = keyOf(due);
            const small = [shownDay(due.day, lang), due.note].filter(Boolean).join(" · ");
            const word = t(due.payment ? "next.upcoming_paid" : "next.upcoming_done");
            if (ticked.includes(key)) {
              return (
                <View key={key} style={[styles.line, styles.row]}>
                  <Text style={[styles.info, styles.small]}>{`${t("next.upcoming_gone")}: ${due.label}`}</Text>
                  <Pressable
                    style={styles.quiet}
                    onPress={() => void change(due, "open")}
                    disabled={busy !== null}
                    accessibilityRole="button"
                    accessibilityLabel={`${t("next.upcoming_undo")}: ${due.label}`}
                  >
                    <Text style={styles.quietText}>{t("next.upcoming_undo")}</Text>
                  </Pressable>
                </View>
              );
            }
            const leads = Boolean(due.file_id || due.path);
            return (
              <View key={key} style={styles.line}>
                <Pressable
                  style={styles.row}
                  onPress={() => open(due)}
                  disabled={!leads}
                  accessibilityRole={leads ? "button" : "text"}
                  accessibilityLabel={[due.label, small, due.amount].filter(Boolean).join(", ")}
                >
                  <View style={styles.info}>
                    <Text style={styles.title}>{due.label}</Text>
                    {small !== "" && <Text style={styles.small}>{small}</Text>}
                  </View>
                  {due.amount !== "" && <Text style={styles.title}>{due.amount}</Text>}
                </Pressable>
                <View style={styles.acts}>
                  <Pressable
                    style={styles.done}
                    onPress={() => void change(due, "done")}
                    disabled={busy !== null}
                    accessibilityRole="button"
                    accessibilityLabel={`${word}: ${due.label}`}
                  >
                    <Ionicons name="checkmark" size={18} color={palette.blue} />
                    <Text style={styles.quietText}>{word}</Text>
                  </Pressable>
                  <Pressable
                    style={styles.quiet}
                    onPress={() => void change(due, "dismissed")}
                    disabled={busy !== null}
                    accessibilityRole="button"
                    accessibilityLabel={`${t("next.upcoming_drop")}: ${due.label}`}
                  >
                    <Text style={styles.dropText}>{t("next.upcoming_drop")}</Text>
                  </Pressable>
                </View>
              </View>
            );
          })}
        </View>
      ))}
      <View style={styles.foot}>
        {shown.length < data.groups.length && (
          <Button title={t("next.upcoming_rest")} quiet onPress={() => setLater(true)} />
        )}
        {data.more && <Button title={t("next.upcoming_more")} quiet onPress={() => openWeb("/upcoming")} />}
        <Button title={t("next.upcoming_web")} quiet onPress={() => openWeb("/upcoming")} />
      </View>
    </ScrollView>
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: "#fff" },
  content: { padding: 20, paddingBottom: 36 },
  heading: { color: palette.ink, fontSize: 30, fontWeight: "700", letterSpacing: -0.9 },
  text: { color: palette.muted, fontSize: 17, lineHeight: 24, marginTop: 6 },
  error: { color: palette.danger, fontSize: 15, marginTop: 12 },
  group: { color: palette.ink, fontSize: 19, fontWeight: "700", marginTop: 28, marginBottom: 6 },
  late: { color: palette.danger },
  line: { paddingVertical: 12, borderTopWidth: 1, borderTopColor: palette.line },
  row: { flexDirection: "row", alignItems: "center", gap: 14, minHeight: 44 },
  info: { flex: 1 },
  title: { color: palette.ink, fontSize: 17, fontWeight: "700", letterSpacing: -0.2 },
  small: { color: palette.muted, fontSize: 15, lineHeight: 21, marginTop: 2 },
  acts: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", gap: 10, marginTop: 8 },
  done: {
    flexDirection: "row",
    alignItems: "center",
    gap: 7,
    minHeight: 44,
    paddingHorizontal: 18,
    borderWidth: 1.5,
    borderColor: palette.line,
    borderRadius: 14,
  },
  quiet: { minHeight: 44, justifyContent: "center", paddingHorizontal: 10 },
  quietText: { color: palette.blue, fontSize: 16, fontWeight: "600" },
  dropText: { color: palette.muted, fontSize: 16 },
  foot: { gap: 12, marginTop: 30 },
}));

export default guarded("upcoming", UpcomingScreen);

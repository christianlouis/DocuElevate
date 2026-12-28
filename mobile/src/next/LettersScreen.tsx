/**
 * The letters in one person's compartment, newest first (#1759).
 *
 * The buttons on top limit the list. Each letter shows who else has it, and what still has to be answered about it.
 */

import { Ionicons } from "@expo/vector-icons";
import { useLocalSearchParams, useRouter } from "expo-router";
import React, { useCallback, useState } from "react";
import { ActivityIndicator, FlatList, Pressable, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { TribeNote } from "../components/TribeChoice";
import { useLocale, t } from "../i18n";
import api from "../services/api";
import { userMessage } from "../utils/errors";
import type { LettersData, Show } from "./types";
import { Avatar, guarded, LoadError, Loading, Paper, personColor, useScreenData } from "./ui";

type Row = LettersData["letters"][number];
const SHOWS: Show[] = ["new", "added", "open", "shared", "all"];

function LettersScreen() {
  // `at` changes with every tap on a compartment, so that it opens as chosen there and not as it was left.
  const { person = "", show, at = "" } = useLocalSearchParams<{ person?: string; show?: string; at?: string }>();
  const first = SHOWS.find((one) => one === show) ?? "all";
  return <Compartment key={`${person}:${first}:${at}`} person={person} first={first} />;
}

function Compartment({ person, first }: { person: string; first: Show }) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { lang } = useLocale();
  const [show, setShow] = useState<Show>(first);
  const load = useCallback(async () => ({ ...(await api.getLetters(person, show)), show }), [person, show]);
  const { data, error, reload } = useScreenData(load);
  // Pages after the first belong to the load they were fetched for.
  const [more, setMore] = useState<{ of: LettersData; rows: Row[]; page: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [moreError, setMoreError] = useState<string | null>(null);

  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  const further = more?.of === data ? more : { of: data, rows: [], page: 1 };
  const known = new Set(data.letters.map((letter) => letter.file_id));
  const rows = [...data.letters, ...further.rows.filter((letter) => !known.has(letter.file_id))];

  async function loadMore() {
    if (busy || !data || further.page >= data.pages) return;
    setBusy(true);
    try {
      const next = await api.getLetters(person, show, further.page + 1);
      setMore({ of: data, rows: [...further.rows, ...next.letters], page: further.page + 1 });
      setMoreError(null);
    } catch (err: unknown) {
      setMoreError(userMessage(err, "next.load_failed"));
    } finally {
      setBusy(false);
    }
  }

  function answer({ file_id: id, question }: Row) {
    if (question?.item_id) {
      router.push({ pathname: "/(tabs)/attention", params: { item: String(question.item_id), at: String(id) } });
    } else {
      router.push({ pathname: "/(tabs)/ask", params: { kind: "page" } });
    }
  }

  const { paper, ink } = personColor(data.person.color);
  const { counts } = data;
  // Until the letters of another choice are there, the old ones stay, but pale.
  const waiting = data.show !== show;
  return (
    <FlatList
      style={styles.screen}
      data={rows}
      keyExtractor={(letter) => String(letter.file_id)}
      onEndReached={() => void loadMore()}
      ListHeaderComponent={
        <View>
          <View style={[styles.head, { backgroundColor: paper }]}>
            <Text style={[styles.heading, { color: ink }]} accessibilityRole="header">
              {data.person.name}
            </Text>
          </View>
          <TribeNote about="list" />
          {counts && (
            <View style={styles.shows} accessibilityRole="radiogroup">
              {SHOWS.filter((one) => one === "all" || one === show || counts[one]).map((one) => {
                const chosen = one === show;
                return (
                  <Pressable
                    key={one}
                    style={[styles.show, chosen && styles.chosen]}
                    onPress={() => setShow(one)}
                    accessibilityRole="radio"
                    accessibilityState={{ checked: chosen }}
                  >
                    <Text style={[styles.showText, chosen && styles.chosenText]}>
                      {`${t(`next.show_${one}`)} ${(counts[one] ?? 0).toLocaleString(lang)}`}
                    </Text>
                  </Pressable>
                );
              })}
            </View>
          )}
          {error && <Text style={styles.error}>{error}</Text>}
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>{t(show === "all" ? "next.compartment_nothing" : "next.show_nothing")}</Text>}
      ListFooterComponent={
        busy ? (
          <ActivityIndicator style={styles.foot} color={palette.blue} />
        ) : moreError ? (
          <LoadError message={moreError} onRetry={() => void loadMore()} />
        ) : undefined
      }
      renderItem={({ item }) => {
        const date = item.arrived
          ? new Date(item.arrived).toLocaleDateString(lang, { day: "numeric", month: "long", year: "numeric" })
          : "";
        const small = [item.sender, date].filter(Boolean).join(" · ");
        const others = (item.people ?? []).filter((one) => one.id !== data.person.id);
        const also = others.length ? t("next.also_with", { names: others.map((one) => one.name).join(", ") }) : "";
        return (
          <View style={[styles.line, waiting && styles.pale]}>
            <Pressable
              style={styles.row}
              onPress={() => router.push({ pathname: "/(tabs)/file-detail", params: { id: String(item.file_id) } })}
              accessibilityRole="button"
              accessibilityLabel={[item.title, small, also].filter(Boolean).join(", ")}
            >
              <Paper fileId={item.file_id} width={120} style={styles.thumb} />
              <View style={styles.text}>
                <Text style={styles.title} numberOfLines={2}>
                  {item.title}
                </Text>
                <Text style={styles.small} numberOfLines={2}>
                  {small}
                </Text>
              </View>
              {others.length > 0 && (
                <View style={styles.others}>
                  {others.map((one, index) => (
                    <View key={one.id} style={[styles.other, index > 0 && styles.overlap]}>
                      <Avatar name={one.name} color={one.color} size={28} />
                    </View>
                  ))}
                </View>
              )}
            </Pressable>
            {item.question && (
              <Pressable
                style={styles.question}
                onPress={() => answer(item)}
                accessibilityRole="button"
                accessibilityLabel={`${t(`next.ask_${item.question.kind}`)} ${item.title}`}
              >
                <Ionicons name="help-circle" size={18} color={palette.ink} />
                <Text style={styles.questionText}>{t(`next.ask_${item.question.kind}`)}</Text>
                <Ionicons name="chevron-forward" size={16} color={palette.ink} />
              </Pressable>
            )}
          </View>
        );
      }}
    />
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: "#fff" },
  head: { paddingHorizontal: 20, paddingVertical: 24 },
  heading: { fontSize: 32, fontWeight: "800", letterSpacing: -1 },
  empty: { color: palette.muted, fontSize: 17, padding: 20 },
  foot: { padding: 24 },
  row: {
    flexDirection: "row",
    alignItems: "center",
    gap: 16,
    minHeight: 84,
    paddingHorizontal: 20,
    paddingVertical: 12,
  },
  line: { borderBottomWidth: 1, borderBottomColor: palette.line },
  pale: { opacity: 0.45 },
  shows: { flexDirection: "row", flexWrap: "wrap", gap: 6, paddingHorizontal: 14, paddingTop: 14, paddingBottom: 6 },
  show: { minHeight: 44, justifyContent: "center", paddingHorizontal: 12, borderRadius: 22, backgroundColor: palette.pale },
  chosen: { backgroundColor: palette.blue },
  showText: { color: palette.ink, fontSize: 15, fontWeight: "600" },
  chosenText: { color: "#fff" },
  error: { color: palette.danger, fontSize: 15, paddingHorizontal: 20, paddingTop: 10 },
  others: { flexDirection: "row" },
  other: { borderWidth: 2, borderColor: "#fff", borderRadius: 16 },
  overlap: { marginLeft: -8 },
  question: {
    flexDirection: "row",
    alignItems: "center",
    alignSelf: "flex-start",
    gap: 6,
    minHeight: 44,
    marginLeft: 78,
    marginRight: 20,
    marginTop: -4,
    marginBottom: 12,
    paddingHorizontal: 14,
    borderRadius: 22,
    backgroundColor: palette.yellow,
  },
  questionText: { flexShrink: 1, color: palette.ink, fontSize: 15, fontWeight: "600" },
  thumb: { width: 42 },
  text: { flex: 1 },
  title: { color: palette.ink, fontSize: 17, fontWeight: "600" },
  small: { color: palette.muted, fontSize: 15, marginTop: 2 },
}));

export default guarded("letters", LettersScreen);

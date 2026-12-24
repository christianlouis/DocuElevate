/** The letters in one person's compartment, newest first (#1759). */

import { useLocalSearchParams, useRouter } from "expo-router";
import React, { useCallback, useState } from "react";
import { ActivityIndicator, FlatList, Pressable, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { TribeNote } from "../components/TribeChoice";
import { useLocale, t } from "../i18n";
import api from "../services/api";
import { userMessage } from "../utils/errors";
import type { LettersData } from "./types";
import { guarded, LoadError, Loading, Paper, personColor, useScreenData } from "./ui";

type Row = LettersData["letters"][number];

function LettersScreen() {
  const { person = "" } = useLocalSearchParams<{ person?: string }>();
  return <Compartment key={person} person={person} />;
}

function Compartment({ person }: { person: string }) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { lang } = useLocale();
  const load = useCallback(() => api.getLetters(person), [person]);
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
      const next = await api.getLetters(person, further.page + 1);
      setMore({ of: data, rows: [...further.rows, ...next.letters], page: further.page + 1 });
      setMoreError(null);
    } catch (err: unknown) {
      setMoreError(userMessage(err, "next.load_failed"));
    } finally {
      setBusy(false);
    }
  }

  const { paper, ink } = personColor(data.person.color);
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
        </View>
      }
      ListEmptyComponent={<Text style={styles.empty}>{t("next.compartment_nothing")}</Text>}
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
        return (
          <Pressable
            style={styles.row}
            onPress={() => router.push({ pathname: "/(tabs)/file-detail", params: { id: String(item.file_id) } })}
            accessibilityRole="button"
          >
            <Paper fileId={item.file_id} width={120} style={styles.thumb} />
            <View style={styles.text}>
              <Text style={styles.title} numberOfLines={2}>
                {item.title}
              </Text>
              <Text style={styles.small} numberOfLines={2}>
                {[item.sender, date].filter(Boolean).join(" · ")}
              </Text>
            </View>
          </Pressable>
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
    borderBottomWidth: 1,
    borderBottomColor: palette.line,
  },
  thumb: { width: 42 },
  text: { flex: 1 },
  title: { color: palette.ink, fontSize: 17, fontWeight: "600" },
  small: { color: palette.muted, fontSize: 15, marginTop: 2 },
}));

export default guarded("letters", LettersScreen);

/** Start screen of the new interface: whose post arrived, and what still needs an answer (#1759). */

import { Ionicons } from "@expo/vector-icons";
import { useRouter } from "expo-router";
import * as WebBrowser from "expo-web-browser";
import React, { useCallback, useState } from "react";
import { Pressable, RefreshControl, ScrollView, StyleSheet, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { TribeNote } from "../components/TribeChoice";
import { useAuth } from "../context/AuthContext";
import { useAttention } from "../context/AttentionContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { webUrl } from "../utils/webLinks";
import { answers } from "./answers";
import type { Show, StartCard, StartData, StartLead } from "./types";
import { Button, counted, guarded, LoadError, Loading, Paper, personColor, Seal, useScreenData } from "./ui";

/** Work lists that the app has itself; every other card opens its page on the web. */
const LISTS: Record<string, string> = { review: "review", delivery: "delivery", failed: "failed" };
const TURNS = ["-4deg", "3deg", "-2deg"];

async function loadStart(): Promise<StartData> {
  await answers.flush(); // an answer that is still on its way would be counted as open
  return api.getStart();
}

function heading({ greeting_name: name, letters, open_total, lead }: StartData): string {
  if (lead) return lead.heading;
  const open = lead === null ? 0 : open_total; // a server without `lead` counts everything as a question
  const key = !letters && !open ? "welcome" : open === 0 ? "done" : open === 1 ? "question_one" : "question_many";
  return t(`next.${key}${name ? "_name" : ""}`, { name, count: String(open) });
}

function StartScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { baseUrl } = useAuth();
  const { refresh } = useAttention();
  const { data, error, reload } = useScreenData(loadStart);
  const [pulled, setPulled] = useState(false);
  useLocale();

  const pull = useCallback(async () => {
    setPulled(true);
    await Promise.all([reload(), refresh()]);
    setPulled(false);
  }, [reload, refresh]);

  function openCard(card: StartCard) {
    if (card.key === "assign_person" || card.key === "missing_page") {
      router.push({ pathname: "/(tabs)/ask", params: { kind: card.key === "missing_page" ? "page" : "who" } });
    } else if (LISTS[card.key]) {
      router.push({ pathname: "/(tabs)/attention", params: { list: LISTS[card.key] } });
    } else if (card.path === "/upcoming" && data?.upcoming) {
      router.push("/(tabs)/upcoming");
    } else {
      const url = webUrl(baseUrl, card.path);
      if (url) void WebBrowser.openBrowserAsync(url).catch(() => undefined);
    }
  }

  function openLead({ key, path }: StartLead) {
    const card = data?.cards.find((one) => one.key === key && one.path === path);
    if (card) openCard(card);
    else router.push({ pathname: "/(tabs)/attention", params: { list: "" } });
  }

  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  const alone = data.compartments.length === 1;
  return (
    <ScrollView
      style={styles.screen}
      refreshControl={<RefreshControl refreshing={pulled} onRefresh={pull} tintColor={palette.blue} />}
    >
      <View style={styles.sky}>
        <Text style={styles.heading} accessibilityRole="header">
          {heading(data)}
        </Text>
        <Text style={styles.week}>
          {!data.letters
            ? t("next.empty")
            : [
                data.new_letters ? counted("next.week", data.new_letters) : "",
                data.added ? counted("next.imported", data.added) : "",
              ]
                .filter(Boolean)
                .join("\n") || t("next.week_none")}
        </Text>
        {!data.letters && <Button title={t("next.add_long")} onPress={() => router.navigate("/(tabs)/")} />}
        {data.lead && <Button title={data.lead.action} onPress={() => data.lead && openLead(data.lead)} />}
        <TribeNote about="list" onSky />
        <View style={styles.shelf}>
          {data.compartments.map(({ person, letters, total, new: fresh, added }) => {
            const { paper, ink, inside } = personColor(person.color);
            const show: Show = fresh ? "new" : added ? "added" : "all";
            const news = !total
              ? t("next.compartment_empty")
              : fresh
                ? counted("next.new", fresh)
                : added
                  ? counted("next.added", added)
                  : t("next.new_none");
            return (
              <Pressable
                key={person.id ?? "me"}
                style={[styles.cell, alone && styles.single, { backgroundColor: inside }]}
                onPress={() =>
                  router.push({
                    pathname: "/(tabs)/letters",
                    params: { person: person.id ?? "", show, at: String(Date.now()) },
                  })
                }
                accessibilityRole="button"
                accessibilityLabel={`${t("next.open_compartment", { name: person.name })}, ${news}`}
              >
                <View style={styles.papers} accessible={false} importantForAccessibility="no-hide-descendants">
                  {letters.slice(-3).map((letter, index, shown) => (
                    <Paper
                      key={letter.file_id}
                      fileId={letter.file_id}
                      width={240}
                      style={[
                        styles.slip,
                        {
                          left: `${(alone ? 20 : 4) + index * (alone ? 20 : 21) + (3 - shown.length) * 10}%`,
                          top: 10 + index * 10,
                          width: alone ? "24%" : "50%",
                          transform: [{ rotate: TURNS[index] }],
                        },
                      ]}
                    />
                  ))}
                </View>
                <View style={[styles.lip, { backgroundColor: paper }]}>
                  <Text style={[styles.name, { color: ink }]} numberOfLines={2}>
                    {person.name}
                  </Text>
                  <Text style={[styles.news, { color: ink }]}>{news}</Text>
                </View>
              </Pressable>
            );
          })}
        </View>
      </View>
      <View style={styles.cards}>
        {error && <Text style={styles.error}>{error}</Text>}
        {data.cards.map((card) => {
          const more = card.more ? counted("next.more", card.more) : "";
          const text = card.count
            ? t(`next.ask_${card.key}_text`, { count: String(card.count), year: card.title })
            : [card.title, more].filter(Boolean).join(" · ");
          return (
            <Pressable
              key={card.key + card.path}
              style={styles.card}
              onPress={() => openCard(card)}
              accessibilityRole="button"
              accessibilityLabel={`${t(`next.ask_${card.key}`)} ${text}`}
            >
              {card.file_id ? (
                <View>
                  <Paper fileId={card.file_id} width={120} style={styles.cardPaper} />
                  <Seal />
                </View>
              ) : (
                <View style={styles.symbol}>
                  <Ionicons
                    name={card.key === "paused" ? "folder-outline" : card.key === "setup" ? "person-outline" : "document-outline"}
                    size={24}
                    color={palette.blue}
                  />
                </View>
              )}
              <View style={styles.cardText}>
                <Text style={styles.cardTitle}>{t(`next.ask_${card.key}`)}</Text>
                {text !== "" && (
                  <Text style={styles.cardMore} numberOfLines={2}>
                    {text}
                  </Text>
                )}
                {!!card.action && <Text style={styles.cardAction}>{card.action}</Text>}
              </View>
              <Ionicons name="chevron-forward" size={20} color={palette.muted} />
            </Pressable>
          );
        })}
        {data.upcoming && (
          <View>
            {(["upcoming", "contracts"] as const).map((name) => (
              <Pressable
                key={name}
                style={styles.link}
                onPress={() => router.push(`/(tabs)/${name}`)}
                accessibilityRole="button"
              >
                <Ionicons name={name === "upcoming" ? "calendar-outline" : "reader-outline"} size={22} color={palette.blue} />
                <Text style={styles.linkText}>{t(`next.${name}`)}</Text>
                <Ionicons name="chevron-forward" size={20} color={palette.muted} />
              </Pressable>
            ))}
          </View>
        )}
      </View>
    </ScrollView>
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: "#fff" },
  sky: { backgroundColor: palette.sky, paddingTop: 30, paddingBottom: 20, paddingHorizontal: 12, alignItems: "center" },
  heading: { color: palette.ink, fontSize: 31, lineHeight: 37, fontWeight: "700", letterSpacing: -1, textAlign: "center" },
  week: { color: palette.skyText, fontSize: 17, marginTop: 8, marginBottom: 4, textAlign: "center" },
  shelf: {
    alignSelf: "stretch",
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 8,
    marginTop: 20,
    padding: 8,
    borderRadius: 26,
    backgroundColor: "#fff",
    shadowColor: "#0c4873",
    shadowOpacity: 0.18,
    shadowRadius: 18,
    shadowOffset: { width: 0, height: 10 },
  },
  cell: { flexGrow: 1, flexBasis: "45%", minHeight: 176, borderRadius: 19, overflow: "hidden", justifyContent: "flex-end" },
  single: { flexBasis: "100%" },
  papers: { ...StyleSheet.absoluteFill },
  slip: { position: "absolute" },
  lip: { minHeight: 60, paddingHorizontal: 12, paddingVertical: 8 },
  name: { fontSize: 18, fontWeight: "700", letterSpacing: -0.3 },
  news: { fontSize: 14, marginTop: 1 },
  cards: { gap: 12, padding: 14, paddingBottom: 28 },
  error: { color: palette.danger, fontSize: 15 },
  card: {
    flexDirection: "row",
    alignItems: "center",
    gap: 20,
    minHeight: 92,
    paddingVertical: 14,
    paddingLeft: 18,
    paddingRight: 12,
    borderWidth: 1.5,
    borderColor: palette.line,
    borderRadius: 20,
  },
  link: { flexDirection: "row", alignItems: "center", gap: 14, minHeight: 54, paddingHorizontal: 12 },
  linkText: { flex: 1, color: palette.ink, fontSize: 17, fontWeight: "600" },
  cardPaper: { width: 44, transform: [{ rotate: "-4deg" }] },
  symbol: { width: 48, height: 48, borderRadius: 16, backgroundColor: palette.pale, alignItems: "center", justifyContent: "center" },
  cardText: { flex: 1 },
  cardAction: { color: palette.blue, fontSize: 15, fontWeight: "700", marginTop: 6 },
  cardTitle: { color: palette.ink, fontSize: 17, fontWeight: "700", letterSpacing: -0.2 },
  cardMore: { color: palette.muted, fontSize: 15, marginTop: 3 },
}));

export default guarded("start", StartScreen);

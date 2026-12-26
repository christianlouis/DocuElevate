/** The compartments of a Tribe: who belongs to it and where their post goes (#1759). */

import { Ionicons } from "@expo/vector-icons";
import { useRouter } from "expo-router";
import * as WebBrowser from "expo-web-browser";
import React, { useCallback, useState } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { useAuth } from "../context/AuthContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { webUrl } from "../utils/webLinks";
import { Button, guarded, LoadError, Loading, personColor, useScreenData } from "./ui";

function TribeScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { baseUrl } = useAuth();
  const [chosen, setChosen] = useState<string | undefined>();
  const load = useCallback(() => api.getTribe(chosen), [chosen]);
  const { data, error, reload } = useScreenData(load);
  useLocale();

  // Inviting people and changing storages needs pages that only the web has.
  function openWeb() {
    const url = webUrl(baseUrl, "/account/tribes");
    if (url) void WebBrowser.openBrowserAsync(url).then(() => reload(), () => undefined);
  }

  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  if (!data.id) {
    return (
      <View style={styles.alone}>
        <Text style={styles.heading} accessibilityRole="header">
          {t("next.tribe_alone")}
        </Text>
        <Text style={styles.text}>{t("next.tribe_alone_text")}</Text>
      </View>
    );
  }
  return (
    <ScrollView style={styles.screen} contentContainerStyle={styles.content}>
      {error && <Text style={styles.error}>{error}</Text>}
      {data.tribes.length > 0 ? (
        <View style={styles.tabs}>
          {data.tribes.map((tribe) => {
            const selected = tribe.id === data.id;
            return (
              <Pressable
                key={tribe.id}
                style={[styles.tab, selected && styles.tabChosen]}
                onPress={() => setChosen(tribe.id)}
                accessibilityRole="button"
                accessibilityState={{ selected }}
              >
                <Text style={[styles.tabText, selected && styles.tabTextChosen]}>{tribe.name}</Text>
              </Pressable>
            );
          })}
        </View>
      ) : (
        <Text style={styles.heading} accessibilityRole="header">
          {data.name}
        </Text>
      )}
      <View style={styles.shelf}>
        {data.compartments.map(({ person, is_admin: admin, shows_storage: visible, storages }) => {
          const { paper, ink, inside } = personColor(person.color);
          const place = storages.length ? storages.join(", ") : t("next.tribe_only_here");
          const name = person.is_self ? t("next.tribe_you", { name: person.name }) : person.name;
          const label = [
            t("next.open_compartment", { name }),
            visible && `${t("next.tribe_goes_to")} ${place}`,
            admin && t("profile.admin"),
          ];
          return (
            <Pressable
              key={person.id}
              style={[styles.cell, { backgroundColor: inside }]}
              onPress={() =>
                router.push({ pathname: "/(tabs)/letters", params: { person: person.id ?? "", at: String(Date.now()) } })
              }
              accessibilityRole="button"
              accessibilityLabel={label.filter(Boolean).join(", ")}
            >
              {visible && (
                <View style={styles.hanger}>
                  <View style={styles.string} />
                  <View style={styles.tag}>
                    <View style={[styles.hole, { backgroundColor: inside }]} />
                    <Text style={styles.place} numberOfLines={2}>
                      {place}
                    </Text>
                  </View>
                </View>
              )}
              <View style={[styles.lip, { backgroundColor: paper }]}>
                <Text style={[styles.name, { color: ink }]}>{name}</Text>
                {admin && <Text style={[styles.role, { color: ink }]}>{t("profile.admin")}</Text>}
              </View>
            </Pressable>
          );
        })}
        {data.is_admin && (
          <Pressable style={styles.free} onPress={openWeb} accessibilityRole="link">
            <Ionicons name="add" size={26} color={palette.blue} />
            <Text style={styles.freeText}>{t("next.tribe_invite")}</Text>
          </Pressable>
        )}
      </View>
      <Button title={t("next.tribe_manage")} quiet onPress={openWeb} />
    </ScrollView>
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: palette.sky },
  content: { gap: 18, padding: 14, paddingBottom: 32 },
  alone: { flex: 1, justifyContent: "center", gap: 10, padding: 28, backgroundColor: palette.sky },
  heading: { color: palette.ink, fontSize: 30, fontWeight: "700", letterSpacing: -0.9, paddingHorizontal: 6, paddingTop: 8 },
  text: { color: palette.skyText, fontSize: 17, lineHeight: 24, paddingHorizontal: 6 },
  error: { color: palette.danger, fontSize: 15 },
  tabs: { flexDirection: "row", flexWrap: "wrap", gap: 8 },
  tab: { minHeight: 44, justifyContent: "center", paddingHorizontal: 18, borderRadius: 22, backgroundColor: "#fff" },
  tabChosen: { backgroundColor: palette.blue },
  tabText: { color: palette.ink, fontSize: 16, fontWeight: "600" },
  tabTextChosen: { color: "#fff" },
  shelf: { flexDirection: "row", flexWrap: "wrap", gap: 8, padding: 8, borderRadius: 26, backgroundColor: "#fff" },
  cell: { flexGrow: 1, flexBasis: "45%", minHeight: 168, borderRadius: 19, overflow: "hidden", justifyContent: "space-between" },
  hanger: { alignItems: "center", paddingHorizontal: 14, paddingBottom: 12 },
  string: { width: 3, height: 18, backgroundColor: "#fff" },
  tag: { alignSelf: "stretch", alignItems: "center", gap: 6, paddingHorizontal: 10, paddingVertical: 8, borderRadius: 11, backgroundColor: "#fff" },
  hole: { width: 11, height: 11, borderRadius: 6 },
  place: { color: palette.ink, fontSize: 15, fontWeight: "600", textAlign: "center" },
  lip: { marginTop: "auto", minHeight: 44, justifyContent: "center", paddingHorizontal: 12, paddingVertical: 8 },
  name: { fontSize: 17, fontWeight: "700", letterSpacing: -0.3 },
  role: { fontSize: 14 },
  free: {
    flexBasis: "100%",
    minHeight: 60,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 10,
    borderWidth: 2,
    borderColor: palette.blue,
    borderRadius: 19,
    backgroundColor: palette.pale,
  },
  freeText: { color: palette.blue, fontSize: 17, fontWeight: "700" },
}));

export default guarded("tribe", TribeScreen);

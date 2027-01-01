/**
 * VersionPair – two documents with the same content next to each other.
 *
 * Belongs to the question whether a new document is in the archive already.
 * Both are turned to the same page together.  A tap shows a page large, where
 * the other version is one tap away in the same place.
 */

import { Ionicons } from "@expo/vector-icons";
import React, { useEffect, useState } from "react";
import { Image, Modal, Pressable, ScrollView, StyleSheet, Text, useWindowDimensions, View } from "react-native";
import { useSafeAreaInsets } from "react-native-safe-area-context";
import { themed, useColors } from "../context/BrandContext";
import { t } from "../i18n";
import api from "../services/api";
import { lastPage, type Version } from "../utils/conversation";

/** Width of the pictures in pixels: beside each other, and large enough to read small print. */
const SMALL = 480;
const LARGE = 1600;

const nameOf = (version: Version) => t(version.key === "new" ? "attention.version_new" : "attention.version_old");

export default function VersionPair({ versions }: { versions: [Version, Version] }) {
  const styles = useStyles();
  const [page, setPage] = useState(1);
  const [large, setLarge] = useState<Version | null>(null);
  const pages = lastPage(versions);

  return (
    <View style={styles.pair}>
      <View style={styles.sides}>
        {versions.map((version) => (
          <View key={version.key} style={styles.side}>
            <View style={styles.top}>
              <Text style={styles.name}>{nameOf(version)}</Text>
              {version.better ? <Text style={styles.best}>{t("attention.version_better")}</Text> : null}
            </View>
            <Pressable
              style={({ pressed }) => [styles.sheet, version.better && styles.sheetBest, pressed && styles.pressed]}
              onPress={() => setLarge(version)}
              accessibilityRole="imagebutton"
              accessibilityLabel={t("attention.version_large", { version: nameOf(version), page: String(page) })}
            >
              <PagePicture version={version} page={page} width={SMALL} />
            </Pressable>
            {version.title ? (
              <Text style={styles.title} numberOfLines={2}>
                {version.title}
              </Text>
            ) : null}
            {version.score !== null ? (
              <Text style={styles.score}>{t("attention.version_quality", { score: String(version.score) })}</Text>
            ) : null}
            {version.about ? <Text style={styles.note}>{version.about}</Text> : null}
            {version.arrived ? (
              <Text style={styles.note}>{t("attention.version_added", { date: version.arrived })}</Text>
            ) : null}
          </View>
        ))}
      </View>
      <PageTurner page={page} pages={pages} onTurn={setPage} />
      {large ? (
        <LargePage
          versions={versions}
          shown={large}
          page={page}
          onShow={setLarge}
          onTurn={setPage}
          onClose={() => setLarge(null)}
        />
      ) : null}
    </View>
  );
}

/** The picture of one page, or a line that says this version does not have it. */
function PagePicture({ version, page, width }: { version: Version; page: number; width: number }) {
  const styles = useStyles();
  const wanted = `${version.fileId}/${page}/${width}`;
  const [source, setSource] = useState<{ uri: string; headers: Record<string, string> } | null>(null);
  const [missing, setMissing] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    void api.getPagePicture(version.fileId, page, width).then((picture) => {
      if (current) setSource(picture);
    });
    return () => {
      current = false;
    };
  }, [version.fileId, page, width]);

  if (missing === wanted || (version.pages !== null && page > version.pages)) {
    return <Text style={styles.none}>{t("attention.version_no_page")}</Text>;
  }
  return source ? (
    <Image
      source={source}
      style={StyleSheet.absoluteFill}
      resizeMode="contain"
      accessible={false}
      onError={() => setMissing(wanted)}
    />
  ) : null;
}

function PageTurner({ page, pages, onTurn }: { page: number; pages: number; onTurn: (page: number) => void }) {
  const styles = useStyles();
  const { next: palette } = useColors();
  if (pages < 2) return null;
  const arrow = (step: -1 | 1) => {
    const off = page + step < 1 || page + step > pages;
    return (
      <Pressable
        style={[styles.arrow, off && styles.off]}
        disabled={off}
        onPress={() => onTurn(page + step)}
        accessibilityRole="button"
        accessibilityState={{ disabled: off }}
        accessibilityLabel={t(step < 0 ? "attention.version_back" : "attention.version_next")}
      >
        <Ionicons name={step < 0 ? "chevron-back" : "chevron-forward"} size={22} color={palette.blue} />
      </Pressable>
    );
  };
  return (
    <View style={styles.turner}>
      {arrow(-1)}
      <Text style={styles.page} accessibilityLiveRegion="polite">
        {t("attention.version_page", { page: String(page), pages: String(pages) })}
      </Text>
      {arrow(1)}
    </View>
  );
}

function LargePage({
  versions,
  shown,
  page,
  onShow,
  onTurn,
  onClose,
}: {
  versions: [Version, Version];
  shown: Version;
  page: number;
  onShow: (version: Version) => void;
  onTurn: (page: number) => void;
  onClose: () => void;
}) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const insets = useSafeAreaInsets();
  const { width } = useWindowDimensions();
  return (
    <Modal visible animationType="fade" onRequestClose={onClose} supportedOrientations={["portrait", "landscape"]}>
      <View style={[styles.large, { paddingTop: insets.top + 8, paddingBottom: Math.max(insets.bottom, 12) }]}>
        <View style={styles.bar}>
          <View style={styles.tabs} accessibilityRole="tablist">
            {versions.map((version) => {
              const chosen = version.key === shown.key;
              return (
                <Pressable
                  key={version.key}
                  style={[styles.tab, chosen && styles.tabChosen]}
                  onPress={() => onShow(version)}
                  accessibilityRole="tab"
                  accessibilityState={{ selected: chosen }}
                >
                  <Text style={[styles.tabText, chosen && styles.tabTextChosen]}>{nameOf(version)}</Text>
                </Pressable>
              );
            })}
          </View>
          <Pressable
            style={styles.arrow}
            onPress={onClose}
            accessibilityRole="button"
            accessibilityLabel={t("attention.version_close")}
          >
            <Ionicons name="close" size={26} color={palette.ink} />
          </Pressable>
        </View>
        {/* Zoomed with two fingers. It stays where it is when the version changes, so that a detail can be compared. */}
        <ScrollView
          style={styles.zoom}
          contentContainerStyle={styles.zoomContent}
          maximumZoomScale={5}
          minimumZoomScale={1}
          centerContent
          showsHorizontalScrollIndicator={false}
        >
          <View style={{ width, height: width * Math.SQRT2 }}>
            {versions.map((version) => (
              <View
                key={version.key}
                style={[StyleSheet.absoluteFill, styles.layer, version.key !== shown.key && styles.behind]}
                accessibilityElementsHidden={version.key !== shown.key}
              >
                <PagePicture version={version} page={page} width={LARGE} />
              </View>
            ))}
          </View>
        </ScrollView>
        <PageTurner page={page} pages={lastPage(versions)} onTurn={onTurn} />
      </View>
    </Modal>
  );
}

const useStyles = themed(({ next: palette }) => ({
  pair: { marginBottom: 18 },
  sides: { flexDirection: "row", gap: 12 },
  side: { flex: 1, minWidth: 0 },
  top: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", columnGap: 6, rowGap: 4, marginBottom: 6, minHeight: 24 },
  name: { fontSize: 15, fontWeight: "700", color: palette.ink },
  best: {
    overflow: "hidden",
    borderRadius: 10,
    paddingHorizontal: 8,
    paddingVertical: 2,
    backgroundColor: palette.yellow,
    color: palette.ink,
    fontSize: 12,
    fontWeight: "600",
  },
  sheet: {
    aspectRatio: 1 / Math.SQRT2,
    borderRadius: 6,
    borderWidth: 1.5,
    borderColor: palette.line,
    backgroundColor: "#fff",
    overflow: "hidden",
    alignItems: "center",
    justifyContent: "center",
  },
  sheetBest: { borderColor: palette.blue },
  pressed: { opacity: 0.6 },
  none: { padding: 12, fontSize: 14, lineHeight: 19, color: palette.muted, textAlign: "center" },
  title: { marginTop: 8, fontSize: 14, lineHeight: 19, color: palette.ink },
  score: { marginTop: 4, fontSize: 14, lineHeight: 19, fontWeight: "600", color: palette.ink },
  note: { marginTop: 2, fontSize: 13, lineHeight: 18, color: palette.muted },
  turner: { flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 8, marginTop: 10 },
  arrow: {
    width: 44,
    height: 44,
    borderRadius: 22,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: palette.pale,
  },
  off: { opacity: 0.35 },
  page: { minWidth: 120, textAlign: "center", fontSize: 15, color: palette.ink, fontVariant: ["tabular-nums"] },
  large: { flex: 1, backgroundColor: "#fff" },
  bar: { flexDirection: "row", alignItems: "center", gap: 12, paddingHorizontal: 14, paddingBottom: 10 },
  tabs: { flex: 1, flexDirection: "row", borderRadius: 14, padding: 3, backgroundColor: palette.pale },
  tab: { flex: 1, minHeight: 40, alignItems: "center", justifyContent: "center", borderRadius: 11 },
  tabChosen: { backgroundColor: "#fff" },
  tabText: { fontSize: 15, color: palette.muted, fontWeight: "600" },
  tabTextChosen: { color: palette.ink },
  zoom: { flex: 1, backgroundColor: palette.pale },
  zoomContent: { flexGrow: 1, justifyContent: "center" },
  layer: { alignItems: "center", justifyContent: "center", backgroundColor: "#fff" },
  behind: { opacity: 0 },
}));

/**
 * Choose which subfolders of a phone folder are uploaded: a general answer for
 * all of them, and a tree to tick or untick single ones. Subfolders are read
 * from the phone one level at a time, when their parent is opened.
 */

import { Ionicons } from "@expo/vector-icons";
import type { Subfolder } from "@docuelevate/folder-source";
import React, { useEffect, useState } from "react";
import { Pressable, ScrollView, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { t } from "../i18n";
import { ALL_SUBFOLDERS, isIncluded, isMixed, setIncluded, type FolderRules } from "../services/subfolders";

/** Subfolders of one folder shown at once; thousands of rows would freeze the screen. */
const ROWS_STEP = 100;

type Level = Subfolder[] | "loading" | "failed";

interface Props {
  /** The choice so far; everything for a new folder. */
  initial?: FolderRules;
  /** Reads the folders directly in a path; "" is the picked folder. */
  list: (path: string) => Promise<Subfolder[]>;
  note?: string;
  saveLabel: string;
  onSave: (rules: FolderRules) => void;
  onCancel: () => void;
}

export function SubfolderPicker({ initial = ALL_SUBFOLDERS, list, note, saveLabel, onSave, onCancel }: Props) {
  const styles = useStyles();
  const { accent } = useColors();
  const [rules, setRules] = useState(initial);
  const [levels, setLevels] = useState<Record<string, Level>>({ "": "loading" });
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [limits, setLimits] = useState<Record<string, number>>({});

  const read = (path: string) =>
    list(path)
      .catch((): Level => "failed")
      .then((level) => setLevels((current) => ({ ...current, [path]: level })));

  const load = (path: string) => {
    setLevels((current) => ({ ...current, [path]: "loading" }));
    void read(path);
  };

  useEffect(() => {
    void read("");
    // Once: the parent passes a new `list` with every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const toggleOpen = (path: string) => {
    if (!open.has(path) && !Array.isArray(levels[path])) load(path);
    setOpen((current) => {
      const next = new Set(current);
      if (!next.delete(path)) next.add(path);
      return next;
    });
  };

  const answer = (subfolders: boolean, label: string, hint: string) => {
    const selected = rules.subfolders === subfolders;
    return (
      <Pressable
        style={styles.row}
        onPress={() => setRules({ subfolders, overrides: {} })}
        accessibilityRole="radio"
        accessibilityState={{ checked: selected }}
      >
        <Ionicons name={selected ? "radio-button-on" : "radio-button-off"} size={20} color={accent} />
        <View style={styles.answer}>
          <Text style={styles.label}>{label}</Text>
          {selected ? <Text style={styles.hint}>{hint}</Text> : null}
        </View>
      </Pressable>
    );
  };

  const rows = (path: string, depth: number): React.ReactNode => {
    const level = levels[path] ?? "loading";
    const indent = { paddingLeft: depth * 22 };
    if (level === "failed") {
      return (
        <Pressable key={`${path}/failed`} style={[styles.row, indent]} onPress={() => load(path)} accessibilityRole="button">
          <Text style={styles.link}>{t("folder.sub_failed")}</Text>
        </Pressable>
      );
    }
    if (level === "loading" || level.length === 0) {
      return (
        <Text key={`${path}/note`} style={[styles.hint, styles.row, indent]}>
          {t(level === "loading" ? "folder.sub_loading" : "folder.sub_empty")}
        </Text>
      );
    }
    const limit = limits[path] ?? ROWS_STEP;
    return (
      <React.Fragment key={path}>
        {level.slice(0, limit).map((folder) => (
          <React.Fragment key={folder.path}>
            {folderRow(folder, indent)}
            {open.has(folder.path) ? rows(folder.path, depth + 1) : null}
          </React.Fragment>
        ))}
        {level.length > limit ? (
          <Pressable
            style={[styles.row, indent]}
            onPress={() => setLimits((current) => ({ ...current, [path]: limit + ROWS_STEP }))}
            accessibilityRole="button"
          >
            <Text style={styles.link}>{t("folder.show_more", { count: String(level.length - limit) })}</Text>
          </Pressable>
        ) : null}
      </React.Fragment>
    );
  };

  const folderRow = ({ path, name, separate }: Subfolder, indent: { paddingLeft: number }) => {
    if (separate) {
      // Has its own section on the card, with its own choice.
      return (
        <View style={[styles.row, indent]}>
          <Ionicons name="folder-outline" size={20} color="#9ca3af" />
          <Text style={[styles.label, styles.name]} numberOfLines={1}>
            {name}
          </Text>
          <Text style={styles.hint}>{t("folder.sub_separate")}</Text>
        </View>
      );
    }
    const included = isIncluded(rules, path);
    const mixed = isMixed(rules, path);
    const expanded = open.has(path);
    return (
      <View style={[styles.row, indent]}>
        <Pressable
          style={styles.check}
          onPress={() => setRules((current) => setIncluded(current, path, !included))}
          accessibilityRole="checkbox"
          accessibilityLabel={name}
          accessibilityState={{ checked: mixed ? "mixed" : included }}
        >
          <Ionicons name={included ? "checkbox" : "square-outline"} size={20} color={accent} />
          <Text style={[styles.label, styles.name]} numberOfLines={1}>
            {name}
          </Text>
          {mixed ? <Text style={styles.hint}>{t("folder.sub_mixed")}</Text> : null}
        </Pressable>
        <Pressable
          onPress={() => toggleOpen(path)}
          hitSlop={8}
          accessibilityRole="button"
          accessibilityLabel={t(expanded ? "folder.sub_collapse" : "folder.sub_expand", { name })}
          accessibilityState={{ expanded }}
        >
          <Ionicons name={expanded ? "chevron-down" : "chevron-forward"} size={20} color="#6b7280" />
        </Pressable>
      </View>
    );
  };

  return (
    <View style={styles.box}>
      <Text style={styles.title}>{t("folder.sub_title")}</Text>
      {answer(false, t("folder.sub_only_here"), t("folder.sub_only_here_hint"))}
      {answer(true, t("folder.sub_with"), t("folder.sub_with_hint"))}
      <ScrollView style={styles.tree} nestedScrollEnabled>
        {rows("", 0)}
      </ScrollView>
      {note ? <Text style={styles.hint}>{note}</Text> : null}
      <Pressable style={styles.button} onPress={() => onSave(rules)} accessibilityRole="button">
        <Text style={styles.buttonLabel}>{saveLabel}</Text>
      </Pressable>
      <Pressable style={styles.cancel} onPress={onCancel} accessibilityRole="button">
        <Text style={styles.link}>{t("common.cancel")}</Text>
      </Pressable>
    </View>
  );
}

const useStyles = themed(({ accent }) => ({
  box: { gap: 6 },
  title: { fontSize: 14, color: "#111827" },
  row: { flexDirection: "row", alignItems: "center", gap: 8, paddingVertical: 7 },
  answer: { flex: 1, gap: 2 },
  check: { flex: 1, flexDirection: "row", alignItems: "center", gap: 8 },
  label: { fontSize: 14, color: "#111827" },
  name: { flex: 1 },
  hint: { fontSize: 13, color: "#4b5563" },
  tree: { maxHeight: 320, borderTopWidth: 1, borderTopColor: "#e5e7eb" },
  button: { backgroundColor: accent, borderRadius: 10, paddingVertical: 12, alignItems: "center" },
  buttonLabel: { color: "#fff", fontWeight: "600" },
  cancel: { alignItems: "center", paddingVertical: 6 },
  link: { fontSize: 13, color: accent, fontWeight: "600" },
}));

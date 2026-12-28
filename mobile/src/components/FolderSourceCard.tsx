/**
 * Upload screen card for the phone-folder source (#1520): pick one or more
 * folders, confirm the first scan of each (deselect what stays on the phone), then new files
 * are uploaded automatically whenever the app opens.
 */

import { Ionicons } from "@expo/vector-icons";
import React, { useState } from "react";
import { ActivityIndicator, Alert, Pressable, ScrollView, Text, View } from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { useTribes } from "../context/TribeContext";
import { useFolderSource, type FolderView } from "../context/FolderSourceContext";
import {
  displayName,
  totalBytes,
  type FolderEntry,
  type FolderRef,
  type RejectedFile,
  type SyncProgress,
} from "../services/folderSource";
import { ALL_SUBFOLDERS, exceptions, type FolderRules } from "../services/subfolders";
import { t } from "../i18n";
import { SubfolderPicker } from "./SubfolderPicker";

/** Rows shown at once in the first-scan list; thousands of rows would freeze the screen. */
const ROWS_STEP = 100;

function megabytes(bytes: number): string {
  return (bytes / (1024 * 1024)).toFixed(1);
}

function progressLabel(progress: SyncProgress): string {
  if (progress.phase === "uploading") return t("folder.uploading", { name: progress.name });
  return t(progress.cloud ? "folder.checking_cloud" : "folder.checking", { name: progress.name });
}

/** What the running scan is doing: a line while reading the folder, then a bar with counts and the current file. */
function FolderProgress({ folder: { progress, waiting, scanned } }: { folder: FolderView }) {
  const styles = useStyles();
  if (!progress) {
    if (waiting) return <Text style={styles.hint}>{t("folder.waiting")}</Text>;
    return (
      <Text style={styles.hint}>
        {scanned
          ? t("folder.reading_count", { visited: String(scanned.visited), found: String(scanned.found) })
          : t("folder.reading")}
      </Text>
    );
  }
  const { done, total } = progress;
  return (
    <View style={styles.progress}>
      <Text style={styles.progressCount}>{t("folder.progress", { done: String(done), total: String(total) })}</Text>
      <View
        style={styles.track}
        accessibilityRole="progressbar"
        accessibilityLabel={t("folder.title")}
        accessibilityValue={{ min: 0, max: total, now: done }}
      >
        <View style={[styles.fill, { width: `${total > 0 ? (done / total) * 100 : 0}%` }]} />
      </View>
      <Text style={styles.progressFile}>
        {t("folder.progress_detail", {
          uploaded: String(progress.uploaded),
          duplicates: String(progress.duplicates),
        })}
      </Text>
      <Text style={styles.progressFile} numberOfLines={1} ellipsizeMode="middle">
        {progressLabel(progress)}
      </Text>
      <Text style={styles.progressFile}>{t("folder.keep_open")}</Text>
    </View>
  );
}

/** Rejected files named on the card; the rest is only counted. */
const REJECTED_ROWS = 10;

/** Files the server refuses, each with the reason. */
function RejectedFiles({ files }: { files: RejectedFile[] }) {
  const styles = useStyles();
  if (files.length === 0) return null;
  return (
    <View>
      <Text style={styles.rejected}>{t("folder.rejected", { count: String(files.length) })}</Text>
      {files.slice(0, REJECTED_ROWS).map((file) => (
        <Text key={file.path} style={styles.progressFile}>
          {`${file.path}: ${t(`folder.rejected_${file.reason}`)}`}
        </Text>
      ))}
      {files.length > REJECTED_ROWS ? (
        <Text style={styles.progressFile}>
          {t("folder.rejected_more", { count: String(files.length - REJECTED_ROWS) })}
        </Text>
      ) : null}
    </View>
  );
}

/** One line about which subfolders are uploaded, naming the exceptions. */
function rulesLabel(rules: FolderRules = ALL_SUBFOLDERS): string {
  const names = exceptions(rules).join(", ");
  if (rules.subfolders) return names ? t("folder.sub_all_except", { names }) : t("folder.sub_all");
  return names ? t("folder.sub_only", { names }) : t("folder.sub_none");
}

/** One picked folder: progress, first-scan selection, last result and its actions. */
function FolderSection({ folder }: { folder: FolderView }) {
  const styles = useStyles();
  const { accent } = useColors();
  const source = useFolderSource();
  // Everything found is selected until the user unticks it.
  const [deselected, setDeselected] = useState<Set<string>>(new Set());

  const [visibleRows, setVisibleRows] = useState(ROWS_STEP);
  const [choosing, setChoosing] = useState(false);

  const toggle = (entry: FolderEntry) => {
    setDeselected((current) => {
      const next = new Set(current);
      if (next.has(entry.path)) next.delete(entry.path);
      else next.add(entry.path);
      return next;
    });
  };

  const remove = () => {
    Alert.alert(t("folder.forget_title"), t("folder.forget_msg"), [
      { text: t("common.cancel"), style: "cancel" },
      { text: t("folder.forget"), style: "destructive", onPress: () => void source.remove(folder.id) },
    ]);
  };

  const isSelected = (entry: FolderEntry) => !deselected.has(entry.path);
  const chosen = (folder.pending ?? []).filter(isSelected);
  const toggleAll = () =>
    setDeselected(chosen.length > 0 ? new Set((folder.pending ?? []).map((entry) => entry.path)) : new Set());

  return (
    <View style={styles.section}>
      <View style={styles.header}>
        <Text style={styles.folderName} numberOfLines={1}>
          {displayName(folder.name)}
        </Text>
        {folder.busy ? <ActivityIndicator size="small" color={accent} /> : null}
      </View>
      {choosing ? (
        <SubfolderPicker
          initial={folder.rules}
          list={(path) => source.subfolders(folder.id, path)}
          note={t("folder.sub_change_note")}
          saveLabel={t("folder.sub_save")}
          onSave={(rules) => {
            setChoosing(false);
            void source.setRules(folder.id, rules);
          }}
          onCancel={() => setChoosing(false)}
        />
      ) : (
        <Text style={styles.hint} numberOfLines={3}>
          {rulesLabel(folder.rules)}
        </Text>
      )}
      {folder.busy ? <FolderProgress folder={folder} /> : null}
      {folder.pending ? (
        folder.pending.length === 0 ? (
          <Text style={styles.hint}>{t("folder.nothing_found")}</Text>
        ) : (
          <>
            <Text style={styles.hint}>
              {t("folder.found", {
                count: String(folder.pending.length),
                size: megabytes(totalBytes(folder.pending)),
              })}
            </Text>
            <ScrollView style={styles.list} nestedScrollEnabled>
              {folder.pending.slice(0, visibleRows).map((entry) => (
                <Pressable
                  key={entry.path}
                  style={styles.row}
                  onPress={() => toggle(entry)}
                  accessibilityRole="checkbox"
                  accessibilityState={{ checked: isSelected(entry) }}
                >
                  <Ionicons
                    name={isSelected(entry) ? "checkbox" : "square-outline"}
                    size={20}
                    color={accent}
                  />
                  <Text style={styles.rowLabel} numberOfLines={1}>
                    {entry.path}
                  </Text>
                </Pressable>
              ))}
              {folder.pending.length > visibleRows ? (
                <Pressable
                  style={styles.row}
                  onPress={() => setVisibleRows((rows) => rows + ROWS_STEP)}
                  accessibilityRole="button"
                >
                  <Text style={styles.link}>
                    {t("folder.show_more", { count: String(folder.pending.length - visibleRows) })}
                  </Text>
                </Pressable>
              ) : null}
            </ScrollView>
            <Pressable onPress={toggleAll} accessibilityRole="button">
              <Text style={styles.link}>{t(chosen.length > 0 ? "folder.select_none" : "folder.select_all")}</Text>
            </Pressable>
          </>
        )
      ) : null}
      {folder.pending ? (
        <Pressable
          style={[styles.button, folder.busy && styles.buttonDisabled]}
          disabled={folder.busy}
          onPress={() => void source.confirm(folder.id, chosen)}
          accessibilityRole="button"
        >
          <Text style={styles.buttonLabel}>{t("folder.confirm", { count: String(chosen.length) })}</Text>
        </Pressable>
      ) : null}
      {folder.lastResult && !folder.busy ? (
        <Text style={styles.result}>
          {t("folder.result", {
            uploaded: String(folder.lastResult.uploaded),
            duplicates: String(folder.lastResult.duplicates),
            failed: String(folder.lastResult.failed),
          })}
        </Text>
      ) : null}
      {folder.busy ? null : <RejectedFiles files={folder.rejected} />}
      <View style={styles.links}>
        {choosing ? null : (
          <Pressable onPress={() => setChoosing(true)} accessibilityRole="button">
            <Text style={styles.link}>{t("folder.sub_change")}</Text>
          </Pressable>
        )}
        <Pressable onPress={() => void source.scanNow(folder.id)} disabled={folder.busy} accessibilityRole="button">
          <Text style={[styles.link, folder.busy && styles.buttonDisabled]}>{t("folder.scan_now")}</Text>
        </Pressable>
        <Pressable onPress={remove} accessibilityRole="button">
          <Text style={styles.link}>{t("folder.forget")}</Text>
        </Pressable>
      </View>
      {folder.error ? <Text style={styles.error}>{folder.error}</Text> : null}
    </View>
  );
}

/** A folder that was just picked: which subfolders belong to it, before anything is read. */
function DraftSection({ draft }: { draft: FolderRef }) {
  const styles = useStyles();
  const source = useFolderSource();
  return (
    <View style={styles.section}>
      <Text style={styles.folderName} numberOfLines={1}>
        {displayName(draft.name)}
      </Text>
      <SubfolderPicker
        list={(path) => source.subfolders(draft.id, path)}
        saveLabel={t("folder.sub_add")}
        onSave={(rules) => void source.addDraft(rules)}
        onCancel={() => void source.dropDraft()}
      />
    </View>
  );
}

export function FolderSourceCard() {
  const styles = useStyles();
  const { accent } = useColors();
  const { available, folders, draft, add } = useFolderSource();
  const { chosen } = useTribes();
  if (!available) return null;

  const pick = () => {
    add().catch((err) => Alert.alert(t("folder.error_title"), err instanceof Error ? err.message : String(err)));
  };

  return (
    <View style={styles.card}>
      <View style={styles.header}>
        <Ionicons name="folder-open-outline" size={22} color={accent} />
        <Text style={styles.title}>{t("folder.title")}</Text>
      </View>
      {folders.length === 0 && !draft ? (
        <>
          <Text style={styles.hint}>{t("folder.intro")}</Text>
          <Pressable style={styles.button} onPress={pick} accessibilityRole="button">
            <Text style={styles.buttonLabel}>{t("folder.pick")}</Text>
          </Pressable>
        </>
      ) : (
        <>
          <Text style={styles.hint}>{t("folder.automatic")}</Text>
          {chosen && !chosen.personal ? <Text style={styles.hint}>{t("tribe.folders_personal")}</Text> : null}
          {folders.map((folder) => (
            <FolderSection key={folder.id} folder={folder} />
          ))}
          {draft ? (
            <DraftSection key={draft.id} draft={draft} />
          ) : (
            <Pressable style={styles.addRow} onPress={pick} accessibilityRole="button">
              <Ionicons name="add-circle-outline" size={20} color={accent} />
              <Text style={styles.link}>{t("folder.add")}</Text>
            </Pressable>
          )}
        </>
      )}
    </View>
  );
}

const useStyles = themed(({ accent }) => ({
  card: {
    marginBottom: 16,
    padding: 14,
    borderRadius: 12,
    backgroundColor: "#fff",
    borderWidth: 1,
    borderColor: "#e5e7eb",
    gap: 8,
  },
  header: { flexDirection: "row", alignItems: "center", gap: 8 },
  title: { flex: 1, fontSize: 16, fontWeight: "600", color: "#111827" },
  section: { gap: 8, paddingTop: 10, borderTopWidth: 1, borderTopColor: "#e5e7eb" },
  folderName: { flex: 1, fontSize: 14, fontWeight: "600", color: "#111827" },
  addRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    paddingTop: 10,
    borderTopWidth: 1,
    borderTopColor: "#e5e7eb",
  },
  hint: { fontSize: 13, color: "#4b5563" },
  list: { maxHeight: 220 },
  row: { flexDirection: "row", alignItems: "center", gap: 8, paddingVertical: 6 },
  rowLabel: { flex: 1, fontSize: 13, color: "#111827" },
  button: { backgroundColor: accent, borderRadius: 10, paddingVertical: 12, alignItems: "center" },
  buttonDisabled: { opacity: 0.5 },
  buttonLabel: { color: "#fff", fontWeight: "600" },
  result: { fontSize: 13, color: "#065f46" },
  rejected: { fontSize: 13, color: "#92400e" },
  progress: { gap: 6 },
  progressCount: { fontSize: 14, fontWeight: "600", color: "#111827" },
  track: { height: 8, borderRadius: 4, backgroundColor: "#e5e7eb", overflow: "hidden" },
  fill: { height: 8, borderRadius: 4, backgroundColor: accent },
  progressFile: { fontSize: 12, color: "#4b5563" },
  links: { flexDirection: "row", gap: 16, flexWrap: "wrap" },
  link: { fontSize: 13, color: accent, fontWeight: "600" },
  error: { fontSize: 12, color: "#b91c1c" },
}));

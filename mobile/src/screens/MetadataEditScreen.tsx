/**
 * MetadataEditScreen – check and correct what the AI read from a document.
 *
 * Opened from a question or the review list (with the question or the review item)
 * and from the file detail screen (any document).  One button finishes: "Looks
 * fine" while nothing is changed, "Save" as soon as something is.  The document is shown above the fields on iOS; on
 * Android a button hands it to a viewer app.
 */

import { Ionicons } from "@expo/vector-icons";
import { useLocalSearchParams, useRouter } from "expo-router";
import * as Sharing from "expo-sharing";
import React, { useCallback, useEffect, useState } from "react";
import { ActivityIndicator, Linking, Platform, Pressable, ScrollView, Text, View } from "react-native";
import { WebView } from "react-native-webview";
import { themed, useColors } from "../context/BrandContext";
import MetadataForm from "../components/MetadataForm";
import { ErrorBox, PrimaryButton } from "../components/FormControls";
import { useAttention } from "../context/AttentionContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { ApiError } from "../services/apiError";
import { downloadDocumentFile } from "../services/documentFile";
import { userMessage } from "../utils/errors";
import { buildPatch, fieldsFromDocument, hasClearedField, isIsoDate, type MetadataFields } from "../utils/metadata";

export default function MetadataEditScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
  const { id, item, question, why } = useLocalSearchParams<{
    id: string;
    item?: string;
    question?: string;
    why?: string;
  }>();
  const router = useRouter();
  const { refresh } = useAttention();
  const { lang } = useLocale();
  const fileId = parseInt(id ?? "0", 10);
  const itemId = item ? parseInt(item, 10) : 0;
  const questionId = question ? parseInt(question, 10) : 0;
  const asked = itemId > 0 || questionId > 0;

  const [initial, setInitial] = useState<MetadataFields | null>(null);
  const [fields, setFields] = useState<MetadataFields | null>(null);
  const [title, setTitle] = useState("");
  const [docUri, setDocUri] = useState<{ uri: string; mimeType: string } | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [formError, setFormError] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const detail = await api.getFileDetail(fileId);
        if (cancelled) return;
        const start = fieldsFromDocument(detail.document);
        setInitial(start);
        setFields(start);
        setTitle(detail.file.original_filename);
        // Show the document next to the fields; failing to load it must not block editing.
        try {
          const downloaded = await downloadDocumentFile(detail);
          if (!cancelled) setDocUri(downloaded);
        } catch {
          // The form still works without a preview.
        }
      } catch (err: unknown) {
        if (!cancelled) setLoadError(userMessage(err, "metadata.load_failed"));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [fileId]);

  const done = useCallback(() => {
    void refresh();
    router.back();
  }, [refresh, router]);

  const save = useCallback(async () => {
    if (!initial || !fields) return;
    if (fields.date.trim() && !isIsoDate(fields.date.trim())) {
      setFormError(t("metadata.invalid_date"));
      return;
    }
    if (hasClearedField(initial, fields)) {
      setFormError(t("metadata.not_empty"));
      return;
    }
    const patch = buildPatch(initial, fields);
    setSaving(true);
    setFormError("");
    try {
      if (itemId) {
        await api.resolveReviewItem(itemId, patch);
      } else if (patch) {
        await api.patchFileMetadata(fileId, patch); // closes the question as well
      } else if (questionId) {
        await api.answerQuestion(questionId, "ok", lang);
      }
      done();
    } catch (err: unknown) {
      // Settled elsewhere in the meantime, for example by mail.
      if (!patch && questionId && err instanceof ApiError && (err.status === 409 || err.status === 404)) {
        done();
        return;
      }
      // A 422 means a value was refused; keep everything the user typed.
      setFormError(
        err instanceof ApiError && err.status === 422
          ? t("metadata.rejected")
          : userMessage(err, "metadata.save_failed")
      );
    } finally {
      setSaving(false);
    }
  }, [done, fields, fileId, initial, itemId, lang, questionId]);

  if (loadError) {
    return (
      <View style={styles.center}>
        <Text style={styles.errorText}>{loadError}</Text>
        <Pressable style={styles.link} onPress={() => router.back()} accessibilityRole="button">
          <Text style={styles.linkText}>{t("common.back")}</Text>
        </Pressable>
      </View>
    );
  }
  if (!fields || !initial) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" color={palette.blue} />
      </View>
    );
  }

  const changed = buildPatch(initial, fields) !== null || hasClearedField(initial, fields);

  return (
    <ScrollView style={styles.scroll} contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled">
      <Pressable
        style={styles.back}
        onPress={() => router.back()}
        accessibilityRole="button"
        accessibilityLabel={t("common.back")}
      >
        <Ionicons name="chevron-back" size={22} color={palette.ink} />
        <Text style={styles.backText}>{asked ? t("attention.review") : t("metadata.edit")}</Text>
      </Pressable>
      <Text style={styles.fileName} numberOfLines={2}>
        {title}
      </Text>
      {asked && why ? <Text style={styles.why}>{why}</Text> : null}

      {docUri && Platform.OS === "ios" ? (
        <View style={styles.preview}>
          <WebView
            source={{ uri: docUri.uri }}
            originWhitelist={["file://*"]}
            allowingReadAccessToURL={docUri.uri}
            allowFileAccess
            style={styles.webview}
            startInLoadingState
          />
        </View>
      ) : docUri ? (
        <Pressable
          style={styles.openDoc}
          onPress={() => void Sharing.shareAsync(docUri.uri, { mimeType: docUri.mimeType }).catch(() => undefined)}
          accessibilityRole="button"
        >
          <Ionicons name="document-text-outline" size={18} color={palette.blue} />
          <Text style={styles.linkText}>{t("file_detail.open_document")}</Text>
        </Pressable>
      ) : null}

      <MetadataForm value={fields} onChange={setFields} editable={!saving} />
      <ErrorBox message={formError} />

      <View style={styles.buttons}>
        <PrimaryButton
          title={asked && !changed ? t("metadata.looks_fine") : t("metadata.save")}
          onPress={() => void save()}
          loading={saving}
          disabled={!asked && !changed}
        />
        <Pressable
          style={styles.link}
          onPress={() => void Linking.openURL(`${api.getBaseUrl()}/attention/review`)}
          accessibilityRole="link"
        >
          <Text style={styles.linkText}>{t("metadata.more_on_web")}</Text>
        </Pressable>
      </View>
    </ScrollView>
  );
}

const useStyles = themed(({ next: palette }) => ({
  scroll: { flex: 1, backgroundColor: "#fff" },
  content: { padding: 16, paddingTop: 6, paddingBottom: 48, gap: 16 },
  center: { flex: 1, alignItems: "center", justifyContent: "center", padding: 24, backgroundColor: "#fff" },
  errorText: { color: palette.ink, fontSize: 17, lineHeight: 24, textAlign: "center", marginBottom: 16 },
  back: { flexDirection: "row", alignItems: "center", alignSelf: "flex-start", minHeight: 44, gap: 6 },
  backText: { fontSize: 17, color: palette.ink, fontWeight: "600" },
  fileName: { fontSize: 15, color: palette.muted, marginTop: -10 },
  why: {
    padding: 14,
    borderRadius: 16,
    overflow: "hidden",
    backgroundColor: palette.pale,
    fontSize: 16,
    color: palette.ink,
    lineHeight: 22,
  },
  preview: { height: 300, borderRadius: 20, overflow: "hidden", borderWidth: 1.5, borderColor: palette.line },
  webview: { flex: 1 },
  openDoc: { flexDirection: "row", alignItems: "center", gap: 8, minHeight: 44 },
  buttons: { gap: 10, marginTop: 6 },
  link: { minHeight: 44, alignItems: "center", justifyContent: "center" },
  linkText: { color: palette.blue, fontSize: 16, fontWeight: "600" },
}));

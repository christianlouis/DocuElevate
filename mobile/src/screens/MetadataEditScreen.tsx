/**
 * MetadataEditScreen – check and correct what the AI read from a document.
 *
 * Opened from the review list (with the review item) and from the file detail
 * screen (any document).  The document is shown above the fields on iOS; on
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
import { ErrorBox, PrimaryButton, colors } from "../components/FormControls";
import { useAttention } from "../context/AttentionContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { ApiError } from "../services/apiError";
import { downloadDocumentFile } from "../services/documentFile";
import { userMessage } from "../utils/errors";
import { buildPatch, fieldsFromDocument, isIsoDate, type MetadataFields } from "../utils/metadata";

export default function MetadataEditScreen() {
  const styles = useStyles();
  const { accent } = useColors();
  const { id, item } = useLocalSearchParams<{ id: string; item?: string }>();
  const router = useRouter();
  const { refresh } = useAttention();
  useLocale();
  const fileId = parseInt(id ?? "0", 10);
  const itemId = item ? parseInt(item, 10) : 0;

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

  const save = useCallback(
    async (asIs: boolean) => {
      if (!initial || !fields) return;
      if (!asIs && fields.date.trim() && !isIsoDate(fields.date.trim())) {
        setFormError(t("metadata.invalid_date"));
        return;
      }
      const patch = asIs ? null : buildPatch(initial, fields);
      setSaving(true);
      setFormError("");
      try {
        if (itemId) {
          await api.resolveReviewItem(itemId, patch);
        } else if (patch) {
          await api.patchFileMetadata(fileId, patch);
        }
        done();
      } catch (err: unknown) {
        // A 422 means a value was refused; keep everything the user typed.
        setFormError(err instanceof ApiError && err.status === 422 ? t("metadata.rejected") : userMessage(err, "metadata.save_failed"));
      } finally {
        setSaving(false);
      }
    },
    [done, fields, fileId, initial, itemId]
  );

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
        <ActivityIndicator size="large" color={accent} />
      </View>
    );
  }

  const changed = buildPatch(initial, fields) !== null;

  return (
    <ScrollView style={styles.scroll} contentContainerStyle={styles.content} keyboardShouldPersistTaps="handled">
      <Pressable style={styles.back} onPress={() => router.back()} accessibilityRole="button" accessibilityLabel={t("common.back")}>
        <Ionicons name="arrow-back" size={20} color={accent} />
        <Text style={styles.backText}>{itemId ? t("attention.review") : t("metadata.edit")}</Text>
      </Pressable>
      <Text style={styles.fileName} numberOfLines={2}>
        {title}
      </Text>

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
          <Ionicons name="document-text-outline" size={18} color={accent} />
          <Text style={styles.linkText}>{t("file_detail.open_document")}</Text>
        </Pressable>
      ) : null}

      <MetadataForm value={fields} onChange={setFields} editable={!saving} />
      <ErrorBox message={formError} />

      <View style={styles.buttons}>
        <PrimaryButton
          title={itemId ? t("metadata.confirm") : t("metadata.save")}
          onPress={() => void save(false)}
          loading={saving}
          disabled={!itemId && !changed}
        />
        {itemId ? (
          <Pressable
            style={styles.secondary}
            onPress={() => void save(true)}
            disabled={saving}
            accessibilityRole="button"
            accessibilityState={{ disabled: saving }}
          >
            <Text style={styles.secondaryText}>{t("metadata.looks_fine")}</Text>
          </Pressable>
        ) : null}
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

const useStyles = themed(({ accent }) => ({
  scroll: { flex: 1, backgroundColor: colors.background },
  content: { padding: 16, paddingBottom: 48, gap: 14 },
  center: { flex: 1, alignItems: "center", justifyContent: "center", padding: 24, backgroundColor: colors.background },
  errorText: { color: colors.text, fontSize: 15, textAlign: "center", marginBottom: 16 },
  back: { flexDirection: "row", alignItems: "center", minHeight: 44, gap: 6 },
  backText: { fontSize: 15, color: accent, fontWeight: "600" },
  fileName: { fontSize: 13, color: colors.textMuted },
  preview: { height: 280, borderRadius: 10, overflow: "hidden", borderWidth: 1, borderColor: colors.border },
  webview: { flex: 1 },
  openDoc: { flexDirection: "row", alignItems: "center", gap: 8, minHeight: 44 },
  buttons: { gap: 10, marginTop: 6 },
  secondary: {
    minHeight: 48,
    borderRadius: 10,
    borderWidth: 1,
    borderColor: colors.border,
    backgroundColor: "#fff",
    alignItems: "center",
    justifyContent: "center",
  },
  secondaryText: { color: colors.text, fontWeight: "600", fontSize: 16 },
  link: { minHeight: 44, alignItems: "center", justifyContent: "center" },
  linkText: { color: accent, fontSize: 14, textDecorationLine: "underline" },
}));

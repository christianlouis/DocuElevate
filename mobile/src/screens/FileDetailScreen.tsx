/**
 * FileDetailScreen – shows a single document from the user's point of view.
 *
 * The top of the screen answers "what is this document and where did it go?":
 * the document itself (viewable in-app and shareable), the facts the AI
 * extracted (sender, date, amount, tags), an excerpt of the recognised text
 * and the storage destinations it was delivered to.  Technical processing
 * details (hash, MIME type, step log) stay available in a collapsed section.
 */

import { Ionicons } from "@expo/vector-icons";
import * as FileSystem from "expo-file-system/legacy";
import { useLocalSearchParams, useRouter } from "expo-router";
import * as Sharing from "expo-sharing";
import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  Alert,
  Linking,
  Modal,
  Platform,
  Pressable,
  RefreshControl,
  ScrollView,
  StyleSheet,
  Text,
  View,
} from "react-native";
import { WebView } from "react-native-webview";
import type { FileDestination, FileDetail } from "../services/api";
import api from "../services/api";
import { useLocale, t } from "../i18n";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function formatBytes(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "–";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "–";
  try {
    return new Date(iso).toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return iso;
  }
}

function statusColor(status: string): string {
  const colors: Record<string, string> = {
    completed: "#059669",
    processing: "#d97706",
    pending: "#6b7280",
    failed: "#dc2626",
    duplicate: "#6b7280",
    delivery_incomplete: "#d97706",
  };
  return colors[status?.toLowerCase()] ?? "#6b7280";
}

function statusIcon(status: string): keyof typeof Ionicons.glyphMap {
  const icons: Record<string, keyof typeof Ionicons.glyphMap> = {
    completed: "checkmark-circle",
    processing: "sync-circle",
    pending: "time-outline",
    failed: "close-circle",
    duplicate: "copy-outline",
    delivery_incomplete: "alert-circle",
  };
  return icons[status?.toLowerCase()] ?? "document-outline";
}

function logStepIcon(status: string): { name: keyof typeof Ionicons.glyphMap; color: string } {
  const lower = status?.toLowerCase();
  if (lower === "completed" || lower === "success") return { name: "checkmark-circle", color: "#059669" };
  if (lower === "failed" || lower === "error" || lower === "failure")
    return { name: "close-circle", color: "#dc2626" };
  if (lower === "skipped") return { name: "remove-circle-outline", color: "#9ca3af" };
  if (lower === "processing" || lower === "running" || lower === "in_progress")
    return { name: "sync-circle", color: "#d97706" };
  return { name: "ellipse-outline", color: "#6b7280" };
}

function destinationIcon(kind: string | null | undefined): keyof typeof Ionicons.glyphMap {
  const icons: Record<string, keyof typeof Ionicons.glyphMap> = {
    dropbox: "logo-dropbox",
    google_drive: "logo-google",
    email: "mail-outline",
    icloud: "logo-apple",
    s3: "server-outline",
    s3_secondary: "server-outline",
    ftp: "server-outline",
    sftp: "server-outline",
    webdav: "server-outline",
  };
  return (kind && icons[kind]) || "cloud-upload-outline";
}

function destinationStatusText(dest: FileDestination): string {
  const key = `file_detail.destination_status_${dest.status?.toLowerCase()}`;
  const translated = t(key);
  return translated === key ? dest.status : translated;
}

/** Return the URL if it is safe to hand to the OS (http/https only), else null. */
function openableUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  return /^https?:\/\/[^\s]+$/i.test(url) ? url : null;
}

/** Open a destination link: in the provider's app when installed, else the browser. */
function openDestination(url: string): void {
  Linking.openURL(url).catch(() => {
    Alert.alert(t("file_detail.stored_in"), t("file_detail.open_link_failed"));
  });
}

/** Build a cache file name that keeps the user-facing name for the share sheet. */
function viewerFileName(originalName: string, version: "processed" | "original"): string {
  const base = originalName.replace(/\.[^.]+$/, "").replace(/[^\w.\- ]+/g, "_").slice(0, 80) || "document";
  if (version === "processed") return `${base}.pdf`;
  const ext = (originalName.match(/\.([A-Za-z0-9]{1,5})$/)?.[1] ?? "pdf").toLowerCase();
  return `${base}.${ext}`;
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

export default function FileDetailScreen() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const router = useRouter();
  const [detail, setDetail] = useState<FileDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [downloading, setDownloading] = useState<"view" | "share" | null>(null);
  const [viewerUri, setViewerUri] = useState<string | null>(null);
  const [textExpanded, setTextExpanded] = useState(false);
  const [technicalOpen, setTechnicalOpen] = useState(false);
  // Subscribe to language changes so translated strings re-render.
  useLocale();

  const fileId = parseInt(id ?? "0", 10);

  const fetchDetail = useCallback(async () => {
    if (!fileId) return;
    try {
      const data = await api.getFileDetail(fileId);
      setDetail(data);
      setError(null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to load file details");
    }
  }, [fileId]);

  useEffect(() => {
    (async () => {
      setLoading(true);
      await fetchDetail();
      setLoading(false);
    })();
  }, [fetchDetail]);

  const handleRefresh = useCallback(async () => {
    setRefreshing(true);
    await fetchDetail();
    setRefreshing(false);
  }, [fetchDetail]);

  /** Download the document into the cache and return its local URI. */
  const downloadDocument = useCallback(async (): Promise<{ uri: string; mimeType: string }> => {
    if (!detail || !FileSystem.cacheDirectory) throw new Error(t("file_detail.open_failed"));
    const versions: ("processed" | "original")[] =
      detail.files_on_disk.processed === false ? ["original"] : ["processed", "original"];
    const dir = `${FileSystem.cacheDirectory}docuelevate-view/`;
    await FileSystem.makeDirectoryAsync(dir, { intermediates: true }).catch(() => undefined);

    let lastStatus = 0;
    for (const version of versions) {
      if (version === "original" && !detail.files_on_disk.original) continue;
      const target = `${dir}${detail.file.id}-${viewerFileName(detail.file.original_filename, version)}`;
      await FileSystem.deleteAsync(target, { idempotent: true });
      const { url, headers } = await api.getDocumentRequest(detail.file.id, version);
      const result = await FileSystem.downloadAsync(url, target, { headers });
      if (result.status === 200) {
        const mimeType = version === "processed" ? "application/pdf" : detail.file.mime_type || "application/pdf";
        return { uri: result.uri, mimeType };
      }
      lastStatus = result.status;
      await FileSystem.deleteAsync(target, { idempotent: true });
    }
    throw new Error(lastStatus === 404 ? t("file_detail.document_unavailable") : t("file_detail.open_failed"));
  }, [detail]);

  const shareUri = useCallback(async (uri: string, mimeType: string) => {
    if (!(await Sharing.isAvailableAsync())) throw new Error(t("file_detail.open_failed"));
    await Sharing.shareAsync(uri, {
      mimeType,
      UTI: mimeType === "application/pdf" ? "com.adobe.pdf" : undefined,
      dialogTitle: detail?.file.original_filename,
    });
  }, [detail]);

  const handleView = useCallback(async () => {
    setDownloading("view");
    try {
      const { uri, mimeType } = await downloadDocument();
      // WKWebView renders PDFs and images natively; Android's WebView does not,
      // so hand the file to a viewer app there instead.
      if (Platform.OS === "ios") {
        setViewerUri(uri);
      } else {
        await shareUri(uri, mimeType);
      }
    } catch (err: unknown) {
      Alert.alert(t("file_detail.open_document"), err instanceof Error ? err.message : t("file_detail.open_failed"));
    } finally {
      setDownloading(null);
    }
  }, [downloadDocument, shareUri]);

  const handleShare = useCallback(async () => {
    setDownloading("share");
    try {
      const { uri, mimeType } = await downloadDocument();
      await shareUri(uri, mimeType);
    } catch (err: unknown) {
      Alert.alert(t("file_detail.share_document"), err instanceof Error ? err.message : t("file_detail.open_failed"));
    } finally {
      setDownloading(null);
    }
  }, [downloadDocument, shareUri]);

  if (loading) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" color="#1e40af" />
      </View>
    );
  }

  if (error || !detail) {
    return (
      <View style={styles.center}>
        <Text style={styles.errorText}>{error ?? t("file_detail.file_not_found")}</Text>
        <Pressable style={styles.retryButton} onPress={handleRefresh}>
          <Text style={styles.retryText}>{t("common.retry")}</Text>
        </Pressable>
        <Pressable style={styles.backButton} onPress={() => router.back()}>
          <Text style={styles.backButtonText}>{t("common.back")}</Text>
        </Pressable>
      </View>
    );
  }

  const file = detail.file;
  const status = detail.processing_status;
  const doc = detail.document;
  const title = doc?.title || file.original_filename;
  const subtitle = [doc?.document_type, doc?.date].filter(Boolean).join(" · ");
  const hasDocument = Boolean(detail.files_on_disk.processed || detail.files_on_disk.original);
  const facts: { label: string; value: string }[] = [
    { label: t("file_detail.sender"), value: doc?.sender ?? "" },
    { label: t("file_detail.recipient"), value: doc?.recipient ?? "" },
    { label: t("file_detail.document_date"), value: doc?.date ?? "" },
    { label: t("file_detail.amount"), value: doc?.amount ?? "" },
    { label: t("file_detail.document_type"), value: doc?.document_type ?? "" },
  ].filter((f) => f.value);
  const tags = doc?.tags ?? [];
  const destinations = detail.destinations ?? [];
  const excerpt = detail.text_excerpt ?? null;
  const textTruncated = (detail.text_length ?? 0) > (excerpt?.length ?? 0);

  return (
    <>
      <ScrollView
        style={styles.scroll}
        contentContainerStyle={styles.content}
        refreshControl={<RefreshControl refreshing={refreshing} onRefresh={handleRefresh} />}
      >
        {/* Header with back button */}
        <Pressable
          style={styles.backRow}
          onPress={() => router.back()}
          accessibilityRole="button"
          accessibilityLabel={t("file_detail.back")}
        >
          <Ionicons name="arrow-back" size={20} color="#1e40af" />
          <Text style={styles.backLabel}>{t("file_detail.back")}</Text>
        </Pressable>

        {/* Document header and actions */}
        <View style={styles.card}>
          <View style={styles.cardHeader}>
            <Ionicons
              name={statusIcon(status.status)}
              size={28}
              color={statusColor(status.status)}
              style={{ marginRight: 12 }}
            />
            <View style={{ flex: 1 }}>
              <Text style={styles.filename} numberOfLines={3}>
                {title}
              </Text>
              {subtitle ? <Text style={styles.subtitle}>{subtitle}</Text> : null}
              {title !== file.original_filename ? (
                <Text style={styles.originalName} numberOfLines={1}>
                  {file.original_filename}
                </Text>
              ) : null}
              <Text style={[styles.statusBadge, { color: statusColor(status.status) }]}>
                {status.status.charAt(0).toUpperCase() + status.status.slice(1).replace(/_/g, " ")}
              </Text>
            </View>
          </View>

          {hasDocument ? (
            <View style={styles.actionRow}>
              <Pressable
                style={[styles.primaryButton, downloading !== null && styles.buttonDisabled]}
                onPress={handleView}
                disabled={downloading !== null}
                accessibilityRole="button"
              >
                {downloading === "view" ? (
                  <ActivityIndicator color="#fff" size="small" />
                ) : (
                  <Ionicons name="document-text-outline" size={18} color="#fff" />
                )}
                <Text style={styles.primaryButtonText}>{t("file_detail.open_document")}</Text>
              </Pressable>
              <Pressable
                style={[styles.secondaryButton, downloading !== null && styles.buttonDisabled]}
                onPress={handleShare}
                disabled={downloading !== null}
                accessibilityRole="button"
                accessibilityLabel={t("file_detail.share_document")}
              >
                {downloading === "share" ? (
                  <ActivityIndicator color="#1e40af" size="small" />
                ) : (
                  <Ionicons name="share-outline" size={18} color="#1e40af" />
                )}
                <Text style={styles.secondaryButtonText}>{t("file_detail.share_document")}</Text>
              </Pressable>
            </View>
          ) : (
            <Text style={styles.hint}>{t("file_detail.document_unavailable")}</Text>
          )}
        </View>

        {/* Where the document was delivered */}
        {destinations.length > 0 ? (
          <View style={styles.card}>
            <Text style={styles.sectionTitle}>{t("file_detail.stored_in")}</Text>
            {destinations.map((dest, idx) => {
              const icon = logStepIcon(dest.status);
              const isLast = idx === destinations.length - 1;
              const url = openableUrl(dest.url);
              const row = (
                <>
                  <Ionicons name={destinationIcon(dest.kind)} size={20} color="#374151" style={styles.logIcon} />
                  <View style={styles.logContent}>
                    <Text style={[styles.destLabel, url ? styles.destLabelLink : null]}>
                      {dest.label ?? dest.destination}
                    </Text>
                    {dest.error ? (
                      <Text style={styles.destError} numberOfLines={2}>
                        {dest.error}
                      </Text>
                    ) : null}
                  </View>
                  <Ionicons name={icon.name} size={16} color={icon.color} />
                  <Text style={[styles.destStatus, { color: icon.color }]}>{destinationStatusText(dest)}</Text>
                  {url ? <Ionicons name="open-outline" size={18} color="#1e40af" style={{ marginLeft: 8 }} /> : null}
                </>
              );
              const rowStyle = [styles.destRow, !isLast && styles.logEntryBorder];
              return url ? (
                <Pressable
                  key={dest.step_name}
                  style={({ pressed }) => [...rowStyle, pressed && styles.rowPressed]}
                  onPress={() => openDestination(url)}
                  accessibilityRole="link"
                  accessibilityLabel={t("file_detail.open_in", { destination: dest.label ?? dest.destination })}
                >
                  {row}
                </Pressable>
              ) : (
                <View key={dest.step_name} style={rowStyle}>
                  {row}
                </View>
              );
            })}
          </View>
        ) : null}

        {/* Extracted facts */}
        {facts.length > 0 || tags.length > 0 ? (
          <View style={styles.card}>
            <Text style={styles.sectionTitle}>{t("file_detail.about_document")}</Text>
            {facts.map((f) => (
              <MetaRow key={f.label} label={f.label} value={f.value} />
            ))}
            {tags.length > 0 ? (
              <View style={styles.tagRow}>
                {tags.map((tag) => (
                  <View key={tag} style={styles.tag}>
                    <Text style={styles.tagText}>{tag}</Text>
                  </View>
                ))}
              </View>
            ) : null}
          </View>
        ) : null}

        {/* Recognised text */}
        {excerpt ? (
          <View style={styles.card}>
            <Text style={styles.sectionTitle}>{t("file_detail.content")}</Text>
            <Text style={styles.bodyText} numberOfLines={textExpanded ? undefined : 8} selectable>
              {excerpt}
              {textExpanded && textTruncated ? " …" : ""}
            </Text>
            <Pressable onPress={() => setTextExpanded((v) => !v)} style={styles.linkButton} accessibilityRole="button">
              <Text style={styles.linkText}>
                {textExpanded ? t("file_detail.show_less") : t("file_detail.show_more")}
              </Text>
            </Pressable>
            {textExpanded && textTruncated ? <Text style={styles.hint}>{t("file_detail.excerpt_hint")}</Text> : null}
          </View>
        ) : null}

        {/* Technical details, collapsed by default */}
        <View style={styles.card}>
          <Pressable
            style={styles.collapseHeader}
            onPress={() => setTechnicalOpen((v) => !v)}
            accessibilityRole="button"
            accessibilityState={{ expanded: technicalOpen }}
          >
            <Text style={[styles.sectionTitle, { marginBottom: 0 }]}>{t("file_detail.technical_details")}</Text>
            <Ionicons name={technicalOpen ? "chevron-up" : "chevron-down"} size={18} color="#6b7280" />
          </Pressable>

          {technicalOpen ? (
            <>
              <View style={styles.metaGrid}>
                <MetaRow label={t("file_detail.file_size")} value={formatBytes(file.file_size)} />
                <MetaRow label={t("file_detail.mime_type")} value={file.mime_type ?? "–"} />
                <MetaRow label={t("file_detail.uploaded")} value={formatDateTime(file.created_at)} />
                <MetaRow
                  label={t("file_detail.file_hash")}
                  value={file.filehash ? `${file.filehash.slice(0, 24)}…` : "–"}
                />
                <MetaRow label={t("file_detail.last_step")} value={status.last_step ?? "–"} />
                <MetaRow label={t("file_detail.total_steps")} value={String(status.total_steps)} />
              </View>

              <Text style={[styles.sectionTitle, { marginTop: 16 }]}>{t("file_detail.processing_log")}</Text>
              {detail.logs.length === 0 ? (
                <Text style={styles.emptyLog}>{t("file_detail.no_logs")}</Text>
              ) : (
                detail.logs.map((log, idx) => {
                  const icon = logStepIcon(log.status);
                  const isLast = idx === detail.logs.length - 1;
                  return (
                    <View key={log.id} style={[styles.logEntry, !isLast && styles.logEntryBorder]}>
                      <Ionicons name={icon.name} size={18} color={icon.color} style={styles.logIcon} />
                      <View style={styles.logContent}>
                        <Text style={styles.logStep}>{log.step_name}</Text>
                        <Text style={styles.logMessage} numberOfLines={3}>
                          {log.message}
                        </Text>
                        <Text style={styles.logTimestamp}>{formatDateTime(log.timestamp)}</Text>
                      </View>
                    </View>
                  );
                })
              )}
            </>
          ) : null}
        </View>
      </ScrollView>

      {/* In-app document viewer (iOS) */}
      <Modal
        visible={viewerUri !== null}
        animationType="slide"
        presentationStyle="pageSheet"
        onRequestClose={() => setViewerUri(null)}
      >
        <View style={styles.viewer}>
          <View style={styles.viewerHeader}>
            <Pressable
              onPress={() => setViewerUri(null)}
              style={styles.viewerHeaderButton}
              accessibilityRole="button"
              accessibilityLabel={t("file_detail.close")}
            >
              <Text style={styles.linkText}>{t("file_detail.close")}</Text>
            </Pressable>
            <Text style={styles.viewerTitle} numberOfLines={1}>
              {title}
            </Text>
            <Pressable
              onPress={() => {
                if (viewerUri) {
                  const mimeType = viewerUri.endsWith(".pdf") ? "application/pdf" : file.mime_type;
                  shareUri(viewerUri, mimeType).catch(() => undefined);
                }
              }}
              style={styles.viewerHeaderButton}
              accessibilityRole="button"
              accessibilityLabel={t("file_detail.share_document")}
            >
              <Ionicons name="share-outline" size={22} color="#1e40af" />
            </Pressable>
          </View>
          {viewerUri ? (
            <WebView
              source={{ uri: viewerUri }}
              originWhitelist={["file://*"]}
              allowingReadAccessToURL={viewerUri}
              allowFileAccess
              style={styles.viewer}
              startInLoadingState
            />
          ) : null}
        </View>
      </Modal>
    </>
  );
}

// ---------------------------------------------------------------------------
// Sub-components
// ---------------------------------------------------------------------------

function MetaRow({ label, value }: { label: string; value: string }) {
  return (
    <View style={styles.metaRow}>
      <Text style={styles.metaLabel}>{label}</Text>
      <Text style={styles.metaValue} numberOfLines={2}>
        {value}
      </Text>
    </View>
  );
}

// ---------------------------------------------------------------------------
// Styles
// ---------------------------------------------------------------------------

const styles = StyleSheet.create({
  scroll: { flex: 1, backgroundColor: "#f9fafb" },
  content: { padding: 16, paddingBottom: 40 },
  center: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: "#f9fafb",
    padding: 24,
  },
  errorText: { color: "#dc2626", fontSize: 15, textAlign: "center", marginBottom: 16 },
  retryButton: {
    backgroundColor: "#1e40af",
    borderRadius: 8,
    paddingHorizontal: 24,
    paddingVertical: 10,
    marginBottom: 12,
  },
  retryText: { color: "#fff", fontWeight: "600" },
  backButton: { paddingVertical: 10 },
  backButtonText: { color: "#6b7280", fontSize: 14 },
  backRow: {
    flexDirection: "row",
    alignItems: "center",
    marginBottom: 16,
    minHeight: 44,
  },
  backLabel: {
    fontSize: 15,
    color: "#1e40af",
    fontWeight: "600",
    marginLeft: 6,
  },
  card: {
    backgroundColor: "#fff",
    borderRadius: 12,
    padding: 16,
    marginBottom: 16,
    shadowColor: "#000",
    shadowOpacity: 0.04,
    shadowOffset: { width: 0, height: 2 },
    shadowRadius: 6,
    elevation: 2,
  },
  cardHeader: {
    flexDirection: "row",
    alignItems: "flex-start",
    marginBottom: 16,
  },
  filename: {
    fontSize: 17,
    fontWeight: "700",
    color: "#111827",
    marginBottom: 4,
  },
  subtitle: { fontSize: 14, color: "#374151", marginBottom: 2 },
  originalName: { fontSize: 12, color: "#9ca3af", marginBottom: 4 },
  statusBadge: {
    fontSize: 13,
    fontWeight: "600",
  },
  actionRow: { flexDirection: "row", gap: 10 },
  primaryButton: {
    flex: 1,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    backgroundColor: "#1e40af",
    borderRadius: 10,
    minHeight: 44,
    paddingHorizontal: 12,
  },
  primaryButtonText: { color: "#fff", fontWeight: "600", fontSize: 15 },
  secondaryButton: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 6,
    borderWidth: 1,
    borderColor: "#1e40af",
    borderRadius: 10,
    minHeight: 44,
    paddingHorizontal: 14,
  },
  secondaryButtonText: { color: "#1e40af", fontWeight: "600", fontSize: 15 },
  buttonDisabled: { opacity: 0.6 },
  hint: { fontSize: 12, color: "#6b7280", marginTop: 8 },
  metaGrid: { marginTop: 12 },
  metaRow: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingVertical: 8,
    borderBottomWidth: 1,
    borderBottomColor: "#f3f4f6",
  },
  metaLabel: { fontSize: 13, color: "#6b7280", fontWeight: "500" },
  metaValue: { fontSize: 13, color: "#374151", maxWidth: "60%", textAlign: "right" },
  sectionTitle: {
    fontSize: 15,
    fontWeight: "700",
    color: "#374151",
    marginBottom: 12,
  },
  tagRow: { flexDirection: "row", flexWrap: "wrap", gap: 6, marginTop: 12 },
  tag: { backgroundColor: "#eff6ff", borderRadius: 12, paddingHorizontal: 10, paddingVertical: 4 },
  tagText: { fontSize: 12, color: "#1e40af" },
  bodyText: { fontSize: 14, color: "#374151", lineHeight: 20 },
  linkButton: { paddingVertical: 8, alignSelf: "flex-start" },
  linkText: { color: "#1e40af", fontWeight: "600", fontSize: 15 },
  destRow: { flexDirection: "row", alignItems: "center", paddingVertical: 10, gap: 4 },
  destLabel: { fontSize: 14, fontWeight: "600", color: "#111827" },
  destLabelLink: { color: "#1e40af" },
  rowPressed: { opacity: 0.6 },
  destError: { fontSize: 12, color: "#dc2626", marginTop: 2 },
  destStatus: { fontSize: 12, fontWeight: "600", marginLeft: 4 },
  collapseHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    minHeight: 32,
  },
  emptyLog: { fontSize: 13, color: "#9ca3af", fontStyle: "italic" },
  logEntry: {
    flexDirection: "row",
    alignItems: "flex-start",
    paddingVertical: 10,
  },
  logEntryBorder: {
    borderBottomWidth: 1,
    borderBottomColor: "#f3f4f6",
  },
  logIcon: { marginRight: 10, marginTop: 1 },
  logContent: { flex: 1 },
  logStep: { fontSize: 13, fontWeight: "600", color: "#374151", marginBottom: 2 },
  logMessage: { fontSize: 12, color: "#6b7280", lineHeight: 17, marginBottom: 2 },
  logTimestamp: { fontSize: 11, color: "#9ca3af" },
  viewer: { flex: 1, backgroundColor: "#fff" },
  viewerHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    paddingHorizontal: 12,
    minHeight: 52,
    borderBottomWidth: 1,
    borderBottomColor: "#e5e7eb",
  },
  viewerHeaderButton: { minWidth: 60, minHeight: 44, justifyContent: "center", alignItems: "center" },
  viewerTitle: { flex: 1, textAlign: "center", fontSize: 15, fontWeight: "600", color: "#111827" },
});

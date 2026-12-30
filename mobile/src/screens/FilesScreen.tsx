/**
 * FilesScreen – list of documents processed by DocuElevate with search.
 */

import { Ionicons } from "@expo/vector-icons";
import { useFocusEffect, useRouter } from "expo-router";
import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  Pressable,
  RefreshControl,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { TribeNote } from "../components/TribeChoice";
import { useTribes } from "../context/TribeContext";
import type { FileRecord } from "../services/api";
import api from "../services/api";
import { useLocale, t } from "../i18n";
import { userMessage } from "../utils/errors";

function formatBytes(bytes: number | null): string {
  if (bytes === null || bytes === undefined) return "–";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/** Upload date and time in the app language, e.g. "13. Dez. 2026, 21:26". */
function formatDate(iso: string, lang: string): string {
  try {
    return new Date(iso).toLocaleString(lang, {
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

interface StatusStyle {
  icon: keyof typeof Ionicons.glyphMap;
  color: string;
  background: string;
  labelKey: string;
}

const STATUS_STYLES: Record<string, StatusStyle> = {
  completed: { icon: "checkmark-circle", color: "#047857", background: "#d1fae5", labelKey: "files.status_completed" },
  processing: { icon: "sync-circle", color: "#b45309", background: "#fef3c7", labelKey: "files.status_processing" },
  pending: { icon: "time-outline", color: "#4b5563", background: "#f3f4f6", labelKey: "files.status_pending" },
  failed: { icon: "close-circle", color: "#b91c1c", background: "#fee2e2", labelKey: "files.status_failed" },
  duplicate: { icon: "copy-outline", color: "#4b5563", background: "#f3f4f6", labelKey: "files.status_duplicate" },
  delivery_incomplete: {
    icon: "alert-circle",
    color: "#b45309",
    background: "#fef3c7",
    labelKey: "attention.delivery",
  },
};

/** Visual style and translated label for a server-side processing status. */
function statusStyle(status: string): StatusStyle {
  return STATUS_STYLES[status?.toLowerCase()] ?? STATUS_STYLES.pending;
}

const PAGE_SIZE = 20;

export default function FilesScreen() {
  const styles = useStyles();
  const { accent } = useColors();
  const router = useRouter();
  const [files, setFiles] = useState<FileRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [page, setPage] = useState(1);
  const [hasMore, setHasMore] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const searchTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Subscribe to language changes so translated strings re-render.
  const { lang } = useLocale();
  // Skip the focus refresh on the first focus: the mount effect loads already.
  const focusedOnceRef = useRef(false);
  const searchQueryRef = useRef("");
  const { chosen } = useTribes();
  const tribeId = chosen?.id ?? null;
  const shownTribeRef = useRef(tribeId);
  // Which search answered page 1 of the current query, so later pages ask the same one.
  const searchModeRef = useRef<"fulltext" | "filename">("fulltext");
  // Only the newest request may update the list (typing fires several searches).
  const requestIdRef = useRef(0);

  /**
   * Load one page.  A search first asks the full-text index (OCR text, AI
   * title, sender, tags) and falls back to the filename search when the index
   * finds nothing or is not configured on the server.
   */
  const loadPage = useCallback(async (pageNum: number, search: string): Promise<FileRecord[]> => {
    if (!search) return api.listFiles(pageNum, PAGE_SIZE);
    if (pageNum === 1) {
      try {
        const hits = await api.searchDocuments(search, 1, PAGE_SIZE);
        if (hits.length > 0) {
          searchModeRef.current = "fulltext";
          return hits;
        }
      } catch (err) {
        console.debug("[files] full-text search unavailable, using filename search", err);
      }
      searchModeRef.current = "filename";
      return api.listFiles(1, PAGE_SIZE, search);
    }
    return searchModeRef.current === "fulltext"
      ? api.searchDocuments(search, pageNum, PAGE_SIZE)
      : api.listFiles(pageNum, PAGE_SIZE, search);
  }, []);

  const fetchFiles = useCallback(
    async (pageNum: number, replace: boolean, search?: string) => {
      const requestId = ++requestIdRef.current;
      try {
        const data = await loadPage(pageNum, search ?? "");
        if (requestId !== requestIdRef.current) return;
        if (replace) {
          setFiles(data);
        } else {
          setFiles((prev) => [...prev, ...data]);
        }
        setHasMore(data.length === PAGE_SIZE);
        setError(null);
      } catch (err: unknown) {
        if (requestId !== requestIdRef.current) return;
        setError(userMessage(err, "files.load_failed"));
      }
    },
    [loadPage]
  );

  useEffect(() => {
    (async () => {
      setLoading(true);
      await fetchFiles(1, true);
      setLoading(false);
    })();
  }, [fetchFiles]);

  // Reload when the tab comes back into view, so documents uploaded from the
  // Upload tab (or processed meanwhile) show up without pulling to refresh.
  useFocusEffect(
    useCallback(() => {
      if (!focusedOnceRef.current) {
        focusedOnceRef.current = true;
        return;
      }
      setPage(1);
      void fetchFiles(1, true, searchQueryRef.current);
    }, [fetchFiles])
  );

  // Another Tribe was chosen, here or on the web: the list belongs to the previous one.
  useEffect(() => {
    if (shownTribeRef.current === tribeId) return;
    shownTribeRef.current = tribeId;
    setPage(1);
    void fetchFiles(1, true, searchQueryRef.current);
  }, [tribeId, fetchFiles]);

  const handleRefresh = useCallback(async () => {
    setRefreshing(true);
    setPage(1);
    await fetchFiles(1, true, searchQuery);
    setRefreshing(false);
  }, [fetchFiles, searchQuery]);

  const handleLoadMore = useCallback(async () => {
    if (!hasMore || loading || refreshing) return;
    const next = page + 1;
    setPage(next);
    await fetchFiles(next, false, searchQuery);
  }, [fetchFiles, hasMore, loading, page, refreshing, searchQuery]);

  const handleSearch = useCallback(
    (text: string) => {
      setSearchQuery(text);
      searchQueryRef.current = text;
      // Debounce search requests
      if (searchTimeoutRef.current) {
        clearTimeout(searchTimeoutRef.current);
      }
      searchTimeoutRef.current = setTimeout(async () => {
        setPage(1);
        setLoading(true);
        try {
          await fetchFiles(1, true, text);
        } finally {
          setLoading(false);
        }
      }, 400);
    },
    [fetchFiles]
  );

  const handleClearSearch = useCallback(async () => {
    if (searchTimeoutRef.current) clearTimeout(searchTimeoutRef.current);
    setSearchQuery("");
    searchQueryRef.current = "";
    setPage(1);
    setLoading(true);
    try {
      await fetchFiles(1, true);
    } finally {
      setLoading(false);
    }
  }, [fetchFiles]);

  const handleFilePress = useCallback(
    (file: FileRecord) => {
      router.push({ pathname: "/(tabs)/file-detail", params: { id: String(file.id) } });
    },
    [router]
  );

  if (loading && files.length === 0) {
    return (
      <View style={styles.center}>
        <ActivityIndicator size="large" color={accent} />
      </View>
    );
  }

  if (error && files.length === 0) {
    return (
      <View style={styles.center}>
        <Ionicons name="cloud-offline-outline" size={48} color="#9ca3af" style={{ marginBottom: 12 }} />
        <Text style={styles.errorText}>{error}</Text>
        <Pressable style={styles.retryButton} onPress={handleRefresh}>
          <Text style={styles.retryText}>{t("common.retry")}</Text>
        </Pressable>
      </View>
    );
  }

  return (
    <View style={styles.container}>
      {/* Search bar */}
      <View style={styles.searchContainer}>
        <Ionicons name="search-outline" size={18} color="#9ca3af" style={styles.searchIcon} />
        <TextInput
          style={styles.searchInput}
          placeholder={t("files.search_placeholder")}
          placeholderTextColor="#9ca3af"
          value={searchQuery}
          onChangeText={handleSearch}
          autoCapitalize="none"
          autoCorrect={false}
          returnKeyType="search"
          accessibilityLabel={t("common.search")}
        />
        {searchQuery.length > 0 && (
          <Pressable
            onPress={handleClearSearch}
            style={styles.clearButton}
            accessibilityRole="button"
            accessibilityLabel={t("common.clear_search")}
          >
            <Ionicons name="close-circle" size={18} color="#9ca3af" />
          </Pressable>
        )}
      </View>
      <TribeNote about="list" />

      <FlatList
        style={styles.list}
        data={files}
        keyExtractor={(item) => String(item.id)}
        contentContainerStyle={styles.listContent}
        renderItem={({ item }) => <FileRow file={item} lang={lang} onPress={handleFilePress} />}
        refreshControl={
          <RefreshControl refreshing={refreshing} onRefresh={handleRefresh} />
        }
        onEndReached={handleLoadMore}
        onEndReachedThreshold={0.4}
        ListEmptyComponent={
          <View style={styles.emptyState}>
            <Ionicons name="folder-open-outline" size={48} color="#9ca3af" style={{ marginBottom: 12 }} />
            <Text style={styles.emptyText}>
              {searchQuery ? t("files.search_empty") : t("files.empty_title")}
            </Text>
            <Text style={styles.emptyHint}>
              {searchQuery ? t("files.search_empty_hint") : t("files.empty_hint")}
            </Text>
          </View>
        }
        ListFooterComponent={
          hasMore && files.length > 0 ? (
            <ActivityIndicator color={accent} style={{ marginVertical: 16 }} />
          ) : undefined
        }
      />
    </View>
  );
}

function FileRow({
  file,
  lang,
  onPress,
}: {
  file: FileRecord;
  lang: string;
  onPress: (file: FileRecord) => void;
}) {
  const { accent } = useColors();
  // Search results carry no processing status; they are indexed documents.
  const style = file.processing_status ? statusStyle(file.processing_status.status) : null;
  const label = style ? t(style.labelKey) : "";
  const title = file.document_title?.trim() || file.original_filename;
  const about = [file.sender, file.document_type].filter((part) => part && part.trim()).join(" · ");
  const meta = [file.created_at ? formatDate(file.created_at, lang) : "", file.file_size ? formatBytes(file.file_size) : ""]
    .filter(Boolean)
    .join(" · ");
  return (
    <Pressable
      style={({ pressed }) => [rowStyles.row, pressed && rowStyles.rowPressed]}
      onPress={() => onPress(file)}
      accessibilityRole="button"
      accessibilityLabel={[t("files.view_details", { filename: title }), about, label].filter(Boolean).join(", ")}
    >
      <Ionicons
        name={style?.icon ?? "document-text-outline"}
        size={22}
        color={style?.color ?? accent}
        style={rowStyles.icon}
      />
      <View style={rowStyles.info}>
        <Text style={rowStyles.filename} numberOfLines={1}>
          {title}
        </Text>
        {about ? (
          <Text style={rowStyles.about} numberOfLines={1}>
            {about}
          </Text>
        ) : null}
        {meta ? <Text style={rowStyles.meta}>{meta}</Text> : null}
      </View>
      <View style={rowStyles.right}>
        {style ? (
          <View style={[rowStyles.statusPill, { backgroundColor: style.background }]}>
            <Text style={[rowStyles.status, { color: style.color }]}>{label}</Text>
          </View>
        ) : null}
        <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
      </View>
    </Pressable>
  );
}

const useStyles = themed(({ accent }) => ({
  container: { flex: 1, backgroundColor: "#f9fafb" },
  list: { flex: 1 },
  listContent: { padding: 16, paddingTop: 0 },
  searchContainer: {
    flexDirection: "row",
    alignItems: "center",
    backgroundColor: "#fff",
    marginHorizontal: 16,
    marginVertical: 12,
    borderRadius: 10,
    paddingHorizontal: 12,
    borderWidth: 1,
    borderColor: "#e5e7eb",
    minHeight: 44,
  },
  searchIcon: { marginRight: 8 },
  searchInput: {
    flex: 1,
    fontSize: 15,
    color: "#111827",
    paddingVertical: 10,
  },
  clearButton: {
    padding: 4,
    minWidth: 44,
    minHeight: 44,
    alignItems: "center",
    justifyContent: "center",
  },
  center: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: "#f9fafb",
    padding: 24,
  },
  errorText: { color: "#374151", fontSize: 15, textAlign: "center", marginBottom: 16, lineHeight: 21 },
  retryButton: {
    backgroundColor: accent,
    borderRadius: 8,
    paddingHorizontal: 24,
    paddingVertical: 10,
  },
  retryText: { color: "#fff", fontWeight: "600" },
  emptyState: { alignItems: "center", paddingTop: 60 },
  emptyText: { fontSize: 16, color: "#374151", marginBottom: 8 },
  emptyHint: {
    fontSize: 13,
    color: "#6b7280",
    textAlign: "center",
    paddingHorizontal: 32,
  },
}));

const rowStyles = StyleSheet.create({
  row: {
    flexDirection: "row",
    alignItems: "center",
    backgroundColor: "#fff",
    borderRadius: 10,
    padding: 14,
    marginBottom: 10,
    shadowColor: "#000",
    shadowOpacity: 0.04,
    shadowOffset: { width: 0, height: 2 },
    shadowRadius: 4,
    elevation: 2,
  },
  rowPressed: { opacity: 0.7 },
  icon: { marginRight: 12 },
  info: { flex: 1 },
  filename: {
    fontSize: 14,
    fontWeight: "600",
    color: "#111827",
    marginBottom: 4,
  },
  about: { fontSize: 13, color: "#374151", marginBottom: 2 },
  meta: { fontSize: 12, color: "#6b7280" },
  right: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
  },
  statusPill: {
    borderRadius: 10,
    paddingHorizontal: 8,
    paddingVertical: 3,
  },
  status: {
    fontSize: 11,
    fontWeight: "600",
  },
});

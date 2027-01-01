/**
 * ProfileScreen – authenticated user profile and settings.
 */

import { Ionicons } from "@expo/vector-icons";
import * as Application from "expo-application";
import Constants from "expo-constants";
import * as Linking from "expo-linking";
import * as WebBrowser from "expo-web-browser";
import React, { useEffect, useState } from "react";
import {
  ActivityIndicator,
  Alert,
  Image,
  Modal,
  Pressable,
  ScrollView,
  Switch,
  Text,
  TextInput,
  View,
} from "react-native";
import { BrandMark } from "../components/BrandMark";
import { themed, useBrand } from "../context/BrandContext";
import { TribeSelector } from "../components/TribeChoice";
import { useAuth } from "../context/AuthContext";
import { useInterface } from "../context/InterfaceContext";
import { useLocale, getSupportedLanguages, t } from "../i18n";
import api from "../services/api";
import { sendTestError } from "../services/crashReporting";
import { userMessage } from "../utils/errors";
import { WEB_LINKS, webUrl } from "../utils/webLinks";

const DEFAULT_SERVER_URL = "https://app.docuelevate.org";

export default function ProfileScreen() {
  const styles = useStyles();
  const { name, logoUri, colors: { accent } } = useBrand();
  const { user, signOut, baseUrl } = useAuth();
  const { lang, setLang } = useLocale();
  const { name: interfaceName, switchable, choose } = useInterface();
  const [switching, setSwitching] = useState(false);
  /** Null until the server has answered. */
  const [aiAllowed, setAiAllowed] = useState<boolean | null>(null);
  const [savingAi, setSavingAi] = useState(false);

  const effectiveBaseUrl = baseUrl || DEFAULT_SERVER_URL;
  const appVersion = Application.nativeApplicationVersion ?? Constants.expoConfig?.version ?? "1.0.0";
  // The build number tells TestFlight builds apart (the version stays 1.0.0).
  const buildNumber = Application.nativeBuildVersion ?? "–";
  const languages = getSupportedLanguages();
  const [deleteModalVisible, setDeleteModalVisible] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [deleteConfirmation, setDeleteConfirmation] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState("");

  async function handleLanguageSelect(code: string) {
    await setLang(code);
    // Fire-and-forget: sync the choice to the server so it persists across
    // platforms (desktop web will reflect this preference too).
    api.setServerLanguage(code).catch(() => {
      // Network errors are non-critical – the local change is already applied.
    });
  }

  useEffect(() => {
    let active = true;
    api
      .getAiProfile()
      .then((profile) => {
        if (active && typeof profile.ai_processing_enabled === "boolean") setAiAllowed(profile.ai_processing_enabled);
      })
      .catch(() => undefined); // the switch stays hidden
    return () => {
      active = false;
    };
  }, [user?.owner_id]);

  async function handleAi(allowed: boolean) {
    setSavingAi(true);
    try {
      await api.setAiProcessing(allowed);
      setAiAllowed(allowed);
    } catch (err: unknown) {
      Alert.alert(t("common.error"), userMessage(err));
    } finally {
      setSavingAi(false);
    }
  }

  async function handleInterface(isNew: boolean) {
    setSwitching(true);
    try {
      await choose(isNew ? "next" : "classic");
    } catch (err: unknown) {
      Alert.alert(t("common.error"), userMessage(err));
    } finally {
      setSwitching(false);
    }
  }

  function handleSignOut() {
    Alert.alert(t("profile.sign_out_title"), t("profile.sign_out_msg"), [
      { text: t("common.cancel"), style: "cancel" },
      {
        text: t("profile.sign_out"),
        style: "destructive",
        onPress: signOut,
      },
    ]);
  }

  function handleDeleteAccount() {
    setDeleteError(""); setDeleteConfirmation(""); setDeleteModalVisible(true);
  }

  async function confirmDeleteAccount() {
    if (deleteConfirmation !== "DELETE MY ACCOUNT") return;
    setDeleting(true); setDeleteError("");
    try {
      await api.deleteAccount(deleteConfirmation);
      setDeleteModalVisible(false);
      await signOut();
      Alert.alert(t("profile.delete_account_title"), t("profile.delete_account_done"));
    } catch (err: unknown) {
      setDeleteError(userMessage(err, "profile.delete_account_failed"));
    } finally { setDeleting(false); }
  }

  function openPrivacyPolicy() {
    Linking.openURL(`${effectiveBaseUrl}/privacy`).catch(() => {
      Alert.alert(t("common.error"), t("profile.could_not_open", { page: t("profile.privacy_policy") }));
    });
  }

  function openTermsOfService() {
    Linking.openURL(`${effectiveBaseUrl}/terms`).catch(() => {
      Alert.alert(t("common.error"), t("profile.could_not_open", { page: t("profile.terms_of_service") }));
    });
  }

  function openImprint() {
    Linking.openURL(`${effectiveBaseUrl}/imprint`).catch(() => {
      Alert.alert(t("common.error"), t("profile.could_not_open", { page: t("profile.imprint") }));
    });
  }

  if (!user) {
    return (
      <View style={styles.center}>
        <Text style={styles.emptyText}>{t("profile.not_signed_in")}</Text>
      </View>
    );
  }

  return (
    <>
    <ScrollView style={styles.scroll} contentContainerStyle={styles.content}>
      {(name || logoUri) && (
        <View style={styles.brand}>
          <BrandMark color="#111827" />
        </View>
      )}

      {/* Avatar + name */}
      <View style={styles.profileCard}>
        {user.avatar_url ? (
          <Image
            source={{ uri: user.avatar_url }}
            style={styles.avatar}
            accessibilityIgnoresInvertColors
          />
        ) : (
          <View style={[styles.avatar, styles.avatarPlaceholder]}>
            <Text style={styles.avatarInitial}>
              {(user.display_name ?? user.owner_id).charAt(0).toUpperCase()}
            </Text>
          </View>
        )}
        <Text style={styles.displayName}>{user.display_name ?? user.owner_id}</Text>
        {user.email && <Text style={styles.email}>{user.email}</Text>}
        {user.is_admin && <Text style={styles.adminBadge}>{t("profile.admin")}</Text>}
      </View>

      {/* Server info */}
      <View style={styles.section}>
        <Text style={styles.sectionTitle}>{t("profile.connection")}</Text>
        <View style={styles.row}>
          <Text style={styles.rowLabel}>{t("profile.server")}</Text>
          <Text style={styles.rowValue} numberOfLines={1}>
            {effectiveBaseUrl}
          </Text>
        </View>
        <Pressable
          style={[styles.row, styles.advancedToggle]}
          onPress={() => setShowAdvanced((value) => !value)}
          accessibilityRole="button"
          accessibilityState={{ expanded: showAdvanced }}
          accessibilityLabel={t("profile.advanced")}
        >
          <Text style={styles.rowLabel}>{t("profile.advanced")}</Text>
          <Ionicons name={showAdvanced ? "chevron-up" : "chevron-down"} size={16} color="#9ca3af" />
        </Pressable>
        {showAdvanced && (
          <View style={styles.row}>
            <Text style={styles.rowLabel}>{t("profile.user_id")}</Text>
            <Text style={styles.rowValue} numberOfLines={1} selectable>
              {user.owner_id}
            </Text>
          </View>
        )}
      </View>

      {/* Setup and account pages live on the web */}
      <View style={styles.section}>
        <Text style={styles.sectionTitle}>{t("profile.on_the_web")}</Text>
        {WEB_LINKS.map((link) => (
          <Pressable
            key={link.key}
            style={styles.row}
            onPress={() => {
              const url = webUrl(effectiveBaseUrl, link.path);
              if (url) void WebBrowser.openBrowserAsync(url).catch(() => undefined);
            }}
            accessibilityRole="link"
            accessibilityLabel={t(`profile.web_${link.key}`)}
          >
            <Text style={styles.rowLabel}>{t(`profile.web_${link.key}`)}</Text>
            <Ionicons name="open-outline" size={16} color="#9ca3af" />
          </Pressable>
        ))}
      </View>

      {/* Settings */}
      <View style={styles.section}>
        <Text style={styles.sectionTitle}>{t("profile.settings")}</Text>
        <Text style={styles.settingLabel}>{t("profile.language")}</Text>
        <View style={styles.languageGrid}>
          {languages.map((l) => (
            <Pressable
              key={l.code}
              style={[
                styles.languageChip,
                lang === l.code && styles.languageChipActive,
              ]}
              onPress={() => handleLanguageSelect(l.code)}
              accessibilityRole="button"
              accessibilityLabel={l.label}
              accessibilityState={{ selected: lang === l.code }}
            >
              <Text
                style={[
                  styles.languageChipText,
                  lang === l.code && styles.languageChipTextActive,
                ]}
              >
                {l.label}
              </Text>
            </Pressable>
          ))}
        </View>
        <TribeSelector />
        {aiAllowed !== null && (
          <View style={styles.interfaceRow}>
            <View style={styles.interfaceText}>
              <Text style={styles.rowLabel}>{t("ai_consent.switch")}</Text>
              <Text style={styles.settingHint}>{t("ai_consent.switch_hint")}</Text>
            </View>
            <Switch
              value={aiAllowed}
              onValueChange={(value) => void handleAi(value)}
              disabled={savingAi}
              trackColor={{ true: accent }}
              accessibilityLabel={t("ai_consent.switch")}
            />
          </View>
        )}
        {switchable && (
          <View style={styles.interfaceRow}>
            <View style={styles.interfaceText}>
              <Text style={styles.rowLabel}>{t("next.interface")}</Text>
              <Text style={styles.settingHint}>{t("next.interface_text")}</Text>
            </View>
            <Switch
              value={interfaceName === "next"}
              onValueChange={(value) => void handleInterface(value)}
              disabled={switching}
              trackColor={{ true: accent }}
              accessibilityLabel={t("next.interface")}
            />
          </View>
        )}
      </View>

      {/* Legal & Privacy */}
      <View style={styles.section}>
        <Text style={styles.sectionTitle}>{t("profile.legal")}</Text>
        <Pressable
          style={styles.linkRow}
          onPress={openPrivacyPolicy}
          accessibilityRole="link"
          accessibilityLabel={t("profile.privacy_policy")}
        >
          <Text style={styles.linkText}>{t("profile.privacy_policy")}</Text>
          <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
        </Pressable>
        <Pressable
          style={styles.linkRow}
          onPress={openTermsOfService}
          accessibilityRole="link"
          accessibilityLabel={t("profile.terms_of_service")}
        >
          <Text style={styles.linkText}>{t("profile.terms_of_service")}</Text>
          <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
        </Pressable>
        <Pressable
          style={[styles.linkRow, styles.linkRowLast]}
          onPress={openImprint}
          accessibilityRole="link"
          accessibilityLabel={t("profile.imprint")}
        >
          <Text style={styles.linkText}>{t("profile.imprint")}</Text>
          <Ionicons name="chevron-forward" size={16} color="#9ca3af" />
        </Pressable>
      </View>

      {/* Sign out */}
      <View style={styles.section}>
        <Pressable
          style={styles.signOutButton}
          onPress={handleSignOut}
          accessibilityRole="button"
          accessibilityLabel={t("profile.sign_out")}
        >
          <Text style={styles.signOutText}>{t("profile.sign_out")}</Text>
        </Pressable>
      </View>

      {/* Account deletion – Apple Guideline 5.1.1(v) */}
      <View style={styles.section}>
        <Pressable
          style={styles.deleteAccountButton}
          onPress={handleDeleteAccount}
          accessibilityRole="button"
          accessibilityLabel={t("profile.delete_account")}
        >
          <Text style={styles.deleteAccountText}>{t("profile.delete_account")}</Text>
        </Pressable>
      </View>

      {/* App version; the app itself keeps its name, like "About" on the web */}
      <Text
        style={styles.versionText}
        onLongPress={process.env.EXPO_PUBLIC_SENTRY_DSN?.trim() ? sendTestError : undefined}
      >
        DocuElevate · {t("profile.version", { version: appVersion, build: buildNumber })}
      </Text>
    </ScrollView>
    <Modal visible={deleteModalVisible} transparent animationType="fade" onRequestClose={() => { if (!deleting) setDeleteModalVisible(false); }}>
      <View style={styles.modalBackdrop}><View style={styles.modalCard}>
        <Text style={styles.modalTitle}>{t("profile.delete_account_title")}</Text>
        <Text style={styles.modalText}>{t("profile.delete_account_msg")}</Text>
        <Text style={styles.confirmLabel}>{t("profile.delete_account_confirmation")}</Text>
        <TextInput style={styles.confirmInput} value={deleteConfirmation} onChangeText={setDeleteConfirmation} autoCapitalize="characters" autoCorrect={false} editable={!deleting} placeholder="DELETE MY ACCOUNT" accessibilityLabel={t("profile.delete_account_confirmation")} />
        {deleteError ? <Text style={styles.errorText}>{deleteError}</Text> : null}
        <Pressable style={[styles.deleteAccountButton, (deleting || deleteConfirmation !== "DELETE MY ACCOUNT") && styles.disabledButton]} disabled={deleting || deleteConfirmation !== "DELETE MY ACCOUNT"} onPress={confirmDeleteAccount}>{deleting ? <ActivityIndicator color="#dc2626" /> : <Text style={styles.deleteAccountText}>{t("profile.delete_account_confirm")}</Text>}</Pressable>
        <Pressable style={styles.cancelButton} disabled={deleting} onPress={() => setDeleteModalVisible(false)} accessibilityRole="button"><Text style={styles.cancelButtonText}>{t("common.cancel")}</Text></Pressable>
      </View></View>
    </Modal>
    </>
  );
}

const useStyles = themed(({ accent, accentTint }) => ({
  scroll: { flex: 1, backgroundColor: "#f9fafb" },
  content: { padding: 20, paddingBottom: 40 },
  center: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: "#f9fafb",
  },
  brand: { alignItems: "center", marginBottom: 16 },
  interfaceRow: { flexDirection: "row", alignItems: "center", gap: 16, minHeight: 60, marginTop: 16 },
  interfaceText: { flex: 1 },
  settingHint: { color: "#4b5563", fontSize: 14, lineHeight: 19, marginTop: 2 },
  emptyText: { color: "#6b7280", fontSize: 16 },
  profileCard: {
    alignItems: "center",
    backgroundColor: "#fff",
    borderRadius: 16,
    padding: 24,
    marginBottom: 20,
    shadowColor: "#000",
    shadowOpacity: 0.06,
    shadowOffset: { width: 0, height: 4 },
    shadowRadius: 12,
    elevation: 3,
  },
  avatar: {
    width: 80,
    height: 80,
    borderRadius: 40,
    marginBottom: 14,
  },
  avatarPlaceholder: {
    backgroundColor: accent,
    alignItems: "center",
    justifyContent: "center",
  },
  avatarInitial: {
    color: "#fff",
    fontSize: 32,
    fontWeight: "700",
  },
  displayName: {
    fontSize: 20,
    fontWeight: "700",
    color: "#111827",
    marginBottom: 4,
  },
  email: { fontSize: 14, color: "#6b7280", marginBottom: 6 },
  adminBadge: {
    backgroundColor: accentTint,
    color: accent,
    fontSize: 11,
    fontWeight: "700",
    paddingHorizontal: 10,
    paddingVertical: 3,
    borderRadius: 12,
    overflow: "hidden",
  },
  section: {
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
  sectionTitle: {
    fontSize: 13,
    fontWeight: "700",
    color: "#6b7280",
    textTransform: "uppercase",
    letterSpacing: 0.5,
    marginBottom: 12,
  },
  row: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingVertical: 8,
    borderBottomWidth: 1,
    borderBottomColor: "#f3f4f6",
  },
  advancedToggle: { minHeight: 44 },
  rowLabel: { fontSize: 14, color: "#374151" },
  rowValue: {
    fontSize: 14,
    color: "#6b7280",
    maxWidth: "60%",
    textAlign: "right",
  },
  linkRow: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingVertical: 12,
    borderBottomWidth: 1,
    borderBottomColor: "#f3f4f6",
    minHeight: 44,
  },
  linkRowLast: {
    borderBottomWidth: 0,
  },
  linkText: {
    fontSize: 15,
    color: accent,
  },
  signOutButton: {
    backgroundColor: "#fee2e2",
    borderRadius: 10,
    paddingVertical: 14,
    alignItems: "center",
    minHeight: 48,
  },
  signOutText: {
    color: "#dc2626",
    fontWeight: "700",
    fontSize: 15,
  },
  deleteAccountButton: {
    backgroundColor: "#ffffff",
    borderRadius: 10,
    borderWidth: 1,
    borderColor: "#dc2626",
    paddingVertical: 14,
    alignItems: "center",
    minHeight: 48,
  },
  deleteAccountText: {
    color: "#dc2626",
    fontWeight: "600",
    fontSize: 14,
  },
  disabledButton: { opacity: 0.5 },
  modalBackdrop: { flex: 1, backgroundColor: "rgba(0,0,0,0.45)", justifyContent: "center", padding: 24 },
  modalCard: { backgroundColor: "#fff", borderRadius: 14, padding: 20 },
  modalTitle: { fontSize: 20, fontWeight: "700", color: "#111827", marginBottom: 10 },
  modalText: { color: "#374151", lineHeight: 20, marginBottom: 14 },
  confirmLabel: { color: "#111827", fontWeight: "600", marginBottom: 8 },
  confirmInput: { borderWidth: 1, borderColor: "#d1d5db", borderRadius: 8, padding: 12, marginBottom: 8, minHeight: 48 },
  errorText: { color: "#b91c1c", marginBottom: 10 },
  cancelButton: { alignItems: "center", padding: 14, marginTop: 4, minHeight: 48 },
  cancelButtonText: { color: accent, fontSize: 15, fontWeight: "600" },
  versionText: {
    fontSize: 12,
    color: "#9ca3af",
    textAlign: "center",
    marginTop: 8,
  },
  settingLabel: {
    fontSize: 14,
    color: "#374151",
    fontWeight: "500",
    marginBottom: 10,
  },
  languageGrid: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 8,
  },
  languageChip: {
    paddingHorizontal: 14,
    paddingVertical: 8,
    borderRadius: 20,
    backgroundColor: "#f3f4f6",
    borderWidth: 1,
    borderColor: "#e5e7eb",
    minHeight: 36,
    justifyContent: "center",
  },
  languageChipActive: {
    backgroundColor: accentTint,
    borderColor: accent,
  },
  languageChipText: {
    fontSize: 13,
    color: "#6b7280",
    fontWeight: "500",
  },
  languageChipTextActive: {
    color: accent,
    fontWeight: "700",
  },
}));

/**
 * LoginScreen – server URL entry, SSO sign-in, and QR code login.
 *
 * Renders a server URL input, a "Sign in with SSO" button that opens the
 * DocuElevate web login page in the system browser, and a "Scan QR Code"
 * button that opens the device camera to scan a QR code generated from the
 * web interface.  On success the AuthContext stores the API token and
 * navigates to the main app.
 */

import { Ionicons } from "@expo/vector-icons";
import * as Linking from "expo-linking";
import { useRouter } from "expo-router";
import React, { useState } from "react";
import {
  ActivityIndicator,
  Alert,
  Image,
  KeyboardAvoidingView,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";
import { useAuth } from "../context/AuthContext";
import { useLocale, t } from "../i18n";
import api from "../services/api";
import { AuthCancelledError } from "../services/mobileAuth";
import { ApiError, isNetworkError, userMessage } from "../utils/errors";

/**
 * Message for a failed sign-in.  Preflight errors from mobileAuth already
 * explain what to do; API and network errors are mapped to friendly text.
 */
function signInErrorMessage(err: unknown): string {
  if (err instanceof ApiError || isNetworkError(err)) return userMessage(err, "login.sign_in_failed");
  if (err instanceof Error && err.message) return err.message;
  return t("login.sign_in_failed");
}

const DEFAULT_SERVER_URL = "https://app.docuelevate.org";

export default function LoginScreen() {
  const { signIn } = useAuth();
  const router = useRouter();
  // Start with the last server used on this device, otherwise the hosted service.
  const [serverUrl, setServerUrl] = useState(() => api.getBaseUrl() || DEFAULT_SERVER_URL);
  // Most people use the hosted service; the URL field is only for self-hosters.
  const [showServerField, setShowServerField] = useState(
    () => !!api.getBaseUrl() && api.getBaseUrl() !== DEFAULT_SERVER_URL
  );
  const [loading, setLoading] = useState(false);
  // Subscribe to language changes so translated strings re-render.
  useLocale();

  function validatedServerUrl(): string | null {
    const value = serverUrl.trim();
    try {
      const parsed = new URL(value);
      if (parsed.protocol !== "https:" || !parsed.hostname) return null;
      return parsed.origin;
    } catch {
      return null;
    }
  }

  async function handleSignIn() {
    if (!serverUrl.trim()) {
      Alert.alert(t("login.server_url_required"), t("login.server_url_required_msg"));
      return;
    }
    const url = validatedServerUrl();
    if (!url) {
      Alert.alert(t("login.invalid_url"), t("login.https_only_msg"));
      return;
    }

    setLoading(true);
    try {
      await signIn(url);
    } catch (err: unknown) {
      // Closing the sign-in browser is the user's choice; no error dialog.
      if (err instanceof AuthCancelledError) return;
      Alert.alert(t("login.sign_in_failed"), signInErrorMessage(err));
    } finally {
      setLoading(false);
    }
  }

  return (
    <KeyboardAvoidingView
      style={styles.container}
      behavior={Platform.OS === "ios" ? "padding" : undefined}
    >
      <ScrollView
        contentContainerStyle={styles.scrollContent}
        keyboardShouldPersistTaps="handled"
        showsVerticalScrollIndicator={false}
      >
      <View style={styles.card}>
        <View style={styles.logoContainer}>
          <Image
            source={require("../../assets/logo.png")}
            style={styles.logoImage}
            resizeMode="contain"
            accessibilityLabel="DocuElevate logo"
          />
          <Text style={styles.logoText}>DocuElevate</Text>
        </View>
        <Text style={styles.tagline}>{t("welcome.tagline")}</Text>

        {showServerField ? (
          <>
        <Text style={styles.label}>{t("login.server_url")}</Text>
        <TextInput
          style={styles.input}
          placeholder={t("login.server_url_placeholder")}
          placeholderTextColor="#9ca3af"
          value={serverUrl}
          onChangeText={setServerUrl}
          autoCapitalize="none"
          autoCorrect={false}
          keyboardType="url"
          returnKeyType="go"
          onSubmitEditing={handleSignIn}
          accessibilityLabel={t("login.server_url")}
        />
          </>
        ) : (
          <Pressable
            style={styles.serverToggle}
            onPress={() => setShowServerField(true)}
            accessibilityRole="button"
            accessibilityLabel={t("login.own_server")}
          >
            <Ionicons name="server-outline" size={16} color="#6b7280" />
            <Text style={styles.serverToggleText}>{t("login.own_server")}</Text>
          </Pressable>
        )}

        <Pressable
          style={[styles.button, loading && styles.buttonDisabled]}
          onPress={handleSignIn}
          disabled={loading}
          accessibilityRole="button"
          accessibilityLabel={t("login.sign_in_sso")}
        >
          {loading ? (
            <ActivityIndicator color="#fff" />
          ) : (
            <Text style={styles.buttonText}>{t("login.sign_in_sso")}</Text>
          )}
        </Pressable>

        <View style={styles.dividerRow}>
          <View style={styles.dividerLine} />
          <Text style={styles.dividerText}>{t("login.or")}</Text>
          <View style={styles.dividerLine} />
        </View>

        <Pressable
          style={styles.qrButton}
          onPress={() => {
            const url = validatedServerUrl();
            if (!url) {
              Alert.alert(t("login.invalid_url"), t("login.https_only_msg"));
              return;
            }
            void api.init(url).then(() => router.push("/(auth)/qr-scanner"));
          }}
          disabled={loading}
          accessibilityRole="button"
          accessibilityLabel={t("login.scan_qr")}
        >
          <Ionicons name="qr-code-outline" size={20} color="#1e40af" style={styles.qrIcon} />
          <Text style={styles.qrButtonText}>{t("login.scan_qr")}</Text>
        </Pressable>

        <Text style={styles.hint}>{t("login.hint")}</Text>

        <Pressable
          onPress={() => router.push("/(auth)/signup")}
          accessibilityRole="button"
          style={styles.backLink}
        ><Text style={styles.backLinkText}>{t("login.create_account")}</Text></Pressable>

        <Pressable
          onPress={() => router.back()}
          accessibilityRole="button"
          accessibilityLabel={t("login.back")}
          style={styles.backLink}
        >
          <Text style={styles.backLinkText}>{t("login.back")}</Text>
        </Pressable>

        {/* Legal links – accessible pre-login for GDPR / Apple compliance */}
        <View style={styles.legalLinks}>
          <Pressable
            onPress={() => {
              const base = serverUrl.trim() || DEFAULT_SERVER_URL;
              Linking.openURL(`${base.replace(/\/$/, "")}/privacy`);
            }}
            accessibilityRole="link"
            accessibilityLabel={t("legal.privacy_policy")}
            style={styles.legalLinkButton}
          >
            <Text style={styles.legalLinkText}>{t("legal.privacy_policy")}</Text>
          </Pressable>
          <Text style={styles.legalSeparator}>·</Text>
          <Pressable
            onPress={() => {
              const base = serverUrl.trim() || DEFAULT_SERVER_URL;
              Linking.openURL(`${base.replace(/\/$/, "")}/terms`);
            }}
            accessibilityRole="link"
            accessibilityLabel={t("legal.terms")}
            style={styles.legalLinkButton}
          >
            <Text style={styles.legalLinkText}>{t("legal.terms")}</Text>
          </Pressable>
          <Text style={styles.legalSeparator}>·</Text>
          <Pressable
            onPress={() => {
              const base = serverUrl.trim() || DEFAULT_SERVER_URL;
              Linking.openURL(`${base.replace(/\/$/, "")}/imprint`);
            }}
            accessibilityRole="link"
            accessibilityLabel={t("legal.imprint")}
            style={styles.legalLinkButton}
          >
            <Text style={styles.legalLinkText}>{t("legal.imprint")}</Text>
          </Pressable>
        </View>
      </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const styles = StyleSheet.create({
  container: {
    flex: 1,
    backgroundColor: "#f3f4f6",
  },
  scrollContent: {
    flexGrow: 1,
    justifyContent: "center",
    padding: 24,
    paddingTop: 64,
  },
  card: {
    backgroundColor: "#ffffff",
    borderRadius: 16,
    padding: 28,
    shadowColor: "#000",
    shadowOpacity: 0.08,
    shadowOffset: { width: 0, height: 4 },
    shadowRadius: 12,
    elevation: 4,
  },
  logoContainer: {
    alignItems: "center",
    marginBottom: 4,
  },
  logoImage: {
    width: 80,
    height: 80,
    marginBottom: 10,
  },
  logoText: {
    fontSize: 28,
    fontWeight: "700",
    color: "#1e40af",
    textAlign: "center",
  },
  tagline: {
    fontSize: 14,
    color: "#6b7280",
    textAlign: "center",
    marginBottom: 32,
  },
  serverToggle: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 6,
    minHeight: 44,
    marginBottom: 12,
  },
  serverToggleText: { fontSize: 14, color: "#6b7280" },
  label: {
    fontSize: 14,
    fontWeight: "600",
    color: "#374151",
    marginBottom: 6,
  },
  input: {
    borderWidth: 1,
    borderColor: "#d1d5db",
    borderRadius: 8,
    paddingHorizontal: 12,
    paddingVertical: 12,
    fontSize: 15,
    color: "#111827",
    marginBottom: 20,
    backgroundColor: "#f9fafb",
  },
  button: {
    backgroundColor: "#1e40af",
    borderRadius: 8,
    paddingVertical: 14,
    alignItems: "center",
    justifyContent: "center",
    minHeight: 48,
  },
  buttonDisabled: {
    opacity: 0.6,
  },
  buttonText: {
    color: "#ffffff",
    fontSize: 16,
    fontWeight: "600",
  },
  dividerRow: {
    flexDirection: "row",
    alignItems: "center",
    marginVertical: 16,
  },
  dividerLine: {
    flex: 1,
    height: 1,
    backgroundColor: "#e5e7eb",
  },
  dividerText: {
    marginHorizontal: 12,
    fontSize: 12,
    color: "#9ca3af",
  },
  qrIcon: { marginRight: 8 },
  qrButton: {
    flexDirection: "row",
    borderWidth: 1,
    borderColor: "#1e40af",
    borderRadius: 8,
    paddingVertical: 14,
    alignItems: "center",
    justifyContent: "center",
    minHeight: 48,
    backgroundColor: "#eff6ff",
  },
  qrButtonText: {
    color: "#1e40af",
    fontSize: 15,
    fontWeight: "600",
  },
  hint: {
    marginTop: 16,
    fontSize: 12,
    color: "#9ca3af",
    textAlign: "center",
  },
  backLink: {
    marginTop: 20,
    alignItems: "center",
    minHeight: 44,
    justifyContent: "center",
  },
  backLinkText: {
    fontSize: 13,
    color: "#6b7280",
  },
  legalLinks: {
    flexDirection: "row",
    justifyContent: "center",
    alignItems: "center",
    marginTop: 16,
    flexWrap: "wrap",
  },
  legalLinkButton: {
    minHeight: 44,
    justifyContent: "center",
    paddingHorizontal: 4,
  },
  legalLinkText: {
    fontSize: 12,
    color: "#9ca3af",
    textDecorationLine: "underline",
  },
  legalSeparator: {
    fontSize: 12,
    color: "#d1d5db",
    marginHorizontal: 4,
  },
});

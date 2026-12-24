/**
 * SignupScreen – create a local account on a DocuElevate server.
 *
 * Loads the server's sign-up capabilities (local sign-up enabled, email
 * configured, current legal versions) before the form can be submitted, and
 * records explicit consent with those versions.
 */

import * as Linking from "expo-linking";
import { useRouter } from "expo-router";
import React, { useEffect, useState } from "react";
import { Alert, KeyboardAvoidingView, Platform, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { ChoiceRow, ErrorBox, LabeledInput, LinkButton, PrimaryButton, colors } from "../components/FormControls";
import { useLocale, t } from "../i18n";
import api, { AuthCapabilities } from "../services/api";
import { userMessage } from "../utils/errors";

export default function SignupScreen() {
  useLocale();
  const router = useRouter();
  const [serverUrl, setServerUrl] = useState("https://app.docuelevate.org");
  const [email, setEmail] = useState("");
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [pending, setPending] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [capabilities, setCapabilities] = useState<AuthCapabilities | null>(null);

  useEffect(() => {
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const url = new URL(serverUrl.trim());
        if (url.protocol !== "https:") throw new Error("HTTPS required");
        const result = await api.authCapabilities(url.origin);
        if (active) {
          setCapabilities(result);
          setError("");
        }
      } catch {
        if (active) setError(t("signup.capabilities_failed"));
      }
    }, 400);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [serverUrl]);

  const submit = async () => {
    if (
      !capabilities?.local_signup ||
      !capabilities.smtp_configured ||
      !accepted ||
      password !== confirm ||
      password.length < 8 ||
      (capabilities.invite_code_required && !inviteCode.trim())
    ) {
      setError(t("signup.invalid"));
      return;
    }
    try {
      const url = new URL(serverUrl.trim());
      if (url.protocol !== "https:") throw new Error("HTTPS required");
      await api.init(url.origin);
      setLoading(true);
      const result = await api.signup({
        email,
        username,
        display_name: displayName || undefined,
        password,
        password_confirm: confirm,
        accept_terms: true,
        accept_privacy: true,
        terms_version: capabilities.terms_version,
        privacy_version: capabilities.privacy_version,
        ...(capabilities.invite_code_required && { invite_code: inviteCode.trim() }),
      });
      if (result.email_verification_required) setPending(true);
      else router.replace("/(auth)/login");
    } catch (e) {
      setError(userMessage(e, "signup.failed"));
    } finally {
      setLoading(false);
    }
  };

  const resend = async () => {
    try {
      await api.resendVerification(email);
      Alert.alert(t("signup.resend_done"));
    } catch (e) {
      Alert.alert(t("signup.failed"), userMessage(e, "signup.failed"));
    }
  };

  if (pending) {
    return (
      <SafeAreaView style={styles.safe}>
        <View style={styles.center}>
          <Text style={styles.title}>{t("signup.verify_title")}</Text>
          <Text style={styles.text}>{t("signup.verify_msg", { email })}</Text>
          <PrimaryButton title={t("signup.resend")} onPress={() => void resend()} />
          <LinkButton title={t("signup.back_login")} onPress={() => router.replace("/(auth)/login")} />
        </View>
      </SafeAreaView>
    );
  }

  const signupUnavailable = capabilities && !capabilities.local_signup;

  return (
    <SafeAreaView style={styles.safe}>
      <KeyboardAvoidingView style={styles.flex} behavior={Platform.OS === "ios" ? "padding" : undefined}>
        <ScrollView contentContainerStyle={styles.container} keyboardShouldPersistTaps="handled">
          <Text style={styles.title}>{t("signup.title")}</Text>
          <LabeledInput
            label={t("login.server_url")}
            value={serverUrl}
            onChangeText={(value) => {
              setServerUrl(value);
              // A different server may have different signup capabilities and terms.
              setCapabilities(null);
              setAccepted(false);
            }}
            placeholder="https://…"
            autoCapitalize="none"
            autoCorrect={false}
            keyboardType="url"
          />
          {signupUnavailable ? (
            <ErrorBox message={t(capabilities.smtp_configured ? "signup.disabled" : "signup.smtp_unavailable")} />
          ) : null}
          {capabilities?.invite_code_required ? (
            <View style={styles.code}>
              <LabeledInput
                label={t("signup.invite_code")}
                value={inviteCode}
                onChangeText={setInviteCode}
                autoCapitalize="none"
                autoCorrect={false}
              />
              <Text style={styles.hint}>{t("signup.invite_code_hint")}</Text>
            </View>
          ) : null}
          <LabeledInput
            label={t("signup.email")}
            value={email}
            onChangeText={setEmail}
            keyboardType="email-address"
            autoCapitalize="none"
            autoComplete="email"
            textContentType="emailAddress"
          />
          <LabeledInput
            label={t("signup.username")}
            value={username}
            onChangeText={setUsername}
            autoCapitalize="none"
            autoCorrect={false}
            textContentType="username"
          />
          <LabeledInput label={t("signup.display_name")} value={displayName} onChangeText={setDisplayName} />
          <LabeledInput
            label={t("signup.password")}
            value={password}
            onChangeText={setPassword}
            secureTextEntry
            textContentType="newPassword"
          />
          <LabeledInput
            label={t("signup.confirm")}
            value={confirm}
            onChangeText={setConfirm}
            secureTextEntry
            textContentType="newPassword"
          />
          <ChoiceRow label={t("signup.consent")} checked={accepted} onPress={() => setAccepted(!accepted)} />
          {capabilities ? (
            <View style={styles.legalRow}>
              <LinkButton
                title={t("legal.terms")}
                onPress={() => void Linking.openURL(new URL(capabilities.terms_url, serverUrl).toString())}
              />
              <LinkButton
                title={t("legal.privacy_policy")}
                onPress={() => void Linking.openURL(new URL(capabilities.privacy_url, serverUrl).toString())}
              />
            </View>
          ) : null}
          <ErrorBox message={error} />
          <PrimaryButton
            title={t("signup.submit")}
            onPress={() => void submit()}
            loading={loading}
            disabled={!capabilities?.local_signup || !capabilities.smtp_configured || !accepted}
          />
          <LinkButton title={t("signup.back_login")} onPress={() => router.back()} />
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.background },
  flex: { flex: 1 },
  container: { padding: 24, gap: 14 },
  center: { flex: 1, padding: 24, justifyContent: "center", gap: 16 },
  title: { fontSize: 28, fontWeight: "700", color: colors.text, marginBottom: 4 },
  text: { fontSize: 16, lineHeight: 23, color: "#374151" },
  code: { gap: 6 },
  hint: { fontSize: 14, lineHeight: 20, color: colors.textMuted },
  legalRow: { flexDirection: "row", justifyContent: "center", gap: 8 },
});

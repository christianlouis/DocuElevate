/**
 * OnboardingScreen – first-run account setup after sign-in.
 *
 * Collects the display name, contact email, personal or shared space, the
 * optional "local storage only" choice and explicit legal consent, then marks
 * onboarding as complete on the server.  Whoever signed in with the wrong
 * account can leave without completing anything.
 */

import * as Linking from "expo-linking";
import { useRouter } from "expo-router";
import React, { useEffect, useState } from "react";
import { KeyboardAvoidingView, Platform, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { ChoiceRow, ErrorBox, LabeledInput, LinkButton, PrimaryButton, colors } from "../components/FormControls";
import { useAuth } from "../context/AuthContext";
import { useInterface } from "../context/InterfaceContext";
import { t, useLocale } from "../i18n";
import api, { AuthCapabilities } from "../services/api";
import { userMessage } from "../utils/errors";

/** "free" → "Free", "google_drive" → "Google drive": readable server identifiers. */
function readable(value: string): string {
  const spaced = value.replace(/[_-]+/g, " ").trim();
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export default function OnboardingScreen() {
  useLocale();
  const router = useRouter();
  const { user, signOut } = useAuth();
  const { home } = useInterface();
  const [name, setName] = useState(user?.display_name || "");
  const [email, setEmail] = useState(user?.email || "");
  const [spaceMode, setSpaceMode] = useState<"personal" | "shared">("personal");
  const [spaceName, setSpaceName] = useState("");
  const [currentPlan, setCurrentPlan] = useState("free");
  const [destination, setDestination] = useState<string | null>(null);
  const [localOnly, setLocalOnly] = useState(false);
  const [accepted, setAccepted] = useState(false);
  /** Name of the Tribe that invited this person; then only the consent is asked (#1597). */
  const [invitedTo, setInvitedTo] = useState<string | null>(null);
  const [capabilities, setCapabilities] = useState<AuthCapabilities | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    Promise.all([api.authCapabilities(), api.onboardingStatus()])
      .then(([value, status]) => {
        if (active) {
          setCapabilities(value);
          setInvitedTo(status.invited_to || null);
          setCurrentPlan(status.profile?.subscription_tier || "free");
          setDestination(status.profile?.preferred_destination || null);
        }
      })
      .catch(() => {
        if (active) setError(t("signup.capabilities_failed"));
      });
    return () => {
      active = false;
    };
  }, []);

  async function finish() {
    if (!capabilities || !accepted || (spaceMode === "shared" && !spaceName.trim())) return;
    setSaving(true);
    setError("");
    try {
      if (!invitedTo) {
        await api.saveOnboardingProfile({
          display_name: name || undefined,
          contact_email: email || undefined,
          space_mode: spaceMode,
          tribe_name: spaceMode === "shared" ? spaceName.trim() : undefined,
        });
        if (currentPlan === "free") await api.saveOnboardingPlan();
        if (localOnly) await api.saveOnboardingStorage();
      }
      await api.completeOnboarding({
        accept_terms: true,
        accept_privacy: true,
        terms_version: capabilities.terms_version,
        privacy_version: capabilities.privacy_version,
      });
      router.replace(home);
    } catch (e) {
      setError(userMessage(e, "onboarding.failed"));
    } finally {
      setSaving(false);
    }
  }

  // The route guard shows the sign-in screens as soon as the session is gone.
  function changeAccount() {
    if (!saving) void signOut();
  }

  const account = user?.email || user?.display_name;
  const openOnServer = (path: string) => void Linking.openURL(new URL(path, api.getBaseUrl()).toString());
  const canFinish = !!capabilities && accepted && !(spaceMode === "shared" && !spaceName.trim());

  return (
    <SafeAreaView style={styles.safe}>
      <KeyboardAvoidingView style={styles.flex} behavior={Platform.OS === "ios" ? "padding" : undefined}>
        <ScrollView contentContainerStyle={styles.container} keyboardShouldPersistTaps="handled">
          <View style={styles.account}>
            {!!account && <Text style={styles.note}>{t("onboarding.signed_in_as", { account })}</Text>}
            <View style={styles.accountLink}>
              <LinkButton title={t("onboarding.change_account")} onPress={changeAccount} />
            </View>
          </View>
          <Text style={styles.title}>{t("onboarding.title")}</Text>
          <Text style={styles.text}>
            {invitedTo ? t("onboarding.invited_intro", { tribe: invitedTo }) : t("onboarding.intro")}
          </Text>

          {!invitedTo && (
            <>
              <View style={styles.card}>
                <LabeledInput label={t("onboarding.name")} value={name} onChangeText={setName} textContentType="name" />
                <LabeledInput
                  label={t("onboarding.email")}
                  value={email}
                  onChangeText={setEmail}
                  keyboardType="email-address"
                  autoCapitalize="none"
                  textContentType="emailAddress"
                />
              </View>

              <View style={styles.card}>
                <Text style={styles.sectionTitle}>{t("onboarding.space")}</Text>
                <View accessibilityRole="radiogroup">
                  {(["personal", "shared"] as const).map((mode) => (
                    <ChoiceRow
                      key={mode}
                      kind="radio"
                      label={t(`onboarding.${mode}`)}
                      checked={spaceMode === mode}
                      onPress={() => setSpaceMode(mode)}
                    />
                  ))}
                </View>
                {spaceMode === "shared" && (
                  <LabeledInput label={t("onboarding.space_name")} value={spaceName} onChangeText={setSpaceName} />
                )}
              </View>

              <View style={styles.card}>
                <Text style={styles.note}>{t("onboarding.current_plan", { plan: readable(currentPlan) })}</Text>
                <Text style={styles.note}>
                  {destination && !localOnly
                    ? t("onboarding.current_destination", { destination: readable(destination) })
                    : t("onboarding.cloud_optional")}
                </Text>
                {destination && (
                  <ChoiceRow label={t("onboarding.local_only")} checked={localOnly} onPress={() => setLocalOnly(!localOnly)} />
                )}
                <LinkButton title={t("onboarding.configure_cloud")} onPress={() => openOnServer("/integrations")} />
              </View>
            </>
          )}

          <ChoiceRow label={t("signup.consent")} checked={accepted} onPress={() => setAccepted(!accepted)} />
          {capabilities && (
            <View style={styles.legalRow}>
              <LinkButton title={t("legal.terms")} onPress={() => openOnServer(capabilities.terms_url)} />
              <LinkButton title={t("legal.privacy_policy")} onPress={() => openOnServer(capabilities.privacy_url)} />
            </View>
          )}
          <ErrorBox message={error} />
          <PrimaryButton
            title={t("onboarding.finish")}
            onPress={() => void finish()}
            loading={saving}
            disabled={!canFinish}
          />
        </ScrollView>
      </KeyboardAvoidingView>
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.background },
  flex: { flex: 1 },
  container: { flexGrow: 1, padding: 24, gap: 16 },
  account: { alignItems: "flex-start" },
  accountLink: { marginLeft: -8 },
  title: { fontSize: 28, fontWeight: "700", color: colors.text },
  text: { fontSize: 16, lineHeight: 23, color: "#374151" },
  card: { backgroundColor: "#ffffff", borderRadius: 12, padding: 16, gap: 12 },
  sectionTitle: { fontSize: 15, fontWeight: "600", color: colors.text },
  note: { fontSize: 14, lineHeight: 20, color: colors.textMuted },
  legalRow: { flexDirection: "row", justifyContent: "center", gap: 8 },
});

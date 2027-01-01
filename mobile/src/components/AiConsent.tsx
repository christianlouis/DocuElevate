/**
 * AiConsent – asks once, before the first document, whether outside AI services may read the documents.
 *
 * Nothing is chosen in advance, and both answers lead into the app.  The answer belongs to the account, so it also
 * holds on the web and can be changed in the profile at any time.
 */

import { Ionicons } from "@expo/vector-icons";
import * as WebBrowser from "expo-web-browser";
import React, { useEffect, useState } from "react";
import { Modal, ScrollView, StyleSheet, Text, View } from "react-native";
import { SafeAreaProvider, SafeAreaView } from "react-native-safe-area-context";
import { useAuth } from "../context/AuthContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { aiServices, consentOpen } from "../utils/aiConsent";
import { userMessage } from "../utils/errors";
import { ErrorBox, LinkButton, PrimaryButton, colors } from "./FormControls";

export default function AiConsent(): React.ReactElement | null {
  const { lang } = useLocale();
  const { user } = useAuth();
  const [question, setQuestion] = useState<{ owner: string; services: string[] } | null>(null);
  const [saving, setSaving] = useState<"yes" | "no" | null>(null);
  const [error, setError] = useState("");
  const owner = user?.owner_id;

  useEffect(() => {
    let active = true;
    if (!owner) return;
    Promise.all([api.getAiProfile(), api.getDataProcessors(lang)])
      .then(([profile, processors]) => {
        if (active) setQuestion({ owner, services: consentOpen(profile) ? aiServices(processors) : [] });
      })
      // Without a connection nothing can be uploaded either; the next start asks again.
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, [owner, lang]);

  async function answer(allowed: boolean) {
    setSaving(allowed ? "yes" : "no");
    setError("");
    try {
      await api.setAiProcessing(allowed);
      setQuestion(null);
    } catch (e) {
      setError(userMessage(e));
    } finally {
      setSaving(null);
    }
  }

  // After a change of account the old question must not wait for the answer about the new one.
  const services = question && question.owner === owner ? question.services : [];
  if (!services.length) return null;
  return (
    <Modal visible animationType="slide" onRequestClose={() => undefined}>
      <SafeAreaProvider>
        <SafeAreaView style={styles.safe}>
          <ScrollView contentContainerStyle={styles.container}>
            <Ionicons name="sparkles-outline" size={40} color={colors.textMuted} />
            <Text style={styles.title} accessibilityRole="header">
              {t("ai_consent.title")}
            </Text>
            <Text style={styles.text}>{t("ai_consent.what")}</Text>
            <View style={styles.card}>
              <Text style={styles.label}>{t("ai_consent.who")}</Text>
              {services.map((name) => (
                <Text key={name} style={styles.service}>
                  • {name}
                </Text>
              ))}
            </View>
            <Text style={styles.text}>{t("ai_consent.without")}</Text>
            <Text style={styles.note}>{t("ai_consent.change")}</Text>
            <ErrorBox message={error} />
            <PrimaryButton
              title={t("ai_consent.allow")}
              onPress={() => void answer(true)}
              loading={saving === "yes"}
              disabled={saving !== null}
            />
            <PrimaryButton
              title={t("ai_consent.decline")}
              onPress={() => void answer(false)}
              loading={saving === "no"}
              disabled={saving !== null}
            />
            <LinkButton
              title={t("ai_consent.more")}
              onPress={() => void WebBrowser.openBrowserAsync(`${api.getBaseUrl()}/data-processors`).catch(() => undefined)}
            />
          </ScrollView>
        </SafeAreaView>
      </SafeAreaProvider>
    </Modal>
  );
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.background },
  container: { flexGrow: 1, justifyContent: "center", padding: 24, gap: 16, width: "100%", maxWidth: 640, alignSelf: "center" },
  title: { fontSize: 28, lineHeight: 34, fontWeight: "700", color: colors.text },
  text: { fontSize: 17, lineHeight: 25, color: colors.text },
  card: { borderWidth: 1, borderColor: colors.border, borderRadius: 15, padding: 16, gap: 6 },
  label: { fontSize: 15, fontWeight: "600", color: colors.textMuted },
  service: { fontSize: 17, lineHeight: 24, color: colors.text },
  note: { fontSize: 15, lineHeight: 21, color: colors.textMuted },
});

/** The running contracts: what they cost and until when to cancel (#2146). Changing them happens on the web. */

import { Ionicons } from "@expo/vector-icons";
import * as WebBrowser from "expo-web-browser";
import React from "react";
import { FlatList, Pressable, Text, View } from "react-native";
import { useAuth } from "../context/AuthContext";
import { themed, useColors } from "../context/BrandContext";
import { t, useLocale } from "../i18n";
import api from "../services/api";
import { shownDay, shownPrice, sortContracts } from "../utils/due";
import { webUrl } from "../utils/webLinks";
import type { ContractRow } from "./types";
import { Button, counted, guarded, LoadError, Loading, useScreenData } from "./ui";

const PERIODS = ["month", "quarter", "half_year", "year"];
const load = () => api.getContracts();

function localToday(): string {
  const now = new Date();
  return [now.getFullYear(), now.getMonth() + 1, now.getDate()].map((part) => String(part).padStart(2, "0")).join("-");
}

function ContractsScreen() {
  const styles = useStyles();
  const { next: palette } = useColors();
  const { baseUrl } = useAuth();
  const { lang } = useLocale();
  const { data, error, reload } = useScreenData(load);

  function openWeb(path: string) {
    const url = webUrl(baseUrl, path);
    if (url) void WebBrowser.openBrowserAsync(url).then(() => reload(), () => undefined);
  }

  function priceOf({ price_cents: cents, currency, period }: ContractRow): string {
    if (cents === null) return "";
    const amount = shownPrice(cents, currency, lang);
    return period && PERIODS.includes(period) ? t(`next.period_${period}`, { amount }) : amount;
  }

  if (!data) return error ? <LoadError message={error} onRetry={() => void reload()} /> : <Loading />;
  const today = localToday();
  const costs = data.contracts.filter((one) => !one.income);
  return (
    <FlatList
      style={styles.screen}
      contentContainerStyle={styles.content}
      data={sortContracts(costs, today)}
      keyExtractor={(one) => String(one.id)}
      ListHeaderComponent={
        <View style={styles.head}>
          <Text style={styles.heading} accessibilityRole="header">
            {t("next.contracts")}
          </Text>
          <Text style={styles.text}>{costs.length ? counted("next.contracts_count", costs.length) : t("next.contracts_none")}</Text>
          {!!data.monthly_total_cents && (
            <Text style={styles.total}>{t("next.contracts_month", { amount: shownPrice(data.monthly_total_cents, "EUR", lang) })}</Text>
          )}
          {error && <Text style={styles.error}>{error}</Text>}
        </View>
      }
      ListFooterComponent={
        <View style={styles.foot}>
          <Button title={t("next.contracts_add")} quiet onPress={() => openWeb("/contracts/new")} />
        </View>
      }
      renderItem={({ item }) => {
        const until = item.cancelled_on
          ? t("next.contracts_cancelled")
          : item.cancel_by && item.cancel_by >= today
            ? t("next.contracts_cancel_by", { date: shownDay(item.cancel_by, lang) })
            : "";
        const title = item.name || item.provider;
        const small = [item.name && item.name !== item.provider ? item.provider : "", priceOf(item)].filter(Boolean).join(" · ");
        return (
          <Pressable
            style={styles.row}
            onPress={() => openWeb(`/contracts/${item.id}/terms`)}
            accessibilityRole="button"
            accessibilityLabel={[title, small, until].filter(Boolean).join(", ")}
          >
            <View style={styles.info}>
              <Text style={styles.title}>{title}</Text>
              {small !== "" && <Text style={styles.small}>{small}</Text>}
              {until !== "" && <Text style={styles.until}>{until}</Text>}
            </View>
            <Ionicons name="chevron-forward" size={20} color={palette.muted} />
          </Pressable>
        );
      }}
    />
  );
}

const useStyles = themed(({ next: palette }) => ({
  screen: { flex: 1, backgroundColor: "#fff" },
  content: { padding: 20, paddingBottom: 36 },
  head: { marginBottom: 16 },
  heading: { color: palette.ink, fontSize: 30, fontWeight: "700", letterSpacing: -0.9 },
  text: { color: palette.muted, fontSize: 17, lineHeight: 24, marginTop: 6 },
  total: { color: palette.ink, fontSize: 20, fontWeight: "700", marginTop: 6 },
  error: { color: palette.danger, fontSize: 15, marginTop: 12 },
  row: {
    flexDirection: "row",
    alignItems: "center",
    gap: 14,
    minHeight: 64,
    paddingVertical: 12,
    borderTopWidth: 1,
    borderTopColor: palette.line,
  },
  info: { flex: 1 },
  title: { color: palette.ink, fontSize: 17, fontWeight: "700", letterSpacing: -0.2 },
  small: { color: palette.muted, fontSize: 15, lineHeight: 21, marginTop: 2 },
  until: { color: palette.ink, fontSize: 15, lineHeight: 21, marginTop: 2 },
  foot: { marginTop: 24 },
}));

export default guarded("contracts", ContractsScreen);

/**
 * Tab navigator layout for authenticated users.
 *
 * Classic: Upload (default), Files, Needs you, and Profile.  New interface (#1759): Post (default), Find, Tribe, New.
 * Push notifications are initialised here so they activate as soon as the
 * user enters the authenticated area.
 */

import { Tabs, useRouter, useSegments } from "expo-router";
import { Ionicons } from "@expo/vector-icons";
import React, { useEffect, useRef } from "react";
import { View, type ColorValue } from "react-native";
import { BrandMark } from "../../src/components/BrandMark";
import { InterfaceNotice, ToNewInterface } from "../../src/components/InterfaceNotice";
import { usePushNotifications } from "../../src/hooks/usePushNotifications";
import { useAuth } from "../../src/context/AuthContext";
import { AttentionProvider, useAttention } from "../../src/context/AttentionContext";
import { useBrand } from "../../src/context/BrandContext";
import { FolderSourceProvider } from "../../src/context/FolderSourceContext";
import { useInterface } from "../../src/context/InterfaceContext";
import { TribeProvider } from "../../src/context/TribeContext";
import { useShare } from "../../src/context/ShareContext";
import { useLocale, t } from "../../src/i18n";
import { BackButton, ProfileButton } from "../../src/next/ui";

export default function TabLayout() {
  const { isAuthenticated, user } = useAuth();
  const ownerId = isAuthenticated ? user?.owner_id ?? null : null;
  return (
    <AttentionProvider enabled={isAuthenticated}>
      <TribeProvider ownerId={ownerId}>
        <FolderSourceProvider ownerId={ownerId}>
          <TabsWithAttention isAuthenticated={isAuthenticated} />
        </FolderSourceProvider>
      </TribeProvider>
    </AttentionProvider>
  );
}

/** The screens of each interface.  Those of the other one stay registered but hidden, so every link keeps working. */
const CLASSIC_TABS = ["index", "files", "attention", "profile"];
const NEXT_TABS = ["start", "files", "tribe", "index"];
const NEXT_ONLY = ["start", "tribe", "ask", "letters", "upcoming", "contracts"];
/** Screens of the new interface that need a way back in the header; the others bring their own. */
const WITH_BACK = ["ask", "letters", "upcoming", "contracts", "attention", "profile"];

type TabOptions = React.ComponentProps<typeof Tabs.Screen>["options"];
type HeaderTitle = string | typeof BrandHeader;
type IconName = keyof typeof Ionicons.glyphMap;

function BrandHeader({ tintColor }: { tintColor?: ColorValue }) {
  return <BrandMark color={tintColor} />;
}

function tab(title: string, icon: IconName, headerTitle: HeaderTitle = title): TabOptions {
  return {
    title,
    tabBarLabel: title,
    tabBarIcon: ({ color, size }) => <Ionicons name={icon} size={size} color={color as string} />,
    headerTitle,
  };
}

function TabsWithAttention({ isAuthenticated }: { isAuthenticated: boolean }) {
  const { supported, total } = useAttention();
  const { name, home } = useInterface();
  const { pendingFiles } = useShare();
  const router = useRouter();
  const segments = useSegments() as string[];
  const isNew = name === "next";
  const { name: productName, logoUri, colors } = useBrand();
  const palette = colors.next;
  const screen = segments[1] ?? "index";

  // The interface changed while the app is open: leave a screen that belongs to the other one.
  const shownRef = useRef(name);
  useEffect(() => {
    if (shownRef.current === name) return;
    shownRef.current = name;
    if (isNew || NEXT_ONLY.includes(screen)) router.replace(home);
  }, [name, isNew, home, screen, router]);

  // Shared files are uploaded by the upload screen, which the new interface does not open first.
  const hasSharedFiles = pendingFiles.length > 0;
  useEffect(() => {
    if (isNew && hasSharedFiles) router.navigate("/(tabs)/");
  }, [isNew, hasSharedFiles, router]);

  usePushNotifications(isAuthenticated);
  // Subscribe to language changes so tab labels re-render when the language is switched.
  useLocale();

  // The built-in look keeps the title of the system.
  const brandTitle = productName || logoUri ? BrandHeader : "DocuElevate";
  const options: Record<string, TabOptions> = {
    index: isNew
      ? tab(t("next.tab_add"), "add-circle", t("next.add_long"))
      : tab(t("tabs.upload"), "cloud-upload-outline", brandTitle),
    files: isNew
      ? tab(t("next.tab_find"), "search-outline")
      : tab(t("tabs.files"), "document-text-outline", t("files.title")),
    attention: { ...tab(t("tabs.attention"), "notifications-outline"), tabBarBadge: total > 0 ? total : undefined },
    profile: tab(t("tabs.profile"), "person-circle-outline"),
    start: tab(t("next.tab_post"), "mail-open-outline", brandTitle),
    tribe: tab(t("next.tab_tribe"), "people-outline"),
    // Reached from other screens only
    ask: { title: t("next.tab_post") },
    letters: { title: t("next.tab_post") },
    upcoming: { title: t("next.upcoming") },
    contracts: { title: t("next.contracts") },
    "file-detail": { title: t("file_detail.title") },
    "metadata-edit": { title: t("metadata.edit") },
  };
  const shown = (isNew ? NEXT_TABS : CLASSIC_TABS).filter(
    // Hidden on servers without /api/attention/summary.
    (tabName) => tabName !== "attention" || supported
  );
  const order = [...shown, ...Object.keys(options).filter((other) => !shown.includes(other))];

  return (
    <View style={{ flex: 1 }}>
      <Tabs
        // Screens lead from one to the next, so "back" has to follow the way that was taken, not to the first tab.
        backBehavior="history"
        screenOptions={({ route }) => ({
          tabBarActiveTintColor: isNew ? palette.blue : colors.accent,
          tabBarInactiveTintColor: isNew ? palette.muted : "#9ca3af",
          tabBarStyle: { borderTopColor: "#e5e7eb", backgroundColor: "#ffffff" },
          headerStyle: { backgroundColor: isNew ? "#ffffff" : colors.accent },
          headerTintColor: isNew ? palette.ink : "#ffffff",
          headerTitleStyle: { fontWeight: "700" },
          ...(!isNew && CLASSIC_TABS.includes(route.name) && { headerRight: () => <ToNewInterface /> }),
          ...(isNew && {
            headerRight: route.name === "profile" ? undefined : () => <ProfileButton />,
            headerLeft: WITH_BACK.includes(route.name) ? () => <BackButton /> : undefined,
          }),
        })}
      >
        {order.map((tabName) => (
          <Tabs.Screen
            key={tabName}
            name={tabName}
            options={{ ...options[tabName], ...(!shown.includes(tabName) && { href: null }) }}
          />
        ))}
      </Tabs>
      <InterfaceNotice />
    </View>
  );
}

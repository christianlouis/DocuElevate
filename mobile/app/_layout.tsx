/**
 * Root layout for the DocuElevate mobile app.
 *
 * Wraps the entire app in AuthProvider and SafeAreaProvider, then uses the
 * AuthGuard component to redirect between the unauthenticated (auth) route
 * group and the authenticated (tabs) route group based on session state.
 *
 * ShareProvider + Linking listener: when iOS opens the app via the share
 * sheet (CFBundleDocumentTypes) or Android via a SEND intent, the incoming
 * file:// / content:// URL is captured and forwarded to UploadScreen via
 * ShareContext.
 *
 * `+native-intent.tsx` keeps expo-router from treating those file URLs as
 * routes, and `+not-found.tsx` redirects any other unmatched URL to "/".
 */

import * as Sentry from "@sentry/react-native";
import * as Linking from "expo-linking";
import { Stack, useRouter, useSegments } from "expo-router";
import React, { useEffect } from "react";
import { ActivityIndicator, Pressable, StyleSheet, Text, View } from "react-native";
import { SafeAreaProvider } from "react-native-safe-area-context";
import AiConsent from "../src/components/AiConsent";
import { AuthProvider, useAuth } from "../src/context/AuthContext";
import { BrandProvider, themed, useColors } from "../src/context/BrandContext";
import { InterfaceProvider, useInterface } from "../src/context/InterfaceContext";
import { ShareProvider, useShare } from "../src/context/ShareContext";
import { LocaleProvider, useLocale, isLanguageSupported, t } from "../src/i18n";
import { mimeTypeFromFilename } from "../src/utils/mimeTypes";
import api from "../src/services/api";
import { initCrashReporting } from "../src/services/crashReporting";

const crashReporting = initCrashReporting();

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** The custom URL scheme registered in app.json. */
const APP_SCHEME_PREFIX = "docuelevate://";

/**
 * Known deep-link path prefixes that should NOT be treated as shared files.
 * These are in-app deep-link routes handled by their respective screens
 * (e.g. QR login, OAuth callback).
 */

/** Extract a display filename from a file:// or content:// URI. */
function filenameFromUri(uri: string): string {
  try {
    const decoded = decodeURIComponent(uri);
    // Take the last path segment and strip any query string
    const last = decoded.split("/").pop() ?? "shared_file";
    return last.split("?")[0] || "shared_file";
  } catch {
    return "shared_file";
  }
}

/**
 * Build a Linking URL handler that forwards incoming file:// / content://
 * URLs to ShareContext.  Extracted as a module-level factory so the handler
 * itself is created once and can be easily unit-tested without a React context.
 *
 * Custom-scheme (`docuelevate://`) URLs are ignored: they are never proof of
 * an OS-granted local file.  expo-router does not route `file://` or
 * `content://` URLs at all, because `+native-intent.tsx` redirects them to "/".
 */
function makeUrlHandler(addPendingFile: (f: { uri: string; filename: string; mimeType?: string }) => void) {
  return ({ url }: { url: string }) => {
    let fileUri = url;

    // iOS may pass a filesystem path under the app's custom scheme.
    // Custom-scheme URLs are never proof of an OS-granted local file.
    if (url.startsWith(APP_SCHEME_PREFIX)) {
      return;
    }

    if (!fileUri.startsWith("file://") && !fileUri.startsWith("content://")) return;
    // Never let an unusual file name from another app crash the app on launch.
    try {
      const filename = filenameFromUri(fileUri);
      addPendingFile({ uri: fileUri, filename, mimeType: mimeTypeFromFilename(filename) });
    } catch (error) {
      console.warn("[share] could not accept shared file", error);
    }
  };
}

// ---------------------------------------------------------------------------
// Auth guard – redirects to the correct route group after auth state resolves
// ---------------------------------------------------------------------------

function AuthGuard() {
  const styles = useStyles();
  const { accent } = useColors();
  const { isLoading, isAuthenticated, user, signOut } = useAuth();
  const { addPendingFile } = useShare();
  const { ready: interfaceReady, home } = useInterface();
  const { setLang } = useLocale();
  const segments = useSegments();
  const router = useRouter();
  const [onboarding, setOnboarding] = React.useState<"checking" | "complete" | "incomplete" | "error">("checking");
  const [retry, setRetry] = React.useState(0);
  const [checkedRoute, setCheckedRoute] = React.useState<boolean | null>(null);
  const [checkedOwner, setCheckedOwner] = React.useState<string | null>(null);
  const onOnboarding = segments[0] === "onboarding";

  // Apply the server-side language preference whenever the user profile is
  // loaded (on login or app resume).  This syncs the language set on the
  // desktop/web client to the mobile app.  If the server language is not
  // supported by the mobile app, we leave the current language unchanged.
  useEffect(() => {
    if (user?.preferred_language && isLanguageSupported(user.preferred_language)) {
      void setLang(user.preferred_language);
    }
  }, [user?.preferred_language, setLang]);

  // Listen for files shared from other apps (iOS Share Sheet / Android Intent).
  // Both cold-start (app was not running) and warm-start (app in background)
  // cases are handled.
  useEffect(() => {
    const handleIncomingUrl = makeUrlHandler(addPendingFile);

    // Cold start – app launched directly by a share action
    Linking.getInitialURL()
      .then((url) => {
        if (url) handleIncomingUrl({ url });
      })
      .catch((error) => console.warn("[share] could not read the launch URL", error));

    // Warm start – app was already running when the share action occurred
    const subscription = Linking.addEventListener("url", handleIncomingUrl);
    return () => subscription.remove();
  }, [addPendingFile]);

  useEffect(() => {
    if (isLoading || !isAuthenticated) {
      setOnboarding("checking");
      return;
    }
    let active = true;
    setOnboarding("checking");
    api.onboardingStatus().then((status) => {
      if (active) { setCheckedRoute(onOnboarding); setCheckedOwner(user?.owner_id || null); setOnboarding(status.completed ? "complete" : "incomplete"); }
    }).catch(() => { if (active) setOnboarding("error"); });
    return () => { active = false; };
  }, [isLoading, isAuthenticated, user?.owner_id, onOnboarding, retry]);

  useEffect(() => {
    if (isLoading || !interfaceReady) return;
    const inAuthGroup = segments[0] === "(auth)";
    if (!isAuthenticated) {
      if (!inAuthGroup) router.replace("/(auth)/");
    } else if ((checkedRoute !== onOnboarding || checkedOwner !== (user?.owner_id || null))) {
      return;
    } else if (onboarding === "incomplete") {
      if (!onOnboarding) router.replace("/onboarding");
    } else if (onboarding === "complete" && (inAuthGroup || onOnboarding)) {
      router.replace(home);
    }
  }, [isAuthenticated, isLoading, segments, onOnboarding, onboarding, checkedRoute, checkedOwner, user?.owner_id, router, interfaceReady, home]);

  return (
    <View style={{ flex: 1 }}>
      <Stack screenOptions={{ headerShown: false }}>
        <Stack.Screen name="index" />
        <Stack.Screen name="(auth)" />
        <Stack.Screen name="(tabs)" />
        <Stack.Screen name="+not-found" />
      </Stack>
      {isAuthenticated && onboarding === "complete" && !onOnboarding && <AiConsent />}
      {(isLoading || !interfaceReady || (isAuthenticated && (onboarding === "checking" || onboarding === "error" || checkedRoute !== onOnboarding || checkedOwner !== (user?.owner_id || null)))) && (
        <View style={[styles.loading, StyleSheet.absoluteFill]}>
          {onboarding === "error" && !isLoading ? <>
            <Text style={styles.errorText}>{t("onboarding.status_failed")}</Text>
            <Pressable
              style={styles.primaryButton}
              onPress={() => setRetry((value) => value + 1)}
              accessibilityRole="button"
            >
              <Text style={styles.primaryButtonText}>{t("common.retry")}</Text>
            </Pressable>
            <Pressable style={styles.secondaryButton} onPress={() => void signOut()} accessibilityRole="button">
              <Text style={styles.secondaryButtonText}>{t("signup.back_login")}</Text>
            </Pressable>
          </> : <><ActivityIndicator size="large" color={accent} /><Text style={styles.loadingText}>{t("common.loading")}</Text></>}
        </View>
      )}
    </View>
  );
}

// ---------------------------------------------------------------------------
// Root layout export
// ---------------------------------------------------------------------------

export default crashReporting ? Sentry.wrap(RootLayout) : RootLayout;

function RootLayout() {
  return (
    <SafeAreaProvider>
      <LocaleProvider>
        <ShareProvider>
          <AuthProvider>
            <BrandProvider>
              <InterfaceProvider>
                <AuthGuard />
              </InterfaceProvider>
            </BrandProvider>
          </AuthProvider>
        </ShareProvider>
      </LocaleProvider>
    </SafeAreaProvider>
  );
}

const useStyles = themed(({ accent }) => ({
  loading: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: "#f9fafb",
    gap: 12,
  },
  loadingText: {
    color: "#6b7280",
    fontSize: 15,
  },
  errorText: {
    color: "#374151",
    fontSize: 15,
    textAlign: "center",
    paddingHorizontal: 32,
    marginBottom: 4,
  },
  primaryButton: {
    backgroundColor: accent,
    borderRadius: 10,
    minHeight: 48,
    minWidth: 200,
    paddingHorizontal: 24,
    alignItems: "center",
    justifyContent: "center",
  },
  primaryButtonText: { color: "#ffffff", fontSize: 15, fontWeight: "600" },
  secondaryButton: { minHeight: 44, paddingHorizontal: 24, alignItems: "center", justifyContent: "center" },
  secondaryButtonText: { color: accent, fontSize: 15 },
}));

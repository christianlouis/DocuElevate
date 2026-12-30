/** Shared pieces of the new screens (#1759).  Their colours are in src/utils/brand.ts. */

import { Ionicons } from "@expo/vector-icons";
import * as Sentry from "@sentry/react-native";
import { useFocusEffect, useRouter } from "expo-router";
import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  Image,
  Pressable,
  StyleSheet,
  Text,
  View,
  type StyleProp,
  type ViewStyle,
} from "react-native";
import { themed, useColors } from "../context/BrandContext";
import { useTribes } from "../context/TribeContext";
import { useAuth } from "../context/AuthContext";
import { interfaceGuard, useInterface } from "../context/InterfaceContext";
import { t } from "../i18n";
import api from "../services/api";
import type { BlockState } from "../utils/block";
import { ApiError } from "../services/apiError";
import { userMessage } from "../utils/errors";

/** Paper and ink of every person colour; the same values as app/utils/tribe_colors.py, plus the darker inside. */
const PERSON_COLORS: Record<string, { paper: string; ink: string; inside: string }> = {
  peach: { paper: "#ffc0a3", ink: "#7a2c0f", inside: "#df9474" },
  sky: { paper: "#addbff", ink: "#113e83", inside: "#7ab1e1" },
  sun: { paper: "#ffe27e", ink: "#694300", inside: "#e6c354" },
  mint: { paper: "#9ee8d7", ink: "#084e4d", inside: "#66bfac" },
  lavender: { paper: "#d9ccff", ink: "#43308a", inside: "#b3a2e6" },
  rose: { paper: "#ffc4dc", ink: "#7d1b49", inside: "#e497b6" },
  leaf: { paper: "#cbe58f", ink: "#37500b", inside: "#a5c364" },
  stone: { paper: "#d3dae3", ink: "#334155", inside: "#a9b5c4" },
};

export function personColor(name: string) {
  return PERSON_COLORS[name] ?? PERSON_COLORS.peach;
}

/** "one" and "many" are separate texts, because languages differ. */
export function counted(key: string, count: number): string {
  return count === 1 ? t(`${key}_one`) : t(`${key}_many`, { count: String(count) });
}

// ---------------------------------------------------------------------------
// The way back after a crash
// ---------------------------------------------------------------------------

/** A screen that ran this long without a crash counts as started. */
const SETTLED_MS = 5000;

class CrashBoundary extends React.Component<{ onCrash: () => void; children: React.ReactNode }, { crashed: boolean }> {
  state = { crashed: false };

  static getDerivedStateFromError() {
    return { crashed: true };
  }

  componentDidCatch(error: unknown) {
    Sentry.captureException(error);
    this.props.onCrash();
  }

  render() {
    return this.state.crashed ? null : this.props.children;
  }
}

/** Wrap a new screen, so that a crash in it leads back to the previous screens. */
export function guarded(name: string, Screen: React.ComponentType) {
  return function GuardedScreen() {
    const { reportCrash } = useInterface();
    const [marked, setMarked] = useState(false);
    useEffect(() => {
      let timer: ReturnType<typeof setTimeout> | undefined;
      let left = false;
      void interfaceGuard.opening(name).then(() => {
        if (left) return;
        setMarked(true);
        timer = setTimeout(() => void interfaceGuard.settled(name), SETTLED_MS);
      });
      return () => {
        left = true;
        clearTimeout(timer);
        void interfaceGuard.settled(name);
      };
    }, []);
    return <CrashBoundary onCrash={reportCrash}>{marked ? <Screen /> : <Loading />}</CrashBoundary>;
  };
}

// ---------------------------------------------------------------------------
// Loading data
// ---------------------------------------------------------------------------

/**
 * Load data whenever the screen comes into view.  What is there stays visible meanwhile.
 *
 * When the server no longer knows the new screens, the profile is asked again, which leads to the previous ones.
 */
export function useScreenData<Data>(load: () => Promise<Data>) {
  const { refreshUser } = useAuth();
  // The answer depends on the chosen Tribe, so another choice loads again.
  const tribeId = useTribes().chosen?.id;
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(
    async (isCurrent: () => boolean = () => true) => {
      try {
        const answer = await load();
        if (!isCurrent()) return;
        setData(answer);
        setError(null);
      } catch (err: unknown) {
        if (!isCurrent()) return;
        setError(userMessage(err, "next.load_failed"));
        if (err instanceof ApiError && err.status === 404) void refreshUser().catch(() => undefined);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [load, refreshUser, tribeId]
  );

  useFocusEffect(
    useCallback(() => {
      let current = true;
      void reload(() => current);
      return () => {
        current = false;
      };
    }, [reload])
  );
  return { data, error, reload };
}

export function Loading() {
  const styles = useStyles();
  const { next: palette } = useColors();
  return (
    <View style={styles.center}>
      <ActivityIndicator size="large" color={palette.blue} accessibilityLabel={t("common.loading")} />
    </View>
  );
}

export function LoadError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const styles = useStyles();
  return (
    <View style={styles.center}>
      <Text style={styles.errorText}>{message}</Text>
      <Button title={t("common.retry")} onPress={onRetry} />
    </View>
  );
}

// ---------------------------------------------------------------------------
// Pieces
// ---------------------------------------------------------------------------

export function Button({ title, onPress, quiet }: { title: string; onPress: () => void; quiet?: boolean }) {
  const styles = useStyles();
  return (
    <Pressable style={[styles.button, quiet && styles.quiet]} onPress={onPress} accessibilityRole="button">
      <Text style={[styles.buttonText, quiet && styles.quietText]}>{title}</Text>
    </Pressable>
  );
}

/** How much of a block of ten is done. */
export function Progress({ block }: { block: BlockState }) {
  const styles = useStyles();
  if (!block.size) return null;
  const said = t("next.block_done", { done: String(block.done), count: String(block.size) });
  return (
    <View
      style={styles.progress}
      accessible
      accessibilityRole="progressbar"
      accessibilityLabel={said}
      accessibilityValue={{ min: 0, max: block.size, now: block.done }}
    >
      <Text style={styles.progressText}>{said}</Text>
      <View style={styles.progressTrack}>
        <View style={[styles.progressFill, { width: `${(100 * block.done) / block.size}%` }]} />
      </View>
    </View>
  );
}

export function Avatar({ name, color, size = 34 }: { name: string; color: string; size?: number }) {
  const styles = useStyles();
  const { paper, ink } = personColor(color);
  return (
    <View style={[styles.avatar, { width: size, height: size, borderRadius: size / 2, backgroundColor: paper }]}>
      <Text style={[styles.initial, { color: ink, fontSize: size * 0.45 }]} allowFontScaling={false}>
        {name.slice(0, 1).toUpperCase()}
      </Text>
    </View>
  );
}

/** The picture of one page.  Until it is there, or when there is none, it is an empty sheet. */
export function Paper({
  fileId,
  page = 1,
  width,
  style,
  children,
}: {
  fileId: number;
  page?: number;
  width: number;
  style?: StyleProp<ViewStyle>;
  children?: React.ReactNode;
}) {
  const styles = useStyles();
  const [source, setSource] = useState<{ uri: string; headers: Record<string, string> } | null>(null);
  useEffect(() => {
    let current = true;
    void api.getPagePicture(fileId, page, width).then((picture) => {
      if (current) setSource(picture);
    });
    return () => {
      current = false;
    };
  }, [fileId, page, width]);
  return (
    <View style={[styles.paper, style]}>
      {source && <Image source={source} style={StyleSheet.absoluteFill} resizeMode="cover" accessible={false} />}
      {children}
    </View>
  );
}

/** Marks the picture of a document that has an open question. */
export function Seal() {
  const styles = useStyles();
  const { next: palette } = useColors();
  return (
    <View style={styles.seal}>
      <Ionicons name="help" size={16} color={palette.ink} />
    </View>
  );
}

/** Opens the profile; it stands where the web interface has the account menu. */
export function ProfileButton() {
  const styles = useStyles();
  const router = useRouter();
  const { user } = useAuth();
  return (
    <Pressable
      style={styles.profile}
      onPress={() => router.push("/(tabs)/profile")}
      accessibilityRole="button"
      accessibilityLabel={t("tabs.profile")}
    >
      <Avatar name={user?.display_name || user?.owner_id || "?"} color="peach" />
    </Pressable>
  );
}

/** `onPress` and `color` are for a view inside a screen, whose way back is not the way to the screen before. */
export function BackButton({ onPress, color }: { onPress?: () => void; color?: string }) {
  const styles = useStyles();
  const { next: palette } = useColors();
  const router = useRouter();
  const { home } = useInterface();
  return (
    <Pressable
      style={styles.profile}
      onPress={onPress ?? (() => (router.canGoBack() ? router.back() : router.replace(home)))}
      accessibilityRole="button"
      accessibilityLabel={t("common.back")}
    >
      <Ionicons name="chevron-back" size={26} color={color ?? palette.ink} />
    </Pressable>
  );
}

const useStyles = themed(({ next: palette }) => ({
  progress: { gap: 6, marginBottom: 16 },
  progressText: { color: palette.ink, fontSize: 16, fontWeight: "700" },
  progressTrack: { height: 10, borderRadius: 5, overflow: "hidden", backgroundColor: palette.line },
  progressFill: { height: 10, borderRadius: 5, backgroundColor: palette.blue },
  center: { flex: 1, alignItems: "center", justifyContent: "center", gap: 18, padding: 32, backgroundColor: "#fff" },
  errorText: { color: palette.ink, fontSize: 17, lineHeight: 24, textAlign: "center" },
  button: {
    minHeight: 50,
    paddingHorizontal: 24,
    paddingVertical: 12,
    borderRadius: 15,
    backgroundColor: palette.blue,
    alignItems: "center",
    justifyContent: "center",
  },
  buttonText: { color: "#fff", fontSize: 17, fontWeight: "600" },
  quiet: { backgroundColor: palette.pale },
  quietText: { color: palette.blue },
  avatar: { alignItems: "center", justifyContent: "center" },
  initial: { fontWeight: "700" },
  paper: {
    aspectRatio: 1 / Math.SQRT2,
    backgroundColor: "#fff",
    borderRadius: 3,
    overflow: "hidden",
    borderWidth: StyleSheet.hairlineWidth,
    borderColor: palette.line,
  },
  seal: {
    position: "absolute",
    right: -11,
    bottom: -7,
    width: 28,
    height: 28,
    borderRadius: 14,
    borderWidth: 3,
    borderColor: "#fff",
    backgroundColor: palette.yellow,
    alignItems: "center",
    justifyContent: "center",
  },
  profile: { minWidth: 44, minHeight: 44, marginHorizontal: 10, alignItems: "center", justifyContent: "center" },
}));

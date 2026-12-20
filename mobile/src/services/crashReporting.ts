import * as Sentry from "@sentry/react-native";
import * as Application from "expo-application";
import { Platform } from "react-native";

const TEST_ERROR = "DocuElevate mobile test error";
const release = `org.docuelevate.mobile@${Application.nativeApplicationVersion}+${Application.nativeBuildVersion}`;
const bundle = Platform.OS === "android" ? "app:///index.android.bundle" : "app:///main.jsbundle";
let enabled = false;

// Arbitrary strings can contain document names, server URLs, or credentials.
// Keep only the build identity and the coordinates needed to symbolicate JS.
export function beforeSend(event: Sentry.ErrorEvent): Sentry.ErrorEvent {
  const images = event.debug_meta?.images?.flatMap((image) =>
    image.type === "sourcemap" && /^[a-f0-9-]{36}$/i.test(image.debug_id)
      ? [{ type: image.type, code_file: bundle, debug_id: image.debug_id }]
      : [],
  );
  return {
    type: undefined,
    event_id: event.event_id,
    timestamp: event.timestamp,
    level: event.level,
    platform: "javascript",
    release,
    dist: Application.nativeBuildVersion ?? undefined,
    debug_meta: { images },
    exception: {
      values: event.exception?.values?.map(({ type, value, mechanism, stacktrace }) => ({
        type: ["TypeError", "RangeError", "ReferenceError", "SyntaxError"].includes(type ?? "") ? type : "Error",
        value: value === TEST_ERROR ? TEST_ERROR : "Mobile application error",
        mechanism: { type: "generic", handled: mechanism?.handled },
        stacktrace: {
          frames: stacktrace?.frames?.map(({ lineno, colno, in_app }) => ({
            filename: bundle,
            lineno,
            colno,
            in_app,
          })),
        },
      })),
    },
  };
}

export function initCrashReporting(): boolean {
  const dsn = process.env.EXPO_PUBLIC_SENTRY_DSN?.trim();
  if (!dsn || !Application.nativeApplicationVersion || !Application.nativeBuildVersion) return false;
  Sentry.init({
    dsn,
    release,
    dist: Application.nativeBuildVersion,
    // Both native entry points start the SDK with their own privacy hooks.
    autoInitializeNativeSdk: false,
    sendDefaultPii: false,
    beforeSend,
    maxBreadcrumbs: 0,
    enableAutoSessionTracking: false,
    enableAutoPerformanceTracing: false,
    enableCaptureFailedRequests: false,
    enableLogs: false,
    attachScreenshot: false,
    attachViewHierarchy: false,
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: 0,
  });
  enabled = true;
  return true;
}

export function sendTestError() {
  if (enabled) Sentry.captureException(new Error(TEST_ERROR));
}

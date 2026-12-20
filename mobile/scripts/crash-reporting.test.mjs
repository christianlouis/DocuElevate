import assert from "node:assert/strict";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { getConfig } from "@expo/config";
import ts from "typescript";
import appConfig from "../app.config.js";
import withShareExtension, { EXTENSIONS } from "../plugins/withShareExtension.js";

const dsn = "https://abc123@sentry.invalid/1";
const release = "org.docuelevate.mobile@1.2.3+51";
const source = await readFile(new URL("../src/services/crashReporting.ts", import.meta.url), "utf8");
const config = JSON.parse(await readFile(new URL("../app.json", import.meta.url), "utf8")).expo;

function reporter(publicDsn) {
  const calls = {};
  const modules = {
    "@sentry/react-native": {
      init: (options) => { calls.options = options; },
      captureException: (error) => { calls.error = error; },
    },
    "expo-application": { nativeApplicationVersion: "1.2.3", nativeBuildVersion: "51" },
    "react-native": { Platform: { OS: "ios" } },
  };
  const js = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const api = {};
  new Function("exports", "require", "process", js)(api, (name) => modules[name], {
    env: { EXPO_PUBLIC_SENTRY_DSN: publicDsn },
  });
  return { ...api, calls };
}

test("no DSN leaves startup, the test gesture and prebuild inactive", () => {
  delete process.env.EXPO_PUBLIC_SENTRY_DSN;
  delete process.env.DOCUELEVATE_IOS_BUILD_NUMBER;
  for (const value of [undefined, "", "   "]) {
    const api = reporter(value);
    assert.equal(api.initCrashReporting(), false);
    api.sendTestError();
    assert.deepEqual(api.calls, {});
  }
  assert.equal(appConfig({ config }), config);
  process.env.DOCUELEVATE_IOS_BUILD_NUMBER = "51";
  assert.equal(appConfig({ config }).ios.buildNumber, "51");
  assert.deepEqual(appConfig({ config }).plugins, config.plugins);
});

test("beforeSend retains symbolication coordinates but never account or document data", () => {
  const api = reporter(dsn);
  assert.equal(api.initCrashReporting(), true);
  const options = api.calls.options;
  assert.equal(options.sendDefaultPii, false);
  assert.equal(options.attachScreenshot, false);
  assert.equal(options.attachViewHierarchy, false);
  assert.equal(options.enableAutoPerformanceTracing, false);
  assert.equal(options.replaysOnErrorSampleRate, 0);
  assert.equal(options.replaysSessionSampleRate, 0);
  const url = "https://private.invalid/tax.pdf?token=secret";
  const image = { type: "sourcemap", code_file: url, debug_id: "11111111-2222-3333-4444-555555555555" };
  const event = options.beforeSend({
    message: url, user: { email: "private@example.invalid" }, transaction: url,
    request: { url, headers: { Authorization: "Bearer secret" }, data: "private body" },
    breadcrumbs: [{ message: url }], extra: { data: url }, tags: { name: "tax.pdf" },
    contexts: { trace: { data: url } }, debug_meta: { images: [image] },
    exception: { values: [{
      type: "TypeError", value: url, mechanism: { handled: false, data: url },
      stacktrace: { frames: [{ filename: "tax.pdf", abs_path: url, function: url, lineno: 5, colno: 9 }] },
    }] },
  });
  assert.doesNotMatch(JSON.stringify(event), /secret|token|tax\.pdf|authorization|private|body|bearer/i);
  assert.equal(event.exception.values[0].mechanism.handled, false);
  assert.equal(event.exception.values[0].stacktrace.frames[0].colno, 9);
  assert.equal(event.debug_meta.images[0].debug_id, image.debug_id);
});

test("the profile test error carries the app's native version and build", async () => {
  const profile = await readFile(new URL("../src/screens/ProfileScreen.tsx", import.meta.url), "utf8");
  assert.match(profile, /styles\.versionText[^>]+onLongPress=\{[^}]*sendTestError/);
  const api = reporter(dsn);
  api.initCrashReporting();
  api.sendTestError();
  const { options, error } = api.calls;
  assert.equal(options.release, release);
  assert.equal(options.dist, "51");
  const event = options.beforeSend({ exception: { values: [{ value: error.message }] } });
  assert.equal(event.release, release);
  assert.equal(event.exception.values[0].value, "DocuElevate mobile test error");
});

test("symbol upload requires the build token and never embeds it", () => {
  process.env.EXPO_PUBLIC_SENTRY_DSN = dsn;
  for (const token of ["", "  ", "fake-build-only"]) {
    process.env.SENTRY_AUTH_TOKEN = token;
    const result = appConfig({ config });
    const [, sentry] = result.plugins.find(([name]) => name === "@sentry/react-native/expo");
    assert.equal(sentry.disableAutoUpload, !token.trim());
    assert.doesNotMatch(JSON.stringify(result), /fake-build-only/);
    assert.equal(result.ios.privacyManifests.NSPrivacyCollectedDataTypes.at(-1).NSPrivacyCollectedDataTypeLinked, false);
  }
  process.env.EXPO_PUBLIC_SENTRY_DSN = 'https://key@sentry.invalid/1"';
  assert.throws(() => appConfig({ config }), /public HTTPS/);
});

test("the SDK plugin and privacy hooks compose at both native entry points", async () => {
  process.env.EXPO_PUBLIC_SENTRY_DSN = dsn;
  delete process.env.SENTRY_AUTH_TOKEN;
  const { mods } = getConfig(process.cwd(), { isModdedConfig: true }).exp;
  const swift = await mods.ios.appDelegate({
    modRequest: {},
    modResults: { path: "AppDelegate.swift", language: "swift", contents: "import Expo\nfunc application() -> Bool {\n  return true\n}" },
  });
  assert.match(swift.modResults.contents, /RNSentrySDK\.start \{ options in/);
  assert.match(swift.modResults.contents, /event\.request = nil/);
  const kotlin = await mods.android.mainApplication({
    modRequest: {},
    modResults: { path: "MainApplication.kt", language: "kt", contents: "package org.docuelevate.mobile\n\nsuper.onCreate()\n" },
  });
  assert.match(kotlin.modResults.contents, /RNSentrySDK\.init\(this\) \{ options ->/);
  assert.match(kotlin.modResults.contents, /event\.request = null/);
  const iosAgain = await mods.ios.appDelegate(swift);
  const androidAgain = await mods.android.mainApplication(kotlin);
  assert.equal(iosAgain.modResults.contents.match(/options\.dsn/g).length, 1);
  assert.equal(androidAgain.modResults.contents.match(/options\.dsn/g).length, 1);
});

test("both iOS extensions start the Cocoa SDK independently only with a DSN", async (t) => {
  const root = await mkdtemp(path.join(tmpdir(), "docuelevate-crash-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  for (const value of ["", dsn]) {
    process.env.EXPO_PUBLIC_SENTRY_DSN = value;
    const { mods } = withShareExtension({ ...config, mods: {} });
    await mods.ios.dangerous({ modRequest: { platformProjectRoot: root } });
    const builds = EXTENSIONS.map(({ bundleId }) => ({ buildSettings: { PRODUCT_BUNDLE_IDENTIFIER: bundleId } }));
    await mods.ios.xcodeproj({
      modRequest: {},
      modResults: {
        pbxNativeTargetSection: () => EXTENSIONS,
        pbxXCBuildConfigurationSection: () => builds,
      },
    });
    for (const [index, ext] of EXTENSIONS.entries()) {
      const swift = await readFile(path.join(root, ext.name, ext.swiftFile), "utf8");
      assert.equal(swift.includes("SentrySDK.start"), !!value);
      assert.equal(swift.includes("event.request = nil"), !!value);
      assert.equal(swift.includes(dsn), !!value);
      const settings = JSON.stringify(builds[index].buildSettings);
      assert.equal(settings.includes("Sentry.framework/Sentry"), !!value);
      assert.equal(settings.includes("DOCUELEVATE_SENTRY"), !!value);
    }
  }
});

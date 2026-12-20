// Native crashes can be reported before JS runs, or by an extension that
// never loads React Native. Attach a privacy hook to each SDK at startup.
const { withAppDelegate, withMainApplication } = require("@expo/config-plugins");
const fs = require("node:fs");
const path = require("node:path");

function options(language) {
  const source = fs.readFileSync(path.join(__dirname, `crashReporting.${language}`), "utf8");
  return source.replace("PUBLIC_DSN", process.env.EXPO_PUBLIC_SENTRY_DSN.trim());
}

function configure(mod, entryPoint, language) {
  // On incremental prebuilds the SDK reinserts its bare Swift start()
  // but recognizes the existing Kotlin init(this). Replace our old hook
  // in either case so there is exactly one initialization per process.
  const contents = mod.modResults.contents;
  const swift = language === "swift";
  const source = contents.replace(
    /\/\* DocuElevate Sentry \*\/[\s\S]*?\/\* end DocuElevate Sentry \*\//g,
    swift && contents.includes(entryPoint) ? "" : entryPoint,
  );
  if (!source.includes(entryPoint)) {
    throw new Error(`Missing Sentry SDK entry point: ${entryPoint}`);
  }
  const start = swift ? "RNSentrySDK.start" : entryPoint;
  const hook = `/* DocuElevate Sentry */ ${start} ${options(language).trim()} /* end DocuElevate Sentry */`;
  mod.modResults.contents = source.replace(entryPoint, () => hook);
  return mod;
}

function withCrashReporting(config) {
  config = withAppDelegate(config, (mod) => configure(mod, "RNSentrySDK.start()", "swift"));
  return withMainApplication(config, (mod) => configure(mod, "RNSentrySDK.init(this)", "kt"));
}

function addExtensionReporting(file) {
  // Swift global constants are initialized once, lazily on first access.
  fs.appendFileSync(file, `\nimport Sentry\nprivate let startCrashReporting: Void = SentrySDK.start ${options("swift")}`);
}

function linkExtensionSdk(settings) {
  // The host pod stages the static Cocoa SDK in Pods. Use its same slices
  // and force-load flags without linking React Native into either extension.
  const root = path.dirname(require.resolve("@sentry/react-native/package.json"));
  const podspec = fs.readFileSync(path.join(root, "RNSentry.podspec"), "utf8");
  const version = podspec.match(/sentry_cocoa_version = '([\d.]+)'/)?.[1];
  if (!version) throw new Error("Cannot determine the Sentry Cocoa SDK version");
  settings.SWIFT_ACTIVE_COMPILATION_CONDITIONS = '"$(inherited) DOCUELEVATE_SENTRY"';
  const slices = { iphoneos: "ios-arm64_arm64e", iphonesimulator: "ios-arm64_x86_64-simulator" };
  for (const [sdk, slice] of Object.entries(slices)) {
    const dir = `$(SRCROOT)/Pods/sentry-xcframeworks/${version}/Sentry.xcframework/${slice}`;
    settings[`"FRAMEWORK_SEARCH_PATHS[sdk=${sdk}*]"`] = ['"$(inherited)"', `"${dir}"`];
    settings[`"OTHER_LDFLAGS[sdk=${sdk}*]"`] = ['"$(inherited)"', '"-force_load"', `"${dir}/Sentry.framework/Sentry"`];
  }
}

module.exports = withCrashReporting;
module.exports.addExtensionReporting = addExtensionReporting;
module.exports.linkExtensionSdk = linkExtensionSdk;

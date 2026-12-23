import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const plugin = await import("../plugins/withShareExtension.js");
const { default: withShareExtension, keychainGroups, extensionSettings, EXTENSIONS } = plugin;
const swift = await readFile(new URL("../modules/docuelevate-share/ios/ShareViewController.swift", import.meta.url), "utf8");
const infoPlist = await readFile(new URL("../modules/docuelevate-share/ios/DocuElevateShareExtension-Info.plist", import.meta.url), "utf8");
const pluginSource = await readFile(new URL("../plugins/withShareExtension.js", import.meta.url), "utf8");
const actionRoot = new URL("../modules/docuelevate-share/ios/action/", import.meta.url);
const actionPlist = await readFile(new URL("DocuElevateActionExtension-Info.plist", actionRoot), "utf8");
const appJson = JSON.parse(await readFile(new URL("../app.json", import.meta.url), "utf8"));

test("keychain plugin preserves the app default group before the shared group and is idempotent", () => {
  const once = keychainGroups(["$(AppIdentifierPrefix)org.docuelevate.shared", "com.example.legacy"]);
  const twice = keychainGroups(once);
  assert.deepEqual(twice, once);
  assert.equal(once[0], "$(AppIdentifierPrefix)$(CFBundleIdentifier)");
  assert.equal(once.at(-1), "$(AppIdentifierPrefix)org.docuelevate.shared");
  assert.equal(once.filter((group) => group.includes("shared")).length, 1);
});

test("extension target settings are complete and stable on repeated prebuilds", () => {
  const settings = {};
  extensionSettings(settings, "975U2ZESBM");
  extensionSettings(settings, "975U2ZESBM");
  assert.deepEqual(settings, {
    APPLICATION_EXTENSION_API_ONLY: "YES",
    CODE_SIGN_ENTITLEMENTS: "DocuElevateShareExtension/DocuElevateShareExtension.entitlements",
    CURRENT_PROJECT_VERSION: "7",
    INFOPLIST_FILE: "DocuElevateShareExtension/DocuElevateShareExtension-Info.plist",
    IPHONEOS_DEPLOYMENT_TARGET: "16.4",
    MARKETING_VERSION: "1.0.0",
    PRODUCT_BUNDLE_IDENTIFIER: "org.docuelevate.mobile.share",
    SKIP_INSTALL: "YES",
    SWIFT_VERSION: "5.0",
    TARGETED_DEVICE_FAMILY: '"1,2"',
    DEVELOPMENT_TEAM: "975U2ZESBM",
  });
});

test("extension targets carry the host app's version and build number", () => {
  const settings = {};
  extensionSettings(settings, "975U2ZESBM", EXTENSIONS[1], { version: "1.2.3", buildNumber: "51" });
  assert.equal(settings.CURRENT_PROJECT_VERSION, "51");
  assert.equal(settings.MARKETING_VERSION, "1.2.3");
  assert.equal(settings.PRODUCT_BUNDLE_IDENTIFIER, "org.docuelevate.mobile.action");
});

test("extension debug and release settings inherit the configured Apple team", () => {
  const debug = {}, release = {};
  extensionSettings(debug, "975U2ZESBM");
  extensionSettings(release, "975U2ZESBM");
  assert.equal(debug.DEVELOPMENT_TEAM, "975U2ZESBM");
  assert.equal(release.DEVELOPMENT_TEAM, "975U2ZESBM");
  assert.doesNotMatch(pluginSource, /975U2ZESBM/);
});

test("plugin execution applies the Expo Apple team to both generated build configurations", async () => {
  const config = withShareExtension({ ios: { appleTeamId: "975U2ZESBM" }, mods: {} });
  const debug = { buildSettings: { PRODUCT_BUNDLE_IDENTIFIER: "org.docuelevate.mobile.share" } };
  const release = { buildSettings: { PRODUCT_BUNDLE_IDENTIFIER: '"org.docuelevate.mobile.share"' } };
  const action = { buildSettings: { PRODUCT_BUNDLE_IDENTIFIER: '"org.docuelevate.mobile.action"' } };
  const project = {
    pbxNativeTargetSection: () => ({
      share: { name: "DocuElevateShareExtension", uuid: "share" },
      action: { name: '"DocuElevateActionExtension"', uuid: "action" },
    }),
    pbxXCBuildConfigurationSection: () => ({ debug, release, action }),
  };
  await config.mods.ios.xcodeproj({ modResults: project, modRequest: { platformProjectRoot: "/tmp" } });
  assert.equal(debug.buildSettings.DEVELOPMENT_TEAM, "975U2ZESBM");
  assert.equal(release.buildSettings.DEVELOPMENT_TEAM, "975U2ZESBM");
  assert.equal(action.buildSettings.DEVELOPMENT_TEAM, "975U2ZESBM");
  assert.equal(action.buildSettings.INFOPLIST_FILE, "DocuElevateActionExtension/DocuElevateActionExtension-Info.plist");
  assert.equal(action.buildSettings.ASSETCATALOG_COMPILER_APPICON_NAME, "AppIcon");
  assert.equal(debug.buildSettings.ASSETCATALOG_COMPILER_APPICON_NAME, undefined);
});

test("extension Info.plist contains stable bundle identity keys", () => {
  assert.match(infoPlist, /<key>CFBundleName<\/key><string>DocuElevateShareExtension<\/string>/);
  assert.match(infoPlist, /<key>CFBundleExecutable<\/key><string>\$\(EXECUTABLE_NAME\)<\/string>/);
  assert.match(infoPlist, /<key>CFBundleIdentifier<\/key><string>\$\(PRODUCT_BUNDLE_IDENTIFIER\)<\/string>/);
});

test("plugin creates the extension Sources phase before attaching its Swift file", () => {
  const phase = pluginSource.indexOf('addBuildPhase([], "PBXSourcesBuildPhase", "Sources", target.uuid)');
  const source = pluginSource.indexOf("addSourceFile(extension.swiftFile, { target: target.uuid }, group.uuid)");
  assert.ok(phase >= 0 && source > phase);
  assert.equal((pluginSource.match(/addBuildPhase\(\[\], "PBXSourcesBuildPhase", "Sources", target\.uuid\)/g) || []).length, 1);
  assert.doesNotMatch(pluginSource, /Embed App Extensions/);
});

test("native share contract streams multipart data and accepts only valid queued or duplicate receipts", () => {
  assert.match(swift, /while let chunk = try input\.read\(upToCount: 1024 \* 1024\)/);
  assert.match(swift, /--\\\(boundary\)\\r\\nContent-Disposition: form-data/);
  assert.match(swift, /status == "queued".*json\["task_id"\]/s);
  assert.match(swift, /status == "duplicate" && json\["duplicate_of"\] is \[String: Any\]/);
  assert.match(swift, /httpShouldHandleCookies = false/);
  assert.match(swift, /willPerformHTTPRedirection/);
});

test("native text rendering uses CoreText visible ranges so wrapped long text advances across pages", () => {
  assert.match(swift, /CTFramesetterCreateWithAttributedString/);
  assert.match(swift, /style\.lineBreakMode = \.byWordWrapping/);
  assert.match(swift, /CTFrameGetVisibleStringRange\(frame\)\.length/);
  assert.match(swift, /guard length > 0 else/);
  assert.match(swift, /while location < string\.length/);
  assert.match(swift, /shared-text-\\\(Int\(Date\(\)\.timeIntervalSince1970\)\)-\\\(index \+ 1\)\.pdf/);
});

test("action extension appears in the share sheet's action list with a localized name and template glyph", async () => {
  assert.match(actionPlist, /<key>NSExtensionPointIdentifier<\/key><string>com\.apple\.ui-services<\/string>/);
  assert.match(actionPlist, /<key>NSExtensionPrincipalClass<\/key><string>\$\(PRODUCT_MODULE_NAME\)\.ShareViewController<\/string>/);
  assert.match(actionPlist, /<key>DocuElevateKeychainAccessGroup<\/key><string>\$\(AppIdentifierPrefix\)org\.docuelevate\.shared<\/string>/);
  assert.match(await readFile(new URL("en.lproj/InfoPlist.strings", actionRoot), "utf8"), /"CFBundleDisplayName" = "Upload to DocuElevate";/);
  assert.match(await readFile(new URL("de.lproj/InfoPlist.strings", actionRoot), "utf8"), /"CFBundleDisplayName" = "In DocuElevate hochladen";/);
  const icon = await readFile(new URL("ActionAssets.xcassets/AppIcon.appiconset/icon.png", actionRoot));
  assert.equal(icon.readUInt32BE(16), 1024);
  assert.equal(icon[25], 6, "the glyph needs an alpha channel (RGBA) to render as a template");
});

test("every extension has its own Swift file name and an EAS app extension entry with the shared keychain group", () => {
  assert.equal(new Set(EXTENSIONS.map((extension) => extension.swiftFile)).size, EXTENSIONS.length);
  const declared = appJson.expo.extra.eas.build.experimental.ios.appExtensions;
  for (const extension of EXTENSIONS) {
    const entry = declared.find((item) => item.targetName === extension.name);
    assert.ok(entry, `${extension.name} is missing from app.json`);
    assert.equal(entry.bundleIdentifier, extension.bundleId);
    assert.deepEqual(entry.entitlements["keychain-access-groups"], ["$(AppIdentifierPrefix)org.docuelevate.shared"]);
  }
});

test("share and action extensions activate for any data attachment (PDF data, photos, files), not only file URLs", () => {
  // The dictionary rule left DocuElevate out of the share sheet for photos and for PDFs that apps
  // such as Claude share as data instead of a file URL. The 10-item limit is enforced in Swift.
  for (const plist of [infoPlist, actionPlist]) {
    assert.match(plist, /<key>NSExtensionActivationRule<\/key><string>SUBQUERY \(extensionItems/);
    assert.match(plist, /UTI-CONFORMS-TO &quot;public\.data&quot;/);
    assert.match(plist, /UTI-CONFORMS-TO &quot;public\.file-url&quot;/);
    assert.doesNotMatch(plist, /TRUEPREDICATE/);
  }
  assert.match(infoPlist, /UTI-CONFORMS-TO &quot;public\.plain-text&quot;/);
  assert.match(infoPlist, /UTI-CONFORMS-TO &quot;public\.url&quot;/);
  assert.match(swift, /providers\.count <= maxItems/);
});

test("the share screen shows the chosen Tribe and the upload names exactly that one", () => {
  assert.match(swift, /appendingPathComponent\("api\/tribes\/active"\), timeoutInterval: 5/);
  assert.match(swift, /if let tribe \{ request\.setValue\(tribe\.id, forHTTPHeaderField: "X-DocuElevate-Tribe"\) \}/);
  assert.match(swift, /guard tribeAnswered else \{ uploadWaits = true;/);
  assert.match(swift, /case 402:[\s\S]*?serverReason\(data\)/);
});

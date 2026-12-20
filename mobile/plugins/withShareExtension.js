const { withDangerousMod, withEntitlementsPlist, withInfoPlist, withXcodeProject } = require("@expo/config-plugins");
const fs = require("fs");
const path = require("path");
const { addExtensionReporting, linkExtensionSdk } = require("./withCrashReporting");

const SOURCE_ROOT = path.join(__dirname, "../modules/docuelevate-share/ios");
const SHARED_GROUP = "$(AppIdentifierPrefix)org.docuelevate.shared";
const DEFAULT_GROUP = "$(AppIdentifierPrefix)$(CFBundleIdentifier)";
// Both extensions run the same ShareViewController. The share extension shows
// DocuElevate in the share sheet's app row; the action extension adds an
// "Upload to DocuElevate" row with a glyph to the share sheet's action list.
const EXTENSIONS = [
  {
    name: "DocuElevateShareExtension",
    bundleId: "org.docuelevate.mobile.share",
    swiftFile: "ShareViewController.swift",
    files: ["DocuElevateShareExtension.entitlements", "DocuElevateShareExtension-Info.plist"],
  },
  {
    name: "DocuElevateActionExtension",
    bundleId: "org.docuelevate.mobile.action",
    sourceDir: "action",
    // node-xcode skips a source file whose path another target already uses,
    // so the action extension's copy of the controller needs its own name.
    swiftFile: "ActionViewController.swift",
    files: ["DocuElevateActionExtension.entitlements", "DocuElevateActionExtension-Info.plist"],
    // Copied as directories and added to the target's Resources phase.
    assetCatalog: "ActionAssets.xcassets",
    localizations: ["en", "de"],
  },
];

function keychainGroups(existing = []) {
  return [DEFAULT_GROUP, ...existing.filter((group) => group !== DEFAULT_GROUP && group !== SHARED_GROUP), SHARED_GROUP];
}

// Extensions must carry the host app's version and build number, otherwise
// App Store Connect warns (ITMS-90473) and TestFlight shows a mismatch.
function extensionSettings(settings, appleTeamId, extension = EXTENSIONS[0], versions = {}) {
  const { name } = extension;
  const { version = "1.0.0", buildNumber = "7" } = versions;
  Object.assign(settings, {
    APPLICATION_EXTENSION_API_ONLY: "YES",
    CODE_SIGN_ENTITLEMENTS: `${name}/${name}.entitlements`,
    CURRENT_PROJECT_VERSION: String(buildNumber),
    INFOPLIST_FILE: `${name}/${name}-Info.plist`,
    IPHONEOS_DEPLOYMENT_TARGET: "16.4",
    MARKETING_VERSION: String(version),
    PRODUCT_BUNDLE_IDENTIFIER: extension.bundleId,
    SKIP_INSTALL: "YES",
    SWIFT_VERSION: "5.0",
    TARGETED_DEVICE_FAMILY: '"1,2"',
  });
  if (extension.assetCatalog) settings.ASSETCATALOG_COMPILER_APPICON_NAME = "AppIcon";
  if (appleTeamId) settings.DEVELOPMENT_TEAM = appleTeamId;
}

function targetNamed(project, name) {
  return Object.values(project.pbxNativeTargetSection()).find((target) => target?.name && String(target.name).replace(/[\"]/g, "") === name);
}

function withShareExtension(config) {
  const reportCrashes = !!process.env.EXPO_PUBLIC_SENTRY_DSN?.trim();
  config = withEntitlementsPlist(config, (mod) => {
    mod.modResults["keychain-access-groups"] = keychainGroups(mod.modResults["keychain-access-groups"] || []);
    return mod;
  });
  config = withInfoPlist(config, (mod) => {
    mod.modResults.DocuElevateKeychainAccessGroup = SHARED_GROUP;
    return mod;
  });
  config = withDangerousMod(config, ["ios", async (mod) => {
    for (const extension of EXTENSIONS) {
      const targetRoot = path.join(mod.modRequest.platformProjectRoot, extension.name);
      const sourceRoot = path.join(SOURCE_ROOT, extension.sourceDir || "");
      fs.mkdirSync(targetRoot, { recursive: true });
      extension.files.forEach((file) => fs.copyFileSync(path.join(sourceRoot, file), path.join(targetRoot, file)));
      // Every extension compiles its own copy of the shared controller.
      fs.copyFileSync(path.join(SOURCE_ROOT, "ShareViewController.swift"), path.join(targetRoot, extension.swiftFile));
      if (reportCrashes) addExtensionReporting(path.join(targetRoot, extension.swiftFile));
      const folders = [extension.assetCatalog, ...(extension.localizations || []).map((lang) => `${lang}.lproj`)].filter(Boolean);
      folders.forEach((folder) => fs.cpSync(path.join(sourceRoot, folder), path.join(targetRoot, folder), { recursive: true }));
    }
    return mod;
  }]);
  return withXcodeProject(config, (mod) => {
    const project = mod.modResults;
    EXTENSIONS.forEach((extension) => addExtensionTarget(project, extension));
    for (const buildConfig of Object.values(project.pbxXCBuildConfigurationSection())) {
      const settings = buildConfig?.buildSettings;
      const extension = settings && EXTENSIONS.find(({ bundleId }) => settings.PRODUCT_BUNDLE_IDENTIFIER === `"${bundleId}"` || settings.PRODUCT_BUNDLE_IDENTIFIER === bundleId);
      if (extension) {
        extensionSettings(settings, config.ios?.appleTeamId, extension, {
          version: config.version,
          buildNumber: config.ios?.buildNumber,
        });
        if (reportCrashes) linkExtensionSdk(settings);
      }
    }
    return mod;
  });
}

function addExtensionTarget(project, extension) {
  const { name } = extension;
  if (targetNamed(project, name)) return;
  const target = project.addTarget(name, "app_extension", name, extension.bundleId);
  const group = project.addPbxGroup([], name, name);
  const mainGroup = project.findPBXGroupKey({ name: "DocuElevate" }) || project.findPBXGroupKey({ name: "" });
  project.addToPbxGroup({ fileRef: group.uuid, basename: name }, mainGroup);
  // node-xcode's addTarget does not create build phases for an app
  // extension. Create them before adding files so they cannot fall back to
  // the host app's phases.
  project.addBuildPhase([], "PBXSourcesBuildPhase", "Sources", target.uuid);
  // The group itself is rooted at the extension folder; keep file references
  // relative to that group so Xcode does not double the path.
  project.addSourceFile(extension.swiftFile, { target: target.uuid }, group.uuid);
  if (!extension.assetCatalog && !extension.localizations) return;
  project.addBuildPhase([], "PBXResourcesBuildPhase", "Resources", target.uuid);
  if (extension.assetCatalog) project.addResourceFile(extension.assetCatalog, { target: target.uuid }, group.uuid);
  if (extension.localizations) {
    // InfoPlist.strings localizes the action's name in the share sheet.
    const variantGroup = project.pbxCreateVariantGroup("InfoPlist.strings");
    project.addToPbxGroup(variantGroup, group.uuid);
    const buildFile = { uuid: project.generateUuid(), fileRef: variantGroup, basename: "InfoPlist.strings", group: "Resources", target: target.uuid };
    project.addToPbxBuildFileSection(buildFile);
    project.addToPbxResourcesBuildPhase(buildFile);
    for (const lang of extension.localizations) {
      const file = project.addResourceFile(`${lang}.lproj/InfoPlist.strings`, { variantGroup: true }, variantGroup);
      if (file) project.pbxFileReferenceSection()[file.fileRef].name = lang;
      project.addKnownRegion(lang);
    }
  }
}

module.exports = withShareExtension;
module.exports.keychainGroups = keychainGroups;
module.exports.extensionSettings = extensionSettings;
module.exports.EXTENSIONS = EXTENSIONS;

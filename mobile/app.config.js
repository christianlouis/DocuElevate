// Dynamic Expo config on top of app.json.
//
// CI sets DOCUELEVATE_IOS_BUILD_NUMBER to the next free TestFlight build
// number (see fastlane/Fastfile). The value flows into the app's
// CFBundleVersion and, through plugins/withShareExtension.js, into both
// extensions. Without the variable, app.json is used unchanged.
module.exports = ({ config }) => {
  const buildNumber = process.env.DOCUELEVATE_IOS_BUILD_NUMBER;
  if (!buildNumber) return config;
  if (!/^\d+$/.test(buildNumber)) {
    throw new Error(`DOCUELEVATE_IOS_BUILD_NUMBER must be a positive integer, got "${buildNumber}"`);
  }
  return { ...config, ios: { ...config.ios, buildNumber } };
};

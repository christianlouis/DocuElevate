// The Sentry serializer embeds the same Debug ID in the bundle and source map.
module.exports = process.env.EXPO_PUBLIC_SENTRY_DSN?.trim()
  ? require("@sentry/react-native/metro").getSentryExpoConfig(__dirname)
  : require("expo/metro-config").getDefaultConfig(__dirname);

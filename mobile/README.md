# DocuElevate Mobile App

Native mobile application for DocuElevate, built with **React Native** and **Expo** for iOS, Android, and Web.

## Features

- 🔐 **SSO Login** – authenticate via your DocuElevate server's OAuth2/SSO provider; an API token is auto-generated and stored securely in the device keychain
- 📷 **Camera Capture** – scan documents directly with the device camera
- 🖼️ **Photo Library** – select existing photos from the device's photo library for upload
- 📄 **File Picker** – upload PDFs, images, and Office documents from the device's Files app
- 🔗 **Share Extension** – send files from any app directly to DocuElevate via the iOS/Android share sheet
- 🔔 **Push Notifications** – receive real-time push notifications when documents finish processing (via Expo push notifications)
- 📂 **Document List** – browse and search your processed documents
- 👤 **Profile** – view account details and sign out
- 🌐 **Web** – run directly in the browser via Expo web (Metro bundler)

## Requirements

- Node.js 22.23.4+ (use [nvm](https://github.com/nvm-sh/nvm): `nvm use` in this directory)
- Expo CLI (`npm install -g @expo/cli`)
- Expo Go app on device (for development) **or** Expo Application Services (EAS) for production builds
- An Expo account: <https://expo.dev/>

## Setup

```bash
# 1. Install dependencies
cd mobile
npm install

# 2. Start the development server (choose a platform)
npx expo start          # interactive menu (iOS / Android / Web)
npx expo start --ios    # open directly in iOS Simulator
npx expo start --android # open in Android Emulator
npx expo start --web    # open in the browser
```

Scan the QR code with **Expo Go** on your iOS or Android device, or press `w` in the interactive menu to open the web build.

## Building

Production builds run on GitHub Actions with fastlane (see [CI/CD](#cicd)). EAS Build still works for a manual build, but costs money on Expo's paid plans:

```bash
# Install EAS CLI
npm install -g eas-cli

# Log in to Expo
eas login

# Build for iOS
eas build --platform ios

# Build for Android
eas build --platform android

# Build for both
eas build --platform all
```

> **Note:** The EAS project ID is already configured in `app.json` (`extra.eas.projectId`). You only need to run `eas init` if you are setting up a fork or a brand-new EAS project — in that case, replace the `extra.eas.projectId` value in `app.json` with the ID printed by `eas init`.

### iOS-specific

- An Apple Developer account is required for TestFlight and App Store distribution
- Update `eas.json` → `submit.production.ios` with:
  - `appleId`: your Apple ID email address
  - `ascAppId`: App Store Connect → App Information → Apple ID
  - `appleTeamId`: Apple Developer portal → Membership → Team ID
- Camera, photo library, and push notification usage descriptions are configured in `app.json`

### Android-specific

- **Android push notifications** require a `google-services.json` file from Firebase Console. This file is intentionally excluded from the repository (`.gitignore`). To enable FCM push notifications in your Android builds:
  1. Create a Firebase project at <https://console.firebase.google.com/>
  2. Add an Android app with the package name `org.docuelevate.mobile`
  3. Download `google-services.json` and place it in the `mobile/` directory
  4. Add `"googleServicesFile": "./google-services.json"` back to the `android` section of `app.json` before building
- The app runs and bundles correctly without `google-services.json`; only Android push notifications will be unavailable
- For Play Store submission: create a service account in Google Play Console, download the JSON key as `google-play-service-account.json`, and update `eas.json`

## CI/CD

iOS builds run on **GitHub Actions** (`.github/workflows/mobile-ios.yml`), not on Expo's paid cloud. The repository is public, so GitHub's standard macOS runners cost nothing.

On every push to `main` that changes `mobile/` (or by hand under *Actions → Mobile iOS build → Run workflow*), the workflow:

1. installs the dependencies with `npm ci` on a macOS runner with Xcode 27.1,
2. runs `fastlane ios release` (`mobile/fastlane/Fastfile`), which
   - asks App Store Connect for the newest build number and uses the next one,
   - runs `expo prebuild` (`app.config.js` passes the build number to the app and both extensions),
   - imports the distribution certificate into a temporary keychain,
   - fetches an App Store provisioning profile for the app and the two extensions (and creates one if none is valid),
   - builds the IPA and uploads it to TestFlight.

Put `[skip ios]` in the commit message to skip a build. The older `[skip eas]` still works.

Android is not built in CI at the moment.

### Secrets

The quickest way is the setup script on your Mac (needs `gh` and a logged-in `eas-cli`):

```bash
cd mobile && ./scripts/setup-ios-ci-secrets.sh
```

On Windows, use the PowerShell version (it installs Git, Node.js and the GitHub CLI with winget if they are missing and needs no checkout):

```powershell
$f = "$env:TEMP\setup-ios-ci-secrets.ps1"
irm https://raw.githubusercontent.com/christianlouis/DocuElevate/main/mobile/scripts/setup-ios-ci-secrets.ps1 -OutFile $f
powershell -ExecutionPolicy Bypass -File $f
```

Both scripts download the distribution certificate EAS has been using, pick up the newest `AuthKey_*.p8` from your Downloads folder, ask for the Issuer ID, and store all five secrets with `gh secret set`. To set them by hand instead, add them under *Settings → Secrets and variables → Actions → New repository secret*:

| Secret | Content |
|---|---|
| `ASC_KEY_ID` | Key ID of an App Store Connect API key (role *App Manager*) |
| `ASC_ISSUER_ID` | Issuer ID shown above the key list in App Store Connect → Users and Access → Integrations |
| `ASC_KEY_P8_BASE64` | The key's `.p8` file, base64-encoded: `base64 -i AuthKey_XXXX.p8 \| pbcopy` |
| `IOS_DIST_CERT_P12_BASE64` | Apple Distribution certificate with private key as `.p12`, base64-encoded |
| `IOS_DIST_CERT_PASSWORD` | Password of that `.p12` |

The certificate that EAS has been using can be downloaded with `npx eas-cli credentials -p ios` → *production* → *credentials.json: Download credentials from EAS to credentials.json*. The `.p12` and its password end up in `credentials.json` and `credentials/ios/`. Delete those local files after you have stored the secrets. The `.p8` key can only be downloaded once from Apple; if you no longer have it, create a new key.

### Building on your own Mac

With Xcode 27 and fastlane installed (`brew install fastlane`), set the five variables above in your shell and run `fastlane ios release` in `mobile/`.

### Version management

The build number comes from App Store Connect (newest TestFlight build + 1), so nothing is committed back to the repository. `ios.buildNumber` in `app.json` only applies to local builds without fastlane. The marketing version is `version` in `app.json`.

`eas.json` is kept so that a manual `eas build` still works if it is ever needed again.

## Configuration

No code changes are needed to point the app at a different server.  The server URL is entered by the user on the login screen and stored in the device's secure store.

## Authentication Flow

1. User enters the DocuElevate server URL on the login screen
2. The app makes an unauthenticated `GET /api/mobile/whoami` preflight. A `401` or `403` confirms that the server supports mobile login; a `404` stops the flow before opening the browser.
3. The app opens the server's `/login?mobile=1&redirect_uri=docuelevate://callback` URL in the system browser
4. The user authenticates (SSO / local login)
5. The server redirects back to `docuelevate://callback?token=<token>`
6. The app verifies the callback target and stores the returned token in the device's secure keychain (`expo-secure-store`)

## Push Notifications

The app uses **Expo Push Notifications** which route through Expo's servers to APNs (iOS) and FCM (Android) – no server-side APNs/FCM credentials are needed.

The Expo push token is sent to the backend after login via `POST /api/mobile/register-device` and the server uses it to deliver notifications when documents are processed.

## Project Structure

```
mobile/
├── app/                           # expo-router file-based routes
│   ├── _layout.tsx                # Root layout (AuthProvider + auth guard)
│   ├── (auth)/                    # Unauthenticated route group
│   │   ├── _layout.tsx            # Auth stack (no header)
│   │   ├── index.tsx              # Welcome screen
│   │   └── login.tsx              # Login screen
│   └── (tabs)/                    # Authenticated route group
│       ├── _layout.tsx            # Tab navigator (Upload / Files / Profile)
│       ├── index.tsx              # Upload tab
│       ├── files.tsx              # Files tab
│       └── profile.tsx            # Profile tab
├── App.tsx                        # Legacy file (not the entry point; see app/)
├── app.json                       # Expo configuration
├── eas.json                       # EAS Build configuration
├── package.json
├── tsconfig.json
└── src/
    ├── context/
    │   ├── AuthContext.tsx        # Authentication state management
    │   └── ShareContext.tsx       # Shared-file queue (iOS Share Sheet / Android Intent)
    ├── hooks/
    │   └── usePushNotifications.ts  # Push notification registration
    ├── screens/
    │   ├── WelcomeScreen.tsx      # Branded intro / onboarding
    │   ├── LoginScreen.tsx        # SSO login
    │   ├── UploadScreen.tsx       # Camera capture + photo library + file picker
    │   ├── FilesScreen.tsx        # Document list
    │   └── ProfileScreen.tsx      # User profile + sign out
    └── services/
        └── api.ts                 # DocuElevate API client
```

## Share Sheet (iOS) / Share Intent (Android)

The app registers itself as a share target so any file can be sent directly to DocuElevate from another app.

### iOS – how it works

The standalone native iOS Share Extension is the primary share path. It receives PDFs, mail text, URLs, and supported files in its own process, stages up to 10 items, and starts the upload right away (sharing is the confirmation). It sends files to the direct HTTPS `/api/ui-upload` endpoint using the scoped shared Keychain credential and reports success only after a queued task receipt or duplicate receipt. Raw `.eml` files are rejected before upload with guidance to share mail text, a PDF attachment, or print the mail as PDF. The extension is not implemented by `CFBundleDocumentTypes`.

To test the native extension repeatedly, use an EAS simulator build such as:

```bash
eas build --profile simulator-test --platform ios
```

The `simulator-test` profile contains a development client. Install the resulting artifact on the target simulator, start Metro with `npx expo start --dev-client`, connect the app, and sign in before exercising the iOS Share Sheet. Expo Go does not contain or validate the native Share Extension.

To use the native share extension:

1. Ensure the app is installed on the device.
2. Open a supported file or select mail text/attachment in Files, Mail, Safari, or another sharing app. Raw `.eml` files are intentionally rejected before upload; share the mail text, share a PDF attachment, or print the mail as PDF and retry. The native extension is limited to 10 items and says so when more are selected.
3. Tap the **Share** button → find **DocuElevate** in the share sheet's app row, or choose **Upload to DocuElevate** (German: **In DocuElevate hochladen**) in the action list below it. The action is a second extension (`DocuElevateActionExtension`, `org.docuelevate.mobile.action`) that runs the same `ShareViewController`; its files live in `modules/docuelevate-share/ios/action/`.
4. The native extension lists the staged items and uploads them right away. The app reports success only after the server returns a queued task or duplicate receipt.


#### iOS fallback: Open With and deep links

`app.json` declares `CFBundleDocumentTypes` with `LSHandlerRank: Alternate` for the fallback Open With/deep-link path. It lets iOS open a matching file in the main app via `application:openURL:options:`; it is not the native Share Extension implementation. The URL may arrive as a standard `file://` path or under the app's custom `docuelevate://` scheme.

The root layout (`app/_layout.tsx`) listens for incoming URLs via `Linking.addEventListener` (warm start) and `Linking.getInitialURL()` (cold start). If the URL uses the `docuelevate://` scheme it is rewritten to `file://` before being forwarded. Incoming files are stored in `ShareContext` and uploaded by `UploadScreen`.

##### Handling "unmatched route" errors from "Open In…"

iOS sometimes delivers the file path under the `docuelevate://` scheme:

```
docuelevate://private/var/mobile/Library/Mobile Documents/…/Invoice.pdf
```

expo-router strips the scheme and tries to match `/private/var/mobile/…` as an in-app route.  The catch-all `app/+not-found.tsx` intercepts this, detects the filesystem-path pattern, adds the file directly to `ShareContext`, and redirects to the Upload tab.  `UploadScreen` picks up the pending file and begins uploading automatically.  The `Linking` listener in the root layout may also fire for the same URL; `ShareContext` deduplicates by URI to prevent double uploads.

**Registered Open With file types:** PDF, images (JPEG / PNG / GIF / BMP / TIFF / WebP), plain text, Word (`.docx`, `.doc`), Excel (`.xlsx`, `.xls`), PowerPoint (`.pptx`, `.ppt`), and any other file (`public.data`).


> **Note:** `CFBundleDocumentTypes` with `LSHandlerRank: Alternate` supports the fallback Open With path and does **not** make DocuElevate the default app for any file type.

### Android – how it works

`app.json` declares `intentFilters` for `ACTION_SEND` and `ACTION_SEND_MULTIPLE` with `mimeType: "*/*"`.  When a user shares a file from another app and selects DocuElevate, Android delivers the content URI through the share intent, which is captured via `Linking.getInitialURL()` and processed the same way as on iOS.

## Backend API

The mobile app uses the following backend endpoints:

| Method   | Endpoint                            | Description                           |
|----------|-------------------------------------|---------------------------------------|
| `POST`   | `/api/mobile/generate-token`        | Exchange SSO session for API token    |
| `POST`   | `/api/mobile/register-device`       | Register Expo push token              |
| `GET`    | `/api/mobile/devices`               | List registered devices               |
| `DELETE` | `/api/mobile/devices/{id}`          | Deactivate device registration        |
| `GET`    | `/api/mobile/whoami`                | Get current user profile              |
| `POST`   | `/api/ui-upload`                    | Upload file for processing            |
| `GET`    | `/api/files`                        | List processed documents              |
| `GET`    | `/api/files/{id}`                   | Get processing status of a single file |

Authentication uses `Authorization: Bearer <api_token>` on all requests.

## Troubleshooting

### Mobile login says the server is unsupported

The app checks `/api/mobile/whoami` before opening the browser. If that endpoint returns `404`, update the DocuElevate server to a release with mobile API support and try again. Network errors are reported separately; check the URL and that the server is reachable from the device.

### `Session expired Local session` when running `eas build`

EAS CLI stores an Apple ID session locally to manage provisioning profiles and code-signing certificates. This session expires after several weeks.

**Quick fix (local):** Re-authenticate by running:

```bash
eas credentials
```

Select iOS → re-enter your Apple ID credentials when prompted.

**Recommended (CI / automation):** Switch to an [App Store Connect API Key](https://docs.expo.dev/app-signing/app-credentials/#app-store-connect-api-key) which does not expire automatically and works non-interactively:

1. Go to [appstoreconnect.apple.com → Users → Integrations → Keys](https://appstoreconnect.apple.com/access/integrations/api) and create a key with *Developer* or *App Manager* role.
2. Download the `.p8` file; note the **Key ID** and **Issuer ID**.
3. Run `eas credentials` → iOS → *Add an App Store Connect API key* and upload the `.p8` file.

Once an API key is stored in EAS, all future builds (local and CI) will use it automatically without requiring an Apple ID session.

### `[DEP0169] DeprecationWarning: url.parse()` during build

```text
(node:XXXXX) [DEP0169] DeprecationWarning: `url.parse()` behavior is not standardized…
```

This is emitted by EAS CLI itself when it runs on **Node.js 22 or later**, which deprecates `url.parse()`. It is a warning only and does not cause build failures on its own. The `eas.json` build profiles already suppress it via `"NODE_NO_WARNINGS": "1"` in their `env` sections.

To suppress the warning locally, either:

```bash
# Option A: Run with the warning suppressed
NODE_NO_WARNINGS=1 eas build --platform ios

# Option B: Switch to the pinned Node version (no warning on Node 20)
nvm use   # reads .nvmrc → Node 22.23.4
eas build --platform ios
```

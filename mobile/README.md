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

DocuElevate uses **EAS Build** for production binaries.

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

An EAS Cloud Workflow (`mobile/.eas/workflows/create-builds.yml`) runs automatically when changes inside `mobile/` are pushed to `main`:

1. **Path filtering** — only commits that modify files under `mobile/` trigger a build; backend-only changes are skipped.
2. **Parallel builds** — iOS and Android production builds run at the same time on EAS Build.
3. **Auto-submit to Apple** — after the iOS build succeeds, the workflow submits the binary to App Store Connect (TestFlight) using the credentials in `eas.json` → `submit.production.ios`.

> An [App Store Connect API Key](https://docs.expo.dev/app-signing/app-credentials/#app-store-connect-api-key) must be configured in EAS (`eas credentials`) for non-interactive submission.

### Version management

Build numbers (`ios.buildNumber` / `android.versionCode`) are managed **remotely** by EAS — see `eas.json`:

- `"appVersionSource": "remote"` — EAS tracks the current build number on its servers, so each CI build automatically receives a unique, incrementing number without committing changes back to the repo.
- `"autoIncrement": true` (production profile) — EAS bumps the build number before every production build.

The values in `app.json` are used as the **initial seed** when the remote version is first created; after that they are informational only. Use `eas build:version:get` / `eas build:version:set` to inspect or override the remote version.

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
2. Open a supported file or select mail text/attachment in Files, Mail, Safari, or another sharing app. Raw `.eml` files are intentionally rejected before upload; share the mail text, share a PDF attachment, or print the mail as PDF and retry. The native extension is limited to 10 items; iOS may cancel the share before launch when more than 10 files are selected.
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

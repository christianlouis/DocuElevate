# Mobile App

DocuElevate includes a native mobile application for iOS and Android built with **React Native** and **Expo**.  The app allows users to capture documents with the device camera, pick files from the device storage, and receive push notifications when documents finish processing.

## Features

| Feature | iOS | Android |
|---------|-----|---------|
| SSO login (OAuth2) | ✅ | ✅ |
| Local / basic auth login | ✅ | ✅ |
| QR code login (scan from web) | ✅ | ✅ |
| Auto-generated API token | ✅ | ✅ |
| Camera capture → upload | ✅ | ✅ |
| File picker upload | ✅ | ✅ |
| Multi-image selection from library | ✅ | ✅ |
| Share Sheet / Share Intent | ✅ | ✅ |
| Push notifications | ✅ | ✅ |
| Document list with full-text search (title, sender, OCR text) | ✅ | ✅ |
| File detail view: open/share document, destinations, content | ✅ | ✅ |
| Pre-login legal pages (GDPR) | ✅ | ✅ |
| Localization (EN, DE, ES, FR, IT) | ✅ | ✅ |
| Language selection | ✅ | ✅ |
| Dark mode | ✅ | ✅ |

## Getting Started (Development)

### Prerequisites

- Node.js 22.23.4 or later (use [nvm](https://github.com/nvm-sh/nvm): `nvm install` inside `mobile/` reads `.nvmrc` automatically)
- [Expo CLI](https://docs.expo.dev/get-started/installation/): `npm install -g @expo/cli`
- [Expo Go](https://expo.dev/client) app on your iOS or Android device (for development)
- A running DocuElevate server reachable from your device

### Run in development mode

```bash
cd mobile
npm install
npx expo start
```

Scan the QR code with **Expo Go** on your device.  On iOS you can also use the Camera app.

## Building for Production

Production iOS builds run on **GitHub Actions** with **fastlane** (`.github/workflows/mobile-ios.yml`, `mobile/fastlane/Fastfile`). The repository is public, so GitHub's standard macOS runners are free; Expo's paid cloud build (EAS) is no longer needed. The Expo SDK itself stays: it is open source and free.

> **Note:** The mobile app uses Expo SDK 58 with React Native 0.88 and requires iOS 16.4 or later. The workflow runs on the `xcode-27` runner with Xcode 27.1, so builds use the iOS 27 SDK that App Store Connect requires from April 2027. Apps built with the iOS 27 SDK must use the UIKit scene life cycle; Expo SDK 58 generates `SceneDelegate.swift` during prebuild, so keep custom native code out of `AppDelegate.swift`.

To build on your own Mac instead, install Xcode 27 and fastlane, set the secrets listed below as environment variables, and run `fastlane ios release` in `mobile/`. `eas build` still works for a one-off build but is billed by Expo.

## Automated CI/CD

The **Mobile iOS build** workflow builds and uploads the app to TestFlight:

- **Trigger:** pushes to `main` that change `mobile/`, or a manual run under *Actions*. `[skip ios]` (or the older `[skip eas]`) in the commit message skips it.
- **Build:** `fastlane ios release` runs `expo prebuild`, signs the app and both extensions with an App Store profile per bundle ID (fetched or created through the App Store Connect API), and builds the IPA.
- **Upload:** the IPA goes to **App Store Connect**, appears in **TestFlight** and can be promoted to the App Store from there.
- **Android** is not built in CI at the moment.

The workflow needs five repository secrets: `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_P8_BASE64` (App Store Connect API key, role App Manager) and `IOS_DIST_CERT_P12_BASE64`, `IOS_DIST_CERT_PASSWORD` (Apple Distribution certificate). `mobile/README.md` explains how to get them, including how to download the certificate EAS used so far.

The current certificate expires on 2027-03-14. The workflow `.github/workflows/ios-certificate.yml` checks the date every Monday. From 45 days before the end it opens an issue with the renewal steps, from 30 days before the end its run also fails. App builds are not held up by it.

GitHub validates dependency updates with the pinned `.nvmrc` Node version, `npm ci --ignore-scripts --engine-strict`, Expo package and prebuild configuration checks, lint, type checking, the mobile auth/share tests, and Metro exports for iOS and Android. For security updates, compare all locked copies of an affected package with the advisory's version range. Keep Expo SDK upgrades aligned with its native dependency versions and verify them with Android and iOS builds before promoting the resulting binaries.

Expo SDK 58's mobile lockfile keeps the Expo and React Native native modules on their bundled versions. When changing security overrides, verify the clean install on the pinned Node version and export both platform bundles.

Metro is resolved by the Expo SDK rather than a repository-wide version override, so its package family stays aligned with Expo's supported release.

### Version Management

The build number is the newest TestFlight build number plus one, read from App Store Connect at build time. `mobile/app.config.js` passes it to the app (`CFBundleVersion`), and the share plugin copies it into both extensions, so all three bundles always match. Nothing is committed back to the repository. The marketing version is `version` in `app.json`; `ios.buildNumber` there only applies to local builds without fastlane.

## Authentication

### SSO Login Flow

The mobile app uses the server's existing OAuth2/SSO setup:

1. User enters the DocuElevate server URL on the login screen.
2. The app probes `GET <server>/api/mobile/whoami` without credentials. A JSON `401` or `403` is treated as mobile API support; a `404` stops before the browser opens. A successful response must contain a user profile, avoiding HTML proxy login pages.
3. The app opens `<server>/login?mobile=1&redirect_uri=docuelevate://callback` in the **system browser** (Safari / Chrome Custom Tabs).
4. The user authenticates via SSO or local credentials.
5. After successful authentication the server mints a long-lived API token and redirects the browser to `docuelevate://callback?token=<token>`.
6. `WebBrowser.openAuthSessionAsync` intercepts the `docuelevate://` deep link; the app validates its target and stores the token securely in the device's keychain (`expo-secure-store`).

> **Security note:** The `redirect_uri` is validated server-side; only URIs with the `docuelevate://` custom scheme (production) or the `exp://` scheme (Expo Go development) are accepted, preventing open-redirect attacks.

If the callback returns without a token, the app reports an incomplete mobile login and does not attempt to reuse a browser session cookie. Update the server if this persists; the mobile flow requires the token-bearing callback.

### Testing in Expo Go

When developing with **Expo Go** the app does not have the `docuelevate://` custom URL scheme registered.  The auth flow adapts automatically:

### iOS Share Extension

The standalone iOS build includes a native DocuElevate share target (`org.docuelevate.mobile.share`). From Files, Mail, Safari, or Photos, share a PDF, attachment, selected text, or URL and choose DocuElevate. Mail text and selected text are rendered into uniquely named, wrapped and paginated PDFs; PDF attachments remain PDFs. The extension stages at most 10 items (50 MB per item, 100 MB total), preserves share-sheet order, and starts uploading to the direct HTTPS `/api/ui-upload` endpoint as soon as the items are staged (sharing to DocuElevate is the confirmation; there is no extra Upload button). Raw `.eml`/`message/rfc822` files are intentionally rejected before upload; share the mail text, share a PDF attachment, or print the mail as PDF and retry. The extension is offered for any shared data (files, PDFs shared as data, photos, text, links); selecting more than 10 items opens it with a message to pick at most 10. A share completes only after a queued response with a task ID or a duplicate receipt; redirects are refused.

The extension shows the DocuElevate mark, the signed-in server and a list of the staged files with their sizes, with upload progress below. If a Tribe is chosen, a line says where the upload goes. The extension asks the server for it while it prepares the files and waits at most five seconds; without an answer it shows no line and the upload stays in your personal space. On success it briefly confirms the upload and closes; **Cancel** stops the upload, and failed items can be retried. Texts follow the device language (German or English; other languages fall back to English), because the extension cannot read the language chosen inside the app.

The same upload screen is also available as an action (`org.docuelevate.mobile.action`): in the share sheet's list of actions, below the app row, choose **In DocuElevate hochladen** / **Upload to DocuElevate** (shown with the DocuElevate folder glyph). It accepts files and attachments only (up to 10). If it is missing, scroll to **Edit Actions…** at the bottom of the share sheet and enable it there.

The app synchronizes the active server URL, API token, and owner ID into a shared iOS Keychain access group while retaining its default Keychain group for Expo SecureStore. The extension has no access to app storage, browser cookies, UserDefaults, or files for credentials. Sign-out, a session the server refuses at start, and changing server clear the shared record. Without a connection at start the session is kept for the next start. Retrying failed items rereads the shared credential and stops if the server or account has changed. Cancelling removes staged multipart and temporary files. Expo Go and Android continue to use the existing app-only authentication flow; a development build is required to test the iOS share target.

1. `Linking.createURL('callback')` returns an `exp://` URI pointing at the local dev server (e.g. `exp://192.168.1.5:8081/--/callback`).
2. This URI is sent to the server as `redirect_uri`; the server accepts it alongside the production `docuelevate://` scheme.
3. After successful authentication the server redirects back to the `exp://` URI.
4. `WebBrowser.openAuthSessionAsync` intercepts the deep link and the Expo Go app receives the token.

No extra configuration is needed — just run `npx expo start` and scan the QR code with the **Expo Go** app.

### AI permission

Apple wants an explicit permission before personal data goes to outside AI services (guideline 5.1.2(i)). After
sign-in the app asks an account that never decided: "May AI read your documents?", with the names of the services from
`/api/data-processors` and two equal answers. The answer is the account's own AI switch (`ai_processing_enabled` in
`/api/profile`), so it also holds on the web, and the profile screen has a switch for it. The question does not appear
when the instance or a Tribe of the account has AI off, or when no AI service is listed (`ai_consent_open`).

### QR Code Login Flow

As an alternative to SSO, users can log in by scanning a QR code displayed in the web UI:

1. The authenticated web user navigates to **Profile → Security & Sessions → Log in on mobile via QR code**.
2. A QR code is displayed containing an HTTPS challenge URL: `https://<server>/qr-login?token=<challenge_token>`.
3. In the mobile app, the user taps **Scan QR Code to Login**, which opens the device camera.
4. The app scans the QR code, checks it matches the server origin selected during login, asks for confirmation, and calls `POST /api/qr-auth/claim`.
5. An API token is issued and stored securely — no need to enter the server URL manually.

> **Note:** QR login requires an HTTPS server and an explicitly selected server origin; custom URL schemes are not accepted for challenge claims.

### Code from a mail

Invited members without a sign-in of their own can use a one-time code from a mail ([User Guide](UserGuide.md)). The code is typed on the server's sign-in page (`/app-login`), which the app opens in its own browser window, so the token comes back the same way as with SSO. There is deliberately no `docuelevate://` link in the mail: another app could register that scheme and catch it. The server offers this only when `MOBILE_APP_URL` is set.

### Auto-generated Mobile Token

When the mobile app completes login it automatically creates a named API token (`"Mobile App – <device name>"`) via `POST /api/mobile/generate-token`.  This token:

- Works identically to tokens created manually in the web UI.
- Is shown in the **API Tokens** page (`/account/api-tokens`) and can be revoked there.
- Is stored in the device's secure keychain, never in plain storage.

## Push Notifications

Push notifications are delivered via the **Expo Push Notification** service, which routes through Apple Push Notification service (APNs) for iOS and Firebase Cloud Messaging (FCM) for Android.

**No server-side APNs/FCM credentials are required** – Expo's servers handle the provider integration.

### How it works

1. After login, the app requests notification permission from the operating system.
2. If granted, the app obtains an **Expo Push Token** (`ExponentPushToken[…]`).
3. The token is registered with the backend via `POST /api/mobile/register-device`.
4. When a document finishes processing, the server sends a push notification to all registered devices for that user.
5. Tapping the notification opens the document's details in the app (the payload carries `file_id`).
6. Two more events tell you when a document needs you: `document.needs_review` (a review item was created) and `document.delivery_failed` (a destination upload ended in a final failure; a destination that is only paused sends nothing). The text holds counts only ("3 documents need your review"), never a filename or sender. There is at most **one push per user, event type and 15 minutes**, so a stack scan with 30 review items sends one push. Without Redis nothing is sent. The payload carries `item_id`, `kind` and `url` of the question, and a tap opens it in the [conversation](#needs-you-as-a-conversation). On servers without questions `list` (`review` or `delivery`) opens that list instead.
7. Push for the two new events is on by default. Turn one off with a preference on the channel `push`: `PUT /api/user-notifications/preferences` with `{"event_type": "document.needs_review", "channel_type": "push", "is_enabled": false}`. E-mail and webhook stay off until you add a target for them.
8. When the question is the only new one of the last 15 minutes, the notification offers its answers as buttons ("Looks right", "Try again"). Answering needs an unlocked phone, but not the open app. If the answer does not arrive, a second notification leads to the question. With several new questions there are no buttons, because the notification could not say which one they answer.

### "Needs you" as a conversation

The *Needs you* tab asks one open question at a time, the oldest first. A tapped notification puts its question first.

- Each question shows the document's title, a picture of its first page and the answers, each with one sentence about what it does. One answer may be marked *Recommended*, with the reason below. Private documents and those from protection level D1 on have no picture.
- After an answer the app says what happened ("Done, sent again to Dropbox.") and asks the next question.
- *Later* asks the same question again tomorrow, in 3 days or in a week.
- Questions of assistants can also be answered in your own words. Decisions about tax entries are made on the web page, which shows what they do.
- What is wrong stands in the question, also when no answer is recommended. A letter that did not reach one storage has the same ways out as on the web, for example sending it in parts, and never *Try again* where that cannot help.
- *Correct the details* opens the form with one button: *Looks fine* while nothing is changed, *Save* as soon as something is. The way back leads to where you came from.
- Matters without a screen in the app open on the web.
- *Send a document* scans, or takes photos and files, and uploads them without leaving the conversation.

The lists of failed, undelivered and unreviewed documents are below. The last two hold the documents of the current round with what is doubtful or went wrong; older ones that can wait are on the web page. The number on the tab counts the current round and what failed in the last 14 days. The app reads the questions from `GET /api/attention/items?order=oldest` and answers with `POST /api/attention/items/{id}/answer`.

### Managing registered devices

Users can see and remove their registered devices from the **Profile** tab in the app, or via the API:

```bash
# List registered devices
curl -H "Authorization: Bearer <token>" https://your-server/api/mobile/devices

# Remove a device
curl -X DELETE -H "Authorization: Bearer <token>" https://your-server/api/mobile/devices/<id>
```

## Document List

The **Files** tab shows each document's AI title, sender and document type (from `GET /api/files`, fields
`document_title`, `sender`, `document_type`) instead of the raw file name. The search box first queries the
full-text index (`GET /api/search`, Meilisearch). If the index is not configured or finds nothing, it falls
back to the file name and title search of `GET /api/files?search=`. The list reloads whenever the tab is opened.

## The Tribe You Work In

If you belong to a Tribe, **Profile → Settings** has the same selector as the menu on the web: **All Tribes**, your
personal space and each of your Tribes. The choice is stored for your account, so changing it here changes it on the web
and the other way round. The app asks for it whenever it is opened and when you open the profile. Without a Tribe the
app shows nothing about it.

- **Uploads** go to the chosen Tribe. A line on the upload screen and in the share extension says so. There is no extra
  step. Phone folders send by themselves, so they do not follow the choice and stay in your personal space.
- **Lists and search** show only documents of the chosen Tribe, with a line that says so. The questions under
  *Needs you* still cover everything.
- Members connected by a Tribe admin (without their own sign-in) have no selector.

Every request names the Tribe the app shows, in the header `X-DocuElevate-Tribe`. The server checks the membership and
uses that Tribe instead of the stored choice, so an upload goes where the label says even if the choice was changed on the
web a moment ago. Requests with an API token but without the header, such as those of older app versions, are not
limited, and their uploads stay in the personal space. The server ignores the header for tokens with limited scopes.

If the server refuses an upload with HTTP 402, for example because the plan has ended, the app, the share extension and
the phone-folder card show the reason the server gives.

## Uploading Documents

### Scanning Documents

1. Open the **Upload** tab.
2. Tap **Scan**.
3. The system document scanner opens (VisionKit on iOS, ML Kit on Android). It finds the page edges, straightens
   the page, and lets you add more pages.
4. Tap **Save**. All pages are combined into one PDF (`Scan YYYY-MM-DD HH-MM.pdf`) and uploaded as one document.

The scanner is a native module (`react-native-document-scanner-plugin`). A build without it, such as Expo Go,
falls back to taking a single photo. Page images are combined on the device with `pdf-lib`. Before that, each
page is scaled down to at most 2200 px on its long side (about 200 dpi on A4) and saved as a JPEG at 60 % quality
with `expo-image-manipulator`, so a page is a few hundred KB instead of several MB. That keeps uploads fast on slow
connections and is still sharp enough for OCR.

Uploads from the app (scan, photos, files) are sent with `FileSystem.uploadAsync` from `expo-file-system`, which
builds the multipart body natively from the file on disk. They do not use `fetch`: since Expo SDK 58 the global
`fetch` is `expo/fetch`, which cannot send a file from a URI in `FormData`. The share extension uploads in its own
native code and is not affected.

If an upload fails, the upload list shows a short technical reason in grey under the error message (for example
`HTTP 413` or `TypeError: Network request timed out`). Include this reason when reporting a failed upload.
Handled upload failures are outside the scope of crash reporting.

### Photo Library

1. Open the **Upload** tab.
2. Tap **Photos**.
3. Select one or more photos from the device's photo library (multi-selection is supported).
4. All selected images are uploaded and queued for processing.

### File Picker

1. Open the **Upload** tab.
2. Tap **Files**.
3. Browse to and select one or more files (PDF, DOCX, images, etc.).
4. Files are uploaded and queued for processing.

### Share Sheet (iOS) / Share Intent (Android)

The native iOS Share Extension is the primary iOS share path; Android continues to use its share intents:

1. Open a file in Files, Mail, Safari, or any other app.
2. Tap the **Share** button (iOS) or **Share** (Android).
3. Find and tap **DocuElevate** in the share sheet.
4. On iOS, the upload starts right away. The extension reports success only after a queued task receipt or duplicate receipt. Android continues through the app upload flow.

> **Note:** The app must be installed on the device for it to appear in the share sheet.

#### iOS fallback: Open With and deep links

`app.json` declares `CFBundleDocumentTypes` (with `LSHandlerRank: Alternate`) inside the iOS `infoPlist`. This supports the fallback Open With/deep-link path; it is not the native Share Extension implementation. When the user opens a matching file with that fallback, iOS opens the main app with a URL via `application:openURL:options:`.

The URL may arrive as a standard `file://` path **or** under the app's custom `docuelevate://` scheme (e.g. `docuelevate://private/var/mobile/Library/…/file.pdf`).  The root layout detects the custom-scheme form and rewrites it to a `file://` URL before forwarding it to the Upload screen through `ShareContext`.

##### Handling "unmatched route" errors from "Open In…"

iOS sometimes delivers the file path under the `docuelevate://` scheme, e.g.:

```
docuelevate://private/var/mobile/Library/Mobile Documents/…/Invoice.pdf
```

expo-router strips the scheme and tries to match `/private/var/mobile/…` as an in-app route.  Because no such route exists, it previously threw an **"unmatched route docuelevate://"** error and the upload never completed.

The fix is a catch-all `+not-found.tsx` route (see `mobile/app/+not-found.tsx`).  When expo-router cannot match the path, it renders this screen instead.  The screen detects that the path is a filesystem path rather than a real in-app route, adds the file directly to `ShareContext`, and redirects to the Upload tab.  `UploadScreen` picks up the pending file and begins uploading automatically.  The `Linking` listener in the root layout may also fire for the same URL; `ShareContext.addPendingFile` deduplicates by URI so the file is only uploaded once.

##### File accessibility and local caching

Shared files may reference paths outside the app's sandbox or use security-scoped URLs that React Native's `fetch` cannot read directly.  To guarantee reliable uploads:

- **`LSSupportsOpeningDocumentsInPlace`** is set to `false` in `app.json`, which tells iOS to copy shared files into the app's `Documents/Inbox` directory before handing them to the app.
- **`UploadScreen`** uses `expo-file-system` (`FileSystem.copyAsync`) to copy any `file://` URI that is outside the app's cache/documents directory to a local cache path before uploading.  This ensures the file is readable regardless of its origin.
- **MIME type inference**: Both `+not-found.tsx` and the `Linking` handler in `_layout.tsx` infer the MIME type from the file extension (e.g. `.pdf` → `application/pdf`) so the server receives a correct `Content-Type` instead of `application/octet-stream`.

##### Native extension boundary

The native share extension is the primary standalone iOS path and runs in its own process with the scoped shared Keychain record described above. Expo Go supports the development deep-link fallback, but it does not include or validate the native share extension; use a development or production native build for share-extension testing.

#### Android implementation

`app.json` declares `ACTION_SEND` and `ACTION_SEND_MULTIPLE` intent filters for `mimeType: "*/*"` in the `android.intentFilters` section.  Incoming content URIs are received the same way as on iOS.

#### Upload status polling

After a file is uploaded the app polls `/api/files?search=<filename>` every 5 seconds to find the corresponding `FileRecord`, then polls `/api/files/{id}` to track the processing status in real time.  Polling stops automatically once the status reaches a terminal state (`completed`, `failed`, or `duplicate`).

#### Retrying failed uploads

If a file upload fails (e.g. due to network issues or a server error), the failed item stays visible in the upload list with an error message and a **"Tap to retry"** hint.  Users can retry the upload in two ways:

- **Tap** the failed item to immediately retry the upload.
- **Long-press** the failed item to see a confirmation dialog with a **Retry** option.

The retry re-uses the original file URI so no re-selection is needed.

### Phone folders as a source (iOS)

On the Upload tab, **Phone folder → Choose folder** lets you pick a folder on the phone, for example
Downloads or a folder in Files. **Add another folder** adds as many more as you need. Each folder has its own first
scan, progress and result; folders upload one after another.

If the folder has subfolders, the app asks which documents should be uploaded before it reads anything:

- **Only this folder:** documents that lie directly in it, for example in the top level of iCloud Drive. Tick single
  subfolders to add them. Subfolders you create later stay out.
- **With subfolders:** everything below it, including subfolders you create later. Untick single subfolders to leave
  them out.

The arrow next to a subfolder opens it, so you can also choose deeper folders. A tick applies to everything below it
until a deeper folder differs. **Choose subfolders** on the card changes the choice at any time, also while the folder is
being uploaded: the app stops after the current file and starts over with the new choice. Documents that are already
uploaded stay in DocuElevate. After the first upload was confirmed, documents in newly added subfolders go up without
asking. Folders added before this choice existed keep all their subfolders.

1. **First scan:** the app lists the documents it found (PDF, images, Office and text files; the
   rest is ignored) with count and size. Untick what should stay on the phone only, then tap **Upload**.
   Unticked files are remembered and never uploaded automatically.
2. **Afterwards:** every time you open the app, new or changed documents in the folder are uploaded without
   asking. **Check now** runs the same scan by hand. See *In the background* below for what happens while the app is
   not open.
3. Files are uploaded through the bulk upload API (`/api/uploads/batches`, `/preflight`, `/files`). The app asks
   the server by SHA-256 checksum first, so a document already in DocuElevate is not uploaded again.
   Sorting and routing then work as for any other upload.
4. **While it runs**, the card shows how many documents are done, a progress bar and the current file. Files are
   checked and uploaded in groups of ten, so the first documents arrive after a few seconds even for a large folder.
   While a folder is being read, the card counts the files looked at. A file that cannot be read within two minutes
   counts as failed and is tried again on the next scan. The card also says how many documents were new and how many were
   already in DocuElevate. Files the server does not accept (type, damaged content, size) are listed with the reason and
   left alone until they change or you tap **Check now**. A folder can be removed at any time, also while it is busy.
5. **Folders inside folders:** if you add both iCloud Drive and a folder inside it, the inner folder is left out of the
   iCloud Drive scan. One scan returns at most 5,000 documents, so leave out large subfolders you do not need.

Files on the phone are only read: never moved, changed or deleted. Progress is saved after every file, so a
large first scan continues where it stopped when the app was closed; a failed upload is tried again on the next
scan. Files stored only in iCloud come last, because iOS has to download each one before it can be read. **Stop using folder** forgets that
folder and deletes nothing.

**In the background:** iOS decides how long an app may run while it is not on screen, so there are two ways:

- **Uploads that are running when you leave the app** go on. From iOS 26, five or more documents appear as a system
  activity with progress, which you can stop there; iOS may still end it, for example when it needs the resources. Older iOS versions,
  and small uploads, get about half a minute.
- **While the app is closed**, iOS wakes it now and then (at most hourly, usually at night or while charging) to look
  for new documents. This needs *Background App Refresh* to be on for DocuElevate.

Closing the app in the app switcher stops both until you open it again. Whatever is left goes up the next time the app
runs. So that this works on a locked phone, the sign-in token is kept in the keychain as readable after the first unlock
since the phone was started.

Native code: `mobile/modules/docuelevate-folder` (one security-scoped bookmark per folder). The choice of
subfolders is in `mobile/src/services/subfolders.ts` and, for the scan itself, in `SubfolderRules.swift` with the same logic.

## Document Search

The **Files** tab includes a search bar at the top that lets users search through their processed documents by filename. Searches are debounced (400ms) to avoid excessive API calls. Clear the search with the ✕ button to return to the full list.

## File Detail View

Tapping any document in the **Files** tab opens a detail view that starts with the document itself:

- **Title and status**: the AI-extracted title (or the filename), document type and date, and a colour-coded status
- **View document**: downloads the processed PDF (or the original upload if no processed copy exists) and shows it in an in-app viewer on iOS. On Android it opens in a viewer app.
- **Share**: hands the document to the system share sheet, for example to save it to Files or send it by mail
- **Stored in**: every storage destination (Dropbox, Google Drive, Paperless-ngx, personal integrations, …) with its logo, delivery status and error, if any. The owner sees a copy that went to a person the document is for as, for example, "Dropbox of Julia"; everybody else sees "Another storage place"
  - Tapping a destination opens the document there when a link is known (in the provider's app if installed, otherwise in the browser). Links are recorded for personal destinations at upload time: Google Drive, OneDrive and SharePoint (provider web link), Dropbox (`dropbox.com/home/…` preview; points to the wrong folder for apps with "App folder" access), Paperless-ngx (document page on the configured host), Nextcloud (folder in the Files app), WebDAV (file URL), Notion (page), and AWS S3 (console; not for S3-compatible endpoints). FTP, SFTP, email, iCloud and rclone have no link. Documents uploaded before this feature have no link until they are delivered again.
- **About this document**: sender, recipient, document date, amount, type and tags from the AI metadata
- **Content**: an excerpt (first 2,000 characters) of the recognised text, expandable in place
- **Technical details** (collapsed): file size, MIME type, upload date, hash, last step and the processing log

Pull-to-refresh updates the detail view. The data comes from `GET /api/files/{id}`, which returns `document`,
`destinations`, `text_excerpt` and `text_length` in addition to the technical fields. Older servers omit these
fields, and the app then shows only the sections it has data for.

## Legal & Compliance

### GDPR & Apple App Store Compliance

Privacy Policy, Terms of Service, and Imprint links are accessible **before login** from both the **Welcome Screen** and the **Login Screen**. This ensures compliance with:

- **GDPR** (General Data Protection Regulation) – users must be able to review the privacy policy before providing personal data
- **Apple App Store Review Guidelines** – apps must provide accessible privacy information before account creation

Post-login, the same links are available in the **Profile** tab under the "Legal" section.

## Localization (i18n)

The mobile app supports twelve languages (English, German and the ten
[core languages](InternationalizationGuide.md#core-languages)) with automatic device-locale detection:

| Language | Code | Status |
|----------|------|--------|
| English | `en` | ✅ Complete |
| German (Deutsch) | `de` | ✅ Complete |
| Spanish (Español) | `es` | ✅ Complete |
| French (Français) | `fr` | ✅ Complete |
| Italian (Italiano) | `it` | ✅ Complete |
| Portuguese (Português) | `pt` | ✅ Complete |
| Dutch (Nederlands) | `nl` | ✅ Complete |
| Polish (Polski) | `pl` | ✅ Complete |
| Czech (Čeština) | `cs` | ✅ Complete |
| Danish (Dansk) | `da` | ✅ Complete |
| Swedish (Svenska) | `sv` | ✅ Complete |
| Finnish (Suomi) | `fi` | ✅ Complete |

### How it works

Language priority (highest to lowest):

1. **Server preference** — `preferred_language` returned by `GET /api/mobile/whoami` on login or app resume.  Allows a language set on the desktop web interface to propagate to mobile automatically.
2. **AsyncStorage** — the last language explicitly selected on the device, used as an offline fallback when the server is unreachable.
3. **Device locale** — detected via `expo-localization` on first launch.
4. **English** — final fallback when none of the above match a supported locale.

When a user selects a language on mobile the choice is:
- Applied immediately to all screens (via `LocaleContext`)
- Persisted locally to AsyncStorage
- Synced to the server via `POST /api/i18n/language` (fire-and-forget), so the next desktop login reflects the same preference.

> **Note**: If the server's preferred language is not supported by the mobile app (e.g. a locale added to the web frontend but not yet translated for mobile), the mobile app falls back to the next priority in the list above.

### Adding a new language

1. Choose the language code, for example `ro` for Romanian
2. Create `mobile/src/i18n/ro.json` with `python scripts/translate_texts.py --mobile --languages ro --apply` (see
   [Filling the Other Languages](InternationalizationGuide.md#filling-the-other-languages))
3. Import the new file in `mobile/src/i18n/index.ts`
4. Add it to the `translations` object and `getSupportedLanguages()` array
5. Add the code to `test_iphone_app_texts_are_complete` in `tests/test_translate_texts.py`

## New Interface

The app has the start page, the question page and the Tribe compartments of the [new interface](NewInterface.md) beside
its previous screens. It follows the same switch as the web: `UI_INTERFACE_MODE` for the instance, and
**Profile > New interface** for the account, which also changes the web. Switching needs no new sign-in.
The previous screens have a *New view* button in their header that does the same. *Needs you*, its lists and the form
for correcting details look the same in both.

**Ways back**

1. **Account:** switch off *New interface* in the profile.
2. **After a crash:** every new screen leaves a mark on the phone while it opens (`src/utils/interfaceGuard.ts`). If a
   screen cannot be drawn, or the mark is still there on the next start, the app shows the previous screens and offers
   *Try again*. A new app version gets a new chance by itself. Going to the background within the first five seconds
   does not count as a crash.
3. **Remotely:** `UI_INTERFACE_MODE=off` brings every app back to the previous screens the next time it is opened. No
   app release is needed.

Tapping a compartment lists its letters. *New*, *To settle*, *Shared* and *All* limit the list; a compartment with new
letters opens with *New*. Circles with initials show who else has a letter, and a yellow button below it leads to its open
question. The buttons and circles need a server of the same version or newer; without them the list is as before.

An answer on the question screen is sent after ten seconds, with the next answer, or when you leave the screen or the
app, so it can be undone until then (`src/utils/pendingAnswer.ts`). Search, upload, profile and the details of a letter
are the previous screens. Inviting people and changing storages opens the web page.

## Signed In With the Wrong Account

A new account is asked to set itself up first. If that is not the account you wanted, tap **Sign in with another
account** at the top of that screen. It shows which account is signed in, signs you out and brings you back to the
sign-in. You do not have to finish the setup, and nothing is saved. Google and Microsoft then ask which account to use.

## User Settings

The **Profile** tab includes a **Settings** section where users can:

- **Change language**: Select from the supported languages (see [Localization](#localization-i18n))
- **Choose the Tribe to work in**, see [The Tribe You Work In](#the-tribe-you-work-in)
- View server connection details
- Access legal documents (Privacy Policy, Terms of Service, Imprint)
- Sign out or delete their account

## Mobile API Endpoints

The backend exposes a dedicated `/api/mobile/` namespace:

| Method | Endpoint | Auth | Description |
|--------|----------|------|-------------|
| `POST` | `/api/mobile/generate-token` | Session | Exchange SSO session for API token |
| `POST` | `/api/mobile/register-device` | Bearer | Register Expo push token |
| `GET` | `/api/mobile/devices` | Bearer | List registered devices |
| `DELETE` | `/api/mobile/devices/{id}` | Bearer | Deactivate a device |
| `GET` | `/api/mobile/whoami` | Bearer | Get current user profile (includes `preferred_language`) |
| `POST` | `/api/i18n/language` | Bearer | Sync language preference to server |
| `GET`, `PUT` | `/api/tribes/active` | Bearer | Read and choose the Tribe to work in |
| `GET` | `/api/branding` | Bearer | Own name, logo and colours, see [Your own look](howto/Branding.md#in-the-iphone-app) |

All other API endpoints (file upload, file listing, etc.) work with Bearer token authentication.

### POST /api/mobile/generate-token

Exchanges an active web session (cookie) for a permanent API token suitable for use in the mobile app.

**Request:**
```json
{ "device_name": "John's iPhone" }
```

**Response (201):**
```json
{
  "token": "de_AbCdEfGhIjKl...",
  "token_id": 42,
  "name": "Mobile App – John's iPhone",
  "created_at": "2026-03-10T09:30:00Z"
}
```

> ⚠️ The `token` value is returned **once only**.  Store it in the device's secure keychain immediately.

### POST /api/mobile/register-device

Registers an Expo push token for the authenticated user.

**Request:**
```json
{
  "push_token": "ExponentPushToken[xxxxxxxxxxxxxxxxxxxxxx]",
  "device_name": "John's iPhone",
  "platform": "ios"
}
```

Supported platforms: `ios`, `android`, `web`.

Re-registering the same token is safe (idempotent).

### GET /api/mobile/whoami

Returns the current user's profile, including the server-stored language preference.

**Response (200):**
```json
{
  "owner_id": "john@example.com",
  "display_name": "John Doe",
  "email": "john@example.com",
  "avatar_url": "https://www.gravatar.com/avatar/...",
  "is_admin": false,
  "preferred_language": "de",
  "interface": "classic",
  "interface_switchable": false
}
```

`preferred_language` is `null` when no preference has been saved.  The mobile
app applies this value on login / app resume, falling back to AsyncStorage and
then the device locale when it is `null` or unsupported.

## Configuration

No server-side configuration is required to enable the mobile app.  The Expo push notification routing does not need FCM or APNs credentials on the server.

If you wish to use **direct FCM/APNs** without Expo's relay, replace the `send_expo_push_notification` function in `app/utils/push_notification.py` with your own implementation.

### Optional mobile crash reports

Crash reporting is off unless the app is built with `EXPO_PUBLIC_SENTRY_DSN`. This is independent of the
server's `SENTRY_DSN`. The app reports unhandled JavaScript errors and native crashes. The iOS Share and Action
extensions each start the native SDK in their own process. They can report crashes even if the app is closed.

1. Use the public HTTPS DSN from the `docuelevate-mobile` Sentry project as `EXPO_PUBLIC_SENTRY_DSN`.
   It is compiled into the app. For automated releases, supply it as a repository secret to the release step.
2. To symbolicate reports, give that build step a separate `SENTRY_AUTH_TOKEN` secret with permission to
   upload artifacts and supply the organization slug as `SENTRY_ORG`. Never prefix the token with
   `EXPO_PUBLIC_`. With both the DSN and token set, Fastlane enables the Sentry Xcode build phases for the
   archive's JavaScript source map and native debug symbols (dSYMs). Without the token, uploads are disabled.
3. Use a clean native build whenever you add, remove or change the DSN. Fastlane already runs
   `npx expo prebuild --platform ios --clean`. The SDK version follows
   [Expo SDK 58's compatibility list](https://raw.githubusercontent.com/expo/expo/sdk-58/packages/expo/bundledNativeModules.json).
   See [Sentry's Expo guide](https://docs.sentry.io/platforms/react-native/guides/expo/sourcemaps/uploading/expo/)
   for details on the build phases.

The app and extensions use the same release, for example `org.docuelevate.mobile@1.2.3+51` for version 1.2.3,
build 51. Reports retain stack locations and build details. They omit request data, document names, account
details and breadcrumbs. Session replay, screenshots and performance tracing are disabled. The public
[`/data-processors`](https://app.docuelevate.org/data-processors) page lists this optional use separately.
Before distributing an enabled build, update the App Store privacy label to declare crash data for app
functionality, unlinked to identity and unused for tracking.

**Device check.** In an enabled TestFlight build, long-press the version at the bottom of **Profile**.
Check for `DocuElevate mobile test error` in the mobile Sentry project. Match the release to the installed
version and build, verify the stack is symbolicated and check that no document or account information appears.
Use only synthetic files for separate native crash checks in a disposable development build with the debugger
detached. Reopen the affected app or extension so it can send a pending report. Check both share sheet entries
and the app separately. A profile test verifies JavaScript reporting only.

## Project Structure (mobile/)

```
mobile/
├── App.tsx                      # Root component (legacy, not used at runtime)
├── app/                         # Expo Router file-based routes
│   ├── _layout.tsx              # Root layout (AuthGuard + providers)
│   ├── index.tsx                # Root redirect → /(auth)/
│   ├── (auth)/                  # Unauthenticated route group
│   │   ├── _layout.tsx          # Stack navigator (headerless)
│   │   ├── index.tsx            # Welcome screen
│   │   ├── login.tsx            # Login screen
│   │   └── qr-scanner.tsx       # QR code scanner screen
│   └── (tabs)/                  # Authenticated route group
│       ├── _layout.tsx          # Tab navigator
│       ├── index.tsx            # Upload screen (default tab)
│       ├── files.tsx            # Files screen
│       └── profile.tsx          # Profile screen
├── app.json                     # Expo/EAS configuration
├── eas.json                     # EAS Build profiles
├── package.json
├── tsconfig.json
└── src/
    ├── context/
    │   ├── AuthContext.tsx      # Auth state + SSO login flow
    │   └── ShareContext.tsx     # Shared-file queue (iOS Share Sheet / Android Intent)
    ├── hooks/
    │   └── usePushNotifications.ts  # Push token registration
    ├── screens/
    │   ├── LoginScreen.tsx      # Server URL + SSO button + QR code scanner
    │   ├── QRScannerScreen.tsx  # Camera-based QR code scanner for login
    │   ├── UploadScreen.tsx     # Camera capture + photo library + file picker
    │   ├── FilesScreen.tsx      # Processed document list with search
    │   ├── FileDetailScreen.tsx # Document view, destinations, content, logs
    │   ├── ProfileScreen.tsx    # User profile + settings + sign out
    │   └── WelcomeScreen.tsx    # Pre-login welcome with legal links
    ├── i18n/                    # Localization (i18n)
    │   ├── index.ts             # i18n module (locale detection, t() function)
    │   ├── en.json              # English translations
    │   ├── de.json              # German translations
    │   └── cs, da, es, fi, fr, it, nl, pl, pt, sv.json  # Written by scripts/translate_texts.py
    ├── utils/
    │   ├── mimeTypes.ts         # MIME type mapping for file extensions
    │   └── normalizeUri.ts      # URI normalization for deduplication
    └── services/
        └── api.ts               # DocuElevate REST API client
```

## Troubleshooting

### App shows "Hello World" / default Expo page after update

If the iOS or Android app shows a generic "Hello World – This is the first page of your app" screen instead of the DocuElevate UI, it means a stale default `index.tsx` file (generated by Expo CLI scaffolding) is being picked up in the `mobile/app/` directory.

**To fix:**

1. Delete any leftover default `mobile/app/index.tsx` that is **not** the repository version (the repo version contains a `<Redirect>` to `/(auth)/`).
2. Clear the Metro bundler cache and rebuild:
   ```bash
   cd mobile
   npx expo start --clear
   ```
3. For production builds, run a clean EAS build:
   ```bash
   eas build --platform ios --clear-cache
   ```

The repository includes a root `app/index.tsx` that immediately redirects to the authentication flow, so this issue should not recur once the correct file is present.

### "Session expired Local session" during iOS build

EAS stores an Apple ID session locally (in `~/.expo/`) to manage code-signing certificates and provisioning profiles.  This session expires after a few weeks.

**To fix:**

1. **Refresh the session** by running `eas credentials` and re-authenticating with your Apple ID.
2. **Recommended for automation:** Replace the Apple ID session with an [App Store Connect API Key](https://docs.expo.dev/app-signing/app-credentials/#app-store-connect-api-key).  API keys do not expire and work fully non-interactively:
   - Create a key at [appstoreconnect.apple.com → Users → Integrations → Keys](https://appstoreconnect.apple.com/access/integrations/api)
   - Download the `.p8` file and note the **Key ID** and **Issuer ID**
   - Run `eas credentials` → iOS → *Add an App Store Connect API key*
   - Upload the `.p8` file when prompted

Once an API key is configured in EAS, automated builds (including CI and EAS Cloud Workflows) will no longer prompt for a password.

### Node.js deprecation warning `[DEP0169]` during EAS build

```
(node:XXXXX) [DEP0169] DeprecationWarning: `url.parse()` behavior is not standardized…
```

This warning is emitted by **EAS CLI** (an external tool) when it runs on **Node.js 22 or later**, which deprecates `url.parse()`.  It does not indicate a problem in the DocuElevate mobile app itself and will not cause a build failure on its own.

The `eas.json` build profiles already include `"NODE_NO_WARNINGS": "1"` in their `env` sections to suppress this warning during EAS Cloud builds.  For local builds with a system Node.js ≥ 22, suppress it by running:

```bash
NODE_NO_WARNINGS=1 eas build --platform ios
```

or by activating the project's pinned Node.js version first:

```bash
cd mobile
nvm use   # reads .nvmrc → Node 22.23.4 (no deprecation warning)
eas build --platform ios
```

### "Authentication was cancelled or failed"

- Ensure the server URL is correct (including `https://`).
- Verify the server is reachable from your device's network.
- Confirm that `AUTH_ENABLED=True` on the server.

### Push notifications not arriving

1. Check that the app has notification permission (Settings → DocuElevate → Notifications).
2. Verify the device is registered: `GET /api/mobile/devices`.
3. Ensure the server can reach `https://exp.host` (outbound HTTPS on port 443).
4. On Android, add `google-services.json` to the `mobile/` directory if you are building your own binary.

### "Connection refused" or timeout

- Verify that the DocuElevate server is running and accessible.
- Ensure the server's `EXTERNAL_HOSTNAME` or reverse proxy is configured correctly.
- Check that the server accepts CORS requests from `docuelevate://`.

## Related Documentation

- [API Documentation](./API.md)
- [Configuration Guide](./ConfigurationGuide.md)
- [Deployment Guide](./DeploymentGuide.md)
- [Apple App Store Compliance Audit](./AppleAppStoreCompliance.md)

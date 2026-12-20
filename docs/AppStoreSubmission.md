# App Store submission – DocuElevate iOS app

Everything App Store Connect asks for when the iOS app goes from TestFlight to the public App Store.
Keep it in sync with `mobile/app.json`. The Chrome extension has its own sheet in
`browser-extension/CHROMEWEBSTORE.md`; the older audit in [AppleAppStoreCompliance.md](AppleAppStoreCompliance.md)
explains the background.

Builds come from `.github/workflows/mobile-ios.yml` (fastlane, GitHub macOS runner) and land in TestFlight.
App Store review uses one of those builds; there is no separate build step.

## App record

| Field | Value |
|---|---|
| Bundle ID | `org.docuelevate.mobile` (extensions `.share`, `.action`) |
| SKU | `docuelevate-christianlouis-org` |
| Primary language | German (add English as a second localization) |
| Category | Productivity (secondary: Business) |
| Price | Free, no in-app purchases |
| Availability | All countries, or start with Germany, Austria, Switzerland |
| Devices | iPhone and iPad (`supportsTablet: true`), so iPad screenshots are required |
| Minimum iOS | 16.4 |
| Copyright | `2026 Christian Krakau-Louis` (must match the name in the developer account) |

## URLs

| Field | URL |
|---|---|
| Privacy policy | https://app.docuelevate.org/privacy |
| Support URL | https://app.docuelevate.org/support |
| Marketing URL (optional) | https://docuelevate.org |
| Terms (link in the description, Apple's standard EULA applies otherwise) | https://app.docuelevate.org/terms |

All four pages are public (no login) and return 200.

## Listing texts

### Deutsch

**Name:** DocuElevate
**Untertitel (max. 30):** Dokumente scannen und ablegen
**Werbetext (max. 170):** Post abfotografieren, PDFs teilen, fertig: DocuElevate erkennt Text, Absender und Datum und legt deine Dokumente in deinem Cloud-Speicher ab.
**Stichwörter (max. 100):** `pdf,ocr,scanner,papierlos,dokumente,rechnung,beleg,archiv,dropbox,onedrive,ablage,post,steuer,scan`

**Beschreibung:**

DocuElevate bringt Ordnung in deinen Papierkram. Scanne Briefe mit der Kamera oder teile PDFs und Fotos aus jeder App, und DocuElevate kümmert sich um den Rest.

• Scannen: mehrseitige Dokumente mit automatischer Kantenerkennung, als ein PDF.
• Teilen: aus Mail, Dateien, Fotos oder Banking-Apps direkt an DocuElevate senden, ohne Zwischenschritt.
• Texterkennung und KI-Metadaten: Absender, Datum, Dokumentart und eine kurze Zusammenfassung werden automatisch erkannt. Du kannst die KI für dein Konto ausschalten.
• Ablage: Dokumente landen in deinem Speicher, zum Beispiel Dropbox, OneDrive, Google Drive, Nextcloud oder S3.
• Überblick: alle Dokumente durchsuchen, Details ansehen, Metadaten korrigieren.
• Benachrichtigungen, wenn ein Dokument fertig verarbeitet ist oder deine Prüfung braucht.

Du brauchst ein DocuElevate-Konto. Melde dich bei app.docuelevate.org an, oder trag die Adresse deines eigenen DocuElevate-Servers ein (Open Source, selbst gehostet).

Nutzungsbedingungen: https://app.docuelevate.org/terms

### English

**Name:** DocuElevate
**Subtitle (max. 30):** Scan, file and find documents
**Promotional text (max. 170):** Snap your mail, share your PDFs, done: DocuElevate reads the text, sender and date and files your documents into your own cloud storage.
**Keywords (max. 100):** `pdf,ocr,scanner,paperless,documents,invoice,receipt,archive,dropbox,onedrive,self-hosted,mail,inbox`

**Description:**

DocuElevate takes care of your paperwork. Scan letters with the camera or share PDFs and photos from any app, and DocuElevate does the rest.

• Scan: multi-page documents with automatic edge detection, saved as one PDF.
• Share: send from Mail, Files, Photos or your banking app straight to DocuElevate.
• Text recognition and AI metadata: sender, date, document type and a short summary are detected automatically. You can turn AI off for your account.
• Filing: documents go to your storage, for example Dropbox, OneDrive, Google Drive, Nextcloud or S3.
• Overview: search all documents, see details, correct metadata.
• Notifications when a document is processed or needs your review.

You need a DocuElevate account. Sign in at app.docuelevate.org, or enter the address of your own DocuElevate server (open source, self-hosted).

Terms of use: https://app.docuelevate.org/terms

## Screenshots

At least one, up to 10 per size, PNG or JPEG without transparency.

| Display | Size (portrait) | Required |
|---|---|---|
| iPhone 6.9" (Dynamic Island, large) | 1320 × 2868 | Yes (Apple scales it down for smaller iPhones) |
| iPad 13" | 2064 × 2752 | Yes, because the app runs on iPad |

Suggested set (same order in DE and EN): 1. document list, 2. scan, 3. share sheet → upload, 4. file detail with AI facts,
5. review/attention list. Use the review account, never real documents.

## App privacy (privacy "nutrition label")

Answer "Yes, we collect data". Nothing is used for tracking, nothing for advertising or analytics.
Every type below: **linked to the user: yes · used for tracking: no · purpose: App Functionality**.

| Category | Type | Why |
|---|---|---|
| Contact Info | Name | Account profile |
| Contact Info | Email Address | Login and notifications |
| User Content | Photos or Videos | Scans and photos the user uploads |
| User Content | Other User Content | Uploaded documents and their extracted text and metadata |
| Identifiers | User ID | Account identifier on the server |
| Identifiers | Device ID | Push notification token (sent through Expo's push service to Apple) |

Once crash reporting with Sentry (#1498) ships, add **Diagnostics → Crash Data** (and Performance Data if tracing is on),
also App Functionality, not linked if no user ID is attached. The same list is declared in the app's privacy manifest
(`expo.ios.privacyManifests` in `mobile/app.json`); keep both in sync.

## Age rating

Answer "None" / "No" to every content question (no violence, no user-generated content visible to others, no
unrestricted web access, no gambling, no chat, no medical or wellness topics). Expected result: **4+**.

## Export compliance

`ITSAppUsesNonExemptEncryption` is `false` in `mobile/app.json`: the app only uses HTTPS (Apple's own TLS).
App Store Connect then asks nothing more. No French declaration and no annual self-classification report are needed.

## Sign-in for App Review

The app has no demo mode, so App Review needs a working account on https://app.docuelevate.org.

- Create a dedicated local account, e.g. `appreview@docuelevate.org` (the Chrome Web Store account
  `webstore-review@docuelevate.org` can be reused). Set the password yourself and enter it only in App Store Connect.
- Put 5–10 harmless sample documents in it (no personal data) and leave AI on, so the reviewer sees the metadata.
- Apple reviewers may test "Delete Account". If a rejection mentions a failed login, recreate the account first.

**Notes for the reviewer (paste into App Review Information → Notes):**

> DocuElevate is a document inbox: users scan or share documents, which are processed (OCR, metadata) by their
> DocuElevate server and filed into their own cloud storage. Sign in with the account above on the default server
> https://app.docuelevate.org: tap "Sign in with SSO", then enter username and password on the sign-in page that opens.
> To test: Upload tab → "Scan" or "Pick file from device"; Files tab shows the processed document after about a minute. Sharing: in Files or Photos, tap Share →
> "DocuElevate". Account deletion: Profile → "Delete Account". The app has no in-app purchases and no ads.
> Self-hosted users can enter their own server under "Use your own server".

**Contact information:** first and last name, phone number and email of whoever answers Apple's questions.

## Version release

Choose **Manually release this version**, so the app goes live only when you press the button after approval.
Do not enable phased release for 1.0.

## Things App Review often rejects, and where we stand

| Guideline | Risk | State |
|---|---|---|
| 2.1 App completeness | Reviewer cannot log in or the server is down | Review account above, server must stay up during review |
| 4.8 Login services | Third-party social login without an equivalent private option | "Sign in with SSO" opens the server's sign-in page: username/password and the operator's own Authentik, no Google/Facebook button today. If Google or Microsoft login gets enabled there, add "Sign in with Apple" first |
| 5.1.1(v) Account deletion | Must be possible in the app | Profile → Delete Account (typed confirmation) |
| 5.1.1 Privacy policy | Must be linked in the app and in App Store Connect | Welcome, Login and Profile screens link /privacy, /terms, /imprint |
| 3.1.1 Payments | Mentioning paid plans bought outside the app | Onboarding shows "current plan: free"; no prices, no purchase links. Do not add billing links to the app |
| 2.3 Metadata | Screenshots must show the real app | Take them from a TestFlight build |
| EU Digital Services Act | Apps cannot be published in the EU without verified trader status | Trader details submitted 2026-12-14, check "Business" in App Store Connect for "verified" |

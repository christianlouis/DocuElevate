# CHROMEWEBSTORE.md – DocuElevate

Everything the Chrome Web Store Developer Dashboard asks for, in the order of its tabs. Keep it in sync with
`manifest.json`: every permission in the manifest needs a justification below.

Rules this text follows (checked on 2 January 2027):
[listing advice](https://developer.chrome.com/docs/webstore/best-listing),
[program policies](https://developer.chrome.com/docs/webstore/program-policies/policies),
[user data FAQ](https://developer.chrome.com/docs/webstore/program-policies/user-data-faq) and
[changes of December 2026](https://developer.chrome.com/blog/cws-updates-dec-2026).
No keyword more than five times per description; every justification under 1,000 characters.

## Package

Run `./browser-extension/build.sh` and upload `browser-extension/dist/docuelevate-extension-<version>.zip`.
Name and summary (at most 132 characters) come from `_locales/*/messages.json`.

## Store listing

**Category:** Tools
**Languages:** English (default), German

### Detailed description – English

Your electricity bill is in one portal, your bank statement in another, and the booking confirmation is only a web page. This extension puts them where they belong: open the document, click once, and it is in your own DocuElevate archive.

DocuElevate reads the text, recognises sender, date and amount, and files the document in the storage you chose.

WHAT YOU CAN DO

• Send with one click: click the icon, press Alt+Shift+D or use the right-click menu on a PDF.
• Keep web pages: save an online invoice or a booking confirmation as a searchable document.
• Use it behind logins: files are fetched with your own browser session, so customer portals work too.
• Fetch what is missing: see which statements, bills and yearly letters are not in your archive yet. Open the sender's page, sign in and download the file yourself; it is filed in the right place.
• Send automatically, if you want: off by default, only from the sites you list, or from all sites except those you exclude.
• No duplicates: what you already sent is skipped.

YOUR DATA

• Documents go only to the server you enter. No analytics, no advertising, no third parties.
• The extension asks for access to a site only when you need it there, and you can withdraw it at any time.
• It never signs in for you and never clicks for you.

WHAT YOU NEED

An account on a DocuElevate server, your own or one you were invited to, and an API token from its "API tokens" page. The software is open source and you can run it at home. Guide and source code: see the website link on this page.

### Detailed description – Deutsch

Die Stromrechnung liegt im einen Portal, der Kontoauszug im anderen, und die Buchungsbestätigung gibt es nur als Webseite. Diese Erweiterung bringt alles dorthin, wo es hingehört: Unterlage öffnen, einmal klicken, und sie liegt in deinem eigenen DocuElevate-Archiv.

DocuElevate liest den Text, erkennt Absender, Datum und Betrag und legt die Unterlage in dem Speicher ab, den du gewählt hast.

WAS DU DAMIT MACHEN KANNST

• Mit einem Klick senden: auf das Symbol klicken, Alt+Shift+D drücken oder bei einem PDF das Rechtsklick-Menü nehmen.
• Webseiten aufheben: eine Online-Rechnung oder Buchungsbestätigung als durchsuchbare Unterlage speichern.
• Auch hinter einer Anmeldung: Dateien werden mit deiner eigenen Browser-Anmeldung geladen, also klappt es auch in Kundenportalen.
• Fehlendes holen: Sieh, welche Auszüge, Rechnungen und Jahresbriefe noch nicht im Archiv sind. Öffne die Seite des Absenders, melde dich an und lade die Datei selbst herunter; sie landet an der richtigen Stelle.
• Auf Wunsch automatisch senden: Das ist zuerst aus und gilt nur für die Seiten auf deiner Liste oder für alle außer denen, die du ausschließt.
• Nichts doppelt: Was du schon gesendet hast, wird übersprungen.

DEINE DATEN

• Unterlagen gehen nur an den Server, den du einträgst. Keine Analyse, keine Werbung, keine Dritten.
• Die Erweiterung fragt erst dann nach Zugriff auf eine Seite, wenn du ihn dort brauchst, und du kannst ihn jederzeit entziehen.
• Sie meldet sich nie für dich an und klickt nie für dich.

WAS DU BRAUCHST

Ein Konto auf einem DocuElevate-Server, auf deinem eigenen oder auf einem, zu dem du eingeladen bist, und einen API-Token von dessen Seite „API-Tokens“. Die Software ist quelloffen und läuft auch bei dir zu Hause. Anleitung und Quellcode findest du über den Link zur Website auf dieser Seite.

### Graphics

- Icon 128×128: `store/icon-128x128.png` (same as `icons/icon128.png`)
- Five screenshots 1280×800 per language, in this order: `store/screenshot-1-send`, `-2-missing`, `-3-auto`, `-4-page`,
  `-5-setup`, each as `-en.png` and `-de.png`. They show the real popup with invented data. Render them again after a
  change to the popup: `node browser-extension/store/screenshots.js`
- Small promo tile 440×280: `store/promo-tile-440x280.png`
- Marquee 1400×560 (optional): `store/marquee-1400x560.png`

### Additional fields

- Homepage URL: https://github.com/christianlouis/DocuElevate
- Support URL: https://github.com/christianlouis/DocuElevate/issues
- Mature content: no
- Publisher contact email: support@docuelevate.org (forwarded via Cloudflare Email Routing)

## Privacy practices

### Single purpose

Send documents (PDF files and web pages) from the browser to the user's own DocuElevate server, when the user clicks, or automatically for the sites the user chooses.

### Permission justifications

**`activeTab`**

When the user clicks the toolbar icon, presses the shortcut or uses the context menu, the extension reads the PDF in that tab and uploads it, or copies that page when the user chooses "Send whole page as PDF". With activeTab it needs no host access at install time.

**`storage`**

Saves the address of the user's DocuElevate server, the API token (local only, never synced), the settings for automatic sending (allowed and excluded sites), fingerprints of PDFs already sent so that nothing is sent twice, and a local history of the last 50 sends that the user can clear. For the browser session only, it remembers which missing document the user is fetching.

**`scripting`**

Two uses, both with code from the package. (1) After the user clicks "Send whole page as PDF", a one-time script copies the page in that tab as HTML, without scripts and password fields, so that the user's server can turn it into a PDF. (2) While "Also send PDFs I download" is on, and only on sites the user allowed, or after the user clicks "Open page" for a missing document: reads a PDF that the page built itself (blob: URL), because such a download cannot be fetched again. On the allowed sites a packaged script keeps these PDFs in the page's memory for up to five minutes. Only the file the user downloaded is sent.

**`contextMenus`**

Adds the right-click entries "Send PDF to DocuElevate", "Send this page to DocuElevate (as PDF)" and "Send URL to DocuElevate".

**`notifications`**

Tells the user whether a document was sent, was already there, or failed. Sending can finish after the popup is closed, so a message in the popup is not enough.

**`downloads`** (optional permission)

Requested only when the user turns on "Also send PDFs I download" or clicks "Open page" for a missing document. The extension notices finished downloads and reads address, referrer, start time, type and file name to decide whether it is a PDF from a site the user allowed, or the document from the page just opened. It then fetches that file again and uploads it to the user's own server. Downloads are never changed, opened or deleted, and nothing is stored about other downloads.

**Host permissions** (all optional, requested at runtime)

No host access at install. Chrome asks the user for: (1) their own DocuElevate server, which can run on any domain, when they save the settings; (2) the sites they list for automatic sending, or all sites only if they choose "From all sites"; (3) one site when they right-click a PDF link that points there; (4) one bank or sender when they click "Open page" for a missing document. The wide patterns are needed because servers and senders differ for every user and cannot be listed in advance. http is included for servers in the user's home network and for old sites that still serve PDFs that way; documents and the token are never sent over http outside the private network. Access is used only to recognise and fetch PDFs.

### Remote code

No, I am not using remote code.

### Data usage

Tick these four, nothing else:

- [x] Authentication information (the API token for the user's server, stored locally)
- [x] Financial and payment information (the documents can be bank statements and bills)
- [x] Web history (the addresses and times of the last sent documents, kept locally)
- [x] Website content (the PDFs and pages the user sends)

Tick all three certifications:

- I do not sell or transfer user data to third parties, outside of the approved use cases
- I do not use or transfer user data for purposes that are unrelated to my item's single purpose
- I do not use or transfer user data to determine creditworthiness or for lending purposes

### Privacy policy URL

https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/store/PRIVACY.md

## Distribution

- Payment: free of charge
- Visibility: **Unlisted** first (only people with the link can install), Public later.
- Regions: all

## Test instructions

Username and password: the reviewer account on https://app.docuelevate.org. The password is never written down in this
repository; the publisher types it into the dashboard. Keep the account working.

1. Sign in at https://app.docuelevate.org with the account above.
2. Open https://app.docuelevate.org/api-tokens, create a token and copy it.
3. Click the extension icon, enter https://app.docuelevate.org and the token, click "Save and test", allow access.
4. Open https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf, click the icon, then "Send PDF to DocuElevate".
5. On any web page: icon, "Send whole page as PDF".
The documents appear in the account's file list.

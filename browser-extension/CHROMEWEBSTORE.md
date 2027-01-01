# CHROMEWEBSTORE.md – DocuElevate

Everything the Chrome Web Store Developer Dashboard asks for. Keep it in sync with `manifest.json`:
every permission in the manifest needs a justification below.

Upload package: run `./browser-extension/build.sh` and upload `browser-extension/dist/docuelevate-extension-<version>.zip`.
The short description (manifest `description`, max 132 characters) comes from `_locales/*/messages.json`.

## Store listing

**Category:** Productivity → Tools (Workflow & planning also fits)
**Languages:** English (default), German. The name and short description come from `_locales/*/messages.json`.

### Detailed description – English

Send PDFs from your browser straight into DocuElevate.

DocuElevate is a self-hosted document pipeline: it runs OCR, extracts metadata with AI and files your documents into the storage you choose. This extension is the quickest way to get a PDF from the web into it.

• One click: open a PDF, click the DocuElevate icon, done. Or press Alt+Shift+D, or right-click → "Send PDF to DocuElevate".
• Whole pages: send any web page as a searchable PDF, e.g. an online invoice or a booking confirmation.
• Works behind logins: the PDF is downloaded with your own browser session, so statements from your bank, insurance or utility portal work too.
• Automatic sending (off by default): send every PDF you open, only from the sites you list, or from all sites except those on your exclusion list. Optionally also PDFs you download.
• Fetch what is missing: see which bank statements, bills and yearly letters are missing in DocuElevate, open the page of the bank or sender, download the PDF yourself, and it is filed in the right place. The extension never signs in or clicks for you.
• No duplicates: PDFs you already sent are skipped, and PDFs opened from DocuElevate itself are never sent back.
• Private by design: the extension talks only to the DocuElevate server you enter. No analytics, no tracking, no third parties.

You need your own DocuElevate server (https://github.com/christianlouis/DocuElevate) and an API token from its "API tokens" page.

### Detailed description – Deutsch

Schick PDFs aus deinem Browser direkt an DocuElevate.

DocuElevate ist eine selbst gehostete Dokumenten-Pipeline: Texterkennung, KI-Metadaten und Ablage in dem Speicher, den du wählst. Mit dieser Erweiterung kommt ein PDF aus dem Web am schnellsten dorthin.

• Ein Klick: PDF öffnen, auf das DocuElevate-Symbol klicken, fertig. Oder Alt+Shift+D drücken, oder Rechtsklick → „PDF an DocuElevate senden“.
• Ganze Seiten: Jede Webseite als durchsuchbares PDF senden, z. B. eine Online-Rechnung oder Buchungsbestätigung.
• Funktioniert hinter Logins: Das PDF wird mit deiner eigenen Browser-Anmeldung geladen, also klappt es auch mit Auszügen aus dem Bank-, Versicherungs- oder Stadtwerke-Portal.
• Automatisch senden (standardmäßig aus): Jedes PDF, das du öffnest, wird gesendet, nur von Seiten auf deiner Liste oder von allen Seiten außer denen auf deiner Ausschlussliste. Auf Wunsch auch PDFs, die du herunterlädst.
• Kontoauszüge holen: Sieh, welche Auszüge des Monats fehlen, öffne die Seite der Bank, lade das PDF selbst herunter, und es landet beim richtigen Konto. Die Erweiterung meldet sich nie für dich an und klickt nichts für dich.
• Keine Duplikate: Schon gesendete PDFs werden übersprungen, und PDFs aus DocuElevate selbst werden nie zurückgeschickt.
• Datensparsam: Die Erweiterung spricht nur mit dem DocuElevate-Server, den du einträgst. Keine Analyse, kein Tracking, keine Dritten.

Du brauchst einen eigenen DocuElevate-Server (https://github.com/christianlouis/DocuElevate) und einen API-Token von dessen Seite „API-Tokens“.

### Graphics
- Icon 128×128: `icons/icon128.png` (copy: `store/icon-128x128.png`)
- Screenshots 1280×800: `store/screenshot-1-send-*.png`, `store/screenshot-2-auto-*.png`, `store/screenshot-3-setup-*.png` (upload the `-de` set for German, `-en` for English)
- Small promo tile 440×280: `store/promo-tile-440x280.png`
- Marquee 1400×560 (optional): `store/marquee-1400x560.png`

### Additional fields
- Official URL / homepage: https://github.com/christianlouis/DocuElevate
- Support URL: https://github.com/christianlouis/DocuElevate/issues
- Publisher contact email: support@docuelevate.org (forwarded via Cloudflare Email Routing)

## Privacy tab

**Single purpose:**
Send PDF files from the browser to the user's own DocuElevate document-processing server, manually or automatically for sites the user chooses.

**Permission justifications:**
- `activeTab`: When the user clicks the toolbar icon, presses the shortcut or uses the context menu, the extension reads the PDF in that tab, or captures that page when the user chooses "Send whole page as PDF", to upload it. No install-time host access is requested.
- `storage`: Saves the user's DocuElevate address, API token (local only), automatic-sending settings (allowed and excluded sites) fingerprints of already sent PDFs to avoid duplicates, and a local history of the last 50 sends shown in the popup. For the browser session only, the month and account of the statement, or the name of the missing document, the user is fetching.
- `scripting`: Used in two cases. (1) Together with activeTab, after the user clicks "Send whole page as PDF" or the matching right-click entry: runs a one-time script in that tab that copies the page as HTML (without scripts or password fields) so the user's own DocuElevate server can turn it into a PDF. (2) Only while the user has turned on "Also send PDFs I download", and only on the sites they allowed: registers a script packaged with the extension that keeps PDF files the page itself creates (blob: URLs) in that page's memory for up to five minutes, because such a download cannot be fetched again. The extension reads only the file the user downloaded.
- `contextMenus`: Adds the right-click entries "Send PDF to DocuElevate", "Send this page to DocuElevate (as PDF)" and "Send URL to DocuElevate".
- `notifications`: Shows whether a PDF was sent, already existed, or failed.
- Optional host permissions (`https://*/*`, `http://*/*`): requested at runtime, never at install. (1) The user's own DocuElevate server, which is self-hosted on any domain, when they save the settings. (2) Only the domains the user lists for automatic sending, or all sites if they explicitly choose "From all sites". (3) A single site when they right-click a PDF link pointing there. (4) One bank or sender at a time when they click "Open page" in the "Fetch what is missing" checklist, to fetch the document they downloaded there again and upload it. Only https pages whose address the user stored in their own DocuElevate are opened. Apart from the PDF files described under `scripting`, no page content is read, and no banking site is listed in the manifest.
- Optional `downloads`: requested only when the user turns on "Also send PDFs I download" or clicks "Open page" for a missing document. Used to notice finished downloads, read their address, referrer, start time, MIME type and file name, and decide whether it is a PDF from a site the user allowed, or the document from the page the user just opened. The file is then fetched again from its address, or read from the page if the page created it, and uploaded to the user's own server. Downloads are never changed, opened or deleted.

**Remote code:** No, I am not using remote code.

**Data usage – collected data types:**
- [x] Authentication information (the API token for the user's own server, stored locally)
- [x] Website content (the PDF files the user chooses to send)
- everything else unchecked

**Certifications (all three checked):**
- I do not sell or transfer user data to third parties, outside of the approved use cases
- I do not use or transfer user data for purposes that are unrelated to my item's single purpose
- I do not use or transfer user data to determine creditworthiness or for lending purposes

**Privacy policy URL:**
https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/store/PRIVACY.md

## Distribution
- Visibility: **Unlisted** first (only people with the link can install), switch to Public later.
- Regions: all.

## Notes for the reviewer (Test instructions tab)
The extension needs a DocuElevate server. Demo: install DocuElevate with `docker compose up` from the repository, create an API token under /api-tokens, enter `http://localhost:8000` and the token in the popup, open any PDF (for example https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf) and click "Send PDF to DocuElevate".

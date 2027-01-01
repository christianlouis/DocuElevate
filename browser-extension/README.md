# DocuElevate Browser Extension

Send the PDF you have open in Chrome or Edge to your DocuElevate server with one click,
or let the extension send PDFs automatically for the sites you choose.

## What it does

- **Send the PDF in this tab**: popup button, keyboard shortcut `Alt+Shift+D`, or right-click → *Send PDF to DocuElevate*.
  These use Chrome's `activeTab`, so the extension needs no access to any site until you click.
  The extension downloads the PDF with your browser's own login, so PDFs behind a login
  (bank, insurance, utility portals) work too. The bytes are uploaded to `/api/ui-upload`.
- **Send PDFs automatically (off by default)**: when switched on, every PDF you open is sent,
  either only from the sites in your list (default) or from all sites.
  - Chrome asks once for access to the sites you list (or to all sites).
  - An exclusion list ("Never from these sites") always wins, also with "all sites".
  - PDFs opened from your DocuElevate server (any port, any subdomain) are never sent back.
  - "Also send PDFs I download" covers PDFs that a site only offers as a download. Chrome asks
    once for the "downloads" permission. A download counts when its own address or the page it
    came from is allowed. The extension fetches it again from that address. PDFs a page
    builds itself (`blob:`) are kept by a small script on the allowed sites for up to five minutes, so that a
    download can be sent too. Many downloads at once are sent one after another, with one notification at the end.
  - The extension remembers the SHA-256 of the last 500 PDFs it sent and skips repeats.
    The server's own duplicate check catches anything else.
- **Fetch what is missing**: the popup shows which bank statements of a month, or which other documents, are missing in
  DocuElevate, one at a time, opens the page of the bank or sender and sends the PDF you download there, linked to that
  account or ticked off in the list. It never fills in or clicks anything on that page.
- **History**: the popup lists the last 50 sends with file name, web address, time and result.
- **Send the whole page as PDF**: popup button (on pages that are not a PDF) or right-click →
  *Send this page to DocuElevate (as PDF)*. The page is captured as you see it (also behind a login)
  and uploaded as HTML; the server renders a searchable PDF with Gotenberg.
- **Send a URL**: right-click → *Send URL to DocuElevate*. The server downloads the link
  (`/api/process-url`), which only works for public links.

The UI is in English and German (it follows the browser language).

## Install

### From the Chrome Web Store
Search for "DocuElevate" or use the store link from your DocuElevate admin.

### Unpacked (development)
1. Open `chrome://extensions` (Edge: `edge://extensions`) and switch on **Developer mode**.
2. Click **Load unpacked** and pick this `browser-extension` folder.
3. Pin the DocuElevate icon in the toolbar.

### Connect
1. In DocuElevate, open **API tokens** (`/api-tokens`) and create a token.
2. Click the extension icon, enter your DocuElevate address and the token, click **Save and test** and allow access to that one server when Chrome asks.

The token is kept in `chrome.storage.local` on this computer and is never synced.

## Development

```bash
node --test browser-extension/tests/*.test.js          # helpers, and the service worker with a mocked browser and API
./browser-extension/build.sh                           # store zip in browser-extension/dist/
```

`scripts/pdf-core.js` holds the logic that can be tested without a browser (PDF detection,
domain filter, duplicate memory, filenames). `scripts/statement-core.js` does the same for "Fetch what is missing". `scripts/background.js` is the service worker,
`popup/` is the toolbar popup. Never put untrusted text into `innerHTML`.

Store texts, permission justifications and privacy answers are in [`CHROMEWEBSTORE.md`](CHROMEWEBSTORE.md); screenshots and the privacy policy are in [`store/`](store/). Keep `CHROMEWEBSTORE.md` in sync when you change `manifest.json`.
See [PERMISSIONS.md](PERMISSIONS.md) for why each permission is needed.

## Firefox

Not supported yet: Firefox needs `background.scripts` instead of a service worker and a signed build.

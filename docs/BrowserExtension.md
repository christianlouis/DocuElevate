# Browser Extension Guide

The DocuElevate browser extension sends the PDF you have open in Chrome or Edge to DocuElevate
with one click, or automatically for the sites you choose.

## Features

- **Send the PDF in this tab** from the toolbar popup, with `Alt+Shift+D`, or by right-click.
  The extension downloads the PDF with your browser's own login, so PDFs behind a login work.
- **Automatic sending** (off by default): every PDF you open is sent, either only from the
  sites on your list or from all sites. An exclusion list ("Never from these sites") always wins,
  also with "all sites". PDFs opened from your DocuElevate server (any port, any subdomain) are never
  sent back, and PDFs already sent are skipped (SHA-256 memory of the last 500, plus the server's own
  duplicate check). A tab counts as a PDF when its URL ends in `.pdf`, its HEAD response says
  `application/pdf`, or, when the server refuses HEAD or answers vaguely, its first 8 bytes are `%PDF-`.
  The same URL is skipped for 10 minutes after a send (reloads); later it is fetched again and
  decided by content, so a link like `/statement/current` with a new document is sent again. With "Also send PDFs I download", PDFs a site only offers as a download are
  sent too (the extension asks once for the `downloads` permission and fetches the file again from
  its address; downloads a page builds itself, `blob:`/`data:`, cannot be fetched).
- **History**: the popup lists the last 50 sends (file name, web address, time, result). It stays
  in the browser and can be cleared.
- **Send a URL** by right-click, for public links the server can download itself.
- English and German interface.

## Installation

### Chrome Web Store
Install "DocuElevate – Send PDFs" from the Chrome Web Store (link from your administrator).

### Unpacked
1. Open `chrome://extensions` (Edge: `edge://extensions`) and turn on **Developer mode**.
2. Click **Load unpacked** and select the `browser-extension` folder of the repository.

### Connect to your server
1. In DocuElevate, open **API tokens** (`/api-tokens`) and create a token.
2. Click the extension icon, enter the DocuElevate address and the token, and click **Save and test**. Chrome asks to allow access to that server.

The extension has no access to any site at install time. A click on its icon, `Alt+Shift+D` or the context menu gives it access to the current tab (`activeTab`). Automatic sending asks for access to the sites you list, and for `downloads` if downloaded PDFs should be sent too.

## How it talks to DocuElevate

| Action | Endpoint | Auth |
|---|---|---|
| Test connection | `GET /api/mobile/whoami` | `Authorization: Bearer de_…` |
| Send PDF | `POST /api/ui-upload` (multipart `file`) | `Authorization: Bearer de_…` |
| Send URL | `POST /api/process-url` | `Authorization: Bearer de_…` |

Bearer-authenticated requests are exempt from CSRF, and uploads count against the normal
upload rate limit and quotas. The API token is stored in `chrome.storage.local` and never synced.

## Permissions and privacy

See [`browser-extension/PERMISSIONS.md`](https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/PERMISSIONS.md)
and the [extension privacy policy](https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/store/PRIVACY.md).

## Publishing to the Chrome Web Store

1. Bump `version` in `browser-extension/manifest.json`.
2. Run `./browser-extension/build.sh` and upload the zip from `browser-extension/dist/`.
3. Paste the texts and privacy answers from `browser-extension/CHROMEWEBSTORE.md`
   and upload the screenshots from `browser-extension/store/`.

## Limitations

- Firefox is not supported yet.
- The extension downloads the PDF a second time to upload it. PDFs that a site only delivers after a form POST, or one-time download links, cannot be re-downloaded and fail with an error.
- Web page clipping (version 1.1) was removed: Chrome has no extension API to print a page to PDF,
  so it never worked in Chrome.

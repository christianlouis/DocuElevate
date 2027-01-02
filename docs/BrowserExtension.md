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
  Duplicates are decided by content only (SHA-256), so a link like `/statement/current` that
  serves a new document is sent again, and a reload of the same document is not. With "Also send PDFs I download", PDFs a site only offers as a download are
  sent too (the extension asks once for the `downloads` permission and fetches the file again from
  its address). PDFs a page builds itself (`blob:`) are sent too: on the allowed sites a small script keeps them
  for up to five minutes. Many downloads at once are sent one after another, with one notification at the end;
  if the server's upload rate limit is reached, the extension waits and goes on.
- **Fetch what is missing**: shows which bank statements and other documents are missing and leads you from page to
  page, see [below](#fetch-what-is-missing).
- **History**: the popup lists the last 50 sends (file name, web address, time, result). It stays
  in the browser and can be cleared.
- **Send whole page as PDF** from the popup (on pages that are not a PDF) or right-click →
  *Send this page to DocuElevate (as PDF)*. Works behind logins, because the page is captured as
  you see it; DocuElevate turns it into a searchable PDF.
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
   The address must start with `https://`. Plain `http://` works only for a server in your own network, such as `localhost`, `192.168.…` or `nas.local`.

The extension has no access to any site at install time. A click on its icon, `Alt+Shift+D` or the context menu gives it access to the current tab (`activeTab`). Automatic sending asks for access to the sites you list, and for `downloads` if downloaded PDFs should be sent too. **Fetch what is missing** asks for `downloads` and for each bank or sender when you open its page.

## Fetch what is missing

### Bank statements

The popup's card **Fetch what is missing** uses the same checklist as the [monthly receipts session](howto/ReceiptsSession.md):
one line per confirmed account that gets a statement for the month.

1. Click the extension icon, choose the month (the previous one is preset) and click **Show**.
2. The first missing account appears with a short note where to find the statement. Click **Open page**. The first time,
   Chrome asks for access to this one bank and for noticing downloads.
3. Sign in at the bank and download the PDF yourself.
4. The extension notices the download, uploads it for exactly this account and month, and shows a notification. Click the
   icon again: the next account is shown.

### Other missing documents

**Show other missing documents** in the same card lists bills, yearly letters, tax documents and receipts from
[What is missing](howto/MissingDocuments.md) in DocuElevate. It works the same way: open the page, sign in, download. When
the document has been processed, its entry disappears from the list. Store the address of a sender there once, and the
extension offers **Open page** for all documents of this sender. Only `https://` addresses are accepted.

### Good to know

- The extension opens the page and waits for a PDF from this bank. It reads nothing else on the page, fills in no
  sign-in and never clicks for you.
- It waits for 30 minutes after **Open page** and takes one PDF per account or document. Other downloads are left alone.
- Some banks hand out a PDF only once or build it inside the page. Then the extension cannot fetch it again and says so:
  choose the saved file under **Or choose the downloaded PDF**. This also works without the permissions. If the bank shows
  the PDF in a tab, open the popup there and click **The PDF in this tab is the statement**.
- Wrong file sent? Open the receipts page of the month, upload the right one there, and delete the wrong document.
- No page is offered? Enter the web address of the account in [your accounts list](howto/AccountsList.md).
- An API token with limited scopes needs `profile:read` and `upload`, and `read` for the other missing documents. Receipts
  for payments are listed only with `payments:read`.

## How it talks to DocuElevate

| Action | Endpoint | Auth |
|---|---|---|
| Test connection | `GET /api/mobile/whoami` | `Authorization: Bearer de_…` |
| Send PDF | `POST /api/ui-upload` (multipart `file`) | `Authorization: Bearer de_…` |
| Send URL | `POST /api/process-url` | `Authorization: Bearer de_…` |
| Missing statements | `GET /api/receipt-months/{month}/statements` | `Authorization: Bearer de_…` |
| Statement of an account | `PUT /api/receipt-months/{month}/accounts/{id}` with the file's SHA-256 | `Authorization: Bearer de_…` |
| Other missing documents | `GET /api/missing` | `Authorization: Bearer de_…` |
| File for a missing document | `PUT /api/missing/file` with the entry and the file's SHA-256 | `Authorization: Bearer de_…` |

Bearer-authenticated requests are exempt from CSRF, and uploads count against the normal
upload rate limit and quotas. The API token is stored in `chrome.storage.local` and never synced.

## Permissions and privacy

See [`browser-extension/PERMISSIONS.md`](https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/PERMISSIONS.md)
and the [extension privacy policy](https://github.com/christianlouis/DocuElevate/blob/main/browser-extension/store/PRIVACY.md).

## Publishing to the Chrome Web Store

1. Bump `version` in `browser-extension/manifest.json`.
2. Run `./browser-extension/build.sh` and upload the zip from `browser-extension/dist/`.
3. Paste the texts and privacy answers from `browser-extension/CHROMEWEBSTORE.md`
   and upload the screenshots from `browser-extension/store/`. After a change to the popup, render them again with
   `node browser-extension/store/screenshots.js`.

## Limitations

- Firefox is not supported yet.
- The extension downloads the PDF a second time to upload it. PDFs that a site only delivers after a form POST, or one-time download links, cannot be re-downloaded and fail with an error.
- **Send whole page**: the extension saves the page as one HTML file (scripts removed, readable
  stylesheets and images inlined, `<base>` pointing at the original site) and uploads it. The server
  renders it to PDF with Gotenberg (Chromium). Content inside web components (shadow DOM) and
  cross-origin images or stylesheets the page cannot read are loaded by the server from their URL,
  so they can be missing behind a login or without outbound access.

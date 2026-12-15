# Permissions

| Permission | Why |
|---|---|
| `storage` | Keeps the server address, the API token (local only, never synced), the automatic-sending settings and the hashes of PDFs already sent. |
| `contextMenus` | Right-click entries "Send PDF to DocuElevate" and "Send URL to DocuElevate". |
| `notifications` | Tells you whether a PDF was sent, was already in DocuElevate, or failed. |
| `webRequest` | Reads the `Content-Type` of pages loaded in a tab to notice that the tab shows a PDF. Used to enable the popup button and, only if you switched it on, to send PDFs automatically. Observe-only: no request is blocked or changed. |
| Host access to all sites (`<all_urls>`) | PDFs can come from any site and DocuElevate is self-hosted on any domain. The extension needs it to download the PDF with your login and to upload it to your server. |

No content scripts are injected and no remote code is loaded. Data goes only to the
DocuElevate server you configure.

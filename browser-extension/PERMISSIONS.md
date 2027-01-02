# Permissions

The extension asks for no host access at install time. It gets access to a site only when you act.

| Permission | When | Why |
|---|---|---|
| `activeTab` | install | When you click the toolbar icon, press `Alt+Shift+D` or use the right-click menu, Chrome lets the extension read the PDF in **that tab only**, until you navigate away. |
| `storage` | install | Server address, API token (local only, never synced), automatic-mode settings (allowed and excluded sites), fingerprints of PDFs already sent, history of the last 50 sends (shown in the popup). For the browser session only: the month and the account, or the missing document, you are fetching. |
| `scripting` | install (no warning) | With `activeTab`, when you choose **Send whole page as PDF**: copies that page as HTML (scripts and password fields removed) to upload it. Also, only while **Also send PDFs I download** is on and only on the sites you allowed: `scripts/page-blobs.js` keeps PDFs the page builds itself (`blob:`) in the page's memory for up to five minutes, so that the one you download can be sent. |
| `contextMenus` | install | Right-click entries "Send PDF to DocuElevate", "Send this page to DocuElevate (as PDF)" and "Send URL to DocuElevate". |
| `notifications` | install | Shows whether a PDF was sent, was already in DocuElevate, or failed. |
| Your DocuElevate server (optional host permission) | when you click **Save and test** | To upload PDFs to the server you entered. Plain `http://` addresses are accepted only inside your own network. |
| Sites for automatic sending (optional host permission) | when you turn on automatic sending, add a site or allow "all sites" | Only the domains you list (and their subdomains), or all sites if you choose that. When a tab on such a site finishes loading, the extension checks whether it is a PDF: `.pdf` in the URL, else a HEAD request, else (if HEAD is refused or unclear) the first 8 bytes via a range request. Results are cached per URL. |
| `downloads` (optional) | when you turn on "Also send PDFs I download", or click **Open page** under "Fetch what is missing" | Notices finished downloads and reads their address, the page they came from, start time, MIME type and file name. A PDF from an allowed site, or from the bank or sender whose page you opened for a missing document (one PDF, within 30 minutes), is fetched again from its address, or read from the page if the page built it, and uploaded. Downloads are never changed or deleted. |
| One bank or sender (optional host permission) | when you click **Open page** under "Fetch what is missing" | To fetch the document you downloaded there once more and upload it. Asked per page, never for all sites. Of the page itself, only a PDF it built and you downloaded is read. |
| One other site (optional host permission) | when you right-click a PDF link that points to another site | To download that one PDF. |

The only script that runs in pages by itself is `page-blobs.js` (see `scripting`). No remote code is loaded. Data goes only to the
DocuElevate server you configure. You can withdraw site access at `chrome://extensions` → DocuElevate → Details → Site access.

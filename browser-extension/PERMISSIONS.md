# Permissions

The extension asks for no host access at install time. It gets access to a site only when you act.

| Permission | When | Why |
|---|---|---|
| `activeTab` | install | When you click the toolbar icon, press `Alt+Shift+D` or use the right-click menu, Chrome lets the extension read the PDF in **that tab only**, until you navigate away. |
| `storage` | install | Server address, API token (local only, never synced), automatic-mode settings (allowed and excluded sites), fingerprints of PDFs already sent, history of the last 50 sends (shown in the popup). |
| `scripting` | install (no warning) | Only with `activeTab`, when you choose **Send whole page as PDF**: copies that page as HTML (scripts and password fields removed) to upload it. |
| `contextMenus` | install | Right-click entries "Send PDF to DocuElevate", "Send this page to DocuElevate (as PDF)" and "Send URL to DocuElevate". |
| `notifications` | install | Shows whether a PDF was sent, was already in DocuElevate, or failed. |
| Your DocuElevate server (optional host permission) | when you click **Save and test** | To upload PDFs to the server you entered. |
| Sites for automatic sending (optional host permission) | when you turn on automatic sending, add a site or allow "all sites" | Only the domains you list (and their subdomains), or all sites if you choose that. When a tab on such a site finishes loading, the extension checks whether it is a PDF: `.pdf` in the URL, else a HEAD request, else (if HEAD is refused or unclear) the first 8 bytes via a range request. Results are cached per URL. |
| `downloads` (optional) | when you turn on "Also send PDFs I download" | Notices finished downloads and reads their address, the page they came from, MIME type and file name. A PDF from an allowed site is fetched again from its address and uploaded. Downloads are never changed or deleted. |
| One other site (optional host permission) | when you right-click a PDF link that points to another site | To download that one PDF. |

No content scripts are injected and no remote code is loaded. Data goes only to the
DocuElevate server you configure. You can withdraw site access at `chrome://extensions` → DocuElevate → Details → Site access.

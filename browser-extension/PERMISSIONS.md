# Permissions

The extension asks for no host access at install time. It gets access to a site only when you act.

| Permission | When | Why |
|---|---|---|
| `activeTab` | install | When you click the toolbar icon, press `Alt+Shift+D` or use the right-click menu, Chrome lets the extension read the PDF in **that tab only**, until you navigate away. |
| `storage` | install | Server address, API token (local only, never synced), automatic-mode settings, fingerprints of PDFs already sent. |
| `contextMenus` | install | Right-click entries "Send PDF to DocuElevate" and "Send URL to DocuElevate". |
| `notifications` | install | Shows whether a PDF was sent, was already in DocuElevate, or failed. |
| `webRequest` | install | Reads the `Content-Type` of pages on sites you allowed for automatic sending, to notice that a tab shows a PDF. Observe-only. Without a host permission it sees nothing. |
| Your DocuElevate server (optional host permission) | when you click **Save and test** | To upload PDFs to the server you entered. |
| Sites for automatic sending (optional host permission) | when you turn on automatic sending, add a site or allow "all sites" | Only the domains you list (and their subdomains), or all sites if you choose that. |
| One other site (optional host permission) | when you right-click a PDF link that points to another site | To download that one PDF. |

No content scripts are injected and no remote code is loaded. Data goes only to the
DocuElevate server you configure. You can withdraw site access at `chrome://extensions` → DocuElevate → Details → Site access.

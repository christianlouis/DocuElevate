# Send scans straight from an app or scanner

Many scan apps and scanners can save to a **WebDAV** folder or upload to **Paperless-ngx**. DocuElevate accepts both, so
you can keep the app you like. Every file that arrives becomes one of your documents.

## Connect an app

1. Open **Account → Scan apps and WebDAV** (`/account/scan-apps`).
2. Say what you want to connect, for example "Scan app on my phone", and choose **Create password**. The password is
   shown only once. Use a separate one for each app or scanner.
3. Enter the address and the password in the app:

| The app offers | Address | User name | Password or token |
|---|---|---|---|
| WebDAV | `https://<your server>/dav/` | anything | the password |
| Paperless-ngx | `https://<your server>/paperless` | anything, if it asks | the password, also where it asks for a token |

4. Send a test page. It shows up in your documents within a minute.

Good to know:

- The password can only upload. The app cannot see, change or delete your documents, so a lost phone gives nothing away.
  Its document list stays empty.
- Folders you choose in the app are accepted and ignored. DocuElevate decides itself where a document belongs.
- Titles, tags and correspondents set in a Paperless app are ignored too; DocuElevate finds them out itself.
- An upload that breaks off is thrown away, never half-processed. Send it again.
- **Remove** on the same page stops an app at once.

## Which apps

The Paperless address covers what an app needs to **upload**: the connection test, the upload and its progress. It does
not make DocuElevate a Paperless server, so apps for browsing an archive show an empty one.

These programs use only calls that DocuElevate answers. This was checked in their source code, not on a device:

- **Phone apps:** ScanToPaperless, Paperless-ngx Uploader, OSS Document Scanner
- **Scanner tools:** epson2paperless, node-hp-scan-to, scantopl

*Paperless Scanner* by napoleonmm83 leaves out the `/paperless` part of the address and therefore does not work.

WebDAV is a standard, but apps use it differently. If yours does not work, please open an issue and name the app.

- The WebDAV address is an inbox, not a network drive. Files cannot be opened, renamed, moved or deleted there, and
  Windows Explorer and macOS Finder cannot save to it.
- An app that uploads under a temporary name and renames the file afterwards does not work. Look for a setting that
  switches this off.
- Scanners that cannot do WebDAV can often use [SFTP](SftpScannerIntake.md) or [mail](EmailIngestion.md).

## For operators

- Both addresses are on by default. `SCAN_APP_INTAKE_ENABLED=false` switches them and the page off.
- Use HTTPS. The password is sent with every request, and phone apps often refuse plain HTTP.
- `PUBLIC_BASE_URL` decides which address the page shows.
- A reverse proxy must let the methods `PROPFIND`, `MKCOL`, `PUT` and `OPTIONS` through on `/dav`, and allow request
  bodies as large as your scans (nginx: `client_max_body_size`). The limit of DocuElevate is `MAX_UPLOAD_SIZE`.
- With `AUTH_ENABLED=false` everybody who reaches the server can upload, as on the upload page.
- Plan limits and the upload rate limit apply as for every other upload.

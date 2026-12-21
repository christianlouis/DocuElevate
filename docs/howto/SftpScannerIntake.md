# Scan straight into DocuElevate over SFTP

Scan-to-mail has a size limit (often 10 MB), so big stacks break off. Many network scanners can also save scans to
an SFTP server. DocuElevate can act as that server: every file your scanner uploads becomes one of your documents.

## For users

1. Open **Account → Scanner upload (SFTP)** (`/account/sftp`). The entry only appears when the operator has switched
   the service on.
2. Click **Create login**. DocuElevate shows the server, port, a user name (`scan-…`) and a password. The password is
   shown only once.
3. In the scanner's settings, add an SFTP destination (often under *Scan to network folder*, *Scan to FTP/SFTP* or
   *Scan to server*):
   - **Protocol:** SFTP (not FTP, not FTPS)
   - **Server / host** and **port:** as shown on the page
   - **User name** and **password:** as shown on the page
   - **Folder / path:** `/` (any folder name works; it is ignored)
   - **File type:** PDF (multi-page)
4. Scan a test page. It shows up in your documents within a minute.

Good to know:

- Your login only uploads. Nobody, you included, can download or list other files over SFTP.
- An upload that breaks off (cable, Wi-Fi, scanner switched off) is thrown away, never half-processed. Scan again.
- Files larger than the limit on the page are cut off and thrown away.
- **New password** replaces the old one at once; **Remove login** stops every scanner using it.
- Scripts and scanners that support key sign-in can use an SSH public key instead of the password.

### Brother, HP and others

- **Brother** office models: *Scan to SFTP* profile in the web interface (Scan → Scan to FTP/SFTP/Network/SharePoint).
  Choose *SFTP*, authentication *Password*. Some models ask you to accept the server key; compare it with the
  fingerprint the operator gives you.
- **HP Enterprise MFPs:** in the Embedded Web Server, open *Scan/Digital Send → Save to Network Folder* (or *Scan to
  SharePoint/FTP* on older firmware) and check whether *SFTP* is offered as a protocol. Not every model and firmware
  has it. If yours does not, keep scan-to-mail for small scans or use the network folder route in
  [HP Enterprise Printer Setup](HPPrinterSetup.md).

## For operators

The SFTP server is a small separate process. It needs the database and a folder it shares with the workers.

**Docker Compose:**

```bash
# .env
SFTP_INTAKE_ENABLED=true
SFTP_INTAKE_PUBLIC_HOST=docs.example.com   # what users type into the scanner
DOCUELEVATE_SFTP_PORT=2222                 # port published on the host

docker compose --profile sftp up -d
```

**Any other setup:** run `python -m app.sftp_intake` with the same environment as the workers, and make sure
`SFTP_INTAKE_SPOOL_DIR` (default `WORKDIR/sftp-intake`) is the same folder for the SFTP process and the
`upload_maintenance` worker.

- On first start the service creates a host key at `SFTP_INTAKE_HOST_KEY_PATH` and logs its fingerprint. Keep that
  file: a new key makes scanners refuse to connect.
- Open the port in your firewall only for the scanner network if you can.
- After 5 failed sign-ins within 15 minutes from one address or for one user name, further attempts are refused until
  the window passes.
- Each account can upload at most 600 files per hour. Plan limits apply when the files are taken in; files over the
  limit wait in the spool until the plan allows them, like mail during a paused plan.
- Settings: see [Configuration Guide → SFTP intake for scanners](../ConfigurationGuide.md#sftp-intake-for-scanners).

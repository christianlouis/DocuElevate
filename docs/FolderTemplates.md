# Folder templates: year folders that switch by themselves

Many people keep one folder per year, for example `/Posteingang/2026ff`. Without templates someone has to change
every destination on 1 January. With a template the destination folder is written once and filled in for each
document when it is delivered.

## How to use it

Open **Sources and destinations**, edit a destination and put a placeholder into its folder:

```
/Posteingang/{Eingangsjahr}ff
```

A document that arrives on 31 December 2026 goes to `/Posteingang/2026ff`; one that arrives on 1 January 2027 goes
to `/Posteingang/2027ff`. The form shows a preview for today and for 1 January of next year.

| Placeholder | English alias | Value |
|---|---|---|
| `{Eingangsjahr}` | `{intake_year}` | Year the document arrived in DocuElevate |
| `{Dokumentjahr}` | `{document_year}` | Year of the date on the document (from the AI file name); the intake year if the document has no date |
| `{Monat}` | `{month}` | Month the document arrived, two digits (`01` to `12`) |

## Details

- **Time zone:** the year and month are taken in the instance time zone, `REMINDER_TIME_ZONE` (default
  `Europe/Berlin`). A document received at 23:59 on 31 December Berlin time still counts for that year.
- **Which destinations:** Dropbox, WebDAV, Nextcloud, FTP, SFTP, rclone, iCloud Drive (field *folder*), Amazon S3
  (field *folder prefix*), OneDrive and SharePoint (field *folder path*), and the global Dropbox folder
  (`DROPBOX_FOLDER`). Google Drive uses a folder ID and has no templates.
- **Unknown placeholders** such as `{Person}` are refused when the destination is saved, with a message that lists
  the supported ones.
- **Safety:** every folder part that contains a placeholder is cleaned like a file name after it is filled in, so a
  template can never create `..` or turn a relative path into an absolute one.
- **Without placeholders** a destination behaves exactly as before.
- Existing documents are not moved. The template only decides where new deliveries go.

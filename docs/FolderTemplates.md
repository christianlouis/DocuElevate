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
| `{Bereich}` | `{area}` | The document's [topic folder](#topic-folders) from your own list; `Sonstiges` when none fits or no list is set |
| `{Standardablage}` | `{default_tree}` | The document's place in the [recommended structure](#recommended-structure), e.g. `Privat/2026/Steuer` (several folders); the document year when the simple structure applies |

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

## Topic folders

Some people file by year, others by topic (Wohnen, Gesundheit, Auto, Steuer). Under **Account → Topic folders**
(`/account/topic-folders`) you keep a list of up to 30 topic names, one per line. When the list is set, the AI picks
exactly one of them for every new document, or `Sonstiges` when none fits, and `/Julia/{Bereich}` files the document
into that folder.

- A Tribe admin can set a default list on the Tribe page. It applies to members who have no list of their own.
- An empty list switches topic folders off: the AI is not asked, and `{Bereich}` becomes `Sonstiges`.
- Topic names must work as folder names (no `/`, `\` or other characters a file name cannot have).
- Changing the list, or a document's topic, moves nothing that is already filed. Only new deliveries use it.
- The chosen topic is stored as `bereich` in the document's metadata.
- API: `GET`/`PUT /api/account/topic-folders` with `{"topics": [...]}`; Tribe default:
  `GET`/`PUT /api/tribes/{tribe_id}/topic-folders` (admins only).

## Recommended structure

If you do not want to design folders yourself, DocuElevate offers a recommended structure. Choose it under
**Account → Topic folders** (`/account/topic-folders`), card *Filing structure*. A Tribe admin can set it as the
default for the Tribe; your own choice wins.

With the recommended structure, the AI places every new document into one of these spheres and areas:

- **Privat**: *Dauerakte* (ID documents, insurance, contracts, bank, health, work, vehicles) and one folder per year
  (tax, receipts, bank, health, other).
- **Geschäftlich**: only when your context profile (**Account → Context**, `/account/context`) says you are self-employed. Dauerakte
  (contracts, tax office, insurance) and per year outgoing and incoming invoices, bank (by month), cash, tax office,
  tax adviser, other.
- **Immobilie (name)**: one branch per property from your context profile, with Dauerakte (purchase, plans,
  financing, insurance) and per year service charges, maintenance, property tax, bank (by month), tenants, other.

Use `{Standardablage}` in a destination's folder, for example `/Ablage/{Standardablage}`. A tax assessment for 2025
then lands in `/Ablage/Privat/2025/Steuer`, a policy in `/Ablage/Privat/Dauerakte/Versicherungen`. Folder names follow
your language setting (German or English).

- A year document without a reliable date goes to `Ohne Jahr` and appears once in the review list
  (`/attention/review`), so you can add the date.
- With the simple structure (default) nothing changes: the AI is not asked, and `{Standardablage}` is the document
  year.
- The choice is stored as `ablage` in the document's metadata. Already filed documents are not moved.
- API: field `filing_structure` (`simple`, `recommended`, or empty to inherit) in
  `GET`/`PUT /api/account/topic-folders` and `GET`/`PUT /api/tribes/{tribe_id}/topic-folders`.

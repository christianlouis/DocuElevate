# Companion files for AI assistants

DocuElevate can put a small Markdown file next to every PDF it files into a folder destination. AI assistants,
note apps and scripts can then work with your archive without DocuElevate, without MCP and offline.

```
/Archiv/2026/2026-11-03_Stromrechnung.pdf
/Archiv/2026/2026-11-03_Stromrechnung.md     <- companion file
/Archiv/_index/2026-11.md                     <- month overview
```

## Switch it on

Open **Integrations**, edit a destination and tick **Agent-readable companion file**.

- New folder destinations have it on.
- Existing destinations stay off. The integrations list asks once: **Turn on** or **No thanks**.
- Folder destinations are Dropbox, WebDAV, Nextcloud, FTP, SFTP, rclone, iCloud Drive, Amazon S3, Azure Storage,
  OneDrive, Box and SharePoint. Email, Notion, Paperless, Google Drive and the vector database get no companion file.

The companion file is sent after the PDF arrived. If it fails, the PDF delivery still counts as done; the document
page shows the failed step `agent_sidecar_<id>`.

## What is in the file

A YAML header between `---` lines, then the title and the short description:

```markdown
---
format: 1
docuelevate_id: 4711
titel: "Abschlagsrechnung Strom November"
datum: "2026-11-03"
absender: "Stadtwerke"
empfaenger: "Max Muster"
typ: "Invoice"
betrag: "84,50 EUR"
waehrung: "EUR"
schutzstufe: "C"
steuer:
  jahr: 2026
  kategorie: "other"
  zweck: null
  anteil: null
  status: "confirmed"
projekt: "Gartenweg 5"
tags: ["Strom", "Energie"]
original: "scan 001.pdf"
link: "https://docs.example.com/files/4711"
aktualisiert: "2026-12-21T09:00:00+00:00"
---

# Abschlagsrechnung Strom November

Abschlagsrechnung für Strom. Fällig am 15. November.
```

| Field | Meaning |
|---|---|
| `format` | Layout version. It goes up only when a field changes meaning or is removed. |
| `docuelevate_id` | The document's id in DocuElevate. |
| `titel`, `datum`, `absender`, `empfaenger`, `typ` | From the extracted metadata. `datum` is the document date, `null` when the document has none. |
| `betrag`, `waehrung` | The first amount found, as written in the document, and its currency code when it is clear. |
| `schutzstufe` | The [protection level](ProtectionLevels.md). `A` to `D1`: header and description. `D2` or `null` (not classified yet): header only. |
| `steuer` | The document's tax entry (year, category, status); `zweck` and `anteil` follow with #1581. |
| `projekt` | Names of your [projects](Projects.md) this document belongs to, separated by `; `, or `null`. Suggestions you have not confirmed are left out. |
| `tags`, `original`, `link` | Tags, the uploaded file name and the address of the document in DocuElevate. |
| `aktualisiert` | When the file was written (UTC). |

Unknown values are `null`. Strings are always quoted, so titles with colons, quotes or `#` stay valid YAML.

**Private documents** get the header only, without the description, whatever their level. Documents of **level E**
get no companion file and no line in the overviews; a file delivered earlier is replaced by an empty note.

## Month overview

`_index/YYYY-MM.md` sits in the destination's root folder: the configured folder up to its first placeholder, so
`/Archiv/{Eingangsjahr}` keeps its overview in `/Archiv/_index`. It is a table of date, title, sender, type,
amount, tax category and file name of every document the destination received for that month (by document date,
otherwise the intake date). It is written again after each delivery of that month.

For each property in your context profile the same folder also gets `_index/Immobilie <name>/<year>.md`, the
[property year file](PropertyYearFile.md) with everything of that property and year and what is missing.

## Corrections

When you edit a document's metadata, its privacy, its protection level or its tax entry, the companion file is written again about a
minute later. The PDF is not sent again.

## Existing documents

Companion files for documents filed earlier are written in slices of at most 500, newest first. Count first:

```bash
curl -X POST https://docs.example.com/api/integrations/12/sidecar-backfill \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"days": 90}'
```

The answer says how many documents qualify. Send `"apply": true` to queue them, then check a few files in the
destination before you widen `days`.

## Context profile (Kontext.md)

Under **Account → Context for agents** (`/account/context`) you note what an assistant needs to sort your documents:

| Field | Meaning |
|---|---|
| Calendar address (ICS) | Your calendar feed, e.g. `webcal://…`. Stored encrypted; DocuElevate keeps no appointments. Addresses on private or internal hosts are refused. It is never shown again after saving. |
| Employer, pays back | Your employer and what it reimburses (travel, overnight stays, meals). |
| Self-employed, profit calculation | Whether you run a business and how profit is calculated (EÜR, balance sheet, none). |
| Objects | Flats or houses you rent out or use yourself (name, address, kind). |
| Notes for agents | Free text, up to 2,000 characters. |

Each destination with companion files switched on gets the profile as `Kontext.md` in its `_index` folder, refreshed
whenever you save. The calendar address is never part of that file.

API: `GET /api/account/context` and `PUT /api/account/context` (own profile only; fields you leave out keep their
value; `"calendar_ics_url": ""` removes the address). The response says only `calendar_configured: true/false`.

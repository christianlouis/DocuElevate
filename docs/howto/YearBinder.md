# Print a year as a binder

DocuElevate can turn one year of documents back into a paper binder: one PDF with a cover, a numbered index, a tab
sheet per section and every document behind it. Print it duplex, punch it, file it.

## How to use it

1. Open **Tax folder** and click *Print this year as a binder*, or go to `/binder` directly.
2. Pick the year and what to print: *Everything*, or one branch of the
   [recommended structure](../FolderTemplates.md#recommended-structure) such as *Privat* or *Immobilie Gartenweg*.
3. Choose the order (oldest or newest first) and untick sections you do not want.
   The preview shows the page count and the approximate binder width (0.1 mm per page).
4. Click *Create PDF*. The PDF is ready after a short while and can be downloaded for 24 hours.

## What is in the PDF

- **Cover** with title, year, your name and the number of sections and documents.
- **Index** with section numbers, receipt numbers (`2.3` = section 2, third document), dates, titles and the page
  each one starts on.
- **Tab sheet** per section: a large section number, the title and a QR code.
- **Documents**, each page stamped small in the top right corner with its receipt and section number.
- **Blank backs** where needed, so the index, every tab sheet and every document start on a front side.

## Sections

- With the recommended structure, sections are the areas of the year folders (tax, receipts, bank …). The permanent
  file and documents without a reliable date are not part of a year binder.
- Without it, sections follow the document type the AI found (*Rechnung*, *Bescheid* …), plus *Sonstiges*.
- Duplicates appear once: files marked as duplicate are left out, and of files with identical content only the
  first stays. Incomplete scans replaced by a rescan, and whole stack scans that were split into documents, are left
  out too.
- Only your own documents are included.

## Scanning a binder back in

The QR code on each tab sheet uses the same format as the separator sheets (`/account/separator-sheets`). When you scan a whole binder, the
stack is split at every tab sheet, and the code names the year and the section (a property only by a short code,
never by its name or address).

## API

- `GET /api/binders/preview?year=2026&scope=all&order=oldest&exclude=<section key>`: sections, page count, width.
- `POST /api/binders` with `{"year", "scope", "order", "exclude"}`: queues the PDF (202).
- `GET /api/binders/{id}` and `GET /api/binders/{id}/download`: status and download, owner only, 24 hours.

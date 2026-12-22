# Missing pages and rescans

A scanner sometimes skips a sheet. DocuElevate notices this from the page
numbering printed on most letters ("Seite 2 von 3", "Page 2 of 3") and helps
you keep only the complete version when you scan the letter again.

## What DocuElevate checks

After a PDF is processed, DocuElevate reads the page numbers on every page:

- **Pages missing:** the last page says "Seite 2 von 3", numbers jump
  (1, then 3), or the file has fewer pages than "von y" says. The document gets
  the mark **Pages missing** in the documents list and a notice on its page.
- **Complete:** every page the numbering asks for is there.
- **Unknown:** the letter has no page numbers. Nothing is marked.

A page whose number could not be read still counts, and blank back sides of a
duplex scan do not. A stack of several letters is judged letter by letter.
To list every document with missing pages, open **Documents**, choose
**Filter** and pick the status **Pages missing**.

## Replacing an incomplete scan with a rescan

Scan the letter again. When `RESCAN_SUPERSEDE_ENABLED` is on, DocuElevate
compares the new scan with your incomplete documents from the last 60 days.
The old file is marked **Replaced by rescan** when all of this holds:

- both belong to you,
- the new scan is complete or has more pages,
- sender (or reference number) and document date agree,
- at least 80 % of the old file's words are in the new scan.

A replaced file is **never deleted**. It leaves the documents list, search and
delivery. You find it with the status filter **Replaced by rescan**. Its page
links to the new scan and has a **Restore** button that brings it back.

### What happens in Paperless-ngx

When the incomplete scan was already delivered to a Paperless-ngx 3.x destination, the complete scan becomes a new
**version** of that document there, labelled "Rescan". Paperless keeps one document, shows the complete scan, and
its title, date, correspondent, type and tags are updated. The old scan stays available in the document's version
list. The delivery step says "added as a new version of the replaced scan".

DocuElevate delivers a normal new document instead, and says so in the delivery step, when Paperless is still
version 2.x, when the old document is gone, or when the API token's user may not change it.

**Restore** brings the old file back in DocuElevate only. In Paperless, open the document, go to its versions and
delete the version labelled "Rescan".

## Try it first: the dry run

Before you switch on `RESCAN_SUPERSEDE_ENABLED`, see what it would do. On the
application host, run:

```bash
docuelevate --token de_… rescan-report --owner <your account> [--limit 2000]
```

The report lists the counts per verdict, every incomplete file with its
reasons, and the pairs a rescan would replace. It changes nothing.

## Settings

| Setting | Default | Effect |
|---|---|---|
| `PAGE_COMPLETENESS_CHECK_ENABLED` | `true` | Read page numbers and mark incomplete files |
| `RESCAN_SUPERSEDE_ENABLED` | `false` | Mark an incomplete file as replaced by its complete rescan |

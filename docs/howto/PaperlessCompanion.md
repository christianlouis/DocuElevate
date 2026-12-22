# Use DocuElevate in front of Paperless-ngx

DocuElevate takes in the scanner mail, splits stacks of letters, reads every document and hands single, named
documents to Paperless-ngx with title, date, correspondent, document type and tags already set. Paperless stays
your archive.

```
Scanner / mail / phone ──► DocuElevate ──► Paperless-ngx
                           split stacks     one named document,
                           read + name      fields already filled
                           route per person
```

## When you do not need this

- You scan single pages and are happy with Paperless mail rules and its own matching.
- You have no stacks, no missing-page checks and no routing between family members.
- You do not want an AI to read your letters. DocuElevate can run without AI, but then it only adds the stack
  split and the routing.

## Set it up (about 15 minutes)

1. **Create a token in Paperless.** In Paperless open *My Profile* and create an API token. Use a normal user
   that may add documents and create correspondents (and, if you switch it on below, document types and tags).
   Paperless's API page does not state a minimum permission list for the upload, so start with a user that can
   add documents and widen only if the delivery step reports a permission error.
2. **Add DocuElevate next to Paperless.** Add the DocuElevate services (see `docker-compose.yaml`; a lite image
   is planned in issue #1539) to the same compose project or network. Paperless needs no change.
3. **Add the destination.** In DocuElevate open *Setup, Destinations*, add *Paperless-ngx* and press
   **Paperless-ngx (recommended settings)**. Enter the Paperless address and the token.
4. **Point your scanner at DocuElevate.** Follow the guide at `/setup/scanner` in the app. Use separator sheets
   (`/account/separator-sheets`) when you scan stacks.
5. **Send a test scan** and open the document in Paperless. Title, date, correspondent, document type and tags
   should be set.

## What is handed over

Each document is uploaded with these fields (the `post_document` endpoint accepts `title`, `created`,
`correspondent`, `document_type` and `tags`):

| Paperless field | From DocuElevate |
|---|---|
| Title | the extracted title, else the file name |
| Created | the document date (the date prefix of the suggested file name) |
| Correspondent | the extracted correspondent |
| Document type | the extracted document type |
| Tags | up to eight extracted tags |

Existing correspondents, types and tags are found by name, ignoring case. A name that does not exist yet:

| Object | Default | Setting |
|---|---|---|
| Correspondent | created | `PAPERLESS_CREATE_CORRESPONDENTS`, or the checkbox on the destination |
| Document type | not created | `PAPERLESS_CREATE_DOCUMENT_TYPES` |
| Tag | not created | `PAPERLESS_CREATE_TAGS` |

When something is not created it is left off the document, and the delivery step names what was skipped. That is
not an error. A destination's own checkboxes override the global settings.

## Keep Paperless from doing the work twice

- **OCR.** DocuElevate delivers PDFs that already have a text layer. Paperless's default OCR mode only OCRs pages
  without text, which is what you want. Do not set a mode that forces OCR on every page. Check the exact setting
  name and values in the [Paperless configuration page](https://docs.paperless-ngx.com/configuration) for your
  version; the page names `PAPERLESS_OCR_MODE`, and it describes the safest mode as skipping pages that already
  have text.
- **Paperless's own suggestions.** If you use Paperless AI or matching rules, make sure they only fill fields that
  are still empty. This guide has not verified how the AI suggestions of your Paperless version behave; test it
  once with a single document before you scan a pile.

## Versions covered

Checked on 2026-12-21 against a live Paperless-ngx 3.6.2 and 2.20: a PDF is delivered with title, date and
correspondent, DocuElevate reads the result, and delivering the same file again does not create a second copy.

Paperless-ngx 3.x accepts a file it already has and stores it twice (2.x rejected it). DocuElevate therefore asks
Paperless for the file's checksum before each upload and skips the delivery when the document is already there.

A complete rescan of a letter with missing pages is added to the existing document as a new version (Paperless-ngx
3.x, checked on 2026-12-22 against 3.6.3). See [Missing pages and rescans](MissingPagesAndRescans.md).

## The address check

The Paperless address is checked with the same rule as every self-hosted destination when you save it and
again before each upload. An address inside your own network is allowed only where that setting already allows
it; this guide does not change the rule.

# Move your Paperless-ngx archive into DocuElevate

If you already keep your documents in Paperless-ngx, you can bring the whole archive over in one go. Titles,
correspondents, document types, tags, the created date and the text come along, so nothing has to be read or
classified again.

## Before you start

Add your Paperless server as a connection on **Integrations** (type Paperless-ngx): its address and an API token.
You find the token in Paperless under *My profile → API auth token*. If Paperless runs in your home network, the
operator has to allow its address with `INTEGRATION_ALLOWED_PRIVATE_HOSTS`.

## Import

1. Open **Sources and destinations → Import from Paperless-ngx** (`/setup/paperless-import`).
2. Pick the connection and how to import:
   - **Keep Paperless data (recommended):** text and metadata are taken over as they are. No OCR, no AI, no AI
     costs. The searchable PDF Paperless made becomes the processed file; the original is kept as well.
   - **Process again:** every original runs through DocuElevate's normal processing, including AI.
3. Click **Dry run**. It counts the documents and shows the first 20 with the data that would be taken over.
   Nothing is imported.
4. Click **Import**. Progress shows on the page.

Good to know:

- The import runs in the background in small steps. If it stops (Paperless not reachable, restart), click
  **Continue**: it goes on from where it ended.
- Nothing is imported twice: a document already taken from this Paperless server, or a file you already have in
  DocuElevate, is counted as *already there*.
- Imported documents belong to you alone and count towards your plan like uploads. When the plan's limit is
  reached, the import stops; click **Continue** once the plan allows more.
- Paperless itself is not changed. Users, permissions, notes and custom fields are not imported.

See also: [Use DocuElevate in front of Paperless-ngx](PaperlessCompanion.md) for the way back, delivering new
documents into Paperless.

# DocuElevate CLI Guide

The `docuelevate` command-line tool lets you interact with your DocuElevate instance
from a terminal, shell script, or CI/CD pipeline.  It is ideal for:

- Batch uploads from a script or cron job
- Downloading processed documents programmatically
- Searching documents in automation workflows
- Rotating API tokens safely without touching the web UI

---

## Installation

The CLI is included in the standard DocuElevate package.  After installing the
Python package (e.g. in a virtualenv), the `docuelevate` command is available. The
Docker image has no such command: use `python -m app.cli` there, with the same arguments.

```bash
pip install docuelevate          # or: pip install -e . inside the repo
docuelevate --help
```

---

## Authentication

Commands that use the API require a token. Create one at `/account/api-tokens` in the web UI,
or with the `docuelevate token create` command itself.

Provide the token in either of two ways:

| Method | Example |
|--------|---------|
| `--token` flag | `docuelevate --token de_xxxxx list` |
| Environment variable | `export DOCUELEVATE_API_TOKEN=de_xxxxx` |

The environment variable is recommended for scripts so that secrets never appear
in shell history or process listings.

---

## Configuration

| Option / Variable | Default | Description |
|-------------------|---------|-------------|
| `--url` / `DOCUELEVATE_URL` | `http://localhost:8000` | Base URL of the DocuElevate instance |
| `--token` / `DOCUELEVATE_API_TOKEN` | _(none)_ | API token for authentication |
| `--format` | `table` | Output format: `table` (human-readable) or `json` (pipe-friendly) |
| `--timeout` / `DOCUELEVATE_TIMEOUT` | `60` | HTTP request timeout in seconds |

Setting both `DOCUELEVATE_URL` and `DOCUELEVATE_API_TOKEN` in your environment
removes the need for flags on every invocation:

```bash
export DOCUELEVATE_URL=https://docs.example.com
export DOCUELEVATE_API_TOKEN=de_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
docuelevate list
```

---

## Commands

### `list` — List documents

```
docuelevate [OPTIONS] list [OPTIONS]
```

Returns a paginated list of documents stored in DocuElevate.

| Option | Default | Description |
|--------|---------|-------------|
| `--page` | `1` | Page number |
| `--per-page` | `25` | Items per page (max 200) |
| `--search` | — | Filter by filename substring |
| `--mime-type` | — | Filter by MIME type (e.g. `application/pdf`) |
| `--status` | — | Filter by status: `pending`, `processing`, `completed`, `failed` |
| `--sort-by` | `created_at` | Sort field |
| `--sort-order` | `desc` | Sort direction: `asc` or `desc` |

**Examples:**

```bash
# Human-readable table
docuelevate list

# Only completed PDFs
docuelevate list --status completed --mime-type application/pdf

# Pipe filenames to another command
docuelevate --format json list | jq -r '.[].filename'

# Search by filename
docuelevate list --search invoice
```

---

### `upload` — Upload files

```
docuelevate [OPTIONS] upload [OPTIONS] FILES...
```

Uploads one or more local files to DocuElevate for processing.  Multiple file
paths (or shell globs) can be provided for batch uploads.

| Option | Default | Description |
|--------|---------|-------------|
| `--batch-size` | `5` | Maximum uploads before reporting progress |

**Examples:**

```bash
# Upload a single file
docuelevate upload report.pdf

# Batch upload — all PDFs in a folder
docuelevate upload /scans/*.pdf

# Upload multiple files explicitly
docuelevate upload invoice.pdf contract.pdf receipt.png

# JSON output to capture task IDs
docuelevate --format json upload *.pdf | jq '.[].task_id'
```

---

### `download` — Download a file

```
docuelevate [OPTIONS] download [OPTIONS] FILE_ID
```

Downloads a processed (or original) file by its numeric ID.

| Option | Default | Description |
|--------|---------|-------------|
| `-o` / `--output` | _(server filename)_ | Destination file path |
| `--version` | `processed` | `processed` or `original` |

**Examples:**

```bash
# Download processed version of file #42
docuelevate download 42

# Save to a specific path
docuelevate download 42 -o /tmp/invoice.pdf

# Download the original (unprocessed) upload
docuelevate download 42 --version original -o original.pdf
```

---

### `search` — Full-text search

```
docuelevate [OPTIONS] search [OPTIONS] QUERY
```

Searches across document text, filenames, tags, and metadata using Meilisearch.

| Option | Default | Description |
|--------|---------|-------------|
| `--mime-type` | — | Filter by MIME type |
| `--document-type` | — | Filter by document type (e.g. `Invoice`) |
| `--tags` | — | Filter by tag |
| `--language` | — | Filter by language code (e.g. `en`, `de`) |
| `--page` | `1` | Page number |
| `--per-page` | `20` | Results per page (max 100) |

**Examples:**

```bash
# Simple search
docuelevate search "amazon invoice"

# With filters
docuelevate search "contract" --document-type Contract --language en

# Pipe file IDs to the download command
docuelevate --format json search "Q1 report" | jq -r '.[].file_id'
```

---

### `token` — Manage API tokens

The `token` sub-group provides commands to create, list, and revoke personal API
tokens — enabling **token rotation** without logging into the web UI.

#### `token create`

```
docuelevate token create NAME
```

Creates a new token.  The full token value is printed exactly once — store it
securely.

```bash
# Create a new token
docuelevate --token de_existing token create "CI Pipeline"

# Capture the new token value in a script
NEW_TOKEN=$(docuelevate --format json --token de_existing token create "Rotation" \
            | jq -r '.token')
```

#### `token list`

```
docuelevate token list
```

Lists all your tokens (active and revoked).

```bash
docuelevate token list

# JSON for scripting
docuelevate --format json token list | jq '.[] | select(.is_active) | .id'
```

#### `token revoke`

```
docuelevate token revoke [--yes] TOKEN_ID
```

Revokes a token by its numeric ID.  The token is immediately invalidated.

| Option | Description |
|--------|-------------|
| `--yes` / `-y` | Skip confirmation prompt |

```bash
# Interactive confirmation
docuelevate token revoke 3

# Non-interactive (for scripts)
docuelevate token revoke 3 --yes
```

---

### `rescan-report` — Dry run for missing pages and rescans

Runs on the application host (it reads the database and the stored PDFs).
It lists incomplete scans and the complete rescans that would replace them,
and changes nothing. See [Missing pages and rescans](howto/MissingPagesAndRescans.md).

```bash
docuelevate --token de_… rescan-report --owner alice --limit 2000
```

The token must belong to the account given with `--owner`. The output is JSON
with `counts`, `incomplete` and `superseded_pairs`.

### `mislabelled-files` — Find files stored as PDFs

Run this operator command on the application host. It reads the database and stored files directly without an API token.
The default dry run shows counts and file IDs across accounts, including unclaimed files and records whose
owner role cannot be verified. Use `--owner` to check a single account. The report makes no database changes,
edits no files and queues no work.

```bash
docuelevate mislabelled-files
docuelevate mislabelled-files --owner alice --json-output
docuelevate mislabelled-files --owner alice --apply --limit 5
```

The scan checks non-duplicate records marked as PDF by MIME type or filename, in ascending ID order.
It prefers the original and falls back to the local copy if the original is missing. It reads the first
8 KiB and only reads further to confirm an XML e-invoice (up to 5 MiB plus one byte to detect oversize files).

| Report key | What to do |
|---|---|
| `base64_pdf` | Reprocess to decode the working copy. The worker validates the entire encoding. |
| `einvoice_xml` | Reprocess to render the invoice as a PDF with the XML attached. |
| `other_xml` | Supply a supported XML e-invoice or a PDF. |
| `html`, `mime_wrapped` | Obtain the actual PDF from the sender or extract it from the message. |
| `zip` | Unpack the archive yourself and upload the individual documents. |
| `missing_file` | Check storage paths and read permissions. For old records, try [`relink-files`](#relink-files-give-old-records-their-original-file-back). |

**Reprocessing uses AI and may incur costs.** Only `--apply` queues work. It requires `--owner` and queues
only that account's idle `base64_pdf` and `einvoice_xml` records after verifying ownership and the owner role.
The limit (default 50) caps queued tasks, while the report still covers the full scan.
Start with a small limit and review the results.
Originals stay unchanged, so a later scan can report the same IDs and another apply can queue them again.
Use `--json-output` or the global `--format json` for `counts`, `file_ids`, `queued`, `dry_run` and `warning`.

### `renew-stamps` — Renew time stamps before they run out

Shows how many [time stamps](howto/ArrivalTimeStamps.md) are stored, when the first one runs out, and how many have to be
renewed within a year. Without `--apply` nothing is sent or changed.

```bash
docuelevate renew-stamps
docuelevate renew-stamps --json-output
docuelevate renew-stamps --apply
```

`--apply` sends one checksum for up to 20,000 stamps to the time stamping service. See
[Renewing time stamps](ConfigurationGuide.md#renewing-time-stamps).

### `received-files` — Find uploads that were left in the work directory

The worker copies each received file to the archive of originals and then removes it. Earlier versions left it in the
work directory for good, even after its document was deleted. This operator command finds those files.

```bash
docuelevate received-files
docuelevate received-files --json-output
docuelevate received-files --apply
```

It looks at documents directly in the work directory and in its `uploads` folder that are at least seven days old, and
that no document names as its own file:

| Group | Meaning | With `--apply` |
|---|---|---|
| `kept` | A document keeps the same bytes as its original or as the file that was sent. | Removed |
| `gone` | The processing log shows that the document was deleted for good. | Removed |
| `unknown` | Neither is certain, for example the only copy of a photo that was sent. | Stays |

Without `--apply` nothing changes. It compares checksums, so it can take a while on network storage. Run
[`relink-files`](#relink-files-give-old-records-their-original-file-back) first if old records still lack their file.

### `relink-files` — Give old records their original file back

Early versions did not archive the uploaded file. Their records can point to a temporary copy that no longer exists,
although the upload is still in the work directory. Run this operator command on the application host to find them.

```bash
docuelevate relink-files --owner alice --json-output
docuelevate relink-files --owner alice --apply --limit 50
docuelevate relink-files --owner alice --apply --process --limit 50
```

Without `--apply` nothing changes. The command looks at records of the account that have no archived original and no
file at their stored path. It compares files directly in the work directory and in its `tmp` folder, first by original
name, then by size. A record counts as `matched` only when the SHA-256 of the file equals the one stored at upload.
`not_found` lists the rest. Records of empty files are left out. A dry run hashes every match, so it can take a while on network storage.

`--apply` copies up to `--limit` matches (default 50) into the archive of originals and links the records. The files in
the work directory stay where they are. `--process` also queues the relinked records that have no text for OCR and
metadata. **This uses AI and may incur costs.** Start with a small limit and review the results. If queueing fails, the
record is listed under `not_queued` and stays linked. Reprocess it from the file page.

Relinked documents were delivered when they were uploaded, so automatic processing does not deliver them again and
sends no completion message, no review push and no webhook. This also applies when you reprocess them later.

### `text-layer` — Add the recognized text to older scans

Scans that were processed while `OCR_EMBED_TEXT_LAYER` was off have their text in DocuElevate only. This command puts it
into the processed PDF and replaces the copies that were already delivered. It uses local text recognition and no AI. Run
it on a host with the application's database settings and work directory.

```bash
docuelevate text-layer --owner ACCOUNT --limit 100                   # lists the documents, changes nothing
docuelevate text-layer --owner ACCOUNT --limit 20 --apply            # needs TEXT_LAYER_BACKFILL_ENABLED=true
docuelevate text-layer --owner ACCOUNT --results                     # counts per destination, and what was not replaced
docuelevate text-layer --owner ACCOUNT --stop                        # ends the run after the current documents
docuelevate text-layer --owner ACCOUNT --file-id 42 --apply --take-back   # puts the PDF without the layer back
```

Start with a small `--limit` and look at some documents at their destinations. The original never changes. The PDF without
the layer is kept in `<workdir>/text-layer/<file id>/`, so plan for that space. Delete the folder when you no longer need the
way back. The command can be repeated: finished documents are left out.

A delivered copy is replaced under the same name in the same place, and only where the destination still holds exactly the
file DocuElevate delivered. A copy that was moved, renamed, edited or deleted there is left alone. No second copy is created.

| Result | Meaning |
|---|---|
| `replaced` | Dropbox, Google Drive, OneDrive, Nextcloud, WebDAV, SFTP, S3 or Notion now has the file with the text. |
| `missing` | There is no file with this name in the folder of the destination. |
| `changed` | The file there is not the one DocuElevate delivered. |
| `too_large` | Notion got a smaller copy or parts at the time, or the new file is above its limit. |
| `own_text` | Paperless reads scans itself and already has its own searchable version. |
| `not_possible` | Mail, webhooks and other destinations that cannot replace a file. Nothing is sent again. |

### `signed-pdfs` — Repair older copies of signed PDFs

Until December 2026, filing a document wrote its title into the PDF. That broke the signature of a PDF that was signed
electronically. The originals were never changed. This command puts the signed original in the place of the processed copy
and replaces the copies that were already delivered. It uses no AI. Run it on a host with the application's database
settings and work directory.

```bash
docuelevate signed-pdfs --owner ACCOUNT --limit 10                  # lists the documents, changes nothing
docuelevate signed-pdfs --owner ACCOUNT --limit 10 --apply          # repairs them
docuelevate signed-pdfs --owner ACCOUNT --file-id 42 --results      # what happened at each destination
docuelevate signed-pdfs --owner ACCOUNT --file-id 42 --apply --take-back   # puts the copy from before back
```

Start with a small `--limit` and look at some documents at their destinations. The copy from before is kept in
`<workdir>/text-layer/<file id>/`. Delivered copies are replaced under the same rules and with the same results as for
`text-layer` above; `null` means that the copy still waits. Documents in the trash or under a legal hold are left out.
Paperless keeps the file it got: its copy cannot be replaced from outside.

### `versions` — Note the versions of older documents

DocuElevate keeps every version of a document (see
[Versions of a document](StorageArchitecture.md#versions-of-a-document)). Documents that were processed before get their
rows when they change for the first time. This command writes them for all documents of an account at once. It uses no AI
and changes no file. Run it on a host with the application's database settings and work directory.

```bash
docuelevate versions --owner ACCOUNT --limit 100            # counts, changes nothing
docuelevate versions --owner ACCOUNT --limit 100 --apply    # writes the rows
```

It reads every file once for its checksum, so run large archives in portions. It can be repeated: documents that have
their rows are left out. Files are linked, never copied. `not_linked` counts processed files that could not be linked
because the storage has no hard links; `without_original` counts documents whose received file is missing.

### `signatures` — Read who signed earlier documents

New documents are read by themselves. This command reads the electronic signatures of the documents an account already has,
newest first, and stores [who signed and the level](howto/SignedPdfs.md#who-signed-and-of-what-level). No file changes. It
uses no AI, but fetches the trusted lists of the European Union. Run it on a host with the application's database settings
and work directory.

```bash
docuelevate signatures --owner ACCOUNT --limit 20      # the 20 newest signed documents that were not read yet
docuelevate signatures --owner ACCOUNT                 # all of them
docuelevate signatures --owner ACCOUNT --file-id 42    # this one, also again
```

The result says how many documents have which level.

### `matters-link` — Link older letters that share a number

Links the letters of one account that are dated in the last days into [matters](howto/Matters.md). It uses no AI. Run it on
a host with the application's database settings; the API token must belong to the account.

```bash
docuelevate matters-link --owner ACCOUNT --days 90           # shows what would happen, changes nothing
docuelevate matters-link --owner ACCOUNT --days 90 --apply   # links them; needs MATTERS_BACKFILL_ENABLED=true
```

The result lists the counts and each matter with its letters. It can be repeated: letters already in a matter stay there.

### `addresses-read` — Fill the address book from older letters

New letters feed the [address book](howto/WriteLetters.md#address-book) by themselves. This command reads the letters an
account already has. It uses fixed rules and no AI, and it never overwrites what the person entered.

```bash
docuelevate addresses-read --owner <account id> --days 365           # trial run, shows only numbers
docuelevate addresses-read --owner <account id> --days 365 --apply   # store the addresses
```

Run it on the server. The API token must belong to the account.

### `payments-close` — Close reminders of invoices that were paid earlier

Closes the payment reminders of one account's invoices whose payment was linked before links did that themselves. The
[rule](howto/PaymentsAndReceipts.md#paid-invoices-are-done-by-themselves) is the one for new links, and it uses no AI. Run
it on a host with the application's database settings; the API token must belong to the account.

```bash
docuelevate payments-close --owner ACCOUNT           # shows what would happen, changes nothing
docuelevate payments-close --owner ACCOUNT --apply   # closes them; needs PAID_INVOICES_BACKFILL_ENABLED=true
```

The result lists the documents with the day of the payment, without amounts and names. It can be repeated: a reminder
that somebody opened again stays open and is counted under `reopened`.

### `emergency-login` — Sign in as admin while single sign-on is unreachable

Admins who sign in through single sign-on have no password in DocuElevate. When that service is down, or in a restored
copy, run this operator command in a shell of the application (for example `docker compose exec api …`):

```bash
python -m app.cli emergency-login                       # lists the admins, changes nothing
python -m app.cli emergency-login --account ACCOUNT     # asks, then prints a one-time password
```

Open `/login?message=Emergency+sign-in`, then sign in with the account id and the password.

- The password works once, within 15 minutes, for this account only. The session ends after 8 hours.
- The account keeps its documents and settings. The app on a phone cannot be connected with this password.
- Creating and using it are both recorded in the audit log as critical, the admin overview shows them for 7 days, and
  using it sends a message to the notification targets in `NOTIFICATION_URLS`.
- Without a shell there is no way to get such a password. It needs `SESSION_SECRET` and Redis, and it is never stored in
  the database or in a backup.
- The list shows accounts that signed in as admin before. An account with a complimentary plan appears there as well, so
  check the name before you confirm.

### `tribe-departures` — Who was removed from a Tribe

Somebody who is removed from a Tribe keeps the documents they own: these move to their personal space. This command
runs on the server and lists every removal with the number of documents that went along. It can also move them back,
for example after a removal by mistake.

```bash
docuelevate tribe-departures                    # the list, newest first
docuelevate tribe-departures --undo 3           # dry run: how many documents would move back
docuelevate tribe-departures --undo 3 --apply   # move them back into the Tribe
```

Invite the person again first and ask them: the other members then see the documents that are not private. Documents
that the person has given to somebody else since then stay where they are.

### `restore-originals` — Fetch missing originals from their external copies

Needs `ORIGINAL_COPY_DESTINATION` to have been on when the documents arrived. Run it on a host with the application's
settings and work directory, after the database and the last file backup are back.

```bash
docuelevate restore-originals            # dry run: how many originals are missing on disk
docuelevate restore-originals --apply    # download them
```

Existing files are never touched, and a download with a wrong checksum is thrown away. Exit code 1 means that some could
not be restored; the log names their document ids. Only originals come back. Reprocess those documents to get the
processed file again.

### `restore-check` — Check whether a restored database and its files belong together

A database backup is one moment. A file backup reads for minutes or hours. Run this operator command in the restored,
isolated copy before you trust it. It only reads.

```bash
python -m app.cli --format json restore-check \
  --database-at 2026-12-22T02:55:00+00:00 \
  --files-from 2026-12-22T02:00:00+00:00 --files-until 2026-12-22T02:50:00+00:00 \
  --workdir /restored --expected-documents 41520
```

Take the times from the backups themselves, not from the schedule. All three need a time zone. `WORKDIR` stays the
folder of the original installation, because the database stores those paths. `--workdir` is where the files are now.
Count `--expected-documents` in another source from the same moment, for example a database dump. After restoring only a
sample, list its document ids in a file and pass `--ids-from`.

| Outcome | Exit code | Meaning |
|---|---|---|
| `match` | 0 | Every stored path was found, and every compared checksum is right. |
| `time_gap` | 3 | The only differences are documents from the time between the two backups. |
| `different` | 1 | Something is missing, empty, changed or outside the folder, the count is wrong, or no file could be read. |

The report names document ids, never file names. These lines need an explanation:

- `newer_than_files`: the record arrived after the file backup began, and its file is missing.
- `newer_than_database`: a file without a record that is newer than the database. The document has to be uploaded again.
- `missing`: also a document whose processed copy was written during the file backup, or that was purged from the trash
  between the two backups. Look these ids up in the running installation.
- `changed`: the original has another checksum than at upload. Unlocked copies of password-protected PDFs are left out,
  because they keep the checksum of the protected file.
- `without_path` and `without_record`: only notes. Old installations have both without any loss.

### `metadata-pilot` — Capped pilot for documents without metadata

Operator command (#1604), run on the server (for example in the worker container), because it reads the database
directly. It asks the AI for metadata of the newest documents that have text but no metadata, writes the answers to a
JSON Lines file and checks a sample against a stronger model (`--check-model`, default: the top configured quality level). **Nothing in the database changes and nothing
is delivered.** The file holds only metadata fields, never document text.

```bash
docuelevate metadata-pilot --limit 200 --max-usd 5 \
  --price-in 0.25 --price-out 2.0 \
  --samples 20 --check-model gpt-6.3-astra --check-price-in 10 --check-price-out 50 \
  --out /workdir/pilots/metadata-pilot.jsonl
```

`--max-usd` is a hard ceiling for all calls. Before each call the pilot reserves the most it can cost: input tokens
counted with the tokenizer plus 15 %, 2,000 output tokens, and every retry for an answer without valid JSON, at the
prices you give per million tokens. `--check-share` (default 0.4) of the ceiling is kept for the check calls. The
summary prints the documents done, failures, the reserved amount and per field how often both models agree.

**OCR first.** Documents that never got text cannot take part in the plain pilot. With `--ocr-first` the pilot
instead takes the newest PDFs that have neither text nor metadata, runs Azure Document Intelligence on a temporary
copy (the stored file is not touched) and asks the AI with that fresh text. The OCR text is used only in memory; it
is not saved and not written to the output file. The pilot checks the original first, then the local copy.
It accepts a PDF header within the first 1,024 bytes unless the parser identifies a wrapper or another format.
If neither copy qualifies, the document is skipped before the pilot limit is applied.

```bash
docuelevate metadata-pilot --ocr-first --ocr-price-per-1k-pages 1.5 --ocr-max-pages 20 \
  --exclude-ids /workdir/pilots/skip-ids.json \
  --limit 200 --max-usd 5 --price-in 0.25 --price-out 2.0 \
  --samples 20 --check-model gpt-6.3-astra --check-price-in 10 --check-price-out 50 \
  --out /workdir/pilots/metadata-pilot-ocr.jsonl
```

`--ocr-share` (default 0.3) of `--max-usd` is kept for OCR, which reserves pages × price / 1000 before each call.
Longer PDFs than `--ocr-max-pages` are skipped. `--exclude-ids` takes a JSON file and skips every integer found in
its lists, for example documents another job is already reprocessing.

## Token Rotation

Rotate an API token safely without any downtime:

```bash
# 1. Create the replacement token
NEW_TOKEN=$(docuelevate --format json --token "$OLD_TOKEN" \
            token create "Rotated $(date +%Y-%m-%d)" | jq -r '.token')

# 2. Update consumers to use NEW_TOKEN, then revoke the old one
OLD_ID=$(docuelevate --format json --token "$OLD_TOKEN" token list \
         | jq '.[] | select(.is_active and (.token_prefix == "de_old_prefix")) | .id')
docuelevate --token "$NEW_TOKEN" token revoke --yes "$OLD_ID"
```

---

## Output Formats

### Table (default)

Human-readable, suitable for terminal use:

```
ID  FILENAME           SIZE   STATUS     CREATED_AT
--  -----------------  -----  ---------  -------------------
42  invoice_2026.pdf   98304  completed  2026-03-01T10:30:00
43  contract.pdf       51200  pending    2026-03-01T11:00:00
```

### JSON (`--format json`)

Machine-readable, pipe-friendly, suitable for `jq`, shell scripts, and CI:

```json
[
  {
    "id": 42,
    "filename": "invoice_2026.pdf",
    "size": 98304,
    "status": "completed",
    "created_at": "2026-03-01T10:30:00"
  }
]
```

---

## Pipe-Friendly Examples

```bash
# Download all completed PDFs in a folder
docuelevate --format json list --status completed --mime-type application/pdf \
  | jq -r '.[].id' \
  | xargs -I {} docuelevate download {} -o /backup/{}.pdf

# Count documents by status
docuelevate --format json list --per-page 200 \
  | jq 'group_by(.status) | map({status: .[0].status, count: length})'

# Search and get filenames
docuelevate --format json search "2026 invoice" \
  | jq -r '.[].filename'

# Batch upload all new files and capture task IDs
find /inbox -name "*.pdf" | xargs docuelevate upload \
  && echo "All uploaded"
```

---

## Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Success |
| `1` | One or more uploads failed (partial failure) |
| `2` | Invalid options or arguments |
| other | Fatal error (network, API, authentication) |

---

## Environment Variables Reference

| Variable | Description |
|----------|-------------|
| `DOCUELEVATE_URL` | Base URL of the DocuElevate instance |
| `DOCUELEVATE_API_TOKEN` | Personal API token (`de_…`) |
| `DOCUELEVATE_TIMEOUT` | HTTP request timeout in seconds (default: 60) |

---

## See Also

- [API Documentation](./API.md) — full REST API reference
- [User Guide](./UserGuide.md) — web UI guide including API token management
- [Configuration Guide](./ConfigurationGuide.md) — server-side configuration

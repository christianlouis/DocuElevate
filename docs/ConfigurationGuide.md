# Configuration Guide

DocuElevate is designed to be highly configurable through environment variables. This guide explains all available configuration options and how to use them effectively.

### Settings changed in the UI

Settings saved through the web UI are stored in the database and take effect without a restart. The process that handles the save reloads them right away. Every other process notices the change through the Redis key `docuelevate:settings_version`. Celery workers reload before their next task, and other API replicas check every 5 seconds. API, workers and beat also load the saved settings from the database when they start. The beat schedule is built only at that point: restart beat after you change an interval (for example `UPTIME_KUMA_PING_INTERVAL` or `WATCH_FOLDER_POLL_INTERVAL`), switch automatic backups on or off, or set the first `UPTIME_KUMA_URL`. With several API replicas, a change can therefore take up to about 5 seconds to reach all of them.

## Environment Variables

The lite image (one container) adds a few container-level variables (`PUID`, `PGID`, `LITE_WORKER_CONCURRENCY`, `DOCUELEVATE_DATA_DIR`) and changes some defaults. They are listed in [One-container install (lite)](SingleContainer.md#container-settings).

Configuration is primarily done through environment variables specified in a `.env` file.

### Core Settings

| **Variable**           | **Description**                                          | **Example**                    |
|------------------------|----------------------------------------------------------|--------------------------------|
| `DATABASE_URL`         | Path/URL to the SQLite database (or other SQL backend). Use the [Database Wizard](/database-wizard) for guided setup. See [Database Configuration](DatabaseConfiguration.md). | `sqlite:///./app/database.db`  |
| `DB_POOL_SIZE`         | Number of persistent connections in the pool per worker (PostgreSQL/MySQL only; ignored for SQLite). | `10` |
| `DB_MAX_OVERFLOW`      | Additional connections beyond `DB_POOL_SIZE` under burst load (PostgreSQL/MySQL only). | `20` |
| `DB_POOL_TIMEOUT`      | Seconds to wait for a pool connection before raising `TimeoutError` (PostgreSQL/MySQL only). | `30` |
| `DB_POOL_RECYCLE`      | Recycle connections after this many seconds to avoid stale connections (PostgreSQL/MySQL only). | `1800` |
| `REDIS_URL`            | Shared Redis URL for caching and as the default Celery route. | `redis://redis:6379/0`         |
| `CELERY_BROKER_URL`    | Optional dedicated Celery broker URL; falls back to `REDIS_URL`. | unset |
| `CELERY_RESULT_BACKEND` | Optional dedicated Celery result-backend URL; must resolve to a writable primary and falls back to `REDIS_URL`. | unset |
| `CELERY_BACKUP_QUEUE` | Celery queue for database backup and cleanup tasks; set this to isolate backups on a dedicated worker. | `document_processor` |
| `CELERY_UPLOAD_QUEUE` | Celery queue for external document delivery; set this to `upload_delivery` when a dedicated upload worker is deployed. | `document_processor` |
| `UPLOAD_DESTINATION_CONCURRENCY` | Maximum simultaneous uploads per concrete destination across workers; production compose default is 3, zero disables the gate. | `0` |
| `UPLOAD_DESTINATION_LEASE_SECONDS` | Crash-recovery Redis lease TTL; it is kept above the upload hard time limit. | `1200` |
| `WORKDIR`              | Working directory for the application.                  | `/workdir`                     |
| `WORKDIR_MIN_FREE_MB`  | Minimum free space on the work directory. Below it, new intake pauses: uploads answer `503` with `Retry-After`, watch folders skip the cycle and IMAP defers downloads. Documents already accepted keep processing. One notification is sent when intake pauses and one when it resumes. Free space is shown on `/status` and in `/api/diagnostic/healthz/ready`. | `5120` |
| `GOTENBERG_URL`        | Gotenberg PDF processing URL.                           | `http://gotenberg:3000`        |
| `MEILISEARCH_DELETION_MODE` | Operator-only deletion contract: `managed` (default, fail-closed cleanup) or `never_used` (only with an explicit no-data attestation). | `managed` |

External upload tasks use a 15-minute soft time limit and a 16-minute hard time limit; the
dedicated worker's 20-minute shutdown grace period lets active tasks finish cleanly. Late
acknowledgement preserves the source for redelivery when retry publication fails. Provider
operations remain at-least-once: an ambiguous provider result is not an exactly-once guarantee.
| `EXTERNAL_HOSTNAME`    | The host name users open. Requests with any other host name are refused; a port is ignored for this check. | `docuelevate.example.com`      |
| `PUBLIC_BASE_URL`      | Full public base URL including scheme (e.g., `https://docuelevate.example.com`). When set, overrides auto-detected URLs used for OAuth redirect URIs. **Required when your reverse proxy does not forward `X-Forwarded-Proto` headers.** | *(not set)* |
| `DEPLOYMENT_LABEL`     | Optional label shown during onboarding so users can distinguish installations. | *(empty)* |
| `DEFAULT_STORAGE_PATH` | Default folder suggested for newly configured sources and destinations. Give non-production deployments a clearly separated path. | `/DocuElevate` |
| `ALLOW_FILE_DELETE`    | Enable file deletion in the web interface (`true`/`false`). | `true`                      |
| `TRASH_RETENTION_DAYS` | Days a deleted document stays in the trash and can be restored; then the daily purge removes it for good, together with its files in `WORKDIR`. | `30` |
| `FACTORY_RESET_ON_STARTUP` | Wipe all user data on every startup (demo/testing). | `false` |
| `ENABLE_FACTORY_RESET` | Show the System Reset page in the admin UI.         | `false` |

For example, a disposable preproduction Canary should use
`DEPLOYMENT_LABEL="Preprod Canary"` and
`DEFAULT_STORAGE_PATH="/DocuElevate Preprod Canary"`. These are deployment
settings, not image build parameters, so the same image can be promoted safely
without inheriting another environment's folders.

### DearConcierge knowledge bridge (preproduction pilot)

These settings are disabled by default. Enable them first in preproduction and keep
Qdrant private to the cluster. Inject all tokens and secrets from the deployment's
secret manager; do not store them in `.env` files committed to source control.

| Variable | Description | Default |
|----------|-------------|---------|
| `VECTOR_INDEX_ENABLED` | Enable chunk indexing and the knowledge search API. | `false` |
| `VECTOR_INDEX_DELETION_MODE` | Operator-only deletion contract: `managed` (default, fail-closed cleanup) or `never_used` (only with an explicit no-data attestation; rejected while indexing is enabled). | `managed` |
| `VECTOR_INDEX_URL` | Internal Qdrant base URL. | `http://qdrant:6333` |
| `VECTOR_INDEX_API_KEY` | Qdrant API key sent only to the internal service. | unset |
| `VECTOR_INDEX_COLLECTION` | Qdrant collection for document chunks. | `docuelevate_documents` |
| `VECTOR_UPSERT_BATCH_SIZE` | Maximum Qdrant points per upsert request. | `100` |
| `VECTOR_CHUNK_TOKENS` | Target token count per chunk. | `600` |
| `VECTOR_CHUNK_OVERLAP_TOKENS` | Token overlap between adjacent chunks. | `80` |
| `VECTOR_EMBEDDING_BATCH_TOKENS` | Maximum aggregate tokens per embedding request; larger documents use multiple ordered requests. | `200000` |
| `VECTOR_INDEX_IN_MEMORY` | Keep a compressed copy of all vectors in the memory of Qdrant, so that a search does not have to read thousands of vectors from disk. Takes about 1.6 KB per chunk (about 400 MB for 250,000 chunks). A change is applied when the next document is indexed; Qdrant then rebuilds its index in the background and keeps answering. Quantization that you set in Qdrant yourself is left alone. | `true` |
| `VECTOR_INDEX_TIMEOUT_SECONDS` | Qdrant request timeout. | `30` |
| `RAG_CHAT_MODEL` | Model used only for source-grounded document chat. This is independent from metadata/OCR model selection and can be changed from database-backed settings without restarting app or workers. | `gpt-5-nano` |
| `DOCUMENT_INTAKE_SHARED_SECRET` | Optional dedicated secret for the controlled legacy sender. | unset |
| `DOCUMENT_INTAKE_SHARED_OWNER_ID` | Owner/principal assigned to shared-secret intake. | `legacy-bridge` |
| `DOCUMENT_BRIDGE_ENABLED` | Send completed documents to another DocuElevate intake. | `false` |
| `DOCUMENT_BRIDGE_URL` | Full HTTPS URL of the destination `/api/intake/documents`. | unset |
| `DOCUMENT_BRIDGE_BEARER_TOKEN` | Preferred destination personal API token. | unset |
| `DOCUMENT_BRIDGE_SHARED_SECRET` | Dedicated intake-secret fallback when no Bearer token is used. | unset |
| `DOCUMENT_BRIDGE_SOURCE` | Provenance label included in deliveries. | `docuelevate-legacy` |

In multi-user mode, DocuElevate keeps a single operator-managed Qdrant collection and
isolates tenants with indexed `owner_id` and `document_id` payload filters before
ranking. Explicitly shared document IDs are added to the caller's filter. Relational
authorization is checked again before source text is returned, and ordinary users do
not receive global collection sizes from the knowledge status API.

Example preproduction service configuration (secret values omitted):

```dotenv
VECTOR_INDEX_ENABLED=true
VECTOR_INDEX_DELETION_MODE=managed
VECTOR_INDEX_URL=http://docuelevate-qdrant:6333
VECTOR_INDEX_COLLECTION=docuelevate_documents
VECTOR_CHUNK_TOKENS=600
VECTOR_CHUNK_OVERLAP_TOKENS=80
VECTOR_EMBEDDING_BATCH_TOKENS=200000
RAG_CHAT_MODEL=gpt-5-nano
```

The vector collection is derived state. PostgreSQL and the document work directory
remain authoritative, so the collection can be recreated and repopulated with
`POST /api/knowledge/reindex?limit=100000`. Without `limit` the request covers only the
first 1,000 accessible documents. While a document is indexed again, search keeps
showing its previous chunks until the new ones are complete. The Qdrant API key, intake secret, and bridge token
must each be distinct from database, session, OpenAI, and OAuth client secrets.

### Search ranking

Combines keyword search with search by meaning. See [How search results are ranked](SearchRanking.md).

| **Variable** | **Description** | **Default** |
|---|---|---|
| `HYBRID_SEARCH_MODE` | `off`, `on_request` (only for requests with `mode=hybrid` or `mode=semantic`) or `always`. Every combined search computes one embedding of the query. | `on_request` |
| `HYBRID_SEARCH_SEMANTIC_WEIGHT` | Share of the meaning from 0 to 1; the rest is for the keywords. | `0.45` |
| `HYBRID_SEARCH_RECENCY_WEIGHT` | Bonus for recently added documents from 0 to 1; halves with every year of age. | `0` |

### Batch Processing Settings

Control how the `/processall` endpoint handles large batches of files to prevent overwhelming downstream APIs.

| **Variable**                      | **Description**                                                                                    | **Default** |
|-----------------------------------|----------------------------------------------------------------------------------------------------|-------------|
| `PROCESSALL_THROTTLE_THRESHOLD`   | Number of files above which throttling is applied. Files <= threshold are processed immediately.  | `20`        |
| `PROCESSALL_THROTTLE_DELAY`       | Delay in seconds between each task submission when throttling is active.                          | `3`         |
| `CORPUS_BACKFILL_BATCH_SIZE` | Maximum provider entries requested per Dropbox corpus page. | `10` |
| `CORPUS_BACKFILL_DOWNLOAD_CONCURRENCY` | Parallel Dropbox downloads for opt-in index-first initial backfills; bounded to 8. | `1` |
| `CORPUS_BACKFILL_DEFERRED_OCR_ENABLED` | Run a low-priority OCR-only second pass for index-first documents without embedded text. | `false` |
| `CORPUS_BACKFILL_DEFERRED_CONVERSION_ENABLED` | Convert Office, text, HTML and Markdown files of an index-first corpus to PDF in a low-priority second pass and index their text. Needs `GOTENBERG_URL`. | `false` |
| `CORPUS_BACKFILL_OCR_BATCH_SIZE` | Maximum deferred OCR tasks queued per coordinator pass; the same limit applies to conversions. | `2` |
| `CORPUS_BACKFILL_OCR_RECHECK_SECONDS` | Seconds between deferred OCR backlog capacity checks. | `30` |
| `CORPUS_BACKFILL_QUEUE_HIGH_WATERMARK` | Pause corpus backfills at this number of queued, worker-reserved and running Celery tasks. | `50` |
| `CORPUS_BACKFILL_RESUME_DELAY_SECONDS` | Seconds before a queue-limited backfill checks capacity again. | `30` |
| `CORPUS_BACKFILL_TASK_PRIORITY` | Celery Redis priority for corpus coordinator tasks; `9` runs behind normal priority `0` work. | `9` |
| `CORPUS_BACKFILL_DAILY_LLM_TOKEN_BUDGET` | Conservative database-backed UTC-day token budget for corpus imports only; survives broker restarts; `0` disables it. | `0` |
| `CORPUS_BACKFILL_LLM_TOKEN_RESERVATION_PER_DOCUMENT` | Tokens reserved per queued corpus document; metadata prompt/output headroom is enforced automatically. | `10000` |
| `METADATA_MAX_INPUT_TOKENS` | Maximum document-text tokens sent to metadata extraction; keeps the beginning plus a short ending. | `8000` |

Dropbox Watch Folder integrations may override these defaults with
`backfill_batch_size`, `backfill_download_concurrency`, `backfill_deferred_ocr_enabled`,
`backfill_deferred_conversion_enabled`,
`backfill_ocr_batch_size`, `backfill_ocr_recheck_seconds`, `backfill_queue_high_watermark`,
and `backfill_resume_delay_seconds` in their database-backed integration config.
The importer commits progress after every queued document and reuses the
Dropbox cursor, so pausing or restarting a worker does not require rescanning
the completed portion of the corpus.

When deferred OCR is enabled, the fast first pass still indexes embedded PDF
text immediately. After the initial true-up completes, scanned PDFs and images
marked `needs_ocr` are processed in bounded, low-priority batches. Their OCR text
goes directly to the vector index; metadata LLM extraction and destination
distribution remain skipped.

**Example Usage**: When processing 25 files with default settings:
- Files are staggered: file 0 at 0s, file 1 at 3s, file 2 at 6s, etc.
- Total queue time: (25-1) × 3 = 72 seconds
- Prevents API rate limit issues and ensures smooth processing

### Task Retry Settings

Failed Celery tasks are automatically retried with exponential backoff and optional jitter. Different task types use different default delays (OCR tasks wait longer than upload tasks to account for API rate limits).

| **Variable**             | **Description**                                                                                                                                   | **Default**     |
|--------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------|-----------------|
| `TASK_RETRY_MAX_RETRIES` | Maximum number of retry attempts for any failed task.                                                                                             | `3`             |
| `TASK_RETRY_DELAYS`      | Comma-separated list of countdown values in seconds for each retry attempt. Values beyond the list double the last entry for subsequent retries. | `60,300,900`    |
| `TASK_RETRY_JITTER`      | Apply ±20 % random jitter to countdowns to prevent thundering-herd problems when many tasks fail at the same time.                               | `true`          |

**Per-task-type policies** (not overridable via environment variables; set in code):

| Task type               | Default delays (s)     | Notes                                               |
|-------------------------|------------------------|-----------------------------------------------------|
| General tasks           | 60, 300, 900           | Controlled by `TASK_RETRY_DELAYS`                   |
| OCR / AI tasks          | 120, 600, 1800         | Longer waits for API rate-limit windows to clear    |
| Cloud-storage uploads   | 60, 300, 900           | Controlled by `TASK_RETRY_DELAYS`                   |

**Example – aggressive retries for a high-availability setup:**

```dotenv
TASK_RETRY_MAX_RETRIES=5
TASK_RETRY_DELAYS=30,120,600,1800,3600
TASK_RETRY_JITTER=true
```

**Example – conservative retries with longer back-off:**

```dotenv
TASK_RETRY_MAX_RETRIES=3
TASK_RETRY_DELAYS=300,900,3600
TASK_RETRY_JITTER=true
```

### Client-Side Upload Throttling

Control how the web UI queues and paces file uploads to avoid overwhelming the backend, especially when dragging large directories (potentially thousands of files) onto the upload area.

| **Variable**               | **Description**                                                                                                               | **Default** |
|----------------------------|-------------------------------------------------------------------------------------------------------------------------------|-------------|
| `UPLOAD_CONCURRENCY`       | Maximum number of files uploaded simultaneously from the browser.                                                            | `3`         |
| `UPLOAD_QUEUE_DELAY_MS`    | Delay in milliseconds between starting each upload slot. Staggers upload starts to smooth out server load.                   | `500`       |

**Adaptive back-off**: The browser automatically slows down if the server responds with HTTP 429 (Too Many Requests). It reads the `Retry-After` header, pauses the queue for the indicated time, doubles the inter-slot delay (exponential back-off, capped at 30 s), and reduces concurrency to 1. After 5 consecutive successes it gradually recovers toward the configured values.

**Example**: With `UPLOAD_CONCURRENCY=3` and `UPLOAD_QUEUE_DELAY_MS=500`, a directory of 5,000 files is uploaded ≈ 3 at a time with 500 ms pacing – the backend processes files at its own rate while the queue drains in the background without triggering API rate limits.

### Per-User Upload Rate Limiting

Server-side rate limiting that prevents any single user from overwhelming the system with bulk uploads. The limiter uses a Redis-backed sliding window and dynamically adjusts limits based on system health.

| **Variable**                   | **Description**                                                                                                              | **Default** |
|--------------------------------|------------------------------------------------------------------------------------------------------------------------------|-------------|
| `UPLOAD_RATE_LIMIT_PER_USER`   | Maximum uploads allowed per user within the sliding window. Effective limit may be reduced under load.                       | `20`        |
| `UPLOAD_RATE_LIMIT_WINDOW`     | Sliding window size in seconds.                                                                                              | `60`        |

**Health-aware dynamic limiting**: The effective per-user limit is automatically reduced when the system is under heavy load:

| **System condition**           | **Effective limit** | **Trigger**                    |
|--------------------------------|---------------------|--------------------------------|
| Normal                         | 100 % of base       | Queue < 50, CPU load normal    |
| Moderate load                  | 50 % of base        | Queue 50–100 or CPU > 1.5×    |
| High load                      | 25 % of base        | Queue 100–200 or CPU > 2×     |
| Critical load                  | 10 % of base        | Queue > 200 or CPU > 3×       |

When a user exceeds the limit, the server returns **HTTP 429 Too Many Requests** with a `Retry-After` header. The browser client (see *Client-Side Upload Throttling* above) automatically pauses and retries.

> **Note**: The limiter fails open — if Redis is unavailable, all uploads are allowed through so that a monitoring outage never blocks document processing.

### Automatic PDF unlocking

Apply migrations `090_pdf_passwords` and `091_pdf_password_preference` before updating the API and processing workers.
Use the same stable instance encryption key on both. When rotating the key, include
saved PDF passwords in the existing key rotation procedure.

| Variable | What it controls | Default |
|---|---|---|
| `PDF_PASSWORD_AUTO_MAX_MB` | Maximum size of a protected PDF for automatic checks, in units of 1,048,576 bytes. | `50` |
| `PDF_PASSWORD_AUTO_BUDGET_SECONDS` | Time in seconds for all saved passwords together, including writing the unlocked copy. | `20` |

Set either value to zero to skip automatic checks. Restart the processing workers after a change.
The manual **Try my saved passwords** action uses one shared deadline for the request, including
all selected documents. It allows at least 20 seconds and honors a larger configured budget.
It counts as one manual attempt per document. Selecting one label remains possible after a timeout.
Only the document owner's saved passwords are eligible, including for a shared inbox.
Single-user installations use the same local account as privacy rules.

The worker tries the owner's saved entries, most recently used first, in a time-limited child process.
There is no fixed storage count. A large collection may not fit in the budget. The owner can also
select a single entry. Automatic saving of successful typed inputs is off until each account opts in.
After a complete miss, timeout or failed child process it skips repeat attempts until the document
content or the set of saved passwords changes. Restoring an unavailable encryption key allows
a first check without editing the saved passwords. If the file is too large, the time runs out or the check fails, the document
stays in **Password-protected PDFs** for manual unlocking. The original directory must support
hard links. The encrypted original remains available until successful finalization.

### Guessing an unknown PDF password (UPPPDF)

When the account does not know a locked PDF's password, DocuElevate can try to guess it with
[UPPPDF](https://github.com/abozaralizadeh/UPPPDF) (MIT, vendored in `app/vendor/upppdf.py` and driven
by pikepdf, so no extra PDF libraries are pulled in): a list of common passwords and, optionally,
`pdfcrack` brute force. This never breaks strong (AES-256) encryption. It is **off by default** and
only ever runs against a document the account owns, one document at a time, from the document's own
page. The whole attempt runs in an isolated child process whose entire process group is killed when
the budget elapses, so a guess never outlives its time limit or blocks document processing.

| Variable | What it controls | Default |
|---|---|---|
| `PDF_PASSWORD_GUESS_ENABLED` | Offer the **Guess the password** action for a locked PDF the account owns. | `false` |
| `PDF_PASSWORD_BRUTEFORCE_ENABLED` | Also try `pdfcrack` brute force during a guess. Needs the `pdfcrack` tool. | `false` |
| `PDF_PASSWORD_GUESS_MAX_MB` | Skip guessing above this size, in units of 1,048,576 bytes. | `25` |
| `PDF_PASSWORD_GUESS_BUDGET_SECONDS` | Hard time limit per guess. The attempt is killed when it elapses. | `60` |

The full Docker image ships `qpdf` and `pdfcrack` for this. Keep the budget small so brute force
stays short; raise it only when you accept the extra compute per locked PDF. Restart the API and
processing workers after a change to the size or budget.

To try a whole backlog of locked PDFs at once, run the CLI in a worker pod:
`docuelevate --token <de_…> pdf-guess-batch --owner <account>`. It works only on that account's own
documents, one at a time, waits out a busy processing queue, and stops at `--total-seconds` (default
900). It is a dry run that only lists the candidate file IDs unless you add `--apply`; add
`--bruteforce` to include `pdfcrack`. A found password is never printed or stored.

### File Upload Size Limits

**Security Feature**: Control file upload sizes to prevent resource exhaustion attacks. See [SECURITY_AUDIT.md](https://github.com/christianlouis/DocuElevate/blob/main/SECURITY_AUDIT.md#5-file-upload-size-limits) for security details.

| **Variable**              | **Description**                                                                                              | **Default**   |
|---------------------------|--------------------------------------------------------------------------------------------------------------|---------------|
| `MAX_UPLOAD_SIZE`         | Maximum file upload size in bytes. Files exceeding this limit are rejected.                                | `1073741824` (1GB) |
| `MAX_SINGLE_FILE_SIZE`    | Optional: Maximum size for a single file chunk in bytes. Files exceeding this are split into smaller parts. | `None` (no splitting) |
| `MAX_REQUEST_BODY_SIZE`   | Maximum request body size in bytes for non-file-upload requests (JSON, form data, etc.). File uploads use `MAX_UPLOAD_SIZE` instead. | `1048576` (1MB) |

**Configuration Examples:**

```bash
# Default: Allow up to 1GB uploads, no splitting, 1MB JSON/form body limit
MAX_UPLOAD_SIZE=1073741824
MAX_REQUEST_BODY_SIZE=1048576

# Conservative: 100MB max, split files over 50MB
MAX_UPLOAD_SIZE=104857600
MAX_SINGLE_FILE_SIZE=52428800

# Large files: 2GB max, split files over 500MB
MAX_UPLOAD_SIZE=2147483648
MAX_SINGLE_FILE_SIZE=524288000
```

**File Splitting Behavior:**
- When `MAX_SINGLE_FILE_SIZE` is configured and a PDF exceeds this size, it is automatically split into smaller chunks
- **IMPORTANT:** Splitting is done at **PAGE BOUNDARIES**, not by byte position
  - Uses pypdf to properly parse PDF structure
  - Each output file is a complete, valid PDF containing whole pages
  - No risk of corrupted or broken PDF files
  - Pages are distributed across output files to stay under size limit
- Each chunk is processed sequentially as a separate task
- Only works for PDF files (images and office documents are converted to PDF first)
- Original file is removed after successful splitting
- Useful for very large PDFs to prevent memory issues during processing

**Use Cases:**
- **Default (1GB, no splitting)**: Suitable for most deployments handling typical documents
- **With splitting**: Recommended for servers with limited memory or when processing very large scanned documents
- **Higher limits**: For environments specifically designed to handle large architectural plans, books, or scanned archives

### Watch Folder Ingestion

DocuElevate can automatically monitor directories for new files and ingest them without any manual action.
This works for:
- **Local filesystem paths** — including SMB/CIFS shares, NFS mounts, or any path accessible to the Docker container
- **FTP server directories** — using the configured FTP connection credentials
- **SFTP server directories** — using the configured SFTP connection credentials

#### Local Watch Folders

Mount the share or directory into the Docker container and configure one or more paths to watch.

| **Variable**                        | **Description**                                                                              | **Default** |
|-------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `WATCH_FOLDERS`                     | Comma-separated list of **absolute** local filesystem paths to poll for new files.          | *(empty)*   |
| `WATCH_FOLDER_POLL_INTERVAL`        | How often to scan the folders, in minutes.                                                  | `1`         |
| `WATCH_FOLDER_DELETE_AFTER_PROCESS` | Delete source files from the watch folder after they are successfully enqueued. When `false`, processed files are tracked in a cache file to prevent re-ingestion. | `false` |

**Example (docker-compose.yaml):**

```yaml
services:
  worker:
    volumes:
      - /mnt/smb/scanner:/watchfolders/scanner  # SMB/CIFS share mounted on the host
      - /mnt/nfs/inbox:/watchfolders/inbox       # NFS mount
    environment:
      WATCH_FOLDERS: /watchfolders/scanner,/watchfolders/inbox
      WATCH_FOLDER_POLL_INTERVAL: 1
      WATCH_FOLDER_DELETE_AFTER_PROCESS: false
```

> **Tip for HP Scanners and MFPs**: Configure your scanner's "Scan to Network Folder" to point at an SMB share that is also mounted into the DocuElevate worker container. DocuElevate will pick up the scan files automatically every minute. No email forwarding is required.

#### FTP Ingest (Watch Folder)

DocuElevate can poll an FTP server directory for new files. It reuses the FTP connection settings already configured for uploads.

| **Variable**                      | **Description**                                                                                | **Default** |
|-----------------------------------|------------------------------------------------------------------------------------------------|-------------|
| `FTP_INGEST_ENABLED`              | Enable FTP folder watching (`true`/`false`).                                                  | `false`     |
| `FTP_INGEST_FOLDER`               | Path on the FTP server to poll (e.g. `/incoming`). Uses the existing FTP connection settings. | *(empty)*   |
| `FTP_INGEST_DELETE_AFTER_PROCESS` | Delete files from the FTP server after they are downloaded and enqueued.                      | `false`     |

**Example:**

```dotenv
# Existing FTP upload settings (also used for ingest)
FTP_HOST=ftp.example.com
FTP_USERNAME=docuelevate
FTP_PASSWORD=secret

# FTP ingest configuration
FTP_INGEST_ENABLED=true
FTP_INGEST_FOLDER=/incoming
FTP_INGEST_DELETE_AFTER_PROCESS=false
```

#### SFTP Ingest (Watch Folder)

DocuElevate can poll an SFTP server directory for new files. It reuses the SFTP connection settings already configured for uploads.

| **Variable**                       | **Description**                                                                                 | **Default** |
|------------------------------------|-------------------------------------------------------------------------------------------------|-------------|
| `SFTP_INGEST_ENABLED`              | Enable SFTP folder watching (`true`/`false`).                                                  | `false`     |
| `SFTP_INGEST_FOLDER`               | Path on the SFTP server to poll (e.g. `/uploads/inbox`). Uses the existing SFTP connection settings. | *(empty)* |
| `SFTP_INGEST_DELETE_AFTER_PROCESS` | Delete files from the SFTP server after they are downloaded and enqueued.                      | `false`     |

**Example:**

```dotenv
# Existing SFTP upload settings (also used for ingest)
SFTP_HOST=sftp.example.com
SFTP_USERNAME=docuelevate
SFTP_PRIVATE_KEY=/run/secrets/sftp_key

# SFTP ingest configuration
SFTP_INGEST_ENABLED=true
SFTP_INGEST_FOLDER=/uploads/inbox
SFTP_INGEST_DELETE_AFTER_PROCESS=false
```

#### Supported File Types for Watch Folders

Watch folder ingestion accepts the same file types as the web upload interface: PDF, Word, Excel, PowerPoint, images (JPEG, PNG, TIFF, BMP, GIF), plain text, CSV, RTF, and more. Unsupported files (executables, archives, etc.) are silently skipped.

#### Dropbox Ingest (Watch Folder)

DocuElevate can poll a Dropbox folder for new files. It reuses the Dropbox OAuth credentials already configured for uploads.

| **Variable**                          | **Description**                                                                              | **Default** |
|---------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `DROPBOX_INGEST_ENABLED`              | Enable Dropbox folder watching (`true`/`false`).                                            | `false`     |
| `DROPBOX_INGEST_FOLDER`               | Dropbox folder path to poll (e.g. `/Inbox/Scanner`). Uses the existing Dropbox OAuth credentials. | *(empty)* |
| `DROPBOX_INGEST_DELETE_AFTER_PROCESS` | Delete files from Dropbox after they are downloaded and enqueued.                          | `false`     |

#### Google Drive Ingest (Watch Folder)

DocuElevate can poll a Google Drive folder for new files. It reuses the existing Google Drive service-account or OAuth credentials.

| **Variable**                                 | **Description**                                                                              | **Default** |
|----------------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `GOOGLE_DRIVE_INGEST_ENABLED`                | Enable Google Drive folder watching (`true`/`false`).                                       | `false`     |
| `GOOGLE_DRIVE_INGEST_FOLDER_ID`              | Google Drive **folder ID** to poll (copy from the URL of the target folder in Drive). Uses the existing Google Drive credentials. | *(empty)* |
| `GOOGLE_DRIVE_INGEST_DELETE_AFTER_PROCESS`   | Delete files from Google Drive after they are downloaded and enqueued.                      | `false`     |

#### OneDrive Ingest (Watch Folder)

DocuElevate can poll a OneDrive folder for new files. It reuses the existing OneDrive MSAL (client ID/secret/refresh token) credentials.

| **Variable**                               | **Description**                                                                              | **Default** |
|--------------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `ONEDRIVE_INGEST_ENABLED`                  | Enable OneDrive folder watching (`true`/`false`).                                           | `false`     |
| `ONEDRIVE_INGEST_FOLDER_PATH`              | OneDrive folder path to poll (e.g. `/Inbox/Scanner`). Uses the existing OneDrive credentials. | *(empty)* |
| `ONEDRIVE_INGEST_DELETE_AFTER_PROCESS`     | Delete files from OneDrive after they are downloaded and enqueued.                          | `false`     |

#### Nextcloud Ingest (Watch Folder)

DocuElevate can poll a Nextcloud folder via WebDAV for new files. It reuses the existing Nextcloud upload URL and credentials.

| **Variable**                               | **Description**                                                                              | **Default** |
|--------------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `NEXTCLOUD_INGEST_ENABLED`                 | Enable Nextcloud folder watching (`true`/`false`).                                          | `false`     |
| `NEXTCLOUD_INGEST_FOLDER`                  | Nextcloud folder path to poll (e.g. `/Scans/Inbox`). Uses the existing Nextcloud upload URL and credentials. | *(empty)* |
| `NEXTCLOUD_INGEST_DELETE_AFTER_PROCESS`    | Delete files from Nextcloud after they are downloaded and enqueued.                         | `false`     |

#### Amazon S3 Ingest (Watch Folder)

DocuElevate can poll an S3 bucket prefix for new objects. It reuses the existing S3/AWS credentials and bucket name.

| **Variable**                          | **Description**                                                                              | **Default** |
|---------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `S3_INGEST_ENABLED`                   | Enable S3 prefix watching (`true`/`false`).                                                 | `false`     |
| `S3_INGEST_PREFIX`                    | S3 key prefix to poll (e.g. `inbox/scanner/`). Uses the existing S3 bucket and AWS credentials. | *(empty)* |
| `S3_INGEST_DELETE_AFTER_PROCESS`      | Delete objects from S3 after they are downloaded and enqueued.                              | `false`     |

#### WebDAV Ingest (Watch Folder)

DocuElevate can poll a WebDAV folder for new files. It reuses the existing WebDAV URL and credentials.

| **Variable**                          | **Description**                                                                              | **Default** |
|---------------------------------------|----------------------------------------------------------------------------------------------|-------------|
| `WEBDAV_INGEST_ENABLED`               | Enable WebDAV folder watching (`true`/`false`).                                             | `false`     |
| `WEBDAV_INGEST_FOLDER`                | WebDAV folder path to poll. Uses the existing WebDAV URL and credentials.                   | *(empty)* |
| `WEBDAV_INGEST_DELETE_AFTER_PROCESS`  | Delete files from WebDAV after they are downloaded and enqueued.                            | `false`     |

#### Per-User Watch Folder Integrations

In addition to system-level watch folders, each user can configure personal watch folder sources through the **Integrations** dashboard (`/integrations`). Documents ingested from per-user watch folder integrations are automatically attributed to the owning user's `owner_id`.

Per-user watch folder integrations are stored in the `user_integrations` table with `integration_type='WATCH_FOLDER'` and `direction='SOURCE'`. The `config` JSON field stores:
- `source_type` — the type of source to scan (`local`, `s3`, `dropbox`, `google_drive`, `onedrive`, `nextcloud`, `webdav`; default: `local`)
- `folder_path` — path to the directory/folder to scan (used by local, Dropbox, OneDrive, Nextcloud, WebDAV)
- `delete_after_process` — whether to remove source files after ingestion (default: `false`)

Additional type-specific config fields:
- **S3**: `bucket`, `region`, `prefix`, `endpoint_url`
- **Google Drive**: `folder_id`
- **Nextcloud / WebDAV**: `url`, `folder_path`

To test a source without starting a scan, use `POST /api/integrations/{id}/test` for a saved integration or
`POST /api/integrations/test` with `integration_type` set to `WATCH_FOLDER`, `config` and `credentials`.
The latter can take the owner's `integration_id` instead of credentials when trying a different folder on the
same provider and endpoint. Results include `success`, a localized `message` and a `code` such as
`not_authorized`, `incomplete`, `invalid_folder` or `unreachable`.

The test API also accepts `ftp` and `sftp` with `host`, optional `port`, `folder_path` and credentials containing
`username` and `password`. FTP uses explicit TLS unless `use_tls` is false. SFTP verifies known hosts and can
use an inline `private_key` and optional `private_key_passphrase`. The test never uses the worker's login credentials.
FTP and SFTP polling remains a system-level feature configured with the ingest settings above.

> **Security**: Path traversal protection is enforced on local watch folder paths. Relative paths, `..` components, and symlink escapes are rejected. Cloud source types use per-user encrypted credentials instead.

- Individual scan failures are handled gracefully and recorded on the integration's `last_error` field without interrupting the scanning of other integrations.
- The scan runs alongside the system-level watch folder polling cycle.

### Scan apps and WebDAV

Scan apps and scanners can upload to a WebDAV inbox (`/dav`), and apps made for Paperless-ngx to `/paperless`. Each user
creates upload-only passwords under `/account/scan-apps`. How-to: [Scan apps](howto/ScanApps.md).

| Variable | Description | Default |
|----------|-------------|---------|
| `SCAN_APP_INTAKE_ENABLED` | Offer both inboxes and the account page. | `true` |

### SFTP intake for scanners

A built-in, upload-only SFTP server (`python -m app.sftp_intake`, Compose profile `sftp`). Each user creates a login
under `/account/sftp`; every finished upload becomes that user's document. How-to: [Scan over SFTP](howto/SftpScannerIntake.md).

| Variable | Description | Default |
|----------|-------------|---------|
| `SFTP_INTAKE_ENABLED` | Offer the service: shows the account page and lets the workers take uploads in. Set it for the API, the workers and the SFTP process. | `false` |
| `SFTP_INTAKE_PORT` | Port the SFTP process listens on. | `2222` |
| `SFTP_INTAKE_BIND` | Address the SFTP process binds to. | `0.0.0.0` |
| `SFTP_INTAKE_PUBLIC_HOST` | Host name shown to users. | host of `PUBLIC_BASE_URL` |
| `SFTP_INTAKE_PUBLIC_PORT` | Port shown to users when it differs from the listening port. | `SFTP_INTAKE_PORT` |
| `SFTP_INTAKE_SPOOL_DIR` | Folder shared by the SFTP process and the workers for finished uploads. | `WORKDIR/sftp-intake` |
| `SFTP_INTAKE_HOST_KEY_PATH` | Private host key; created (RSA 3072) on first start. Keep it. | `WORKDIR/sftp-intake-host-key` |
| `SFTP_INTAKE_MAX_FILE_MB` | Largest single upload in MB; bigger uploads are cut off and discarded. | `500` |

### Own mail addresses

Users choose an address under `/account/mail-address`; a mail provider receives the mail and delivers it to
`POST /api/inbound/mail/{provider}`. Providers: `postmark`, `cloudflare`, `ses`, `sendgrid`,
`mailgun`, and `raw` for any other source. How-to: [Own mail address](howto/InboundMail.md).

| Variable | Description | Default |
|----------|-------------|---------|
| `INBOUND_MAIL_ADDRESS_PATTERN` | Form of all addresses, with `{name}` for the user's part, e.g. `{name}@inbox.example.com` or `0123abcd+{name}@inbound.postmarkapp.com`. | *(empty: feature off)* |
| `INBOUND_MAIL_SECRET` | Shared secret the provider sends with every mail, at least 16 characters. If it is missing or shorter, the endpoint answers 503. | *(empty)* |
| `INBOUND_MAIL_MAX_MB` | Largest request a provider may send, in MB. Also raise the body limit of your reverse proxy for `/api/inbound/mail/`. | `110` |
| `INBOUND_MAIL_SES_TOPIC_ARN` | Amazon SES: the only SNS topic whose notifications are accepted. Without it `ses` answers 503. | *(empty)* |
| `INBOUND_MAIL_SES_BUCKET` | Amazon SES: the only S3 bucket mail is read from, with `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. | *(empty)* |
| `INBOUND_MAIL_SENDGRID_PUBLIC_KEY` | SendGrid: public key of the security policy. If empty, the shared secret is checked instead. | *(empty)* |
| `INBOUND_MAIL_MAILGUN_SIGNING_KEY` | Mailgun: webhook signing key of the account. Without it `mailgun` answers 503. | *(empty)* |
| `MAIL_COPY_CLOUDFLARE_ACCOUNT_ID` | Cloudflare account that receives the mail. With the next two settings, users can set up an address for online shops with a copy to their own mailbox. | *(empty: feature off)* |
| `MAIL_COPY_CLOUDFLARE_NAMESPACE_ID` | Id of the Workers KV namespace the Email Worker reads. | *(empty)* |
| `MAIL_COPY_CLOUDFLARE_API_TOKEN` | API token with *Email Routing Addresses: Edit* and *Workers KV Storage: Edit*. Stored encrypted. | *(empty)* |

### Bank accounts over FinTS

Users connect their own bank and fetch transactions, read-only. How-to: [Connect your bank](howto/BankConnections.md).

| Variable | Description | Default |
|----------|-------------|---------|
| `GOOGLE_ADDRESS_VALIDATION_API_KEY` | Key for the [Google Address Validation API](howto/WriteLetters.md#address-check). Checks the address of a letter before it is paid for. Empty: nothing is checked. | *(empty)* |
| `ADDRESS_CHECK_MONTHLY_LIMIT` | At most this many address checks a month on the whole instance. `0` switches them off. | `4500` |
| `FINTS_PRODUCT_ID` | Product registration number of the Deutsche Kreditwirtschaft. Empty: the feature is off and hidden. Treat it as a secret and never publish it. | *(empty)* |
| `FINTS_BANK_LIST_PATH` | Path to the FinTS bank list (CSV) that registered manufacturers get by mail. Without it a short built-in list is used and other banks need their server address. | *(empty)* |
| `BANK_PIN_STORAGE_ALLOWED` | Let users choose, per bank, that their PIN is kept encrypted. Nobody's PIN is kept unless they ask for it. `false`: nobody can choose it; PINs that were kept are no longer used and are deleted at the next visit of the page or fetch. | `true` |
| `ENABLE_BANKING_ENABLED` | Let users read bank accounts through the account data service Enable Banking. Transactions then pass through that company, which appears on the data processors page. Needs `PUBLIC_BASE_URL`. How-to: [Enable Banking](howto/EnableBanking.md). | `false` |
| `ENABLE_BANKING_APPLICATION_ID` | Application id of the operator's own access. Empty: every user brings their own. | *(empty)* |
| `ENABLE_BANKING_PRIVATE_KEY` | Private key (PEM) of the operator's own access. Treat it as a secret. | *(empty)* |

### IMAP Email Ingestion

DocuElevate can automatically pull document attachments from IMAP mailboxes — no need to forward emails manually. Configure one or two system-wide mailboxes using environment variables, and/or let each user configure their own IMAP sources via the **Integrations** dashboard.

> **For HP Scanners (Scan to Email)**: If your scanner is set up to email scanned documents to a dedicated mailbox, configure that mailbox in DocuElevate using the settings below. DocuElevate will automatically retrieve the scanned PDFs from the inbox and process them. You do **not** need to configure DocuElevate as an email server — it acts as an email *client* that reads from your existing mailbox.

#### Catch-up and recovery

Each poll covers the complete selected folder through resumable, bounded UID windows rather than one unbounded `SEARCH ALL` response (which can exceed IMAP client line limits for large Gmail All Mail folders), including old and already-read messages. Gmail uses its localized All Mail folder; other servers use INBOX. Mail is fetched with `BODY.PEEK[]`, preserving its read state. A durable database ledger records the owner, mailbox, UIDVALIDITY and UID with no age-based expiry. UIDVALIDITY changes start a new UID namespace.

Catch-up is bounded to 50 unfinished messages per mailbox per poll. Each poll scans an ascending historical UID window and a separate, frozen latest-UID window, so new mail remains eligible while a large mailbox is catching up. History, fresh-tail mail and evenly distributed retries share the batch; the durable attempt count rotates the leading group when a poll can attempt only one message. The persisted cursor advances only through the durable prefix of the historical window—tail and retry work never skip unrecorded history—and mailbox ordering rotates between polls. Attachment payloads are durably staged before publication; failed or interrupted handoffs are reconciled and reuse their reserved document record. The ledger describes successful inspection and handoff, not completion of OCR or destination delivery. When deduplication is enabled, existing documents are matched by attachment hash within the same owner when that hash is available. Messages without accepted attachments are recorded as inspected without changing their flags, labels or deletion state.

IMAP socket operations time out after 30 seconds. The polling task has a 240-second soft limit, a 270-second hard limit and an atomically acquired 300-second lock. Attachment consumers use 480/540-second task limits with a 600-second recovery lease. Run these tasks with Celery's prefork pool so hard limits are enforced.

Polling uses the dedicated `imap_polling` queue; attachment processing uses `document_processor`. Workers consuming both queues must share the same durable `WORKDIR` volume, including `imap-staging`, and the same database. Apply database migrations before starting the new poller. The former `processed_mails.json` cache is no longer used to decide which messages to ingest. A legacy `imap_lock=locked` without an expiry is recovered atomically on the next poll.

#### Separate discovery and download workers

Set `IMAP_PIPELINE_ENABLED=true` after applying migration 074 to enable metadata-only discovery. The existing `imap_polling` worker scans `UID BODYSTRUCTURE` in bounded batches without downloading message bodies. It records classifications and cursor progress together in the database. Historical scanning has a fixed initial boundary; a separate new-mail cursor covers subsequent arrivals without skipping older new arrivals.

Download candidates remain in the database until successfully handed to the durable attachment intake. Redis carries bounded batches of candidate IDs, never mailbox passwords. Expired claims can be republished after a worker restart or Redis loss; duplicate deliveries must acquire the database claim before downloading. The existing attachment intake supplies the final idempotent document handoff.

Run one worker consuming `imap_download_new` and four workers consuming `imap_download_backlog`, each with concurrency 1. Keep these queues separate from `imap_polling` and `document_processor`, and mount the same persistent `WORKDIR` on all workers. Each worker reuses a bounded IMAP session (credential/identity fenced, finite TTL and idle timeout); socket or protocol failures discard the session. Downloads may build a processing backlog; discovery does not wait for OCR or AI capacity. Downloads pause when persistent storage falls below the reserved free-space threshold.

| Variable | Default | Purpose |
|---|---|---|
| `IMAP_PIPELINE_ENABLED` | `false` | Enable separate discovery and downloads after migrations and consumers are ready. |
| `IMAP_PIPELINE_METADATA_BATCH_SIZE` | `750` | Maximum metadata batch size. |
| `IMAP_PIPELINE_DOWNLOAD_BATCH_SIZE` | `25` | Maximum candidate IDs per download task. |
| `IMAP_PIPELINE_LEASE_SECONDS` | `900` | Claim recovery interval; minimum 300 seconds, exceeding the download task's hard limit. |
| `IMAP_PIPELINE_TARGET_SCAN_PER_HOUR` | `7200` | Operational scan-rate goal, not a throttle or throughput guarantee. |

Monitor historical and new-mail scan rates, candidates waiting for download, active claims, retry waits, and completed downloads separately from document processing. A scanned message can still have a pending attachment download. For a one-week catch-up, divide remaining messages by 168 to obtain the minimum hourly scan rate, then verify the observed rate after deployment. OCR completion may take longer.

#### System-Level IMAP Configuration

| **Variable**                  | **Description**                                              | **Example**       |
|-------------------------------|--------------------------------------------------------------|-------------------|
| `IMAP1_HOST`                  | Hostname for first IMAP server.                             | `mail.example.com`|
| `IMAP1_PORT`                  | Port number (usually `993`).                                | `993`             |
| `IMAP1_USERNAME`              | IMAP login (first mailbox).                                 | `user@example.com`|
| `IMAP1_PASSWORD`              | IMAP password (first mailbox).                              | `*******`         |
| `IMAP1_SSL`                   | Use SSL (`true`/`false`).                                   | `true`            |
| `IMAP1_POLL_INTERVAL_MINUTES` | Frequency in minutes to poll for new mail.                  | `5`               |
| `IMAP_READONLY_MODE`          | When `true`, fetches and processes attachments but does **not** modify the mailbox (no starring, labeling, deleting, or flag changes). Use for pre-production instances sharing a mailbox with production. Default: `false`. | `false` |
| `IMAP_ATTACHMENT_FILTER`      | System-wide fallback for which attachment types are ingested when no ingestion profile is assigned to a mailbox. `documents_only` (default) ingests PDFs and office files only — images are skipped. `all` ingests every supported file type including images. Individual IMAP accounts can override this using ingestion profiles. | `documents_only` |
| `IMAP_ATTACHMENT_EXCLUDE_PATTERNS` | Comma-separated filename patterns (globs, case-insensitive) of attachments to skip even when their file type is allowed. The default skips Sophos UTM update notes (`u2d-desc-*.txt`) and mail-server spam reports. Add e.g. `warning*.txt` to skip "attachment removed" notes. Set to an empty value to ingest every allowed attachment. To remove such files that were already imported, see [Junk cleanup](#junk-attachment-cleanup). | `u2d-desc-*.txt,SpamAssassinReport.txt,mailscanner-information.txt` |

#### IMAP Ingestion Profiles

For fine-grained control, DocuElevate supports **Ingestion Profiles** — named configurations that let you choose exactly which file-type categories to accept from each mailbox.

Each profile contains a list of enabled **categories**:

| Category | Description |
|----------|-------------|
| `pdf` | PDF documents (`.pdf`) |
| `office` | Microsoft Office files (Word, Excel, PowerPoint — `.docx`, `.xlsx`, `.pptx`, …) |
| `opendocument` | LibreOffice/OpenOffice files (`.odt`, `.ods`, `.odp`, …) |
| `text` | Plain text, CSV and RTF files (`.txt`, `.csv`, `.rtf`) |
| `web` | HTML and Markdown files (`.html`, `.htm`, `.md`, `.markdown`) |
| `images` | Image files (`.jpg`, `.png`, `.gif`, `.bmp`, `.tiff`, `.webp`, `.svg`) |

Two built-in system profiles are seeded automatically:

| Profile | Categories |
|---------|------------|
| **Documents Only** | pdf, office, opendocument, text, web (no images) |
| **All Files** | All categories, including images |

Users can create their own custom profiles via the **Email Ingestion** dashboard (`/imap-accounts`) by clicking the **Manage profiles** link or the **+** button next to the profile dropdown. Custom profiles are private to the creating user and can be freely edited or deleted.

**API endpoints for ingestion profiles:**

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/imap-profiles/` | List all visible profiles (system + user's own) |
| `POST` | `/api/imap-profiles/` | Create a new profile |
| `GET` | `/api/imap-profiles/categories` | List available file-type categories |
| `GET` | `/api/imap-profiles/{id}` | Get a single profile |
| `PUT` | `/api/imap-profiles/{id}` | Update a profile (not built-in) |
| `DELETE` | `/api/imap-profiles/{id}` | Delete a profile (not built-in) |

#### Per-User IMAP Integrations

In addition to system-level mailboxes, each user can configure personal IMAP sources through the **Integrations** dashboard (`/integrations`). Documents ingested from per-user IMAP integrations are automatically attributed to the owning user's `owner_id`.

Per-user IMAP integrations are stored in the `user_integrations` table with `integration_type='IMAP'` and `direction='SOURCE'`. The `config` JSON field stores:
- `host` — IMAP server hostname (required)
- `port` — IMAP server port (default: `993`)
- `username` — IMAP login username (required)
- `use_ssl` — whether to use SSL/TLS (default: `true`)
- `delete_after_process` — whether to delete emails from the mailbox after processing (default: `false`)
- `gmail_apply_labels` — whether to apply Gmail-specific labels and stars to processed emails (default: `true`). When enabled, processed emails are starred and tagged with an "Ingested" label. Only applies to Gmail hosts.
- `keep_mails` — whether to [keep the whole mail](howto/EmailIngestion.md#keep-whole-mails) of every document as well (default: `false`)

Credentials are encrypted at rest using Fernet encryption.

- Individual connection failures are handled gracefully and recorded on the integration's `last_error` field without interrupting the polling of other integrations.
- The polling loop runs every minute and processes all active IMAP sources (system-level and per-user) in sequence.

#### Junk attachment cleanup

`IMAP_ATTACHMENT_EXCLUDE_PATTERNS` only affects new mail. To remove junk attachments that were already imported,
run the maintenance command inside an API or worker container. It is a dry run unless you pass `--apply`:

```bash
python -m app.utils.junk_cleanup --group sophos-up2date                 # dry run: counts and examples
python -m app.utils.junk_cleanup --group sophos-up2date --apply         # back up, then remove
python -m app.utils.junk_cleanup --revert /workdir/junk-cleanup/<run>/rows.jsonl.gz
python -m app.utils.junk_cleanup --purge  /workdir/junk-cleanup/<run>/rows.jsonl.gz   # delete quarantined files
```

Groups: `sophos-up2date` (`u2d-desc-*.txt`) and `mail-system` (SpamAssassin reports, "attachment removed" warnings,
delivery status notes). `--integration-id N` limits the run to one source. `--apply` writes every affected database
row to a gzip backup first, moves the files to a quarantine folder next to it, and removes the documents from
search. Documents under legal hold, or that someone shared, commented on or annotated, are skipped. Copies already
delivered to storage destinations are not removed.

To remove the copies that were already delivered to storage destinations, run
`python -m app.utils.destination_cleanup` with the same `--group`/`--integration-id` options **before**
`junk_cleanup --apply` (it reads the delivered names from the document records). It is a dry run by default and
reports per destination how many copies it found and how a removal is undone. `--apply` removes them the
reversible way (Dropbox delete with revision restore, Google Drive/Notion trash, OneDrive recycle bin, Paperless
trash, S3 delete markers on versioned buckets, otherwise a move into a `_junk-cleanup/` folder for WebDAV,
Nextcloud, SFTP and S3) and writes a manifest; `--restore MANIFEST` undoes it. Only exact delivered names that no
other document of the owner uses are matched. E-mail destinations cannot be cleaned up and are only reported.

### Authentication

Public self-registration requires `MULTI_USER_ENABLED=true`, `ALLOW_LOCAL_SIGNUP=true`, and working SMTP delivery. Check `/api/auth/capabilities` on the deployed server before enabling the signup entry point. Registration no longer activates accounts when SMTP is absent. Configure a public HTTPS base URL so verification links return to the correct installation, and test actual message delivery, verification, reset and resend before inviting users. Policy version changes must be deployed together with the corresponding legal pages. See [signup review readiness](SignupReviewReadiness.md).

| **Variable**            | **Description**                                               |
|-------------------------|---------------------------------------------------------------|
| `AUTH_ENABLED`          | Enable or disable authentication (`true`/`false`).           |
| `SESSION_SECRET`        | Secret key used to encrypt sessions and cookies (at least 32 chars). Must be unique to your installation: DocuElevate refuses to start with the example value that earlier versions of `.env.demo` shipped. With Docker Compose, leave it empty and the bootstrap service generates one. To move away from a known value, see the [Credential Rotation Guide](CredentialRotationGuide.md). |
| `ALLOW_LOCAL_SIGNUP` | Let people create an account with e-mail address and password on `/signup`. Needs `MULTI_USER_ENABLED` and working mail. While it is off, the page says that sign-up is closed. Default: `false`. |
| `ALLOW_SOCIAL_SIGNUP` | Let the first sign-in with Google, Microsoft, Apple or Dropbox create an account. When `false`, only people who have an account or an invitation to a Tribe get in that way. It does not follow `ALLOW_LOCAL_SIGNUP`, so switch both off to close sign-up. Default: `true`. |
| `SIGNUP_INVITE_CODES` | Comma-separated invitation codes. When set, new accounts need one of them, with a password as well as with a provider. Removing a code takes effect at once. People with an invitation to a Tribe need no code. Default: empty (no code needed). |
| `SESSION_LIFETIME_DAYS` | Number of days before a server-side session expires. Default: `30`. |
| `SESSION_LIFETIME_CUSTOM_DAYS` | Override for `SESSION_LIFETIME_DAYS` when set.        |
| `QR_LOGIN_CHALLENGE_TTL_SECONDS` | How long a QR login challenge is valid (seconds). Default: `120`. |
| `MOBILE_APP_URL` | Public link to the mobile app (App Store or a public TestFlight link). When set, invitation mails to members without a login offer the app and bring them in with a one-time code. Needs `SESSION_SECRET`, QR login and working mail. Default: empty (off). |
| `UNOWNED_DOCS_VISIBLE_TO_ALL` | Include unclaimed documents in discovery within the user's Tribes. Default: `false`. |
| `ADMIN_USERNAME`        | Username for basic authentication (when not using OIDC).     |
| `ADMIN_PASSWORD`        | Password for basic authentication (when not using OIDC).     |
| `ADMIN_GROUP_NAME`      | Group name in OIDC claims that grants admin access. Default: `admin`. |
| `ADMIN_REQUIRES_SSO`    | Give admin rights only to people who signed in through the OpenID Connect provider. See [Authentication Setup](AuthenticationSetup.md#admin-rights-only-through-the-provider). Default: `false`. |
| `AUTHENTIK_CLIENT_ID`   | Client ID for Authentik OAuth2/OIDC authentication.          |
| `AUTHENTIK_CLIENT_SECRET` | Client secret for Authentik OAuth2/OIDC authentication.    |
| `AUTHENTIK_CONFIG_URL`  | Configuration URL for Authentik OpenID Connect.             |
| `OAUTH_PROVIDER_NAME`   | Display name for the OAuth provider button.                  |

### Social Login Providers

Social login lets users sign in with their existing Google, Microsoft, Apple, Dropbox, or GitHub accounts. Each provider is independently enabled and configured. For detailed setup instructions see the [Social Login Setup Guide](SocialLoginSetup.md).

| **Variable** | **Description** | **Default** |
|---|---|---|
| `SOCIAL_AUTH_GOOGLE_ENABLED` | Enable Google Sign-In. | `false` |
| `SOCIAL_AUTH_GOOGLE_CLIENT_ID` | Google OAuth2 client ID from the Google Cloud Console. | *(empty)* |
| `SOCIAL_AUTH_GOOGLE_CLIENT_SECRET` | Google OAuth2 client secret. | *(empty)* |
| `SOCIAL_AUTH_MICROSOFT_ENABLED` | Enable Microsoft Sign-In (Azure AD / Microsoft Entra ID). | `false` |
| `SOCIAL_AUTH_MICROSOFT_CLIENT_ID` | Microsoft application (client) ID from Azure App Registrations. | *(empty)* |
| `SOCIAL_AUTH_MICROSOFT_CLIENT_SECRET` | Microsoft client secret. | *(empty)* |
| `SOCIAL_AUTH_MICROSOFT_TENANT` | Azure AD tenant: `common`, `organizations`, `consumers`, or a tenant GUID. | `common` |
| `SOCIAL_AUTH_APPLE_ENABLED` | Enable Sign in with Apple. | `false` |
| `SOCIAL_AUTH_APPLE_CLIENT_ID` | Apple Services ID (e.g. `com.example.docuelevate`). | *(empty)* |
| `SOCIAL_AUTH_APPLE_TEAM_ID` | Apple Developer Team ID. | *(empty)* |
| `SOCIAL_AUTH_APPLE_KEY_ID` | Apple Sign-In private key ID. | *(empty)* |
| `SOCIAL_AUTH_APPLE_PRIVATE_KEY` | Apple Sign-In private key (PEM format). | *(empty)* |
| `SOCIAL_AUTH_DROPBOX_ENABLED` | Enable Dropbox Sign-In. | `false` |
| `SOCIAL_AUTH_DROPBOX_CLIENT_ID` | Dropbox OAuth2 App Key. | *(empty)* |
| `SOCIAL_AUTH_DROPBOX_CLIENT_SECRET` | Dropbox OAuth2 App Secret. | *(empty)* |
| `SOCIAL_AUTH_GITHUB_ENABLED` | Enable GitHub Sign-In. | `false` |
| `SOCIAL_AUTH_GITHUB_CLIENT_ID` | GitHub OAuth2 client ID from GitHub Developer Settings. | *(empty)* |
| `SOCIAL_AUTH_GITHUB_CLIENT_SECRET` | GitHub OAuth2 client secret. | *(empty)* |
| `SSO_AUTO_LOGIN` | Automatically redirect to SSO login when authentication is required. | `false` |

### SSO Providers

| **Variable** | **Description** | **Default** |
|---|---|---|
| `SOCIAL_AUTH_KEYCLOAK_ENABLED` | Enable Keycloak SSO. | `false` |
| `SOCIAL_AUTH_KEYCLOAK_CLIENT_ID` | Keycloak OAuth2 client ID. | *(empty)* |
| `SOCIAL_AUTH_KEYCLOAK_CLIENT_SECRET` | Keycloak OAuth2 client secret. | *(empty)* |
| `SOCIAL_AUTH_KEYCLOAK_SERVER_URL` | Keycloak server base URL (e.g. `https://keycloak.example.com`). | *(empty)* |
| `SOCIAL_AUTH_KEYCLOAK_REALM` | Keycloak realm name. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_ENABLED` | Enable a generic OAuth2 SSO provider. | `false` |
| `SOCIAL_AUTH_GENERIC_OAUTH2_CLIENT_ID` | Generic OAuth2 client ID. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_CLIENT_SECRET` | Generic OAuth2 client secret. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_AUTHORIZE_URL` | Generic OAuth2 authorization URL. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_TOKEN_URL` | Generic OAuth2 token endpoint URL. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_USERINFO_URL` | Generic OAuth2 userinfo endpoint URL. | *(empty)* |
| `SOCIAL_AUTH_GENERIC_OAUTH2_SCOPE` | Space-separated list of OAuth2 scopes. | `openid profile email` |
| `SOCIAL_AUTH_GENERIC_OAUTH2_NAME` | Display name for the provider button. | `OAuth2` |
| `SOCIAL_AUTH_SAML2_ENABLED` | Enable SAML2 SSO authentication. | `false` |
| `SOCIAL_AUTH_SAML2_ENTITY_ID` | SAML2 Identity Provider Entity ID. | *(empty)* |
| `SOCIAL_AUTH_SAML2_SSO_URL` | SAML2 Identity Provider SSO URL. | *(empty)* |
| `SOCIAL_AUTH_SAML2_CERTIFICATE` | SAML2 Identity Provider X.509 certificate (PEM format). | *(empty)* |
| `SOCIAL_AUTH_SAML2_NAME` | Display name for the SAML2 provider. | `SAML2` |

### Multi-User Mode

When multi-user mode is enabled, each authenticated user gets their own isolated document space.
Uploads, search results, and file management are scoped to the individual user and Tribe. Operator
settings such as the database and shared AI/OCR infrastructure remain global; user integrations and
their credentials are stored in the database and scoped to their owner rather than shared globally.

Instance administrators follow the same document access rules as other users.

Requires `AUTH_ENABLED=true`.

| **Variable**                | **Description**                                                                 | **Default** |
|-----------------------------|---------------------------------------------------------------------------------|-------------|
| `MULTI_USER_ENABLED`        | Enable multi-user mode with individual document spaces per user.               | `false`*    |
| `DEFAULT_DAILY_UPLOAD_LIMIT`| Maximum document uploads allowed per user per day. `0` = unlimited.            | `0`         |
| `UNOWNED_DOCS_VISIBLE_TO_ALL` | Include unclaimed documents in discovery within the user's Tribes. | `false` |
| `DEFAULT_OWNER_ID`          | Automatically assign this owner to newly ingested documents without a session (e.g. IMAP, API). Leave empty to keep unowned. | *(empty)* |

\* These are compatibility fallbacks for embedding DocuElevate without
authentication. The bundled Docker Compose and `.env.demo` explicitly use the
recommended secure defaults: `AUTH_ENABLED=true`, `MULTI_USER_ENABLED=true`, and
`UNOWNED_DOCS_VISIBLE_TO_ALL=false`.

#### Check document access before adding users

With `MULTI_USER_ENABLED=false`, anyone who signs in can see all documents.
Check the effective setting before allowing another person to sign in. A saved
database setting takes precedence over the environment. Review document owners,
including missing or unexpected owner IDs, before enabling multi-user mode.

At startup and whenever an administrator opens **System Status** (`/admin/status`),
DocuElevate warns if multi-user mode is off and it finds multiple identities in
retained sessions or successful login events, or a Tribe with multiple members.
These checks use available records only. A missing warning cannot establish
that access is isolated. The check never changes settings or document owners.

#### Unclaimed Documents

Documents ingested via **system-level** sources (environment variable IMAP mailboxes, system watch folders)
without a user session have `owner_id = NULL` unless `DEFAULT_OWNER_ID` is set. These are called **unclaimed** documents.

Documents ingested via **per-user integrations** (IMAP or Watch Folder integrations configured through
the Integrations dashboard) are automatically attributed to the owning user's `owner_id` and are never unclaimed.

In multi-user mode, members can view non-private documents in their own Tribe even when
the owner is missing. A named share can grant access to a non-private document in another
Tribe of the same tenant. These rules apply to both document lists and direct file access
with either value of `UNOWNED_DOCS_VISIBLE_TO_ALL`.

Unassigned intake goes to a separate quarantine Tribe. If it has no members and no explicit
shares, enabling the setting gives nobody access. Verify the intended owner and Tribe before
planning any recovery.

#### Claiming Documents

Users can claim unowned documents they can already see. Claiming moves a document to the
claimant's personal Tribe.

- **`POST /api/files/{file_id}/claim`** — Claim a single unclaimed document.
- **`POST /api/files/bulk-claim`** — Claim multiple unclaimed documents at once.

Only documents with `owner_id = NULL` can be claimed. Already-owned documents cannot be claimed
by another user.

#### Admin Owner Assignment

Tribe admins can assign non-private, unclaimed documents to members of the same Tribe.
Use **`POST /api/files/assign-owner?owner_id=<user_id>&file_ids=1&file_ids=2`** to select
specific files. Omitting `file_ids` assigns every eligible document across the Tribes where
the caller is an admin and the recipient is a member.

The `DEFAULT_OWNER_ID` setting can also be configured via the Settings page, which provides an
autocomplete field that searches existing users by substring.

### Subscriptions & Upload Quotas

DocuElevate supports configurable subscription plans with per-user upload quotas enforced at upload time.
Plans are managed via the **Plan Designer** at `/admin/plans`. The following global setting controls the
default overage buffer applied across all plans.

| **Variable**                     | **Description**                                                                                                                                                                                                     | **Default** |
|----------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-------------|
| `TRIBE_BILLING_ENABLED` | Packages per Tribe: plan, seats and document limit belong to the Tribe instead of the single account, and new accounts start with a trial. Tribes without a package are not affected. Needs `MULTI_USER_ENABLED`. See [Subscription Tiers](SubscriptionTiers.md#packages-per-tribe). | `false` |
| `REFERRAL_PROGRAM_ENABLED` | People get a link to recommend DocuElevate (**Account → Recommend DocuElevate**). When somebody who signed up through it pays for a plan, the Tribe of the person who recommended gets one month free. The new person gets a 45-day trial and, when paying by the year, 12 months for the price of 11. Needs `TRIBE_BILLING_ENABLED`. See [Recommend DocuElevate](howto/RecommendDocuElevate.md). | `false` |
| `FAIR_USE_MONTHS` | Months (3 to 6) over which the documents of a Tribe are averaged for the fair-use check, so a single busy month never counts as overuse. | `3` |
| `USAGE_AI_PRICES` | EUR per million tokens per model for the cost estimate on `/admin/usage`, as a JSON object, e.g. `{"gpt-6-luna": {"input": 0.1, "output": 0.4}}`. Use the model names as they are configured in DocuElevate (with a gateway: its alias), also for the embedding model with `"output": 0`. A model without an entry counts as unknown, not as free. | *(empty)* |
| `USAGE_OCR_PRICES` | EUR per 1,000 pages per cloud OCR provider (`azure`, `mistral`, `google_docai`, `aws_textract`), e.g. `{"azure": 1.4}`. A provider without an entry counts as unknown. Local engines cost nothing. | *(empty)* |
| `USAGE_VAT_PERCENT` | VAT in percent that the plan prices contain. `/admin/usage` subtracts it before it compares revenue and cost. `0` when the prices contain none. | `19` |
| `SUBSCRIPTION_OVERAGE_PERCENT`   | Soft-limit overage buffer in percent (0–200). The announced monthly quota is multiplied by `(1 + percent/100)` for actual enforcement. E.g. `20` means a 150-doc/month plan enforces at 180 docs (150 × 1.20). Set `0` to enforce exactly at the announced limit. Per-plan `overage_percent` configured in the Plan Designer overrides this global default. | `20` |

### Security Headers

DocuElevate supports HTTP security headers to improve browser-side security. **These headers are disabled by default** since most deployments use a reverse proxy (Traefik, Nginx, etc.) that already adds them. Enable only if deploying directly without a reverse proxy. See [Deployment Guide - Security Headers](DeploymentGuide.md#security-headers) for detailed configuration examples.

### Application Logging

DocuElevate uses Python's standard `logging` module. Two environment variables control log verbosity:

| **Variable** | **Description** | **Default** |
|-------------|----------------|-------------|
| `LOG_LEVEL` | Root logger level. Accepts standard Python level names: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. | `INFO` |
| `DEBUG` | Enable debug mode. When `true` **and** `LOG_LEVEL` is **not** explicitly set, the effective log level is automatically lowered to `DEBUG`. | `false` |

**Precedence rules (standard behaviour):**

1. If `LOG_LEVEL` is explicitly set, it always wins — regardless of `DEBUG`.
2. If only `DEBUG=true` is set (no `LOG_LEVEL`), the effective level becomes `DEBUG`.

Provider libraries that may log document content or credential-bearing request
payloads remain pinned to `WARNING` even when application logging is set to
`DEBUG`. This currently includes the OpenAI SDK and Apprise notification
providers.
3. If neither is set, the default level is `INFO`.

```bash
# Typical production (default)
# LOG_LEVEL=INFO

# Quick debug mode — sets level to DEBUG automatically
DEBUG=true

# Explicit level override (DEBUG flag is ignored for level selection)
LOG_LEVEL=WARNING
```

> **Tip:** At `DEBUG` level, noisy third-party libraries (httpx, authlib, urllib3, etc.) are automatically pinned to `WARNING` so that application debug output remains readable.

#### Structured JSON Logging

Set `LOG_FORMAT=json` to emit structured JSON lines on stdout — one JSON object per log message. This is the standard format for log collectors and SIEM tools:

| **Variable** | **Description** | **Default** |
|-------------|----------------|-------------|
| `LOG_FORMAT` | Log output format: `text` (human-readable) or `json` (structured JSON lines). | `text` |

Each JSON log line contains: `timestamp` (ISO 8601), `level`, `logger`, `message`, `module`, `funcName`, `lineno`, and `exc_info` (when an exception is logged).

```bash
# Enable JSON logging for SIEM / log aggregation
LOG_FORMAT=json
```

**Example JSON output:**
```json
{"timestamp": "2025-03-16T09:18:05.192000+00:00", "level": "INFO", "logger": "app.auth", "message": "[SECURITY] OAUTH_LOGIN_SUCCESS user=alice@example.com admin=False", "module": "auth", "funcName": "oauth_callback", "lineno": 654}
```

**Compatible with:**
- **Grafana Loki** — Promtail scrapes JSON from Docker stdout
- **Splunk** — Universal Forwarder or HEC with JSON sourcetype
- **ELK / OpenSearch** — Filebeat with JSON codec
- **Datadog** — Agent auto-parses JSON logs
- **Fluentd / Vector** — JSON input plugin
- **Docker log drivers** — `--log-driver=json-file` (default) preserves structure

#### Syslog Forwarding (Application Logs)

For traditional (non-container) deployments, application logs can be forwarded directly to a syslog receiver. This is **separate** from audit-log SIEM forwarding (see below) — it sends _every_ Python log message, not just audit events.

| **Variable** | **Description** | **Default** |
|-------------|----------------|-------------|
| `LOG_SYSLOG_ENABLED` | Forward application logs to a syslog receiver in addition to stdout. | `false` |
| `LOG_SYSLOG_HOST` | Hostname or IP of the syslog receiver. | `localhost` |
| `LOG_SYSLOG_PORT` | Port of the syslog receiver. | `514` |
| `LOG_SYSLOG_PROTOCOL` | Protocol: `udp` or `tcp`. | `udp` |

```bash
# Forward all application logs to syslog
LOG_SYSLOG_ENABLED=true
LOG_SYSLOG_HOST=syslog.internal.example.com
LOG_SYSLOG_PORT=514
LOG_SYSLOG_PROTOCOL=udp

# Combine with JSON format for structured syslog messages
LOG_FORMAT=json
LOG_SYSLOG_ENABLED=true
```

> **Note:** When `LOG_FORMAT=json`, syslog messages are also sent as JSON. When `LOG_FORMAT=text`, syslog messages use the standard `name - level - message` format.

### Audit Logging

DocuElevate provides comprehensive audit logging that records significant actions to an append-only database table: sign-ins and sign-outs, API tokens (created, revoked, reactivated, deleted), documents moved to the trash, restored or deleted for good, workflow changes, and actions of the operator and of Tribe admins. Every entry captures the timestamp, user, action, resource, client IP, and optional JSON details. Entries name documents by their id, never by title or content.

Settings changes have their own history under **Admin > Settings > Audit log**. What happened to a single document during processing and delivery is in its processing log.

The operator can filter the entries under **Admin > Audit logs** and download the matching ones as CSV or JSON (`GET /api/audit-logs/export`, at most 100,000 entries per file).

| **Variable**                   | **Description**                                                                                   | **Default** |
|--------------------------------|---------------------------------------------------------------------------------------------------|-------------|
| `AUDIT_LOGGING_ENABLED`       | Enable the HTTP request audit-logging middleware.                                                  | `true`      |
| `AUDIT_LOG_INCLUDE_CLIENT_IP` | Include the client IP address in audit log entries. Disable for GDPR-sensitive deployments.       | `true`      |

#### SIEM Integration

Audit events can be forwarded in real time to external SIEM systems for centralised monitoring, alerting, and long-term retention. Two transports are supported:

* **Syslog** – RFC 5424 structured-data messages over UDP or TCP. Works with rsyslog, syslog-ng, Graylog, Datadog, etc.
* **HTTP** – JSON POST payloads compatible with Splunk HEC, Logstash HTTP input, Grafana Loki push API, and any generic webhook.

| **Variable**                        | **Description**                                                                                   | **Default**   |
|-------------------------------------|---------------------------------------------------------------------------------------------------|---------------|
| `AUDIT_SIEM_ENABLED`               | Enable forwarding of audit events to an external SIEM system.                                     | `false`       |
| `AUDIT_SIEM_TRANSPORT`             | Transport: `syslog` or `http`.                                                                    | `syslog`      |
| `AUDIT_SIEM_SYSLOG_HOST`           | Hostname or IP of the syslog receiver.                                                            | `localhost`   |
| `AUDIT_SIEM_SYSLOG_PORT`           | Port of the syslog receiver.                                                                      | `514`         |
| `AUDIT_SIEM_SYSLOG_PROTOCOL`       | Protocol for syslog: `udp` or `tcp`.                                                              | `udp`         |
| `AUDIT_SIEM_HTTP_URL`              | HTTP endpoint URL for SIEM delivery (e.g. Splunk HEC, Logstash, Loki).                           | *(empty)*     |
| `AUDIT_SIEM_HTTP_TOKEN`            | Bearer / HEC token for the SIEM HTTP endpoint.                                                    | *(empty)*     |
| `AUDIT_SIEM_HTTP_CUSTOM_HEADERS`   | Comma-separated `Key:Value` extra headers for SIEM HTTP requests.                                 | *(empty)*     |

**Example – Syslog to rsyslog:**

```bash
AUDIT_SIEM_ENABLED=true
AUDIT_SIEM_TRANSPORT=syslog
AUDIT_SIEM_SYSLOG_HOST=syslog.internal.example.com
AUDIT_SIEM_SYSLOG_PORT=514
AUDIT_SIEM_SYSLOG_PROTOCOL=udp
```

**Example – Splunk HEC:**

```bash
AUDIT_SIEM_ENABLED=true
AUDIT_SIEM_TRANSPORT=http
AUDIT_SIEM_HTTP_URL=https://splunk.example.com:8088/services/collector/event
AUDIT_SIEM_HTTP_TOKEN=your-hec-token
```

**Example – Logstash HTTP input:**

```bash
AUDIT_SIEM_ENABLED=true
AUDIT_SIEM_TRANSPORT=http
AUDIT_SIEM_HTTP_URL=https://logstash.example.com:8080
AUDIT_SIEM_HTTP_TOKEN=
```

### Rate Limiting

DocuElevate implements rate limiting to protect against DoS attacks and API abuse. **Rate limiting is enabled by default** and uses Redis for distributed rate limiting across multiple workers.

#### Master Control

| **Variable**              | **Description**                                                                    | **Default** |
|---------------------------|------------------------------------------------------------------------------------|-------------|
| `RATE_LIMITING_ENABLED`   | Enable/disable rate limiting middleware. Recommended for production.               | `true`      |

#### Rate Limit Configuration

Rate limits are specified in the format `count/period`, where:
- `count` is the maximum number of requests allowed
- `period` is one of: `second`, `minute`, `hour`, `day`

| **Variable**           | **Description**                                                      | **Default**      | **Applies To**                          |
|------------------------|----------------------------------------------------------------------|------------------|-----------------------------------------|
| `RATE_LIMIT_DEFAULT`   | Reserved. Not enforced at the moment                                 | `100/minute`     | —                                       |
| `RATE_LIMIT_UPLOAD`    | Reserved. Not enforced at the moment                                 | `600/minute`     | —                                       |
| `RATE_LIMIT_AUTH`      | Attempts per client IP and endpoint (brute force protection)         | `10/minute`      | Local login (`POST /auth`), `/api/auth/signup`, `/api/auth/request-password-reset`, `/api/auth/reset-password`, `/api/auth/forgot-username`, `/api/auth/resend-verification`, `/api/qr-auth/claim` |

Uploads are limited per user by `UPLOAD_RATE_LIMIT_PER_USER` and `UPLOAD_RATE_LIMIT_WINDOW` (see [Per-User Upload Rate Limiting](#per-user-upload-rate-limiting)).

**Note**: Processing endpoints (OCR, metadata extraction) use built-in queue throttling via Celery to control processing rates and prevent upstream API overloads. No additional API-level rate limit is configured for processing endpoints.

#### How Rate Limiting Works

1. **Per-IP and per-endpoint**: each authentication endpoint has its own budget per client IP. The client IP is taken from the request after the proxy-headers middleware, so make sure your reverse proxy sets `X-Forwarded-For` itself and does not pass through a value sent by the client.
2. **429 Response**: API endpoints answer `429 Too Many Requests` with a `Retry-After` header. The login form redirects back to `/login` with an error message.
3. **Redis Backend**: counters live in Redis (`REDIS_URL`), so the limit holds across replicas. Without `REDIS_URL` they are kept in memory per process.
4. **Fail open**: if Redis cannot be reached, requests are allowed and a warning is logged, so a Redis outage never locks users out.

#### Configuration Example

```bash
# Enable rate limiting (recommended for production)
RATE_LIMITING_ENABLED=true

# Configure Redis for distributed rate limiting
REDIS_URL=redis://redis:6379/0

# Customize rate limits
RATE_LIMIT_AUTH=10/minute         # 10 auth attempts per minute per IP and endpoint
```

#### Recommended Limits

`10/minute` suits most deployments. Lower it (for example `5/minute`) for internet-facing instances with many accounts. Raise it only if many users share one public IP address, for example behind a company NAT.

#### Disabling Rate Limiting (Development Only)

For development or testing, you can disable rate limiting:

```bash
RATE_LIMITING_ENABLED=false
```

**Warning**: Do not disable rate limiting in production environments.

#### Monitoring Rate Limits

Refused attempts are logged as warnings:

```
[SECURITY] Auth rate limit exceeded: path=/auth ip=203.0.113.7 retry_after=42s
```

For more information on handling rate-limited responses in API clients, see [API Documentation - Rate Limiting](API.md#rate-limiting).

---

## Outbound Connections to User-Supplied Hosts (SSRF Protection)

Users can point integrations at their own servers. To stop them from reaching internal services (cloud metadata endpoints, Redis, the Kubernetes API, other pods), DocuElevate rejects hosts that are private, loopback, link-local, reserved or that do not resolve. The check runs when an integration is saved (the API answers `422`) and again right before a worker connects, so a host that later resolves to an internal address is caught too.

Checked hosts:

| Integration | Config field |
|---|---|
| WebDAV, Nextcloud | `url` |
| S3 (custom endpoint) | `endpoint_url` |
| FTP, SFTP, Email (SMTP), Paperless | `host` |
| Watch folder with source `webdav`, `nextcloud`, `s3`, `ftp` or `sftp` | `url` / `endpoint_url` / `host` |
| IMAP (integration and IMAP account) | `host` |

| **Variable** | **Description** | **Default** |
|---|---|---|
| `INTEGRATION_ALLOWED_PRIVATE_HOSTS` | Comma-separated hostnames, IP addresses or CIDR ranges that user integrations may reach although they are private, e.g. `paperless.home.lan,10.0.0.0/8`. A hostname matched by CIDR must resolve only to addresses inside the listed ranges. Does not apply to IMAP, which always rejects private hosts. | *(empty)* |

Self-hosted setups that deliver to services in the same network (for example a Paperless instance in the LAN or cluster) need to list those hosts here. Destinations configured by the administrator through environment variables (such as `PAPERLESS_HOST`) are not affected.

---

## Security Headers Configuration

DocuElevate supports HTTP security headers to improve browser-side security. **These headers are disabled by default** since most deployments use a reverse proxy (Traefik, Nginx, etc.) that already adds them. Enable only if deploying directly without a reverse proxy. See [Deployment Guide - Security Headers](DeploymentGuide.md#security-headers) for detailed configuration examples.

#### Master Control

| **Variable**                | **Description**                                                         | **Default** |
|-----------------------------|-------------------------------------------------------------------------|-------------|
| `SECURITY_HEADERS_ENABLED`  | Enable/disable security headers middleware. Set to `true` if deploying without reverse proxy. | `false` |

#### Strict-Transport-Security (HSTS)

Forces browsers to use HTTPS for all future requests to this domain. **Only effective over HTTPS.**

| **Variable**                   | **Description**                                              | **Default**                              |
|--------------------------------|--------------------------------------------------------------|------------------------------------------|
| `SECURITY_HEADER_HSTS_ENABLED` | Enable HSTS header.                                          | `true`                                   |
| `SECURITY_HEADER_HSTS_VALUE`   | HSTS header value (max-age in seconds, subdomain support).  | `max-age=31536000; includeSubDomains`   |

**Common Values:**
- `max-age=31536000; includeSubDomains` (1 year, recommended for production)
- `max-age=300` (5 minutes, for testing)
- `max-age=63072000; includeSubDomains; preload` (2 years with HSTS preload)

#### Content-Security-Policy (CSP)

Controls which resources browsers are allowed to load. Helps prevent XSS attacks and code injection.

| **Variable**                  | **Description**                                              | **Default**                              |
|-------------------------------|--------------------------------------------------------------|------------------------------------------|
| `SECURITY_HEADER_CSP_ENABLED` | Enable CSP header.                                           | `true`                                   |
| `SECURITY_HEADER_CSP_VALUE`   | CSP policy directives.                                       | See below                                |

**Default Policy:**
```
default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:;
```

**Common Customizations:**
```bash
# Stricter CSP (remove 'unsafe-inline', use nonces)
SECURITY_HEADER_CSP_VALUE="default-src 'self'; script-src 'self'; style-src 'self';"

# Allow specific external domains
SECURITY_HEADER_CSP_VALUE="default-src 'self'; script-src 'self' https://cdn.example.com; style-src 'self' 'unsafe-inline';"
```

**Note:** The default policy includes `'unsafe-inline'` for compatibility with inline JavaScript. Tailwind CSS v3 is compiled at build time into a static file served from `'self'`, so no external style CDN is needed.

#### X-Frame-Options

Prevents the page from being loaded in frames/iframes. Protects against clickjacking attacks.

| **Variable**                             | **Description**                          | **Default** |
|------------------------------------------|------------------------------------------|-------------|
| `SECURITY_HEADER_X_FRAME_OPTIONS_ENABLED` | Enable X-Frame-Options header.          | `true`      |
| `SECURITY_HEADER_X_FRAME_OPTIONS_VALUE`   | X-Frame-Options header value.           | `DENY`      |

**Valid Values:**
- `DENY` - Page cannot be displayed in a frame (most secure)
- `SAMEORIGIN` - Page can only be displayed in a frame on the same origin
- ~~`ALLOW-FROM uri`~~ - **Deprecated**: Page can only be displayed in a frame on the specified origin. This directive is deprecated in modern browsers; use CSP `frame-ancestors` directive instead.

#### X-Content-Type-Options

Prevents browsers from MIME-sniffing responses away from the declared content-type. Helps prevent XSS attacks.

| **Variable**                                    | **Description**                          | **Default** |
|-------------------------------------------------|------------------------------------------|-------------|
| `SECURITY_HEADER_X_CONTENT_TYPE_OPTIONS_ENABLED` | Enable X-Content-Type-Options header.   | `true`      |

**Note:** This header is always set to `nosniff` when enabled (no configuration needed).

#### Configuration Examples

**Reverse Proxy Deployment (Default - Traefik, Nginx):**
```bash
# Headers disabled by default - reverse proxy handles them
# SECURITY_HEADERS_ENABLED=false  # Can be omitted
```

**Direct Deployment (No Reverse Proxy):**
```bash
# Enable all security headers
SECURITY_HEADERS_ENABLED=true
SECURITY_HEADER_HSTS_ENABLED=true
SECURITY_HEADER_CSP_ENABLED=true
SECURITY_HEADER_X_FRAME_OPTIONS_ENABLED=true
SECURITY_HEADER_X_CONTENT_TYPE_OPTIONS_ENABLED=true
```

**Custom Configuration:**
```bash
# Enable headers but customize values
SECURITY_HEADERS_ENABLED=true
SECURITY_HEADER_HSTS_VALUE="max-age=300"  # 5 minutes for testing
SECURITY_HEADER_X_FRAME_OPTIONS_VALUE="SAMEORIGIN"  # Allow same-origin framing
SECURITY_HEADER_CSP_VALUE="default-src 'self'; script-src 'self' https://trusted-cdn.com;"
```

**See Also:**
- [Deployment Guide - Security Headers](DeploymentGuide.md#security-headers) for Traefik/Nginx examples
- [SECURITY_AUDIT.md](https://github.com/christianlouis/DocuElevate/blob/main/SECURITY_AUDIT.md#infrastructure-security) for security rationale

### AI Provider & Model Selection

DocuElevate supports multiple AI providers for metadata extraction and OCR text refinement. Select the provider via `AI_PROVIDER` and configure the matching credentials below.

| **Variable**      | **Description**                                                       | **Default**        |
|-------------------|-----------------------------------------------------------------------|--------------------|
| `AI_PROVIDER`     | Active AI provider. See supported values below.                       | `openai`           |
| `AI_MODEL`        | Model name for the selected provider. Falls back to `OPENAI_MODEL` when not set. | *(unset)* |
| `OPENAI_MODEL`    | Default model name (used when `AI_MODEL` is not set).                 | `gpt-5-mini`      |
| `AI_QUALITY_LEVELS` | Server-only JSON list of metadata extraction levels in ascending order. | One `standard` level using `AI_MODEL` or `OPENAI_MODEL` |
| `AI_QUALITY_DEFAULT_LEVEL` | Key used on new documents, scheduled work and retries. | `standard` when available, otherwise the first configured level |
| `METADATA_LEARN_FROM_CORRECTIONS` | Give the AI up to 6 recent corrections by the same user for a sender named in the new document as examples. Corrections are stored and [counted for the user](ExtractionEvaluation.md#how-often-was-it-right-on-your-own-documents) either way. Only the user's own corrections, never document text. See [Learning from your corrections](UserGuide.md#learning-from-your-corrections). | `false` |
| `MATTERS_BACKFILL_ENABLED` | Allow `docuelevate matters-link --apply` to link older letters that share an invoice, claim or case number into matters. Uses no AI. The trial run without `--apply` always works. See [Matters](howto/Matters.md). | `false` |
| `PAID_INVOICES_BACKFILL_ENABLED` | Allow `docuelevate payments-close --apply` to close the payment reminders of invoices whose payment was linked before links did that themselves. Uses no AI. The trial run without `--apply` always works. See [Payments and receipts](howto/PaymentsAndReceipts.md#payments-that-were-linked-earlier). | `false` |
| `MATTERS_AI_ENABLED` | Let the AI say whether two letters belong together when DocuElevate has to ask: yes, no or unsure, with its reason. Up to three small calls per question at the default quality level, looked for every 10 minutes; replies that differ count as unsure. The person still decides. See [Matters](howto/Matters.md#what-the-ai-thinks). | `false` |
| `CONTRACT_REVIEW_AI_ENABLED` | Let the AI find the running contracts of a person: after a click on **Look for contracts** in all their letters, then every night for the senders of new ones. It sees title, sender, kind, date, number, amounts and description, never the text of a letter; letters of protection level E and letters where AI is off are left out. One call per about 60 letters at the default quality level; equal monthly letters count once. `docuelevate contracts-review` counts letters and calls first and takes `--sender` for a sample. See [Contracts](UserGuide.md#contracts). | `false` |
| `TAX_REVIEW_AI_ENABLED` | After every ten answers about tax entries, let the AI look at the open suggestions of that year again, with the person's own answers as examples. It sees title, sender, kind, date, amount and description, never the text of a letter; letters of protection level E and letters where AI is off are left out. One call per 25 open letters at the default quality level, at most 200 letters per run. The person still decides. See [Get the tax year together](howto/NewInterface.md#get-the-tax-year-together). | `false` |
| `ASSIGNMENT_RULES_AI_ENABLED` | Let the AI turn a sentence such as "whatever goes to Gartenweg 5 is about Grandma" into a rule, after a click. One small call per click at the default quality level, only where AI is allowed for the account. The person checks the rule before it is stored, and letters are compared with rules without AI. Without it, rules are put together by hand. See [Say Whom Letters Are About](howto/AssignmentRules.md). | `false` |
| `DEADLINE_RULES_ENABLED` | Count the deadline to object to a German tax assessment by the rules of the law and show every step on the page of the letter, instead of taking a date the AI worked out. Any other deadline that starts with the delivery of a letter then appears without a date. Dates printed in a letter stay. Applies to letters read from then on. See [Deadlines That Are Counted](howto/WriteLetters.md#deadlines-that-are-counted). | `false` |
| `REPLY_AI_ENABLED` | Let the AI write the text of a free reply from the letter and the person's notes, or of a letter about anything from the notes alone, or read which documents a letter asks for, after a click. One call per click at the default quality level, never for documents of protection level E or where AI is off. Cancellations and objections use fixed templates without AI. See [Write a Letter](howto/WriteLetters.md#let-the-ai-write-a-reply). | `false` |
| `LETTER_DETAILS_AI_ENABLED` | Let the AI read the terms of a contract, or the items of a utility statement, out of a letter after a click. At most three calls per click at the default quality level, never for documents of protection level E or where AI is off. Only values that stand in the letter word for word are shown, and nothing is taken over without a second click. See [Living on your own](howto/LivingOnYourOwn.md). | `false` |
| `PROJECT_SUGGESTIONS_ENABLED` | Look for addresses in each person's documents once a week (Sunday night) and suggest them as projects. Uses no AI; a project only exists after the person confirms it. See [Projects](howto/Projects.md). | `true` |
| `PROJECT_AI_ENABLED` | Ask the AI which project a new document belongs to when similar documents give a hint but no clear answer. One small call per such document, never for older ones; the answer is only a suggestion. | `false` |
| `METADATA_PREFER_EXISTING_NAMES` | Offer existing correspondents, document types and tags to the AI and restore matching spellings. Uses the owner's recent documents in the same Tribe and applicable Paperless destinations. Adds input tokens. See [Prefer existing names](UserGuide.md#prefer-existing-names). | `false` |

**Supported `AI_PROVIDER` values**: `openai`, `azure`, `anthropic`, `gemini`, `ollama`, `openrouter`, `portkey`, `litellm`

---

#### Metadata extraction quality

Apply migration `089_ai_quality_level` before updating the API and workers. With the default settings no additional model is needed. To offer all three levels, provision the gateway aliases first and configure all API and worker processes consistently.

```dotenv
AI_QUALITY_LEVELS='[{"key":"standard","model":"docuelevate-level-standard"},{"key":"gruendlich","model":"docuelevate-level-gruendlich"},{"key":"maximal","model":"docuelevate-level-maximal"}]'
AI_QUALITY_DEFAULT_LEVEL=standard
```

Restart the API and workers after changing these settings. Use consecutive keys in the order shown. An empty, malformed, out-of-order or gapped list falls back to one Standard level. An unavailable default key selects the first configured key. Keep provider routing, reasoning settings and fallback rules in the gateway. Before enabling the two higher routes for other accounts, list Google and Anthropic on `/data-processors` for the proposed fallbacks (#1419).

An editor can repeat the last level or move up one step per explicit request. A low confidence score creates a review item. It never requests more expensive processing. The AI rules for the document source, owner and Tribe still apply. Own keys use the account or Tribe configuration and hide the level selector. Text repair and OCR do not select a stronger route.

#### OpenAI (default)

| **Variable**          | **Description**                                  | **Default**                      |
|-----------------------|--------------------------------------------------|----------------------------------|
| `OPENAI_API_KEY`      | OpenAI API key.                                  | *(required)*                     |
| `OPENAI_NO_TRAINING_API_KEY` | Second key without data sharing for training, see [AI processing per account](#ai-processing-per-account). | *(empty)* |
| `OPENAI_BASE_URL`     | API base URL. Change for compatible proxies.     | `https://api.openai.com/v1`      |

```bash
AI_PROVIDER=openai
OPENAI_API_KEY=sk-...
OPENAI_MODEL=gpt-5-mini
```

#### Azure OpenAI

| **Variable**                  | **Description**                              | **Default**    |
|-------------------------------|----------------------------------------------|----------------|
| `OPENAI_API_KEY`              | Azure OpenAI API key.                        | *(required)*   |
| `OPENAI_BASE_URL`             | Azure resource endpoint URL.                 | *(required)*   |
| `AZURE_OPENAI_API_VERSION`    | Azure OpenAI API version string.             | `2024-02-01`   |

```bash
AI_PROVIDER=azure
OPENAI_API_KEY=<azure-key>
OPENAI_BASE_URL=https://my-resource.openai.azure.com
AI_MODEL=gpt-4o   # deployment name in Azure
```

#### Anthropic Claude

| **Variable**        | **Description**          |
|---------------------|--------------------------|
| `ANTHROPIC_API_KEY` | Anthropic API key.       |

```bash
AI_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
AI_MODEL=claude-3-5-sonnet-20241022
```

#### Google Gemini

| **Variable**      | **Description**            |
|-------------------|----------------------------|
| `GEMINI_API_KEY`  | Google AI Studio API key.  |

```bash
AI_PROVIDER=gemini
GEMINI_API_KEY=AIza...
AI_MODEL=gemini-1.5-pro
```

#### Ollama (your own models)

Run models on your own hardware with [Ollama](https://ollama.com). [Use DocuElevate with your own AI](howto/LocalAI.md) says
which model fits which machine, with measurements.

| **Variable**       | **Description**                         | **Default**               |
|--------------------|-----------------------------------------|---------------------------|
| `OLLAMA_BASE_URL`  | Ollama server URL, without `/v1`.       | `http://localhost:11434`  |

```bash
AI_PROVIDER=ollama
OLLAMA_BASE_URL=http://192.168.1.20:11434
AI_MODEL=gemma4:12b                   # gemma4:e4b for graphics cards with 8 GB
```

DocuElevate sets the context window for every request and switches "thinking" off. Without a graphics card a letter takes
minutes.

#### OpenRouter

[OpenRouter](https://openrouter.ai) provides access to 100+ models from a single endpoint using the `provider/model` name format.

| **Variable**            | **Description**                     | **Default**                       |
|-------------------------|-------------------------------------|-----------------------------------|
| `OPENROUTER_API_KEY`    | OpenRouter API key.                 | *(required)*                      |
| `OPENROUTER_BASE_URL`   | Override the gateway URL.           | `https://openrouter.ai/api/v1`    |

```bash
AI_PROVIDER=openrouter
OPENROUTER_API_KEY=sk-or-...
AI_MODEL=anthropic/claude-3.5-sonnet
```

#### Portkey AI Gateway

[Portkey](https://portkey.ai) is an AI gateway that adds observability, caching, fallbacks, and load balancing across 200+ models behind a single OpenAI-compatible endpoint.

| **Variable**          | **Description**                                                                                          | **Default**                      |
|-----------------------|----------------------------------------------------------------------------------------------------------|----------------------------------|
| `PORTKEY_API_KEY`     | Portkey account API key.                                                                                 | *(required)*                     |
| `PORTKEY_VIRTUAL_KEY` | Optional Virtual Key (stores provider credentials in Portkey vault, keeping them out of your env file). | *(unset)*                        |
| `PORTKEY_CONFIG`      | Optional saved Config ID (e.g. `pc-fallback-abc123`) for routing rules, fallbacks, and load balancing. | *(unset)*                        |
| `PORTKEY_BASE_URL`    | Override the Portkey gateway URL (for self-hosted deployments).                                         | `https://api.portkey.ai/v1`      |

```bash
AI_PROVIDER=portkey
PORTKEY_API_KEY=pk-...
PORTKEY_VIRTUAL_KEY=vk-openai-abc123   # optional – routes to your OpenAI key stored in Portkey
AI_MODEL=gpt-4o
```

Using a Config for fallback routing:
```bash
AI_PROVIDER=portkey
PORTKEY_API_KEY=pk-...
PORTKEY_CONFIG=pc-fallback-config-xyz  # applies your saved routing rules
AI_MODEL=gpt-4o
```

#### LiteLLM (aggregator proxy)

[LiteLLM](https://litellm.ai) provides a unified `provider/model` interface for 100+ LLMs including OpenAI, Anthropic, Gemini, Cohere, Ollama, and many more.

| **Variable**       | **Description**                                 | **Default**                   |
|--------------------|-------------------------------------------------|-------------------------------|
| `OPENAI_API_KEY`   | API key forwarded to LiteLLM (provider-specific). | *(depends on model)*        |
| `OPENAI_BASE_URL`  | Optional proxy/gateway URL.                     | `https://api.openai.com/v1`   |

```bash
AI_PROVIDER=litellm
AI_MODEL=anthropic/claude-3-5-sonnet-20241022
OPENAI_API_KEY=sk-ant-...   # passed as the api_key to LiteLLM
```

---

### Document Translation

After processing, DocuElevate can automatically translate a document's extracted text into a configurable *default language* (e.g. English). This reference translation is stored alongside the original text so users always have a version in a language they understand.

Other languages are translated **on the fly** via the AI provider and are not persisted.

#### Settings

| **Variable**                 | **Description**                                                                                           | **Default** |
|------------------------------|-----------------------------------------------------------------------------------------------------------|-------------|
| `DEFAULT_DOCUMENT_LANGUAGE`  | ISO 639-1 code for the default translation target (e.g. `en`, `de`, `fr`). Documents whose detected language differs are automatically translated into this language after processing. | `en`        |
| `AUTO_TRANSLATE_ENABLED`     | Automatically translate processed documents into the default language. Set to `false` to save AI calls; on-demand translation (`/api/files/{id}/translate`) keeps working. | `false`     |
| `AUTO_TRANSLATE_MAX_CHARS`   | Longest document text, in characters, that is translated automatically. Longer documents are skipped, and the reason is shown in the processing log. `0` means no limit. | `400000`    |

Each user can override this global default in their profile (`UserProfile.default_document_language`).

#### How It Works

1. During metadata extraction the AI detects the document language (stored as `detected_language` on the file record).
2. If the detected language differs from the default target language, a background Celery task (`translate_to_default_language`) translates the extracted text.
3. Long texts are translated in parts of up to 12,000 characters. If a part fails, the finished parts are kept and a retry continues there. The translation is only shown once all parts are done.
4. The translated text is persisted in `default_language_text` and the target code in `default_language_code`.
5. The file detail view shows both the original text and the default-language version.
6. Users can also request on-the-fly translations to any language via the **Translate** dropdown.

#### API Endpoints

| **Endpoint**                                  | **Method** | **Description**                                                        |
|-----------------------------------------------|------------|------------------------------------------------------------------------|
| `/api/files/{id}/translation/default`         | GET        | Returns the persisted default-language translation (404 if unavailable)|
| `/api/files/{id}/translate?lang=xx`           | GET        | On-the-fly translation to any ISO 639-1 language code                  |
| `/files/{id}/text/default-language`           | GET        | View endpoint returning the default-language text as JSON              |

#### Example

```bash
# Get the stored English translation of a German document
curl http://localhost:8000/api/files/42/translation/default

# Translate on the fly to French
curl "http://localhost:8000/api/files/42/translate?lang=fr"
```

---

### Automatic text repair

| Setting | Purpose | Default |
|---|---|---|
| `TEXT_REPAIR_ENABLED` | Check extracted text locally before metadata extraction and try forced OCR once on unusable input. | `true` |
| `TEXT_REPAIR_MAX_PAGES` | Skip forced OCR above this page count. Files over 100 MiB are also skipped. | `60` |

Texts shorter than 200 characters pass through. The detector checks common words and corrupt characters independently of the provider's confidence. The step uses OCRmyPDF, Poppler and Tesseract with German, English and French language data. Scan clean-up and repair share 15 seconds per page with a minimum of 60 and maximum of 300 seconds per document. With less than 30 seconds left, repair keeps the existing text. Failures do not interrupt metadata extraction or change the selected AI level.

The original file remains intact. A replacement keeps the first 20,000 characters of the previous text in the database with the repair result. Treat this backup as document content. If confidence after an attempt is at most 10, or both parties are unknown, the review queue records `text_unreadable`.

A normal rerun can use a previously repaired PDF when both the original and the processed copy still match the recorded file versions and owner. Forced OCR keeps its requested source. Newly readable content is checked against the owner's privacy rules before the transaction commits. The scheduled metadata backfill uses existing text without running OCR repair. A document with only scan or repair history still qualifies for missing metadata. File tag filters exclude archived text and internal repair details.

### Picture descriptions for documents without text

| Setting | Purpose | Default |
|---|---|---|
| `IMAGE_DESCRIPTION_ENABLED` | When OCR (and text repair) find no usable text, send a few small page images to the AI model and use its description as input for metadata extraction. | `false` |
| `ARCHIVE_SORT_ENABLED` | Lets users copy an imported Dropbox archive into the recommended folder tree under `/DocuElevate sortiert` ([Sort an archive as copies](howto/ArchiveSort.md)). Preview and dry run work without it; originals are never moved or deleted. | `false` |
| `IMAGE_DESCRIPTION_MAX_PAGES` | Maximum pages sent as images, spread evenly from the first to the last page (1–10). | `4` |
| `IMAGE_DESCRIPTION_MODEL` | Vision model for the description. Empty uses the model of the document's AI quality level, or the account's own key and model. The model must accept image input. | *(empty)* |

Typical cases are photos of damage for an insurance claim, drawings, or screenshots saved as PDF. Without this step the metadata AI only sees OCR noise and files such a document as "unreadable".

How it works:

1. A document qualifies when its text has fewer than 15 words of three or more letters, or when the local text check marks it unusable (the same check as text repair above).
2. The pages are rendered at 72 dpi, scaled to at most 1024 pixels on the long side and sent as JPEG with `detail: low`. The original file name goes with them. The description is written in the language of legible text in the pictures, else of the file name, else the owner's document language.
3. The model answers with the kind of content (photo, drawing, diagram, screenshot, scanned text, blank), a description of two to five sentences, and short legible text such as signs or labels.
4. Metadata extraction reads this description instead of the noise, so title, tags, category and the short description fit the pictures. The answer is stored under `image_description` in the document's metadata. The OCR text itself is not changed.

The step respects the account's and the source's AI switch, and uses the account's own key when one is set. It costs one extra AI call per qualifying document. If the model rejects images or gives no usable answer, processing continues without a description and the processing log shows the step `describe_images`. Rate limits are retried like every other AI call. The scheduled metadata backfill never sends images, so turning the setting on does not start a bulk run over old documents. To describe an existing document, turn the setting on and reprocess that document.


Existing documents are processed only by explicit operator action. Use a configured local application host and a personal `DOCUELEVATE_API_TOKEN` belonging to the requested account. Check the candidate IDs with `docuelevate repair-text --owner <id> --limit 10 --dry-run` before an approved run. For a live run, start a separate worker sharing the database and work directory, then omit `--dry-run`.

```sh
celery -A app.celery_worker worker -Q text_repair_backlog --concurrency 1 --loglevel=info
```

The command waits for each result and pauses while more than 20 tasks await document processing or the queue cannot be read. It exits after 30 minutes of continuous queue unavailability or overload. A result timeout stops further submissions. Check the worker before resuming. No periodic job enqueues this work.

### OCR Providers

DocuElevate supports multiple OCR engines that can be used individually or in combination. Configure the list of active providers with `OCR_PROVIDERS` and tune each provider with the settings below.

#### Provider Selection

| **Variable**          | **Description**                                                                                   | **Default** |
|-----------------------|---------------------------------------------------------------------------------------------------|-------------|
| `OCR_PROVIDERS`          | Comma-separated list of OCR engines to use, e.g. `tesseract`, `azure`, `azure,tesseract`.                            | `tesseract` |
| `OCR_MERGE_STRATEGY`     | Strategy for combining results from multiple providers: `ai_merge`, `longest`, or `primary`.                        | `ai_merge`  |
| `OCR_EMBED_TEXT_LAYER`   | Put the recognized text into scanned PDFs, so every stored and delivered copy can be searched and selected.           | `true`      |
| `TEXT_LAYER_BACKFILL_ENABLED` | Allow `docuelevate text-layer --apply` to add the text to scans processed without it and to replace their delivered copies. The trial run always works. | `false` |
| `OCR_PHOTO_FALLBACK`     | Read a page again with the local `rapidocr` engine when it is a phone photo or Tesseract's text is unusable. Needs `onnxruntime` (in the lite image). | `false`, lite image: `true` |
| `LOCAL_OCR_DIR`          | Where the model files of `rapidocr` are stored. Put them there yourself to run offline. | `<workdir>/models/ocr` |
| `SCAN_CLEANUP_ENABLED`   | Straighten scanned pages, correct their orientation and trim dark scanner borders before OCR.                        | `true`      |
| `SCAN_CLEANUP_MAX_PAGES` | Skip clean-up when a PDF exceeds this page count.                                                                     | `40`        |

**Supported `OCR_PROVIDERS` values**: `azure`, `tesseract`, `easyocr`, `rapidocr`, `mistral`, `google_docai`, `aws_textract`

When multiple providers are listed, all run in parallel and their results are merged according to `OCR_MERGE_STRATEGY`.
The packaged image includes Tesseract, so a fresh installation can process scans without cloud credentials.

#### Scan clean-up

The document worker cleans image-only pages on new PDF arrivals and explicit **Process again** requests.
It works on the temporary copy and preserves the stored original. A PDF with text on every page is unchanged.
Unclaimed files in a multi-user quarantine continue to OCR without clean-up until they have an editor.
Existing files are never queued for clean-up by a background job. Set `SCAN_CLEANUP_ENABLED=false` to bypass this step.

Tilted pages are straightened by turning the page inside the PDF. The scanned images are neither decoded nor compressed
again, so black-and-white scans and the layered PDFs of office scanners stay about as small as they came in.

Clean-up skips PDFs larger than 100 MiB or above the page limit. Its time budget is 15 seconds per page,
with a 60-second minimum and a 300-second maximum for the document. OCRmyPDF runs with one job.
Border detection renders one grayscale page at a time at 100 dpi and adjusts PDF page boxes without resampling
the scan. Clean-up skips the document if this render would exceed 32 megapixels.
If a tool fails or time runs out, the processing log records a skipped step and OCR continues on the unchanged copy.

To reproduce the synthetic test on Linux, install DejaVu Sans and the English and German Tesseract language packs.
Run `PYTHONPATH=. python scripts/benchmark_scan_cleanup.py ./benchmark-scans --synthetic --parallel 6` from the
repository root. Omit `--synthetic` to use an existing directory of scanned PDFs. The benchmark uses local OCR
without external AI or delivery. It reports nearest-rank p95 from admission to a free worker through OCR and
peak resident memory per Python worker, excluding child processes.

The local Linux container test used six workers, OCRmyPDF 17.15.1, Tesseract with `eng+deu` and one OpenMP
thread. Its 50 synthetic 150 dpi invoices covered 346 pages, ranging from 1 to 60 pages per file, with five
files over 40 pages. Scans were skewed by up to 3 degrees and every tenth page was upside down.

| Clean-up | Median / doc | p95 / doc | Median / page | p95 / page | Peak worker | Skipped by limits | OCR results |
|---|---:|---:|---:|---:|---:|---:|---:|
| Off, first run | 5.965 s | 124.992 s | 2.685 s | 3.907 s | 165.86 MiB | 0% | 50/50 |
| Up to 60 pages | 15.459 s | 309.120 s | 7.195 s | 9.598 s | 145.13 MiB | 0% | 50/50 |
| Off, second run | 5.182 s | 93.489 s | 2.447 s | 3.014 s | 131.46 MiB | 0% | 50/50 |
| Up to 40 pages | 14.938 s | 123.422 s | 6.649 s | 9.405 s | 135.80 MiB | 10% | 50/50 |

With the 60-page limit, p95 through OCR rose by 184.13 seconds (147.3%). A second run with
`SCAN_CLEANUP_MAX_PAGES=40` on the same scans showed an increase of 29.93 seconds (32.0%). Both exceeded the
targets of 20 seconds and 30%. The five longest files bypassed clean-up at 40 pages, and the two baseline
measurements differed by 31.50 seconds. The 300-second limit applies only to clean-up and text repair.
Regular OCR takes additional time.

To control for competing work, three further pairs used the same files on six dedicated Docker guest cores
(`--cpuset-cpus=2,4,6,8,10,12` on an Intel i7-11700K). The second pair ran the enabled variant first.
The table shows off → on with the 40-page limit. All three pairs met both p95 targets. Every run returned
OCR text for all 50 files. Clean-up skipped the five longest PDFs (10%) when enabled.

| Pair | Median / doc | p95 / doc | p95 change | Median / page | p95 / page | Peak worker |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 4.302 → 13.459 s | 110.756 → 95.380 s | −15.376 s (−13.9%) | 2.022 → 5.705 s | 2.670 → 8.549 s | 147.35 → 134.53 MiB |
| 2 | 4.871 → 13.183 s | 113.053 → 88.219 s | −24.834 s (−22.0%) | 2.371 → 5.662 s | 3.097 → 7.766 s | 146.92 → 134.17 MiB |
| 3 | 5.466 → 13.095 s | 109.839 → 113.662 s | +3.823 s (+3.5%) | 2.731 → 6.173 s | 3.385 → 7.626 s | 146.75 → 134.66 MiB |

These repeats support the default of 40 pages. The median of the three p95 measurements was 110.756 seconds
off and 95.380 seconds on. The longest documents received the same OCR-only treatment in both variants, so
their timing can vary with load. Typical short scans took longer with clean-up. Measure on representative
scans and hardware before rollout.

To track the clean-up step alone over the last week on PostgreSQL, run

```sql
SELECT status, count(*) AS documents,
       percentile_cont(0.95) WITHIN GROUP (
         ORDER BY (detail::jsonb ->> 'seconds')::double precision
       ) AS p95_seconds
FROM processing_logs
WHERE step_name = 'clean_scan'
  AND status IN ('success', 'skipped')
  AND timestamp >= now() - interval '7 days'
GROUP BY status;
```

#### Embedded Text Quality Check

DocuElevate can automatically assess whether the text already embedded in a PDF is of sufficient quality before deciding to skip OCR. This prevents poor OCR output from a previous scan being silently used for downstream processing.

| **Variable**                              | **Description**                                                                                         | **Default**                                                                               |
|-------------------------------------------|---------------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------|
| `ENABLE_TEXT_QUALITY_CHECK`               | Enable AI-based quality assessment of embedded PDF text.                                                | `true`                                                                                    |
| `TEXT_QUALITY_THRESHOLD`                  | Minimum quality score (0–100) required to accept embedded text without re-OCR.                         | `85`                                                                                      |
| `TEXT_QUALITY_SIGNIFICANT_ISSUES`         | Comma-separated issue labels that force re-OCR even when the score meets the threshold.                 | `excessive_typos,garbage_characters,incoherent_text,fragmented_sentences`                 |

**How it works:**

1. When a PDF with embedded text is received, DocuElevate first examines the PDF metadata (`/Producer`, `/Creator`).
2. If the PDF was **digitally created** (e.g., exported from Word, LibreOffice, LaTeX, or any modern authoring tool), the embedded text is considered trustworthy and the quality check is skipped — digital text cannot be improved by re-OCRing.
3. If the PDF was **previously OCR'd** (Tesseract, ABBYY, ocrmypdf, etc.) or the origin is **unknown**, an AI model evaluates a sample of the extracted text for:
   - Excessive typos and character-substitution artefacts typical of OCR
   - Garbage characters or symbol soup
   - Incoherent or nonsensical sentences
   - Heavy fragmentation
4. The text is **rejected** (and re-OCR triggered) when **either** of these conditions is true:
   - The quality score is **below** `TEXT_QUALITY_THRESHOLD` (default 85), **or**
   - The AI identifies one or more issues listed in `TEXT_QUALITY_SIGNIFICANT_ISSUES` — even if the numeric score is above the threshold. This prevents edge cases such as a score of 68 with `excessive_typos` and `garbage_characters` being silently accepted.
5. After the re-OCR pass, the fresh OCR result is compared **head-to-head** against the original embedded text using an AI side-by-side review. The higher-quality text is passed to downstream processing (metadata extraction, AI analysis). This ensures re-OCR never degrades quality.
6. All quality decisions (score, source, AI feedback, comparison outcome) are recorded in the processing log for review.

> **Tip**: Set `ENABLE_TEXT_QUALITY_CHECK=false` to disable the check entirely and always use embedded text as-is. This is useful when the AI provider is unavailable or when processing speed is more important than text accuracy.

> **Tuning the threshold**: The default of `TEXT_QUALITY_THRESHOLD=85` is intentionally strict. Lower it (e.g., `70`) for environments with consistently good existing OCR. Raise it (up to `100`) for maximum quality enforcement.

#### Searchable PDF Text Layer

Not all OCR providers embed a searchable text layer in the output PDF. The table below summarises each provider's behaviour and how DocuElevate handles it:

| **Provider**      | **Embeds text layer?** | **Notes** |
|-------------------|------------------------|-----------|
| `azure`           | ✅ Yes                 | Azure Document Intelligence returns a PDF/A with an embedded text layer. |
| `tesseract`       | ❌ No (text only)      | Text is extracted and indexed; adding it to the PDF is controlled by `OCR_EMBED_TEXT_LAYER` (on by default). |
| `easyocr`         | ❌ No (text only)      | Same as above. |
| `rapidocr`        | ❌ No (text only)      | Same as above. |
| `mistral`         | ❌ No (text only)      | Mistral OCR API returns plain text; adding it to the PDF is controlled by `OCR_EMBED_TEXT_LAYER` (on by default). |
| `google_docai`    | ❌ No (text only)      | Google Cloud Document AI returns plain text; adding it to the PDF is controlled by `OCR_EMBED_TEXT_LAYER` (on by default). |
| `aws_textract`    | ❌ No (text only)      | AWS Textract returns plain text; adding it to the PDF is controlled by `OCR_EMBED_TEXT_LAYER` (on by default). |

The extracted OCR text is always indexed and searchable inside DocuElevate. With `OCR_EMBED_TEXT_LAYER=true` (the default) the output PDFs contain the text as well, so it can be searched and selected in every copy. With Tesseract as the sole provider, scan clean-up and text embedding share one OCRmyPDF call, and the OCR stage reads that layer directly. An additional `ocrmypdf --skip-text` pass adds the layer when that is not possible: with other text-only providers, with `OCR_PHOTO_FALLBACK=true`, and when clean-up was skipped or failed, for example above `SCAN_CLEANUP_MAX_PAGES`. This pass may take 10 seconds per page, at least 10 and at most 30 minutes. If it fails or OCRmyPDF is unavailable, processing continues without the layer and the step "embed_text_layer" in the processing log says so. Set `OCR_EMBED_TEXT_LAYER=false` when a worker is short of memory. Documents processed while the setting was off keep their PDFs until you process them again or run [`docuelevate text-layer`](CLIGuide.md#text-layer-add-the-recognized-text-to-older-scans).

#### Azure Document Intelligence

| **Variable**                              | **Description**                                          | **How to Obtain**                       |
|-------------------------------------------|----------------------------------------------------------|-----------------------------------------|
| `AZURE_DOCUMENT_INTELLIGENCE_KEY`         | Azure Document Intelligence API key for OCR.            | [Azure Portal](https://portal.azure.com/) |
| `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT`   | Endpoint URL for Azure Document Intelligence API.        | [Azure Portal](https://portal.azure.com/) |

#### Tesseract (self-hosted)

Both Docker images include Tesseract with English (`eng`), German (`deu`), French (`fra`) and orientation and script detection (`osd`). This lets workers run the default scan cleanup and text repair offline. On bare metal, install Tesseract and these data files on every worker.

At startup the API can download additional languages configured in `TESSERACT_LANGUAGE` from [tessdata_fast](https://github.com/tesseract-ocr/tessdata_fast) using `wget`. Downloads require outbound internet access and a writable data directory. Workers in separate containers need their own copy or a shared data directory.

| **Variable**           | **Description**                                                                   | **Default** |
|------------------------|-----------------------------------------------------------------------------------|-------------|
| `TESSERACT_CMD`        | Path to the `tesseract` binary (optional; auto-detected from `PATH`).            | *(auto)*    |
| `TESSERACT_LANGUAGE`   | Tesseract language code(s), e.g. `eng`, `eng+deu`, `deu`.                       | `eng+deu`   |

```bash
OCR_PROVIDERS=tesseract
TESSERACT_LANGUAGE=eng+deu
```

> **Language codes**: Use ISO 639-2 codes separated by `+`, e.g. `eng+deu+fra` for English + German + French.
> All codes supported by Tesseract are available. See the [tessdata repository](https://github.com/tesseract-ocr/tessdata_fast) for the full list.

> For additional offline languages, install `tesseract-ocr-<lang>` in a custom image. If you set `TESSDATA_PREFIX`, it replaces the default data directory. Include the bundled languages, any additional `.traineddata` files and the Tesseract configuration files in that directory.

#### RapidOCR (self-hosted)

`rapidocr` reads phone photos that Tesseract cannot read. It runs two small PaddleOCR models (PP-OCRv5 mobile, Latin letters,
Apache 2.0 licence) on the CPU and needs no graphics card. The lite image has everything it needs. Elsewhere, install
`requirements-local-ai.txt`; DocuElevate does not need the `rapidocr` Python package.

With `OCR_PHOTO_FALLBACK=true` Tesseract still reads every page first. A page is read a second time only when

- the paper is lit unevenly, which is the mark of a photo,
- the text consists of nonsense, or
- the page has fewer than 50 characters.

The second text replaces the first only when it holds at least 10 percent more letters and digits, or when the first one was
unusable. At most 20 pages per document are read again. The step "run_ocr_providers" on the processing page says how many pages
were replaced. With `OCR_EMBED_TEXT_LAYER=true`, Tesseract adds the text layer to the PDF in a separate pass afterwards. The layer
of a photo page therefore holds the text from Tesseract, while DocuElevate itself uses the better one.

**Models:** 13 MB, loaded once from `huggingface.co` at a fixed revision and checked against stored checksums before every
start. If the download fails, documents keep the text from Tesseract. To run offline, put the files here:

| File below `LOCAL_OCR_DIR` | Source |
|---|---|
| `detection/e6f4fa85f00e/inference.onnx` | `PaddlePaddle/PP-OCRv5_mobile_det_onnx` |
| `recognition/89d3a50e2c27/inference.onnx`, `inference.yml` | `PaddlePaddle/latin_PP-OCRv5_mobile_rec_onnx` |

The models stay in the memory of each worker process: about 200 MB, and up to 500 MB while a page is read.

#### EasyOCR (self-hosted)

Requires the `easyocr` Python package. Install it separately as it is not included in the base requirements.

**Automatic model download**: EasyOCR model files are downloaded automatically on first use (or at startup) to `~/.EasyOCR/model/`. The container must have outbound internet access. Model download can take several minutes depending on the language.

| **Variable**          | **Description**                                                        | **Default** |
|-----------------------|------------------------------------------------------------------------|-------------|
| `EASYOCR_LANGUAGES`   | Comma-separated EasyOCR language codes, e.g. `en,de,fr`.              | `en,de`     |
| `EASYOCR_GPU`         | Enable GPU acceleration for EasyOCR (`true`/`false`).                 | `false`     |

#### Mistral OCR

| **Variable**           | **Description**                                | **How to Obtain**                              |
|------------------------|------------------------------------------------|------------------------------------------------|
| `MISTRAL_API_KEY`      | Mistral API key.                               | [console.mistral.ai](https://console.mistral.ai) |
| `MISTRAL_OCR_MODEL`    | Mistral OCR model name.                        | `mistral-ocr-latest`                           |

#### Google Cloud Document AI

| **Variable**                     | **Description**                                                                       | **Default** |
|----------------------------------|---------------------------------------------------------------------------------------|-------------|
| `GOOGLE_DOCAI_PROJECT_ID`        | GCP project ID (required).                                                           | *(required)* |
| `GOOGLE_DOCAI_PROCESSOR_ID`      | Document AI processor ID (required).                                                 | *(required)* |
| `GOOGLE_DOCAI_LOCATION`          | Processor location, e.g. `us` or `eu`.                                              | `us`         |
| `GOOGLE_DOCAI_CREDENTIALS_JSON`  | Service account JSON (optional; falls back to `GOOGLE_DRIVE_CREDENTIALS_JSON`).      | *(optional)* |

#### AWS Textract

Reuses the AWS credentials already configured for S3 integration.

| **Variable**              | **Description**                      |
|---------------------------|--------------------------------------|
| `AWS_ACCESS_KEY_ID`       | AWS access key ID.                   |
| `AWS_SECRET_ACCESS_KEY`   | AWS secret access key.               |
| `AWS_REGION`              | AWS region, e.g. `us-east-1`.       |

#### Multi-Provider Example

```bash
# Use both Azure (for accuracy) and Tesseract (for redundancy); merge via AI
OCR_PROVIDERS=azure,tesseract
OCR_MERGE_STRATEGY=ai_merge
AZURE_AI_KEY=...
AZURE_ENDPOINT=https://...
TESSERACT_LANGUAGE=eng+deu
```

#### Unreadable PDFs

When a PDF cannot be parsed, DocuElevate gives it one repair attempt before it is marked as invalid: first qpdf (via pikepdf) rebuilds the cross-reference table, then Ghostscript re-writes the file. When the end of the file is lost, for example after a download that broke off, both give up; DocuElevate then collects the pages that are still in the file and builds a new PDF from them. The document page says how many pages could be saved, because the filed copy is not complete. Only the working copy is changed; the immutable original stays as it was. A repaired file is processed normally. No AI call is made for a file that stays unreadable.

A PDF that opens but has damaged page contents is not rejected: its text comes from Poppler or from text recognition. A file that only has the name of a PDF (a saved web page or error message) and a PDF without pages are reported as such.

| **Variable**                      | **Description**                                                                                                                                     | **Default** |
|-----------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------|-------------|
| `PDF_REPAIR_ENABLED`              | Try one local repair (qpdf, Ghostscript, then saving the surviving pages) before marking an unparseable PDF as invalid. | `true`      |
| `PDF_RASTERIZE_FALLBACK_ENABLED`  | If the repair fails, render the pages that are still readable to images (Poppler, 200 dpi, at most 200 pages) and continue with OCR. Costs an OCR run per page. | `false`     |
| `SPLIT_PAGE_OCR_ENABLED`          | When a PDF has no text layer, read each page with Tesseract before looking for document boundaries (multi-document scans). | `true`      |
| `SPLIT_SEPARATOR_CODES_ENABLED`   | Look for DocuElevate separator sheets (QR code, printed from **Account → Separator sheets**) on every page of a scan and split exactly at them. Local, no AI. | `true`      |
| `SPLIT_SEPARATOR_CODE_TIMEOUT_SECONDS` | Time budget (5–600 s) for finding separator sheet QR codes in one scan. When it runs out, the check falls back to the printed TRENNBLATT text. | `60`        |
| `AI_PROCESSING_DEFAULT_ENABLED`   | AI processing for accounts that have not chosen in their profile. Each account can turn AI off; then no text or page image of its documents goes to an AI or cloud OCR provider (see [AI processing per account](#ai-processing-per-account)). | `true`      |
| `SPLIT_AI_REVIEW_ENABLED`         | Let the AI model decide the document boundaries when the rule-based check finds more than one document or is unsure about a page. | `false`     |
| `SPLIT_AI_MODEL`                  | Model for that boundary decision. Empty uses `AI_MODEL` / `OPENAI_MODEL`.                                                  | *(empty)*   |
| `PAPERLESS_CREATE_CORRESPONDENTS` | Create a correspondent in Paperless-ngx when the extracted one does not exist yet. Existing ones are matched by name, ignoring case. | `true` |
| `PAPERLESS_CREATE_DOCUMENT_TYPES` | Create a document type in Paperless-ngx when the extracted one does not exist yet. When off, the document arrives without a type and the delivery step says so. | `false` |
| `PAPERLESS_CREATE_TAGS`           | Create tags in Paperless-ngx when an extracted tag does not exist yet. When off, unknown tags are left out and listed in the delivery step. | `false` |
| `DAILY_MAIL_BEFORE_INVITATION`    | Send the daily mail with open questions also to people who have a profile but never accepted an invitation, signed in or connected the app. Otherwise their first mail comes after that. | `False` |
| `REMINDER_TIME_ZONE`              | IANA time zone of the instance. The daily reminders for dates and payments go out from 07:00 in this time zone, and the hours of the daily mail with open questions and the quiet hours are meant in it. | `Europe/Berlin` |
| `SPLIT_ON_INGEST_ENABLED`         | Split a new PDF that holds several documents into one file per document before metadata extraction and delivery. Unclear scans stay in one piece. | `false`     |
| `SPLIT_ON_INGEST_MIN_CONFIDENCE`  | Minimum confidence (0–1) for splitting a new scan automatically. Below it the scan stays in one piece and its proposal is kept as `needs_review`. | `0.6`       |
| `SPLIT_ON_INGEST_AI_VOTES`        | How often (1–5) the AI is asked before a new scan is split on ingest. The split is applied only when all answers agree; otherwise the scan stays whole as `needs_review` (detail `ai_disagree`). | `2`         |
| `PAGE_COMPLETENESS_CHECK_ENABLED` | Read the page numbering ("Seite 2 von 3") of each new PDF and mark it as incomplete when pages are missing. Only a mark and a filter; nothing is moved or deleted. | `true`      |
| `RESCAN_SUPERSEDE_ENABLED`        | When a complete rescan of an incomplete document arrives, mark the old file as replaced: it leaves the documents list, search and delivery and can be restored. Nothing is deleted. Run `docuelevate rescan-report` first. | `false`     |

### AI processing per account

Each account can turn AI processing off under **Account → Privacy and AI** (`/account/privacy`). Admins can set it per user in the user management API (`PUT /api/admin/users/{user_id}`). An account that has not chosen follows `AI_PROCESSING_DEFAULT_ENABLED`.

When AI processing is off for an account, none of its document text or page images go to an AI or cloud OCR provider:

- Metadata extraction, OCR text refinement, translation and the AI text-quality checks are skipped. The document is still processed and delivered, with the original file name and without AI metadata.
- OCR runs only with local engines (Tesseract, EasyOCR). Azure, Mistral, Google Document AI and AWS Textract are left out, and several OCR results are merged without AI (`longest`).
- The AI check for multi-document scans is skipped; the rule-based proposal is kept (`detail = ai_disabled_for_account`).
- No embeddings are computed, so the account's documents are not added to the vector index. Knowledge search, document chat and on-the-fly translation answer with HTTP 403 for that account, and documents of such an account that are shared with others are left out of their chat and research answers.

Every Celery task that receives a `file_id` or `owner_id` also checks the switch before it starts. Any AI call such a task makes for an account with AI off is refused, even where the task has no explicit check of its own. If the setting cannot be read, AI is treated as off.

**Per source.** A source integration (mailbox, watch folder, cloud folder) can be set to never use AI under *Integrations → edit source → Advanced options*. It is stored as `"ai_processing": false` in the integration's config. Documents that came in through such a source get no AI processing and no cloud OCR, whatever their owner chose. Tasks that carry a `source_integration_id` check it before they start, just like the account switch. Instance-wide sources from the environment (for example a global IMAP mailbox) have no integration record and follow `AI_PROCESSING_DEFAULT_ENABLED`.

**Tribes.** AI is opt-out at every level. An account without its own choice follows its Tribe's default, then `AI_PROCESSING_DEFAULT_ENABLED`. Tribe admins set the default and the rule for shared sources with `PUT /api/tribes/{tribe_id}/ai-settings` (`ai_default_enabled`: true, false or null; `tribe_source_ai_policy`: `default_on` or `all_consent`). Members can read the settings; other Tribes cannot see them.

**AI key per Tribe.** A Tribe can have its own AI key, which members without their own key use instead of the instance key (order: own key, then the Tribe's key, then the instance). Two kinds exist, set with `PUT /api/tribes/{tribe_id}/ai-key`:

- `openai` or `anthropic`: the Tribe's own provider account with a model from `AI_BYOK_MODEL_CHOICES`. Tribe admins set it (not on personal Tribes; accounts use their profile for that). Needs `AI_BYOK_ENABLED`.
- `instance`: a separate key for the instance's own AI endpoint, with an optional model or alias (for example a LiteLLM key and alias that route one Tribe to another provider account or another data-sharing setting). Only instance admins can set or remove it.

When an account belongs to several Tribes with a key, the file's Tribe wins, then the personal Tribe, then the Tribe joined first. The key is stored encrypted and only a short hint is returned. Embeddings keep using the instance model. `/data-processors` lists a Tribe's own provider account.

**With or without training.** `OPENAI_API_KEY` can belong to a provider account that shares data for training (for example for free tokens). Set `OPENAI_NO_TRAINING_API_KEY` to a second key for the same endpoint without data sharing (with LiteLLM: a second virtual key whose aliases lead to a provider project without sharing). From then on every AI call and every embedding uses the second key. `OPENAI_API_KEY` is used only for a document that belongs to one account alone, and only if that account ticked *My documents may be used to train AI models* under **Account → Privacy and AI**:

| Document | Key |
| --- | --- |
| Only for an account that allowed training | `OPENAI_API_KEY` |
| Of any other account | `OPENAI_NO_TRAINING_API_KEY` |
| Waiting in a Tribe inbox, open question in the recipient check, or no owner | `OPENAI_NO_TRAINING_API_KEY` |
| For several people (recipients from a separator sheet, the Tribe inbox or the carve-out) | `OPENAI_NO_TRAINING_API_KEY` |
| From a source marked *Several people use this source* (*Integrations → edit source → Advanced options*, `"ai_training": false`) | `OPENAI_NO_TRAINING_API_KEY` |
| Search queries, document chat, research and everything else that is not about one document | `OPENAI_NO_TRAINING_API_KEY` |

When this cannot be read, the key without training is used. If a document is given to someone else, later calls follow the new owner. An account's or Tribe's own key still comes first; for those the owner of the key decides about training with the provider. The second key applies to `AI_PROVIDER` `openai`, `azure` and `litellm` and to API embeddings, which are the places that use `OPENAI_API_KEY`. Other providers have only one key. While `OPENAI_NO_TRAINING_API_KEY` is empty, nothing changes.

**Managing Tribes.** The instance admin creates a shared Tribe (for example a family) on `/admin/tribes` and names its first admin; there they can also add or remove accounts directly and set the `instance` key. API: `GET/POST /api/admin/tribes`, `POST /api/admin/tribes/{id}/members`, `DELETE /api/admin/tribes/{id}/members/{user_id}` (instance admins only, audited as `tribe.*`). Personal Tribes and the intake quarantine are not listed. Whoever administers a Tribe manages it on `/tribe` (members and roles, invitations, the AI default, the rule for shared sources and the Tribe's own provider key). When the invitee is an email address and SMTP (`EMAIL_HOST`) is configured, the invitation link is also sent by mail (in the inviter's language; `send_email: false` turns it off); the link is always shown once to the Tribe admin as well. `/tribe` opens the only managed Tribe directly; `/account/tribes` (formerly `/account/teams`, which redirects) links there for Tribe admins, and the start page shows Tribe admins a **Manage Tribe** card with the number of documents waiting in the Tribe inbox. The management page has a **Print separator sheets** button.

When a source that keeps its documents away from AI is deleted, its files stay blocked (`files.ai_source_locked`), so queued work and retries never fall back to the owner's choice.

A source can be bound to a Tribe under *Advanced options → Who is this source for?* (stored as `"scope": "tribe", "tribe_id": …`; only an admin of that Tribe can do this). For files from a Tribe source, the people a document is for decide about AI, not the admin who set the source up: AI is used only when every recipient allows it. The recipients come from the assignment (separator sheet, Tribe inbox) or are recognised from the text without AI (identity profiles, account names and learned numbers). When the text does not name them for certain, the Tribe's rule applies: `default_on` uses AI unless the Tribe default is off or a member the document may be for objected; `all_consent` uses no AI until a Tribe admin has assigned the document. Until the text is read, a document is only sent to AI or cloud OCR when no member objected and the rule is `default_on`; otherwise the local OCR reads it first. This also covers stacks before they are split. A document that was kept away from AI and is then assigned to somebody who allows it gets its metadata with the job `backfill-missing-metadata`. A source's own "never use AI" switch always wins. Documents from a Tribe source belong to the Tribe, not to the admin who set it up: a separator sheet for people gives them to those people, otherwise they wait in the Tribe inbox (`/tribe/<tribe_id>/inbox`) and go to the Tribe admins' destinations until an admin assigns them.

### Own AI key per account (bring your own key)

On `/account/privacy`, under "AI processing", an account can store its own API key for OpenAI or Anthropic and pick a model from a fixed list. From then on, the AI chat calls for that account's documents (metadata, refinement, translation, quality checks, the boundary check for multi-document scans, and the account's own document chat and translations) go to that provider with that key and model. The key is stored encrypted (`app.utils.encryption`); without a working encryption key the instance refuses to store it. The key is never shown again, only a hint such as `…a1b2`.

Only providers with a fixed public endpoint are offered, so users cannot point the workers at other hosts. Embeddings for semantic search still use the instance's embedding model, so all vectors share one space.

| **Variable** | **Description** | **Default** |
|---|---|---|
| `AI_BYOK_ENABLED` | Let accounts store their own AI key. | `true` |
| `AI_BYOK_MODEL_CHOICES` | JSON object of the models offered per provider, e.g. `{"openai": ["gpt-6-luna"], "anthropic": ["claude-haiku-5-5"]}`. Empty uses the built-in list. | *(built-in list)* |

The same collapsed area offers **own cloud OCR credentials** for Azure Document Intelligence, Mistral OCR, Google Cloud Document AI and Amazon Textract. When an account has stored them, its scans are read only by that provider with those credentials; the instance's cloud OCR credentials are never used as a fallback. Azure endpoints must be `https://<name>.cognitiveservices.azure.com/`, AWS regions must look like `eu-central-1` and Google locations must be `us` or `eu`, so stored values cannot point the workers at another host. `AI_BYOK_ENABLED` switches this on and off too. If the account has AI processing off, no cloud OCR runs, even with its own credentials.

### Data processors page

`/data-processors` (and `GET /api/data-processors` for apps) tells users which external services receive their data, what for and which data. The list is built from the configuration: the AI provider (for an OpenAI-compatible gateway such as LiteLLM, the vendors are read from the model names, e.g. `claude-…` → Anthropic, `gpt-…` → OpenAI), cloud OCR engines, Sentry and Stripe. For a signed-in user with AI off, AI services are marked "not used for your documents".

Add what the configuration cannot show (hosting, an inbound mail service, vendors behind a model alias, backup storage) with `DATA_PROCESSORS_EXTRA`. An entry with the same name as a detected one replaces it.

| **Variable** | **Description** | **Default** |
|---|---|---|
| `DATA_PROCESSORS_EXTRA` | JSON list of extra services. Fields: `name` (required), `purpose`, `data`, `location`, `url` (https only), `note`, `ai` (true = only used while AI processing is on). | *(empty)* |

```bash
DATA_PROCESSORS_EXTRA='[
  {"name": "Hetzner Online", "purpose": "Hosting of the servers and backups", "data": "All stored documents and account data", "location": "Germany/Finland (EU)", "url": "https://www.hetzner.com/legal/privacy-policy"},
  {"name": "Postmark (ActiveCampaign)", "purpose": "Receives scans sent by e-mail", "data": "E-mails with attached documents", "location": "USA", "url": "https://postmarkapp.com/privacy-policy"}
]'
```

### Azure Document Intelligence (Legacy)

> **Note:** This section documents the standalone Azure Document Intelligence credentials. When using `OCR_PROVIDERS=azure` these same credentials are used automatically.

| **Variable**                     | **Description**                          | **How to Obtain**                                                        |
|---------------------------------|------------------------------------------|--------------------------------------------------------------------------|
| `AZURE_DOCUMENT_INTELLIGENCE_KEY` | Azure Document Intelligence API key for OCR. | [Azure Portal](https://portal.azure.com/) |
| `AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT` | Endpoint URL for Azure Doc Intelligence API. | [Azure Portal](https://portal.azure.com/) |

### Paperless NGX

| **Variable**                        | **Description**                                                                                     |
|-------------------------------------|-----------------------------------------------------------------------------------------------------|
| `PAPERLESS_ENABLED`                 | Set to `false` to disable Paperless-ngx uploads without removing credentials. Default: `true`       |
| `PAPERLESS_NGX_API_TOKEN`           | API token for Paperless NGX.                                                                        |
| `PAPERLESS_HOST`                    | Root URL for Paperless NGX (e.g. `https://paperless.example.com`).                                 |
| `PAPERLESS_CUSTOM_FIELD_ABSENDER`   | (Optional, Legacy) Name of the custom field in Paperless-ngx to store the sender ("absender") information. If set, the extracted sender will be automatically set as a custom field after document upload. Example: `Absender` or `Sender` |
| `PAPERLESS_CUSTOM_FIELDS_MAPPING`   | (Optional, Recommended) JSON mapping of extracted metadata fields to Paperless custom field names. This allows you to map multiple fields at once. Format: `{"metadata_field": "CustomFieldName", ...}`. See examples below. |
| `PAPERLESS_POLL_TIMEOUT`            | (Optional) Seconds to wait for Paperless-ngx to finish consuming an uploaded document before the upload counts as failed. The checks start every 3 seconds and back off to every 30 seconds. Range 30–800. Default: `300` |
| `PAPERLESS_UPLOAD_TIMEOUT_MAX`      | (Optional) Upper limit in seconds for sending one document to Paperless-ngx. The read timeout is 60 s plus 2 s per MB of the file, at least `HTTP_REQUEST_TIMEOUT` and at most this value. If the upload times out, DocuElevate first checks (by checksum) whether Paperless received the document before retrying, so a retry does not create a duplicate. Range 60–3600. Default: `900` |

#### Custom Fields Mapping Examples

**Single Field (Legacy Method)**:
```bash
PAPERLESS_CUSTOM_FIELD_ABSENDER=Absender
```

**Multiple Fields (Recommended Method)**:
```bash
# Map multiple metadata fields to custom fields in Paperless
PAPERLESS_CUSTOM_FIELDS_MAPPING='{"absender": "Sender", "empfaenger": "Recipient", "language": "Language"}'
```

**All Available Metadata Fields**:
DocuElevate extracts the following fields that can be mapped to Paperless custom fields:
- `absender` - Sender/author of the document
- `empfaenger` - Recipient of the document
- `correspondent` - The issuing entity/company (shortened name)
- `document_type` - Type classification (Invoice, Contract, etc.)
- `language` - Document language (ISO 639-1 code, e.g., "de", "en")
- `kommunikationsart` - Communication type (German classification)
- `kommunikationskategorie` - Communication category (German classification)
- `reference_number` - Invoice/order/reference number if found
- `title` - Human-readable document title
- `tags` - List of thematic keywords (array)

**Complete Example**:
```bash
PAPERLESS_CUSTOM_FIELDS_MAPPING='{"absender": "Sender", "empfaenger": "Recipient", "correspondent": "Correspondent", "language": "Language", "reference_number": "ReferenceNumber"}'
```

**Note**: Custom fields must be created in your Paperless-ngx instance before DocuElevate can use them. The field names in the mapping (right side of the JSON) must **exactly** match the names in Paperless (case-sensitive).

### Dropbox

| **Variable**            | **Description**                                  |
|-------------------------|--------------------------------------------------|
| `DROPBOX_ENABLED`       | Set to `false` to disable Dropbox uploads without removing credentials. Default: `true` |
| `DROPBOX_APP_KEY`       | Dropbox API app key.                             |
| `DROPBOX_APP_SECRET`    | Dropbox API app secret.                          |
| `DROPBOX_REFRESH_TOKEN` | OAuth2 refresh token for Dropbox.                |
| `DROPBOX_FOLDER`        | Default folder path for Dropbox uploads.         |

For detailed setup instructions, see the [Dropbox Setup Guide](DropboxSetup.md).

### Nextcloud

| **Variable**            | **Description**                                               |
|-------------------------|---------------------------------------------------------------|
| `NEXTCLOUD_ENABLED`     | Set to `false` to disable Nextcloud uploads without removing credentials. Default: `true` |
| `NEXTCLOUD_UPLOAD_URL`  | Nextcloud WebDAV URL (e.g. `https://nc.example.com/remote.php/dav/files/<USERNAME>`). |
| `NEXTCLOUD_USERNAME`    | Nextcloud login username.                                    |
| `NEXTCLOUD_PASSWORD`    | Nextcloud login password.                                    |
| `NEXTCLOUD_FOLDER`      | Destination folder in Nextcloud (e.g. `"/Documents/Uploads"`). |

### Google Drive

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `GOOGLE_DRIVE_ENABLED`          | Set to `false` to disable Google Drive uploads without removing credentials. Default: `true` |
| `GOOGLE_DRIVE_USE_OAUTH`        | Set to `true` to use OAuth flow (recommended)         |
| `GOOGLE_DRIVE_CLIENT_ID`        | OAuth Client ID (required if using OAuth flow)        |
| `GOOGLE_DRIVE_CLIENT_SECRET`    | OAuth Client Secret (required if using OAuth flow)    |
| `GOOGLE_DRIVE_REFRESH_TOKEN`    | OAuth Refresh Token (required if using OAuth flow)    |
| `GOOGLE_DRIVE_FOLDER_ID`        | Google Drive folder ID for file uploads               |
| `GOOGLE_DRIVE_CREDENTIALS_JSON` | JSON string containing service account credentials (alternative method) |
| `GOOGLE_DRIVE_DELEGATE_TO`      | Email address to delegate permissions (optional for service accounts) |

**Note:** For OAuth method with non-verified apps, refresh tokens expire after 7 days. For production use, either complete the Google verification process or use the Service Account method.

For detailed setup instructions, see the [Google Drive Setup Guide](GoogleDriveSetup.md).

### WebDAV

| **Variable**            | **Description**                                               |
|-------------------------|---------------------------------------------------------------|
| `WEBDAV_ENABLED`        | Set to `false` to disable WebDAV uploads without removing credentials. Default: `true` |
| `WEBDAV_URL`            | WebDAV server URL (e.g. `https://webdav.example.com/path`).   |
| `WEBDAV_USERNAME`       | WebDAV authentication username.                               |
| `WEBDAV_PASSWORD`       | WebDAV authentication password.                               |
| `WEBDAV_FOLDER`         | Destination folder on WebDAV server (e.g. `"/Documents/Uploads"`). |
| `WEBDAV_VERIFY_SSL`     | Whether to verify SSL certificates (default: `True`).         |

### FTP

| **Variable**            | **Description**                                               |
|-------------------------|---------------------------------------------------------------|
| `FTP_ENABLED`           | Set to `false` to disable FTP uploads without removing credentials. Default: `true` |
| `FTP_HOST`              | FTP server hostname or IP address.                            |
| `FTP_PORT`              | FTP port (default: `21`).                                     |
| `FTP_USERNAME`          | FTP authentication username.                                  |
| `FTP_PASSWORD`          | FTP authentication password.                                  |
| `FTP_FOLDER`            | Destination folder on FTP server (e.g. `"/Documents/Uploads"`). |
| `FTP_USE_TLS`           | Try to use FTPS with TLS encryption first (default: `True`).  |
| `FTP_ALLOW_PLAINTEXT`   | Allow fallback to plaintext FTP if TLS fails (default: `True`). |

### SFTP

| **Variable**                  | **Description**                                         |
|------------------------------|-------------------------------------------------------|
| `SFTP_ENABLED`               | Set to `false` to disable SFTP uploads without removing credentials. Default: `true` |
| `SFTP_HOST`                  | SFTP server hostname or IP address.                    |
| `SFTP_PORT`                  | SFTP port (default: `22`).                             |
| `SFTP_USERNAME`              | SFTP authentication username.                          |
| `SFTP_PASSWORD`              | SFTP authentication password (if not using private key). |
| `SFTP_FOLDER`                | Destination folder on SFTP server.                     |
| `SFTP_PRIVATE_KEY`           | Path to private key file for authentication (optional). |
| `SFTP_PRIVATE_KEY_PASSPHRASE`| Passphrase for private key if required (optional).     |
| `SFTP_KNOWN_HOSTS_FILE`      | File with the host keys of the servers DocuElevate may trust, as `ssh-keyscan <server>` prints them. Also used for destinations and watch folders people add themselves. Default: the system's `known_hosts`. For a personal destination, people can instead confirm the fingerprint in the app with *Test Connection*. Any other unknown server is refused. |

### Email (shared SMTP – password reset & verification)

> **Note:** These settings configure the shared SMTP connection used for system emails such as
> password resets and account verification. They do **not** enable the email delivery destination.
> To send processed documents via email, configure the dedicated `DEST_EMAIL_*` variables below.

| **Variable**                | **Description**                                           |
|----------------------------|----------------------------------------------------------|
| `EMAIL_HOST`               | SMTP server hostname.                                     |
| `EMAIL_PORT`               | SMTP port (default: `587`).                               |
| `EMAIL_USERNAME`           | SMTP authentication username.                             |
| `EMAIL_PASSWORD`           | SMTP authentication password.                             |
| `EMAIL_USE_TLS`            | Whether to use TLS (default: `True`).                     |
| `EMAIL_SENDER`             | From address (e.g., `"DocuElevate <docuelevate@example.com>"`). |

### Email Destination (document delivery)

> **Note:** These settings are intentionally separate from the shared `EMAIL_*` settings above.
> Configuring `EMAIL_HOST` for password resets does **not** automatically activate the email
> delivery destination. You must set `DEST_EMAIL_HOST` to enable it.

| **Variable**                     | **Description**                                                     |
|----------------------------------|---------------------------------------------------------------------|
| `DEST_EMAIL_ENABLED`            | Set to `false` to disable email delivery without removing credentials. Default: `true` |
| `DEST_EMAIL_HOST`               | SMTP server hostname for document delivery.                          |
| `DEST_EMAIL_PORT`               | SMTP port for document delivery (default: `587`).                    |
| `DEST_EMAIL_USERNAME`           | SMTP authentication username for document delivery.                  |
| `DEST_EMAIL_PASSWORD`           | SMTP authentication password for document delivery.                  |
| `DEST_EMAIL_USE_TLS`            | Whether to use TLS for document delivery (default: `True`).          |
| `DEST_EMAIL_SENDER`             | From address for delivered documents (e.g., `"DocuElevate Delivery <docuelevate@example.com>"`). |
| `DEST_EMAIL_DEFAULT_RECIPIENT`  | Fallback recipient email when none is specified for a delivery task.  |

### Notion destinations

Configure [Notion](Notion.md) from **Integrations → Add destination**. Each
connection stores its own encrypted token and settings.
Notion requires a data source or database ID; PDF attachments are optional.
Notion document links default to `PUBLIC_BASE_URL`, with an optional per-connection
HTTPS base URL override.

Evernote is no longer a destination. On upgrade, existing Evernote connections
are switched off and kept, so nothing is lost; the integrations list marks them
as retired. The `EVERNOTE_*` variables are ignored.

### Size policies for personal destinations

In **Integrations → Edit destination**, Email and Notion offer a size policy.
The default is **Stop**. **Send a DocuElevate link instead** requires an HTTPS
server URL and access to the document; it creates no public file share.
**Split the PDF into numbered parts** delivers one email per page or multiple file
blocks on the same Notion page. For email, every
page is checked before the first message is sent. A single page that still
exceeds the limit stops the whole attempt. Non-PDF files cannot be split.
For Notion, **Reduce scan quality** together with **Split** first shrinks the PDF and
splits the smaller copy only when it still exceeds the workspace limit.

Email checks the entire serialized MIME message, including Base64 overhead,
against the lower of the configured limit and SMTP's advertised `SIZE` limit.
The optional limit is entered in MiB in the UI and stored in bytes. `SIZE 0`
means no fixed advertised limit; a missing `SIZE` requires a configured limit
for proactive checking. A server can still reject delivery with SMTP 552.
The policy remains local to this destination and does not shrink other copies.

**Try a smaller PDF without reducing quality** prepares a temporary lossless
copy and uses it only when smaller. Originals and signed PDFs stay unchanged.
**Reduce scan quality when the file is too large** (`shrink_pdf`, default false)
tries lossless optimization first. If the PDF is still too large, a dedicated
[`pdf_tools` worker](DeploymentGuide.md) tries a temporary 150 dpi copy, then
72 dpi, within a single 240-second deadline. Files over four times the target
start at 72 dpi. The copy may lose image detail and digital signatures. Only
the delivery copy changes. If neither copy fits, the delivery fails and you
can choose another mode for this document. Start the worker before enabling
this option. After 30 minutes without a worker the waiting step fails.

Under **Different handling for selected sources**, choose exceptions to the
destination default. Historical documents without trusted source provenance
use the destination default.

Email delivery records accepted, pending, and uncertain parts durably. A
retry skips accepted parts; uncertain outcomes require inspection before any
resend. Apply database migrations before starting updated workers.

### MCP client access

| **Variable**         | **Description** | **Default** |
|----------------------|-----------------|-------------|
| `MCP_REMOTE_ENABLED` | Lets users connect assistants such as Claude and ChatGPT over the [remote MCP server](MCP.md#remote-server-claude-chatgpt) at `/mcp`. Read-only; every user allows each assistant on a consent page. Needs `AUTH_ENABLED=true` and `PUBLIC_BASE_URL` with `https://`. | `false` |

The [local read-only MCP adapter](MCP.md#local-adapter) runs as a separate local process. Configure
`DOCUELEVATE_URL` and `DOCUELEVATE_API_TOKEN` in that process's environment.
Use HTTPS outside localhost and a dedicated, expiring DocuElevate API token.
No additional server-side database or storage credentials are required.

### OneDrive / Microsoft Graph

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `ONEDRIVE_ENABLED`              | Set to `false` to disable OneDrive uploads without removing credentials. Default: `true` |
| `ONEDRIVE_CLIENT_ID`            | Azure AD application client ID                        |
| `ONEDRIVE_CLIENT_SECRET`        | Azure AD application client secret                    |
| `ONEDRIVE_TENANT_ID`            | Azure AD tenant ID: use "common" for personal accounts or your tenant ID for corporate accounts |
| `ONEDRIVE_REFRESH_TOKEN`        | OAuth 2.0 refresh token (required for personal accounts) |
| `ONEDRIVE_FOLDER_PATH`          | Folder path in OneDrive for storing documents         |

For detailed setup instructions, see the [OneDrive Setup Guide](OneDriveSetup.md).

### SharePoint Online

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `SHAREPOINT_CLIENT_ID`          | Azure AD application client ID                        |
| `SHAREPOINT_CLIENT_SECRET`      | Azure AD application client secret                    |
| `SHAREPOINT_TENANT_ID`          | Azure AD tenant ID (use "common" for multi-tenant apps) |
| `SHAREPOINT_REFRESH_TOKEN`      | OAuth 2.0 refresh token                               |
| `SHAREPOINT_SITE_URL`           | SharePoint site URL (e.g. `https://tenant.sharepoint.com/sites/sitename`) |
| `SHAREPOINT_DOCUMENT_LIBRARY`   | Document library name (default: `Documents`)          |
| `SHAREPOINT_FOLDER_PATH`        | Subfolder path inside the document library            |

SharePoint uses the same Microsoft Graph API as OneDrive. See the [OneDrive Setup Guide](OneDriveSetup.md) for Azure AD app registration instructions — the same app registration can be reused for SharePoint with the `Sites.ReadWrite.All` permission.

### Box

People connect their own Box account under **Integrations**. This needs one app that the operator registers at Box.

| **Variable**        | **Description**                                                             |
|---------------------|-----------------------------------------------------------------------------|
| `BOX_CLIENT_ID`     | Client ID of the Box app. Box is offered as a destination once both are set. |
| `BOX_CLIENT_SECRET` | Client secret of the Box app                                                |

For the steps at Box, see the [Box Setup Guide](BoxSetup.md).

### Azure Storage

Azure Storage needs no settings here. Each person enters the access data of a storage account under **Integrations**, see
the [Azure Storage Setup Guide](AzureStorageSetup.md).

### Amazon S3

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `S3_ENABLED`                    | Set to `false` to disable S3 uploads without removing credentials. Default: `true` |
| `AWS_ACCESS_KEY_ID`             | AWS IAM access key ID                                 |
| `AWS_SECRET_ACCESS_KEY`         | AWS IAM secret access key                             |
| `AWS_REGION`                    | AWS region where your S3 bucket is located (default: `us-east-1`) |
| `S3_BUCKET_NAME`                | Name of your S3 bucket                                |
| `S3_FOLDER_PREFIX`              | Optional prefix/folder path for uploaded files        |
| `S3_STORAGE_CLASS`              | Storage class for uploaded objects (default: `STANDARD`) |
| `S3_ACL`                        | Access control for uploaded files (default: `private`) |

For detailed setup instructions, see the [Amazon S3 Setup Guide](AmazonS3Setup.md).

### Secondary S3-compatible destination

The optional secondary destination can copy every globally delivered document to a
separate S3-compatible service (for example, Hetzner Object Storage). It is
disabled by default and is queued independently from the existing AWS S3 upload.
The endpoint is mandatory and must use `https://`; when disabled or incomplete,
no secondary task is queued and the AWS destination is unchanged.

| Setting | Description | Default |
| `S3_SECONDARY_ENABLED` | Enable the independent secondary upload | `false` |
| `S3_SECONDARY_ENDPOINT` | HTTPS S3-compatible endpoint | *(empty)* |
| `S3_SECONDARY_ACCESS_KEY` / `S3_SECONDARY_SECRET_KEY` | Secondary credentials | *(empty)* |
| `S3_SECONDARY_REGION` / `S3_SECONDARY_BUCKET` | Target region and bucket | `us-east-1` / *(empty)* |
| `S3_SECONDARY_PREFIX` | Optional object-key prefix | *(empty)* |
| `S3_SECONDARY_STORAGE_CLASS` / `S3_SECONDARY_ACL` | Optional object metadata | `STANDARD` / *(empty)* |

### iCloud Drive (Apple)

| **Variable**                    | **Description**                                       |
|---------------------------------|-------------------------------------------------------|
| `ICLOUD_ENABLED`                | Set to `false` to disable iCloud uploads without removing credentials. Default: `true` |
| `ICLOUD_USERNAME`               | Apple ID email address                                |
| `ICLOUD_PASSWORD`               | App-specific password (generate at [appleid.apple.com](https://appleid.apple.com/account/manage)) |
| `ICLOUD_FOLDER`                 | Target folder path in iCloud Drive (e.g. `Documents/Uploads`) |
| `ICLOUD_COOKIE_DIRECTORY`       | Optional directory for session cookie persistence (default: `~/.pyicloud`) |

> **Note:** Apple does not provide a public REST API for iCloud Drive. This
> integration uses the [pyicloud](https://github.com/picklepete/pyicloud)
> library which relies on an unofficial, reverse-engineered protocol. Because
> most Apple IDs have two-factor authentication enabled, you **must** generate
> an [app-specific password](https://support.apple.com/en-us/102654) and use
> it as `ICLOUD_PASSWORD`.

### Notification System

| **Variable**                | **Description**                                           |
|----------------------------|----------------------------------------------------------|
| `NOTIFICATION_URLS`        | Comma-separated list of Apprise notification URLs         |
| `NOTIFY_ON_TASK_FAILURE`   | Send notifications on task failures (`True`/`False`)     |
| `NOTIFY_ON_CREDENTIAL_FAILURE` | Send notifications on credential failures (`True`/`False`) |
| `NOTIFY_ON_STARTUP`        | Send notification when system starts (`True`/`False`)    |
| `NOTIFY_ON_DOCUMENT_PROCESSED` | Send in-app and push notifications for each processed document (default `False`). Explicit event subscriptions still work on the chosen channels. Failures still notify. |
| `NOTIFY_ON_SHUTDOWN`       | Send notification when system shuts down (`True`/`False`)|
| `NOTIFY_ON_FILE_PROCESSED` | Send notification when a file is successfully processed (`True`/`False`) |
| `NOTIFY_ON_USER_SIGNUP`    | Send admin notification when a new user signs up (`True`/`False`, default `True`) |
| `SECURITY_ALERTS_ENABLED`  | Warn at once about unusual sign-ins and changed security settings (`True`/`False`, default `False`). See [Sign-in warnings](SignInWarnings.md) |
| `SECURITY_ALERT_FAILED_LOGINS` | Warn from this number of failed sign-ins to one account within 15 minutes on (3 to 100, default `5`) |
| `NOTIFY_ON_PLAN_CHANGE`    | Send admin notification when a user changes their subscription plan (`True`/`False`, default `True`) |
| `NOTIFY_ON_PAYMENT_ISSUE`  | Send admin notification when a payment issue is reported for a user (`True`/`False`, default `True`) |
| `TELEGRAM_ENABLED`         | Enable Telegram bot notifications. | `false` |
| `TELEGRAM_BOT_TOKEN`       | Telegram Bot API token from @BotFather. | *(empty)* |
| `TELEGRAM_CHAT_ID`         | Telegram chat ID to send notifications to. | *(empty)* |

#### User-Event Notifications

DocuElevate sends admin push notifications (via Apprise) and fires outbound webhooks for three
user-lifecycle events:

| Event | Trigger | Notification type |
|-------|---------|-------------------|
| **New signup** | A first-time user logs in and a UserProfile is created | `NOTIFY_ON_USER_SIGNUP` |
| **Plan change** | A user selects a new subscription tier during onboarding, or an admin changes their tier | `NOTIFY_ON_PLAN_CHANGE` |
| **Payment issue** | An admin POSTs to `/api/admin/users/{user_id}/payment-issue` | `NOTIFY_ON_PAYMENT_ISSUE` |

In addition to the Apprise push notification, each event also fires the matching webhook event
(`user.signup`, `user.plan_changed`, `user.payment_issue`) to all active webhook configurations
subscribed to that event, enabling integration with CRM, helpdesk (Jira, Zendesk, etc.), or
payment processors.

For detailed setup instructions, see the [Notifications Setup Guide](NotificationsSetup.md).

#### Per-User Notification System

In addition to the system-level Apprise notifications, DocuElevate includes a **per-user notification system** that gives each user full control over how they are notified about their own document events.

**Notification Dashboard** — available at `/notifications` for every logged-in user. It has three tabs:

| Tab | Description |
|-----|-------------|
| **Inbox** | In-app bell-icon notification feed. Persisted in the database; shows unread count badge in the navigation bar. Users can mark individual items or all items as read. |
| **Targets** | User-defined notification channels: **Email (SMTP)** and **Webhook (HTTP POST)**. Each target can be tested independently from the UI. |
| **Preferences** | Event/channel matrix. Users choose which channels are triggered for each event type. In-app notifications are always enabled. |

**User-centric event types:**

| Event | Description |
|-------|-------------|
| `document.processed` | A document uploaded by the user was successfully processed and uploaded to destinations |
| `document.failed` | A document uploaded by the user failed during processing |

**Email target configuration fields:**

| Field | Description |
|-------|-------------|
| `smtp_host` | SMTP server hostname |
| `smtp_port` | SMTP port (default `587`) |
| `smtp_username` | SMTP login username |
| `smtp_password` | SMTP login password (stored in database, masked in UI) |
| `smtp_use_tls` | Enable STARTTLS (`true`/`false`, default `true`) |
| `sender_email` | From address (defaults to `smtp_username` if omitted) |
| `recipient_email` | Destination address for this target |

**Webhook target configuration fields:**

| Field | Description |
|-------|-------------|
| `url` | HTTP(S) URL to POST the notification payload to |
| `secret` | Optional secret string sent as `X-DocuElevate-Secret` header |

**Webhook payload format:**
```json
{
  "event": "document.processed",
  "title": "Document processed: invoice.pdf",
  "message": "Your document 'invoice.pdf' has been successfully processed and uploaded."
}
```

> **Note:** Own channels (email and webhook) need `FEATURE_NOTIFICATION_CHANNELS=true`, see
> [Optional features](#optional-features). All other settings are stored in the database and managed through the user-facing `/notifications` dashboard.

### Optional features

Some features are rarely needed and are **off on a fresh install** (decided 2026-12-20 after measuring
production use). While a feature is off, its menu entries and links are hidden and its pages and API
routes answer `404 Not Found`. Code and stored data stay, so you can switch a feature on at any time,
with an environment variable or on the settings page (category "Feature Flags").

| **Variable**                   | **What it switches on**                                                                                                   | **Default** |
|--------------------------------|---------------------------------------------------------------------------------------------------------------------------|-------------|
| `FEATURE_DOCUMENT_CHAT`        | The page `/ask`, where people ask questions about their whole archive (`/api/knowledge/chat`, `/api/knowledge/research/…`). Needs `ENABLE_SEARCH` or `VECTOR_INDEX_ENABLED`; with both, answers are best. Each question costs at least two AI calls with `RAG_CHAT_MODEL`, a question that adds up many documents costs more. Plain search and `/api/knowledge/search` always work. See [Ask your archive](howto/AskYourArchive.md). | `False`     |
| `FEATURE_COMMENTS_ANNOTATIONS` | Comments and annotations on documents (`/files/{id}/annotations`, `/api/files/{id}/comments`, `/api/files/{id}/annotations`). | `False`     |
| `HOME_MODE`                    | For an installation at home. Visitors go straight to the sign-in page, nobody has plan limits, and prices and the legal pages of the hosted service are not shown. Terms and privacy policy stay available while open registration is on. The lite image sets it to `True`. | `False`     |
| `FEATURE_SHARING`              | Named shares, public links and their information and download APIs. Disabling hides existing links without revoking them. Unexpired links can work again when enabled. Tribe transfers stay available. | `False`     |
| `FEATURE_DOCUMENT_MAIL`        | [Send a document by e-mail](howto/SendDocuments.md) from its page, through the person's own mail account or the mail server of this installation (`EMAIL_HOST`). | `False`     |
| `FEATURE_EMERGENCY_FOLDER`     | The [emergency folder](howto/EmergencyFolder.md) (`/account/emergency-folder`): trusted people may open chosen documents after a waiting period. On by default, because nothing is shared or sent until somebody names a person. Does not depend on `FEATURE_SHARING`. While it is off, no folder opens. | `True`      |
| `FEATURE_SAVED_SEARCHES`       | Saved searches on the search page (`/api/saved-searches`).                                                                 | `False`     |
| `FEATURE_GRAPHQL`              | The GraphQL API at `/graphql`. The REST API and the MCP server are not affected.                                          | `False`     |
| `FEATURE_USER_PIPELINES`       | Every user may edit pipelines, classification rules and routing rules and start Dropbox bulk imports. When off, only administrators can (the pipeline page is listed in the admin area); reading and processing are not affected. | `False`     |
| `FEATURE_NOTIFICATION_CHANNELS` | Own notification channels per person (email or webhook) on `/notifications` and `/api/user-notifications/targets`, including the single mails about deadlines and receipt months that go to them. While it is off, stored channels are kept but nothing is sent to them. The inbox, push messages and the daily mail are not affected. | `False`     |
| `FEATURE_TAX_AND_DEADLINES`    | The tax folder (`/tax`), upcoming deadlines (`/upcoming`) and calendar feed (`/account/calendar`) pages and their menu entries. The same switch turns on the questions about [regular mail that does not arrive](howto/RegularMail.md). The other API routes, the `.ics` feed and stored data are not affected. | `False`     |

For a new switch, declare a boolean `feature_example` in `app/config.py` and register its metadata
in `app/utils/settings_service.py`. Use `enabled=feature_switch("example")` for menus and
`{% if feature_enabled("example") %}…{% endif %}` for links. Mount each affected router with
`dependencies=[Depends(require_feature("example"))]`, including any separately registered public
routers. Keep all authentication and ownership checks. Test both states with the same client.

Outgoing webhooks, automation hooks, automatic translation and per-document notifications have their
own switches (`WEBHOOK_ENABLED`, `AUTOMATION_HOOKS_ENABLED`, `AUTO_TRANSLATE_ENABLED`,
`NOTIFY_ON_DOCUMENT_PROCESSED`); they are off by default too.

Every feature also needs an entry in `FEATURES` in `app/utils/feature_usage.py`: since when it exists, which
table proves that a person used it, and its switch. The table **Which features are used** on the statistics page is built
from it, and `tests/test_feature_usage.py` fails when a `feature_…` switch is missing there.

For developers: use `require_feature("<name>")` and `feature_enabled("<name>")` from
`app/utils/features.py`, and `feature_switch("<name>")` for menu entries.

### Webhooks

Webhooks notify external systems via HTTP POST when document events occur.
Configurations are stored in the database and managed through the API (see [API docs](API.md#webhooks)).

| **Variable**        | **Description**                                                  | **Default** |
|---------------------|------------------------------------------------------------------|-------------|
| `WEBHOOK_ENABLED`   | Enable outgoing webhooks: delivery, the `/api/webhooks/` configuration API and the admin page (`True`/`False`). The inbound pipeline trigger is not affected. | `False`     |

Webhook URLs, secrets, and subscribed events are configured per-webhook via the `/api/webhooks/` endpoints (admin access required). Each delivery includes a versioned payload envelope, event/version headers, an optional HMAC-SHA256 signature for verification, and is retried with exponential backoff on failure. Admins can inspect supported event names and sample payload envelopes at `/api/webhooks/event-catalog/`.

### Automation Hooks (Zapier / Make.com)

Automation hooks enable integration with external automation platforms such as
[Zapier](https://zapier.com) and [Make.com](https://make.com) (formerly Integromat).

| **Variable**               | **Description**                                                                                | **Default** |
|----------------------------|------------------------------------------------------------------------------------------------|-------------|
| `AUTOMATION_HOOKS_ENABLED` | Enable Zapier / Make.com subscriptions and delivery. While disabled the `/api/automation` endpoints return 404, including the upload action. | `False`     |

When enabled, external platforms can:

- **Subscribe** to DocuElevate events via `POST /api/automation/hooks/subscribe` (outgoing triggers)
- **Send documents** to DocuElevate via `POST /api/automation/actions/upload` (incoming actions)
- **Discover fields** via `GET /api/automation/triggers/sample/{event}` (Zapier field mapping)

Automation hooks share the same event types as webhooks (`document.uploaded`, `document.processed`,
`document.failed`, `user.signup`, `user.plan_changed`, `user.payment_issue`) and use a flat
Zapier-compatible JSON payload format.  See the [API docs](API.md#automation-zapier--makecom) for
endpoint details and payload examples.

### Backup & Restore

DocuElevate automatically backs up the database on a scheduled basis.
Backups are managed from the **Admin → Backup & Restore** dashboard.

Supported database backends: **SQLite** (`.db.gz`), **PostgreSQL** (`.pgsql.gz`), **MySQL / MariaDB** (`.mysql.gz`).
For PostgreSQL and MySQL backups the respective CLI client (`pg_dump` / `psql` or `mysqldump` / `mysql`) must be installed on the Celery worker host.
See the [Database Configuration Guide](DatabaseConfiguration.md#backup-procedures) for setup details.

| **Variable**                   | **Description**                                                                               | **Default**         |
|--------------------------------|-----------------------------------------------------------------------------------------------|---------------------|
| `BACKUP_ENABLED`               | Enable or disable automatic scheduled backups (`True`/`False`).                              | `True`              |
| `BACKUP_RESTORE_VERIFICATION_ENABLED` | Prove that backups restore. SQLite archives are replayed into a temporary file after each backup. PostgreSQL archives are restored every Sunday 05:15 UTC into a throw-away database on `BACKUP_RESTORE_VERIFICATION_POSTGRES_URL`. MySQL is not supported. Results appear on the backup dashboard and in `GET /api/backup/storage`. | `False` |
| `BACKUP_RESTORE_VERIFICATION_POSTGRES_URL` | Separate PostgreSQL server for restore checks, e.g. `postgresql://verify:secret@restore-check-db:5432/postgres`. The user needs `CREATEDB`. Each run creates `docuelevate_restore_verify_<random>`, replays the dump without owner/privilege statements, checks tables and the Alembic revision, and drops it. Verification refuses to run when host and port match `DATABASE_URL`. Give the server enough disk for one restored copy of the database. | *(empty)* |
| `BACKUP_RESTORE_VERIFICATION_TIMEOUT_SECONDS` | Maximum duration of one PostgreSQL restore check. | `7200` |
| `BACKUP_DIR`                   | Filesystem path where local backup archives are stored. Defaults to `<WORKDIR>/backups`.     | *(workdir/backups)* |
| `BACKUP_REMOTE_DESTINATION`    | Storage provider to copy backups to. Options: `s3`, `dropbox`, `google_drive`, `onedrive`, `nextcloud`, `webdav`, `ftp`, `sftp`, `email`. Leave empty for local-only storage. | *(empty)*           |
| `BACKUP_REMOTE_FOLDER`         | Sub-folder / key prefix used when uploading to the remote destination.                       | `backups`           |
| `BACKUP_REMOTE_TIERS`          | Comma-separated tiers uploaded to the remote destination (`hourly`, `daily`, `weekly`). Tiers left out stay local only, and their existing remote copies are pruned on the next run. Example for a lean offsite copy: `daily,weekly`. | `hourly,daily,weekly` |
| `BACKUP_REMOTE_RETAIN_HOURLY`  | Remote hourly copies to keep. `0` uses `BACKUP_RETAIN_HOURLY`.                               | `0`                 |
| `BACKUP_REMOTE_RETAIN_DAILY`   | Remote daily copies to keep. `0` uses `BACKUP_RETAIN_DAILY`.                                 | `0`                 |
| `BACKUP_REMOTE_RETAIN_WEEKLY`  | Remote weekly copies to keep. `0` uses `BACKUP_RETAIN_WEEKLY`.                               | `0`                 |
| `BACKUP_RETAIN_HOURLY`         | Number of hourly snapshots to keep (1 per hour = 96 covers 4 days).                         | `96`                |
| `BACKUP_RETAIN_DAILY`          | Number of daily snapshots to keep (21 = 3 weeks).                                           | `21`                |
| `BACKUP_RETAIN_WEEKLY`         | Number of weekly snapshots to keep (13 ≈ 3 months).                                         | `13`                |
| `BACKUP_ADAPTIVE_CLEANUP_ENABLED` | Reclaim oldest redundant local snapshots before a dump when capacity is low; always preserves the newest local snapshot per tier. | `True` |
| `BACKUP_MIN_FREE_BYTES`        | Free-space reserve on the backup filesystem. `0` automatically reserves 10%, capped at 1 GiB. | `0` |
| `BACKUP_MAX_LOCAL_BYTES`       | Local-backup byte budget. `0` automatically limits backups to 25% of the filesystem.         | `0` |

#### External copies of new originals

A file backup usually runs once per night, so a storage failure can cost a day of new documents. With this switch every
new original is copied to S3-compatible storage about a minute after it arrived. It is off by default.

| **Variable** | **Description** | **Default** |
|---|---|---|
| `ORIGINAL_COPY_DESTINATION` | `s3` uses `AWS_*` and `S3_BUCKET_NAME`, `s3_secondary` uses `S3_SECONDARY_*`. The destination does not have to be enabled for deliveries. Empty: off. | *(empty)* |
| `ORIGINAL_COPY_FOLDER` | Folder in the bucket. Below it the copies keep their path in `WORKDIR`. | `docuelevate-originals` |

- Switching it on also copies the documents of the last seven days. Older ones belong in the regular file backup.
- After an outage the waiting documents are caught up. If one waits for more than an hour, the worker logs an error, and
  **Admin → Backup** shows a warning.
- The copy stays as long as the document, also while it is in the trash. When the document or the account is deleted for
  good, the copy goes within minutes, even if the switch is off by then. Keep the credentials until **Admin → Backup**
  shows no copies any more.
- DocuElevate does not encrypt the files itself. Use a private bucket whose provider encrypts stored data.
- The service appears on the page "Data processors" while the switch is on.
- Do not deliver documents into the same folder.
- Check the bucket for lifecycle rules. A rule that moves files to an archive class such as Glacier makes
  `restore-originals` fail until the files are requested back.
- The worker with the queue `upload_maintenance` needs `WORKDIR` and the credentials.

To get missing originals back, see [`restore-originals`](CLIGuide.md#restore-originals-fetch-missing-originals-from-their-external-copies).

**Retention schedule:**

| Tier    | Frequency        | Default retention | Coverage     |
|---------|------------------|-------------------|--------------|
| Hourly  | Every hour       | 96 snapshots      | ~4 days      |
| Daily   | Daily at 02:30 UTC | 21 snapshots      | ~3 weeks     |
| Weekly  | Sundays at 03:10 UTC | 13 snapshots      | ~3 months    |

If the worker is stopped in the middle of a daily or weekly backup, for example by an update, the next hourly run at least two hours after the planned start makes that backup instead. A backup that failed with an error is not repeated this way; the dashboard shows the error.

Archives beyond the retention window are automatically pruned after each new backup. The **Clean Up** button on the dashboard applies retention immediately. Remote copies follow the same retention count when their provider supports confirmed deletion. If deletion is unsupported or fails, DocuElevate preserves the recovery record instead of silently orphaning the remote archive.

> **Note:** Backup and restore is currently supported only for SQLite databases.

### Uptime Kuma

| **Variable**                | **Description**                                                |
|-----------------------------|----------------------------------------------------------------|
| `UPTIME_KUMA_URL`           | Uptime Kuma push URL for monitoring the application's health.   |
| `UPTIME_KUMA_PING_INTERVAL` | How often to ping Uptime Kuma in minutes (default: `5`).       |

### UI / Appearance

DocuElevate supports a **dark mode** toggle in the navbar. Users can switch between light and dark themes at any time; their choice is stored in `localStorage` and persists across page reloads in the same browser.

Administrators can set the **site-wide default** colour scheme that is applied when a user has not yet made a personal choice:

| **Variable**               | **Description**                                                                                                                                  | **Default** |
|----------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------|-------------|
| `UI_DEFAULT_COLOR_SCHEME`  | Default colour scheme for all users. Options: `system` (follow OS preference), `light`, `dark`. Users can always override with the navbar toggle. | `system`    |
| `UI_THEME`                 | Default look for all users. Options: `docuelevate` (the look of docuelevate.org: brand blue, white paper cards on light blue, paper-cut pictures), `calm` (petrol, quiet), `paper` (warm, serif headings), `precision` (cool, compact), `classic` (the look before themes). Users can pick another theme under Account > Profile. Unknown values fall back to `docuelevate`. | `docuelevate` |
| `UI_INTERFACE_MODE`        | Which web interface accounts get: `off` (classic only), `optional` (classic by default, accounts may switch to the new one under Account > Profile), `default_new` (new by default, accounts may switch back). Unknown values count as `off`. `off` in the environment wins over a value saved in the settings. See [New interface](NewInterface.md). | `default_new` |

**How it works:**

1. On page load an inline script checks the user's `localStorage` preference first.
2. If no stored preference exists, the server-supplied `UI_DEFAULT_COLOR_SCHEME` is used.
3. When the value is `system` (the default), the OS-level `prefers-color-scheme` media query is respected.
4. Clicking the 🌙 / ☀️ toggle in the navbar saves the new preference to `localStorage` immediately.

**Own logo, colours and font:** set them under Administration → Logo and colours, see [Your own look](howto/Branding.md).

**Themes:** `UI_THEME` sets colours, fonts and corner radius for the whole interface. Each theme has a light and a
dark variant, so it combines with `UI_DEFAULT_COLOR_SCHEME`. Signed-in users pick design and colour mode under
Account > Profile > Appearance; both are saved to their profile (`preferred_design`, `preferred_theme`) and win
over the server defaults. Visitors and single-user setups without login keep their choice in `localStorage`. Fonts are served from `/static/fonts`, so no request goes to
Google Fonts and the default Content-Security-Policy keeps working. To add a theme, see the comment at the top
of `frontend/themes.css`. The pictures on the start page, the login page and empty pages belong to the `docuelevate`
theme only; every other theme shows an icon or nothing instead.

**WCAG AA compliance:** All dark-mode colour pairs have been chosen with a minimum 4.5:1 contrast ratio for normal text and 3:1 for large text.

**Example:**

```dotenv
# Force dark mode for all users by default
UI_DEFAULT_COLOR_SCHEME=dark
```

### Support / Help Center – Zammad Integration

The Help Center page (`/help`) can optionally integrate with a [Zammad](https://zammad.com/) instance to offer live chat and a ticket-creation form directly within DocuElevate.

| **Variable**            | **Description**                                                                                       | **Default** |
|-------------------------|-------------------------------------------------------------------------------------------------------|-------------|
| `ZAMMAD_URL`            | Base URL of your Zammad instance (e.g. `https://zammad.example.com`). Required for chat and form.     | *(unset)*   |
| `ZAMMAD_CHAT_ENABLED`   | Show a Zammad live-chat widget on the Help Center page.                                               | `false`     |
| `ZAMMAD_CHAT_ID`        | Zammad chat topic ID (see *Channels → Chat → Topics* in Zammad admin).                               | `1`         |
| `ZAMMAD_FORM_ENABLED`   | Show a "Submit a Ticket" feedback form on the Help Center page.                                       | `false`     |
| `SUPPORT_EMAIL`         | Support e-mail address displayed on the Help Center page.                                             | *(unset)*   |

**Example:**

```dotenv
ZAMMAD_URL=https://zammad.example.com
ZAMMAD_CHAT_ENABLED=true
ZAMMAD_CHAT_ID=1
ZAMMAD_FORM_ENABLED=true
SUPPORT_EMAIL=support@example.com
```

> **Note:** The live-chat widget requires at least one Zammad agent to be online. If no agent is available, the widget will not appear. Enable Zammad's debug mode (`debug: true`) for troubleshooting.

#### Automatic User Context (Auto-Fill)

When a user is logged in, DocuElevate automatically passes their identity to the Zammad widgets:

- **Ticket form:** The user's **name** and **email** are pre-filled in the form fields. A *DocuElevate User Context* block containing the user's name, email, and username is appended to the ticket body so the support agent can immediately identify the requester.
- **Live chat:** The user's **name** and **email** are passed to the Zammad chat widget constructor. Depending on your Zammad version, the agent may see this information in the chat session details.

No additional configuration is required — the auto-fill uses the authenticated session data (OAuth, local login, or admin credentials). Anonymous visitors see the standard Zammad widgets without pre-filled data.

## Observability – Sentry

DocuElevate integrates with [Sentry](https://sentry.io) for real-time error tracking and performance monitoring.  See [SentrySetup.md](./SentrySetup.md) for a full setup guide.

### Server-side (Python SDK)

| Variable | Description | Default |
|---|---|---|
| `SENTRY_DSN` | Sentry DSN URL.  When set, error reporting and performance tracing are enabled automatically.  Leave blank to disable. | *(unset)* |
| `SENTRY_ENVIRONMENT` | Environment label attached to every Sentry event (`development`, `staging`, `production`, …). | `production` |
| `SENTRY_TRACES_SAMPLE_RATE` | Fraction of requests captured for performance tracing (0.0 – 1.0).  `0.0` disables tracing entirely. | `0.1` |
| `SENTRY_PROFILES_SAMPLE_RATE` | Fraction of profiled transactions sent to Sentry (0.0 – 1.0).  Only active when traces > 0. | `0.0` |
| `SENTRY_SEND_DEFAULT_PII` | Attach PII (IP addresses, user agents) to Sentry events.  Disabled by default for GDPR/CCPA compliance. | `false` |

### Browser SDK (JavaScript)

The Sentry Browser SDK is loaded automatically on every rendered page when `SENTRY_DSN` is set.  The same DSN is used for both server and browser — the DSN is a *public* key in Sentry's security model and is intentionally embedded in client-side code.

| Variable | Description | Default |
|---|---|---|
| `SENTRY_JS_TRACES_SAMPLE_RATE` | Fraction of browser page-loads captured for client-side performance tracing (0.0 – 1.0). | `0.0` |
| `SENTRY_JS_REPLAY_SESSION_SAMPLE_RATE` | Fraction of sessions recorded by [Sentry Session Replay](https://docs.sentry.io/product/session-replay/) (0.0 – 1.0). | `0.0` |
| `SENTRY_JS_REPLAY_ON_ERROR_SAMPLE_RATE` | Fraction of error sessions captured with session replay context (0.0 – 1.0). | `0.1` |

```bash
# Minimal example (server + browser)
SENTRY_DSN=https://<key>@o<org>.ingest.sentry.io/<project>
SENTRY_ENVIRONMENT=production

# Optional server-side tuning
SENTRY_TRACES_SAMPLE_RATE=0.1
SENTRY_PROFILES_SAMPLE_RATE=0.0
SENTRY_SEND_DEFAULT_PII=false

# Optional browser-side tuning
SENTRY_JS_TRACES_SAMPLE_RATE=0.1
SENTRY_JS_REPLAY_SESSION_SAMPLE_RATE=0.0
SENTRY_JS_REPLAY_ON_ERROR_SAMPLE_RATE=0.1
```

> **Note:** Sentry is completely opt-in — if `SENTRY_DSN` is not set, neither SDK is initialised and no data leaves your infrastructure.

## Public Demo Mode

| Variable | Description | Default |
|---|---|---|
| `DEMO_MODE` | Run the instance as a public demo (#1534). `/demo` offers a "Start demo" button that creates a throwaway account for 60 minutes. The visitor can replay three prepared sample stacks, but cannot upload, add destinations, sources, AI keys or API tokens. Accounts and their files are deleted after they expire, and a nightly task wipes everything left. | `False` |

Use it only on a separate instance with its own database and without real credentials. See the Deployment Guide for the setup. The sample letters are synthetic and are generated by `scripts/demo/generate_stacks.py`.

## Duplicate Document Detection

DocuElevate detects and flags documents that share the same content, even if they arrive as separate uploads.

### Exact Duplicate Detection (SHA-256)

When `ENABLE_DEDUPLICATION=True` (the default), each new document is hashed with SHA-256 before processing begins. If the hash matches an existing file record the upload is rejected immediately — no processing task is created, and the temporary file is removed from disk. The `/api/ui-upload` response returns `"status": "duplicate"` together with a `duplicate_of` object that identifies the original file.

If the same file somehow reaches the Celery worker (e.g. via a watch-folder ingest) it is still caught there and stored as a duplicate (`is_duplicate=True`, `duplicate_of_id=<original_id>`) with no further processing.

| Variable | Description | Default |
|---|---|---|
| `ENABLE_DEDUPLICATION` | Hash-based exact duplicate detection on ingest. | `True` |
| `SHOW_DEDUPLICATION_STEP` | Show the "Check for Duplicates" step in the processing timeline UI. | `True` |

When the upload is an exact duplicate the `/api/ui-upload` response looks like:

```json
{
  "status": "duplicate",
  "original_filename": "invoice.pdf",
  "stored_filename": "abc-123.pdf",
  "duplicate_of": {
    "duplicate_type": "exact",
    "original_file_id": 42,
    "original_filename": "invoice.pdf",
    "message": "This file is an exact duplicate of an already-processed document. It has not been queued for processing again."
  }
}
```

### Near-Duplicate Detection (Content Similarity)

Near-duplicate detection catches documents that contain the **same content but carry different SHA-256 hashes** — for example, the same letter scanned twice on different days.

After OCR processes a document, its extracted text is converted to a vector embedding using the configured AI provider. The cosine similarity between two documents' embeddings reflects how semantically similar their content is.

| Variable | Description | Default |
|---|---|---|
| `NEAR_DUPLICATE_THRESHOLD` | Minimum cosine similarity (0–1) for two documents to be considered near-duplicates. `0.85` means ≥ 85 % semantic overlap. | `0.85` |
| `EMBEDDING_MODEL` | Model name for generating text embeddings via the OpenAI-compatible API.  Must be supported by the endpoint configured with `OPENAI_BASE_URL`. | `text-embedding-3-small` |
| `EMBEDDING_PROVIDER` | `api` calls the OpenAI-compatible endpoint with `EMBEDDING_MODEL`. `local` computes embeddings on this server's CPU with a small pinned model, so no text leaves the machine. Needs `onnxruntime` (in the lite image, or `requirements-local-ai.txt`). Switching re-embeds all documents in the background. See [Local embeddings](SingleContainer.md#local-embeddings-on-the-cpu). | `api` |
| `LOCAL_EMBEDDING_MODEL` | Local model; only pinned models with fixed revision and checksums. | `multilingual-e5-small` |
| `LOCAL_EMBEDDING_DIR` | Where the local model files are stored. Put them there yourself to run offline. | `<workdir>/models/embeddings` |
| `LOCAL_EMBEDDING_THREADS` | CPU threads for local embeddings and the `rapidocr` engine; `0` lets onnxruntime decide. | `0` |
| `LOCAL_NEAR_DUPLICATE_THRESHOLD` | Near-duplicate threshold used instead of `NEAR_DUPLICATE_THRESHOLD` with local embeddings; the local model needs a stricter value. | `0.95` |
| `EMBEDDING_MAX_TOKENS` | Maximum tokens to send to the embedding model.  Text is truncated to approximately this many tokens before calling the API.  Set below the model's context window (e.g. 8 000 for an 8 192-token model). | `8000` |

Near-duplicate detection:
- Embeddings are computed **automatically during document ingestion** as a processing step ("Compute Embedding").
- A periodic **backfill task** (every 5 minutes) picks up any files that were processed before the embedding pipeline was enabled.
- The **Similarity dashboard** (`/admin/similarity`, admins only; the old address `/similarity` redirects there) shows all pairs of documents above the threshold, ranked by score.
- The **Duplicates** management page (`/duplicates` → "Near-Duplicate Finder" tab) allows per-file lookup.
- Debug endpoints are available to inspect embedding status and trigger recomputation (see API docs).
- Documents without OCR text cannot be compared and are excluded from results.

A score of **≥ 0.90** reliably identifies the same document scanned twice. A score of **0.70–0.90** suggests partial content overlap. Adjust `NEAR_DUPLICATE_THRESHOLD` to tune sensitivity.

## Time Stamps for New Originals

With this switch the unchanged original of every new document gets a time stamp (RFC 3161) shortly after it arrived.
What the stamp proves, what it does not prove, and how others check it is explained in
[Prove That an Original Was Not Changed](howto/ArrivalTimeStamps.md).

| **Variable** | **Description** | **Default** |
|---|---|---|
| `ARRIVAL_STAMP_ENABLED` | Give new originals a time stamp. | `false` |
| `ARRIVAL_STAMP_ARCHIVE_ENABLED` | Also stamp the originals from before the switch. | `false` |
| `ARRIVAL_STAMP_RENEWAL_ENABLED` | Renew time stamps one year before their certificates run out. | `false` |
| `ARRIVAL_STAMP_URL` | Address of the time stamping service (RFC 3161, SHA-256, no sign-in). | `http://timestamp.sectigo.com/qualified` |
| `ARRIVAL_STAMP_PER_RUN` | Time stamps per run, 1 to 50. A run starts every 5 seconds. | `1` |

- Only the SHA-256 checksum of the file is sent. The service sees the address of your server and the time, not the
  document, its name or its owner. It appears on the page "Data processors" while the switch is on.
- The file is never changed. A PDF that is already signed keeps its signature.
- Every version that a person changes gets a stamp of its own, on a small record of what was done
  ([how it works](howto/ArrivalTimeStamps.md#check-it)). It is as urgent as a new original and has no time
  limit after an outage. A version that DocuElevate made in a later run of its own only gets the turns that nothing new
  needs, and only within two days.
- The answer is checked before it is stored: the signature of the service, the checksum and the request number. That is
  why a plain `http` address is fine.
- DocuElevate looks up in the trusted lists of the EU whether the service is qualified and shows the result. The default
  service is operated by Sectigo (Europe) SL in Spain and was listed as qualified on 2026-12-29. It is free, needs no
  account and asks for 15 seconds between two requests, which allows about 4,000 documents a day.
- Everything new skips the queue. New and replaced originals alternate with the filed copies of documents that are being
  processed or were changed ([PDF/A](#file-documents-as-pdfa)).
- Switching it on also stamps the documents of the last two days. Older ones are left alone, unless
  `ARRIVAL_STAMP_ARCHIVE_ENABLED` is on. Then they get every turn that nothing new needs, newest first, up to about 4,000
  a day. Their stamps prove that they are unchanged since the day of the stamp, not since they arrived. Documents in the
  trash are left out. This needs Redis.
- After an outage of up to two days the waiting documents are caught up, newest first. The time in the stamp is always
  the time of the stamp, never the time of arrival. If a document waits for more than six hours, the worker logs an error.
- The worker with the queue `upload_maintenance` needs `WORKDIR` and access to the service and to the lists
  (`ec.europa.eu` and the addresses named there).

### Renewing time stamps

The certificate behind a time stamp runs out after some years, for the default service in August 2034. A stamp that was
not renewed before then proves nothing any more. The backup page (`/admin/backup`) shows the date of the first one.

- From one year before, `ARRIVAL_STAMP_RENEWAL_ENABLED` renews the stamps once a day. One new stamp covers up to 20,000
  old ones, so a whole archive needs one or two requests. The documents and the old stamps are not touched.
- With the switch off, DocuElevate only counts. The backup page and the worker log warn one year ahead.
- [`docuelevate renew-stamps`](CLIGuide.md#renew-stamps-renew-time-stamps-before-they-run-out) shows what is due and sends
  nothing. With `--apply` it renews right away, also while the switch is off.
- First, the lists of revoked certificates are fetched from the addresses in the certificates and kept (for the default
  service `crl.sectigo.com`). If that fails, DocuElevate tries again every day, and renews without them only in the last
  half year. Certificates that name only an OCSP address are renewed without such a list.
- A new stamp has to last at least half a year longer than the old ones. Otherwise it is thrown away and the log says so.
  Then the service has no newer certificate yet, or you need another `ARRIVAL_STAMP_URL`.
- The worker with the queue `knowledge_research` does this. It needs access to the service and to the lists.

The older setting `PDFA_TIMESTAMP_ENABLED` below stamps the PDF/A copies after processing. It does not check the answer.

## Ask Before a Duplicate Is Filed

| **Variable** | **Description** | **Default** |
|---|---|---|
| `DUPLICATE_CHECK_ENABLED` | Ask before a document is filed whose content is in the archive already. | `false` |
| `DUPLICATE_CHECK_PERCENT` | Ask from this certainty on, in percent (50 to 99). | `80` |

The new document waits, unfiled and undelivered, until its owner answers. Turning the switch off stops new questions. What
waits already keeps its question. After the switch is turned on, a task reads the existing archive in the background every
15 minutes until it is through. It needs no AI. See [Documents you already have](howto/DuplicateDocuments.md).

## Hint Whether Paper Has to Be Kept

| **Variable** | **Description** | **Default** |
|---|---|---|
| `PAPER_KEEP_HINT_ENABLED` | Say at a letter whether its paper has to be kept, until when at least, or whether the file is enough. | `false` |

Check the [table of rules and sources](howto/PaperOriginals.md#does-the-paper-have-to-be-kept) before you switch it on.
The hint uses no AI and never changes a document. It says that the file is enough only for a few everyday papers with a
qualified time stamp, so `ARRIVAL_STAMP_ENABLED` has to be on for that. The numbers on paper work without it.

## File Documents as PDF/A

| **Variable** | **Description** | **Default** |
|---|---|---|
| `ARCHIVE_PDF_ENABLED` | File documents as PDF/A-2b instead of an ordinary PDF. | `false` |

With this switch, the copy that goes to the destinations is itself PDF/A, the format for long-term storage. There is no
second file. The stored original is not touched. With `ARRIVAL_STAMP_ENABLED`, the filed copy also gets a time stamp
inside, which PDF programs such as Adobe Acrobat show.

- DocuElevate first adds only the formal parts of PDF/A and leaves the text and the pictures alone. If a standard font
  such as Helvetica is missing in the file, it adds a free font with the same widths. It removes slide show effects and
  private notes of the program that made the file. Only if that is not enough, OCRmyPDF and Ghostscript write the PDF
  anew.
- Afterwards DocuElevate compares both files: the number of pages, the look of every page, and the words and spaces that
  two PDF programs copy from it. If anything differs, the document is filed as an ordinary PDF.
- The built-in check for PDF/A cannot judge every part of a PDF, for example spot colours. DocuElevate accepts such a
  file only when Ghostscript wrote it as PDF/A and the check finds no violation. To be certain about a single file, use
  veraPDF.
- Signed PDFs, encrypted PDFs, forms to fill in, and files above 200 MB or 500 pages stay as they are.
- If the service does not answer, or has no free turn within 30 seconds, for example during a large upload, the PDF/A is
  filed without a stamp inside. The original still gets its own time stamp later.
- A document that is made smaller or cut into parts for a destination loses the stamp inside, because it is a different
  file then.

The step "archive_pdf" in the processing history says what happened. Documents from before the switch keep their copies
until they are processed again. A copy that needs Ghostscript can be larger, because missing fonts are added.

Do not switch on `ENABLE_PDFA_CONVERSION` below as well: it writes additional copies and does not compare the text.

## PDF/A Archival Conversion

DocuElevate can optionally generate **PDF/A** archival copies of both the
original ingested file and the processed file.  PDF/A copies are saved as
parallel variants alongside the standard files—they do **not** replace the
originals.  This provides better legal coverage by producing time-stamped,
self-contained archival documents suitable for long-term storage and
compliance.

The conversion uses **ocrmypdf** (backed by Ghostscript), which is already
bundled in the Docker images.

> **Note:** PDF/A conversion may alter font rendering, especially for OCR text
> overlays produced by Microsoft Azure Document Intelligence.  This is expected
> and is why PDF/A copies are kept as parallel variants rather than
> replacements.

| Variable                      | Description                                                                                                       | Default                    |
|-------------------------------|-------------------------------------------------------------------------------------------------------------------|----------------------------|
| `ENABLE_PDFA_CONVERSION`     | Enable PDF/A archival variant generation for both original and processed files.                                     | `false`                    |
| `SCAN_ARCHIVE_ENABLED`       | Save an independent, locally verified PDF/A-2u copy during Tesseract OCR. Requires veraPDF on the worker.           | `false`                    |
| `SCAN_ARCHIVE_AI_CORRECTION_ENABLED` | Allow one extra AI request for an eligible Tesseract scan archive. Requires `SCAN_ARCHIVE_ENABLED` and AI consent. | `false` |
| `PDFA_FORMAT`                | PDF/A format variant: `1` (PDF/A-1b), `2` (PDF/A-2b), `3` (PDF/A-3b).                                             | `2`                        |
| `PDFA_UPLOAD_ORIGINAL`       | Upload the original-file PDF/A variant to all configured storage providers.                                        | `false`                    |
| `PDFA_UPLOAD_PROCESSED`      | Upload the processed-file PDF/A variant to all configured storage providers.                                       | `false`                    |
| `PDFA_UPLOAD_FOLDER`         | Subfolder name appended to each provider's folder for PDF/A uploads.                                               | `pdfa`                     |
| `GOOGLE_DRIVE_PDFA_FOLDER_ID`| Google Drive folder ID for PDF/A uploads (uses folder IDs, not paths). Empty = use default folder.                 | *(empty)*                  |
| `PDFA_TIMESTAMP_ENABLED`     | Enable RFC 3161 timestamping of PDF/A files (creates `.tsr` proof-of-existence files).                             | `false`                    |
| `PDFA_TIMESTAMP_URL`         | URL of the RFC 3161 Timestamp Authority.                                                                           | `https://freetsa.org/tsr`  |

### Download a searchable scan archive

The optional scan archive is independent of `ENABLE_PDFA_CONVERSION`, `PDFA_FORMAT`, upload settings and timestamps.
It creates a separate local PDF for the document owner. It never replaces the upload or processed PDF, changes the
text used for indexing or sends a copy to a destination. Additional AI correction is off by default.

1. Install Tesseract and the desired languages, Poppler (`pdftotext`), DejaVu Sans (`fonts-dejavu-core`) and the
   [veraPDF CLI](https://verapdf.org/software/) on each OCR worker. The standard image includes everything except
   veraPDF and its Java runtime. Put the executable named `verapdf` on the worker's `PATH` and check
   `verapdf --version` as the worker user. To build the optional worker from this repository, set
   `APP_IMAGE` to the same full image digest as the API, including the archive migration. The Dockerfile
   adds a digest-pinned validator and checks all three executables. No setting changes at build time.

   ```sh
   docker build -f docker/Dockerfile.scan-archive --build-arg APP_IMAGE="${APP_IMAGE:?}" \
     -t local/archive-worker docker/
   docker run --rm --network none local/archive-worker verapdf --version
   ```

2. Apply the database migration. Use the same private work directory for the worker and API, with hard links
   supported and the same filesystem user able to read owner-only files. Include `tesseract` in `OCR_PROVIDERS`
   and enable `SCAN_ARCHIVE_ENABLED` for the worker. Existing files are unchanged.
3. Process a new image-only PDF. On its summary page, the owner can select **Download PDF/A-2u scan**
   after verification. The endpoint is `GET /api/files/{id}/download?version=scan-archive`. Shares and administrators
   of other accounts cannot download it. Assigned archives require the same signed-in account even in single-user
   mode. Unassigned scans remain accessible in single-user mode, including offline installations without logins.
   Enable multi-user mode before giving several people access to the instance. The first verified copy stays under
   `WORKDIR/pdfa/scan-2u/` across retries.

The archive uses the 300 dpi RGB pages seen by Tesseract before downstream rotation and metadata extraction.
Its invisible Unicode layer records explicit spaces. The writer positions groups of words using their OCR boxes.
Close or overlapping words stay together so readers can preserve spaces. Selection boundaries and column order
can still vary across viewers, especially for skewed lines. If multiple providers already produced a permitted AI merge,
the archive can reuse an aligned correction such as `rnit` to `mit`. The overlay never paints visible glyphs.
This raster copy does not preserve the source's signatures, interactive elements or vector objects.

To request corrections for a single Tesseract result, also enable `SCAN_ARCHIVE_AI_CORRECTION_ENABLED`.
This can send document text to the configured AI provider and incur costs. Account, source and Tribe consent
apply. The worker skips unowned scans and documents awaiting assignment. It submits at most 200 complete
numbered lines within a 12,000-character input budget and limits the response to 1,450 tokens. It allows up
to 20 seconds within the archive deadline and reserves 15 seconds for local verification.
The worker accepts only specific OCR letter confusions and spacing changes in common lowercase words.
It rejects the entire proposed line if a change would alter numbers, punctuation, names or word order.
Unsent lines, invalid responses and timeouts keep the original OCR. Corrections affect only the separate
archive. Ordinary processing, search text and the selected AI quality level stay unchanged.

The worker compares all extracted lines, spaces and page breaks with the intended layer using Poppler. It also
requires an affirmative veraPDF report for profile 2u. Validation failure, a missing tool, missing words on any
page, unsupported characters or layout, or a stale working copy prevents publication. The normal workflow continues.
Limits are 40 pages, 32 megapixels per page, 100 MiB each for input, total staged images and output, and 120 seconds
from the start of capture through verification. In the combined scan clean-up and embedding pass
(`OCR_EMBED_TEXT_LAYER=true` with Tesseract), Poppler recovers the existing word positions from the cleaned PDF.
The worker skips the copy if those positions or words cannot be matched. It never repeats OCR to recover them.
Index-only jobs and workflows without local Tesseract skip this copy. Passing the checks does
not certify recognition accuracy, legal suitability or long-term retention.

For plain-text export in the stored OCR reading order, use `pdftotext -raw -enc UTF-8 archive.pdf -`.
The writer preserves literal spaces, hyphens at line breaks and words in vertical margin labels. PDF readers can
still infer a different order when they reconstruct columns from the positions of the words.

### Storage Layout

When enabled, PDF/A copies are stored under `workdir/pdfa/`:

```
workdir/
├── original/          # Immutable copy of ingested file
├── processed/         # Processed file with embedded metadata
├── pdfa/
│   ├── original/      # PDF/A copy of the ingested file
│   │   └── *.pdf.tsr  # RFC 3161 timestamps (when timestamping enabled)
│   └── processed/     # PDF/A copy of the processed file (with -PDFA suffix)
│       └── *.pdf.tsr  # RFC 3161 timestamps (when timestamping enabled)
└── tmp/               # Temporary processing area
```

### Per-Provider Folder Overrides

When uploading PDF/A files to storage providers, DocuElevate appends the
`PDFA_UPLOAD_FOLDER` value as a subfolder to each provider's configured folder.
For example:

| Provider     | Regular Folder              | PDF/A Upload Folder              |
|--------------|-----------------------------|----------------------------------|
| Dropbox      | `/Documents`                | `/Documents/pdfa`                |
| S3           | `docs/uploads/`             | `docs/uploads/pdfa/`             |
| Nextcloud    | `/Files`                    | `/Files/pdfa`                    |
| OneDrive     | `Documents/Uploads`         | `Documents/Uploads/pdfa`         |
| SharePoint   | `Uploads`                   | `Uploads/pdfa`                   |
| Google Drive | *(folder ID)*               | `GOOGLE_DRIVE_PDFA_FOLDER_ID`    |

Set `PDFA_UPLOAD_FOLDER` to an empty string to upload PDF/A files into the
same folder as regular uploads.

### RFC 3161 Timestamping

When `PDFA_TIMESTAMP_ENABLED=true`, each PDF/A file is timestamped using
the configured TSA (default: [FreeTSA](https://freetsa.org)).  This creates
a `.tsr` file alongside each PDF/A file, providing cryptographic proof that
the document existed at a specific point in time.

Requires `openssl` on the PATH (included in Docker images).

**Other TSA options:**
- **GlobalSign** – enterprise, eIDAS qualified
- **DigiStamp** – high assurance, legal
- **IdenTrust** – legal, free with certificate purchase

### Configuration Example

```bash
# Enable PDF/A archival copies
ENABLE_PDFA_CONVERSION=true

# Use PDF/A-2b format (default, recommended for most use cases)
PDFA_FORMAT=2

# Upload both original and processed PDF/A to providers
PDFA_UPLOAD_ORIGINAL=true
PDFA_UPLOAD_PROCESSED=true

# PDF/A files go into a 'pdfa' subfolder on each provider
PDFA_UPLOAD_FOLDER=pdfa

# Enable RFC 3161 timestamping via FreeTSA
PDFA_TIMESTAMP_ENABLED=true
PDFA_TIMESTAMP_URL=https://freetsa.org/tsr
```

## Performance & Caching

DocuElevate automatically optimizes database access and uses Redis as a
caching layer for frequently accessed data.

### Database Indexes

On startup the application creates indexes on columns used for filtering,
sorting, and joining in the file listing and status computation queries:

| Table | Column | Purpose |
|---|---|---|
| `files` | `created_at` | Default sort order |
| `files` | `mime_type` | MIME type filter & dropdown |
| `processing_logs` | `file_id` | Log retrieval by file |
| `processing_logs` | `timestamp` | Log ordering |
| `file_processing_steps` | `status` | Status filter sub-queries |

These indexes are created idempotently on every startup so no manual
migration step is required.

### Redis Query Cache

When Redis is available (configured via `REDIS_URL`), DocuElevate caches
selected query results to avoid redundant database round-trips:

| Cache Key | TTL | Description |
|---|---|---|
| `mime_types` | 120 s | Distinct MIME types shown in the file-list filter dropdown |

The cache is **fail-open**: if Redis is unreachable the application falls
back to querying the database directly with no user-visible impact.

## Configuration Examples

### Minimal Configuration

This is the minimal configuration needed to run DocuElevate with local storage only:

```dotenv
DATABASE_URL=sqlite:///./app/database.db
REDIS_URL=redis://redis:6379/0
WORKDIR=/workdir
GOTENBERG_URL=http://gotenberg:3000
```

### Full Configuration with All Services

```dotenv
# Core settings
DATABASE_URL=sqlite:///./app/database.db
REDIS_URL=redis://redis:6379/0
WORKDIR=/workdir
GOTENBERG_URL=http://gotenberg:3000
EXTERNAL_HOSTNAME=docuelevate.example.com
ALLOW_FILE_DELETE=true

# IMAP settings
IMAP1_HOST=mail.example.com
IMAP1_PORT=993
IMAP1_USERNAME=user@example.com
IMAP1_PASSWORD=password
IMAP1_SSL=true
IMAP1_POLL_INTERVAL_MINUTES=5
IMAP1_DELETE_AFTER_PROCESS=false

# AI services
OPENAI_API_KEY=sk-...
AZURE_DOCUMENT_INTELLIGENCE_KEY=...
AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT=https://...

# Authentication
AUTH_ENABLED=true
SESSION_SECRET=a-very-long-and-secure-random-secret-key-string-for-session-encryption
ADMIN_USERNAME=admin
ADMIN_PASSWORD=your_secure_password
ADMIN_GROUP_NAME=admin
AUTHENTIK_CLIENT_ID=...
AUTHENTIK_CLIENT_SECRET=...
AUTHENTIK_CONFIG_URL=https://auth.example.com/.well-known/openid-configuration
OAUTH_PROVIDER_NAME=Authentik SSO

# Multi-user mode (requires AUTH_ENABLED=true)
MULTI_USER_ENABLED=true
UNOWNED_DOCS_VISIBLE_TO_ALL=false
DEFAULT_DAILY_UPLOAD_LIMIT=0

# Storage services
PAPERLESS_NGX_API_TOKEN=...
PAPERLESS_HOST=https://paperless.example.com

DROPBOX_APP_KEY=...
DROPBOX_APP_SECRET=...
DROPBOX_REFRESH_TOKEN=...
DROPBOX_FOLDER=/Documents/Uploads

NEXTCLOUD_UPLOAD_URL=https://nc.example.com/remote.php/dav/files/username
NEXTCLOUD_USERNAME=username
NEXTCLOUD_PASSWORD=password
NEXTCLOUD_FOLDER=/Documents/Uploads

# Google Drive
GOOGLE_DRIVE_CREDENTIALS_JSON={"type":"service_account","project_id":"..."}
GOOGLE_DRIVE_FOLDER_ID=1a2b3c4d5e6f7g8h9i0j
GOOGLE_DRIVE_DELEGATE_TO=optional-user@example.com
GOOGLE_DRIVE_USE_OAUTH=true
GOOGLE_DRIVE_CLIENT_ID=your_client_id
GOOGLE_DRIVE_CLIENT_SECRET=your_client_secret
GOOGLE_DRIVE_REFRESH_TOKEN=your_refresh_token

# WebDAV
WEBDAV_URL=https://webdav.example.com/path
WEBDAV_USERNAME=username
WEBDAV_PASSWORD=password
WEBDAV_FOLDER=/Documents/Uploads
WEBDAV_VERIFY_SSL=True

# FTP
FTP_HOST=ftp.example.com
FTP_PORT=21
FTP_USERNAME=username
FTP_PASSWORD=password
FTP_FOLDER=/Documents/Uploads
FTP_USE_TLS=True
FTP_ALLOW_PLAINTEXT=True

# SFTP
SFTP_HOST=sftp.example.com
SFTP_PORT=22
SFTP_USERNAME=username
SFTP_PASSWORD=password
SFTP_FOLDER=/Documents/Uploads
# SFTP_PRIVATE_KEY=/path/to/key.pem
# SFTP_PRIVATE_KEY_PASSPHRASE=passphrase

# Email (shared SMTP – password reset & verification)
EMAIL_HOST=smtp.example.com
EMAIL_PORT=587
EMAIL_USERNAME=docuelevate@example.com
EMAIL_PASSWORD=password
EMAIL_USE_TLS=True
EMAIL_SENDER=DocuElevate System <docuelevate@example.com>

# Email Destination (document delivery – separate from shared email above)
DEST_EMAIL_HOST=smtp.example.com
DEST_EMAIL_PORT=587
DEST_EMAIL_USERNAME=docuelevate@example.com
DEST_EMAIL_PASSWORD=password
DEST_EMAIL_USE_TLS=True
DEST_EMAIL_SENDER=DocuElevate Delivery <docuelevate@example.com>
DEST_EMAIL_DEFAULT_RECIPIENT=recipient@example.com

# Notification Settings
# Configure notification services using Apprise URL format
NOTIFICATION_URLS=discord://webhook_id/webhook_token,mailto://user:pass@gmail.com,tgram://bot_token/chat_id
NOTIFY_ON_TASK_FAILURE=True
NOTIFY_ON_CREDENTIAL_FAILURE=True
NOTIFY_ON_STARTUP=True
NOTIFY_ON_SHUTDOWN=False

# OneDrive (Personal Account)
ONEDRIVE_CLIENT_ID=12345678-1234-1234-1234-123456789012
ONEDRIVE_CLIENT_SECRET=your_client_secret
ONEDRIVE_TENANT_ID=common
ONEDRIVE_REFRESH_TOKEN=your_refresh_token
ONEDRIVE_FOLDER_PATH=Documents/Uploads

# SharePoint Online
SHAREPOINT_CLIENT_ID=12345678-1234-1234-1234-123456789012
SHAREPOINT_CLIENT_SECRET=your_client_secret
SHAREPOINT_TENANT_ID=your-tenant-id
SHAREPOINT_REFRESH_TOKEN=your_refresh_token
SHAREPOINT_SITE_URL=https://tenant.sharepoint.com/sites/sitename
SHAREPOINT_DOCUMENT_LIBRARY=Documents
SHAREPOINT_FOLDER_PATH=Uploads

# Amazon S3
AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE
AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
AWS_REGION=us-east-1
S3_BUCKET_NAME=my-document-bucket
S3_FOLDER_PREFIX=documents/uploads/2023/  # Will place files in this subfolder
S3_STORAGE_CLASS=STANDARD
S3_ACL=private

# Uptime Kuma
UPTIME_KUMA_URL=https://kuma.example.com/api/push/abcde12345?status=up
UPTIME_KUMA_PING_INTERVAL=5

# Backup & Restore
BACKUP_ENABLED=True
BACKUP_DIR=/data/backups
BACKUP_REMOTE_DESTINATION=s3         # or dropbox, google_drive, onedrive, nextcloud, webdav, ftp, sftp, email
BACKUP_REMOTE_FOLDER=backups
BACKUP_REMOTE_TIERS=hourly,daily,weekly   # e.g. daily,weekly for a lean offsite copy
BACKUP_REMOTE_RETAIN_DAILY=0        # 0 = same as BACKUP_RETAIN_DAILY
BACKUP_RETAIN_HOURLY=96
BACKUP_RETAIN_DAILY=21
BACKUP_RETAIN_WEEKLY=13
BACKUP_ADAPTIVE_CLEANUP_ENABLED=True
BACKUP_MIN_FREE_BYTES=0             # automatic: 10% reserve, capped at 1 GiB
BACKUP_MAX_LOCAL_BYTES=0            # automatic: 25% local-backup budget
```

For production deployments, mount `BACKUP_DIR` on a dedicated volume and configure a remote destination. Keeping
database archives on the same volume as original and processed documents is supported for small installations, but
it couples database growth to document-ingest capacity. Before every dump DocuElevate applies count retention and the
storage budget; if it cannot preserve both capacity and the newest recovery point in each tier, it skips the dump and
shows an actionable failure in **Administration → Backup Management** instead of filling the volume.

## Selective Service Configuration

You can choose which document storage services to use by only including the relevant environment variables. For example, if you only want to use Dropbox, include only the Dropbox variables and omit the Paperless NGX and Nextcloud variables.

## System Reset / Factory Reset

DocuElevate provides two mechanisms for resetting the system to a clean state.  Both are **disabled by default** and must be explicitly enabled.

### Automatic Reset on Startup

Set `FACTORY_RESET_ON_STARTUP=true` to wipe all user data (database rows and work-files) every time the application starts.  This is useful for demo, testing, or ephemeral environments where you always want a fresh instance.

```dotenv
FACTORY_RESET_ON_STARTUP=true
```

> **Warning:** This destroys all documents, processing history, audit logs, and backups on every restart.  Application settings and configuration are preserved.

### Admin UI Reset Page

Set `ENABLE_FACTORY_RESET=true` to display the **System Reset** page in the admin navigation menu.  From this page, administrators can:

| Action | Confirmation | Description |
|--------|-------------|-------------|
| **Full Reset** | Type `DELETE` | Wipes all database rows and work-files.  The system returns to its initial state. |
| **Reset & Re-import** | Type `REIMPORT` | Copies original files to a `reimport/` folder inside the workdir, wipes everything, then configures the reimport folder as a watch folder so files are automatically re-ingested with the same processing pipeline, rate limits, and backoff strategy as regular uploads. |

```dotenv
ENABLE_FACTORY_RESET=true
```

### API Endpoints

When `ENABLE_FACTORY_RESET=true`, two admin-only API endpoints are available:

- `POST /api/admin/system-reset/full` — body: `{"confirmation": "DELETE"}`
- `POST /api/admin/system-reset/reimport` — body: `{"confirmation": "REIMPORT"}`
- `GET  /api/admin/system-reset/status` — returns current feature-flag state

### What Gets Deleted

| Deleted | Preserved |
|---------|-----------|
| All document records (`files` table) | Application settings (`application_settings` table) |
| Processing logs and steps | User accounts and profiles |
| Audit logs | Subscription plans |
| Backup records | Pipelines and scheduled jobs |
| Original, processed, and temporary files | The workdir directory itself |
| Watch-folder caches and ingestion state | OAuth and integration configuration |

## Configuration File Location

The `.env` file should be placed at the root of the project directory. When using Docker Compose, you can reference it with the `env_file` directive in your `docker-compose.yml`.

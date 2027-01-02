# Troubleshooting Guide

This document provides solutions to common problems encountered when using DocuElevate.

> **Tip:** For configuration-specific issues, see also the [Configuration Troubleshooting](ConfigurationTroubleshooting.md) guide.

## Common Issues

### Application Won't Start

#### Symptoms
- Docker containers exit immediately
- Web interface not accessible
- Error logs show startup failures

#### Possible Solutions
1. **Check environment variables**
   ```bash
   docker compose config
   ```
   Ensure all required variables are set properly in your `.env` file.

2. **Verify permissions**
   ```bash
   ls -la /path/to/workdir
   ```
   Make sure the application has write permissions to the working directory.

3. **Check port availability**
   ```bash
   netstat -tuln | grep 8000
   ```
   Ensure the port isn't already in use by another application.

4. **Check Redis connectivity**
   ```bash
   docker compose logs redis
   ```
   Ensure Redis is running — both the API server and Celery worker depend on it.

5. **Check database migrations**
   ```bash
   docker compose exec api alembic upgrade head
   ```
   Ensure the database schema is up-to-date.

### Dependency Scan Reports Vulnerable `filelock`

Install from the current `requirements.txt`, which pins `filelock==3.20.3` to remain compatible with LiteLLM’s `filelock<4` requirement. This version fixes CVE-2026-22701 and is outside the newer affected ranges: CVE-2026-112940 and CVE-2026-112913 affect versions >=3.20.4 and <=4.2.0 ([GHSA-v4x8-3wr5-3wq8](https://github.com/advisories/GHSA-v4x8-3wr5-3wq8), [GHSA-9vhv-jxww-xfm5](https://github.com/advisories/GHSA-9vhv-jxww-xfm5)), while CVE-2026-112907 affects versions >=3.22.0 and <=4.2.0 ([GHSA-567q-5qvw-pf92](https://github.com/advisories/GHSA-567q-5qvw-pf92)). Revisit this pin when LiteLLM supports a patched 4.2.1+ release. For Docker deployments, rebuild or pull the updated release image and replace both API and worker containers. Verify the installed version with `python -m pip show filelock`; changing the requirements file alone does not update an existing container.

### Document Upload Fails

#### Symptoms
- Error messages during upload
- Files appear to upload but aren't processed
- Browser console errors

#### Possible Solutions
1. **Check file size limits**
   - Default maximum file size is 1 GB (`MAX_UPLOAD_SIZE`)
   - Individual file limit: `MAX_SINGLE_FILE_SIZE` (default: same as `MAX_UPLOAD_SIZE`)
   - If using a reverse proxy, adjust `client_max_body_size` (Nginx) or equivalent

2. **Verify storage space**
   ```bash
   df -h
   ```
   Ensure there's sufficient disk space on the workdir volume.

3. **Check worker process**
   ```bash
   docker compose logs worker
   ```
   Verify the Celery worker is running and processing tasks.

4. **Check upload quota**
   If multi-user mode and subscriptions are enabled, verify the user hasn't exceeded their daily upload limit (`DEFAULT_DAILY_UPLOAD_LIMIT`).

### Database Connection Errors During Processing

#### Symptoms
- Worker logs report `remaining connection slots are reserved`, deadlocks, lock timeouts, or serialization failures.
- A document remains queued or processing instead of being marked failed.

#### Expected behavior and checks
Transient PostgreSQL connection and transaction errors are deferred and retried later without consuming the normal document retry budget. The original task delivery and source file are preserved; deterministic document, credential, and provider errors still use the normal finite retry policy.

1. Check worker and database logs for the SQLSTATE or connection-pool error:
   ```bash
   docker compose logs worker | grep -Ei "connection slots|deadlock|serialization|lock timeout"
   docker compose logs db | tail -n 100
   ```
2. Check PostgreSQL connection usage and idle transactions. Resolve the connection pressure or blocking transaction before forcing a document retry.
3. Do not delete or move the source file while the task is queued for a database retry. Once the database recovers, Celery republishes the original delivery automatically.

### OCR or Text Extraction Issues

#### Symptoms
- Documents upload but text isn't extracted
- Poor quality text extraction
- API errors related to OCR services

#### Possible Solutions
1. **Verify the configured OCR provider**
   Check which provider is set via the `OCR_PROVIDER` environment variable (defaults to Azure Document Intelligence).

2. **Verify API credentials**
   Check the credentials for your configured OCR provider in your `.env` file:
   - **Azure**: `AZURE_DI_KEY` and `AZURE_DI_ENDPOINT`
   - **Tesseract**: No credentials required (local), but ensure `TESSERACT_LANGUAGES` is set
   - **EasyOCR**: No credentials required (local)
   - **Mistral**: `MISTRAL_OCR_API_KEY`
   - **Google Document AI**: `GOOGLE_DOCAI_PROJECT_ID`, `GOOGLE_DOCAI_LOCATION`, `GOOGLE_DOCAI_PROCESSOR_ID`
   - **AWS Textract**: `AWS_TEXTRACT_ACCESS_KEY_ID`, `AWS_TEXTRACT_SECRET_ACCESS_KEY`, `AWS_TEXTRACT_REGION`

3. **Check document quality**
   - Ensure documents are clearly scanned
   - Try preprocessing images to improve quality before upload

4. **Try multi-provider OCR**
   Configure `OCR_PROVIDERS` (comma-separated list) with a merge strategy (`OCR_MERGE_STRATEGY`: `ai_merge`, `longest`, or `primary`) for better results.

5. **Retry a failed PDF metadata step after a PostgreSQL NUL error**
   Some PDF extractors can return an invisible NUL character (`\x00`) in the OCR text. DocuElevate removes this character before database, search, and translation writes. Deploy the fix, then use the UI's **Retry from this step** action so the original text can be saved safely.

6. **Replace incomplete PDF inputs**
   A file with a `.pdf` name can contain a truncated PDF or another format. If the primary parser fails on a PDF that passes strict validation, DocuElevate can extract text with Poppler when it reports no errors or warnings. When the end of a PDF is missing, DocuElevate saves the pages that are still in the file and says on the document page that pages are missing (see *Unreadable PDFs* in the configuration guide). When DocuElevate reports an unreadable PDF, it retains the received file and stops automatic retries. Obtain a fresh copy from the original sender or export a new PDF, then upload it for processing.

   When a file with a `.pdf` name is not a PDF at all, DocuElevate finds out the real type from the content and shows it on the document page as **MIME type**, for example *Web page (text/html)*. What happens next depends on that type:

   | Real type | What DocuElevate does |
   |---|---|
   | Word, Excel, PowerPoint, OpenDocument, RTF, images | Converts the file to PDF by itself and processes it |
   | Text, web page | Stops, because this is mostly an error or sign-in page. **Convert to PDF** on the document page or under **Admin > Queue** converts it |
   | ZIP archive, XML without an invoice, InDesign, Apple helper file (`._name.pdf`), unknown | Stops. Download the document again and upload it |

   Through the API, `POST /api/files/{id}/reprocess` with `{"convert_content": true}` does the same as the button. The received file is never changed.

   DocuElevate checks the staged file type before splitting, repairing or sending a PDF to OCR.
   Recognised formats such as DOCX and JPEG follow their usual conversion path even if the sender labelled
   them as PDFs. The original stays unchanged, including on reprocessing.

   - A Base64-encoded PDF is decoded in the working copy. Look for `repair_pdf` with detail
     `repaired_base64`. Invalid encoding stops processing.
   - A supported XML e-invoice becomes a readable PDF with the XML embedded, under the same document ID.
     Index-only imports defer conversion until a full processing pass.
   - ZIP archives and unsupported XML appear under **Files incorrectly labelled as PDFs** in the failed
     documents list. Automatic retries stop. Unpack a ZIP yourself and upload its documents individually.
     For XML, request a supported e-invoice or a PDF.

   To check earlier uploads, run
   [`docuelevate mislabelled-files`](CLIGuide.md#mislabelled-files-find-files-stored-as-pdfs) on the server.
   It starts with a read-only report.

7. **Check which token limit was reached**
   A PDF parser limit measures the complexity of an internal PDF stream. DocuElevate can try local text extraction with Poppler if the first parser reaches this limit. A `metadata_input_sampling` event instead records that the application sampled long document text before requesting AI metadata. That event is informational.

8. **Very long or very wide pages**
   A web page saved as one long PDF page is read in several parts with Tesseract, and the text is joined in order. If a page is
   too large even for that, the document fails once with a message that says so, and automatic retries stop. Split the
   page or export it in a smaller format, then upload it again.

### Email Integration Problems

#### Symptoms
- Email attachments aren't being processed
- IMAP connection errors in logs
- Authentication failures

#### Possible Solutions
1. **Verify IMAP settings**
   Check host, port, username, and password for `IMAP1_*` / `IMAP2_*` in your configuration.

2. **Test IMAP connectivity**
   ```bash
   docker compose exec api python -c "import imaplib; m = imaplib.IMAP4_SSL('mail.example.com', 993); print('OK')"
   ```
   Ensure the IMAP server is accessible from the container.

3. **Check for app-specific passwords**
   For Gmail and some providers, you must use app-specific passwords instead of your account password.

4. **Check firewall settings**
   Ensure your server can make outbound connections to the mail server on port 993 (IMAP SSL).

5. **Check attachment filter**
   If only certain attachments are expected, verify `IMAP_ATTACHMENT_FILTER` is set correctly (`documents_only` or `all`).

### Storage Integration Issues

#### Symptoms
- Files aren't appearing in configured storage destinations
- Authentication errors in logs
- API rate limiting errors

#### Possible Solutions
1. **Verify API credentials**
   Double-check all API keys, tokens, and secrets for the relevant service.

2. **Check access permissions**
   Ensure the application has write permissions to the specified folders/buckets.

3. **Refresh tokens**
   For OAuth-based services like Dropbox, Google Drive, and OneDrive, try re-authorizing through the integration setup pages.

4. **Examine detailed logs**
   ```bash
   docker compose logs worker | grep -i "upload_to"
   ```
   Look for specific error messages related to the storage service.

5. **Check integration status**
   Visit the **Integrations** page in the web UI to verify the connection status of each configured storage backend.

## Search Issues

### Symptoms
- Search returns no results or incomplete results
- Search page shows an error

### Possible Solutions
1. **Check Meilisearch is running**
   ```bash
   docker compose logs meilisearch
   ```
   Ensure the Meilisearch container is healthy and accepting connections.

2. **Verify Meilisearch URL**
   Check `MEILISEARCH_URL` in your `.env` file (default: `http://meilisearch:7700`).

3. **Rebuild the search index**
   Run the scheduled **Sync Search Index** job. It reconciles already processed
   documents without running OCR or metadata extraction again. For a large
   restored corpus, enqueue `app.tasks.batch_tasks.sync_search_index` with
   `continue_until_complete=true` so the dedicated search worker drains the
   gap in resumable batches.

## Pipeline & Routing Issues

### Symptoms
- Documents are not processed according to pipeline steps
- Routing rules don't match expected documents

### Possible Solutions
1. **Verify pipeline assignment**
   On the file detail page, check which pipeline (if any) is assigned. The system pipeline applies to all documents by default.

2. **Test routing rules**
   Use the **Evaluate** button on the Routing Rules page to test whether a rule matches a specific document.

3. **Check step ordering**
   Pipeline steps execute in order — ensure OCR comes before metadata extraction if the AI step depends on extracted text.

## Database Issues

### Symptoms
- Application errors related to database connections
- Missing or corrupt data
- Slow performance

### Possible Solutions
1. **Check database connection string**
   Verify the `DATABASE_URL` variable in your `.env` file.

2. **Inspect database integrity**
   For SQLite:
   ```bash
   sqlite3 database.db "PRAGMA integrity_check;"
   ```
   For PostgreSQL (recommended for production):
   ```bash
   docker compose exec api python -c "from app.database import engine; print(engine.url)"
   ```

3. **Perform database migrations**
   ```bash
   docker compose exec api alembic upgrade head
   ```
   Ensure the database schema is up-to-date.

4. **Consider PostgreSQL for production**
   SQLite is suitable for small deployments, but PostgreSQL is recommended for multi-user production environments. See the [Database Configuration Guide](DatabaseConfiguration.md).

## Authentication Problems

### Symptoms
- Unable to log in
- Redirect loops during authentication
- OAuth errors

### Possible Solutions
1. **Verify OAuth/OIDC configuration**
   Check client ID, client secret, and configuration URL for your identity provider.

2. **Check callback URLs**
   Ensure the redirect URIs are correctly configured in your OAuth provider. The callback URL is typically `https://your-domain/auth/callback`.

3. **Clear browser cookies and cache**
   Authentication issues can sometimes be resolved by clearing browser data.

4. **Check social login credentials**
   If using social login (Google, Microsoft, Apple, Dropbox), verify the corresponding `SOCIAL_AUTH_*` environment variables.

5. **Verify `EXTERNAL_HOSTNAME`**
   The `EXTERNAL_HOSTNAME` setting must match the domain users access DocuElevate from — OAuth redirect URLs depend on it.

## Mobile App Issues

### Symptoms
- Can't connect to DocuElevate from the mobile app
- Push notifications not received
- Login fails

### Possible Solutions
1. **Verify the server URL**
   Ensure the mobile app is configured with the correct DocuElevate server URL (including `https://`).

2. **Check API token**
   Generate a fresh API token from the web UI (Profile → API Tokens) and enter it in the mobile app settings.

3. **Check network connectivity**
   The mobile device must be able to reach your DocuElevate server. If using a private network, ensure VPN is connected.

4. **Push notifications**
   Push notifications require a valid Expo push token. Check the app settings and ensure notifications are enabled at the OS level.

See the [Mobile App Guide](MobileApp.md) for detailed setup instructions.

## CLI Issues

### Symptoms
- CLI commands fail with connection errors
- Authentication rejected

### Possible Solutions
1. **Verify URL and token**
   ```bash
   docuelevate --url https://your-instance --token de_xxx list
   ```
   Ensure the URL is correct (include the scheme) and the API token is valid.

2. **Check environment variables**
   The CLI reads `DOCUELEVATE_URL` and `DOCUELEVATE_API_TOKEN` from the environment. Verify they are exported.

3. **Test API directly**
   ```bash
   curl -H "Authorization: Bearer de_xxx" https://your-instance/api/files
   ```
   If this fails, the issue is with the server, not the CLI.

See the [CLI Guide](CLIGuide.md) for detailed usage.

## Performance Issues

### IMAP backlog stalls while PostgreSQL connections are exhausted

IMAP publishers use a transaction-scoped advisory lock per account and lane.
A busy lane is skipped rather than waited on indefinitely, so a stale worker
cannot pin a database connection while another publisher is active. Database
errors from the late-acknowledged download task are raised for Celery
redelivery; they are not converted into a successful acknowledgement or a
terminal file failure. Check the IMAP ledger's `retry_wait` rows and PostgreSQL
idle transactions before retrying a deployment.

Account lifecycle locks use dedicated PostgreSQL connections in autocommit
mode. The session-level lock remains held until the lifecycle context exits,
while the connection is kept outside the application's normal pool.

PostgreSQL transport failures that occur before a SQLSTATE exists (for
example, connection refusal, DNS failure, or a network reset) are deferred for
retry without consuming the task's finite failure budget. Authentication,
`pg_hba.conf`, and SQL-syntax errors remain non-transient and require fixing
the database configuration or query.

### Symptoms
- Slow document processing
- High memory usage
- Queue backing up

### Possible Solutions
1. **Check worker concurrency**
   The Celery worker processes tasks in parallel. If the queue is backing up, consider scaling workers or adjusting concurrency.

2. **Enable batch throttling**
   Set `PROCESSALL_THROTTLE_THRESHOLD` and `PROCESSALL_THROTTLE_DELAY` to prevent overwhelming external APIs.

3. **Monitor the queue**
   Visit the **Admin → Queue** page to see pending, active, and failed tasks.

4. **Use PostgreSQL**
   SQLite can become a bottleneck under load. Migrate to PostgreSQL for better concurrent performance. See the [Database Configuration Guide](DatabaseConfiguration.md).

5. **Check Redis memory**
   ```bash
   docker compose exec redis redis-cli info memory
   ```
   Ensure Redis has sufficient memory for the task queue and cache.

## Getting Additional Help

If you continue to experience issues after trying these solutions:

1. **Check the logs** for detailed error messages:
   ```bash
   docker compose logs --tail=200
   ```

2. **Check the status page** at `/admin/status` in the web UI for an overview of all service connections.

3. **Open an issue** on the [GitHub repository](https://github.com/christianlouis/DocuElevate/issues) with:
   - A description of the problem
   - Relevant log output
   - Your DocuElevate version (shown on the About page or in the `VERSION` file)

4. **Consult additional documentation**:
   - [Configuration Guide](ConfigurationGuide.md) — All environment variables
   - [Configuration Troubleshooting](ConfigurationTroubleshooting.md) — Configuration-specific issues
   - [Deployment Guide](DeploymentGuide.md) — Infrastructure and deployment


## Destination size limits

- **SMTP 552 / Message size exceeds fixed limit:** The complete encoded email
  exceeds the server's limit. Set the email destination's size limit and choose
  link fallback or PDF page splitting. Raising an application limit cannot raise
  the mail server's limit. Base64 encoding increases attachment size.
- **Notion workspace upload limit:** Multipart uploads remove the former 20 MiB
  transport restriction, but cannot exceed the workspace's actual file limit.
  Choose link fallback, a smaller lossless copy, or a workspace with sufficient
  capacity. The connection needs permission to read its bot workspace limits.
- **Uncertain delivery outcome:** Check the destination before resending. Email
  records sending/unknown parts and suppresses automatic repeats. A retry of
  the selected destination does not restart other uploads or document processing.
- **Source exception does not apply to an old document:** Historical intake may
  lack a trustworthy source integration ID; the destination default applies.

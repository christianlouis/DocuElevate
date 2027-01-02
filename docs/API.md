# API Documentation

DocuElevate provides a powerful REST API for programmatic access to all its features. This document serves as a reference for the available endpoints and their usage.

> **Looking for a quick way to script against DocuElevate?**
> The built-in [CLI tool](./CLIGuide.md) wraps the API and is ready to use from a terminal or shell script — no HTTP client code required.

## API Overview

- Base URL: `http://<your-docuelevate-instance>/api`
- Authentication: OAuth2 (when enabled)
- Response Format: JSON
- Rate Limiting: Enabled by default (see Rate Limiting section below)

## Interactive API Documentation

### Public registration and first-run setup

`GET /api/auth/capabilities` returns registration availability, whether email verification is required, and the current terms/privacy versions and public URLs. Clients must obtain these values before displaying the registration or setup confirmation. Cookie-based clients retain the session cookie and send the returned `csrf_token` as `X-CSRF-Token` on subsequent mutations; capabilities responses use `Cache-Control: no-store`.

`POST /api/auth/signup` accepts `email`, `username`, `display_name`, `password`, `password_confirm`, `accept_terms`, `accept_privacy`, `terms_version` and `privacy_version`. Both acknowledgements must be explicit and versions must match the capabilities response. Public registration requires SMTP; the account remains inactive until the verification link is used. Missing consent returns `422`; unavailable email delivery returns `503`.

The existing `/api/onboarding/status`, `/profile`, `/plan`, `/storage` and `/progress` endpoints support authenticated browser sessions and bearer tokens. `POST /api/onboarding/complete` additionally requires `accept_terms`, `accept_privacy`, `terms_version` and `privacy_version` in its JSON body, including for external sign-in accounts. Consent versions and timestamps are recorded on the user's profile. See [signup review readiness](SignupReviewReadiness.md) for deployment and review checks.

The most up-to-date and interactive API documentation is available at:

`http://<your-docuelevate-instance>/docs`

This Swagger UI provides a complete reference with the ability to try out API calls directly from your browser.

## Rate Limiting

DocuElevate implements rate limiting to protect against abuse and DoS attacks. Rate limits are enforced per IP address for unauthenticated requests and per user for authenticated requests.

### Default Limits

- **Default endpoints**: 100 requests per minute
- **File upload**: 600 requests per minute (global) + 20 per user per 60 s (per-user, health-aware)
- **Authentication**: 10 requests per minute

**Per-user upload rate limiting**: Upload endpoints (`/api/ui-upload`, `/api/process-url`) enforce a per-user sliding-window limit that adapts to system load. Under heavy queue depth or high CPU usage, the effective limit is reduced automatically. See the [Configuration Guide](ConfigurationGuide.md#per-user-upload-rate-limiting) for details.

**Note**: Document processing endpoints (OCR, metadata extraction) use built-in queue throttling to control processing rates and prevent upstream API overloads. No additional API-level rate limit is applied to processing endpoints.

### Rate Limit Headers

When a rate limit is exceeded, the API returns a `429 Too Many Requests` response:

```json
{
  "detail": "Rate limit exceeded: 100 per 1 minute"
}
```

The response includes a `Retry-After` header indicating when the client can retry the request.

### Configuration

Rate limits can be configured via environment variables:

```bash
RATE_LIMITING_ENABLED=true
RATE_LIMIT_DEFAULT=100/minute
RATE_LIMIT_UPLOAD=600/minute
RATE_LIMIT_AUTH=10/minute

# Per-user upload rate limiting (health-aware)
UPLOAD_RATE_LIMIT_PER_USER=20   # Max uploads per user per window
UPLOAD_RATE_LIMIT_WINDOW=60     # Sliding window in seconds
```

See [Configuration Guide](ConfigurationGuide.md) for more details.

### Best Practices

1. **Respect rate limits**: Monitor your request rates and implement backoff strategies
2. **Cache responses**: Reduce unnecessary API calls by caching responses when appropriate
3. **Batch operations**: Use bulk endpoints when available instead of making multiple individual requests
4. **Handle 429 responses**: Implement retry logic with exponential backoff when rate limits are exceeded

### Example: Handling Rate Limits

```python
import requests
import time

def make_api_request(url, max_retries=3):
    """Make API request with rate limit handling."""
    for attempt in range(max_retries):
        response = requests.get(url)

        if response.status_code == 429:
            # Rate limit exceeded
            retry_after = int(response.headers.get('Retry-After', 60))
            print(f"Rate limit exceeded. Retrying after {retry_after} seconds...")
            time.sleep(retry_after)
            continue

        return response

    raise Exception("Max retries exceeded")
```

## Authentication

When authentication is enabled, you must include an authentication token in your requests.

### API Tokens (Recommended)

DocuElevate supports personal API tokens for programmatic access. Tokens are the recommended
way to authenticate scripts, CI/CD pipelines, and webhook integrations.

**Creating a token:**

1. Log in to DocuElevate and navigate to **Account → API tokens** (or open `/account/api-tokens` directly).
2. Enter a descriptive name (e.g. "CI Pipeline", "Scanner Integration") and click **Create Token**.
3. Copy the token immediately — it is shown only once.

**Using a token:**

```bash
curl -X GET "http://<your-docuelevate-instance>/api/files" \
  -H "Authorization: Bearer <your-api-token>"
```

**Managing tokens programmatically:**

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/api-tokens/` | Create a new token |
| `GET` | `/api/api-tokens/` | List all your tokens |
| `DELETE` | `/api/api-tokens/{id}` | Revoke (active) or permanently delete (revoked) a token |
| `POST` | `/api/api-tokens/{id}/reactivate` | Reactivate a revoked token |

### Session Authentication

Browser-based users authenticate via OAuth or local login. Session cookies are set
automatically and used for subsequent requests:

```bash
curl -X GET "http://<your-docuelevate-instance>/api/files" \
  -H "Authorization: Bearer <your-token>"
```

## Common Endpoints

### Owner-controlled file privacy

`FileRecord.is_private` is the canonical authorization flag. A private document
is readable only by its owner unless the owner creates a new explicit share link.
Changing the flag never changes the owner, tribe, pipeline, storage path, routing,
or delivery history.

Owners can create automatic rules based on filename patterns, OCR/content
keywords, or extracted metadata. Preview is read-only. Retroactive apply changes
only matching files' privacy flag, and an explicit manual owner choice always
wins until the owner returns the file to automatic handling.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `PUT` | `/api/files/{file_id}/privacy` | Set a manual private/public owner override |
| `DELETE` | `/api/files/{file_id}/privacy/override` | Return the file to automatic privacy rules |
| `GET` | `/api/privacy-rules/` | List the current owner's rules |
| `POST` | `/api/privacy-rules/` | Create an owner-scoped rule |
| `PUT` | `/api/privacy-rules/{rule_id}` | Update an owner-scoped rule |
| `DELETE` | `/api/privacy-rules/{rule_id}` | Delete an owner-scoped rule |
| `POST` | `/api/privacy-rules/{rule_id}/preview` | Preview owner-file matches without mutation |
| `POST` | `/api/privacy-rules/{rule_id}/apply` | Mark matching owner files private, skipping manual overrides |

The access decision is evaluated in this order: authenticated tenant membership,
then Tribe membership or a file-specific share, and finally the file's canonical
`is_private` flag. A non-private file is normally visible only to authorised
members of its one Tribe; it is never global or internet-public. A direct share
can grant access to one file inside the same tenant without adding the recipient
to that Tribe. A private file remains owner-only in authenticated document access.
Administrator status does not bypass either boundary. Explicit share links remain
a separate, owner-controlled access path.

Privacy is committed before Meilisearch or Qdrant indexing. Derived index payloads
are reconciled asynchronously, while the relational database remains authoritative.

### DearConcierge knowledge bridge

The preproduction knowledge bridge provides one ingestion path and one
authorization-aware retrieval contract. Interactive clients may use an existing
OAuth session; services should use a personal API token. A dedicated shared secret
is supported only for the controlled legacy migration sender.

#### Idempotent document intake

`POST /api/intake/documents` accepts a multipart document and queues the normal
DocuElevate OCR pipeline. `idempotency_key` is scoped to the authenticated principal;
repeating it returns the original intake instead of creating a duplicate.

```bash
curl -X POST "https://<preprod-host>/api/intake/documents" \
  -H "Authorization: Bearer <your-api-token>" \
  -F "file=@/path/to/document.pdf" \
  -F "source=dearconcierge" \
  -F "idempotency_key=dearconcierge:document:42:v1" \
  -F 'metadata_json={"external_id":"42","folder":"Projects"}'
```

The accepted response contains `intake_id`, `state`, and `task_id`. Poll
`GET /api/intake/documents/{intake_id}` with the same identity for durable status.
The legacy bridge may send `X-DocuElevate-Intake-Secret` instead of a Bearer token
when the dedicated intake secret is configured.

#### Resumable Dropbox corpus import

An existing, active Dropbox source integration supplies OAuth credentials. Starting
an import is non-destructive and recursively walks the selected root. Dropbox file
ID and revision are recorded so a restart or later run skips unchanged files.

```bash
curl -X POST "https://<preprod-host>/api/dropbox-imports/" \
  -H "Authorization: Bearer <your-api-token>" \
  -H "Content-Type: application/json" \
  -d '{"integration_id":7,"root_path":"/DocuElevate"}'
```

Poll `GET /api/dropbox-imports/{job_id}` for `discovered`, `downloaded`, `queued`,
`skipped`, `failed`, and checkpoint state. `documents` counts the imported files of the
source by ledger state, in total (`by_state`) and per file extension (`by_extension`).
A `root_path` or a selected folder is required; `"/"` means the whole account.

An import whose sign-in was revoked, or whose folder is gone, ends as `failed` with the
reason in `error`. The watch cycle continues it from its checkpoint every 15 minutes, and
at once after a new sign-in or folder choice. Choosing another folder ends a running
import of the old one (`superseded`).

The regular integration model can drive the same process. Create a `WATCH_FOLDER`
source with `source_type: "dropbox"`, `folder_path`, `recursive: true`, and
`true_up_existing: true`. The first watch cycle queues a durable recursive true-up;
later cycles reuse the completed Dropbox cursor and fetch only changes.

For a RAG-first historical import, set `backfill_index_first_enabled: true`.
Setting `backfill_deferred_ocr_enabled: true` additionally starts a bounded OCR-only
second pass after the initial Dropbox listing completes. Documents move through
`needs_ocr`, `ocr_queued`, `indexing`, and `indexed`. This path deliberately skips
metadata extraction and normal storage destinations.

Office, text, HTML and Markdown files wait as `needs_conversion`. Set
`backfill_deferred_conversion_enabled: true` (or the operator setting
`CORPUS_BACKFILL_DEFERRED_CONVERSION_ENABLED`) to convert them to PDF with Gotenberg,
read their text and index it. They move through `conversion_queued`, `converting`,
`indexing`, and `indexed`. A converted document without text goes to the OCR pass when
that is on. The pass also starts for a true-up that finished before it was switched on.
A document that cannot be converted ends as `conversion_failed` with the reason in its
intake record. `POST /api/dropbox-imports/{job_id}/retry-conversions` tries those again.
Neither the Dropbox file nor the stored original is changed.

Qdrant is available as the `VECTOR_DATABASE` destination type. It uses the
operator-managed vector-index connection, so the user integration needs only
`{"provider":"qdrant"}` and no credentials.

#### Source-backed semantic retrieval

Vector retrieval is available only when `VECTOR_INDEX_ENABLED=true`. A SaaS deployment
uses one private Qdrant collection with indexed `owner_id` and `document_id` payloads.
Owner, explicit-share, and optional unowned-document filters are applied inside Qdrant
before ranking. Results are then checked again against DocuElevate's authoritative
relational owner/share rules before any passage is returned. Ordinary users never see
the collection's global point count through the status endpoint.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/knowledge/search` | Return ranked, cited passages visible to the caller |
| `POST` | `/api/knowledge/chat` | Answer from accessible document evidence and return numbered sources plus retrieval coverage |
| `GET` | `/api/knowledge/documents/{file_id}` | Return authoritative OCR text and metadata for a cited document |
| `POST` | `/api/knowledge/documents/{file_id}/index` | Rebuild one accessible document's chunks |
| `POST` | `/api/knowledge/reindex?limit=1000` | Rebuild the chunks of the accessible documents in the background |
| `GET` | `/api/knowledge/status` | Return index health without exposing credentials |

```bash
curl -X POST "https://<preprod-host>/api/knowledge/search" \
  -H "Authorization: Bearer <your-api-token>" \
  -H "Content-Type: application/json" \
  -d '{"query":"When does the insurance contract renew?","limit":5,"score_threshold":0.25}'
```

`POST /api/knowledge/reindex` takes the accessible documents with text in the order of
their IDs. `limit` defaults to 1,000 and may be at most 100,000, so pass
`?limit=100000` to rebuild a larger archive completely. The request only starts a
background task. It queues 200 documents every 30 seconds with the lowest priority, so
new documents are processed first. `documents_queued` is the number of documents the
task will work through.

Each result contains a `document_id`, score, cited `text`, chunk position, source
filename/title, and `source_url`. Use the cited-document endpoint only when the full
OCR text is needed.

The chat endpoint accepts `message`, optional `history`, `limit`, and
`score_threshold`. It uses the independently configured `RAG_CHAT_MODEL`. A short AI
request first turns the question into search words and, when it names them, a period, a
sender and an amount; full text and meaning are then searched together. Each source has
`number`, `document_id`, `title`, `date`, `sender` and an `excerpt`.

Questions about counts, sums or trends are worked on in the background: the endpoint
answers 202 with a `job_id`. Ask `GET /api/knowledge/research/{job_id}` until `state` is
`completed`, or end it with `POST /api/knowledge/research/{job_id}/cancel`. An account can
have three such questions at once; more are answered with 429.

Only documents the caller may open are used. Documents whose owner objected to AI,
documents of protection level E and replaced versions are never used. 403 means that AI is
switched off for the account, 404 that the operator has not switched the feature on.
The response includes a `coverage` object; when `coverage.truncated` is true, the
answer is an evidence-backed lower bound rather than a claim about the complete
corpus.

```bash
curl -X POST "https://<preprod-host>/api/knowledge/chat" \
  -H "Authorization: Bearer <your-api-token>" \
  -H "Content-Type: application/json" \
  -d '{"message":"How has my HbA1c changed over the years?","history":[]}'
```

#### MCP adapter contract

The [included MCP adapter](MCP.md) runs over stdio and uses the existing knowledge
API without direct database or Qdrant access. It exposes these read-only tools:

| MCP tool | DocuElevate operation | Inputs |
|----------|------------------------|--------|
| `search_documents` | `POST /api/knowledge/search` | `query`, optional `limit`, optional `score_threshold` |
| `get_document` | `GET /api/knowledge/documents/{document_id}` | `document_id` |

The adapter passes through the Bearer token, preserves citations, and returns
authentication, access, rate-limit, and server failures as tool errors.
Authorization remains in DocuElevate. API tokens currently have no separate
read-only scopes; use a dedicated, expiring token for the adapter.

### Pipeline Template Library

Versioned processing-profile templates can be listed, validated, imported, and
exported through the pipeline API. See [Pipeline Template Library](PipelineTemplates.md)
for the JSON format, built-in starter kits, and validation rules.

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api/pipelines/templates` | List built-in starter templates |
| `GET` | `/api/pipelines/templates/{template_key}` | Fetch one built-in starter template |
| `POST` | `/api/pipelines/templates/validate` | Validate a template without importing it |
| `POST` | `/api/pipelines/templates/import` | Import a template as a user-owned processing profile |
| `GET` | `/api/pipelines/{pipeline_id}/template` | Export an accessible profile as a versioned template |

### Document Upload

#### Upload from Computer

Upload a file from your computer to DocuElevate for processing.

**Endpoint**: `POST /api/ui-upload`

**Request**:
```bash
curl -X POST "http://<your-docuelevate-instance>/api/ui-upload" \
  -H "Authorization: Bearer <your-token>" \
  -F "file=@/path/to/document.pdf"
```

**Response (201 Created)**:
```json
{
  "task_id": "abc-123-def",
  "status": "queued",
  "message": "File uploaded and queued for processing",
  "filename": "document.pdf"
}
```

#### Upload from URL

Download and process a file from a URL. This endpoint is used by the browser extension.

**Endpoint**: `POST /api/process-url`

**Security Features**:
- SSRF protection (blocks private IPs, localhost, cloud metadata endpoints)
- File type validation (only supported document/image types)
- File size limits (enforces maximum upload size)
- Timeout protection (prevents hanging on slow/malicious servers)

**Request**:
```bash
curl -X POST "http://<your-docuelevate-instance>/api/process-url" \
  -H "Authorization: Bearer <your-token>" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com/document.pdf",
    "filename": "custom-name.pdf"
  }'
```

**Request Body**:
```json
{
  "url": "https://example.com/document.pdf",
  "filename": "optional-custom-name.pdf"
}
```

**Response (200 OK)**:
```json
{
  "task_id": "abc-123-def",
  "status": "queued",
  "message": "File downloaded from URL and queued for processing",
  "filename": "document.pdf",
  "size": 1048576
}
```

**Error Responses**:

```json
// 400 Bad Request - Invalid URL or unsupported file type
{
  "detail": "Unsupported file type: text/html. Supported types: PDF, Office documents, images, plain text"
}

// 400 Bad Request - Private IP (SSRF protection)
{
  "detail": "Access to private/internal IP addresses is not allowed for security reasons"
}

// 408 Request Timeout
{
  "detail": "Request timeout: server took too long to respond"
}

// 413 Payload Too Large
{
  "detail": "File too large: 2097152 bytes (max 1048576 bytes)"
}

// 502 Bad Gateway
{
  "detail": "Failed to connect to URL: Connection refused"
}
```

**Usage with Browser Extension**:

The DocuElevate browser extension uses this endpoint to send files directly from your browser. See the [Browser Extension Guide](BrowserExtension.md) for installation and usage instructions.

**Supported File Types**:
- Documents: PDF, DOC, DOCX, XLS, XLSX, PPT, PPTX, TXT, CSV, RTF
- Images: JPG, PNG, GIF, BMP, TIFF, WebP, SVG
- E-invoices: XRechnung as plain XML (CII or UBL). DocuElevate renders a readable PDF and attaches the XML to it.
  Any other XML is answered with `415 Unsupported Media Type`.

**POST** `/api/ui-upload`

Upload a file from your computer for processing.

**Request**:
- Multipart form data with a single `file` field

**Response** (new file):
```json
{
  "task_id": "abc-123",
  "status": "queued",
  "original_filename": "invoice.pdf",
  "stored_filename": "a1b2c3d4.pdf"
}
```

**Response** (exact duplicate, when `ENABLE_DEDUPLICATION=True`):
```json
{
  "status": "duplicate",
  "original_filename": "invoice.pdf",
  "stored_filename": "e5f6a7b8.pdf",
  "duplicate_of": {
    "duplicate_type": "exact",
    "original_file_id": 42,
    "original_filename": "invoice.pdf",
    "message": "This file is an exact duplicate of an already-processed document. It has not been queued for processing again."
  }
}
```

#### Upload from URL

**POST** `/api/process-url`

Download a file from a URL and enqueue it for processing.

**Security Features**:
- SSRF protection: Blocks private IPs, localhost, and cloud metadata endpoints
- File type validation: Only allows supported document/image types
- File size limits: Enforces maximum upload size
- Timeout protection: Prevents hanging on slow/malicious servers

**Request Body**:
```json
{
  "url": "https://example.com/document.pdf",
  "filename": "my-document.pdf"  // optional
}
```

**Response**:
```json
{
  "task_id": "abc123",
  "status": "queued",
  "message": "File downloaded from URL and queued for processing",
  "filename": "document.pdf",
  "size": 1024000
}
```

**Error Responses**:
- `400`: Invalid URL, unsupported file type, or SSRF protection triggered
- `408`: Request timeout (server too slow)
- `413`: File too large
- `502`: Connection error
- `404`: File not found at URL
- `500`: Server error

**Supported File Types**:
- PDF documents
- Microsoft Office (Word, Excel, PowerPoint)
- Images (JPEG, PNG, GIF, BMP, TIFF, WebP, SVG)
- Plain text and CSV files

**Example**:
```bash
curl -X POST "http://localhost:8000/api/process-url" \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://example.com/invoice.pdf",
    "filename": "march-invoice.pdf"
  }'
```

**SSRF Protection**:
The endpoint blocks access to:
- Private IP ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16)
- Localhost (127.0.0.1, ::1)
- Link-local addresses (169.254.0.0/16)
- Cloud metadata endpoints (169.254.169.254, metadata.google.internal)

### Get Files

**GET** `/api/files`

Retrieve a paginated list of processed files with advanced filtering and sorting.

**Query Parameters**:
- `page` (optional, default: 1): Page number
- `per_page` (optional, default: 25, max: 200): Items per page
- `sort_by` (optional, default: created_at): Sort field (`id`, `original_filename`, `file_size`, `mime_type`, `created_at`)
- `sort_order` (optional, default: desc): Sort order (`asc` or `desc`)
- `search` (optional): Search in filename (partial match)
- `mime_type` (optional): Filter by exact MIME type (e.g. `application/pdf`)
- `status` (optional): Filter by status (`pending`, `processing`, `completed`, `failed`, `delivery_incomplete`, `duplicate`). `failed` means processing failed (OCR, metadata, embedding, finalizing) and the document needs a person. `delivery_incomplete` means the document was processed but at least one destination did not accept it.
- `date_from` (optional): Filter files created on or after this date (ISO 8601, e.g. `2026-01-01`)
- `date_to` (optional): Filter files created on or before this date (ISO 8601, e.g. `2026-12-31`)
- `storage_provider` (optional): Filter by destination (e.g. `dropbox`, `s3`, `google_drive`, `onedrive`, `nextcloud`, `user_integration_12`). Returns files delivered there. Combined with `status=delivery_incomplete` it returns files whose delivery there failed.
- `tags` (optional): Filter by tags in AI metadata (comma-separated, AND logic, e.g. `invoice,amazon`)
- `ocr_quality` (optional): Filter by AI-assessed OCR quality score (`poor` = score below threshold, `good` = score at or above threshold, `unchecked` = not yet assessed). The threshold is configured via `TEXT_QUALITY_THRESHOLD` (default: 85).

All filters are combinable using AND logic.

**Example**:
```
GET /api/files?status=completed&mime_type=application/pdf&tags=invoice&date_from=2026-01-01&sort_by=created_at&sort_order=desc
```

**Response**:
```json
{
  "files": [
    {
      "id": 123,
      "original_filename": "invoice.pdf",
      "file_size": 1024000,
      "mime_type": "application/pdf",
      "created_at": "2026-04-15T12:30:45Z",
      "processing_status": {
        "status": "delivery_incomplete",
        "processing_status": "completed",
        "delivery_status": "incomplete",
        "destinations": [
          {"destination": "dropbox", "step_name": "upload_to_dropbox", "status": "success",
           "error": null, "updated_at": "2026-04-15T12:31:02"},
          {"destination": "google_drive", "step_name": "upload_to_google_drive", "status": "failure",
           "error": "Storage quota exceeded", "updated_at": "2026-04-15T12:31:05"}
        ],
        "last_step": "upload_to_google_drive",
        "has_errors": true,
        "total_steps": 8
      }
    }
  ],
  "pagination": {
    "page": 1,
    "per_page": 25,
    "total": 150,
    "pages": 6,
    "next": "http://host/api/files?page=2",
    "previous": null
  }
}
```

`processing_status` fields:

- `status`: the overall state that existing clients read: `pending`, `processing`, `completed`, `failed`, `delivery_incomplete` or `duplicate`. A failed destination no longer turns this into `failed`.
- `processing_status`: `pending`, `processing`, `completed` or `failed` (ingest, OCR, metadata, embedding, finalizing).
- `delivery_status`: `none` (no destinations), `pending`, `in_progress`, `delivered` or `incomplete`.
- `destinations`: one entry per destination with its `status` (`pending`, `in_progress`, `success`, `skipped`, `failure`) and the last `error`.
- `has_errors`: `true` if any step failed, including deliveries.

`GET /api/files/{file_id}` returns the same `processing_status` object.

> **Tip**: Filter state is reflected in query parameters, making URLs shareable as bookmarks or direct links.

### Full-Text Search

**GET** `/api/search`

Search documents by full text across OCR content, titles, filenames, tags, sender, and document type. Powered by Meilisearch.

**Query Parameters**:

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `q` | string | Yes | Full-text search query (1–512 chars) |
| `mime_type` | string | No | Filter by MIME type (e.g. `application/pdf`) |
| `document_type` | string | No | Filter by document type (e.g. `Invoice`) |
| `language` | string | No | Filter by language code (e.g. `de`, `en`) |
| `tags` | string | No | Filter by tag (exact match on a single tag) |
| `sender` | string | No | Filter by sender/absender (exact match) |
| `text_quality` | string | No | Filter by OCR text quality: `no_text`, `low`, `medium`, `high` |
| `date_from` | int | No | Filter results created after this Unix timestamp |
| `date_to` | int | No | Filter results created before this Unix timestamp |
| `mode` | string | No | `keyword`, `semantic` or `hybrid`, see [How search results are ranked](SearchRanking.md). Default: set by `HYBRID_SEARCH_MODE` |
| `debug_ranking` | bool | No | Administrators only: adds the parts of each score |
| `page` | int | No | Page number, default: 1 |
| `per_page` | int | No | Results per page (1–100), default: 20 |

**Example**:
```
GET /api/search?q=invoice&document_type=Invoice&tags=amazon&text_quality=high&sort_by=created_at&sort_order=desc&page=1
```

**Response**:
```json
{
  "results": [
    {
      "file_id": 42,
      "original_filename": "2026-01-15_Invoice_Amazon.pdf",
      "document_title": "Amazon Invoice January 2026",
      "document_type": "Invoice",
      "tags": ["amazon", "invoice"],
      "_formatted": {
        "document_title": "Amazon <mark>Invoice</mark> January 2026",
        "ocr_text": "...total amount of the <mark>invoice</mark> is..."
      }
    }
  ],
  "total": 42,
  "page": 1,
  "pages": 3,
  "query": "invoice"
}
```

If the search server does not answer, the response is `503 Service Unavailable` with a `Retry-After` header (in seconds).
An empty `results` list therefore means that nothing was found, or that search is switched off on this server.

### Saved Searches

Saved searches allow users to save and reuse filter combinations. Each user can store up to 50 saved searches.

Saved searches are used on both the **Files** page (for file management filters) and the **Search** page (for content-finding filters including full-text queries).
They are scoped to the current user identifier. Organization-shared searches are reserved for a future permissions model.

#### List Saved Searches

**GET** `/api/saved-searches`

Returns all saved searches for the current user.

**Response**:
```json
[
  {
    "id": 1,
    "name": "Recent Invoices",
    "filters": {
      "q": "invoice total",
      "tags": "invoice",
      "document_type": "Invoice",
      "date_from": "2026-01-01"
    },
    "pinned": true,
    "created_at": "2026-03-01T10:00:00Z",
    "updated_at": "2026-03-01T10:00:00Z"
  }
]
```

#### Create Saved Search

**POST** `/api/saved-searches`

**Request Body**:
```json
{
  "name": "Recent Invoices",
  "filters": {
    "q": "invoice total",
    "tags": "invoice",
    "document_type": "Invoice",
    "date_from": "2026-01-01"
  },
  "pinned": false
}
```

**Allowed filter keys**:

Files-view keys: `search`, `mime_type`, `status`, `storage_provider`, `sort_by`, `sort_order`

Search-view keys: `q`, `document_type`, `language`, `sender`, `text_quality`

Shared keys: `tags`, `date_from`, `date_to`

Search pages also persist `sort_by` (`relevance`, `created_at`, `file_size`, or
`confidence_score`) and `sort_order` (`asc` or `desc`) so deep links and saved
searches restore the same ordering.

**Response** (201 Created): The created saved search object.

#### Update Saved Search

**PUT** `/api/saved-searches/{id}`

**Request Body** (all fields optional):
```json
{
  "name": "Updated Name",
  "filters": {
    "tags": "invoice,amazon"
  },
  "pinned": true
}
```

**Response**: The updated saved search object.

#### Delete Saved Search

**DELETE** `/api/saved-searches/{id}`

**Response**: 204 No Content

### File Metadata

**GET** `/api/files/{file_id}/metadata`

Retrieve metadata for a specific file.

**Response**:
```json
{
  "document_type": "invoice",
  "date": "2023-04-10",
  "vendor": "Acme Corp",
  "amount": "$1,234.56",
  "extracted_text": "..."
}
```

**PATCH** `/api/files/{file_id}/metadata`

Owners and editors can correct one or more fields on a document.

```json
{
  "title": "Heating bill",
  "document_type": "Invoice",
  "absender": "Example Utilities",
  "empfaenger": "Alex",
  "kommunikationsart": "Rechnung",
  "date": "2026-11-03",
  "tags": ["heating", "household"],
  "filename": "2026-11-03_Heating.pdf"
}
```

Supply only changed fields. Text is trimmed and limited to 300 characters.
Use a real calendar date in `YYYY-MM-DD` format. The date and suggested filename can be
corrected independently. Filenames are sanitized. Tags replace the list and allow up
to 30 strings of 60 characters each. Use `[]` to clear tags. An empty `date` removes it.

`betrag` is the amount (`"84.20"`, `"84,20 EUR"`); an empty one goes back to what was read. When the document has
exactly one open payment, its amount changes too. `bereich` is the topic folder and must be on the list that applies to
the document. Anything else answers `422`.

The response contains the merged `metadata` object and `refile_available`, which is
true when a previous upload succeeded. The server tracks `edited_fields` and
`edited_at`, keeps the existing confidence score, updates the JSON sidecar if present
and resolves pending reviews. Automatic extraction preserves manually edited fields.
The optional `metadata` object on `POST /api/review-queue/{item_id}/resolve` uses
the same validation and also accepts the legacy name `sender` for `absender`.

**POST** `/api/files/{file_id}/refile`

With no request body, queue PDF metadata embedding and delivery to the document
owner's configured destinations. This reuses the saved metadata and text without
calling OCR or AI. It returns a task ID in `task_id`. Previous deliveries remain
in place. A missing PDF, missing metadata or incompatible workflow returns 409.

Both endpoints return 404 for an unknown document or insufficient access.
An empty patch, unknown fields, nulls and invalid values return 422.

### Review queue

**GET** `/api/review-queue/`

List the signed-in user's own reviews. `status` defaults to `pending` and also accepts
`resolved`, `dismissed` and `all`. Use `offset` (default 0) and `limit` (1 to 200,
default 50) to page through results. `sort` accepts `newest` (default), `oldest`,
`confidence_asc` and `confidence_desc`. Missing scores come last in confidence order.

The response contains `items`, `status` and the matching `total` before pagination.
Each item's `file` includes `document_title`, `has_text` and an `ai_metadata` object
limited to the editable fields. This omits the OCR text and repair history.

**POST** `/api/review-queue/bulk-resolve`

Send 1 to 200 positive review item IDs and a status of `resolved` or `dismissed`.

```json
{"item_ids": [15, 21], "status": "resolved"}
```

The response `{"changed_ids": [15]}` lists only reviews changed by this request.
Items already closed, unknown IDs and documents belonging to other accounts are skipped.
For a single item, `POST /api/review-queue/{item_id}/resolve` also accepts a note
and validated metadata corrections. The endpoint returns 404 for unknown items
and for items in another user's queue, even when the document is shared.
Document editors can still correct metadata through the file endpoint.

### Work lists (attention)

Used by the mobile app. All three endpoints need a login (session or `de_…` Bearer token) and only
return the signed-in owner's documents.

**GET** `/api/attention/summary` returns `{"failed": 3, "failed_new": 1, "delivery": 1, "review": 4, "questions": 1, "other": 2, "mails": 1}`, taken from the current round of at most 10 questions, without those that can wait (`failed` counts all documents, `failed_new` those that arrived in the last 14 days). `questions` counts open questions of assistants, answered at `/attention/questions`. `other` counts the open questions no other number contains (splits, people, due dates). `mails` counts mail from unknown senders that waits for a decision (#1557).

**GET** `/api/attention/failed?page=1&page_size=25` returns processing failures grouped by cause.
Each group has `cause` (stable key: `password`, `damaged`, `too_complex`, `missing_file`, `other`),
`title` and `hint` (translated for the request language), `actions` (`unlock`, `retry`, `reprocess`),
`count` (all files of the cause) and `files` (`id`, `filename`, `created_at`) for the requested page.
Copies of the same document are folded into one entry, as on the web page.

**GET** `/api/attention/delivery?page=1&page_size=25` returns undelivered documents grouped by
destination and cause (`too_large`, `sign_in`, `unreachable`, `other`, `gone`) with the same fields plus
`destination` (`id`, `name`, `type`) and `file_ids`, all documents of the group and not only those of the page.
`gone` means that the destination was deleted or is no longer used. `actions` is `resend`, `skip`, but only `skip`
for `gone` and `too_large`, where sending the same file again cannot work. For `other`, each file also has `error`,
the shortened message of the destination. Send `file_ids` to `/api/files/bulk-redeliver` or
`/api/files/skip-delivery` to answer for the whole group.

`page_size` is capped at 100. The lists show at most the newest 500 documents, like the web pages.

### Questions with fixed answers (attention items)

Everything that needs a person is also stored as one question with 2–4 fixed answers (#1585), so every
channel (web, app, mail link, chat, assistant) answers it the same way and with the same permission check.
Questions name the document title only, never its text.

| Kind | When it opens | Answers (`key`) | What the answer does |
|---|---|---|---|
| `review` | extracted data needs a check | `ok`, `open_web` | `ok` resolves the review like the review page without changes |
| `split` | a split proposal needs a verdict | `correct`, `wrong`, `later` | `correct` splits the scan as proposed after one minute (not when an assistant answers over MCP, and not when the proposal has one part); `wrong` and `later` store the verdict |
| `assign_person` | a Tribe intake document waits in the Tribe inbox | `person_1`…`person_3`, `open_web` | gives the document to that member like the Tribe inbox; Tribe admins answer |
| `delivery` | delivering to a destination failed | `retry`, `open_web` | queues every delivery step that is failed now again. The question closes by itself once the document got there or was left out |
| `matter` | a letter may belong to an earlier one (see [Matters](#matters)) | `matter_yes` or `matter_1`…, `matter_no` | links the letters, or remembers that this number never links the letter |
| `fact_due` | a date or payment is due within 7 days | `done`, `remind_3d`, `drop` | marks it done, hides the question for three days, or takes the date off the list (status `dismissed`) |

`open_web` never changes anything; it returns the page to fix the item on. Resolving a source on its own
page (review page, Tribe inbox, split page, date list, retry button) closes the matching question too.
Items that were open before this existed are created by the Celery task
`app.tasks.attention_backfill.backfill_attention_items` (safe to run more than once).

**GET** `/api/attention/review` returns `{"total": n, "more": false, "items": [...]}`: the documents of the current round
to check, each with `question_id`, `file_id`, `filename`, `created_at` and `why` (what is doubtful). `more` says that
others can wait. `/api/attention/delivery?asked=true` limits that list to the current round in the same way.

**GET** `/api/attention/items` returns `{"total": n, "can_wait": n, "items": [...]}` with the open questions of the
signed-in person and of the Tribes they administer. By default (`level=round`) these are the at most 10 most urgent
ones; `level=wait` returns those that can wait and `level=all` both. `can_wait` counts the questions that can wait.
Each item has `level` (`now`, `important` or `wait`, see [Decision cards](NewInterface.md#decision-cards)), `id`, `kind`, `file_id`, `question`,
`options` (`key`, `label`), `later` (`key`, `label`), `agent_may_answer`, `due_at`, `state`, `url` and
`still_open_since` (set once an unanswered question came back). Texts come in the reader's language.
For a decision card each option also has `consequence` (one sentence about what the answer does), and the item has
`background` (what is known, such as sender and date), `recommended` (the `key` of one option or `null`) and `reason`
(set whenever `recommended` is; it can also say what is wrong without a recommendation). A question about details has
`fields` (`key`, `label`, `value` and `doubt`, empty when nothing speaks against the value), one about a failed delivery
has `problems` (`place`, `cause`, `text` and the storage's own `message`). `lines` holds further facts, one sentence each
(the passage of the letter with the date, the files of a waiting mail, the letters of a stack), and `parts` the first 12
letters of a stack (`start`, `end`, `text`, `unsure`). An answer that cannot help is left out of `options`: `retry`, for
example, while every storage refuses the sign-in.
`thumbnail` tells whether a picture of the document may be shown (for a question about who gets a letter not when it is private or
from protection level D1 on), `document` is its name, `web_only` that the answer is given on the web page. `order=oldest` sorts by age instead of due date within each level,
`first=<id>` puts one question before all others, `limit` shortens the list; `total` counts all of the chosen level.
Questions about documents in the trash are left out.

Every question also takes `later_1d`, `later_3d` and `later_7d`: they hide it for that long and keep it open. An
unanswered question comes back after 3 days, then after 7 days, then every 14 days (#1635), as long as it is not one
that can wait. Coming back never
changes the document: nothing is retried, split, assigned or handed to someone else.

**POST** `/api/attention/items/{id}/answer` with `{"answer_key": "ok"}` answers it and returns the item,
`result` (for example `url` for `open_web`) and `confirmation`, one sentence about what happened. `404` when the item is not yours, `409` when it was already
answered, `422` when the key is not one of its answers. A limited API token needs the scope `questions:answer` for this route
and cannot list the questions.
Questions of assistants also take `"text"`, the person's own words (`answer_key` `own_words` without one of the
options), and `answer_key` `dismiss`. Assistants answer over [MCP](MCP.md).

**POST** `/api/attention/item-groups/answer` with `{"item_ids": [1, 2, 3], "answer_key": "ok"}` gives up to 200
questions the same answer; each one is checked and answered on its own (#1931). It returns `done` and `settled` (ids;
settled means answered somewhere else before), `failed` (`id` and `title` of the questions that stay open; the title is
empty when the question is not yours) and `confirmation`. Only kinds whose answers can be taken back are accepted:
`review`, `split` and `fact_due`. **POST** `/api/attention/item-groups/undo` with `{"item_ids": [...]}` opens them
again and returns the same fields. When the answer splits scans, the result also has `undo_seconds`: after that time the
split cannot be called off any more. API tokens with limited scopes cannot use either route.

**POST** `/api/attention/missing-page/{file_id}/keep` settles "a page is missing" for one of your own letters, so
that nobody asks again. **GET** `/api/attention/letters/{file_id}/mark` returns where the words that point to a person
stand on the first page (`left`, `top`, `width`, `height` in percent). Both serve the question page of the
[new interface](NewInterface.md).

#### Answer links

A link `/a/<token>` lets one person answer one question without signing in (#1586). Mails, calendar entries and
one-way notifiers use it; `app.utils.answer_links.issue_answer_link(db, item, recipient_owner_id)` creates one.

- The link works once, for 14 days, for that person and that question. Only the hash of its secret is stored.
- Opening it changes nothing, because mail programs open links on their own. `?o=<key>` highlights an answer.
- Private documents and those from protection level D1 on are not named; the page offers the sign-in instead.
  Page pictures of a split proposal appear up to level C only.
- Answers to `review`, `split` and `fact_due` and every "remind me later" can be taken back on the confirmation page
  for 24 hours.
- Unknown, expired, used and settled links all get the same page. The page creates no session.
- `open_web` and questions about tax entries need a sign-in.

#### Delivery plan

**GET** and **PUT** `/api/user-notifications/plan` read and set when open questions reach the signed-in person:
`{"digest_enabled": true, "digest_hour": 7, "quiet_from": null, "quiet_to": null, "push_enabled": true}`. Hours are
0 to 23 in `REMINDER_TIME_ZONE`. See [Questions by mail and push](NotificationsSetup.md#questions-by-mail-and-push).

### Questions from assistants

**POST** `/api/agent-questions` (scope `questions:write`) asks the user a question:

```json
{
  "key": "gap-2026-11-12",
  "question": "Is there a receipt for this purchase?",
  "options": [{"label": "I will upload it"}, {"label": "There is none"}],
  "document_ids": [],
  "amount_cents": 4700,
  "currency": "EUR",
  "date": "2026-11-12",
  "person": "Alex"
}
```

Only `key`, `question` and two to four `options` are required. An option may have a `consequence` (one
sentence, at most 200 characters) and `"recommended": true`; at most one is recommended, together with a `reason` of the
question. The answer is `201` for a new question and `200` with
the existing one, including its answer, when the key was used before. With `tax_item_id` an option may carry a
decision for that tax entry: `{"label": "Yes, for work", "tax": {"purpose": "business", "share_percent": 50}}` or
`{"label": "No", "tax": {"counts": false}}`. It is stored when the user picks the option on the web page; no API
token can do that. `422` for a document or tax entry the caller cannot see, or while 50 questions are waiting.

**GET** `/api/agent-questions?state=answered&key=…&limit=50&offset=0` lists the questions with `state` (`open`,
`answered`, `dismissed`), `answer`, `answer_text` and `answered_at`, newest first. `key` can be repeated.

### Saved PDF passwords

Use HTTPS and authenticate as the account owner. These routes never return passwords or ciphertext. Shared editors can still enter a one-time password, but saved credentials can only be used on the caller's own files.

| Method and path | Request and result |
|---|---|
| `GET /api/pdf-passwords` | Array of `id`, `label`, `created_at`, `last_used_at` and `use_count`. Use `?labels_only=true` to export just a JSON array of labels. |
| `GET /api/pdf-passwords/locked` | Your own PDFs that still wait for a password, newest first: `id`, `name`, `file_size` and `created_at`. Send the IDs to `POST /api/files/unlock-batch` with `try_saved` to check the saved passwords again. |
| `GET /api/pdf-passwords/preferences` | Returns `{"auto_save": false}` until the account opts in. |
| `PATCH /api/pdf-passwords/preferences` | Set `auto_save` to a boolean. Disabling it leaves existing entries intact. |
| `POST /api/pdf-passwords` | Supply `label` (1–120 printable characters) and `password` (1–256 characters). Returns the new entry with 201. |
| `PATCH /api/pdf-passwords/{id}` | Supply only `label`. Returns the updated entry. Delete and recreate to change the secret. |
| `DELETE /api/pdf-passwords/{id}` | Removes the entry and returns 204. |

Foreign and unknown IDs return 404. A duplicate label or unavailable encryption returns 409. Malformed input returns 422 without echoing the submitted values. Never put credentials into labels, URLs or request logs. On single-user installations the fixed account owns all saved entries.

### Process Control

**POST** `/api/files/{file_id}/unlock`

Send a JSON body containing `password` (a string of 1–256 characters) over HTTPS. This action
requires editor access. By default a typed password is used only for this request unless you specify `save_as`.
With automatic saving enabled, a successful typed password on your own document is saved
under your chosen label or an automatically generated one. An existing password keeps its label.
Failed attempts and one-time entries on documents shared with you are never saved.
A successful response means the unencrypted copy is durable and processing has been queued.

For your own documents you can include `save_as` with a descriptive label. The password is saved
encrypted with the first successful unlock in the request, even if queue publication subsequently fails.
Alternatively send `{"password_id": 7}` to use one of your saved entries or `{"try_saved": true}`
to check saved entries in order of most recent use. Supply exactly one password source.

```json
{"status": "queued", "file_id": 42, "task_id": "example-task"}
```

Missing or unreadable files return 400, unavailable documents or insufficient access return 404,
and an already unlocked or unencrypted PDF returns 409. Oversized files return 413. Invalid input
and wrong passwords return 422. If publication fails after unlocking, the 503 message directs you
to `POST /api/files/{file_id}/reprocess`. Both files remain available and the retry uses the unlocked copy.

**POST** `/api/files/unlock-batch`

Send the same password choice as for a single document and optionally `file_ids`, an array of up to 200 IDs belonging to
the signed-in user. Missing or null `file_ids` uses up to 200 password failures from the user's
failed work list. An empty array does nothing. Repeated IDs are tried once. Successful copies
are queued at low priority, with at most two active work-list tasks per account.

```json
{
  "unlocked": [42],
  "wrong_password": [43],
  "errors": [{"file_id": 44, "error": "The stored PDF could not be found."}]
}
```

Both endpoints share a fixed window of 100 attempts per document owner every 5 minutes.
Each file tried consumes one attempt. A single `try_saved` request checks the owner’s saved entries
per file in order of most recent use, stopping at the first match. All such checks in one
request share a deadline of 20 seconds or the configured automatic budget, whichever is longer.
A timeout returns 503 for a single file or an entry in the batch error list. Select one label
to try a specific entry. Automatic checks on new files have their own time and size limits.
A 429 response includes `Retry-After` in seconds.
For a batch, it also includes the three result lists above. Entries not tried because of the
limit appear under `errors`. Only retry the remaining documents after the window resets.

The original file hash continues to identify duplicate uploads. The original directory must
support hard links. The server flushes the temporary file, publishes it with an atomic link
that cannot overwrite an existing destination, then removes the temporary name. A collision
returns 409 and preserves the existing file. After successful processing,
the worker removes the encrypted sibling only when it can verify both files and no legal hold
applies. It retains files outside the original directory, including old staging copies, and
leaves files with missing or mismatched verification data for operator review.

**POST** `/api/files/{file_id}/reprocess`

An editor can reprocess a document using its current quality level by omitting the body. To request a specific level, send a JSON body such as `{"quality_level":"gruendlich"}`. Read `quality_level` and `next_quality_level` from `GET /api/files/{file_id}` first. Only the current key and the adjacent higher key are accepted. A null next key means an upgrade is unavailable. The response exposes no model identifiers. Automatic jobs and pipeline retries use the configured default.

**Response**:
```json
{
  "status": "success",
  "message": "File queued for reprocessing",
  "file_id": 123,
  "filename": "invoice.pdf",
  "task_id": "a1b2c3d4-e5f6-7g8h-9i0j-k1l2m3n4o5p6"
}
```

**Error Responses**:
- `404`: File not found
- `400` for a missing source, unknown level, downgrade or jump
- `409` when AI processing is disabled for this document

**GET** `/api/files/{file_id}/page-turns`

Says how the pages stand now, relative to the original: `pages` (number of pages in the original), `arrangement` (all pages that stay, in their order, each with `page`, `turn`, `mirror` and `crop`), `as_scanned`, `empty` (pages that look empty), `can_crop` (PDFs only) and `state`. With `full: false` the pages can only be turned. Owner and editors only. **GET** `/api/files/{file_id}/page-turns/pages/{page}/picture?width=400` returns a page of the original as a PNG.

**POST** `/api/files/{file_id}/page-turns`

Changes pages by hand and runs the whole processing again. Owner and editors only. The original file is not changed. Send all pages that stay, in their order, with the `state` from the last `GET`:

```json
{
  "pages": [{"page": 3, "turn": 90}, {"page": 1, "mirror": true, "crop": [0, 0, 1, 0.8]}],
  "as_scanned": false,
  "state": "..."
}
```

`page` is the number in the original. A page is first cropped (left, top, right and bottom of the part that stays visible, from 0 to 1, at least a tenth of the page), then mirrored left to right, then turned clockwise. The cropped part is only hidden and stays in the file. `as_scanned` leaves out the automatic straightening and cropping.

To only turn pages, send clockwise angles (90, 180 or 270) by page number, relative to the page as the thumbnail shows it now. Pages you leave out stay as they are:

```json
{"turns": {"1": 90, "3": 180}}
```

**Response** (`202`): `{"status": "queued", "file_id": 123, "task_id": "..."}`

**GET** `/api/files/{file_id}/text`

Says what can be corrected in the recognized text of a scan: `pages`, `ai` (suggestions are possible), `lost` (corrections whose line the last run did not find, each with `id`, `page`, `old` and `new`) and `state`. Owner and editors only, like all addresses below. `409` when the document has no PDF, is signed or is being processed.

- **GET** `/api/files/{file_id}/text/pages/{page}` returns `lines`, each with `text`, `box` (left, top, right and bottom as parts of the page) and `words`. `can_correct` is `false` when the page has visible text of its own.
- **GET** `/api/files/{file_id}/text/pages/{page}/doubts` reads the page once more on this server and returns the `words` the OCR is not sure of, those with digits first: `line`, `word` (both from 0) and `read` (the other reading, or `null`).
- **POST** `/api/files/{file_id}/text/pages/{page}/suggestions` sends the text of the page to the AI and returns `lines` with `line` and `text`. It changes nothing. `409` when AI is off for the document.

**POST** `/api/files/{file_id}/text`

Saves corrected lines of one page. The original file and the picture are not changed. An empty `text` takes the line out. `forget` drops lost corrections by their `id`. `409` when the pages or a line changed since `GET`.

```json
{
  "page": 1,
  "state": "...",
  "lines": [{"line": 2, "old": "Total 8.40 EUR", "text": "Total 3.40 EUR"}],
  "forget": []
}
```

**Response** (`202`): `{"status": "queued", "file_id": 123, "state": "..."}`. The filed PDF and the search follow in the background.

**Error Responses**:
- `404`: File not found, or you may not edit it
- `409`: The document is being processed, has no usable or a password-protected file, has more than 100 pages, is signed, changed in the meantime, or is split into letters and would get another order
- `503`: The processing could not be started; nothing was changed

**GET** `/api/files/{file_id}/versions`

Returns the received file first, then every version in `versions`: `number` (0 is the original), `name`, `title`, `at`, `changes` (made by a person), `automatic` (made by DocuElevate), `current`, `can_use`, `open_url` and `download_url`. `sources` says from which pages of a scan or of other documents it was made, and which of them were `turned`, `mirrored` or `cropped` for it. For a scan that was split, `made` lists its `letters` (`pages`, and `title` and `url` for those the caller may open) the `unused` pages, and under `earlier` the letters of former divisions that the caller may open. Documents from before versions were kept have `number: null`.

For a document that came with a mail whose file is kept, the first entry of `sources` is that mail (`kind: "mail"`). **GET** `/api/files/{file_id}/mail` returns the mail as an `.eml` file, and with `?stamped=true` together with its time stamp in one `.asics` container (`404` without a stamp that fits the mail). Only for the person who owns all documents of the mail.

**GET** `/api/files/{file_id}/versions/{number}/file` returns the file of one version, with `?download=true` as an attachment. `.../{number}/pages` returns its number of pages and `.../{number}/pages/{page}` one page as a PNG.

With time stamps switched on, each version also has `stamps` (`label`, `at`, `issuer`, `url`) and `stamp_waits`, which is true while a change has no stamp yet. **GET** `/api/files/{file_id}/versions/{number}/proof` returns a ZIP file with the version, `record.json` and the time stamp on that record (RFC 3161). It answers `404` when there is no stamp or when the file or its history no longer fits it.

**GET** `/api/files/{file_id}/versions/proof` returns one ZIP file for somebody without DocuElevate: the received file, the present version, their time stamps and certificates, `proof.pdf`, `check.txt` with the `openssl` commands, `versions.json` and `SHA256SUMS`. `?every=true` adds all versions, `?sources=true` the scan or the documents the pages came from, as far as the caller may see them. `404` when nothing of the document has a time stamp, `409` when a file, its history or a stamp is not what was noted; `detail` names it. See [the how-to](howto/ArrivalTimeStamps.md#give-the-proof-to-somebody-else).

**POST** `/api/files/{file_id}/versions/{number}/use`

Makes a new version with the content of an earlier one and replaces the copies at the destinations in place. Owner and editors only. No version is removed.

**Response**: `{"status": "done", "file_id": 123, "message": null}`; `message` says when the copies could not be replaced.

**Error Responses**:
- `404`: File or version not found, or you may not edit it
- `409`: The document is being processed or signed, the version is in use already, is not a PDF, or its stored file is gone or was changed

**POST** `/api/files/{file_id}/reprocess-with-cloud-ocr`

Reprocess a specific file with forced Cloud OCR, regardless of embedded text quality. This is useful for documents with low-quality embedded text or when higher quality OCR is needed.

**Response**:
```json
{
  "status": "success",
  "message": "File queued for Cloud OCR reprocessing",
  "file_id": 123,
  "filename": "invoice.pdf",
  "task_id": "a1b2c3d4-e5f6-7g8h-9i0j-k1l2m3n4o5p6",
  "force_cloud_ocr": true
}
```

**Error Responses**:
- `404`: File not found
- `400`: Neither original nor local file found on disk (cannot reprocess)

**Note**: This endpoint forces Azure Document Intelligence OCR processing even if the PDF contains embedded text. The original file (if available) is used for reprocessing to ensure the highest quality result.

### Bulk Operations

**POST** `/api/files/bulk-delete`

Move multiple file records to the trash in a single request. They stay restorable until the trash
retention (`TRASH_RETENTION_DAYS`, default 30 days) has passed. `DELETE /api/files/{file_id}` works the same way for one record.

With the query parameter `copies=true` (default `false`) both also delete the copies at the owner's own storage
destinations. A worker does that about 20 seconds later; restoring the document brings the copies back.

**POST** `/api/files/copies` with `{"file_ids": [1, 2]}` says beforehand what that means:
`{"places": ["My Dropbox"], "staying": ["My mail"], "others": false}`. `places` are destinations the copies can be
deleted from, `staying` those where they stay, `others` tells whether somebody else received a copy.

**Request body**: JSON array of file IDs

```bash
curl -X POST "http://<your-instance>/api/files/bulk-delete" \
  -H "Content-Type: application/json" \
  -d '[1, 2, 3]'
```

**Response**:
```json
{
  "status": "success",
  "message": "Moved 3 file records to the trash",
  "deleted_ids": [1, 2, 3],
  "trashed_ids": [1, 2, 3],
  "retention_days": 30,
  "bulk_action": {
    "operation_id": "270df38f-225e-43bb-8070-7b88676bd8f0",
    "action": "delete",
    "state": "completed",
    "updated_count": 3,
    "updated_ids": [1, 2, 3]
  }
}
```

### Trash

**GET** `/api/trash` lists your documents in the trash (newest first, at most 500) with `deleted_at` and `purge_after`.
`copies` lists what happened at each destination: `place`, `state` (`open`, `working`, `removed`, `missing`, `kept`,
`failed`) and for `kept` a `reason` (`changed`, `unclear`, `shared`, `no_trash`, `blocked`). `copies_left` names the
destinations where copies can still be deleted. `proof_for` counts the other documents for which the received file stays
as proof: letters cut from this scan, and documents from the same mail. `kept` lists the originals of scans that were
deleted for good while letters made from them exist (`id`, `filename`, `received_at`, `letters`, `stamped`).

**GET** `/api/trash/{file_id}/original` downloads such a kept original, with `?stamped=true` together with its time stamp in one ASiC-S container. Only its owner can do that.

**POST** `/api/trash/copies` with `{"file_ids": [1, 2]}` deletes those copies, or tries again after a failure.

**POST** `/api/trash/restore` with `{"file_ids": [1, 2]}` puts documents back.

**POST** `/api/trash/delete` with `{"file_ids": [1, 2]}` deletes documents for good, including their files in `WORKDIR` (a file that another document uses stays), and with their comments, annotations, shares, links and review questions. It needs
`ALLOW_FILE_DELETE` and refuses documents under legal hold or whose copies are still being deleted (`409`). Only documents in your own trash are accepted;
any other ID returns `404`. The original of a scan with letters made from it, and a mail with other documents, stay as proof;
`"with_original": true` removes them too and also accepts the IDs listed under `kept`.

**Error Responses**:
- `403`: File deletion is disabled in configuration
- `404`: No files found with the provided IDs

---

**POST** `/api/files/bulk-reprocess`

Queue multiple documents at low priority. Send `{"file_ids":[1,2],"step_up":true}` to advance each document one level from its own current choice. The `at_top` array reports IDs that already had the highest level and were queued again there. A plain array of IDs and `{"file_ids":[1,2]}` keep the current levels. A missing editor grant returns 404. Any document excluded by AI policy returns 409 before the batch starts.

**Response**:
```json
{
  "status": "success",
  "message": "Successfully queued 2 files for reprocessing",
  "at_top": [],
  "processed_files": [
    {"file_id": 1, "filename": "a.pdf", "task_id": "abc123"},
    {"file_id": 2, "filename": "b.pdf", "task_id": "def456"}
  ],
  "errors": [],
  "task_ids": ["abc123", "def456"],
  "bulk_action": {
    "operation_id": "c890a789-0318-4979-b92f-34d917d821be",
    "action": "reprocess",
    "state": "queued",
    "updated_count": 2,
    "updated_ids": [1, 2]
  }
}
```

The `operation_id` is durable and can be used to recover progress after navigation or a page reload.

**GET** `/api/bulk-operations/{operation_id}`

Return the latest state of a bulk operation owned by the current user. Admins may inspect any operation.

```json
{
  "operation_id": "c890a789-0318-4979-b92f-34d917d821be",
  "action": "reprocess",
  "state": "running",
  "total_items": 2,
  "completed_items": 1,
  "failed_items": 0,
  "created_at": "2026-07-12T10:15:00+00:00",
  "updated_at": "2026-07-12T10:15:05+00:00"
}
```

---

**POST** `/api/files/bulk-reprocess-cloud-ocr`

Queue multiple files for reprocessing with forced Cloud OCR (Azure Document Intelligence). Useful for files that have missing or low-quality OCR text.

**Request body**: JSON array of file IDs

**Response**:
```json
{
  "status": "success",
  "message": "Successfully queued 2 files for Cloud OCR reprocessing",
  "processed_files": [
    {"file_id": 1, "filename": "a.pdf", "task_id": "abc123"}
  ],
  "errors": [],
  "task_ids": ["abc123"]
}
```

---

**GET** `/api/files/{file_id}/delivery-options?destination=upload_to_user_integration_7`

Returns `modes`, the processed `file_size` in bytes and `limit_bytes` (null when the limit is
only available during delivery). Email limits apply to the entire serialized message.
An editor can choose a supported mode for a failed delivery only.

**POST** `/api/files/{file_id}/redeliver`

```json
{"destination": "upload_to_user_integration_7", "mode": "shrink"}
```

Choose `as_is` to bypass optimization, `shrink` for a smaller PDF, `split` for numbered
parts or `link` to send an authenticated HTTPS link. The override applies to this
delivery and its retries. Success clears it. The response includes the upload task ID.
A 400 response lists supported modes under `detail.modes`. Inaccessible documents or
destinations return 404. Active, completed or uncertain deliveries return 409. This includes an unknown
Notion page creation outcome. Check the destination before reconciling the
failed step. In multi-user mode retries require the stored processed file.
Strict personal routing also applies to retries.
Retries use the processed file and never run OCR or metadata extraction.

**POST** `/api/files/skip-delivery`

Skip one failed destination for up to 500 of your own documents. Use the complete
upload step name as the destination.

```json
{"file_ids": [15, 21], "destination": "upload_to_user_integration_7"}
```

The response `{"skipped_ids": [15]}` contains only the IDs changed by this call.
Failed steps become `skipped` with the acting account and UTC date recorded in
`error_message`. Other steps, pending uploads and successful deliveries are unchanged.
Repeating a completed skip returns an empty list. Unknown documents, documents
belonging to another account, missing destinations and insufficient editing rights
return 404 without changing any document in the request.

**POST** `/api/files/bulk-redeliver`

Send failed destination uploads again without running OCR, AI extraction or embedding. The already processed file is used. Only upload steps in state `failure` are queued (with `include_pending`, also uploads stuck in `pending` for more than 60 minutes). Each queued step goes back to `pending`, so running the action twice does not queue the same delivery twice. A personal destination that already has the document is skipped with an error entry. At most 5,000 files per call.

**Request body** (all fields optional, but at least files or one filter are required):
```json
{
  "file_ids": [1, 2, 3],
  "destination": "upload_to_dropbox",
  "since": "2026-11-28T00:00:00Z",
  "until": "2026-11-30T00:00:00Z",
  "include_pending": false
}
```

`destination` is an upload step name such as `upload_to_paperless` or `upload_to_user_integration_7`.

**Response**:
```json
{
  "status": "success",
  "message": "Queued 2 deliveries for 2 files",
  "queued": [
    {"file_id": 1, "filename": "a.pdf", "destination": "upload_to_dropbox", "task_id": "abc123"}
  ],
  "errors": [],
  "task_ids": ["abc123"],
  "bulk_action": {"operation_id": "…", "action": "redeliver", "state": "queued"}
}
```

---

### Split proposals for multi-letter scans

A batch scan often holds several letters in one PDF. DocuElevate can propose where one document ends and the next begins. A proposal never changes a file, a share or a destination. A scan is split in three cases only: automatically for new uploads when `SPLIT_ON_INGEST_ENABLED` is on (see below), when a person asks for it on the review page (`POST /api/document-splits/{file_id}/apply`), or when a person answers the question about the scan with `correct`.

How a proposal is made:

1. Rules look for letter starts, page numbering ("Seite 2/4"), separator sheets (`TRENNBLATT`) and letterhead changes.
2. A scan without a text layer is first read page by page with Tesseract (`SPLIT_PAGE_OCR_ENABLED`, on by default).
3. When the rules find more than one document or are unsure about a page, the AI model decides the final boundaries for the whole scan (`SPLIT_AI_REVIEW_ENABLED`, off by default; model `SPLIT_AI_MODEL`). The stored proposal then has `"decided_by": "ai"` and keeps the rule result under `rules`. If the AI answer is unusable or its confidence is below 0.6, the file is marked `needs_review`.

Detection reads the text layer of each page and uses deterministic signals: separator sheets ("Trennblatt"), page numbering that restarts ("Seite 1 von 3", or "Seite 1" at the end of a header or footer line) or continues, the start of a letter (salutation, subject line, address block, date) and the closing of the previous one ("Mit freundlichen Grüßen"), and a change of letterhead. Blank pages, such as the empty back side of a duplex scan, are left out of every part and never count as a boundary on their own. Pages where the signals disagree are marked `ambiguous`, and the proposal gets `needs_review`. Page numbers in proposals are zero-based.

**Separator sheets win.** When a scan contains at least one separator sheet (a page with little text that says `TRENNBLATT`, `Trennseite`, `separator sheet` or similar), the scan is split exactly at the separator sheets and nowhere else. Separator sheets and blank pages at the edges of a part are left out. The proposal is `proposed` with confidence 1.0 and detail `separator_sheets` (`separator_sheets_page_ocr` for scans without a text layer); the other heuristics and the AI review are skipped, so no AI call is made.

**Separator sheets with a QR code.** Signed-in users print separator sheets at **Account → Separator sheets** (`/account/separator-sheets`), or with `GET /api/separator-sheets.pdf?count=N` (1–100, default 20; returns `application/pdf`). Each A4 page carries the word `TRENNBLATT` and a QR code with the payload `DE-SEP:1:<sheet_id>` (`sheet_id` = 12 random URL-safe characters; no user id, URL or personal data). The split check renders every page and looks for these codes (`SPLIT_SEPARATOR_CODES_ENABLED`, time budget `SPLIT_SEPARATOR_CODE_TIMEOUT_SECONDS`), so detection does not depend on OCR quality. A page with such a code is a separator sheet whatever its text says; when one is found the detail is `separator_codes` (`separator_codes_page_ocr`). When the time budget runs out or the check fails, the scan falls back to the printed word. Sheets are disposable: print, put one between two documents, scan the stack, shred.

**Separator sheets for a person.** When the account belongs to a shared Tribe, the print page offers a **For** choice (`recipient=<tribe_id>:<user_id>` on `GET /api/separator-sheets.pdf`). Everyone may print for themselves; a Tribe admin may print for every member of the Tribe; anything else is `403`. The sheet ids are then stored in `separator_sheets` (the QR code still holds only the id) and the sheet shows "For: <name>" in plain text. When a scan is split, each part takes the sheet directly in front of it (only blank pages may lie between); a scan with one document behind one such sheet counts as a whole. The person becomes a recipient of the document (`document_recipients`) if, at that moment, both the person and the scan owner are members of the sheet's Tribe. The document then lies with the people on the sheet, like a letter addressed to them on the split page: they can read it, and it is also delivered to their own active destinations. Its owner stays the owner, still gets their own delivery, can open it and can bring it back; when the owner is on the sheet too, it lies with them as well. Tribe and privacy do not change. Nobody gets access to a private document; a copy of it goes only to recipients of sheets its owner printed.

**Copies for the owner.** `GET /api/tribes/{tribe_id}/delivery-settings` returns `{"tribe_id": …, "file_owner_copies": true}` to members; `PUT` with `{"file_owner_copies": false}` changes it (Tribe admins, otherwise `403`; outsiders get `404`). When it is off, a letter addressed only to other members skips its owner's destinations, as long as at least one recipient has an active destination. Letters that are also for their owner, and documents without an addressee, are delivered as before. Retrying a delivery by hand is not affected.

**Removing a member.** `DELETE /api/tribes/{tribe_id}/members/{membership_id}` (Tribe admins, `204`) and `DELETE /api/admin/tribes/{tribe_id}/members/{user_id}` (operator) end a membership. The documents the person owns in the Tribe move to their personal space in the same step, those in the trash included. The other members no longer see them, unless a document was shared with them by name; private documents stay private. Post in the Tribe inbox that still waits for a person stays in the Tribe. `GET` on the same path with `/departure` returns `{"documents": n}`, the number of documents the others lose sight of (private ones are not counted). The last admin cannot be removed (`409`). Every removal is stored with its documents; the operator can take the move back with [`docuelevate tribe-departures`](CLIGuide.md#tribe-departures-who-was-removed-from-a-tribe).

**One colour per person.** Every member of a Tribe has a colour (`color` in `GET /api/tribes/{tribe_id}/members`). New members get one nobody in the Tribe has yet. `PUT /api/tribes/{tribe_id}/members/{membership_id}/color` with `{"color": "mint"}` changes it: a Tribe admin for everyone, members for themselves; `409` when somebody else has it and another colour is free. Names: `peach`, `sky`, `sun`, `mint`, `lavender`, `rose`, `leaf`, `stone`. Separator sheets for people carry a band in their colours at the top and bottom, one field per person. The QR code stays black and white, and the name is printed too, so the sheets also work from a black-and-white printer.

Put each person's sheet immediately **before** their letter. A letter before the first sheet has no sheet recipient. A sheet from a different tenant, or a different Tribe for a shared inbox, still separates the letters and grants no delivery. The worker keeps the sheet ID with each part across retries. The split proposal API omits recipient sheet IDs and internal worker data.

**Several people or the whole Tribe.** `recipient` may be repeated (up to 20 values, all of one Tribe, else `403`), and `<tribe_id>:*` means everyone in the Tribe (any member may print it). A sheet for several people stores them in `separator_sheets.recipient_ids` (`audience=person`); a sheet for everyone stores `audience=tribe` and reaches whoever is a member when the sheet is used.

**Tribe sources and the Tribe inbox.** A document from a source bound to a Tribe (`"scope": "tribe"`, its owner still an admin of that Tribe) is placed in that Tribe with `tribe_intake=true`, `assignment_pending=true` and `is_private=true`, because every member can read a Tribe's non-private documents. Behind a sheet for people, the first person becomes the owner (still private) and the others become recipients; behind a sheet for everyone, the document stays with the source owner and becomes visible to all members, who all get a copy. Without a sheet it waits in the Tribe inbox and is delivered to the source owner's destinations and, as recipients, to the other Tribe admins. Split stacks are represented by their parts. Tribe admins only:

| Endpoint | Purpose |
|---|---|
| `GET /api/tribes/{tribe_id}/inbox?limit=&offset=` | Waiting documents (`items`, `total`) and the Tribe's `members`. Page: `/tribe/<tribe_id>/inbox`. |
| `POST /api/tribes/{tribe_id}/inbox/{file_id}/assign` | Body `{"user_ids": [...]}` (members; the first owns it) or `{"everyone": true}`. `404` if the document is not waiting in this Tribe, `400` for non-members. An already processed document is delivered to the people who did not have it yet. |
| `GET /api/tribes/{tribe_id}/inbox/learned` | Numbers learned per member: `kind` (`iban`, `customer`, `contract`, `insurance`, `tax`), `hint` (last four characters), `hits`, `ambiguous`. |
| `DELETE /api/tribes/{tribe_id}/inbox/learned/{id}` | Forget one learned number. |

**Self-learning routing.** When a Tribe intake document belongs to exactly one person (sheet or inbox assignment, private, no further recipients), the labelled customer, contract, insurance and tax numbers and valid IBANs in its text are learned for that person (deterministic regexes, no AI). Only an HMAC keyed from `SESSION_SECRET` and the last four characters are stored (`learned_identifiers`); rotating `SESSION_SECRET` starts learning afresh. Before delivery (`finalize_document_storage`), a waiting document whose recognised numbers all belong to one and the same member is given to that member, provided at least one of them is not an IBAN (an account only says who pays, so an IBAN alone only yields a suggestion); a number learned for two members is ambiguous and routes nothing. Documents routed this way are not learned from. Inbox items carry a `suggestion` when the numbers point to one member.

**Hand your documents to another Tribe member.** The owner of a document can make a fellow member of one of their Tribes its owner ("this is Julia's document, not mine"). Page: button "Give to someone else" on the document page and in the bulk bar of the document list (multi-user mode only).

| Endpoint | Purpose |
|---|---|
| `GET /api/files/owner-transfer/targets` | `targets`: `tribe_id`, `tribe_name`, `user_id`, `name` of every other member of your Tribes. Empty when you share no Tribe. |
| `POST /api/files/owner-transfer` | Body `{"file_ids": [...], "user_id": "...", "tribe_id": "...", "visibility": "private"\|"tribe", "deliver": true}`. All or nothing: `404` unless you own every document, `400` unless you and the person are both members of `tribe_id`, `409` for a legal hold. |

The documents move into `tribe_id` with the new owner. `visibility=private` (default) means only the new owner can read them, so you lose access; `tribe` makes them visible to every member. Deadlines and payments (`document_facts`) and tax items move with the document; your named shares are removed and your shared links revoked. Vector chunks are rebuilt for the new owner and the search payload refreshed. With `deliver`, a processed document is queued for the new owner's own destinations; copies already in your destinations stay. A private hand-over to one person also teaches the Tribe that person's numbers (see self-learning routing).

**POST** `/api/files/{file_id}/split-proposal`

Analyse one file now and store its proposal. Returns `status` (`single`, `proposed`, `needs_review`, `skipped` or `error`), `part_count`, `confidence` and `proposal` with `parts` (page ranges, reason, confidence) and `boundaries`. **GET** on the same path returns the stored proposal.

**POST** `/api/admin/document-splits/dry-run` (admin)

Queue the dry run over stored PDFs. It runs in batches in id order and queues the next batch itself, so it can be resumed with `after_id`. Files already analysed by the current detector version are skipped unless `force` is true.

```json
{"after_id": 0, "batch_size": 100, "owner_id": null, "force": false}
```

**GET** `/api/admin/document-splits/report?status=proposed&limit=50&offset=0` (admin)

Counts per status, the number of files that would be split (`files_to_split`), the number of documents they would become (`parts_total`), the last analysed file id, and a page of files. The list goes through the owner filter, so other users' private documents are counted but not listed.

#### Reviewing split proposals (`/files/splits`)

The page **Documents → Split proposals** (`/files/splits`) shows open proposals as page thumbnails grouped by part, so a person can judge them at a glance. It belongs to the user's documents, not to the system admin area: every user sees proposals for the documents the owner filter lets them see. Owners and editors of a document may judge it, and so may the admin of its Tribe; a Tribe admin never sees another member's private document. A click on a page opens it large; the arrow keys and buttons browse through the whole scan, across the parts. People cut and join parts there or in the overview, ask for a new calculation, and split the scan. Automatic checks (dry run, `POST /api/files/{file_id}/split-proposal`, which then answers `409`) never replace a proposal that a person judged or changed, or a scan that is split already. The documents page shows a link with the number of open proposals when there are any.

**GET** `/api/document-splits?review=open&status=all&limit=20&offset=0`

Proposals with status `proposed` or `needs_review`, newest file first. `review` is `open` (no verdict yet), `correct`, `wrong`, `later`, `split` (being split or split already) or `all`; `status` is `proposed`, `needs_review` or `all`. Returns `counts` per verdict, `total` and `items` with `file_id`, `filename`, `page_count`, `part_count`, `confidence`, `parts` (1-based `start`/`end`), `droppable` (pages that may be left out), `edited`, `recalculating`, `recalc_outcome`, `apply_failed`, `review`, `reviewed_at`, `can_review`, `can_apply` and `children` (the documents made from a split scan that the user can see). **GET** `/api/document-splits/{file_id}` returns one such item.

**POST** `/api/document-splits/{file_id}/review`

Store a verdict: `{"review": "correct" | "wrong" | "later" | null}` (`null` resets it). Returns `403` when the user may see but not judge the document.

With `wrong`, `people` (user ids, only from the owner of the scan) says whom the scan is for as one letter: it lies with them, they can read it and get a delivery copy. Name the owner too when it is for both. `null` takes that access back; a delivered copy stays.

**GET** `/api/document-splits/{file_id}/people`

Whom the pages of a scan that is not split yet name. Returns `people` (`id`, `name`, `color`; the owner first, then everyone the owner may address a letter to) and `pages`, one list per page with places in `people`. Reads the text layer, uses no AI and changes nothing. Both lists are empty for everybody but the owner and for scans of a shared intake.

**GET** `/api/document-splits/{file_id}/letters`

The letters a split scan became. Same rights as a verdict. Returns `status` and `letters`, each with `part` (its place in `parts`, from 0), `file_id`, `title` (empty until the letter has been read), `people` (`name` and `color`; only people in your own Tribes), `waiting` (still needs a person), `missing` (number of missing pages), `missing_page` (its number, when exactly one is known to be missing) and `path`. Letters you may not see are left out.

**POST** `/api/document-splits/{file_id}/start`

Prepare any PDF with two or more pages for a split by hand, also one that no check took for a stack. For the owner and editors (`403` otherwise). Returns `file_id` and `path`, the address of the split page. A document that counted as one piece starts as one part with all pages; an open proposal stays as it is. Uses no AI and splits nothing. `409` with a sentence for the person when the document is being processed, has no readable PDF or only one page.

With `?again=true` a scan that is split already gets a new division. `PUT .../parts` and `POST .../apply` then work on it; until it is applied, the scan and its letters stay as they are. Afterwards a letter whose pages did not change is the same document as before, new documents are made for the others, and the former letters stay until somebody deletes them. When the new letters cannot be written, the scan is split as before, and `GET /api/document-splits/{file_id}` returns the new division with `apply_failed` once more.

**PUT** `/api/document-splits/{file_id}/parts`

Store a division made by hand: `{"parts": [{"start": 1, "end": 2}, {"start": 3, "end": 6}]}` (1-based, in page order). Same rights as a verdict. `422` when ranges overlap or a page is missing; only pages the check itself left out (blank pages, separator sheets) may be missing. Nothing is split yet.

**POST** `/api/document-splits/{file_id}/keep-whole`

Body `{"keep": true|false}`. With `true` the whole scan stays a document of its own next to its letters: the new interface shows it on the start page and in the search, which otherwise leave out a scan that was split. Possible before and after the split, for the owner and editors (`403` otherwise, and for a shared Tribe inbox scan; `409` while the scan is being checked). A scan that was split right on intake was never read as a whole; it is then processed and delivered once like a new upload (`503` when that cannot be queued). Dates, payments and tax entries always come from the letters, never from the whole scan as well. `false` only hides the scan again; nothing is deleted. Items carry `keep_whole` and `can_keep_whole`.

**POST** `/api/document-splits/{file_id}/recalculate`

Ask for a new division: `{"hint": "fewer" | "more" | null}`. Same rights as a verdict. Runs in a worker (`202`); poll the item until `recalculating` is false. The AI model is told the rejected division and the hint, with the usual AI consent rules and one call per request. `recalc_outcome` is `changed`, `same`, `no_ai` (AI is off, rules only) or `failed` (the old proposal stays). `409` while a recalculation or a split is running.

**POST** `/api/document-splits/{file_id}/apply`

Split the scan now into the given `parts` (same body as `PUT …/parts`, two or more). A part can also have `people`: user ids of members of the owner's Tribe whom the letter is addressed to. It lies with them, they can read it and get a delivery copy, and the owner stays the owner and can open it. Name the owner too when a letter is for both. Only the owner may send `people` (`403`); somebody outside the Tribe gives `422`. Only the owner or an editor may do this, not a Tribe admin who is neither. Each part becomes a new document of the owner with `split_parent_id` set to the scan, and is processed and delivered like any new document. The scan and copies already delivered stay as they are; shares and extra recipients of the scan are not copied. Parts of a private scan are private. Returns `202` with status `applying`; a second call returns `409`. When the PDF cannot be read, the proposal returns to the list with `apply_failed`.

**POST** `/api/files/{file_id}/bring-back`

Take back a letter that is addressed to somebody else. Only for the owner (`403`). Ends the access of everyone it was addressed to; files already in their storage stay. Returns `taken_from`, the number of people. The setting `address_to_tribe` of a source, which addresses new letters on its own, does not touch the letter again.

**GET** `/api/files/{file_id}/pages/{page}/thumbnail?width=200`

Page `page` (1-based) of the PDF the split check read, rendered with `pdftoppm` as PNG (`width` 60–2400). Goes through the owner filter.

#### Merging single-page scans (`/files/merges`)

The opposite of a split: older scans sometimes hold one letter as several files, one page each. The page **Documents → Merge single pages** (`/files/merges`, linked from the split review page) looks through the user's own recent single-page files and proposes runs of them as one document, in page order. Only files of the same owner, Tribe, privacy flag and way in that arrived at most 10 minutes apart are merged. Signals: page numbers that continue across files ("Seite 1 von 3" … "Seite 3 von 3", confidence 0.95 when complete) or the same letterhead without a new letter start (confidence 0.6). A page that restarts the numbering, starts another letter or follows a closing ends the run. No AI is used. The documents page shows a link with the number of open proposals.

**POST** `/api/document-merges/scan`

Body `{"dry_run": true, "limit": 1000}`. Looks at the caller's `limit` most recent single-page files (at most 5000). With `dry_run` (default) nothing is stored; otherwise new proposals are stored once per set of files. No document, share or destination changes either way. Returns `candidates`, `proposals` (`file_ids`, `confidence`, `reasons`) and `stored`.

**GET** `/api/document-merges?status=proposed&limit=20&offset=0`

The caller's proposals, newest first. `status` is `proposed`, `applying`, `applied`, `rejected` or `all`. Each item has `id`, `status`, `confidence`, `reasons`, `files` (page order, with `filename`) and `merged_file_id` once the new document exists.

**POST** `/api/document-merges/{id}/apply`

Writes one PDF with the pages in order and hands it to the normal intake, which creates a new document with its own metadata and delivery. The source files stay stored and downloadable. Returns `202`; a second call does nothing. The new document keeps the privacy flag of its sources. `404` for proposals of other users, `409` for rejected ones.

**POST** `/api/document-merges/{id}/reject`

Marks the proposal as wrong; the same set of files is not proposed again.

#### Splitting new stack scans on ingest

With `SPLIT_ON_INGEST_ENABLED` (off by default), every newly ingested PDF with two or more pages is checked before OCR, metadata extraction and delivery. When the check returns `proposed` with a confidence of at least `SPLIT_ON_INGEST_MIN_CONFIDENCE` (default 0.6) on which the AI agreed in every vote (`SPLIT_ON_INGEST_AI_VOTES`, default 2), DocuElevate writes one PDF per document (`<name>_part01of03.pdf`, …) and processes each as a new file with `split_parent_id` set to the scan. The scan keeps its immutable original, its proposal gets the status `applied`, and its remaining steps are marked skipped, so it is never delivered. A proposal below that confidence is kept as `needs_review` (detail `below_ingest_threshold:…`). In every other case (`single`, `needs_review`, `skipped`, `error`, or a failure while writing the parts) the scan continues through the normal pipeline in one piece. Files that already exist are never split automatically (people can split them on the review page), and reprocessing a file does not trigger the check. Scans from IMAP mailboxes (for example scan-to-email from a multifunction printer) and bulk uploads get the check too, even though their intake creates the file record first; a retry of such an intake does not check the scan a second time. The proposal row doubles as an outbox: it is `checking` during the check and `applying` while the parts are handed on, and becomes `applied` only after every part is queued. The task acks late and retries when the broker refuses a message; the beat task `resume_stalled_splits` (every 15 minutes) restarts scans left in `checking` or `applying` for more than 20 minutes and deletes the part files under `workdir/tmp/split-<file_id>` once every part has its own immutable original. Resuming never queues a part that already has a file record.

---

**POST** `/api/files/bulk-download`

Download multiple files as a single ZIP archive. For each file, the processed version is preferred; falls back to the original. Files not found on disk are silently skipped.

**Request body**: JSON array of file IDs

**Response**: `application/zip` stream with `Content-Disposition: attachment; filename="docuelevate_bulk_<timestamp>.zip"`

```bash
curl -X POST "http://<your-instance>/api/files/bulk-download" \
  -H "Content-Type: application/json" \
  -d '[1, 2, 3]' \
  --output bulk_download.zip
```

**Error Responses**:
- `404`: No files found with the provided IDs, or none of the selected files exist on disk

### Document Ownership (Multi-User Mode)

These endpoints are available when `MULTI_USER_ENABLED=true`. Claiming requires existing
access to the non-private document through Tribe membership or an explicit same-tenant share.
The claim moves the document into the caller's personal Tribe. Neither instance admin status
nor `UNOWNED_DOCS_VISIBLE_TO_ALL` grants access to unshared documents in another Tribe.

---

**POST** `/api/files/{file_id}/claim`

Claim an unclaimed document (owner_id is NULL) for the current user.

```bash
curl -X POST "http://<your-instance>/api/files/42/claim"
```

**Response**:
```json
{
  "status": "success",
  "message": "Document claimed successfully",
  "file_id": 42,
  "owner_id": "alice@example.com"
}
```

**Error Responses**:
- `400`: Multi-user mode is not enabled
- `401`: Authentication required
- `403`: Document is already owned by another user

---

**POST** `/api/files/bulk-claim`

Claim multiple unclaimed documents at once. Already-owned documents are skipped.

**Request body**: JSON array of file IDs

```bash
curl -X POST "http://<your-instance>/api/files/bulk-claim" \
  -H "Content-Type: application/json" \
  -d '[1, 2, 3]'
```

**Response**:
```json
{
  "status": "success",
  "claimed_count": 2,
  "claimed_ids": [1, 3],
  "skipped": [{"file_id": 2, "reason": "already owned"}],
  "owner_id": "alice@example.com"
}
```

---

**POST** `/api/files/assign-owner`

**Tribe admins only.** Assign non-private, unclaimed documents to an existing member of
each document's Tribe. The documents stay in that Tribe. Omitting `file_ids` assigns all
eligible documents in every Tribe where the caller is an admin and the recipient is a member.

**Query Parameters**:
- `owner_id` (required): The user identifier to assign
- `file_ids` (optional): Repeat this query parameter for each document to assign.

```bash
# Assign specific files
curl -X POST "http://<your-instance>/api/files/assign-owner?owner_id=alice@example.com&file_ids=1&file_ids=2"
```

**Response**:
```json
{
  "status": "success",
  "message": "Assigned owner to 2 document(s)",
  "updated_count": 2,
  "owner_id": "alice@example.com"
}
```

**Error Responses**:
- `400`: Multi-user mode is not enabled
- `403`: The caller has no Tribe administrator role
- `404`: At least one requested file is ineligible. No files are assigned.

---

**GET** `/api/users/search`

Search known user identifiers from existing documents. Powers the autocomplete widget
in the settings page for the `DEFAULT_OWNER_ID` field.

**Query Parameters**:
- `q` (optional): Substring to match against known owner IDs (case-insensitive)
- `limit` (optional): Maximum results to return (default: 5, max: 20)

```bash
curl "http://<your-instance>/api/users/search?q=risti&limit=5"
```

**Response**:
```json
{
  "users": ["christianlouis"]
}
```

---

### Admin User Management

**Admin only.** These endpoints let administrators list all known users, view per-user statistics,
and manage per-user settings such as custom upload limits, display names, and blocked status.

---

**GET** `/api/admin/users/`

List all known users — anyone who has uploaded a document or has an explicit profile.
Returns aggregate document statistics merged with profile data.

**Query Parameters**:
- `q` (optional): Substring filter on user ID (case-insensitive)
- `page` (optional): Page number (default: 1)
- `per_page` (optional): Items per page (default: 25, max: 100)

```bash
curl "http://<your-instance>/api/admin/users/" \
  -H "Cookie: session=<admin-session>"
```

**Response**:
```json
{
  "users": [
    {
      "user_id": "alice@example.com",
      "display_name": "Alice Smith",
      "daily_upload_limit": 50,
      "notes": null,
      "is_blocked": false,
      "profile_id": 1,
      "document_count": 42,
      "last_upload": "2026-02-15T10:23:00"
    }
  ],
  "total": 1,
  "page": 1,
  "per_page": 25,
  "pages": 1
}
```

---

**GET** `/api/admin/users/detail?user_id=<id>`

Everything the admin account page shows for one account: plan, sign-in method and last sign-in, document counts
by state, storage and AI usage for the last 30 days, sources and destinations with their health, active sessions,
API tokens (prefix only) and the latest audit entries (without details). Never returns document names or contents,
integration config or credentials. `404` when nothing is known about the account.

**POST** `/api/admin/users/sessions/{session_id}/revoke` and **POST** `/api/admin/users/tokens/{token_id}/revoke`

Revoke one session or one API token of any account. Both are written to the audit log
(`admin.session_revoked`, `admin.api_token_revoked`). `404` when it is already revoked or does not exist.

---

**GET** `/api/audit-logs/export?format=csv`

Download the audit log as `csv` (default) or `json`, newest first, for administrators only. Takes the same filters as
`GET /api/audit-logs`: `action`, `user`, `resource_type`, `severity`, `since`, `until`. More than 100,000 matching
entries answer `413`: choose a shorter period. Each export is written to the audit log (`audit_log.export`).

---

**GET** `/api/admin/users/{user_id}`

Return profile and document statistics for a specific user.

```bash
curl "http://<your-instance>/api/admin/users/alice%40example.com"
```

---

**PUT** `/api/admin/users/{user_id}`

Create or update the admin-managed profile for a user. If no profile exists one is created.

**Request body**:
```json
{
  "display_name": "Alice Smith",
  "daily_upload_limit": 50,
  "notes": "VIP customer",
  "is_blocked": false
}
```

- `display_name` (optional): Human-readable name shown in the admin UI
- `daily_upload_limit` (optional): Per-user daily cap; `null` = use global default; `0` = unlimited
- `notes` (optional): Admin-only text notes
- `is_blocked`: When `true`, blocks new uploads from this user

---

**DELETE** `/api/admin/users/{user_id}`

Delete the admin-managed profile for a user. Documents owned by the user are **not** removed.
Returns `204 No Content` on success, `404` if no profile exists.

---

**POST** `/api/admin/users/{user_id}/payment-issue`

Report a payment issue for a user. Sends an admin notification (via configured Apprise channels) and
fires a `user.payment_issue` webhook event.  Use this endpoint when a payment processor (e.g.
Stripe, PayPal) sends a failed-charge notification or when a manual billing review identifies a
problem.

**Request body**:
```json
{
  "issue": "Card declined: insufficient funds"
}
```

- `issue` (required): Human-readable description of the payment problem (1–2048 characters)

**Response (200)**:
```json
{
  "acknowledged": true,
  "user_id": "alice@example.com",
  "profile": { ... }
}
```

**Error Responses**:
- `404`: User profile not found
- `403`: Admin access required
- `422`: Validation error (e.g. empty issue string)

---

**GET** `/api/admin/users/local`

List all local (email/password) user accounts with basic metadata.

---

**POST** `/api/admin/users/local`

Create a new local user account (admin-only, immediately active — no email verification required).

**Request body**:
```json
{
  "email": "user@example.com",
  "username": "alice",
  "display_name": "Alice Smith",
  "password": "securepassword",
  "is_admin": false
}
```

---

**PATCH** `/api/admin/users/local/{local_user_id}`

Update an existing local user account. Only the provided (non-null) fields are modified.
If the email is changed, the associated `UserProfile.user_id` is also updated automatically.

**Request body** (all fields optional):
```json
{
  "email": "newemail@example.com",
  "display_name": "Alice Wonderland",
  "is_admin": true,
  "is_active": false
}
```

**Error Responses**:
- `404`: Local user not found
- `409`: New email already taken by another account

---

**POST** `/api/admin/users/local/{local_user_id}/send-password-reset`

Send a password reset email to a local user on their behalf. Useful when a user is locked out.
Returns `{"sent": true}` on success or `{"sent": false, "reason": "..."}` when SMTP is not
configured or sending fails (never returns an error status so the admin always gets feedback).

**Error Responses**:
- `404`: Local user not found

---

**POST** `/api/admin/users/local/{local_user_id}/set-password`

Directly set a new password for a local user without requiring an email token (last resort when
email delivery is unavailable). The user should be advised to change their password after logging in.

**Request body**:
```json
{
  "password": "temporarypassword"
}
```

**Error Responses**:
- `404`: Local user not found
- `422`: Password shorter than 8 characters

---

**DELETE** `/api/admin/users/local/{local_user_id}`

Delete a local user account by numeric ID. The associated `UserProfile` is also removed. Documents
owned by this user are **not** deleted. Returns `204 No Content` on success.

---

### Local Authentication (self-service)

These endpoints are for local (email/password) users and do not require authentication.

**POST** `/api/auth/request-password-reset`

Send a password reset email. Always returns 200 to avoid leaking whether an email is registered.

**Request body**:
```json
{ "email": "user@example.com" }
```

---

**POST** `/api/auth/reset-password`

Set a new password using a valid reset token (received via email).

**Request body**:
```json
{
  "token": "the-token-from-email",
  "new_password": "newpassword",
  "new_password_confirm": "newpassword"
}
```

**Error Responses**:
- `400`: Token is invalid or expired
- `422`: Passwords do not match

---

**POST** `/api/auth/forgot-username`

Send a username reminder email. Always returns 200 to avoid leaking whether an email is registered.

**Request body**:
```json
{ "email": "user@example.com" }
```

---

### Settings Suggestions (Autocomplete)

**GET** `/api/settings/{key}/suggestions`

Return dynamic autocomplete suggestions for a setting. Providers attempt to
resolve values from cloud SDKs or installed tools and fall back to curated
static lists when unavailable.

**Supported keys**: `aws_region`, `azure_region`, `tesseract_language`,
`easyocr_languages`, `embedding_model`

**Query Parameters**:
- `q` (optional): Substring to filter suggestions (case-insensitive)
- `limit` (optional): Maximum results to return (default: 10, max: 50)

```bash
curl "http://<your-instance>/api/settings/aws_region/suggestions?q=east&limit=5"
```

**Response**:
```json
{
  "key": "aws_region",
  "suggestions": ["ap-east-1", "ap-northeast-1", "ap-southeast-1", "us-east-1", "us-east-2"]
}
```

**Error Responses**:
- `404`: No suggestion provider registered for the given key

### File Preview

**GET** `/api/files/{file_id}/preview`

Retrieve the file content for preview purposes.

**Parameters**:
- `version` (required): Either `original` or `processed`
  - `original`: Returns the immutable original file from the original directory
  - `processed`: Returns the file after metadata embedding from the processed directory

**Response**: Returns the file content with appropriate MIME type for browser display.

**Example**:
```bash
# Preview original file
curl "http://<your-instance>/api/files/123/preview?version=original"

# Preview processed file
curl "http://<your-instance>/api/files/123/preview?version=processed"
```

**Error Responses**:
- `404`: File not found in database or on disk
- `400`: Invalid version parameter

### File Download

**GET** `/api/files/{file_id}/download`

Download a file as an attachment. The `Content-Disposition` header is set to `attachment` with the original filename so the browser prompts a save dialog.

**Parameters**:
- `version` (optional, default: `processed`): Either `processed` or `original`
  - `processed` *(default)*: Downloads the post-processing file (with embedded metadata)
  - `original`: Downloads the raw file as originally uploaded

**Response**: File content with `Content-Disposition: attachment; filename="<original_filename>"`.

**Example**:
```bash
# Download processed file (default)
curl -OJ "http://<your-instance>/api/files/123/download"

# Download original upload
curl -OJ "http://<your-instance>/api/files/123/download?version=original"
```

**Error Responses**:
- `404`: File not found in database or on disk
- `400`: Invalid `version` parameter (must be `processed` or `original`)

### Similar Documents

**GET** `/api/files/{file_id}/similar`

Find documents similar to the specified file using pre-computed text embeddings and cosine similarity. Similarity scores range from 0 (completely different) to 1 (identical content). Embeddings are computed automatically during document ingestion and cached in the database.

**Parameters**:
- `limit` (optional, default: `5`, max: `20`): Maximum number of similar documents to return
- `threshold` (optional, default: `0.3`, range: `0.0–1.0`): Minimum similarity score to include

**Response**:
```json
{
  "file_id": 42,
  "similar_documents": [
    {
      "file_id": 15,
      "original_filename": "Invoice_2026-01.pdf",
      "document_title": "January Invoice",
      "similarity_score": 0.8934,
      "mime_type": "application/pdf",
      "created_at": "2026-01-15T10:30:00+00:00"
    }
  ],
  "count": 1
}
```

**Example**:
```bash
# Find top 5 similar documents
curl "http://<your-instance>/api/files/42/similar"

# Find top 10 documents with at least 50% similarity
curl "http://<your-instance>/api/files/42/similar?limit=10&threshold=0.5"
```

**Error Responses**:
- `404`: File not found
- `422`: Invalid query parameters (limit or threshold out of range)
- `500`: Internal error

> **Note:** Only pre-computed embeddings are used — no API calls are made during the query. If a file's embedding has not been computed yet, the response includes a `message` field explaining this. Documents without OCR text are excluded from similarity comparisons.

### Similarity Pairs (Corpus-Wide)

**GET** `/api/similarity/pairs`

Scan the entire document corpus for pairs of highly similar documents, ranked by score. Unlike the per-file `/files/{id}/similar` endpoint, this discovers all matching pairs across all files.

**Parameters**:
- `threshold` (optional, default: `0.7`, range: `0.0–1.0`): Minimum similarity score for a pair
- `limit` (optional, default: `50`, max: `200`): Maximum pairs per page
- `page` (optional, default: `1`): Page number

**Response**:
```json
{
  "pairs": [
    {
      "file_a": {
        "file_id": 1,
        "original_filename": "invoice_jan.pdf",
        "document_title": "January Invoice",
        "mime_type": "application/pdf",
        "created_at": "2026-01-15T10:30:00+00:00"
      },
      "file_b": {
        "file_id": 5,
        "original_filename": "invoice_feb.pdf",
        "document_title": "February Invoice",
        "mime_type": "application/pdf",
        "created_at": "2026-02-15T10:30:00+00:00"
      },
      "similarity_score": 0.94
    }
  ],
  "total_pairs": 12,
  "threshold": 0.7,
  "page": 1,
  "pages": 1,
  "per_page": 50,
  "embedding_coverage": {
    "total_files": 120,
    "files_with_embedding": 95
  }
}
```

**Example**:
```bash
# Find all document pairs above 90% similarity
curl "http://<your-instance>/api/similarity/pairs?threshold=0.9"
```

### Embedding Diagnostics

**GET** `/api/files/{file_id}/embedding-status`

Check the embedding status for a specific file: whether OCR text is available, whether an embedding has been computed, and how many dimensions it has.

```bash
curl "http://<your-instance>/api/files/42/embedding-status"
```

**POST** `/api/files/{file_id}/compute-embedding`

Manually trigger embedding computation for a single file. Useful for debugging or re-computing after configuration changes. Requires OCR text to be available.

```bash
curl -X POST "http://<your-instance>/api/files/42/compute-embedding"
```

**GET** `/api/diagnostic/embeddings`

Get an overview of embedding coverage across all files: total files, how many have OCR text, how many have embeddings, and per-file status.

```bash
curl "http://<your-instance>/api/diagnostic/embeddings"
```

**POST** `/api/diagnostic/compute-all-embeddings`

Queue embedding computation for all files that have OCR text but no embedding yet. Each file is processed as a separate background task.

```bash
curl -X POST "http://<your-instance>/api/diagnostic/compute-all-embeddings"
```

### Batch Processing

**POST** `/api/processall`

Process all PDF files in the configured workdir directory.

**Authentication:** administrator. The same applies to `/api/process/` and every `/api/send_to_*` route, because they work on files of all accounts and use the global destinations. With `AUTH_ENABLED=false` no sign-in is needed.

**Throttling**: For large batches (>20 files by default), tasks are automatically staggered to prevent overwhelming downstream APIs. The throttling behavior can be configured via environment variables:

- `PROCESSALL_THROTTLE_THRESHOLD`: Number of files above which throttling is applied (default: 20)
- `PROCESSALL_THROTTLE_DELAY`: Delay in seconds between each task submission when throttling (default: 3)

**Example**: When processing 25 files with default settings, the first file is queued immediately, the second after 3 seconds, the third after 6 seconds, etc., spreading the load over 72 seconds total.

**Response**:
```json
{
  "message": "Enqueued 25 PDFs for processing (throttled over 72 seconds)",
  "pdf_files": ["file1.pdf", "file2.pdf", ...],
  "task_ids": ["a1b2c3...", "d4e5f6...", ...],
  "throttled": true
}
```

**POST** `/send_to_google_drive/`

Send a processed file to Google Drive.

**Parameters**:
- `file_path`: Path to the file to upload

**Response**:
```json
{
  "task_id": "a1b2c3d4-e5f6-7g8h-9i0j-k1l2m3n4o5p6",
  "status": "queued"
}
```

## Document facts

A processed document can carry facts: things the reader must do or know by a date. Extraction finds them
(`source` is `ai`); a person can add, edit, finish or dismiss them (`source` becomes `user` after an edit).

| Method and path | Purpose |
|---|---|
| `GET /api/files/{id}/facts` | List the facts of a document, sorted by due date. |
| `POST /api/files/{id}/facts` | Add a fact by hand. Needs `kind` and `label`; `due_date` is required except for `payment_due`; an amount needs `currency`. |
| `PATCH /api/facts/{id}` | Edit fields or set `status` to `open`, `done` or `dismissed`. When the document's owner sets the `status`, it also counts for the same payment or date in their other letters. |
| `DELETE /api/facts/{id}` | Delete a fact that was created by hand. Facts from extraction can only be dismissed (`409`). |
| `GET /api/facts/{id}/payment` | Payment values of a `payment_due` fact (`payee`, `iban`, `amount`, `currency`, `reference`) and an EPC QR code (`qr`, SVG data URI) for banking apps. Only for the document's owner, otherwise `404`. |

`kind` is one of `payment_due`, `deadline`, `appointment`, `contract_end`, `cancel_by`, `price_change`. Dates are
`YYYY-MM-DD`, amounts are integer cents. The IBAN is checked (mod 97) and stored encrypted. Reading needs
viewer access to the document, changing needs editor access. When a document is processed again, open facts
from extraction are replaced; facts a person edited, finished or dismissed stay. A due date more than 30 days in
the past is stored as `done`. Advertising and newsletters never get facts, and nothing is extracted while AI is
switched off for the account.

The IBAN is decrypted only for the document's owner; other members who can see the document get `iban: null`.
`can_pay` is true on the owner's open `payment_due` facts. `paid_on` is the booking date of the payment in the bank
statement that closed the fact (#1939), only for the owner, otherwise `null`; a later change of the status clears it.

**Pay with a banking app.** The document page and the "Coming up" list show **Pay** on such a fact. The dialog
shows an EPC QR code ("GiroCode", EPC069-12 version 002, UTF-8, SEPA credit transfer, error correction M) plus
the values as text with copy buttons, and reminds the reader to check payee and amount against the letter,
because AI read them. No QR code is drawn when payee, IBAN or amount is missing, the IBAN fails the check or the
amount is not in euros (`qr_unavailable` says why); the text values are still shown. After closing, the dialog
asks whether to mark the fact as paid. DocuElevate never initiates a payment and never talks to a bank.

**Dates in older documents.** Documents filed before facts existed have none. On **Account → Calendar** a user
picks a start day (default: twelve months back), sees how many of their own documents a run would read and
roughly how many AI tokens it uses, and starts it. A run reads only documents with stored text, no facts yet,
AI allowed and not advertising or a newsletter, asks the model only for facts at the lowest quality level, and
never changes metadata or filenames. Batches of 10 run on the `document_processor` queue at
`CORPUS_BACKFILL_TASK_PRIORITY`, behind new uploads. Each document is read once (`files.facts_checked_at`).

| Method and path | Purpose |
|---|---|
| `GET /api/facts/backfill?since=YYYY-MM-DD` | `estimate` (`documents`, `approx_tokens`, `level`) and the latest run (`job`: `status`, `total`, `processed`, `facts_found`). |
| `POST /api/facts/backfill` | Body `{"since": "YYYY-MM-DD"}`. Starts a run, or continues a stopped one. `202`. |
| `POST /api/facts/backfill/stop` | Stops the open run after the current document; `404` without one. |

Operators can run the same with `docuelevate facts backfill --owner <id> [--since YYYY-MM-DD] [--dry-run]`
(the API token must belong to that account).


## Projects

A project collects the documents about a house, a renovation or another long-running topic of one person. See
[Projects](howto/Projects.md) for how documents are recognised. Kinds are `rental`, `own_use`, `association` (a
building of an owners' association; these three are the properties of the context profile) and `other`; marks are `address`, `name`, `person`, `sender` and `number`.

| Method and path | Purpose |
|---|---|
| `GET /api/projects?status=open` | The caller's projects (`open` = suggested and active, or `suggested`, `active`, `archived`, `dismissed`, `all`) with marks and document counts |
| `POST /api/projects` | Body `{"name", "kind", "address", "description", "marks": [{"kind", "value"}]}`: create a project and look for its documents |
| `POST /api/projects/search` | Look through the caller's documents for new projects to suggest |
| `PATCH /api/projects/{id}` | Confirm a suggestion (`status: active`), refuse it (`dismissed`), archive (`archived`) or edit |
| `POST /api/projects/{id}/marks`, `DELETE /api/projects/{id}/marks/{mark_id}` | Add or remove a mark |
| `GET /api/projects/{id}/documents?status=confirmed` | Documents that belong (`confirmed`), wait for a decision (`suggested`) or were refused (`rejected`), with the marks that matched |
| `POST /api/projects/{id}/documents` | Body `{"file_ids": [1, 2], "belongs": true}` or `{"all_suggested": true}`: say that documents belong or do not |
| `POST /api/projects/{id}/deliver` | Body `{"apply": false}` counts the documents the project's own destinations have not received yet; `true` sends the newest 100 |
| `GET /api/files/{id}/projects` | Projects of one own document and the ones it could be added to |

Only the caller's own projects and documents are reachable; another user's get `404`. A token with the scope `read`
may read projects but not change them, and never sees documents of level E.

## Regular mail that does not arrive

Questions about letters that usually come regularly. See [the guide](howto/RegularMail.md) for the rules. Needs the
feature `FEATURE_TAX_AND_DEADLINES`; tokens with limited scopes are refused.

| Method and path | Purpose |
|---|---|
| `GET /api/regular-mail` | The caller's `open` questions and the `ended` series, each with `sender`, `title`, `file_id` of the last letter, `rhythm` (`monthly`, `quarterly`, `yearly`), `last_day` and `expected_on` |
| `POST /api/regular-mail/{id}/answer` | Body `{"answer": "later"}`: `later` (still coming, asks once more after 30 days), `skip` (not this time), `end` (no longer coming), `undo` (take the answer back) or `watch` (watch an ended series again) |

## Missing documents

Everything that is missing in one list, see [the guide](howto/MissingDocuments.md). Callers see and answer only their own
entries.

| Endpoint | Meaning |
|---|---|
| `GET /api/missing` | `entries`, each with `key`, `source` (`mail`, `statement`, `tax`, `property`, `payment`), `title`, `sender`, `period`, `since`, `url` and `hint` (where to fetch it), `page` and `uploaded`. Scope `read`; payments only with `payments:read` |
| `POST /api/missing/answer` | Body `{"keys": ["…"], "answer": "not_needed"}`: `not_needed` or `there`, for this period only, or `open` (take the answer back). `there` is refused with 409 for payments |
| `PUT /api/missing/portal` | Body `{"key": "…", "url": "https://…"}`: the address where the documents of this sender are downloaded; an empty `url` forgets it |
| `PUT /api/missing/file` | Body `{"key": "…", "upload_hash": "<sha256>"}`: the file that was uploaded for this entry. Scope `upload`. Answers `uploaded`, or `there` if the file was processed already. Statements use `PUT /api/receipt-months/{month}/accounts/{id}` |

Only the owner of the letters sees and answers a question; everybody else gets `404`. An answer that does not fit the
state of the question gets `409`.

## Matters

A matter links the letters that belong together, such as an invoice and its reminders. See
[Matters](howto/Matters.md) for the rules.

| Method and path | Purpose |
|---|---|
| `GET /api/matters?state=open` | The matters the caller may see (`open`, `waiting`, `done` or `all`), each with its `letters` (`file_id`, `title`, `date`, `direction` `in` or `out`, `source` `rule` or `user`) |
| `GET /api/matters/letters?search=` | Up to 10 own letters that match, newest first, to put into a matter, each with the `matter` it is in now |
| `GET /api/matters/{id}` | One matter |
| `PATCH /api/matters/{id}` | `title`, or `state`: `done`, `open`, or `waiting` together with `waiting_until` (a date) |
| `GET /api/files/{id}/matter` | The `matter` of a letter, or a `hint` at a recent one of the same sender without a shared number |
| `PUT /api/files/{id}/matter` | `{"matter_id": n}` moves the letter there, `{"with_file_id": n}` puts it together with another letter, `{}` takes it out. No rule changes this later |

`POST /api/files/{id}/proofs` notes that the owner posted a letter without DocuElevate: `sent_on` (a date, not in the
future), `way` (`letter`, `drop`, `hand`, `fax` or `person`), and optionally `tracking_code` and `receipt_id`, the
document that shows it. `DELETE /api/letter-proofs/{id}` takes the note back; the receipt stays.

`POST /api/files/{id}/matter/wait` with `{"until": "2027-01-15"}` waits for the reply to a letter; one without a matter
starts its own. The owner is reminded once on the day after. The matter is then `open` and keeps `waiting_until` until a
letter arrives or its state is changed.

`done_reason` is `quiet` (nothing arrived for 90 days) or `user`. Other people in the Tribe see a matter only when they
may see every letter in it; otherwise they get `404`. Only the owner (`is_owner`) can change it. API tokens with limited
scopes cannot use these endpoints.

## Contracts

A contract groups the documents of one provider with one contract or customer number. When a contract, a policy
or a price notice is filed (communication type `Vertrag`, a document type naming a contract, policy or price, or a
`contract_end`, `cancel_by` or `price_change` fact) and has a reference number, DocuElevate joins it to the
owner's contract with the same provider **and** the same reference, or suggests a new one. Matching never crosses
providers and never guesses: no reference, no contract. `cancel_by` and `contract_end` facts set the dates; a
`price_change` fact with an amount sets the new price and keeps the old one in the price history. Contracts a
person edited keep their values. Invoices, offers and applications suggest nothing.

With `CONTRACT_REVIEW_AI_ENABLED` the AI finds the contracts by looking at all letters of a sender together. Then `name`,
`category` (`home`, `energy`, `loan`, `insurance`, `telecom`, `savings`, `membership`, `subscription`, `service`, `other`),
`holder`, `reason`, `project_id` (the property), `ended_on` and `cancelled_on` are filled, and new letters suggest nothing
by themselves. Suggestions the search did not confirm get the status `replaced`.

| Method and path | Purpose |
|---|---|
| `GET /api/contracts?status=open` | The caller's contracts (`open` = suggested and active, or `suggested`, `active`, `ended`, `dismissed`, `replaced`, `all`), `monthly_total_cents` of active contracts (periods `month`, `quarter`, `half_year`, `year` normalised to a month) and the next three cancel-by dates. `one_off` marks a suggestion that looks like a ticket or voucher, `same_as` names the contract a row probably repeats. `properties` lists the caller's properties, `persons` everybody a contract can belong to and `by_person` who has contracts, with `monthly_cents`; each contract names its group in `person`. Rent the caller receives has `income: true` and is in no total, nor are prices in other currencies than euros. `can_review` says whether the AI may search, `review` is the state of the last search. |
| `POST /api/contracts` | Add a contract by hand (`provider` is required). `start_date`, `term_months`, `notice_count`, `notice_unit` (`day`, `week`, `month`) and `renewal_months` (0 or null: open-ended after the term) give the cancel-by date. `PATCH` takes the same fields; a `cancel_by` set by hand replaces the computed one. |
| `POST /api/contracts/terms` | Work out the cancel-by date from the same fields without storing anything. |
| `POST /api/contracts/review` | Search all of the caller's letters for contracts; answers `202`, `409` while a search is running and `403` when it is switched off. |
| `PATCH /api/contracts/{id}` | Confirm (`status: active`), end (`ended`) or edit name, category, property (`project_id`, one of `properties`), person (`person_key`, one of `persons`, or null to go by the holder), provider, price, period and dates, `cancelled_on` and `ended_on` included. On the day after `ended_on` the contract is marked as ended. `payment_kind` (`standing_order`, `transfer`, `direct_debit` or null) says how you pay; see [reminders for standing orders](howto/StandingOrders.md). A changed price keeps the old one in the history. The cancel-by date of an active contract appears in "Coming up" as a fact on its newest document. |
| `POST /api/contracts/dismiss` | Body `{"ids": [n, …]}`: take suggestions that are no contracts off the list. `PATCH` with `status: suggested` puts one back. |
| `POST /api/contracts/{id}/merge` | Body `{"other_id": n}`: put the other contract's documents and price history into this one. The other one leaves the list but stays stored; `merged` names what went into a contract. |
| `POST /api/contracts/{id}/unmerge` | Take a merge back; `id` is the contract that went into another one. |

Every endpoint works on the caller's own contracts; another user's get `404`. The page is `/contracts`, linked
from "Coming up". Writing or sending a cancellation is not part of it.

### Own dates, first tax return and tips

Behind the pages `/tax/first` and "Coming up" (see [Living on Your Own](howto/LivingOnYourOwn.md)).
Everything belongs to the caller alone; another user's id gets `404`.

| Method and path | Purpose |
|---|---|
| `POST /api/own-dates` | Add a date without a letter: `{"title": "…", "due_date": "2027-03-01"}`. |
| `PATCH /api/own-dates/{id}` | `status`: `open`, `done` or `dismissed`. |
| `DELETE /api/own-dates/{id}` | Delete a date the caller added; `409` for dates of a contract or a tax return. |
| `POST /api/contracts/{id}/read-terms` | Let the AI read start, minimum term, notice period and renewal from the letters of an own contract. Answers `{"file_id", "title", "found"}`, each value with its `quote`; stores nothing. `409` when AI is off for these letters or the provider fails. |
| `POST /api/files/{id}/statement/read` | Let the AI read the items of an own utility statement, and of the one before. Answers `{"found": true}`. |
| `POST /api/files/{id}/ready-reply` | Start a draft with a fixed text: `{"kind": "receipts"}` for a utility statement, `{"kind": "defect"}` for a receipt. Answers `{"id": …}`; nothing is sent. |
| `PUT /api/first-tax/{year}` | Remind of the last day, `kind`: `required`, `voluntary` or null for no reminder. |
| `POST /api/tips/{key}/close`, `PUT /api/tips` | Close one tip for good; switch tips `on` or off. |

## Paper originals

The number that is written on a paper original, and where the paper is (see
[Find the paper again](howto/PaperOriginals.md)). Reading needs access to the document, changing needs editor rights;
otherwise the answer is `404`.

| Method and path | Purpose |
|---|---|
| `GET /api/files/{id}/paper` | `number`, `place`, `paperless` (`sent`, `taken`, `failed` or null) and `keep`, the hint, which is null while it is switched off. Its `answer` is `keep`, `until`, `file_enough`, `file_original` or `not_known`. |
| `PUT /api/files/{id}/paper` | Body `{"number": 143, "place": "Tax folder"}`, both optional. Without `number` the letter keeps its number or gets the next free one. `409` if another paper has it. |
| `DELETE /api/files/{id}/paper` | Remove the number. It is not given out again. |
| `GET /api/paper?number=143` | The letters with this number that you may see: `file_id`, `title`, `place`. |

## Tax relevance

A document can be marked as relevant for the income tax return of a year, in a category (`wage_statement`, `work_expenses`, `donations`, `health`, `insurance_pension`, `household_services`, `childcare`, `capital_income`, `rental`, `tax_office`, `other`, `business_expense`, `travel`, `business_income`). The AI suggests (`status: suggested`); nothing is `confirmed` without the user, except documents whose type names the category unmistakably (wage statement, bank tax certificate, donation receipt) and that state the year. A tax item never changes who can see the document. Hints only, no tax advice.

- `GET /api/files/{id}/tax-items` lists the items of a document you may see, with the category keys.
- `POST /api/files/{id}/tax-items` marks a document by hand (`category`, `tax_year`); works with AI switched off. Needs editor rights.
- `PATCH /api/tax-items/{id}` confirms (`status: confirmed`), rejects (`rejected`) or changes an item. A changed item belongs to the user and later extractions leave it alone. `place` moves it to another tax return or property: `me`, `taxperson:<id>` or `property:<id>` (`422` for one that is not yours).
- `POST /api/tax-items/answers` answers several suggestions at once: `{"answers": [{"id": 1, "category": "travel"}, {"id": 2, "category": null}]}`, where `null` rejects (max. 500, browser only, 403 with an API token). Items that are no longer `suggested` are left alone; `answered` lists the ids that were stored.
- `DELETE /api/tax-items/{id}` removes an item.
- `POST /api/tax-items/own-invoices` finds open AI suggestions that call an invoice you wrote a cost and, with `{"apply": true}`, turns them into `business_income`. It also rejects suggestions on utility bills (Nebenkostenabrechnungen) that are addressed to somebody else. Without `apply` it only reports. No AI is used; an API token may only do the dry run.
- `GET /api/tax-items?year=&status=` lists the items on your own documents.

When a document has recorded recipients (QR separator sheets), every recipient gets an item for their own return; otherwise the owner does.

Each item can also say what it is for and how much of it counts (#1581):

- `purpose`: `private`, `employee`, `business` or `rental` (or `null`); `project_label`: the object or project by name (max. 120 characters).
- `share_percent` (0–100, default 100): the part that counts, for example for a trip that was partly private. Sums in the tax folder and the export use amount × share.
- `travel_kind` for the category `travel`: `lodging`, `transport` or `meals_allowance`.
- `reason` (max. 300 characters): why the item belongs there.

Suggestions follow the user's answers. When the last answers (two to five) for one sender and kind of letter agree, open and new suggestions of that kind change: `advice` is `answers`, or `ai` when the AI looked again (`TAX_REVIEW_AI_ENABLED`, after every ten answers). `advice_out: true` means that the letter probably does not belong in the return, `advice_reason` is the AI's reason. Nothing is confirmed by it, and `bulk-confirm` skips items with `advice_out`.

An item created or changed with an API token (an assistant) gets `source: agent` and stays `suggested`: a token cannot set `status: confirmed` (403), and it cannot change an item the user has confirmed or rejected (409). Only the user confirms, in the browser.

## Tax folder

The tax folder (`/tax/{year}`) shows tax items per year and person: persons as tabs, a "to check" list, categories with sums, and modest hints (a wage statement or donation receipts existed last year but not this year). You see the items on your own documents and on documents shared with you; a Tribe admin gets no extra view.

- `GET /api/tax-folder?year=&person=&purpose=` returns years, persons (with `name` for somebody without an account and for an association, and `association`), the to-check list, categories with sums (amount × share) and hints; `purpose` keeps only items with that purpose.
- `POST /api/tax-folder/bulk-confirm` confirms the suggested items of a year and person, optionally of one category.
- `GET /api/tax-folder/review?year=&person=` returns `running`: whether the AI is looking at your open suggestions again right now.
- `POST /api/tax-folder/exports` queues a ZIP (`{"year", "person", "include_unchecked"}`); `GET /api/tax-folder/exports/{id}` shows its status; `GET /api/tax-folder/exports/{id}/download` downloads it as its owner.
- DATEV export (#1622, see [Receipts for DATEV](howto/DatevExport.md)): `GET /api/tax-folder/datev-preview?year=&person=&month=` is the dry run (`count`, `total_cents`, `receipts`, `left_out` with `problems`: `no_date`, `no_amount`, `no_file`). `POST /api/tax-folder/exports` with `{"format": "datev", "month": 1-12 (optional)}` builds the ZIP from confirmed entries with purpose `business` only (409 when there is none).
- `POST /api/tax-folder/exports/{id}/share` creates a download link for the tax adviser (`{"hours": 1-24}`), shown once. `GET /tax-export/<secret>` needs no login and returns an empty 404 for anything wrong.

The ZIP has one folder per category (German names), the files as they are filed, and `Uebersicht.pdf` and `Uebersicht.csv` (semicolon separated, UTF-8 with BOM; columns Kategorie, Datum, Absender, Titel, Betrag EUR, Datei, Zweck, Objekt, Anteil %, Anteilig EUR, Begründung). Only confirmed items are included unless `include_unchecked` is set. ZIP and link are deleted 24 hours after creation. No tax advice is given and nothing is calculated; the amounts are those read from the documents.

### Monthly receipts session

The monthly round through the documents of one intake month (#1620, see [Monthly Receipts Session](howto/ReceiptsSession.md)). `month` is `YYYY-MM`.

- `GET /api/receipt-months/{month}` returns `state` (`open`, `closed`, `closed_gaps`), `statements` (one row per confirmed account that gets a statement, with `state` `filed`, `uploaded`, `not_needed` or `missing`, `file_id` and `source` with `url` and `hint`), `tax` (groups by purpose with their documents and entries), `unclear`, `not_relevant` and a `summary`.
- `GET /api/receipt-months/{month}/statements` returns only `month` and `statements`, without documents or amounts, and with `source.hint` as text in the caller's language. The browser extension uses it.
- `PUT /api/receipt-months/{month}/accounts/{account_id}` with `{"not_needed": true}` takes an account off this month's list; with `{"upload_hash": "<sha256>"}` it announces the statement file you upload through `/api/ui-upload`, so that the document counts for this account and month.
- `POST /api/receipt-months/{month}/confirm` with `{"purpose": "business"}` confirms the suggested entries of that purpose in the month (only documents you may edit; 422 for an unknown purpose).
- `POST /api/receipt-months/{month}/close` closes the month (`closed_gaps` when a statement is missing or something is unclear or unconfirmed); `POST /api/receipt-months/{month}/reopen` opens it again.
- `GET /api/receipt-months/reminder` and `PUT /api/receipt-months/reminder` (`{"enabled", "weekday": 0-6, "week": 1-5}`, 5 = last) read and set the reminder; off by default.

### Sort an archive as copies

An imported Dropbox archive sorted into the recommended tree, as copies (#1610, see [Sort an Archive as Copies](howto/ArchiveSort.md)). Only the caller's own integrations and documents; another person's archive or run answers 404.

- `GET /api/archive-sort/sources` lists the caller's integrations with imported Dropbox files (`integration_id`, `name`, `files`) and `enabled` (the `ARCHIVE_SORT_ENABLED` switch).
- `GET /api/archive-sort/preview?integration_id=&days=` returns `total`, `folders` (`folder`, `count`, `examples`) and `samples` (`title`, `source_path`, `folder`, `reason`: `placed`, `no_place`, `not_processed`). `days` limits it to the newest documents.
- `GET /api/archive-sort/plan.csv?integration_id=&days=` is the dry run: `source_path;target_path`, every file once, targets under `/DocuElevate sortiert`.
- `POST /api/archive-sort/runs` with `{"integration_id", "days", "expected_total"}` stores the plan and starts copying (403 when switched off, 409 when the archive changed since the dry run). `GET /api/archive-sort/runs/{id}` shows `state` and `counts` per item state (`pending`, `copied`, `exists`, `failed`).

## Year binder

A print-ready PDF of one year (`/binder`, see [Print a year as a binder](howto/YearBinder.md)): cover, index, a tab sheet per section with a QR code, and every document stamped with its receipt and section number. Only your own documents; duplicates once.

- `GET /api/binders/preview?year=&scope=&order=&exclude=` returns the scopes (`all`, `private`, `business`, `property:<code>`), the sections with documents and page numbers, `all_sections` (with `selected`), `page_count` and `width_mm`.
- `POST /api/binders` queues the PDF (`{"year", "scope", "order": "oldest"|"newest", "exclude": [section keys]}`, 202; 409 when nothing is left to print).
- `GET /api/binders/{id}` shows its status; `GET /api/binders/{id}/download` downloads it as its owner. PDF and row are deleted 24 hours after the request.

## Property year file

Everything of one property and year in one checkable list (`/properties/<code>/<year>`, see [Start your assistant on a property year](howto/PropertyYearFile.md)). Properties come from the context profile; only your own documents.

- `GET /api/properties` lists your properties with their `code`.
- `GET /api/properties/{code}/years/{year}` returns `format`, `version` (1), `groups` with documents, `expected` (found, needed, `missing_months`, `not_applicable`) and `missing`.
- `GET /api/properties/{code}/years/{year}/index.md` returns the same as Markdown with a YAML header.
- `PUT /api/properties/{code}/years/{year}/not-applicable` sets the expected documents that do not apply this year.
- `GET`/`PUT /api/properties/{code}/expected` reads or replaces the checklist (empty list = default; 422 on an unknown area).

Another person's property returns 404.

## Calendar subscription

Open due dates can be subscribed to from Apple, Google or Outlook calendar.

- `GET /api/calendar-feed` returns `{"enabled": bool}`.
- `POST /api/calendar-feed` creates a link, or replaces the old one (which stops working at once). The response holds the URL once: `{"enabled": true, "url": "https://…/calendar/<secret>.ics"}`. Only a hash of the secret is stored, so the URL cannot be shown again.
- `DELETE /api/calendar-feed` switches the feed off.
- `GET /calendar/<secret>.ics` is the feed (iCalendar, all-day events). It needs no login; the secret is the only authentication. It holds the label, amount and correspondent of each open, dated fact and a link to the document page, but no document text, IBAN or file name. Each event also holds a link **Done** (payments: **Paid**) to a page that ticks this one date off without a login (#1589); the link stays the same on every fetch, is not stored, and ends when the feed is renewed or switched off. A wrong secret returns an empty 404. Requests are limited to 60 per hour and client address.

The same switch is on the account page **Calendar** (`/account/calendar`). The feed is off until a link is created. If you run a reverse proxy, mask `/calendar/*.ics` in its access log.

## Integrations

Manage per-user integrations (sources and destinations). All endpoints require authentication and are scoped to the current user's integrations. Subscription-tier quota enforcement is applied on creation.

The `NOTION` destination type uses the same create, update, and
connection-test endpoints. Its token belongs in `credentials`, never `config`:

| Type | Configuration | Credentials |
|------|---------------|-------------|
| `NOTION` | `data_source_id` or `database_id`, optional `title_property`, `document_url_base`, `attach_pdf` (default false) | `api_token` |

Credentials are encrypted at rest and omitted from responses. Omit `credentials`
on updates to retain the saved token. Saved connection tests read these tokens
server-side and create no pages. See [Notion](Notion.md) for provider setup and limitations.

`EVERNOTE` is retired: creating one returns 400, and switching an existing
(inactive) Evernote row back on returns 409.

### Documents a destination takes

`config.document_rule` of a destination keeps kinds of documents out (`"mode": "block"`) or lets only them in
(`"mode": "allow"`): `{"mode": "block", "groups": ["health"], "types": ["Invitation"]}`. `null` or a rule without
groups and types means every document. `GET /api/integrations/document-kinds` returns the known `groups` and the most
frequent `types` of your own documents. `config.max_protection_level` (`A`,
`B`, `C`, `D1` or `D2`) keeps documents of stricter levels out; no level counts as D2. Unknown values answer 400. See
[Choose What Goes to a Destination](howto/DestinationRules.md).

### Outgoing webhooks

`OUTGOING_WEBHOOK` calls a web address for every document. It uses the same create, update, delete and test endpoints.

| Field in `config` | Values |
|---|---|
| `url` | `https://…`, no user name or password in it |
| `method` | `POST` (default), `PUT`, `PATCH` |
| `event` | `document.processed` (default) or `document.distributed` |
| `content_type` | `application/json` (default) or `application/x-www-form-urlencoded` |
| `template` | Payload template; empty sends every field as JSON |
| `include_text` | Boolean, default false |
| `file_mode`, `link_days` | `none` (default), `link`, `base64` or `multipart`; 1 to 30 days, default 7 |
| `max_protection_level` | Default and fallback `C` |
| `scope`, `tribe_id` | `"scope": "tribe"` for a webhook of a Tribe, only for its admins |

`credentials` is `{"headers": {"Authorization": "…"}}`. On an update an empty value keeps the stored one, and a missing
header is removed. `config.header_names` in responses lists the names. The response to a create holds `signing_key`,
once.

- `GET /api/integrations/webhook/presets` returns ready-made settings.
- `POST /api/integrations/webhook/preview` with `{"config": {…}}` returns the payload for a sample document.
- `GET /api/integrations/{id}/calls?limit=50` returns the latest calls, without payloads.
- `POST /api/integrations/{id}/resend` with `{"hours": 24, "only_failed": false, "apply": false}` counts the documents;
  with `"apply": true` it queues at most 500 of them. Returns `documents`, `queued`, `slice` and `dry_run`.
- `POST /api/integrations/{id}/signing-key` returns a new `signing_key`; the previous one also signs for 24 hours.

All of them answer 404 for another user's webhook. Payload, signature and retries:
[Send Documents to Any Service](howto/OutgoingWebhook.md).

### Send a document by e-mail or as a link

Only the owner can use these endpoints, with a full sign-in or a token without limits. Documents with protection level E
answer 409. See [Send a Document by E-Mail or as a Link](howto/SendDocuments.md).

- `POST /api/files/{id}/send-mail` (needs `FEATURE_DOCUMENT_MAIL`) with `request_id` (new for each mail, 16 to 64 letters,
  digits or hyphens), `sender`, `recipients` (up to 10), `subject`, `message`, `way` (`attachment`, `link`, `storage`),
  `integration_id` for `storage`, `days` (1 to 365, or `null` for no end) and `password` for `link`. The same
  `request_id` never sends twice. `status` is `sent`, or `unclear` when the mail server did not confirm the mail.
- `GET /api/files/{id}/sending`: the mails sent so far and the links that work.
- `POST /api/files/{id}/storage-links` (needs `FEATURE_SHARING`, like the two below) with `integration_id` and `days`:
  makes a public link at Dropbox, Google Drive, OneDrive or Nextcloud. `existing` is true for a link that was there before.
- `GET /api/storage-links` and `DELETE /api/storage-links/{id}`: list and end these links.
- `GET /api/share/{token}/view`: shows a shared PDF or picture in the browser. Public, counts as a view.

### Printed letters and e-mails through LetterXpress

Letters cost money, so these endpoints need a full sign-in or a token without limits. See
[Send a Document as a Printed Letter or by E-Mail](howto/SendLetters.md).

- `GET`, `PUT` and `DELETE /api/letters/account`: access to LetterXpress with `username`, `apikey`, `sender` (`name`,
  `street`, `zip`, `city`) and `live`. With `"live": false`, the default, nothing is printed. The key is never returned.
- `POST /api/files/{id}/letters` with `recipient` (`name`, `extra`, `street`, `zip`, `city`, `country`), `cover`, `color`,
  `duplex` and `registered` (`""`, `drop` or `hand`) returns `id`, `price_cents`, `sheets` and a picture of the first
  page. Nothing is sent. `delivery` is `print` (default), `maildirect` (only by e-mail), `mailsecure` (printed if the
  e-mail cannot be delivered; `price_cents` leaves out that letter) or `mailplus` (both). All but `print` need `email`,
  and `attachment` names the PDF in the e-mail. `maildirect` needs no `recipient`.
- `POST /api/letters/{id}/send` sends exactly this letter, once, within one hour. Status `unclear` means that the service
  did not answer. Do not prepare the letter again then; the state follows by itself.
- `POST /api/letters/{id}/cancel` takes a letter back within 15 minutes. When only the e-mail or only the letter of
  `mailplus` could be stopped, `status` is `sent` and `error` is `letter_not_stopped` or `mail_gone`.
- `GET /api/letters` returns the latest 100 letters. A registered one has `tracking_code`, `tracking_status`,
  `tracking_url` and `arrival` (`delivered`, `returned` or `null`) once the Deutsche Post reports it.

### Drafts of own letters

A draft belongs to the person who wrote it; everybody else gets `404`, also within the Tribe. API tokens with limited
scopes get `403`. Nothing is sent. See [Write Letters](howto/WriteLetters.md).

- `body` may contain `**bold**`, `*slanted*`, `- item`, `1. item` and `| cell | cell |`; HTML is printed as typed.
- `POST /api/reply-drafts/{id}/write` with `notes`, and for a `letter` also `tone` (`plain`, `warm`, `firm`) and `language`
  (`de`, `en`), lets the AI write the text. `check` in the answer names values without a basis.
- `GET` and `POST /api/letters/texts` list and keep own texts (`draft_id`, `name`), `POST /api/letters/texts/{id}/use` puts one
  into a draft (`draft_id`), `DELETE /api/letters/texts/{id}` removes it.
- `PUT /api/reply-drafts/{id}/signed` (`file`) takes the electronically signed version of a filed letter, `GET` returns its
  `signers` with `issuer_state` (`pending`, `qualified`, `seal`, `other`, `expired`, `unchecked`), `POST …/signed/check` looks the
  issuers up again, `DELETE` brings the unsigned letter back.
- `GET /api/cancellations` lists your filed cancellations with `state` (`written`, `sent`, `delivered`, `returned`, `missing`,
  `confirmed`) and `answers` (letters that may be the confirmation). `POST /api/cancellations/{id}/confirm` (`file_id`
  optional), `DELETE …/confirm`, `POST …/refuse` (`file_id`), `POST …/wait` (`until`) and `POST …/ask`, which starts a letter
  that asks for the confirmation (`draft_id`).
- `POST /api/reply-drafts` with `kind` `letter` starts a letter about anything, without `file_id` and `contract_id`.
- `GET /api/reply-drafts/{id}/pages/{page}` returns a page as it will be printed (PNG; `X-Pages` is the number of pages),
  `GET /api/reply-drafts/{id}/pdf` the whole letter. `PATCH` also takes `closing`, `look`
  (`template` and what differs from it: `layout`, `colour`, `font`, `info`, `justify`) and `signature` (`none`, `picture` or `space`; `409` when no picture is stored).
- `PATCH` with `enclosures`, a list of `file_id` and optional `title`, sets the documents behind the letter in this order
  (at most ten of your own; `403` or `404` for others). `GET /api/reply-drafts/{id}/price` returns `pages` and
  `price_cents` as an ordinary letter; `409` without LetterXpress.
- `POST /api/reply-drafts` with `kind` (`cancellation`, `objection` or `reply`) and `file_id`, or `contract_id` for a
  cancellation, returns the draft. A draft that is still open for the same letter or contract is returned again.
- `GET /api/reply-drafts` lists the open drafts, `GET /api/reply-drafts/{id}` returns one with `sources` (where each
  detail comes from) and `gaps` (what is missing).
- `PATCH /api/reply-drafts/{id}` changes `recipient`, `sender`, `number`, `number_label`, `end`, `notice_day`, `word`,
  `subject` or `body`; `{"reset": true}` returns to the template.
- `POST /api/reply-drafts/{id}/write` with `notes` lets the AI write the text of a free reply. `check` lists dates and
  numbers that are neither in the letter nor in the notes. `{"undo": true}` in a `PATCH` brings the previous text back.
  `409` when AI may not be used or gave no usable text.
- `POST /api/reply-drafts/{id}/asked` lets the AI read which documents the answered letter asks for and searches the
  caller's own documents. `asked` then lists each with `name`, `quote`, `year` and `found` (`file_id`, `match` `strong`
  or `weak`). `?again=true` only searches again, without AI. Nothing is enclosed by this.
- `POST /api/reply-drafts/{id}/file` stores it as a PDF document and returns `file_id`. `409` while there are gaps, or
  when it is filed already.
- `DELETE /api/reply-drafts/{id}` deletes a draft that is not filed.
- `GET /api/letters/looks` lists the `templates`, your `own` ones and all choices. `POST` with `name` and `look` saves an
  own template (`409` above 50), `DELETE /api/letters/looks/{id}` removes it. `GET /api/letters/looks/picture` draws an
  example letter; it takes the choices as parameters.
- `GET /api/letters/fonts` lists the names of your own fonts, `POST` takes `name`, `regular`, `bold` (optional) and
  `licensed=true` as a form, `DELETE /api/letters/fonts/{id}` removes one. `font` of a look is then `own:<id>`. No route
  returns the files.
- `GET /api/letters/signature` returns `stored`, `picture` (a data URL) and `width_mm` of your own signature. `PUT` takes
  a photo as `file`, `PATCH` changes `width_mm` (15 to 80), `DELETE` removes it. Nobody else can read it.
- `GET /api/letters/addresses/suggest?q=` returns up to six entries of your address book, own entries first. Each has
  `id`, `address`, `source` (`person` or `letter`), `file_id` and `letter_day` of the letter it was read from.
- `GET /api/letters/addresses` lists the address book (`entries`, `total`); `POST` adds an address, `PUT` and `DELETE
  /api/letters/addresses/{id}` change and remove one. Entries of other people answer `404`.
- `POST /api/letters/addresses/check` with `street`, `zip`, `city`, `country` asks Google Maps whether a German address
  exists. `result` is `ok`, `corrected` (with `suggestion`), `unknown` or `skipped` (not set up, switched off, limit
  reached, already used, service down). `PUT` with `enabled` switches the check for your account.
- `GET` and `PUT /api/letters/address`: the address of your default sender (`name`, `street`, `zip`, `city`).
- `GET /api/letters/senders` lists your senders, the default first; `POST` adds one, `PATCH` and `DELETE
  /api/letters/senders/{id}` change and remove one, and all return the list. Fields: `label`, `name`, `extra`, `street`,
  `zip`, `city`, `phone`, `email`, `closing`, `under_name`, `signature`, `look`, `is_default`, and for letters in
  somebody else's name `on_behalf_of`, `manner` (`representation` or `order`), `proof_file_id` (an own document) and
  `proof_until`. `sender_id` in a `PATCH` of a draft copies a sender into the letter and encloses its proof. Senders of other people answer `404`.

### Companion files for AI assistants

Folder destinations (Dropbox, WebDAV, Nextcloud, FTP, SFTP, rclone, iCloud Drive, S3, OneDrive, SharePoint) take
`config.agent_sidecar` (boolean). A new folder destination gets `true` unless the request sets it. See
[Companion files](howto/AgentCompanionFiles.md).

`POST /api/integrations/{id}/sidecar-backfill` with `{"days": 90, "apply": false}` counts the documents the
destination received in the last `days` days. With `"apply": true` it queues companion files for at most 500 of
them, newest first. Returns `documents`, `queued`, `slice`, `days` and `dry_run`. 409 when the switch is off,
404 for another user's destination.

### Copy existing documents to a storage

`GET /api/storage-copies` returns one card per destination of the caller that has a question or a run: `integration_id`,
`state` (`offered`, `running`, `paused`, `stopped`, `done`), `title` and `lines` in the caller's language, `tribe`
(`label`, `checked`) with an offer, `progress` (`done`, `total`) with a run, and `buttons`.

`POST /api/storage-copies/{integration_id}` with `{"action": "start", "tribe": true}` answers it. `action` is `offer`
(ask again), `start`, `pause`, `resume` or `close`. `tribe` only counts with `start`: it sets
`config.tribe_deliveries`; without it the stored answer stays. Returns `cards` and `message`. 409 when the action does
not fit the state, 404 for another user's destination. See
[Bring your existing documents to a new storage](howto/CopyExistingDocuments.md).

### Destinations for certain projects

`config.project_ids` (list of the caller's own project ids) turns a destination into an extra copy for these projects.
It then takes no part in the normal filing and gets no companion files. It cannot be combined with `config.notes`. See
[Projects](howto/Projects.md#share-a-project-through-its-own-folder).

### Notes for a second brain

Folder destinations also take `config.notes`: `actions` and `summaries` (booleans), `folder` (plain path, empty for the
default), `ai_text` (`off`, `sample` or `on`). `since` is read-only: the first day from which documents count.

`POST /api/integrations/{id}/notes` with `{"days": 90, "apply": false}` counts the notes for documents of the last
`days` days: `actions`, `contracts`, `projects`, `new_or_changed` and `ai_texts`. With `"apply": true` it moves `since`
back and starts a run (at most 100 notes; the hourly run goes on). 409 when notes are off, 404 for another user's
destination. See [Notes for a Second Brain](howto/NotesForSecondBrain.md).

### Destination size handling

Personal `EMAIL` and `NOTION` configs accept `size_policy` (`stop`, the default,
or `link`); `EMAIL` additionally accepts `split` for PDFs. `optimize_pdf` is a
boolean enabling lossless preparation. Email's optional positive integer
`max_message_size_bytes` caps the full serialized message, not just the file.
The SMTP-advertised cap still applies when lower.

`size_policy_overrides` maps owned source integration IDs (strings) to either
a policy string or `{"size_policy": "link", "optimize_pdf": true}`. Overrides
are applied only using trusted document intake provenance; unknown historical
sources use the destination default. Invalid policies, types, or source IDs
return HTTP 400. Links use `document_url_base` or `PUBLIC_BASE_URL` and the
authenticated `/files/{id}` page.

`POST /api/files/{id}/retry-subtask?subtask_name=upload_to_user_integration_{destination_id}`
retries only the selected active personal destination belonging to the document
owner. Uncertain or fully accepted email delivery returns HTTP 409. Accepted
parts are never automatically resent. No document processing or other destination
is repeated. Provider results include `delivery_mode` (`original`, `optimized`,
`multipart`, `link`, `split`, or `metadata`, depending on provider); email also
reports `message_size_bytes` and `size_limit_bytes`.

### Quota Enforcement

When creating an integration, the API checks the user's subscription tier:

| Tier | Storage Destinations | IMAP Sources |
|------|---------------------|--------------|
| **Free** | 1 | 0 |
| **Starter** | 2 | 1 |
| **Professional** | 5 | 3 |
| **Power** | 10 | Unlimited |

Exceeding a quota returns HTTP 403 with a descriptive error message.

### GET /api/integrations/

List all integrations for the current user. Supports optional query-string filters.

**Query Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `direction` | string | Filter by `SOURCE` or `DESTINATION` |
| `integration_type` | string | Filter by type (e.g. `IMAP`, `S3`, `DROPBOX`) |

**Response (200):**

```json
[
  {
    "id": 1,
    "owner_id": "user@example.com",
    "direction": "DESTINATION",
    "integration_type": "S3",
    "name": "Archive Bucket",
    "config": {"bucket": "my-bucket", "region": "us-east-1"},
    "has_credentials": true,
    "is_active": true,
    "last_used_at": null,
    "last_error": null,
    "created_at": "2025-01-01T00:00:00",
    "updated_at": "2025-01-01T00:00:00"
  }
]
```

### POST /api/integrations/

Create a new integration. Quota is enforced before creation.

**Request:**

```json
{
  "direction": "DESTINATION",
  "integration_type": "S3",
  "name": "Archive Bucket",
  "config": {"bucket": "my-bucket", "region": "us-east-1"},
  "credentials": {"access_key_id": "AKIA...", "secret_access_key": "..."},
  "is_active": true
}
```

**Response (201):** The created integration (same shape as list response).

**Response (403):** Quota exceeded.

```json
{
  "detail": "You have reached your plan limit of 1 storage destination(s). Please remove an existing destination or upgrade your plan."
}
```

### PUT /api/integrations/{id}

Update an existing integration. Only provided fields are changed.

### DELETE /api/integrations/{id}

Delete an integration permanently. Returns 204 on success.

### POST /api/integrations/test

Test an integration connection without saving. Useful for "Test connection" UI buttons.

**Request:**

```json
{
  "integration_type": "IMAP",
  "config": {"host": "imap.gmail.com", "port": 993, "username": "user@example.com", "use_ssl": true},
  "credentials": {"password": "app-password"}
}
```

**Response (200):**

```json
{"success": true, "message": "IMAP connection successful"}
```

To test a saved integration with its stored credentials, send its `integration_id` and leave out `credentials`. If the
server address in `config` differs from the saved one, the answer is `{"success": false, "code": "save_first"}`.

Supported connection tests: `DROPBOX`, `IMAP`, `S3`, `WEBDAV`, `NEXTCLOUD`. Other types return a message that testing is not yet supported.

### GET /api/integrations/quota/

Get the current user's integration quota usage.

**Response (200):**

```json
{
  "tier_id": "starter",
  "tier_name": "Starter",
  "destinations": {
    "current_count": 1,
    "max_allowed": 2,
    "can_add": true
  },
  "sources": {
    "current_count": 0,
    "max_allowed": 1,
    "can_add": true
  }
}
```

## Folders of Connected Cloud Accounts

Browse, create and choose folders in a connected Dropbox, Google Drive or OneDrive account. This works for
destinations and for Watch Folders with one of these sources. The server signs in with the encrypted grant stored in
the integration; no provider token is accepted from or sent to the browser. You can only open your own integrations.
An integration that uses someone else's account answers 403.

A folder is named by its `ref`: the path in Dropbox and OneDrive, the file ID in Google Drive. Treat it as opaque.
The empty `ref` is the top of the account.

### GET /api/integrations/{id}/folders

| Query    | Required | Description                                                                        |
|----------|----------|------------------------------------------------------------------------------------|
| `folder` | No       | `ref` of the folder to open. Without it, the folder the integration uses now opens. |

**Response (200):**
```json
{
  "ref": "/Post/2026",
  "path": "/Post/2026",
  "trail": [{ "ref": "/Post", "name": "Post" }, { "ref": "/Post/2026", "name": "2026" }],
  "folders": [{ "ref": "/Post/2026/January", "name": "January" }],
  "truncated": false,
  "can_create": true,
  "own_folders_only": false
}
```

`own_folders_only` is true for Google Drive destinations: with the `drive.file` right, Google shows only folders that
DocuElevate created.

### POST /api/integrations/{id}/folders

Create a folder: `{"parent": "/Post", "name": "Taxes"}`. Answers 201 with `ref` and `name`. An existing folder of that
name is left alone and answers 409.

### PUT /api/integrations/{id}/folder

Use an existing folder: `{"folder": "/Post/2026"}`. Answers with the integration, like `PUT /api/integrations/{id}`. For a
Dropbox source with `true_up_existing`, a new folder starts the import of what is already there.

**Problems** carry a stable code: `{"detail": {"code": "expired", "message": "…"}}`.

| Code | Status | Meaning |
|---|---|---|
| `not_connected`, `expired` | 409 | Sign in (again) |
| `denied` | 403 | The provider refused; sign in again and agree to the requested access |
| `read_only` | 403 | The sign-in may only read, so no folder can be created |
| `not_found` | 404 | The folder does not exist |
| `name_taken` | 409 | There is already a folder with this name |
| `invalid_name` | 422 | The name cannot be used |
| `app` | 503 | The operator's app at the provider is not set up correctly |
| `unreachable` | 502 | The provider does not answer |
| `unsupported` | 400 | This integration has no folder to browse |

## Webhooks

Manage webhook configurations for notifying external systems when document events occur. All webhook endpoints require admin access.

### Supported Events

| Event | Description |
|-------|-------------|
| `document.uploaded` | A new document has been ingested |
| `document.processed` | A document finished processing successfully |
| `document.failed` | Document processing failed |
| `document.routed` | A document was assigned to a processing profile |
| `document.metadata_updated` | Document metadata was created or changed |
| `attention.created` | A question needs a person, or an answer was taken back |
| `attention.answered` | A question was answered or settled elsewhere |
| `user.signup` | A new user account was created |
| `user.plan_changed` | A user's subscription plan changed |
| `user.payment_issue` | A payment issue was reported for a user |

Webhook endpoints can also be managed from the admin UI at `/admin/webhooks`.

### GET /api/webhooks/events/

List all valid webhook event types.

**Response (200):**
```json
["attention.answered", "attention.created", "document.failed", "document.metadata_updated", "document.processed", "document.routed", "document.uploaded", "user.payment_issue", "user.plan_changed", "user.signup"]
```

### GET /api/webhooks/

List all webhook configurations. Secrets are never included in responses.

**Response (200):**
```json
[
  {
    "id": 1,
    "url": "https://example.com/webhook",
    "events": ["document.processed", "document.uploaded"],
    "is_active": true,
    "description": "Production webhook",
    "has_secret": true
  }
]
```

### POST /api/webhooks/

Create a new webhook configuration.

**Request:**
```json
{
  "url": "https://example.com/webhook",
  "secret": "my-shared-secret",
  "events": ["document.uploaded", "document.processed", "document.failed"],
  "is_active": true,
  "description": "My integration"
}
```

**Response (201):**
```json
{
  "id": 1,
  "url": "https://example.com/webhook",
  "events": ["document.failed", "document.processed", "document.uploaded"],
  "is_active": true,
  "description": "My integration",
  "has_secret": true
}
```

### GET /api/webhooks/{webhook_id}

Get a single webhook configuration.

**Response (200):** Same shape as list items above.

### PUT /api/webhooks/{webhook_id}

Update an existing webhook. Only supplied fields are changed.

**Request:**
```json
{
  "url": "https://new-url.example.com/webhook",
  "is_active": false
}
```

### DELETE /api/webhooks/{webhook_id}

Delete a webhook configuration. Returns `204 No Content` on success.

### POST /api/webhooks/inbound/pipelines/{pipeline_id}/trigger

Trigger an existing document to be processed with a specific pipeline. This
endpoint is intended for external systems using a DocuElevate API token in the
`Authorization: Bearer <token>` header. The caller must be allowed to access
both the document and the target pipeline.

Request body:

```json
{
  "file_id": 42,
  "force_cloud_ocr": false,
  "event_id": "external-event-123"
}
```

Successful requests return `202 Accepted` after assigning the pipeline and
queueing processing:

```json
{
  "status": "queued",
  "file_id": 42,
  "pipeline_id": 7,
  "task_id": "celery-task-id"
}
```

### Events for open questions

`attention.created` and `attention.answered` (#1589) carry `item_id`, `kind`, `question`, `options`, `file_id`, `due_at`
and `owner_id`; `attention.answered` also `answer_key` and `answered_via`. They hold no document text and do not name
private documents or those from protection level D1 on, nor sender and subject of a waiting mail (`kind` `mail`). See
[Answer Questions from Your Own Channel](howto/AnswerFromYourOwnChannel.md) for an example with n8n.

### Webhook Payload Format

When a subscribed event occurs, a JSON POST request is sent to the configured URL:

```json
{
  "version": "1.0",
  "event": "document.processed",
  "timestamp": 1709322559.123456,
  "data": {
    "file_id": 42,
    "filename": "invoice.pdf"
  }
}
```

The `version` field is the webhook envelope contract version. Consumers should
branch on it before assuming payload shape changes are backward compatible.

### HMAC Signature

If a secret is configured, an `X-Webhook-Signature` header is included with each request. The signature is computed as `sha256=<hex-digest>` using HMAC-SHA256 over the raw JSON body.

Every delivery also includes:

| Header | Description |
|--------|-------------|
| `X-DocuElevate-Event` | Event type, such as `document.processed` |
| `X-DocuElevate-Webhook-Version` | Payload envelope version, currently `1.0` |

To verify in Python with DocuElevate's helper:

```python
from app.utils.webhook import verify_signature

is_valid = verify_signature(
    body=request.body,
    secret="shared webhook secret",
    signature=request.headers.get("X-Webhook-Signature"),
)
```

### Retry Behavior

Failed deliveries (non-2xx responses or network errors) are automatically retried with exponential backoff: 60 s, 300 s, then 900 s (up to 3 retries with ±20 % jitter).
If all attempts fail, the Celery task logs a structured dead-letter entry with
the task ID, target URL, event type, attempt count, and final error so operators
can alert on or replay failed deliveries from task logs.

## Error Handling

Errors follow standard HTTP status codes with descriptive messages:

```json
{
  "detail": "File not found",
  "status_code": 404
}
```

## Queue Monitoring

### GET /api/queue/stats

Get comprehensive queue and processing statistics, including Redis queue lengths, Celery worker inspection data, and database-level processing summaries.

**Authentication:** Admin

A queue that could not be read is `null`, never `0`, so a broker outage does not look like an empty queue.
`queue_state` is `ok` (every queue read), `partial` (some queues unreadable; `total_queued` is then a lower bound)
or `unreachable` (nothing could be read; `total_queued` is `null`).

**Response (200 OK):**
```json
{
  "queues": {
    "document_processor": 12,
    "default": 0,
    "celery": null
  },
  "total_queued": 12,
  "queue_state": "partial",
  "unreadable_queues": ["celery"],
  "celery": {
    "active": [
      {"id": "abc123", "name": "process_document", "args": "[42]", "started": 1700000000}
    ],
    "reserved": [],
    "scheduled": [],
    "workers_online": 1
  },
  "db_summary": {
    "total_files": 5000,
    "processing": 3,
    "failed": 1,
    "completed": 4900,
    "pending": 96,
    "recent_processing": [
      {"file_id": 42, "filename": "invoice.pdf", "current_step": "extract_metadata_with_gpt"}
    ]
  }
}
```

### GET /api/queue/pending-count

Lightweight endpoint returning the total number of queued + in-progress items. Designed for the files page banner indicator.

**Authentication:** Required

**Response (200 OK):**
`queue_state` (`ok`, `partial`, `unreachable`) says whether the Redis part of the count is complete.

```json
{
  "total_pending": 15,
  "queue_state": "ok"
}
```

## Diagnostic

### GET /api/diagnostic/healthz/live

Lightweight liveness probe for Kubernetes.  Returns **200 OK** as long as the process is running.  This endpoint does **not** check external dependencies and is intentionally cheap.

**Authentication:** None (designed for kubelet probes)

**Response (200 OK):**
```json
{
  "status": "ok"
}
```

### GET /api/diagnostic/healthz/ready

Readiness probe for Kubernetes.  Verifies that the application can serve traffic by checking database and Redis connectivity.

**Authentication:** None (designed for kubelet probes)

**Response (200 OK) – ready to serve traffic:**
```json
{
  "status": "ready",
  "checks": {
    "database": {"status": "ok"},
    "redis":    {"status": "ok"}
  }
}
```

**Response (503 Service Unavailable) – database unreachable:**
```json
{
  "status": "not_ready",
  "checks": {
    "database": {"status": "error", "detail": "..."},
    "redis":    {"status": "ok"}
  }
}
```

### GET /api/diagnostic/health

System health endpoint designed for monitoring tools such as Grafana, Uptime Kuma, Prometheus blackbox exporter, or any HTTP-based health checker.

Checks the database and Redis connectivity and returns a machine-readable JSON summary.

**Authentication:** Required (bypassed when `AUTH_ENABLED=False`)

**Response (200 OK) – all subsystems healthy:**
```json
{
  "status": "healthy",
  "version": "1.2.3",
  "timestamp": "2024-01-15T10:30:00+00:00",
  "checks": {
    "database": {"status": "ok"},
    "redis":    {"status": "ok"}
  }
}
```

**Response (200 OK) – one or more non-critical checks failed:**
```json
{
  "status": "degraded",
  "version": "1.2.3",
  "timestamp": "2024-01-15T10:30:00+00:00",
  "checks": {
    "database": {"status": "ok"},
    "redis":    {"status": "error", "detail": "Connection failed. See the application log."}
  }
}
```

**Response (503 Service Unavailable) – critical check (database) failed:**
```json
{
  "status": "unhealthy",
  "version": "1.2.3",
  "timestamp": "2024-01-15T10:30:00+00:00",
  "checks": {
    "database": {"status": "error", "detail": "..."},
    "redis":    {"status": "ok"}
  }
}
```

The `status` field is always one of:
- `"healthy"` – all checks passed
- `"degraded"` – at least one non-critical check failed (Redis unavailable)
- `"unhealthy"` – a critical check failed (database unavailable); HTTP 503 is returned

**Grafana / Uptime Kuma integration:** point your health check at `GET /api/diagnostic/health` and check for HTTP 200 or the JSON `status` field.

### POST /api/diagnostic/test-notification

Send a test notification through all configured notification channels.

**Authentication:** administrator

**Response (200 OK):**
```json
{
  "status": "success",
  "message": "Test notification sent successfully to 2 service(s)",
  "services_count": 2
}
```

## Rate Limiting

The API implements rate limiting to ensure system stability. If you exceed the limits, you'll receive a `429 Too Many Requests` response.


## Database Configuration Wizard

Endpoints for building and testing database connection strings and migrating data between databases.  All write endpoints require admin authentication.

### GET /api/database/backends

List supported database backends with metadata.

**Response (200):**
```json
[
  {
    "id": "sqlite",
    "label": "SQLite (Development)",
    "default_port": null,
    "description": "File-based database. Best for development and single-user setups.",
    "requires_host": false
  },
  {
    "id": "postgresql",
    "label": "PostgreSQL (Recommended for Production)",
    "default_port": 5432,
    "description": "Robust, full-featured database. Recommended for production.",
    "requires_host": true
  }
]
```

### POST /api/database/build-url

Build a SQLAlchemy connection string from individual components.

**Request:**
```json
{
  "backend": "postgresql",
  "host": "my-db.rds.amazonaws.com",
  "port": 5432,
  "database": "docuelevate",
  "username": "admin",
  "password": "secret",
  "ssl_mode": "require"
}
```

**Response (200):**
```json
{
  "url": "postgresql://admin:secret@my-db.rds.amazonaws.com:5432/docuelevate?sslmode=require"
}
```

### POST /api/database/test-connection

Test connectivity to a database.

**Request:**
```json
{
  "url": "postgresql://admin:secret@my-db.rds.amazonaws.com:5432/docuelevate?sslmode=require"
}
```

**Response (200):**
```json
{
  "success": true,
  "message": "Connection successful",
  "backend": "postgresql",
  "server_version": "PostgreSQL 16.2 on x86_64-pc-linux-gnu"
}
```

### POST /api/database/preview-migration

Preview a data migration (table-by-table row counts) without copying data.

**Request:**
```json
{
  "url": "sqlite:///./app/database.db"
}
```

**Response (200):**
```json
{
  "success": true,
  "tables": [
    {"name": "documents", "row_count": 42},
    {"name": "files", "row_count": 150}
  ],
  "total_rows": 192
}
```

### POST /api/database/migrate

Execute a full data migration from source to target database.

**Request:**
```json
{
  "source_url": "sqlite:///./app/database.db",
  "target_url": "postgresql://admin:secret@host:5432/docuelevate"
}
```

**Response (200):**
```json
{
  "success": true,
  "tables_copied": 8,
  "rows_copied": 192,
  "errors": []
}
```


## Pipelines

The pipeline API manages processing profiles. Each profile is owned by a single user (or by the system when `owner_id` is `null`).

Current runtime contract:

- OCR step config is applied at runtime. `ocr_language` and `force_cloud_ocr` affect document processing.
- After routing, enabled steps and their order are copied to an immutable per-file execution plan. File status and retry validation use that snapshot, so later profile edits only affect future documents.
- Step order and non-OCR step entries do not currently orchestrate the worker chain.
- The system-managed processing flow still controls conversion, duplicate handling, metadata extraction, embedding, storage uploads, and classification.

Workflow profiles support a draft/publish lifecycle. `POST /api/pipelines/{id}/publish`
validates enabled step types and creates an immutable numbered snapshot. Published
versions are listed at `GET /api/pipelines/{id}/versions`; restore one into a new
draft with `POST /api/pipelines/{id}/versions/{version}/rollback`. Editing a profile
after publication automatically returns it to draft state.

### Step-types catalogue

```bash
GET /api/pipelines/step-types
```

Returns the catalogue of built-in step types.

**Response (200):**
```json
{
  "convert_to_pdf": {
    "label": "Convert to PDF",
    "description": "Convert non-PDF documents to PDF format using Gotenberg.",
    "runtime_effect": "metadata_only",
    "runtime_effect_description": "Stored for profile planning; it does not currently change processing order.",
    "config_schema": {}
  },
  "ocr": {
    "label": "OCR Profile Settings",
    "description": "Configure OCR behavior that is applied during the system-managed processing flow.",
    "runtime_effect": "applied_config",
    "runtime_effect_description": "OCR language and force-cloud OCR are applied at runtime.",
    "config_schema": {
      "force_cloud_ocr": { "type": "boolean", "default": false },
      "ocr_language": {
        "type": "select",
        "default": "auto",
        "description": "Language(s) for OCR. Overrides the global setting for Tesseract/EasyOCR. Azure/Mistral auto-detect.",
        "options": [
          { "value": "auto", "label": "Auto (use system default)" },
          { "value": "eng",  "label": "English" },
          { "value": "deu",  "label": "German" },
          { "value": "fra",  "label": "French" },
          { "value": "spa",  "label": "Spanish" },
          "..."
        ]
      }
    }
  }
}
```

The `ocr_language` field accepts Tesseract language codes (e.g. `"eng"`, `"deu"`, `"eng+deu"` for multi-language) or `"auto"` to fall back to the global system setting.  The full list of 28 supported language codes is returned by the step-types endpoint.

### List pipelines

```bash
GET /api/pipelines
```

Returns pipelines visible to the current user (own + system pipelines). Admins see all pipelines.

### Create pipeline

```bash
POST /api/pipelines
Content-Type: application/json

{
  "name": "German OCR Profile",
  "description": "Uses German OCR defaults.",
  "is_default": false,
  "is_active": true
}
```

**Response (201):**
```json
{
  "id": 1,
  "owner_id": "alice",
  "name": "German OCR Profile",
  "description": "Uses German OCR defaults.",
  "is_default": false,
  "is_active": true,
  "created_at": "2026-03-07T10:00:00+00:00",
  "updated_at": "2026-03-07T10:00:00+00:00"
}
```

### Create system pipeline (admin only)

```bash
POST /api/pipelines/admin/system
Content-Type: application/json

{
  "name": "Global Default",
  "is_default": true
}
```

### Get pipeline with steps

```bash
GET /api/pipelines/{pipeline_id}
```

**Response (200):**
```json
{
  "id": 1,
  "owner_id": "alice",
  "name": "German OCR Profile",
  "steps": [
    { "id": 1, "position": 0, "step_type": "convert_to_pdf", "enabled": true, "config": {} },
    { "id": 2, "position": 1, "step_type": "ocr", "enabled": true, "config": { "force_cloud_ocr": false } }
  ]
}
```

### Update pipeline

```bash
PUT /api/pipelines/{pipeline_id}
Content-Type: application/json

{ "name": "Renamed Workflow", "is_default": true }
```

### Delete pipeline

```bash
DELETE /api/pipelines/{pipeline_id}
```

Returns **204 No Content**.

### Add step

```bash
POST /api/pipelines/{pipeline_id}/steps
Content-Type: application/json

{
  "step_type": "ocr",
  "label": "German OCR",
  "config": { "force_cloud_ocr": false, "ocr_language": "deu" },
  "enabled": true
}
```

Multi-language (Tesseract `+`-separated codes):

```bash
{
  "step_type": "ocr",
  "config": { "ocr_language": "eng+deu" }
}
```

Use `"ocr_language": "auto"` (or omit the field) to fall back to the global system language setting.

### Update step

```bash
PUT /api/pipelines/{pipeline_id}/steps/{step_id}
Content-Type: application/json

{ "enabled": false }
```

### Delete step

```bash
DELETE /api/pipelines/{pipeline_id}/steps/{step_id}
```

Returns **204 No Content**.

### Reorder steps

```bash
PUT /api/pipelines/{pipeline_id}/steps/reorder
Content-Type: application/json

[3, 1, 2]
```

Provide a complete ordered list of **all** step IDs. Their positions are reassigned 0, 1, 2, … in the given order. Reordering is metadata-only in the current runtime and does not change worker execution order.

### Assign pipeline to a file

```bash
POST /api/files/{file_id}/assign-pipeline?pipeline_id=2
```

Pass no `pipeline_id` query parameter (or omit it) to clear the assignment.

**Response (200):**
```json
{ "file_id": 42, "pipeline_id": 2 }
```


## Routing Rules

Routing rules let you conditionally assign documents to different pipelines
based on file properties such as type, size, filename, or AI-extracted
metadata.  Rules are evaluated in **position order** (lowest first); the first
rule that matches wins.  If no rule matches, the system falls back to the
owner's (or global) default pipeline.

During initial ingestion, routing can only use fields known before processing:
`file_type`, `filename`, and `size`.  Rules that depend on `document_type`,
`category`, or `metadata.<key>` are still accepted and can be tested with the
dry-run endpoint, but they are not used for the initial processing-profile
selection until classification metadata exists.

### Supported operators and fields

```bash
GET /api/routing-rules/operators
```

Returns the catalogue of valid operators and built-in fields so UIs can
populate dropdowns without hard-coding values.

**Response (200):**
```json
{
  "operators": ["contains", "equals", "gt", "gte", "lt", "lte", "not_contains", "not_equals", "regex"],
  "builtin_fields": ["category", "document_type", "file_type", "filename", "size"],
  "metadata_prefix": "metadata."
}
```

> **Tip:** For AI metadata fields use the `metadata.` prefix, e.g.
> `metadata.sender`, `metadata.amount`.
> These fields are available for dry-run evaluation and post-classification
> routing logic; they do not affect the initial ingestion profile.

### List routing rules

```bash
GET /api/routing-rules
```

Returns the current user's rules **plus** any system-wide rules
(`owner_id = null`), ordered by position.

**Response (200):**
```json
[
  {
    "id": 1,
    "owner_id": "alice",
    "name": "Route invoices",
    "position": 0,
    "field": "document_type",
    "operator": "equals",
    "value": "Invoice",
    "target_pipeline_id": 3,
    "is_active": true,
    "created_at": "2026-03-09T12:00:00+00:00",
    "updated_at": "2026-03-09T12:00:00+00:00"
  }
]
```

### Create routing rule

```bash
POST /api/routing-rules
Content-Type: application/json

{
  "name": "Route invoices",
  "field": "document_type",
  "operator": "equals",
  "value": "Invoice",
  "target_pipeline_id": 3
}
```

Optional fields: `position` (auto-assigned if omitted), `is_active` (default `true`).

**Response (201 Created):** The created rule object.

### Get routing rule

```bash
GET /api/routing-rules/{rule_id}
```

**Response (200):** A single rule object.

### Update routing rule

```bash
PUT /api/routing-rules/{rule_id}
Content-Type: application/json

{ "name": "Renamed rule", "operator": "contains", "is_active": false }
```

Only the supplied fields are updated.

**Response (200):** The updated rule object.

### Delete routing rule

```bash
DELETE /api/routing-rules/{rule_id}
```

Returns **204 No Content**.

### Reorder routing rules

```bash
PUT /api/routing-rules/reorder
Content-Type: application/json

{ "rule_ids": [3, 1, 2] }
```

Provide the complete ordered list of your rule IDs.  Positions are reassigned
0, 1, 2, … in the given order.

### Evaluate rules (dry run)

```bash
POST /api/routing-rules/evaluate
Content-Type: application/json

{
  "file_type": "application/pdf",
  "filename": "invoice_2024.pdf",
  "size": 204800,
  "document_type": "Invoice",
  "metadata": { "sender": "Acme Corp" }
}
```

Tests which rule (if any) would match the given properties **without**
actually routing a document.  Dry-run evaluation accepts both pre-processing
fields and post-classification fields.

**Response (200) – match found:**
```json
{
  "matched": true,
  "rule": { "id": 1, "name": "Route invoices", "..." : "..." },
  "target_pipeline": { "id": 3, "name": "Invoice Pipeline", "is_active": true }
}
```

**Response (200) – no match:**
```json
{
  "matched": false,
  "rule": null,
  "target_pipeline": null
}
```


## API Tokens

Personal API tokens allow programmatic access to the DocuElevate API without
session cookies. Tokens are ideal for CI/CD pipelines, webhook integrations,
and automation scripts.

Each token is prefixed with `de_` for easy identification. Only a SHA-256 hash
is stored server-side; the plaintext is returned exactly once at creation time.

Usage tracking records when each token was last used and from which IP address.

### Scan apps

Upload-only passwords for `/dav` (WebDAV) and `/paperless` (the upload part of the Paperless-ngx API), see
[Scan apps and WebDAV](howto/ScanApps.md). Tokens with the scope `upload` or `*` work at both addresses too.

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/scan-apps` | Addresses to enter and the caller's connections, without passwords |
| `POST` | `/api/scan-apps` | Create a connection (`{"name": "Phone"}`); the `password` is returned only here. 409 beyond 20 connections |
| `DELETE` | `/api/scan-apps/{id}` | Remove a connection; it stops working at once |

### Token scopes

A token can be limited to what an agent needs (#1580). Without `scopes` a token
gets `["*"]` and may do everything its owner may do; every token created before
scopes existed behaves like that. A token without `*` may only call the routes
its scopes open and gets `403` everywhere else, including the token API itself.
Session logins are not affected.

| Scope | Opens |
|---|---|
| `read` | `GET /api/files`, `/api/files/{id}` (download, preview, facts, similar …), `/api/search`, `POST /api/knowledge/search`, `GET /api/facts`, `/api/contracts` |
| `read_fulltext` | `GET /api/knowledge/documents/{id}` (whole text) |
| `read_sensitive` | opens no route of its own: releases text, files and descriptions of [protection level](howto/ProtectionLevels.md) D2 and of documents without a level. Without it these answer `403` or leave the contents out, and `/api/search`, `/api/knowledge/search` and similar documents skip them, because a match would already tell what the text says. Level E answers `404` to every limited token |
| `tax:read` | `GET /api/tax-items`, `/api/files/{id}/tax-items`, `/api/tax-folder` |
| `tax:write` | `POST /api/files/{id}/tax-items`, `PATCH /api/tax-items/{id}`: proposals only (#1581). Items from a token are created as `suggested`; setting `confirmed` answers `403`, changing an item the user decided answers `409` |
| `profile:read` | `GET /api/account/context`, `/api/onboarding/interview`, `/api/financial-accounts`, `/api/receipt-months/{month}/statements` (account checklist, no documents) |
| `profile:write` | `PUT /api/account/context`, `PUT /api/onboarding/interview` |
| `questions:write` | `GET`, `POST /api/agent-questions` |
| `questions:answer` | `POST /api/attention/items/{id}/answer`: answers the open questions of the token's owner (#1589). A token that also has `questions:write` cannot answer questions of assistants |
| `payments:read` | `GET /api/payments/{year}/missing`: date, amount and payee of business payments without a receipt. The other payment routes stay closed |
| `profile:read_secrets` | reserved; opens no route yet |
| `upload` | `POST /api/ui-upload`, `/api/uploads/…`, `/api/automation/actions/upload`, `PUT /api/receipt-months/{month}/accounts/{id}` (say which account an uploaded statement is for) |
| `*` | everything |

A token with limited scopes needs `expires_in_days` between 1 and 365. The
preset **Agent (read only)** on the API Tokens page is
`read, tax:read, profile:read, questions:write`. Contents of level D2
and of documents without a level also need `read_sensitive`, see
[protection levels](howto/ProtectionLevels.md).

### GET /api/api-tokens/current

Any token may call this. Returns `name`, `scopes` and `expires_at` of the token
that makes the request; `404` for a browser session. The MCP adapter calls it
at start to log its scopes.

### POST /api/api-tokens/

Create a new API token.  Optionally specify a lifetime in days via
`expires_in_days` (1–3650).  If omitted the token never expires.
Optionally pass `scopes` (see above); unknown scopes answer `422`.

**Request:**
```json
{
  "name": "CI Pipeline",
  "expires_in_days": 90,
  "scopes": ["read", "tax:read"]
}
```

**Response (201 Created):**
```json
{
  "id": 1,
  "name": "CI Pipeline",
  "token_prefix": "de_Ab3xY7kL",
  "token": "de_Ab3xY7kLmN9pQrStUvWxYz0123456789abcdef",
  "is_active": true,
  "last_used_at": null,
  "last_used_ip": null,
  "created_at": "2026-03-08T12:00:00Z",
  "revoked_at": null,
  "expires_at": "2026-06-06T12:00:00Z",
  "scopes": ["read", "tax:read"]
}
```

> **Important:** The `token` field is only included in the creation response.
> Copy it immediately — it will not be shown again.

### GET /api/api-tokens/

List all tokens for the authenticated user. The full token value is never included.

**Response (200):**
```json
[
  {
    "id": 1,
    "name": "CI Pipeline",
    "token_prefix": "de_Ab3xY7kL",
    "is_active": true,
    "last_used_at": "2026-03-08T15:30:00Z",
    "last_used_ip": "203.0.113.42",
    "created_at": "2026-03-08T12:00:00Z",
    "revoked_at": null,
    "expires_at": "2026-06-06T12:00:00Z"
  }
]
```

### DELETE /api/api-tokens/{token_id}

Revoke or permanently delete a token:

* **Active token** – soft-revoked (kept for audit purposes, marked inactive).
  Response: `{"detail": "Token revoked"}`
* **Already-revoked token** – permanently deleted from the database.
  Response: `{"detail": "Token deleted"}`

**Response (200):**
```json
{
  "detail": "Token revoked"
}
```

### POST /api/api-tokens/{token_id}/reactivate

Reactivate a previously revoked token.  Clears `revoked_at` and sets
`is_active` back to `true`.

**Response (200):** The updated `TokenResponse` object.

### Using API Tokens

Include the token in the `Authorization` header of any API request:

```bash
# Upload a document
curl -X POST "http://your-instance/api/files/ui-upload" \
  -H "Authorization: Bearer de_your_token_here" \
  -F "file=@/path/to/document.pdf"

# List files
curl -X GET "http://your-instance/api/files" \
  -H "Authorization: Bearer de_your_token_here"
```

**Python example:**
```python
import requests

response = requests.post(
    "http://your-instance/api/files/ui-upload",
    headers={"Authorization": "Bearer de_your_token_here"},
    files={"file": open("document.pdf", "rb")},
)
print(response.json())
```


## Classification Rules

The classification rules API lets you manage custom document classification rules.  Rules are evaluated during the `classify` pipeline step to assign a category to each document based on filename patterns, content keywords, and metadata fields.

### Built-in Categories

```bash
GET /api/classification-rules/categories
```

Returns the pre-built classification categories.

**Response (200):**
```json
{
  "invoice": "Invoice",
  "contract": "Contract",
  "receipt": "Receipt",
  "letter": "Letter",
  "report": "Report",
  "bank_statement": "Bank Statement",
  "tax_document": "Tax Document",
  "insurance": "Insurance Document",
  "payslip": "Payslip",
  "unknown": "Unknown"
}
```

### Rule Types

```bash
GET /api/classification-rules/rule-types
```

Returns the supported rule types with descriptions.

**Response (200):**
```json
[
  {
    "type": "filename_pattern",
    "label": "Filename Pattern",
    "description": "Regex pattern matched against the original filename."
  },
  {
    "type": "content_keyword",
    "label": "Content Keyword",
    "description": "Pipe-separated keywords matched against the OCR text."
  },
  {
    "type": "metadata_match",
    "label": "Metadata Match",
    "description": "field=value pattern matched against existing AI metadata."
  }
]
```

### List Rules

```bash
GET /api/classification-rules/
```

List all classification rules visible to the current user (system rules + own rules).

**Response (200):**
```json
[
  {
    "id": 1,
    "owner_id": "user@example.com",
    "name": "German Invoice Filename",
    "category": "invoice",
    "rule_type": "filename_pattern",
    "pattern": "(?i)rechnung",
    "priority": 10,
    "case_sensitive": false,
    "enabled": true
  }
]
```

### Create Rule

```bash
POST /api/classification-rules/
```

Create a new custom classification rule.

**Request:**
```json
{
  "name": "German Invoice Filename",
  "category": "invoice",
  "rule_type": "filename_pattern",
  "pattern": "(?i)rechnung",
  "priority": 10,
  "case_sensitive": false,
  "enabled": true
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Unique rule name (per user) |
| `category` | string | Yes | Target category (e.g. `invoice`, `contract`, or custom) |
| `rule_type` | string | Yes | One of: `filename_pattern`, `content_keyword`, `metadata_match` |
| `pattern` | string | Yes | Regex (filename), pipe-separated keywords (content), or `field=value` (metadata) |
| `priority` | integer | No | Higher priority rules are evaluated first (default: 0) |
| `case_sensitive` | boolean | No | Case-sensitive matching (default: false) |
| `enabled` | boolean | No | Whether the rule is active (default: true) |

**Response (201):**
```json
{
  "id": 1,
  "owner_id": "user@example.com",
  "name": "German Invoice Filename",
  "category": "invoice",
  "rule_type": "filename_pattern",
  "pattern": "(?i)rechnung",
  "priority": 10,
  "case_sensitive": false,
  "enabled": true
}
```

### Get Rule

```bash
GET /api/classification-rules/{rule_id}
```

### Update Rule

```bash
PUT /api/classification-rules/{rule_id}
```

**Request (partial update):**
```json
{
  "priority": 20,
  "enabled": false
}
```

### Delete Rule

```bash
DELETE /api/classification-rules/{rule_id}
```

**Response:** `204 No Content`



## Automation (Zapier / Make.com)

Manage automation hook subscriptions for integrating DocuElevate with external platforms like Zapier and Make.com. All endpoints require API token authentication (`Authorization: Bearer <token>`).

### Supported Events

The automation system shares event types with the [Webhooks](#webhooks) subsystem:

| Event | Description |
|-------|-------------|
| `document.uploaded` | A new document has been ingested |
| `document.processed` | A document finished processing successfully |
| `document.failed` | Document processing failed |
| `attention.created` | A question needs a person, or an answer was taken back |
| `attention.answered` | A question was answered or settled elsewhere |
| `user.signup` | A new user account was created |
| `user.plan_changed` | A user's subscription plan changed |
| `user.payment_issue` | A payment issue was reported for a user |

### GET /api/automation/events

List all valid event types that automation hooks can subscribe to.

**Response (200):**
```json
["document.failed", "document.processed", "document.uploaded", "user.payment_issue", "user.plan_changed", "user.signup"]
```

### POST /api/automation/hooks/subscribe

Subscribe to DocuElevate events. Zapier and Make.com call this endpoint to register a webhook URL that receives event notifications.

**Request:**
```bash
curl -X POST "http://your-instance/api/automation/hooks/subscribe" \
  -H "Authorization: Bearer de_your_token_here" \
  -H "Content-Type: application/json" \
  -d '{
    "target_url": "https://hooks.zapier.com/hooks/catch/123456/abcdef/",
    "events": ["document.processed", "document.uploaded"],
    "hook_type": "zapier",
    "secret": "optional-signing-secret",
    "description": "My Zap for processed documents"
  }'
```

**Response (201):**
```json
{
  "id": 1,
  "target_url": "https://hooks.zapier.com/hooks/catch/123456/abcdef/",
  "events": ["document.processed", "document.uploaded"],
  "is_active": true,
  "hook_type": "zapier",
  "description": "My Zap for processed documents",
  "has_secret": true
}
```

### GET /api/automation/hooks

List all automation hook subscriptions.

**Response (200):**
```json
[
  {
    "id": 1,
    "target_url": "https://hooks.zapier.com/hooks/catch/123456/abcdef/",
    "events": ["document.processed", "document.uploaded"],
    "is_active": true,
    "hook_type": "zapier",
    "description": "My Zap for processed documents",
    "has_secret": true
  }
]
```

### DELETE /api/automation/hooks/{hook_id}

Unsubscribe an automation hook. Zapier calls this when a Zap is turned off or deleted.

**Response (204):** No content.

### GET /api/automation/triggers/sample/{event}

Get sample trigger data for Zapier field mapping. Zapier uses this during Zap setup to discover available fields.

**Request:**
```bash
curl "http://your-instance/api/automation/triggers/sample/document.processed" \
  -H "Authorization: Bearer de_your_token_here"
```

**Response (200):**
```json
[
  {
    "id": "evt_sample0002",
    "event": "document.processed",
    "timestamp": 1710000060.0,
    "document_id": 42,
    "filename": "invoice_2024.pdf",
    "status": "processed",
    "title": "Invoice #1234",
    "owner_id": "user@example.com"
  }
]
```

### POST /api/automation/actions/upload

Upload a document from an automation platform. This incoming action endpoint allows Zapier or Make.com to push documents into DocuElevate for processing.

**Request:**
```bash
curl -X POST "http://your-instance/api/automation/actions/upload" \
  -H "Authorization: Bearer de_your_token_here" \
  -F "file=@/path/to/document.pdf"
```

**Response (200):**
```json
{
  "status": "accepted",
  "filename": "document.pdf",
  "task_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
}
```

### Zapier-Compatible Payload Format

When events fire, automation hooks receive a **flat JSON payload** (no nested `data` key) that Zapier and Make.com can easily map:

```json
{
  "id": "evt_a1b2c3d4e5f67890",
  "event": "document.processed",
  "timestamp": 1710000060.0,
  "document_id": 42,
  "filename": "invoice_2024.pdf",
  "status": "processed",
  "title": "Invoice #1234",
  "owner_id": "user@example.com"
}
```

The `id` field is unique per event and is used by Zapier for deduplication. If a `secret` was provided during subscription, an `X-Webhook-Signature` header with an HMAC-SHA256 signature is included.

### Retry Behavior

Automation hook deliveries follow the same retry policy as regular webhooks: up to 3 retries with exponential backoff (60 s, 300 s, 900 s) and ±20% jitter.


## Further Assistance

For additional help with the API, please contact our support team or refer to the [Development Guide](https://github.com/christianlouis/DocuElevate/blob/main/CONTRIBUTING.md).

## Mobile App API

The mobile API provides endpoints used by the native iOS and Android app.  All endpoints require authentication (Bearer token or active session cookie).

For full mobile app documentation see [MobileApp.md](./MobileApp.md).

### POST /api/mobile/generate-token

Exchange an active web session for a long-lived API token scoped to the mobile app.

**Request:**
```json
{ "device_name": "John's iPhone" }
```

**Response (201 Created):**
```json
{
  "token": "de_AbCdEfGhIjKl...",
  "token_id": 42,
  "name": "Mobile App – John's iPhone",
  "created_at": "2026-03-10T09:30:00Z"
}
```

> The `token` is shown **once only**.

### POST /api/mobile/register-device

Register an Expo push token to receive push notifications.

**Request:**
```json
{
  "push_token": "ExponentPushToken[xxxxxx]",
  "device_name": "John's iPhone",
  "platform": "ios"
}
```

**Response (201 Created):** Device record with `id`, `platform`, `is_active`, `created_at`.

### GET /api/mobile/devices

List all registered push-notification devices for the current user.

**Response (200 OK):** Array of device records.

### DELETE /api/mobile/devices/{device_id}

Deactivate or permanently delete a push-notification device:

* **Active device** – soft-deactivated (record kept, will no longer receive push notifications).
  Response: `{"detail": "Device deactivated"}`
* **Already-inactive device** – permanently deleted from the database.
  Response: `{"detail": "Device deleted"}`

**Response (200)**

### GET /api/mobile/whoami

Return basic profile information for the authenticated user.

**Response (200 OK):**
```json
{
  "owner_id": "john@example.com",
  "display_name": "John Doe",
  "email": "john@example.com",
  "avatar_url": "https://www.gravatar.com/avatar/...",
  "is_admin": false,
  "preferred_language": "de",
  "interface": "classic",
  "interface_switchable": false
}
```

`interface` is `classic` or `next` and decides which screens the iPhone app shows. `interface_switchable` is `false` while
`UI_INTERFACE_MODE` is `off`.

### Data for the new screens of the app

These endpoints return what the pages of the [new interface](NewInterface.md) show, limited to what the caller may see.
All of them answer `404` while `UI_INTERFACE_MODE` is `off`.

| Endpoint | Returns |
|---|---|
| `GET /api/mobile/start` | One compartment per person with the newest letters, and one card per kind of open question |
| `GET /api/mobile/upcoming` | The open tasks of "What is coming up" by group, and what the running contracts cost; `404` while the feature `tax_and_deadlines` is off. Contracts come from `GET /api/contracts` |
| `GET /api/mobile/questions` | Who letters of a shared intake are for, and letters that lack a page. `kind=page` puts those first |
| `GET /api/mobile/tribe` | The compartments of a shared Tribe. `tribe=<id>` chooses another one of your own. Only admins see the storages of others |
| `GET /api/mobile/letters?person=<id>` | The letters in one person's compartment, 30 per `page`; `404` for people outside your Tribes |

---

## GraphQL API

DocuElevate exposes a GraphQL API at `/graphql` alongside the REST API.  It
currently exposes read-only queries with flexible field selection, making it
ideal for dashboards and integrations that only need a subset of available
data. Use the REST API for write operations such as uploads, processing, and
management actions.

### Endpoint

| Method | URL | Description |
|--------|-----|-------------|
| `POST` | `/graphql` | Execute a GraphQL query |
| `GET`  | `/graphql` | Open the GraphiQL interactive playground |

### Authentication

The GraphQL endpoint honours the same authentication rules as the REST API:

- **`AUTH_ENABLED=False`** (default, single-user mode): all queries are
  allowed without credentials.
- **`AUTH_ENABLED=True`** (multi-user mode): a valid session cookie **or**
  an `Authorization: Bearer <token>` API token is required.  Admin-only
  queries (settings, users) additionally require the `is_admin` flag.

### Available Queries

| Field | Returns | Notes |
|-------|---------|-------|
| `documents(ownerId, limit, offset)` | `[DocumentType]` | Paginated list of documents |
| `document(id)` | `DocumentType` | Single document by primary key |
| `pipelines(ownerId, limit, offset)` | `[PipelineType]` | Paginated list of pipelines with steps |
| `pipeline(id)` | `PipelineType` | Single pipeline by primary key |
| `settings(limit, offset)` | `[SettingType]` | Non-sensitive app settings (**admin only**) |
| `users(limit, offset)` | `[UserType]` | User profiles (**admin only**) |
| `user(userId)` | `UserType` | Single user profile (**admin only**) |

> **Note:** Sensitive configuration keys (API secrets, passwords, tokens) are
> automatically excluded from the `settings` query regardless of the caller's
> privilege level.

### GraphiQL Playground

Navigate to `http://<your-instance>/graphql` in a browser to open the
interactive GraphiQL IDE, which provides schema documentation, auto-complete,
and the ability to run queries directly.

### Example Queries

**List recent documents:**
```graphql
{
  documents(limit: 5) {
    id
    originalFilename
    mimeType
    fileSize
    documentTitle
    createdAt
  }
}
```

**Fetch a pipeline with its steps:**
```graphql
{
  pipeline(id: 1) {
    id
    name
    description
    isDefault
    isActive
    steps {
      position
      stepType
      label
      enabled
    }
  }
}
```

**List application settings (admin only):**
```graphql
{
  settings {
    key
    value
    updatedAt
  }
}
```

**List user profiles (admin only):**
```graphql
{
  users(limit: 10) {
    userId
    displayName
    subscriptionTier
    isBlocked
  }
}
```

**Using variables:**
```graphql
query GetDocument($id: Int!) {
  document(id: $id) {
    id
    originalFilename
    documentTitle
    isDuplicate
    ocrQualityScore
  }
}
```
Variables: `{ "id": 42 }`

## System Reset

Admin-only endpoints for resetting the system to a clean state.  Requires `ENABLE_FACTORY_RESET=True`.

### GET /api/admin/system-reset/status

Check whether the system reset feature is enabled.

**Response (200):**
```json
{
  "enabled": true,
  "factory_reset_on_startup": false
}
```

### POST /api/admin/system-reset/full

Wipe all user data (database + work-files).

**Request:**
```json
{
  "confirmation": "DELETE"
}
```

**Response (200):**
```json
{
  "status": "ok",
  "result": {
    "database": { "files": 42, "processing_logs": 100 },
    "filesystem": { "deleted_dirs": 5, "deleted_files": 12 }
  }
}
```

### POST /api/admin/system-reset/reimport

Move original files to a reimport folder, wipe everything, and configure the reimport folder as a watch folder for re-ingestion.

**Request:**
```json
{
  "confirmation": "REIMPORT"
}
```

**Response (200):**
```json
{
  "status": "ok",
  "result": {
    "database": { "files": 42 },
    "filesystem": { "deleted_dirs": 5, "deleted_files": 12 },
    "reimport": { "files_moved": 42, "reimport_folder": "/workdir/reimport" }
  }
}
```

---

## Comments & Annotations

Threaded comments and PDF annotations for document collaboration.

### List Comments

**GET** `/api/files/{file_id}/comments`

Returns all comments for a document, organized into a threaded tree.

**Response (200):**
```json
{
  "file_id": 1,
  "comments": [
    {
      "id": 1,
      "file_id": 1,
      "user_id": "alice",
      "parent_id": null,
      "body": "Please review section 3.",
      "mentions": ["bob"],
      "is_resolved": false,
      "created_at": "2026-03-21T12:00:00+00:00",
      "updated_at": "2026-03-21T12:00:00+00:00",
      "replies": [
        {
          "id": 2,
          "file_id": 1,
          "user_id": "bob",
          "parent_id": 1,
          "body": "Done!",
          "mentions": [],
          "is_resolved": false,
          "created_at": "2026-03-21T12:05:00+00:00",
          "updated_at": "2026-03-21T12:05:00+00:00",
          "replies": []
        }
      ]
    }
  ],
  "total": 2
}
```

### Create Comment

**POST** `/api/files/{file_id}/comments`

Create a new comment on a document.  @mentions are automatically extracted from the body.

**Request:**
```json
{
  "body": "Hey @bob, please review this section.",
  "parent_id": null
}
```

**Response (201):**
```json
{
  "id": 3,
  "file_id": 1,
  "user_id": "alice",
  "parent_id": null,
  "body": "Hey @bob, please review this section.",
  "mentions": ["bob"],
  "is_resolved": false,
  "created_at": "2026-03-21T12:10:00+00:00",
  "updated_at": "2026-03-21T12:10:00+00:00"
}
```

### Update Comment

**PUT** `/api/files/{file_id}/comments/{comment_id}`

Update the body of an existing comment.  Only the comment author may update it.

**Request:**
```json
{
  "body": "Updated comment text @charlie"
}
```

### Delete Comment

**DELETE** `/api/files/{file_id}/comments/{comment_id}`

Delete a comment.  Only the comment author may delete it.

**Response:** `204 No Content`

### Resolve / Unresolve Comment

**PATCH** `/api/files/{file_id}/comments/{comment_id}/resolve`

Mark a comment thread as resolved or unresolved.

**Request:**
```json
{
  "is_resolved": true
}
```

### List Annotations

**GET** `/api/files/{file_id}/annotations`

Returns all PDF page annotations for a document, ordered by page then creation time.

**Response (200):**
```json
{
  "file_id": 1,
  "annotations": [
    {
      "id": 1,
      "file_id": 1,
      "user_id": "alice",
      "page": 1,
      "x": 100.0,
      "y": 200.0,
      "width": 150.0,
      "height": 20.0,
      "content": "Important paragraph",
      "annotation_type": "highlight",
      "color": "#ffff00",
      "created_at": "2026-03-21T12:00:00+00:00",
      "updated_at": "2026-03-21T12:00:00+00:00"
    }
  ],
  "total": 1
}
```

### Create Annotation

**POST** `/api/files/{file_id}/annotations`

Create a new annotation on a PDF page.

**Request:**
```json
{
  "page": 1,
  "x": 100.0,
  "y": 200.0,
  "width": 150.0,
  "height": 20.0,
  "content": "Important paragraph",
  "annotation_type": "highlight",
  "color": "#ffff00"
}
```

Allowed `annotation_type` values: `note`, `highlight`, `underline`, `strikethrough`.

### Update Annotation

**PUT** `/api/files/{file_id}/annotations/{annotation_id}`

Update an existing annotation.  Only the annotation author may update it.

**Request** (all fields optional):
```json
{
  "content": "Updated note",
  "color": "#00ff00"
}
```

### Delete Annotation

**DELETE** `/api/files/{file_id}/annotations/{annotation_id}`

Delete an annotation.  Only the annotation author may delete it.

**Response:** `204 No Content`

### List Mentionable Users

**GET** `/api/users/mentionable`

Returns all non-blocked user profiles for the @mention autocomplete.

**Response (200):**
```json
[
  { "user_id": "alice", "display_name": "Alice Anderson" },
  { "user_id": "bob", "display_name": "Bob Baker" }
]
```

---

## File Sharing & Permissions

DocuElevate supports per-user document sharing with role-based access control.

### Roles

| Role     | View | Comment / Annotate | Edit metadata | Delete | Share |
|----------|------|--------------------|---------------|--------|-------|
| `owner`  | ✓    | ✓                  | ✓             | ✓      | ✓     |
| `editor` | ✓    | ✓                  | ✓             | ✗      | ✗     |
| `viewer` | ✓    | ✓                  | ✗             | ✗      | ✗     |

- Only the **file owner** can share a document, change roles, or delete the document.
- When a user is **@mentioned** in a comment they are automatically granted `viewer` access to the document (multi-user mode only).

---

### List Shares

**GET** `/api/files/{file_id}/shares`

Returns all active shares for a document.  Only the file owner (or an admin) may call this endpoint.

**Response (200):**
```json
[
  {
    "id": 1,
    "file_id": 42,
    "owner_id": "alice",
    "shared_with_user_id": "bob",
    "role": "viewer",
    "created_at": "2026-03-22T10:00:00+00:00",
    "updated_at": "2026-03-22T10:00:00+00:00"
  }
]
```

**Error Responses:**
- `403`: Not the file owner
- `404`: File not found

---

### Create Share

**POST** `/api/files/{file_id}/shares`

Share a document with another user.  Only the file owner may call this endpoint.  If the user already has a share, their role is updated.

**Request:**
```json
{
  "shared_with_user_id": "bob",
  "role": "viewer"
}
```

`role` must be `"viewer"` (default) or `"editor"`.

**Response (201):**
```json
{
  "id": 1,
  "file_id": 42,
  "owner_id": "alice",
  "shared_with_user_id": "bob",
  "role": "viewer",
  "created_at": "2026-03-22T10:00:00+00:00",
  "updated_at": "2026-03-22T10:00:00+00:00"
}
```

**Error Responses:**
- `403`: Not the file owner
- `422`: Invalid role, empty user ID, or sharing with self

---

### Update Share Role

**PUT** `/api/files/{file_id}/shares/{share_id}`

Change the role of an existing share.  Only the file owner may call this endpoint.

**Request:**
```json
{
  "role": "editor"
}
```

**Response (200):** Updated share object.

**Error Responses:**
- `403`: Not the file owner
- `404`: Share not found
- `422`: Invalid role

---

### Revoke Share

**DELETE** `/api/files/{file_id}/shares/{share_id}`

Remove a user's access to a document.  Only the file owner may revoke shares.

**Response (200):**
```json
{ "status": "success", "message": "Share revoked successfully" }
```

**Error Responses:**
- `403`: Not the file owner
- `404`: Share not found

---

### Pass a letter on inside the Tribe

Only the owner may call these. The person must be in one of the owner's Tribes, otherwise `404`. A private letter, one of protection level E and one that still waits for a person answer `409`.

- **PUT** `/api/files/{file_id}/copies/{user_id}`: give read access and put the letter into that person's compartment. Nothing is copied.
- **DELETE** `/api/files/{file_id}/copies/{user_id}`: take it back, including later deliveries. Files already in a storage stay.
- **POST** `/api/files/{file_id}/copies/{user_id}/storage`: also deliver it to that person's own storage (`202`). `409` when it was not passed on, the person has no storage, or there is no finished PDF.

---

### List Shared With

**GET** `/api/files/{file_id}/shared-with`

Returns who a document is shared with.  Accessible to any user with at least `viewer` access (owner, editors, and viewers can all call this).

**Response (200):**
```json
[
  {
    "share_id": 1,
    "user_id": "bob",
    "display_name": "Bob Baker",
    "role": "viewer"
  }
]
```

## Reading all letters of somebody else

See the [guide](howto/LetOthersReadYourLetters.md). Everybody decides only about their own letters. Restricted API
tokens are refused, and the calls answer `404` without user accounts.

- **GET** `/api/reading-grants`: the members of your Tribes, whether they may read all your letters and whether you may read theirs
- **PUT**, **DELETE** `/api/reading-grants/{user_id}`: let a member of your Tribe read all your letters, take it back

## Assignment rules

Rules for whom letters are about, and why a letter was assigned. See the [guide](howto/AssignmentRules.md). All calls
work on the caller's own rules and letters. Restricted API tokens are refused.

A rule has `conditions` (`{"any": [[{"kind", "value"}]], "except": [...]}`: one group has to match as a whole, no
exception may), a `target` (`me`, `taxperson:<id>`, `property:<id>`, `member:<user id>`) and an `action`: `about` only
notes it, `address` gives new letters to a member of the Tribe. Kinds are `recipient`, `sender`, `address`, `number`, `text`.

- **GET**, **POST** `/api/assignment-rules`: list the rules with the possible targets, store a rule
- **PUT**, **DELETE** `/api/assignment-rules/{rule_id}`: change or delete a rule
- **GET** `/api/assignment-rules/{rule_id}/letters`: the newest letters of a rule
- **POST** `/api/assignment-rules/preview`: count the letters that conditions match; nothing is stored
- **POST** `/api/assignment-rules/understand`: turn a sentence into rules with AI; nothing is stored
- **GET** `/api/files/{file_id}/assignment`: which rule was applied and why, and what else decided
- **PUT** `/api/files/{file_id}/assignment`: say whom the letter is about
- **POST** `/api/files/{file_id}/assignment/wrong`: say that a rule was wrong; the answer proposes changes to it

## Emergency folder

Documents that trusted people may open after a waiting period (#1543). See the [guide](howto/EmergencyFolder.md). All
calls work on the caller's own folder and answer `404` while `FEATURE_EMERGENCY_FOLDER` is off. Only the owner in person can
change something or answer a request: assistants and restricted API tokens are refused.

- **GET** `/api/emergency-folder`: documents, trusted people with their state, waiting period and note
- **PUT** `/api/emergency-folder`: change the waiting period (1, 3, 7, 14 or 30 days) or the note
- **GET** `/api/emergency-folder/candidates?q=`: own documents that can be added
- **GET**, **PUT**, **DELETE** `/api/emergency-folder/documents/{file_id}`: is it in the folder, add it, take it out
- **POST** `/api/emergency-folder/contacts`: name a trusted person; they get a mail with their link
- **POST** `/api/emergency-folder/contacts/{contact_id}/refuse`, `/open` or `/resend`: refuse or close, open at once, send the link again
- **DELETE** `/api/emergency-folder/contacts/{contact_id}`: remove a person; their links stop working at once

The trusted person uses `/emergency/<token>` without an account. The token is stored only as a hash.

## Account deletion

`DELETE /api/account` requires authentication and the JSON body `{"confirmation":"DELETE MY ACCOUNT"}`. Browser requests require the session CSRF token; mobile clients use bearer authentication. The target is always the authenticated account. `GET /api/account` returns its lifecycle status. Legal holds or unsafe paths return `409`; cleanup errors return `503` and can be retried through the same endpoint. Successful completion returns `status: deleted`. See [AccountDeletion.md](AccountDeletion.md) for ownership, index cleanup and retention boundaries.

### Sort by person: recipient profiles and carve-out dry run (#1143, #1145)

Tribe admins only (`403` otherwise). Page: `/tribe/<tribe_id>/carveout`.

| Endpoint | Purpose |
|---|---|
| `GET/POST /api/tribes/{tribe_id}/carveout/profiles` | List or add a profile. `kind` is `person` (`user_id` = a member) or `household` (`member_ids` = members). Lists: `names`, `aliases`, `emails`, `identifiers`, `addresses` (max 50 each). |
| `PUT/DELETE /api/tribes/{tribe_id}/carveout/profiles/{id}` | Replace or remove a profile. |
| `POST /api/tribes/{tribe_id}/carveout/dry-run` | Queue the check of the caller's **own** documents (`409` without profiles). Stores results only. |
| `GET /api/tribes/{tribe_id}/carveout/report` | Counts per decision, per category (`health`, `finance`, `other`) and per person. |
| `GET /api/tribes/{tribe_id}/carveout/results?decision=&person=` | Classified documents with the evidence for each decision and the admin's `confirmed_recipients` (`null` while undecided). |
| `POST /api/tribes/{tribe_id}/carveout/decisions` | Body `{"file_ids": [...], "people": [...]}`: confirm or correct whom the listed documents are for; `people: []` means "not for anyone else". Only listed documents change. Survives a new dry run. |
| `POST /api/tribes/{tribe_id}/carveout/deliver` | Queue copies of every decided document (`auto` results and confirmed ones) to each person's own destinations. Copies only, idempotent, in throttled batches. |
| `GET /api/tribes/{tribe_id}/carveout/deliveries` | Per person: `delivered`, `waiting`, `failed` (with the reason), `withdrawn`; plus the documents still undecided. |
| `GET /api/tribes/{tribe_id}/carveout/deliveries.csv` | The same rows as a CSV download. |
| `POST /api/tribes/{tribe_id}/carveout/deliveries/{id}/withdraw` | Mark a copy as withdrawn and stop further copies to that person. The file in their storage is not deleted; the report shows where it is. |

The check is deterministic (no AI). Strong signals: a name, alias or household label in the address block, an e-mail address, a customer/contract/insurance number. Weak: a name elsewhere, an address line. Decisions: `auto` (one person, strong), `shared` (several, or a household label), `review` (only weak signals, or a health/finance document for several people), `unmatched`. The dry run moves, shares and delivers nothing; split stack scans are counted by their parts. "Deliver copies" adds each person as a delivery recipient (reason `carveout`) and uploads a copy to their own destinations; owner, Tribe, privacy flag, shares and the original's location stay unchanged.

### Receipt inbox by mail (#1649)

A mail destination (`integration_type: EMAIL`) with `"receipt_inbox": true` in its config sends only documents with a
confirmed tax entry, once per document, when the entry is confirmed. `attachment_name` sets the file name pattern
(placeholders `{date}`, `{sender}`, `{amount}`, `{category}`, `{year}`, `{title}`; `400` for others). Saving a mail
destination refuses a recipient that is not one plain address (`400`). `receipt_program` (optional: `wiso`, `lexware`,
`sevdesk`, `fastbill`, `buchhaltungsbutler`; `400` for others) only tells the form which hints to show.

`POST /api/integrations/{id}/receipt-inbox/send-year` with `{"year": 2026, "apply": false}` lists the caller's own
documents with a confirmed entry for that year that this inbox has not received yet (at most 500); `"apply": true`
queues them. `404` for another owner's destination, `409` when the destination is not a receipt inbox or is off.
See [howto/ReceiptInbox.md](howto/ReceiptInbox.md).

### Context profile for agents (#1579)

`GET /api/account/context` returns the caller's own profile: `calendar_configured`, `employer`,
`employer_reimburses` (`travel`, `overnight`, `meals`), `has_business`, `business_profit_method` (`euer`, `balance`,
`none`), `objects` (`id`, `name`, `address`, `kind` = `rental` | `own_use` | `association`, `tax_person_id`, max. 20),
`tax_people` (`id`, `name`, `names` = spellings on letters; people without an account whose tax return you do, max. 10)
and `notes_for_agents` (max. 2,000 characters). `objects` and `tax_people` replace the whole list: send the `id` of the
ones you keep. An unknown `tax_person_id`, or removing a person with answered receipts, answers `422`. Open tax
suggestions are sorted again after a change. `PUT` changes only the fields sent. `calendar_ics_url` is write-only: stored encrypted, refused with `422`
when it is not http(s)/webcal or points at a private host; an empty string removes it. Saving refreshes `Kontext.md`
in the `_index` folder of destinations with companion files. See [howto/AgentCompanionFiles.md](howto/AgentCompanionFiles.md).

### Accounts list (#1629)

`GET /api/financial-accounts` lists the caller's own accounts (suggested first): `institution`, `kind` (`current`,
`savings`, `credit_card`, `depot`, `loan`, `payment_service`), `label`, `number_masked` (`•••• 1234`, the full number
is never returned), `rhythm` (`monthly`, `quarterly`, `yearly`, `none`), `purpose` (`private`, `business`, `rental`),
`property_name` (only for `rental`), `status` (`suggested`, `confirmed`, `ignored`), `documents`, `months` and
`missing_months`. `POST` adds an account by hand (confirmed at once); `PATCH /{id}` changes the fields sent (`404` for
another owner's account, `409` when the number is already on another of your accounts, `422` for an invalid IBAN).
`POST /api/financial-accounts/detect` with `{"days": 90, "apply": false}` lists the accounts found in your own
statements of that period without saving anything; `"apply": true` stores them as suggestions and links the
statements. No AI call is made. See [howto/AccountsList.md](howto/AccountsList.md).

### Bank connections over FinTS (#1633)

Read-only. All routes answer `404` (`not_enabled`) while `FINTS_PRODUCT_ID` is empty, and `404` for another owner's
connection or account. The PIN is part of each request that talks to the bank and is not stored.

- `GET /api/bank-connections` lists the caller's connections with their accounts (masked numbers).
- `GET /api/bank-connections/bank?code=` returns `bank_code`, `name` and `known` for a bank code or German IBAN.
- `POST /api/bank-connections` with `bank_code`, `login`, `pin` and optional `customer_id` and `server_url` (only for
  unknown banks; https, public host) signs in and fetches the last 90 days.
- `POST /api/bank-connections/{id}/fetch` with `pin` and optional `method` or `medium` fetches new transactions.
- `POST /api/bank-connections/{id}/approve` with `pin` and optional `tan` continues after an approval.
- `keep_pin: true` in these three keeps the PIN encrypted once the bank accepted it, if the operator allows it. Then
  `pin` can be left out of `fetch` and `approve`; without a kept PIN they answer `422` (`pin_needed`).
- `DELETE /api/bank-connections/{id}/pin` deletes the kept PIN.
- `PATCH /api/bank-connections/{id}/accounts/{account_id}` with `fetch_statements` switches PDF statements on or off.
- `DELETE /api/bank-connections/{id}` deletes the sign-in; fetched transactions stay.

The three `POST` routes return `connection` and `step`. `step.status` is `choose_method` or `choose_medium` (with
`options`; answer with `fetch`), `approve` (`text`, `image`, `decoupled`, `waiting`, `wait_first`, `wait_next`,
`auto_poll`; answer with `approve`), `done` (`new`, `unreadable`, `fetched`, `failed`, `unsupported`, `statements`,
`statements_left`, `statements_failed`, `statements_unreadable`, `replies`) or
`error` (`code`, `replies`). `409` (`busy`) means that another request is talking to this bank.
See [howto/BankConnections.md](howto/BankConnections.md).

### Bank accounts through Enable Banking (#1633)

`404` while `ENABLE_BANKING_ENABLED` is off. Only the caller's own key and consents.

- `GET /api/bank-consents` returns `key` (`own`, `operator` or null), `redirect_url` and `connections` (with
  `consent_until`, `status` `new`, `active` or `expired`, and `last_error`).
- `PUT /api/bank-consents/key` with `application_id` and `private_key` checks and stores the caller's own access;
  the answer is `active` and `redirect_known`. `DELETE` on the same path removes it.
- `GET /api/bank-consents/banks?country=DE` lists the banks.
- `POST /api/bank-consents` with `bank`, `country` and `psu_type` begins or renews a consent and returns the `url` to open.
- `POST /api/bank-consents/finish` with `code` and `state` from the return address takes the consent over.
- `POST /api/bank-consents/{id}/fetch` queues a fetch; `DELETE /api/bank-consents/{id}` ends the consent.

See [howto/EnableBanking.md](howto/EnableBanking.md).

### Transactions of an account (#1632)

Only the account's owner; everybody else gets `404`.

- `GET /api/financial-accounts/{id}/lines?month=YYYY-MM` returns `account`, `months`, `month` and `lines` (with
  `source`: `fints`, `csv`, `camt`, `mt940`, `pdf`, `file_id` of the statement document, and `payment_kind`:
  `standing_order`, `transfer`, `direct_debit` or null when the bank does not say how the money left).
- `POST /api/financial-accounts/{id}/import` (multipart: `file` up to 5 MB, `apply`, optional `mapping` as JSON) reads
  a CSV, CAMT.053 or MT940 export. Without `apply=true` it only answers `preview` with `lines`, `new`, `pending`,
  `unreadable`, `first`, `last` and a `sample`. An unknown CSV answers `needs_mapping` with `columns`; send it again
  with `mapping` (`date`, `amount` or `debit`/`credit`, optional `value_date`, `counterparty`, `reference`,
  `currency`, `invert`). `422` names the problem in `detail`.
- `DELETE /api/financial-accounts/{id}/csv-mapping` forgets the remembered columns.
- `POST /api/financial-accounts/{id}/read-statements` queues the filed statement PDFs that were not read yet (`202`,
  `queued`).
- `lines` also returns `unread`, the filed statements without transactions: `file_id`, `title`, `month`, `ai` (`yes`,
  `off`, `protected`) and `state` (`waiting`, `unproven`, `no_lines`, `too_long`, `off`, `failed` or null).
- `POST /api/financial-accounts/{id}/statements/{file_id}/read-with-ai` has one of them read with AI (`202`). Lines are
  stored only if the balances prove them. `409` says why it cannot start: `not_confirmed`, `has_lines`, `protected`
  or `ai_off`.

See [howto/BankLines.md](howto/BankLines.md).

### Payments and receipts (#1606)

Only the caller's own bank lines and own documents; everything else is `404`.

- `GET /api/payments/{year}?month=1-12` returns `suggested`, `missing` (business accounts), `unpaid`, `matched`,
  `not_needed` and a `summary` with the counts. A matched or suggested payment has `documents` and a `rule`
  (`reference`, `iban`, `similar`, `sum`, `user`).
- `GET /api/payments/{year}/missing?month=1-12&limit=100&offset=0` returns only date, amount and payee of the
  payments in `missing`, with `total`, `next_offset` and `waiting_for_user` (payments whose suggested receipt waits
  for a yes). It is the only one of these routes a limited token can call, with the scope `payments:read`.
- `POST /api/payments/match` compares again (`202`).
- `GET /api/payments/lines/{id}/candidates` lists up to 10 documents that could belong to a payment.
- `POST /api/payments/lines/{id}/links` with `{"file_ids": [1]}` (up to 5) links by hand; `/accept` says yes to the
  suggestion; `/undo` refuses or undoes, and the pair is not proposed again. Linking closes the document's payment fact
  when it is the only one and the amount is equal; `/undo` opens what this payment closed.
- `PUT /api/payments/lines/{id}` with `{"no_receipt_needed": true}` takes a payment off the list.
- `POST /api/payments/{year}/package` queues the ZIP for the tax adviser (`202` with `id`; `409` when there is nothing).
  Status, download and link: `/api/tax-folder/exports/{id}`.

See [howto/PaymentsAndReceipts.md](howto/PaymentsAndReceipts.md).

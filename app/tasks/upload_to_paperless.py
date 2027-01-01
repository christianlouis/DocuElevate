#!/usr/bin/env python3

import hashlib
import json
import logging
import os
import time
from typing import Any, Optional

import requests

from app.celery_app import celery
from app.config import settings
from app.tasks.paper_number import send_number_of
from app.tasks.retry_config import UploadTaskWithRetry
from app.utils import log_task_progress
from app.utils.paperless_fields import HandoverResult, PaperlessLookup, build_handover, resolve_handover

logger = logging.getLogger(__name__)

# Upper bound on status checks; the real limit is the time budget from
# settings.paperless_poll_timeout (see paperless_poll_delays).
POLL_MAX_ATTEMPTS = 200
POLL_INTERVAL_SEC = 3
POLL_MAX_INTERVAL_SEC = 30
DEFAULT_POLL_TIMEOUT_SEC = 300
# Upload timeouts: the connect phase is short, the read phase (sending the
# body and waiting for Paperless to answer) scales with the file size.
UPLOAD_CONNECT_TIMEOUT_SEC = 15.0
UPLOAD_READ_BASE_SEC = 60.0
# Assume a slow link of about 0.5 MB/s so large scans get enough time.
UPLOAD_READ_SEC_PER_MB = 2.0
DEFAULT_UPLOAD_TIMEOUT_MAX_SEC = 900
# Sentinel value used to indicate missing/unknown metadata that should not be set as custom fields
METADATA_UNKNOWN_PLACEHOLDER = "Unknown"


def _get_headers():
    """Returns HTTP headers for Paperless-ngx API calls."""
    return {"Authorization": f"Token {settings.paperless_ngx_api_token}"}


def _paperless_api_url(path: str) -> str:
    """
    Constructs a full Paperless-ngx API URL using `settings.paperless_host`.
    Ensures the path is appended with a leading slash if missing.
    """
    host = settings.paperless_host.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    return f"{host}{path}"


def normalize_metadata_value(value) -> str:
    """
    Normalizes a metadata value to a string suitable for Paperless custom fields.

    Args:
        value: The metadata value to normalize

    Returns:
        Empty string if value should be excluded, otherwise the string representation
    """
    if value is None:
        return ""
    str_value = str(value)
    # Exclude empty strings and the "Unknown" placeholder
    if not str_value or str_value == METADATA_UNKNOWN_PLACEHOLDER:
        return ""
    return str_value


def _is_duplicate_error(result_message: str) -> bool:
    """
    Determine whether a Paperless task failure indicates a duplicate document.

    Args:
        result_message: Failure result string from Paperless.

    Returns:
        True if the message indicates a duplicate, otherwise False.
    """
    if not result_message:
        return False
    lowered = result_message.lower()
    return "duplicate" in lowered and "not consuming" in lowered


def paperless_poll_delays(timeout: object = None) -> list[float]:
    """Return the sleep before each Paperless task-status check.

    Paperless often needs minutes to OCR a large scan, so a fixed 30-second
    window failed many uploads that would have succeeded. The checks start
    every POLL_INTERVAL_SEC seconds for the first 30 seconds, then back off by
    half each time up to POLL_MAX_INTERVAL_SEC, until *timeout* seconds
    (default: ``settings.paperless_poll_timeout``) have been spent waiting.
    """
    if timeout is None:
        timeout = getattr(settings, "paperless_poll_timeout", DEFAULT_POLL_TIMEOUT_SEC)
    try:
        budget = float(timeout)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        budget = float(DEFAULT_POLL_TIMEOUT_SEC)
    if budget <= 0:
        budget = float(DEFAULT_POLL_TIMEOUT_SEC)

    delays: list[float] = []
    waited = 0.0
    delay = float(POLL_INTERVAL_SEC)
    while waited < budget and len(delays) < POLL_MAX_ATTEMPTS:
        step = min(delay, budget - waited)
        delays.append(step)
        waited += step
        if waited >= 30:
            delay = min(delay * 1.5, float(POLL_MAX_INTERVAL_SEC))
    return delays


def _setting_number(name: str, default: float) -> float:
    """Read a numeric setting, falling back to *default* when it is missing or not a number."""
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    return number if number > 0 else float(default)


def paperless_upload_timeout(file_size: int | None) -> tuple[float, float]:
    """Return the ``(connect, read)`` timeout for posting a document to Paperless-ngx.

    The read timeout covers sending the body and waiting for Paperless to
    answer, so it grows with the file size: ``60 s + 2 s per MB``. It is never
    shorter than ``settings.http_request_timeout`` and never longer than
    ``settings.paperless_upload_timeout_max``.
    """
    ceiling = _setting_number("paperless_upload_timeout_max", DEFAULT_UPLOAD_TIMEOUT_MAX_SEC)
    floor = min(_setting_number("http_request_timeout", 120), ceiling)
    size_mb = max(file_size or 0, 0) / (1024 * 1024)
    read = UPLOAD_READ_BASE_SEC + size_mb * UPLOAD_READ_SEC_PER_MB
    return UPLOAD_CONNECT_TIMEOUT_SEC, min(max(read, floor), ceiling)


def file_md5(file_path: str) -> str:
    """Return the MD5 hex digest Paperless-ngx stores as a document's ``checksum``."""
    digest = hashlib.md5(usedforsecurity=False)
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_checksums(file_path: str) -> tuple[str, str]:
    """Return the checksums Paperless-ngx may store for *file_path*: SHA-256 (3.x) and MD5 (2.x)."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest(), file_md5(file_path)


def find_existing_document(host: str, headers: dict[str, str], file_path: str) -> int | None:
    """Return the id of the Paperless document that already holds this exact file, or ``None``.

    Paperless-ngx 3.x stores a second copy of a known file instead of rejecting it, so a redelivery or a
    retry has to look first. A failed lookup never stops the upload.
    """
    try:
        for checksum in file_checksums(file_path):
            doc_id = find_document_by_checksum(host, headers, checksum)
            if doc_id is not None:
                return doc_id
    except (OSError, requests.exceptions.RequestException, TypeError, ValueError) as exc:
        logger.warning("Paperless lookup before the upload failed: %s", type(exc).__name__)
    return None


def read_task_outcome(task: dict[str, Any]) -> tuple[str, int | None, str]:
    """Read a Paperless task record as ``(state, document_id, message)``.

    Paperless-ngx 2.x (API up to 9) answers ``SUCCESS``, ``related_document`` and ``result``. Version 3.x
    answers in API 10 by default: ``success``, ``related_document_ids`` and ``result_data``. ``state`` is
    ``"success"``, ``"failure"`` or ``"pending"``.
    """
    status = str(task.get("status") or "").lower()
    state = {"success": "success", "failure": "failure", "revoked": "failure"}.get(status, "pending")
    result_data = task.get("result_data")
    details = result_data if isinstance(result_data, dict) else {}
    related = task.get("related_document_ids")
    candidate = (
        task.get("related_document")
        or (related[0] if isinstance(related, list) and related else None)
        or details.get("document_id")
    )
    message = task.get("result") or details.get("error_message") or details.get("reason") or ""
    if state == "failure" and details.get("duplicate_of"):
        message = f"Not consuming: duplicate of document {details['duplicate_of']}. {message}".strip()
    return state, int(candidate) if candidate else None, str(message)


def find_document_by_checksum(host: str, headers: dict[str, str], checksum: str, timeout: float = 30) -> int | None:
    """Return the id of the Paperless document whose original has *checksum*, or ``None``."""
    resp = requests.get(
        f"{host.rstrip('/')}/api/documents/",
        headers=headers,
        params={"checksum__iexact": checksum, "fields": "id"},
        timeout=timeout,
    )
    resp.raise_for_status()
    data = resp.json()
    results = data.get("results", []) if isinstance(data, dict) else data
    for item in results or []:
        if isinstance(item, dict) and item.get("id") is not None:
            return int(item["id"])
    return None


def wait_for_document_by_checksum(
    host: str, headers: dict[str, str], checksum: str | tuple[str, ...], delays: list[float] | None = None
) -> int | None:
    """After an upload timed out, wait until Paperless shows a document with *checksum*.

    Paperless may have received the whole file and still be consuming it when
    our read timeout fired. Retrying blindly would upload it a second time, so
    first look for the document for the usual poll budget. Returns the document
    id, or ``None`` when it never appears (then a retry is safe). Several checksums may be
    given, because Paperless-ngx 3.x stores SHA-256 and 2.x stores MD5.
    """
    checksums = (checksum,) if isinstance(checksum, str) else checksum
    for delay in paperless_poll_delays() if delays is None else delays:
        try:
            doc_id = None
            for candidate in checksums:
                doc_id = find_document_by_checksum(host, headers, candidate)
                if doc_id is not None:
                    break
        except (requests.exceptions.RequestException, ValueError) as exc:
            logger.warning("Paperless checksum lookup failed: %s", type(exc).__name__)
            doc_id = None
        if doc_id is not None:
            return doc_id
        time.sleep(delay)
    return None


def poll_task_for_document_id(task_id: str) -> Optional[int]:
    """
    Polls /api/tasks/?task_id=<uuid> until the task succeeded or failed,
    or until we run out of attempts. Reads both task formats (see read_task_outcome).

    On success: returns the int document id.
    On failure: raises RuntimeError with the task's message.
    If times out, raises TimeoutError.
    """
    url = _paperless_api_url("/api/tasks/")
    delays = paperless_poll_delays()

    for attempt, delay in enumerate(delays, start=1):
        try:
            resp = requests.get(
                url, headers=_get_headers(), params={"task_id": task_id}, timeout=settings.http_request_timeout
            )
            resp.raise_for_status()
            tasks_data = resp.json()
        except requests.exceptions.RequestException as exc:
            logger.warning("Failed to poll for task_id='%s'. Attempt=%d Error=%s", task_id, attempt, exc)
            time.sleep(delay)
            continue

        if isinstance(tasks_data, dict) and "results" in tasks_data:
            tasks_data = tasks_data["results"]

        if tasks_data:
            task_info = tasks_data[0]
            state, document_id, result_message = read_task_outcome(task_info)
            if state == "success":
                if document_id is not None:
                    return document_id
                raise RuntimeError(f"Task {task_id} completed but no doc ID found. Task info: {task_info}")
            if state == "failure":
                if _is_duplicate_error(result_message):
                    logger.info("Task %s reported duplicate document: %s", task_id, result_message)
                    return None
                raise RuntimeError(f"Task {task_id} failed: {result_message}")

        time.sleep(delay)

    raise TimeoutError(f"Task {task_id} didn't reach SUCCESS within {sum(delays):.0f} seconds ({len(delays)} checks).")


def get_custom_field_id(field_name: str) -> int:
    """
    Retrieves the ID of a custom field by its name from Paperless-ngx.

    Args:
        field_name: The name of the custom field to look up

    Returns:
        The integer ID of the custom field

    Raises:
        ValueError: If the custom field is not found
    """
    url = _paperless_api_url("/api/custom_fields/")
    try:
        resp = requests.get(url, headers=_get_headers(), timeout=settings.http_request_timeout)
        resp.raise_for_status()
        data = resp.json()

        # Handle paginated response
        results = data.get("results", []) if isinstance(data, dict) else data

        for field in results:
            if field.get("name") == field_name:
                return field.get("id")

        raise ValueError(f"Custom field '{field_name}' not found in Paperless-ngx")
    except requests.exceptions.RequestException as exc:
        logger.error(f"Failed to retrieve custom fields from Paperless: {exc}")
        raise


def set_document_custom_fields(doc_id: int, custom_fields: dict, task_id: str) -> None:
    """
    Updates custom fields for a document in Paperless-ngx using PATCH.

    Args:
        doc_id: The Paperless document ID
        custom_fields: Dictionary mapping field names to values
        task_id: Task ID for logging
    """
    if not custom_fields:
        return

    # Build custom_fields array for PATCH request
    custom_fields_array = []
    for field_name, value in custom_fields.items():
        normalized_value = normalize_metadata_value(value)
        if normalized_value:  # Only set non-empty values
            try:
                field_id = get_custom_field_id(field_name)
                custom_fields_array.append({"field": field_id, "value": normalized_value})
                logger.info(
                    f"[{task_id}] Mapped custom field '{field_name}' to ID {field_id} with value '{normalized_value}'"
                )
            except ValueError as e:
                logger.warning(f"[{task_id}] {str(e)}, skipping this field")
                continue

    if not custom_fields_array:
        logger.info(f"[{task_id}] No valid custom fields to set")
        return

    # PATCH the document with custom fields
    url = _paperless_api_url(f"/api/documents/{doc_id}/")
    payload = {"custom_fields": custom_fields_array}

    try:
        logger.info(f"[{task_id}] Setting custom fields for document {doc_id}: {payload}")
        resp = requests.patch(url, headers=_get_headers(), json=payload, timeout=settings.http_request_timeout)
        resp.raise_for_status()
        logger.info(f"[{task_id}] Successfully set custom fields for document {doc_id}")
    except requests.exceptions.RequestException as exc:
        logger.error(f"[{task_id}] Failed to set custom fields for document {doc_id}: {exc}")
        # Don't raise - this is a non-critical failure, document is already uploaded
        logger.error(f"[{task_id}] Response: {getattr(exc.response, 'text', '<no response>')}")


def _handover(
    metadata: dict,
    filename: str,
    task_id: str | None,
    cfg: dict | None = None,
    host: str | None = None,
    headers: dict | None = None,
) -> HandoverResult:
    """Resolve title, date, correspondent, type and tags for the upload. Never raises."""
    try:
        lookup = PaperlessLookup(
            host or settings.paperless_host, headers or _get_headers(), timeout=settings.http_request_timeout
        )
        return resolve_handover(build_handover(metadata, filename), lookup, cfg)
    except Exception as exc:  # noqa: BLE001 - the upload matters more than the extra fields
        logger.warning(
            "[%s] Paperless field handover failed (%s); uploading with the file name as title",
            task_id,
            type(exc).__name__,
        )
        return HandoverResult(data={"title": filename})


@celery.task(base=UploadTaskWithRetry, bind=True)
def upload_to_paperless(self, file_path: str, file_id: int = None):
    """
    Uploads a file to Paperless-ngx and sets custom fields from metadata.

    Args:
        file_path: Path to the file to upload
        file_id: Optional file ID to associate with logs
    """
    task_id = self.request.id
    logger.info(f"[{task_id}] Starting Paperless upload: {file_path}")
    log_task_progress(
        task_id,
        "upload_to_paperless",
        "in_progress",
        f"Uploading to Paperless: {os.path.basename(file_path)}",
        file_id=file_id,
    )

    if not os.path.exists(file_path):
        error_msg = f"File not found: {file_path}"
        logger.error(f"[{task_id}] {error_msg}")
        log_task_progress(task_id, "upload_to_paperless", "failure", error_msg, file_id=file_id)
        raise FileNotFoundError(error_msg)

    # Extract filename
    filename = os.path.basename(file_path)

    # Check if Paperless settings are configured
    if not settings.paperless_host or not settings.paperless_ngx_api_token:
        error_msg = "Paperless-ngx credentials are not fully configured"
        logger.error(f"[{task_id}] {error_msg}")
        log_task_progress(task_id, "upload_to_paperless", "failure", error_msg, file_id=file_id)
        raise ValueError(error_msg)

    # Try to load metadata from accompanying JSON file
    metadata = {}
    json_path = os.path.splitext(file_path)[0] + ".json"
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                metadata = json.load(f)
            logger.info(f"[{task_id}] Loaded metadata from {json_path}")
        except Exception as e:
            logger.warning(f"[{task_id}] Failed to load metadata from {json_path}: {e}")
            metadata = {}
    else:
        logger.info(f"[{task_id}] No metadata file found at {json_path}")

    existing_doc_id = find_existing_document(settings.paperless_host, _get_headers(), file_path)
    if existing_doc_id is not None:
        logger.info(f"[{task_id}] Paperless already holds this file as document {existing_doc_id}; skipping upload")
        log_task_progress(
            task_id,
            "upload_to_paperless",
            "skipped",
            f"Already in Paperless as document {existing_doc_id} - skipping",
            file_id=file_id,
        )
        return {
            "status": "Duplicate",
            "paperless_task_id": None,
            "paperless_document_id": existing_doc_id,
            "file_path": file_path,
        }

    # Upload the PDF
    logger.info(f"[{task_id}] Posting document to Paperless")
    log_task_progress(task_id, "post_document", "in_progress", "Posting to Paperless API", file_id=file_id)
    post_url = _paperless_api_url("/api/documents/post_document/")
    try:
        file_size: int | None = os.path.getsize(file_path)
    except OSError:
        file_size = None
    upload_timeout = paperless_upload_timeout(file_size)
    timed_out_doc_id: int | None = None
    handover = _handover(metadata, filename, task_id)
    with open(file_path, "rb") as f:
        files = {
            "document": (filename, f, "application/pdf"),
        }
        data = handover.data

        try:
            logger.debug("Posting document to Paperless: file=%s", filename)
            resp = requests.post(post_url, headers=_get_headers(), files=files, data=data, timeout=upload_timeout)
            resp.raise_for_status()
        except requests.exceptions.ReadTimeout as exc:
            # Paperless may still have accepted the file. Look for it before
            # letting Celery retry, so a retry does not create a duplicate.
            logger.warning(
                "[%s] Paperless upload read timeout after %.0f s; checking whether it arrived",
                task_id,
                upload_timeout[1],
            )
            timed_out_doc_id = wait_for_document_by_checksum(
                settings.paperless_host, _get_headers(), file_checksums(file_path)
            )
            if timed_out_doc_id is None:
                error_msg = (
                    f"Paperless upload timed out after {upload_timeout[1]:.0f} s and the document did not appear"
                )
                log_task_progress(task_id, "upload_to_paperless", "failure", error_msg, file_id=file_id)
                raise exc
        except requests.exceptions.RequestException as exc:
            error_msg = f"Failed to upload to Paperless: {exc}"
            response_text = getattr(exc.response, "text", "<no response>")
            logger.error(
                f"[{task_id}] Failed to upload document '%s' to Paperless. Error: %s. Response=%s",
                file_path,
                exc,
                response_text,
            )
            log_task_progress(
                task_id,
                "upload_to_paperless",
                "failure",
                error_msg,
                file_id=file_id,
                detail=(
                    f"Failed to upload document to Paperless.\n"
                    f"File: {file_path}\nError: {exc}\nResponse: {response_text}"
                ),
            )
            raise

        if timed_out_doc_id is None:
            raw_task_id = resp.text.strip().strip('"').strip("'")
            logger.info(f"[{task_id}] Received Paperless task ID: {raw_task_id}")
            log_task_progress(task_id, "post_document", "success", f"Task ID: {raw_task_id}", file_id=file_id)
        else:
            raw_task_id = ""
            logger.info(f"[{task_id}] Paperless accepted the document despite the timeout => ID={timed_out_doc_id}")

    if timed_out_doc_id is not None:
        doc_id: int | None = timed_out_doc_id
    else:
        # Poll tasks until success/fail => get doc_id
        logger.info(f"[{task_id}] Polling for document ID")
        log_task_progress(task_id, "poll_task", "in_progress", "Waiting for Paperless processing", file_id=file_id)
        doc_id = poll_task_for_document_id(raw_task_id)
    if doc_id is None:
        logger.info(f"[{task_id}] Paperless reported duplicate for {file_path}; skipping upload")
        log_task_progress(
            task_id,
            "upload_to_paperless",
            "skipped",
            "Duplicate document detected by Paperless - skipping",
            file_id=file_id,
            detail="Paperless reported duplicate; document was not consumed.",
        )
        return {
            "status": "Duplicate",
            "paperless_task_id": raw_task_id,
            "paperless_document_id": None,
            "file_path": file_path,
        }

    logger.info(f"[{task_id}] Document {file_path} successfully ingested => ID={doc_id}")
    note = f" ({handover.note})" if handover.note else ""
    log_task_progress(
        task_id, "upload_to_paperless", "success", f"Uploaded to Paperless: Doc ID {doc_id}{note}", file_id=file_id
    )

    send_number_of(file_id, settings.paperless_host, _get_headers(), doc_id)

    # Set custom fields if configured and metadata available
    custom_fields_to_set = {}

    # First, check for the new flexible mapping configuration
    if settings.paperless_custom_fields_mapping:
        try:
            # Parse JSON mapping: {"metadata_field": "PaperlessFieldName", ...}
            field_mapping = json.loads(settings.paperless_custom_fields_mapping)
            logger.info(f"[{task_id}] Using custom fields mapping: {field_mapping}")

            # Map each metadata field to its corresponding Paperless custom field
            for metadata_field, paperless_field in field_mapping.items():
                if metadata_field in metadata and metadata[metadata_field]:
                    # Convert to string to ensure consistent comparison
                    value = str(metadata[metadata_field]) if metadata[metadata_field] is not None else ""
                    if value and value != METADATA_UNKNOWN_PLACEHOLDER:
                        custom_fields_to_set[paperless_field] = value
                        logger.debug(f"[{task_id}] Mapping {metadata_field}='{value}' to field '{paperless_field}'")
        except json.JSONDecodeError as e:
            logger.error(f"[{task_id}] Failed to parse PAPERLESS_CUSTOM_FIELDS_MAPPING: {e}")
        except Exception as e:
            logger.error(f"[{task_id}] Error processing custom fields mapping: {e}")

    # Fallback to legacy single-field configuration for backward compatibility
    if settings.paperless_custom_field_absender and metadata.get("absender"):
        # Only add if not already set by the mapping
        if settings.paperless_custom_field_absender not in custom_fields_to_set:
            custom_fields_to_set[settings.paperless_custom_field_absender] = metadata.get("absender")
            logger.debug(f"[{task_id}] Using legacy absender field configuration")

    # Set custom fields if we have any to set
    if custom_fields_to_set:
        logger.info(f"[{task_id}] Setting {len(custom_fields_to_set)} custom field(s) for document {doc_id}")
        log_task_progress(task_id, "set_custom_fields", "in_progress", "Setting custom fields", file_id=file_id)

        try:
            set_document_custom_fields(doc_id, custom_fields_to_set, task_id)
            log_task_progress(
                task_id,
                "set_custom_fields",
                "success",
                f"Set {len(custom_fields_to_set)} custom field(s)",
                file_id=file_id,
            )
        except Exception as e:
            logger.error(f"[{task_id}] Failed to set custom fields: {e}")
            log_task_progress(task_id, "set_custom_fields", "failure", f"Failed: {str(e)}", file_id=file_id)
            # Don't fail the entire upload if custom fields fail
    else:
        logger.debug(f"[{task_id}] No custom fields configured or no metadata available")

    return {
        "status": "Completed",
        "paperless_task_id": raw_task_id,
        "paperless_document_id": doc_id,
        "file_path": file_path,
    }
